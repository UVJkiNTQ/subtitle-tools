#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
r"""
ffmpeg / VapourSynth 交互式压制脚本 (Python 版, 支持任务队列, 可边压边加)
=======================================================================
- 后台工作线程串行执行队列 (每次只压一个), 编码进行中仍可继续添加任务
- 方向键(↑/↓)选择, Enter 确认, q 取消
- 编码模式: CRF (默认 23) 或 2-pass (默认 6M)
- 音频: 复制音轨或按 B 站 Hi-Res 投稿规格转 FLAC（至少 48 kHz / 24 位）
- 字幕: 硬字幕烧录, 支持:
    * VSFilterMod (VapourSynth, 完整特效字幕: \glow/\mgrad/\extrude/\1img 等)
    * libass (ffmpeg 原生)
- 编码器: libx264, 输出容器: FLAC→mkv, 其余→mp4

依赖:
  基础: python3 + ffmpeg (需 libx264 / libsoxr)
  特效字幕: VapourSynth (vspipe) + vsfiltermod.so (环境变量 VSFM_PLUGIN 或
            ~/.local/lib/vapoursynth/vsfiltermod.so / 脚本同目录 / build/)
            推荐安装视频源插件 bestsource / ffms2 / lsmashsource; 未安装时自动
            回退到 ffmpeg 管道解码入 VapourSynth
用法:  cd <视频所在目录> && python3 encode.py
       python3 encode.py <视频文件> [<字幕文件>]   # 预填源文件, 随后进入交互
       字幕传 - / none / 无字幕 表示不烧录字幕
       encode --check [--renderer vsfm|libass] [字幕.ass ...]  # 默认检查当前目录，警告返回 1
       VSFM 预检 PNG 使用 Pillow（未安装时回退到 FFmpeg），libass 仅提示不兼容标签
       两种渲染器都使用 fc-list 核验系统字体，fc-scan 核验 ASS 内嵌字体
"""

from fractions import Fraction
import glob
import base64
import io
import stat
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from collections import deque

VIDEO_EXTS = ("mp4", "mkv", "avi", "mov", "webm", "ts", "m2ts", "flv", "wmv", "mpg", "mpeg")
# 仅文本字幕: libass / VSFilterMod 无法烧录 .sup (PGS) 等图形字幕
SUB_EXTS = ("srt", "ass", "ssa", "vtt")
VSFM_SUB_EXTS = (".ass", ".ssa", ".srt")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

C_RED = "\033[1;31m"; C_GRN = "\033[1;32m"; C_CYN = "\033[1;36m"
C_BLU = "\033[1;34m"; C_YEL = "\033[1;33m"; C_RST = "\033[0m"


def eprint(*a, **kw):
    print(*a, file=sys.stderr, **kw)


def cls():
    sys.stdout.write("\033[H\033[J")
    sys.stdout.flush()


def get_key(timeout=None):
    """读取单个按键; 方向键返回 b'\\x1b[A' 等 (需 tty). 超时返回 None.
    必须先 setraw 再 select: 若在 canonical 模式先 select, 切换 raw 时内核会
    冲刷已缓冲的按键, 导致输入丢失."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        if timeout is not None:
            r, _, _ = select.select([fd], [], [], timeout)
            if not r:
                return None
        ch = os.read(fd, 1)
        # 方向键的后续字节紧随 ESC 到达; 单独按 ESC 时不能阻塞到下一次按键
        if ch == b"\x1b" and select.select([fd], [], [], 0.05)[0]:
            ch += os.read(fd, 2)
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def pick(title, items, header_fn=None):
    """方向键选择器; 返回下标 (0-based), 取消返回 -1.
    items 可为列表, 或每次重绘时返回列表的函数 (用于动态菜单, 实时反映队列状态).
    header_fn: 每次重绘前调用, 返回若干行显示在标题下方 (用于实时状态)."""
    sel = 0
    sys.stdout.write("\033[?25l")
    try:
        while True:
            menu = items() if callable(items) else items
            n = len(menu)
            if n == 0:
                return -1
            if sel >= n:
                sel = n - 1
            cls()
            sys.stdout.write(f"{C_BLU}── {title} ──{C_RST}\n")
            if header_fn:
                for line in header_fn():
                    sys.stdout.write(line + "\n")
                sys.stdout.write("\n")
            for i, it in enumerate(menu):
                sys.stdout.write(f"{C_CYN}▸ {it}{C_RST}\n" if i == sel else f"  {it}\n")
            sys.stdout.write("\033[90m(↑/↓ 移动, Enter 确认, q 退出)\033[0m\n")
            sys.stdout.flush()
            k = get_key(0.5)   # 空闲 0.5s 自动重绘, 刷新后台编码进度
            if k is None:
                continue
            if k in (b"\x1b[A", b"\x1bOA"):
                sel = (sel - 1) % n
            elif k in (b"\x1b[B", b"\x1bOB"):
                sel = (sel + 1) % n
            elif k == b"\x03":   # raw 模式下 Ctrl+C 只是普通字节, 不会产生 SIGINT
                raise KeyboardInterrupt
            elif k in (b"\r", b"\n"):
                return sel
            elif k in (b"q", b"Q"):
                return -1
    finally:
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def ask(prompt, default):
    """带默认值的输入 (raw 模式手动行编辑: 退格删除/回车确认, 不依赖终端行编辑).
    直接回车返回 default; 单独按 ESC 返回上级 (返回 None)."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    buf = []
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        tty.setraw(fd)
        while True:
            r, _, _ = select.select([fd], [], [], None)
            if not r:
                continue
            ch = os.read(fd, 1)
            if ch in (b"\r", b"\n"):
                break
            elif ch in (b"\x7f", b"\x08"):      # Backspace / DEL
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
            elif ch == b"\x03":                 # Ctrl+C
                raise KeyboardInterrupt
            elif ch == b"\x1b":                 # ESC: 单独按=返回上级; 方向键则跳过
                r2, _, _ = select.select([fd], [], [], 0.1)
                if r2:
                    os.read(fd, 2)
                else:
                    return None
            else:
                c = ch.decode("utf-8", "replace")
                buf.append(c)
                sys.stdout.write(c)
                sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\r\n")
        sys.stdout.flush()
    s = "".join(buf).strip()
    return s if s else default


def list_files(exts):
    suffixes = tuple(f".{e}" for e in exts)
    # 扩展名不区分大小写 (.MKV / .ASS); 跳过隐藏文件 (含本脚本的临时 BOM 字幕副本)
    return sorted(f for f in os.listdir(".")
                  if not f.startswith(".") and f.lower().endswith(suffixes) and os.path.isfile(f))


# ---------------- VapourSynth / VSFilterMod 支持 ----------------

_vs_env_cache = None

SOURCE_PLUGIN_CANDIDATES = (
    ("bs", (
        "/usr/lib/vapoursynth/bestsource.so",
        "/usr/lib/vapoursynth/libbestsource.so",
        "/usr/local/lib/vapoursynth/bestsource.so",
        "/usr/local/lib/vapoursynth/libbestsource.so",
        os.path.expanduser("~/.local/lib/vapoursynth/bestsource.so"),
        os.path.expanduser("~/.local/lib/vapoursynth/libbestsource.so"),
    )),
    ("ffms2", (
        "/usr/lib/vapoursynth/libffms2.so",
        "/usr/lib/libffms2.so",
        "/usr/lib/ffms2/libffms2.so",
        "/usr/local/lib/vapoursynth/libffms2.so",
        os.path.expanduser("~/.local/lib/vapoursynth/libffms2.so"),
    )),
    ("lsmas", (
        "/usr/lib/vapoursynth/libvslsmashsource.so",
        "/usr/local/lib/vapoursynth/libvslsmashsource.so",
        os.path.expanduser("~/.local/lib/vapoursynth/libvslsmashsource.so"),
    )),
)

SOURCE_LABELS = {
    "bs": "BestSource",
    "ffms2": "FFMS2",
    "lsmas": "L-SMASH",
    "ffmpeg": "ffmpeg管道",
}


def find_vsfm_plugin():
    """查找 vsfiltermod.so 路径, 未找到返回 None."""
    cands = []
    env_p = os.environ.get("VSFM_PLUGIN")
    if env_p:
        cands.append(os.path.expanduser(env_p))
    cands += [
        os.path.join(SCRIPT_DIR, "vsfiltermod.so"),
        os.path.join(SCRIPT_DIR, "build", "vsfiltermod.so"),
        os.path.expanduser("~/.local/lib/vapoursynth/vsfiltermod.so"),
        os.path.expanduser("~/.csri/vsfiltermod.so"),
        "/usr/local/lib/vapoursynth/vsfiltermod.so",
        "/usr/lib/vapoursynth/vsfiltermod.so",
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    return None


def detect_vs_env(force=False):
    """通过 vspipe 探测 VapourSynth + vsfiltermod.so + 可用视频源插件 (结果缓存)."""
    global _vs_env_cache
    if _vs_env_cache is not None and not force:
        return _vs_env_cache

    res = {
        "available": False,
        "vsfm_plugin": None,
        "source": "ffmpeg",
        "source_plugin": None,
        "reason": "",
    }
    if not shutil.which("vspipe"):
        res["reason"] = "未找到 vspipe (请安装 VapourSynth)"
        _vs_env_cache = res
        return res

    vsfm_cand = find_vsfm_plugin()
    probe_code = f"""
import json, os, sys
import vapoursynth as vs
core = vs.core
vsfm_cand = {vsfm_cand!r}
vsfm_plugin = None
vsfm_err = ""
if not hasattr(core, "vsfm"):
    if vsfm_cand and os.path.isfile(vsfm_cand):
        try:
            core.std.LoadPlugin(vsfm_cand)
            vsfm_plugin = vsfm_cand
        except Exception as e:
            vsfm_err = str(e)
    else:
        vsfm_err = "未找到 vsfiltermod.so (可放到 ~/.local/lib/vapoursynth/ 或设置 VSFM_PLUGIN)"

has_vsfm = hasattr(core, "vsfm") and hasattr(core.vsfm, "TextSubMod")
if not has_vsfm and not vsfm_err:
    vsfm_err = "缺少 vsfm.TextSubMod 接口"
src_name = "ffmpeg"
src_plugin = None
for ns, paths in {SOURCE_PLUGIN_CANDIDATES!r}:
    if hasattr(core, ns):
        src_name = ns
        break
    for p in paths:
        if os.path.isfile(p):
            try:
                core.std.LoadPlugin(p)
                if hasattr(core, ns):
                    src_name = ns
                    src_plugin = p
                    break
            except Exception:
                pass
    if src_name != "ffmpeg":
        break

print("VS_PROBE:" + json.dumps({{
    "has_vsfm": has_vsfm,
    "vsfm_plugin": vsfm_plugin,
    "vsfm_err": vsfm_err,
    "source": src_name,
    "source_plugin": src_plugin,
}}), file=sys.stderr)
core.std.BlankClip(width=16, height=16, format=vs.YUV420P8, length=1).set_output()
"""
    fd, tmp_vpy = tempfile.mkstemp(prefix="encode_vs_probe_", suffix=".vpy")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(probe_code)
        cp = subprocess.run(
            ["vspipe", "--info", tmp_vpy],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        info = None
        for line in cp.stderr.splitlines():
            if line.startswith("VS_PROBE:"):
                info = json.loads(line[len("VS_PROBE:"):])
                break
        if info is None:
            err = (cp.stderr or cp.stdout).strip().splitlines()
            res["reason"] = err[-1] if err else f"vspipe 探测失败 (rc={cp.returncode})"
        elif not info.get("has_vsfm"):
            res["reason"] = info.get("vsfm_err") or "vsfm 插件加载失败"
        else:
            res["available"] = True
            res["vsfm_plugin"] = info.get("vsfm_plugin")
            res["source"] = info.get("source") or "ffmpeg"
            res["source_plugin"] = info.get("source_plugin")
    except Exception as e:
        res["reason"] = f"vspipe 探测异常: {e}"
    finally:
        try:
            os.remove(tmp_vpy)
        except OSError:
            pass

    _vs_env_cache = res
    return res


def _parse_rate(s):
    """解析 ffprobe 帧率字符串 (如 '24000/1001'), 返回 Fraction 或 None."""
    if not s or s in ("0/0", "N/A"):
        return None
    try:
        fr = Fraction(s)
        return fr if fr > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def probe_video(video, need_frame_count=False):
    """用 ffprobe 读取视频尺寸、帧率、VFR 状态、色彩元数据与帧数."""
    info = {
        "width": 0, "height": 0,
        "fps_num": 24000, "fps_den": 1001,
        "is_vfr": False,
        "nb_frames": 0,
        "duration": 0.0,
        "pix_fmt": "yuv420p",
        "color_space": "", "color_primaries": "",
        "color_transfer": "", "color_range": "",
    }
    if not shutil.which("ffprobe"):
        return info
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,pix_fmt,"
        "color_space,color_primaries,color_transfer,color_range",
        "-show_entries", "format=duration",
        "-of", "json", video,
    ]
    cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if cp.returncode != 0:
        return info
    try:
        data = json.loads(cp.stdout)
    except ValueError:
        return info
    streams = data.get("streams") or []
    if not streams:
        return info
    st = streams[0]
    info["width"] = int(st.get("width") or 0)
    info["height"] = int(st.get("height") or 0)
    info["pix_fmt"] = st.get("pix_fmt") or "yuv420p"
    for k in ("color_space", "color_primaries", "color_transfer", "color_range"):
        val = (st.get(k) or "").strip()
        if val and val not in ("unknown", "reserved", "unspecified"):
            info[k] = val
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        info["duration"] = 0.0

    r_fr = _parse_rate(st.get("r_frame_rate"))
    a_fr = _parse_rate(st.get("avg_frame_rate"))
    fps = a_fr or r_fr or Fraction(24000, 1001)
    if r_fr and a_fr:
        # 平均帧率与名义帧率偏差 >1% 视为 VFR, 取 avg_frame_rate 或 r_frame_rate 合理值
        ratio = abs(float(r_fr) - float(a_fr)) / max(float(a_fr), 1e-6)
        if ratio > 0.01:
            info["is_vfr"] = True
            # 若 r_frame_rate 明显是合理标准帧率 (<=120), 优先用 r_frame_rate 作为 CFR 目标
            fps = r_fr if float(r_fr) <= 120.0 else a_fr
    fps = fps.limit_denominator(100000)
    info["fps_num"] = fps.numerator
    info["fps_den"] = fps.denominator

    nb = st.get("nb_frames")
    if nb and str(nb).isdigit() and int(nb) > 0:
        info["nb_frames"] = int(nb)

    if need_frame_count:
        if info["is_vfr"] and info["duration"] > 0:
            info["nb_frames"] = max(1, int(round(info["duration"] * float(fps))))
        elif info["nb_frames"] <= 0:
            # 某些容器 (如 MKV) 头部不含 nb_frames, 用 -count_packets 快速统计包数
            cp2 = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-count_packets", "-show_entries", "stream=nb_read_packets",
                 "-of", "default=noprint_wrappers=1:nokey=1", video],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            txt = cp2.stdout.strip()
            if cp2.returncode == 0 and txt.isdigit() and int(txt) > 0:
                info["nb_frames"] = int(txt)
            elif info["duration"] > 0:
                info["nb_frames"] = max(1, int(round(info["duration"] * float(fps))))
    return info


def _vs_matrix_name(vinfo):
    """将 ffprobe color_space 映射到 VapourSynth resize matrix_s 名称."""
    cs = vinfo.get("color_space", "")
    mapping = {
        "bt709": "709",
        "bt470bg": "470bg",
        "smpte170m": "170m",
        "smpte240m": "240m",
        "bt2020nc": "2020ncl",
        "bt2020c": "2020cl",
        "fcc": "fcc",
    }
    if cs in mapping:
        return mapping[cs]
    return "709" if vinfo.get("height", 0) >= 720 else "170m"


def write_vpy_script(task, vs_env, vinfo, vpy_path, cache_path):
    """生成用于 vspipe 的临时 VapourSynth 脚本."""
    video_abs = os.path.abspath(task["video"])
    sub_abs = os.path.abspath(task["subtitle"])
    src_mode = vs_env["source"]
    matrix_s = _vs_matrix_name(vinfo)

    lines = [
        "import atexit, ctypes, os, subprocess, sys",
        "import vapoursynth as vs",
        "core = vs.core",
        "",
    ]
    if vs_env.get("vsfm_plugin"):
        lines.append(f"if not hasattr(core, 'vsfm'): core.std.LoadPlugin({vs_env['vsfm_plugin']!r})")
    if vs_env.get("source_plugin"):
        lines.append(f"if not hasattr(core, {src_mode!r}): core.std.LoadPlugin({vs_env['source_plugin']!r})")

    lines.append(f"VIDEO = {video_abs!r}")
    lines.append(f"SUBTITLE = {sub_abs!r}")
    lines.append(f"MATRIX_S = {matrix_s!r}")
    lines.append("")

    if src_mode == "bs":
        kwargs = [f"source=VIDEO", f"cachepath={cache_path!r}"]
        if vinfo.get("is_vfr"):
            kwargs += [f"fpsnum={vinfo['fps_num']}", f"fpsden={vinfo['fps_den']}"]
        lines.append(f"clip = core.bs.VideoSource({', '.join(kwargs)})")
    elif src_mode == "ffms2":
        kwargs = [f"source=VIDEO", f"cachefile={cache_path!r}"]
        if vinfo.get("is_vfr"):
            kwargs += [f"fpsnum={vinfo['fps_num']}", f"fpsden={vinfo['fps_den']}"]
        lines.append(f"clip = core.ffms2.Source({', '.join(kwargs)})")
    elif src_mode == "lsmas":
        kwargs = [f"source=VIDEO", f"cachefile={cache_path!r}"]
        if vinfo.get("is_vfr"):
            kwargs += [f"fpsnum={vinfo['fps_num']}", f"fpsden={vinfo['fps_den']}"]
        lines.append(f"clip = core.lsmas.LWLibavSource({', '.join(kwargs)})")
    else:
        # 零额外插件回退: ffmpeg 解码 rawvideo 帧流喂入 VapourSynth (需配合 vspipe -r 1)
        w = vinfo["width"]
        h = vinfo["height"]
        if w <= 0 or h <= 0 or vinfo["nb_frames"] <= 0:
            raise RuntimeError("ffprobe 无法获取视频尺寸或帧数, 请安装 vapoursynth-plugin-bestsource 或 ffms2")
        # 偶数尺寸保证 YUV420P 合法
        w_even = (w + 1) & ~1
        h_even = (h + 1) & ~1
        is_10bit = "10" in (vinfo.get("pix_fmt") or "") or "12" in (vinfo.get("pix_fmt") or "") or "16" in (vinfo.get("pix_fmt") or "")
        raw_pix = "yuv420p10le" if is_10bit else "yuv420p"
        vs_fmt = "vs.YUV420P10" if is_10bit else "vs.YUV420P8"
        bps = 2 if is_10bit else 1
        ff_dec = ["ffmpeg", "-nostdin", "-v", "error", "-i", video_abs, "-map", "0:v:0"]
        if w != w_even or h != h_even:
            ff_dec += ["-vf", f"pad={w_even}:{h_even}:0:0"]
        if vinfo.get("is_vfr"):
            ff_dec += ["-r", f"{vinfo['fps_num']}/{vinfo['fps_den']}"]
        ff_dec += ["-f", "rawvideo", "-pix_fmt", raw_pix, "-"]
        lines += [
            f"_W, _H, _BPS, _N = {w_even}, {h_even}, {bps}, {vinfo['nb_frames']}",
            f"_Y_ROW, _UV_ROW = _W * _BPS, (_W // 2) * _BPS",
            f"_Y_SZ = _Y_ROW * _H",
            f"_UV_SZ = _UV_ROW * (_H // 2)",
            f"_FRAME_SZ = _Y_SZ + 2 * _UV_SZ",
            f"_dec = subprocess.Popen({ff_dec!r}, stdout=subprocess.PIPE, stderr=sys.stderr)",
            "def _cleanup_dec():",
            "    try:",
            "        if _dec.stdout: _dec.stdout.close()",
            "    except Exception: pass",
            "    if _dec.poll() is None:",
            "        try: _dec.terminate()",
            "        except Exception: pass",
            "        try: _dec.wait(timeout=2)",
            "        except Exception: pass",
            "atexit.register(_cleanup_dec)",
            "_buf = bytearray(_FRAME_SZ)",
            "_mv = memoryview(_buf)",
            "_have_frame = False",
            "def _read_exact(stream, mv):",
            "    got = 0",
            "    total = len(mv)",
            "    while got < total:",
            "        chunk = stream.readinto(mv[got:])",
            "        if not chunk:",
            "            return got",
            "        got += chunk",
            "    return got",
            "def _copy_plane(fout, p, src_base, row_bytes, rows):",
            "    dst = fout.get_write_ptr(p).value",
            "    stride = fout.get_stride(p)",
            "    if stride == row_bytes:",
            "        ctypes.memmove(dst, src_base, row_bytes * rows)",
            "    else:",
            "        for y in range(rows):",
            "            ctypes.memmove(dst + y * stride, src_base + y * row_bytes, row_bytes)",
            "def _fill_frame(n, f):",
            "    global _have_frame",
            "    got = _read_exact(_dec.stdout, _mv)",
            "    if got == _FRAME_SZ:",
            "        _have_frame = True",
            "    elif not _have_frame:",
            "        raise RuntimeError(f'ffmpeg 解码提前结束 (frame {n}, got {got}/{_FRAME_SZ})')",
            "    fout = f.copy()",
            "    base = ctypes.addressof((ctypes.c_char * _FRAME_SZ).from_buffer(_buf))",
            "    _copy_plane(fout, 0, base, _Y_ROW, _H)",
            "    _copy_plane(fout, 1, base + _Y_SZ, _UV_ROW, _H // 2)",
            "    _copy_plane(fout, 2, base + _Y_SZ + _UV_SZ, _UV_ROW, _H // 2)",
            "    return fout",
            f"_blank = core.std.BlankClip(width=_W, height=_H, format={vs_fmt}, length=_N, fpsnum={vinfo['fps_num']}, fpsden={vinfo['fps_den']})",
            "clip = core.std.ModifyFrame(_blank, _blank, _fill_frame)",
        ]

    lines += [
        "",
        "# 确保输入格式受 vsfm.TextSubMod 支持 (8-16bit 整数 YUV420/YUV422/Gray/RGB)",
        "_fmt = clip.format",
        "_ok = (",
        "    _fmt is not None",
        "    and _fmt.sample_type == vs.INTEGER",
        "    and 8 <= _fmt.bits_per_sample <= 16",
        "    and (_fmt.color_family != vs.YUV or (_fmt.subsampling_w == 1 and _fmt.subsampling_h in (0, 1)))",
        ")",
        "if not _ok:",
        "    _target = vs.YUV420P10 if (_fmt and _fmt.bits_per_sample > 8) else vs.YUV420P8",
        "    clip = clip.resize.Bicubic(format=_target, matrix_s=MATRIX_S)",
        "",
        "clip = core.vsfm.TextSubMod(clip, SUBTITLE)",
        "",
        "# 输出为 YUV420P8 给 vspipe y4m -> libx264",
        "if clip.format.id != vs.YUV420P8:",
        "    if clip.format.color_family == vs.RGB:",
        "        clip = clip.resize.Bicubic(format=vs.YUV420P8, matrix_s=MATRIX_S, dither_type='error_diffusion')",
        "    else:",
        "        clip = clip.resize.Bicubic(format=vs.YUV420P8, dither_type='error_diffusion')",
        "clip.set_output()",
        "",
    ]
    with open(vpy_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ---------------- 队列状态 & 后台工作线程 ----------------

LOG_PATH = "encode.log"

lock = threading.Lock()      # 保护 pending / done / current / progress / procs
log_lock = threading.Lock()  # 保护 encode.log 多线程并发写入
pending = []                 # 待处理任务 (先进先出)
done = []                    # 已完成任务 (task, rc)
current = None               # 正在执行的任务
progress = {}                # 正在执行任务的进度
procs = []                   # 当前活跃子进程列表 (ffmpeg / vspipe, 退出时统一终止)
stop_event = threading.Event()
paused = threading.Event()   # 暂停: 不再领取新任务 (当前任务继续跑完)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
stderr_buf = deque(maxlen=6)   # 最近几条子进程输出, 顶置状态区实时显示


def log(msg):
    with log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except OSError:
            pass


def _stream_stderr(stream, logf, prefix=""):
    """把子进程 stderr 写入日志文件与环形缓冲."""
    for raw in stream:
        with log_lock:
            try:
                logf.write(raw)
                logf.flush()
            except (OSError, ValueError):   # ValueError: 日志文件已被关闭
                pass
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        line = ANSI_RE.sub("", line).strip()
        if line:
            with lock:
                stderr_buf.append(f"{prefix}{line}")


def _read_ffmpeg_progress(stdout):
    try:
        for raw in stdout:
            line = raw.decode("utf-8", "replace").strip()
            if "=" in line:
                k, _, v = line.partition("=")
                if k in ("frame", "fps", "speed", "out_time_us", "out_time_ms", "bitrate"):
                    with lock:
                        progress[k] = v
                elif k == "progress" and v == "end":
                    break
    finally:
        stdout.close()


def _terminate_procs(plist):
    for p in plist:
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass


def _register_procs(plist):
    """登记活跃子进程. 主线程退出时先置 stop_event 再读取 procs, 这里登记后复查
    stop_event, 保证两步之间启动的子进程也会被终止, 不会成为孤儿进程."""
    with lock:
        progress.clear()
        stderr_buf.clear()
        procs[:] = plist
    if stop_event.is_set():
        _terminate_procs(plist)


def _reap(p, timeout=2):
    """等待子进程结束; 超时则先 terminate 再 kill, 保证一定返回退出码."""
    for stop in (p.terminate, p.kill):
        try:
            return p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop()
    return p.wait()


def run_ffmpeg(cmd):
    """后台执行 ffmpeg: stderr 进 encode.log + 环形缓冲(顶置状态区显示), 进度经 -progress 解析."""
    cmd = cmd + ["-progress", "pipe:1", "-nostats", "-hide_banner"]
    log("$ " + " ".join(cmd))
    with open(LOG_PATH, "ab") as logf:
        # stdin 必须断开: 否则 ffmpeg 会与菜单争抢终端按键, 抢到 q 时会提前结束编码
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            _register_procs([p])
            rt = threading.Thread(target=_stream_stderr, args=(p.stderr, logf, "ffmpeg: "), daemon=True)
            rt.start()
            _read_ffmpeg_progress(p.stdout)
            rc = p.wait()
            rt.join(timeout=2)
        finally:
            with lock:
                procs.clear()
    return rc


def run_vs_ffmpeg(vpy_path, ff_cmd, sequential=False):
    """执行 vspipe -c y4m <vpy> - | ffmpeg ... 双进程管线."""
    vp_cmd = ["vspipe", "-c", "y4m"]
    if sequential:
        vp_cmd += ["-r", "1"]
    vp_cmd += [vpy_path, "-"]
    ff_cmd = ff_cmd + ["-progress", "pipe:1", "-nostats", "-hide_banner"]
    log("$ " + " ".join(vp_cmd) + " | " + " ".join(ff_cmd))

    with open(LOG_PATH, "ab") as logf:
        vp = subprocess.Popen(vp_cmd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            ff = subprocess.Popen(ff_cmd, stdin=vp.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception:
            vp.stdout.close()
            _terminate_procs([vp])
            _reap(vp)
            raise
        # 父进程必须关闭写端副本, 否则 ffmpeg 提前退出时 vspipe 收不到 SIGPIPE
        vp.stdout.close()
        try:
            _register_procs([vp, ff])
            t_vp = threading.Thread(target=_stream_stderr, args=(vp.stderr, logf, "vspipe: "), daemon=True)
            t_ff = threading.Thread(target=_stream_stderr, args=(ff.stderr, logf, "ffmpeg: "), daemon=True)
            t_vp.start()
            t_ff.start()

            _read_ffmpeg_progress(ff.stdout)
            ff_rc = ff.wait()
            # ffmpeg 已结束 (可能出错提前退出), 确保 vspipe 不挂起
            vp_rc = _reap(vp)
            t_vp.join(timeout=2)
            t_ff.join(timeout=2)
        finally:
            with lock:
                procs.clear()
    return ff_rc if ff_rc != 0 else vp_rc


def worker():
    """后台线程: 串行执行 pending 队列, 每次只压一个, 可边压边加."""
    global current   # 必须声明, 否则 current=task 只是局部变量, 全局永远 None
    while not stop_event.is_set():
        if paused.is_set():
            time.sleep(0.3)
            continue
        with lock:
            if pending:
                task = pending.pop(0)
            else:
                task = None
        if task is None:
            time.sleep(0.3)
            continue
        with lock:
            current = task
        log(f"==== 开始: {task['output']} (renderer={task.get('renderer', 'none')})")
        try:
            rc = encode_one(task)
        except Exception as e:
            # 单个任务异常不能杀死 worker 线程, 否则后续任务不再自动执行
            log(f"!! 任务异常: {task['output']}: {e!r}")
            with lock:
                stderr_buf.append(f"异常: {e}")
            rc = 1
        with lock:
            done.append((task, rc))
            current = None
            progress.clear()
        log(f"==== 结束 ({'OK' if rc == 0 else 'FAIL'}): {task['output']} rc={rc}")


def status_lines():
    """主菜单顶部状态区, 每次重绘实时刷新."""
    with lock:
        cur = current
        pp = dict(progress)
        plist = list(pending)
        dn = len(done)
        ok = sum(1 for _, rc in done if rc == 0)
        sdl = list(stderr_buf)
    lines = []
    if cur:
        rtag = ""
        if cur.get("subtitle"):
            rtag = " [VSFilterMod]" if cur.get("renderer") == "vsfm" else " [libass]"
        lines.append(f"{C_CYN}▶ 运行中: {cur['output']}{rtag}{C_RST}")
        t = 0.0
        try:
            # 2pass 第一遍时 ffmpeg 可能输出 out_time_*=N/A, 不能直接 float()
            if "out_time_us" in pp:
                t = float(pp["out_time_us"]) / 1e6
            elif "out_time_ms" in pp:
                t = float(pp["out_time_ms"]) / 1e3
        except ValueError:
            t = 0.0
        bits = []
        if "frame" in pp:
            bits.append(f"帧:{pp['frame']}")
        if t:
            bits.append(f"进度:{t:.1f}s")
        if "speed" in pp:
            bits.append(f"速度:{pp['speed']}")
        if bits:
            lines.append("   " + " | ".join(bits))
    else:
        lines.append("▶ 运行中: (空闲)")
    for ln in sdl[-2:]:
        if len(ln) > 68:
            ln = ln[:68] + "…"
        lines.append(f"  {C_BLU}{ln}{C_RST}")
    for t in plist:
        rtag = ""
        if t.get("subtitle"):
            rtag = " [VSFM]" if t.get("renderer") == "vsfm" else " [libass]"
        lines.append(f"  待压: {t['output']}{rtag}")
    lines.append(f"完成: {dn} (成功 {ok} / 失败 {dn - ok})")
    return lines


# ---------------- 任务构建 ----------------

def _sub_supports_vsfm(subtitle):
    return bool(subtitle) and os.path.splitext(subtitle)[1].lower() in VSFM_SUB_EXTS


# VSFilterMod RTS.cpp: 1..4 wrap, 5..7 stretch/cover/contain.
# \path and \clip take drawings, not paths to files.
_OVERRIDE_RE = re.compile(r"\{([^{}]*)\}")
_IMG_START = re.compile(r"\\(\d*img)(?![a-zA-Z])\s*", re.I)
_VS_ONLY = re.compile(
    r"\\(\d*img|imgscale|[1-4]v[ca]|[vmr]grad|glow[ca]?|iglow|extrude|path|"
    r"arc|wave|cyl|persp|pin|mblur|bevel|echo|shadblur|bordblur|grain|erode|"
    r"crt|reflect|glitch|rgb|ripple|fur|mesh|particles|tear|dissolve|assemble|"
    r"i?matte|clipf|jitter|distort|mover|moves[34]|movevc|rnd[xyz]?|frs|"
    r"posterize|hue|fill|flip|cfade|pixel|led|stripe|contour)(?![a-zA-Z])", re.I)
_BARE_VC_RE = re.compile(r"\\[1-4]v[ca]&H", re.IGNORECASE)
_FN_TAG_RE = re.compile(r"\\fn([^\\})]+)")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _active_blocks(lines):
    """Only overrides in actual events. Aegisub metadata, comments and prose aren't effects."""
    fields = 10
    for no, line in enumerate(lines, 1):
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if not sep:
            continue
        if key == "format" and value.rsplit(",", 1)[-1].strip().lower() == "text":
            fields = value.count(",") + 1
        if key == "dialogue":
            parts = value.split(",", fields - 1)
            if len(parts) == fields:
                for block in _OVERRIDE_RE.finditer(parts[-1]):
                    yield no, block[1]


def _attachments(lines, section, marker):
    """Yield the header line number, untrusted attachment name and encoded lines."""
    active = False
    entry = None
    for no, raw in enumerate(lines, 1):
        line = raw.strip()
        key = line.lower()
        if not line or key in ("[graphics]", "[events]", "[script info]", "[fonts]",
                               "[v4 styles]", "[v4+ styles]", "[aegisub project garbage]"):
            if entry:
                yield entry
                entry = None
            if line:
                active = key == section
        elif active and key.startswith(marker):
            if entry:
                yield entry
            entry = (no, line[len(marker):].strip(), [])
        elif entry:
            entry[2].append(line)
    if entry:
        yield entry


def _embedded_images(lines):
    return {name: data for _, name, data in _attachments(lines, "[graphics]", "filename:")}


def _decode_attachment(lines):
    data = "".join(lines).encode("ascii")
    if not data or len(data) % 4 == 1 or min(data) < 33 or max(data) > 96:
        raise ValueError("内嵌附件编码损坏")
    alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    encoded = data.translate(bytes.maketrans(bytes(range(33, 97)), alphabet))
    return base64.b64decode(encoded + b"=" * (-len(encoded) % 4), validate=True)


def _check_png(stream):
    """Check signature, CRC and actual pixel decoding, not the filename extension."""
    if stream.read(8) != _PNG_MAGIC:
        raise ValueError("不是有效 PNG（VSFilterMod 只支持 PNG）")
    stream.seek(0)
    try:
        from PIL import Image
    except ImportError:
        # ffmpeg is already required by encode. Force a single PNG, never a playlist.
        cp = subprocess.run(
            ["ffmpeg", "-v", "error", "-xerror", "-err_detect", "crccheck+explode",
             "-f", "png_pipe", "-i", "pipe:0", "-frames:v", "1", "-f", "null", "-"],
            input=stream.read(), stderr=subprocess.PIPE, timeout=15)
        if cp.returncode:
            raise ValueError("FFmpeg 无法解码 PNG")
        return "PNG"
    with Image.open(stream, formats=["PNG"]) as img:
        img.verify()
    stream.seek(0)
    with Image.open(stream, formats=["PNG"]) as img:
        img.load()
        if "transparency" in img.info or "A" in img.getbands():
            if not img.convert("RGBA").getchannel("A").getbbox():
                raise ValueError("PNG 完全透明")
        return f"PNG {img.width}×{img.height}"


def _check_image_ref(ref, directory, attachments):
    """Return (level, detail). Embedded images precede CWD, then the ASS directory."""
    if re.search(r"[\x00-\x1f\x7f]", ref):
        return "warn", "路径含控制字符"
    if ref in attachments:
        try:
            return "info", "内嵌 " + _check_png(io.BytesIO(_decode_attachment(attachments[ref])))
        except Exception as exc:
            return "warn", f"内嵌图片不可用: {exc}"
    if re.match(r"^(?:[a-z]:|\\\\|//)", ref, re.I):
        hint = ""
        name = re.split(r"[\\/]", ref)[-1]
        if name and os.path.isfile(os.path.join(directory, name)):
            hint = f"；字幕目录已有 {name!r}，可改用该文件名"
        return "warn", "Windows 盘符或网络路径在本机不可用，请改用相对路径或 Linux 绝对路径" + hint
    if re.match(r"^[a-z][a-z0-9+.-]*://", ref, re.I):
        return "warn", "不支持 URL，请使用本地 PNG"
    if "\\" in ref:
        return "warn", f"Linux 目录分隔符应使用 /，请检查 {ref.replace(chr(92), '/')!r}"
    if ref.startswith(("~/", "$", "%")):
        return "warn", "渲染器不展开 ~ 或环境变量，请使用实际路径"
    if ref[0] in "\"'" and ref[-1] == ref[0]:
        return "warn", "路径两端的引号会被当作文件名，请去掉引号"

    paths = [ref] if os.path.isabs(ref) else list(dict.fromkeys(
        os.path.join(base, ref) for base in (os.getcwd(), directory)))
    failures = []
    for i, path in enumerate(paths):
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                raise ValueError("不是普通文件")
            with open(path, "rb") as stream:
                desc = _check_png(stream)
        except FileNotFoundError:
            failures.append(f"{path} 不存在")
            continue
        except Exception as exc:
            failures.append(f"{path} 不可用: {exc}")
            continue
        summary = f"{path} ({desc})"
        if len(paths) > 1 and i == 0:
            if os.path.exists(paths[1]):
                try:
                    if os.path.samefile(path, paths[1]):
                        return "info", summary
                except OSError:
                    pass
                return "warn", f"工作目录中的 {summary} 会遮蔽字幕目录中的 {paths[1]}"
            return "warn", f"仅在工作目录找到 {summary}，切换目录后可能失效"
        return "info", summary
    return "warn", "；".join(failures)


def _line_warning(lines, no, reason):
    # Preserve the text while preventing terminal control sequences in subtitles.
    def safe(value):
        return re.sub(r"[\x00-\x1f\x7f-\x9f]", lambda m: repr(m[0])[1:-1], value)
    return "warn", f"第 {no} 行 {safe(reason)}\n    {safe(lines[no-1])}"


def _effect_checks(lines, directory, renderer):
    refs = {}
    problems = set()
    vs_only = {}
    fonts = {}

    def report(reason, no):
        problems.add((no, reason))

    for no, block in _active_blocks(lines):
        # Backslashes inside Windows image paths aren't override tags.
        tags = re.sub(r"(\\\d*img)\s*\((?:[^()]|\([^()]*\))*\)", r"\1()", block, flags=re.I)
        for fm in _FN_TAG_RE.finditer(tags):
            font = fm[1].strip().lstrip("@")
            if "/" in font or re.match(r"^[A-Za-z]:", font) or font.lower().endswith((".ttf", ".otf", ".ttc")):
                report(r"\fn 要用字体名称，不能直接引用字体文件路径", no)
            elif font:
                fonts.setdefault(font, set()).add(no)
        if renderer == "libass":
            for match in _VS_ONLY.finditer(tags):
                vs_only.setdefault(no, set()).add(match[1])
            continue
        # A drawing in \clip or \path has no resource dependency. A filename
        # in such a tag is an error even if that file exists.
        for fm in re.finditer(r"\\(i?clip|path|movevc)\s*\(([^()]*)\)", block):
            if re.search(r"\.(png|jpe?g|webp|bmp|gif|svg)\s*['\"]?\s*$", fm[2], re.I):
                report(f"\\{fm[1]} 不能读取图片文件，请使用绘图参数或数字坐标", no)
        if _BARE_VC_RE.search(block):
            report(r"四角色彩或透明度缺少括号，应写成 \3vc(&H...&,...)", no)
        for m in _IMG_START.finditer(block):
            tag = m[1]
            if not re.fullmatch("[1-7]img", tag):
                report(f"不支持的标签 \\{tag}，请用小写的 \\1img 至 \\7img", no)
                continue
            start = m.end()
            if block[start:start+1] != "(":
                report(f"\\{tag} 缺少路径括号", no)
                continue
            depth = 1
            for end in range(start+1, len(block)):
                if block[end] == "(":
                    depth += 1
                elif block[end] == ")":
                    depth -= 1
                    if not depth:
                        break
            if depth:
                report(f"\\{tag} 括号未闭合", no)
                continue
            args = block[start+1:end].split(",")
            ref = args[0].strip()
            if not ref:
                report(f"\\{tag} 图片路径为空", no)
                continue
            if len(args) not in (1, 3, 4) or any(not val.strip() for val in args):
                report(f"\\{tag} 参数应为 文件[,x,y[,角度]]，文件名不能包含逗号", no)
            prefix = block[:m.start()]
            animation = prefix.rfind("\\t(")
            if animation >= 0 and prefix.count("(", animation) > prefix.count(")", animation):
                report(f"\\{tag} 位于 \\t 内，动画只能改变偏移，不能载入新图", no)
            refs.setdefault(ref, {}).setdefault(no, set()).add(tag)

    for no, names in vs_only.items():
        tags = " ".join("\\" + t for t in sorted(names))
        report(f"libass 不支持 VSFilterMod 特效 {tags}，请切换渲染器", no)
    issues = [_line_warning(lines, no, msg) for no, msg in sorted(problems)]
    attachments = _embedded_images(lines) if refs else {}
    relative = set()
    for ref, locations in refs.items():
        level, desc = _check_image_ref(ref, directory, attachments)
        if not os.path.isabs(ref) and ref not in attachments:
            relative.update(locations)
        for no, names in locations.items():
            tags = ", ".join("\\" + t for t in sorted(names))
            msg = f"{tags} {ref!r} → {desc}"
            if level == "warn":
                issues.append(_line_warning(lines, no, msg))
            else:
                issues.append((level, f"第 {no} 行 {msg}"))
    return issues, fonts, relative


def _decode_sub_bytes(raw):
    """按 BOM / UTF-8 解码字幕字节, 返回 (text, encoding_note_level, encoding_note)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace"), None, None
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", "replace"), None, None
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", "replace"), None, None
    try:
        raw.decode("ascii")
        return raw.decode("ascii"), None, None
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("utf-8"), "info", "UTF-8 无 BOM (压制时将自动生成临时 BOM 副本)"
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace"), "warn", "非 UTF-8 编码 (如 GBK/Shift-JIS), 字幕可能渲染乱码, 建议先转为 UTF-8"


def _font_names(tool, *args):
    fmt = "%{family}|%{fullname}|%{postscriptname}\n"
    cp = subprocess.run([tool, "-f", fmt, *args], capture_output=True,
                        text=True, errors="replace", timeout=15, check=True)
    names = {name.strip().casefold() for name in re.split(r"[,|\n]", cp.stdout)
             if name.strip()}
    if not names:
        raise ValueError(f"{tool} 未返回字体名称")
    return names


def _font_checks(lines, fonts):
    issues = []
    in_styles = False
    name_idx = 1
    for no, raw in enumerate(lines, 1):
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_styles = line.lower() in ("[v4+ styles]", "[v4 styles]")
            name_idx = 1
        elif in_styles and line.lower().startswith("format:"):
            cols = [c.strip().lower() for c in line[7:].split(",")]
            if "fontname" in cols:
                name_idx = cols.index("fontname")
        elif in_styles and line.lower().startswith("style:"):
            parts = line[6:].split(",")
            font = parts[name_idx].strip().lstrip("@") if len(parts) > name_idx else ""
            if font:
                fonts.setdefault(font, set()).add(no)
            else:
                issues.append(_line_warning(lines, no, "样式缺少字体名称"))

    # [Fonts] can contain only some of the referenced faces. Ignore attachment
    # filenames when matching, and never use them as temporary file paths.
    available = set()
    for no, _, data in _attachments(lines, "[fonts]", "fontname:"):
        try:
            decoded = _decode_attachment(data)
            with tempfile.NamedTemporaryFile(suffix=".ttf") as tmp:
                tmp.write(decoded)
                tmp.flush()
                available.update(_font_names("fc-scan", "--", tmp.name))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            reason = "fc-scan 无法识别字体文件" if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            issues.append(_line_warning(lines, no, f"内嵌字体无法核验（{reason}）"))

    if not fonts:
        return issues
    failure = None
    try:
        available.update(_font_names("fc-list"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        failure = str(exc)
    for font, locations in fonts.items():
        if font.casefold() in available:
            continue
        msg = (f"无法核验系统字体 {font}（{failure}）" if failure
               else f"可能缺少字体「{font}」，系统和有效内嵌字体中均未找到，渲染时可能回退")
        for no in sorted(locations):
            issues.append(_line_warning(lines, no, msg))
    return issues


def inspect_ass_subtitle(sub_path, renderer="vsfm"):
    """压制前静态预检 ASS/SSA 常见坑, 返回 [('warn'|'info', msg), ...]."""
    issues = []
    try:
        with open(sub_path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return [("warn", f"[文件] 无法读取字幕文件: {e}")]

    text, enc_level, enc_msg = _decode_sub_bytes(raw)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not re.search(r"(?im)^\s*dialogue\s*:", text):
        issues.append(("warn", "[文件] 未找到 Dialogue 字幕行，请检查格式或编码"))
    if enc_level is None and "\ufffd" in text:
        try:
            raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeDecodeError:
            enc_level, enc_msg = "warn", "字幕含无法按 BOM 声明的编码解码的字符"
    if enc_level == "warn":
        for no, line in enumerate(lines, 1):
            if "\ufffd" in line:
                issues.append(_line_warning(lines, no, enc_msg))
    elif enc_level and renderer == "vsfm":
        issues.append((enc_level, enc_msg))

    sub_dir = os.path.dirname(os.path.abspath(sub_path))
    effects, inline_fonts, relative = _effect_checks(lines, sub_dir, renderer)
    issues.extend(effects)
    if renderer == "vsfm" and enc_msg and "无 BOM" in enc_msg and relative and not os.access(sub_dir, os.W_OK):
        for no in sorted(relative):
            issues.append(_line_warning(lines, no, "字幕目录不可写，无 BOM 临时副本可能无法定位相对路径挂图"))
    issues.extend(_font_checks(lines, inline_fonts))

    def source_order(issue):
        match = re.match(r"第 (\d+) 行", issue[1])
        return int(match[1]) if match else 0

    return sorted(issues, key=source_order)


def _confirm_warnings(warns):
    def header():
        width, height = shutil.get_terminal_size()
        limit = max(1, min(5, (height - 9) // 4))
        rows = []
        for msg in warns[:limit]:
            for line in msg.splitlines():
                preview = line if len(line) <= width - 6 else line[:max(1, width - 7)] + "…"
                rows.append(f"{C_YEL}{preview}{C_RST}")
        if len(warns) > limit:
            rows.append(f"还有 {len(warns)-limit} 条警告")
        return rows + ["完整警告与原文也可在 encode.log 或 encode --check 中查看"]

    options = ["← 返回上级", "忽略警告并继续", "查看全部警告和原文"]
    while True:
        choice = pick(f"字幕预检发现 {len(warns)} 条警告", options, header_fn=header)
        if choice != 2:
            return choice == 1
        details = "\n\n".join(warns) + "\n"
        try:
            subprocess.run(["less", "-+F", "-X"], input=details, text=True, check=True)
        except (OSError, subprocess.SubprocessError):
            cls()
            print(details)
            input("按 Enter 返回")


def make_task(video=None, subtitle=None):
    """交互式构建一个任务 (状态机, 每步支持 ← 返回上级; 最顶层返回/取消返回 None).
    给定 video 时跳过视频/字幕选择; subtitle 为 "" 表示无字幕."""
    preset = video is not None
    mode = param = None
    renderer = "none"
    warns = []
    vs_env = detect_vs_env()

    if preset:
        subtitle = subtitle or ""
        if _sub_supports_vsfm(subtitle):
            step = 15   # 选择字幕渲染器
        else:
            renderer = "libass" if subtitle else "none"
            step = 2
    else:
        videos = list_files(VIDEO_EXTS)
        if not videos:
            eprint(f"{C_RED}当前目录没有找到视频文件{C_RST}")
            return None
        subs = list_files(SUB_EXTS)
        subtitle = None
        step = 0

    while True:
        if step == 0:   # 选择视频源 (最顶层, 返回 = 取消)
            i = pick("选择视频源", ["← 取消"] + videos)
            if i <= 0:
                return None
            video = videos[i - 1]
            step = 1
        elif step == 1:   # 选择字幕源
            i = pick("选择字幕源", ["← 返回上级", "无字幕"] + subs)
            if i < 0:
                return None
            if i == 0:
                step = 0
            else:
                subtitle = "" if i == 1 else subs[i - 2]
                if _sub_supports_vsfm(subtitle):
                    step = 15
                else:
                    renderer = "libass" if subtitle else "none"
                    step = 2
        elif step == 15:  # 选择字幕渲染器
            back = "← 取消" if preset else "← 返回上级"
            ext = os.path.splitext(subtitle)[1].lower()
            src_label = SOURCE_LABELS.get(vs_env["source"], vs_env["source"])
            if vs_env["available"]:
                vs_opt = f"VSFilterMod (VapourSynth / {src_label}, 支持特效字幕)"
                libass_opt = "libass (ffmpeg 原生)"
                # .ass/.ssa 默认把 VSFilterMod 放首位, .srt 把 libass 放首位
                if ext in (".ass", ".ssa"):
                    opts = [back, vs_opt, libass_opt]
                    mapping = {1: "vsfm", 2: "libass"}
                else:
                    opts = [back, libass_opt, vs_opt]
                    mapping = {1: "libass", 2: "vsfm"}
            else:
                opts = [back, "libass (ffmpeg 原生)", f"VSFilterMod (不可用: {vs_env['reason']})"]
                mapping = {1: "libass", 2: None}
            i = pick(f"字幕渲染器 ({os.path.basename(subtitle)})", opts)
            if i < 0:
                return None
            if i == 0:
                if preset:
                    return None
                step = 1
            elif mapping[i] is None:
                continue
            else:
                renderer = mapping[i]
                if ext in (".ass", ".ssa"):
                    issues = inspect_ass_subtitle(subtitle, renderer)
                    warns = [msg for lvl, msg in issues if lvl == "warn"]
                    for lvl, msg in issues:
                        log(f"[字幕预检/{lvl}] {os.path.basename(subtitle)}: {msg}")
                    if warns and not _confirm_warnings(warns):
                        continue
                step = 2
        elif step == 2:   # 编码模式
            can_back_renderer = _sub_supports_vsfm(subtitle)
            back = "← 取消" if (preset and not can_back_renderer) else "← 返回上级"
            i = pick("编码模式", [back, "CRF 模式 (默认 23)", "2-pass 模式 (默认 6M)"])
            if i < 0:
                return None
            if i == 0:
                if can_back_renderer:
                    step = 15
                elif preset:
                    return None
                else:
                    step = 1
            else:
                mode = "crf" if i == 1 else "2pass"
                step = 3
        elif step == 3:   # 编码参数 (CRF 值 / 目标码率, ESC 返回)
            if mode == "crf":
                crf = ask("CRF 值 (0-51, 默认 23, ESC 返回): ", "23")
                if crf is None:
                    step = 2
                    continue
                if not re.fullmatch(r"\d+", crf) or not (0 <= int(crf) <= 51):
                    eprint(f"{C_RED}无效的 CRF 值: {crf}{C_RST}")
                    continue
                crf = str(int(crf))   # 去掉前导 0, 避免输出名出现 crf023
                param, tag = crf, f"crf{crf}"
            else:
                bitrate = ask("目标码率 (如 6M / 6000k, 默认 6M, ESC 返回): ", "6M")
                if bitrate is None:
                    step = 2
                    continue
                if not re.fullmatch(r"0*[1-9]\d*\s*[kKmM]?", bitrate):
                    eprint(f"{C_RED}无效的码率: {bitrate}{C_RST}")
                    continue
                bitrate = re.sub(r"\s+", "", bitrate)   # "6 M" 不是合法的 -b:v 值
                param, tag = bitrate, bitrate
            step = 4
        elif step == 4:   # 音频处理
            info = probe_audio_info(video)
            notes, options = audio_menu(info)
            i = pick("音频处理", ["← 返回上级", *options], header_fn=lambda: notes)
            if i < 0:
                return None
            if i == 0:
                step = 3
            else:
                audio = "copy" if i == 1 else "24bit"
                break

    # 输出放在视频所在目录, 文件名只用 basename, 避免路径里再嵌子目录
    video_dir = os.path.dirname(video)
    output_stem = os.path.splitext(os.path.basename(video))[0]
    # 与菜单使用同一次探测结果。转码为 FLAC 时使用 MKV，原样复制时使用 MP4。
    codec = info.get("codec")
    use_mkv = (audio == "24bit" or (bool(codec) and codec not in MP4_COPY_AUDIO_OK)
               or _positive_int(info.get("bits")) > 32)
    ext = "mkv" if use_mkv else "mp4"
    if subtitle:
        # 有字幕时把字幕名并入输出名, 避免同视频不同字幕的任务互相覆盖
        sub_stem = os.path.splitext(os.path.basename(subtitle))[0]
        output = os.path.join(video_dir, f"{output_stem}.{tag}.{sub_stem}.{ext}")
    else:
        output = os.path.join(video_dir, f"{output_stem}.{tag}.{ext}")
    return {"video": video, "subtitle": subtitle, "renderer": renderer,
            "mode": mode, "param": param, "audio": audio, "output": output,
            "accepted_warnings": warns}


# ---------------- 编码 ----------------

def _escape_ff_filter_path(path):
    """按 FFmpeg filtergraph 两级转义规则转义字幕路径."""
    # 第 1 级 (滤镜选项参数): \ : '
    s = path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    # 第 2 级 (filtergraph 语法): \ ' [ ] , ;
    s = s.replace("\\", "\\\\")
    for ch in ("'", "[", "]", ",", ";"):
        s = s.replace(ch, "\\" + ch)
    return s


MP4_COPY_AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "alac", "flac"}


def probe_audio_info(video):
    """读取源第一条音频流信息 (codec/channels/sample_rate); 无音频返回 {}."""
    if not shutil.which("ffprobe"):
        return {}
    cp = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name,channels,sample_rate,bits_per_raw_sample,bits_per_sample",
         "-of", "json", video],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if cp.returncode != 0:
        return {}
    try:
        streams = (json.loads(cp.stdout) or {}).get("streams") or []
    except ValueError:
        return {}
    if not streams:
        return {}
    st = streams[0]
    return {
        "codec": (st.get("codec_name") or "").strip(),
        "channels": st.get("channels") or 0,
        "sample_rate": st.get("sample_rate") or 0,
        # s32 可能只承载 24 位，AAC 的 fltp 也不代表源音频位深。
        "bits": _positive_int(st.get("bits_per_raw_sample")) or _positive_int(st.get("bits_per_sample")),
    }


# https://www.bilibili.com/blackboard/activity-m1vS5T9l2t.html
BILI_HIRES_CODECS = {
    "alac", "ape", "dts", "flac", "mlp", "mp4als", "als", "ralf",
    "shorten", "tak", "wavpack", "wmalossless", "pcm",
}
MIN_AUDIO_RATE = 48000
MIN_AUDIO_BITS = 24


def _positive_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _audio_spec(info):
    codec = info.get("codec", "")
    rate = _positive_int(info.get("sample_rate"))
    bits = _positive_int(info.get("bits"))
    accepted = codec in BILI_HIRES_CODECS or codec.startswith("pcm_")
    ready = accepted and rate >= MIN_AUDIO_RATE and bits >= MIN_AUDIO_BITS
    return rate, bits, ready


def audio_menu(info):
    """仅在仍需调整投稿规格时提供第二项，源采样率和位深均不下调。"""
    codec = info.get("codec")
    if not codec:
        return ["未检测到音轨或无法读取音轨信息"], ["复制音轨（源编码未知）"]

    rate, bits, ready = _audio_spec(info)
    current = f"{rate / 1000:g} kHz" if rate else "采样率未知"
    depth = f" {bits} bit" if bits else ""
    source = f"{codec.upper()}{depth} {current}"
    channels = info.get("channels")
    layout = f"{channels} 声道" if channels else "声道数未知"
    notes = [f"源音轨  {source} · {layout}"]
    target_rate = max(rate, MIN_AUDIO_RATE)
    target = f"FLAC {max(bits, MIN_AUDIO_BITS)} bit {target_rate / 1000:g} kHz"
    if bits > 32:
        # FLAC 最多保存 32 位，不要展示会丢失位深的选项。
        notes.append("源位深超过 FLAC 的 32 位上限，仅保留原音轨并封装到 MKV。")
        return notes, [f"复制音轨（保留 {codec.upper()}）"]

    if codec in MP4_COPY_AUDIO_OK:
        options = [f"复制音轨（保留 {codec.upper()}）"]
        notes.append("复制音轨时输出 MP4。" if ready or not rate else "复制音轨时输出 MP4，转为 FLAC 时输出 MKV。")
    else:
        options = ["复制音轨（自动转码为 FLAC）"]
        result = target if rate else "FLAC"
        notes.append(f"源编码未启用 MP4 直拷，将自动转为 {result} 并输出 MKV。")

    if ready:
        notes.append("源音轨已满足 B 站 Hi-Res 投稿规格，无需提升。")
    elif not rate:
        notes.append("无法确认源采样率，已跳过升采样选项。")
    else:
        if rate < MIN_AUDIO_RATE:
            notes.append("使用 SOXR 升采样至 48 kHz。")
        options.append(f"B 站 Hi-Res（{source} → {target}）")
    return notes, options


def _audio_args(task):
    # 队列中的文件可能变动，以编码时探测到的音轨为准。
    info = probe_audio_info(task["video"])
    codec = info.get("codec")
    rate, bits, _ = _audio_spec(info)
    if bits > 32:
        return ["-c:a", "copy"]
    if task["audio"] == "copy":
        if not codec or codec in MP4_COPY_AUDIO_OK:
            return ["-c:a", "copy"]
        log(f"!! 音频 {codec} 未启用 MP4 直拷，自动转为 FLAC")
        with lock:
            stderr_buf.append(f"音频 {codec} 已自动转为 FLAC")

    target = max(bits, MIN_AUDIO_BITS)
    args = []
    if 0 < rate < MIN_AUDIO_RATE:
        args += ["-af", f"aresample=resampler=soxr:osr={MIN_AUDIO_RATE},aformat=sample_fmts=s32p"]
    args += ["-c:a", "flac", "-sample_fmt:a", "s32", "-bits_per_raw_sample:a", str(target)]
    if target > 24:
        # FFmpeg 默认会把 32 位 FLAC 截成 24 位。
        args += ["-strict:a", "experimental"]
    return args


def _venc_args(task, vinfo=None):
    # 不传 -preset, 使用 x264 默认预设 (medium)
    venc = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    venc += ["-crf", task["param"]] if task["mode"] == "crf" else ["-b:v", task["param"]]
    if vinfo:
        if vinfo.get("color_space"):
            venc += ["-colorspace", vinfo["color_space"]]
        if vinfo.get("color_primaries"):
            venc += ["-color_primaries", vinfo["color_primaries"]]
        if vinfo.get("color_transfer"):
            venc += ["-color_trc", vinfo["color_transfer"]]
        if vinfo.get("color_range"):
            venc += ["-color_range", vinfo["color_range"]]
    return venc


def build_cmd(task, passno=None, passlog=None):
    """组装 ffmpeg (无字幕 / libass) 参数.
    passno=None -> 单遍(CRF)或 2-pass 第二遍; passno=1 -> 2-pass 第一遍(仅分析).
    passlog: 2-pass 日志路径, 放在输出文件之前避免 trailing option 警告."""
    v = task
    venc = _venc_args(v)
    vf = []
    if v["subtitle"]:
        ext = os.path.splitext(v["subtitle"])[1].lower()
        filt = "ass" if ext in (".ass", ".ssa") else "subtitles"
        vf = ["-vf", f"{filt}={_escape_ff_filter_path(v['subtitle'])}"]

    cmd = ["ffmpeg", "-y", "-i", v["video"]] + vf
    if passno == 1:
        cmd += ["-map", "0:v:0"] + venc + ["-pass", "1"]
        if passlog:
            cmd += ["-passlogfile", passlog]
        cmd += ["-an", "-f", "null", "/dev/null"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "0"] + venc + _audio_args(v)
        if passno == 2:
            cmd += ["-pass", "2"]
            if passlog:
                cmd += ["-passlogfile", passlog]
        if v["output"].lower().endswith(".mp4"):
            cmd += ["-movflags", "+faststart"]
        cmd += [v["output"]]
    return cmd


def build_vs_video_cmd(task, vinfo, out_path, passno=None, passlog=None):
    """VapourSynth 管道视频编码 (仅视频, -an), 音频另行单独处理后再混流."""
    venc = _venc_args(task, vinfo=vinfo)
    cmd = ["ffmpeg", "-y", "-f", "yuv4mpegpipe", "-i", "-", "-map", "0:v:0"] + venc
    if passno == 1:
        cmd += ["-pass", "1"]
        if passlog:
            cmd += ["-passlogfile", passlog]
        cmd += ["-an", "-f", "null", "/dev/null"]
    else:
        if passno == 2:
            cmd += ["-pass", "2"]
            if passlog:
                cmd += ["-passlogfile", passlog]
        cmd += ["-an", out_path]
    return cmd


def build_audio_extract_cmd(task, out_path):
    """从源单独抽取/编码音频 (不经 VapourSynth)."""
    aargs = _audio_args(task)
    return ["ffmpeg", "-y", "-i", task["video"], "-map", "0:a:0?", "-vn"] + aargs + [out_path]


def build_final_mux_cmd(task, video_tmp, audio_tmp):
    """把视频轨(直接 copy)与音频轨(直接 copy)混流成最终文件."""
    cmd = ["ffmpeg", "-y", "-i", video_tmp]
    if audio_tmp:
        cmd += ["-i", audio_tmp, "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "copy"]
    else:
        cmd += ["-map", "0:v:0", "-c:v", "copy"]
    cmd += ["-map_metadata", "0"]
    if task["output"].lower().endswith(".mp4"):
        cmd += ["-movflags", "+faststart"]
    cmd += [task["output"]]
    return cmd


AUTO_TMP_NAME = ".encode_tmp"


def _rm_files(paths):
    for f in paths:
        if not f:
            continue
        try:
            os.remove(f)
        except OSError:
            pass


def _rm_passlog(passlog):
    _rm_files((f"{passlog}-0.log", f"{passlog}-0.log.mbtree"))


def _rm_auto_tmpdir(workdir):
    """删除自动创建且已清空的 .encode_tmp (非空或用户指定的目录保持不动)."""
    if os.path.basename(workdir) == AUTO_TMP_NAME:
        try:
            os.rmdir(workdir)
        except OSError:
            pass


def _work_tmpdir(video):
    """2-pass 第一遍的 x264 .mbtree 文件极大 (1080p 长片约 12KB/帧, 两小时可达 3GB),
    而默认 /tmp 常是 tmpfs(占内存且容量约内存一半), 极易写满导致
    'ratecontrol_end: stats file could not be written to' 而编码失败。
    优先用 ENCODE_TMPDIR, 否则放在输出视频同盘目录的 .encode_tmp, 最后回退 /tmp。"""
    cands = []
    env = os.environ.get("ENCODE_TMPDIR")
    if env:
        cands.append(os.path.expanduser(env))
    vdir = os.path.dirname(os.path.abspath(video)) or "."
    cands.append(os.path.join(vdir, AUTO_TMP_NAME))
    cands.append(tempfile.gettempdir())
    for d in cands:
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except OSError:
            continue
    return tempfile.gettempdir()


def _prepare_vsfm_subtitle(sub_path, uid):
    """VSFilterMod 读取无 BOM 的 UTF-8 字幕会按 ANSI 解码导致中文/日文乱码.
    若检测到无 BOM 的含非 ASCII 的 UTF-8 文件, 在原目录生成带 BOM 的临时副本(保留 \\1img 等相对路径)."""
    try:
        with open(sub_path, "rb") as f:
            raw = f.read()
    except OSError:
        return sub_path, None

    if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
        return sub_path, None
    try:
        raw.decode("ascii")
        return sub_path, None
    except UnicodeDecodeError:
        pass
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return sub_path, None

    sub_abs = os.path.abspath(sub_path)
    sub_dir = os.path.dirname(sub_abs)
    ext = os.path.splitext(sub_abs)[1]
    tmp_name = f".encode_vsfm_{uid}{ext}"
    for cand_dir in (sub_dir, tempfile.gettempdir()):
        cand = os.path.join(cand_dir, tmp_name)
        try:
            with open(cand, "wb") as f:
                f.write(b"\xef\xbb\xbf" + raw)
            log(f"检测到无 BOM 的 UTF-8 字幕, 已生成临时 BOM 副本: {cand}")
            return cand, cand
        except OSError:
            continue
    return sub_path, None


def _log_keep_passlog(passlog, workdir, vpy_path=None):
    """第二遍(mux 或编码)失败时, 保留分析缓存并打印重跑所需路径, 避免白跑第一遍."""
    log("!! 第二遍(mux/编码)失败, 已保留第一遍分析缓存以便重跑 (未删除):")
    log(f"   passlog: {passlog}-0.log / {passlog}-0.log.mbtree")
    if vpy_path:
        log(f"   vpy    : {vpy_path}")
    log(f"   workdir: {workdir}")
    log("   重跑: 用同一 passlog 跑 -pass 2, 并修正音频 (如 pcm_bluray 需转 FLAC)")


def _encode_one_vsfm(task):
    """使用 VapourSynth + VSFilterMod 执行单个压制任务."""
    vs_env = detect_vs_env()
    if not vs_env["available"]:
        log(f"!! VapourSynth / VSFilterMod 不可用: {vs_env['reason']}")
        return 1

    sequential = (vs_env["source"] == "ffmpeg")
    vinfo = probe_video(task["video"], need_frame_count=sequential)
    log(f"VSFilterMod 模式: source={vs_env['source']} video={vinfo['width']}x{vinfo['height']} "
        f"fps={vinfo['fps_num']}/{vinfo['fps_den']} vfr={vinfo['is_vfr']}")

    uid = f"{os.getpid()}-{int(time.time() * 1000)}"
    # 2-pass 的 .mbtree 可能达数 GB, 必须放在磁盘而不是 /tmp(tmpfs), 见 _work_tmpdir
    workdir = _work_tmpdir(task["video"])
    vpy_path = os.path.join(workdir, f"encode_vs_{uid}.vpy")
    cache_path = os.path.join(workdir, f"encode_vs_{uid}.index")
    passlog = os.path.join(workdir, f"ffmpeg2pass-{uid}")
    video_tmp = os.path.join(workdir, f"video_{uid}.mkv")
    info = probe_audio_info(task["video"])
    if info.get("codec"):
        if (_positive_int(info.get("bits")) > 32 or
                (task["audio"] == "copy" and info["codec"] in MP4_COPY_AUDIO_OK)):
            audio_tmp = os.path.join(workdir, f"audio_{uid}.mka")
        else:
            audio_tmp = os.path.join(workdir, f"audio_{uid}.flac")
    else:
        audio_tmp = None
    effective_sub, tmp_bom_sub = _prepare_vsfm_subtitle(task["subtitle"], uid)
    task_for_vpy = dict(task, subtitle=effective_sub)

    two_pass = task["mode"] == "2pass"
    total = 4 if two_pass else 3
    keep = False
    try:
        write_vpy_script(task_for_vpy, vs_env, vinfo, vpy_path, cache_path)
        # 1) 仅视频编码 (不碰音频)
        if two_pass:
            log("[1/4] 第一遍 (VapourSynth + VSFilterMod 分析)...")
            rc = run_vs_ffmpeg(
                vpy_path,
                build_vs_video_cmd(task, vinfo, video_tmp, passno=1, passlog=passlog),
                sequential=sequential,
            )
            if rc != 0:
                return rc
            log("[2/4] 第二遍 (仅视频编码)...")
            rc = run_vs_ffmpeg(
                vpy_path,
                build_vs_video_cmd(task, vinfo, video_tmp, passno=2, passlog=passlog),
                sequential=sequential,
            )
        else:
            log("[1/3] 视频编码 (CRF)...")
            rc = run_vs_ffmpeg(
                vpy_path,
                build_vs_video_cmd(task, vinfo, video_tmp),
                sequential=sequential,
            )
        # 用户退出导致的中断不保留临时文件 (任务已被主动丢弃)
        if rc != 0:
            if two_pass and not stop_event.is_set():
                # 仅 2-pass 有值得保留的第一遍分析缓存; CRF 失败只剩半截视频, 直接清理
                keep = True
                _log_keep_passlog(passlog, workdir, vpy_path)
            return rc
        # 2) 单独抽取/编码音频 (不经 VapourSynth)
        if audio_tmp:
            log(f"[{total - 1}/{total}] 抽取并编码音频 (独立于视频)...")
            rc = run_ffmpeg(build_audio_extract_cmd(task, audio_tmp))
            if rc != 0:
                if not stop_event.is_set():
                    keep = True
                    log(f"!! 音频处理失败, 已保留视频与音频临时文件: {workdir}")
                return rc
        # 3) 视频/音频 copy 混流
        log(f"[{total}/{total}] 混流 (video copy + audio copy)...")
        rc = run_ffmpeg(build_final_mux_cmd(task, video_tmp, audio_tmp))
        if rc != 0 and not stop_event.is_set():
            keep = True
            log(f"!! 混流失败, 已保留视频/音频临时文件: {workdir}")
        return rc
    finally:
        if not keep:
            _rm_passlog(passlog)
            _rm_files((tmp_bom_sub, vpy_path, video_tmp, audio_tmp))
            # 索引缓存: ffms2/lsmas 写单个文件 (可能追加 .lwi 等后缀), BestSource 默认
            # 在 cachepath 下建目录树。目录名常含 [字幕组] 方括号, 必须 glob.escape。
            for extra in glob.glob(glob.escape(cache_path) + "*"):
                if os.path.isdir(extra) and not os.path.islink(extra):
                    shutil.rmtree(extra, ignore_errors=True)
                else:
                    _rm_files((extra,))
            _rm_auto_tmpdir(workdir)


def encode_one(task):
    """执行单个任务 (后台线程调用), 返回退出码."""
    sub = task.get("subtitle")
    if sub and os.path.splitext(sub)[1].lower() in (".ass", ".ssa"):
        changed = False
        accepted = task.get("accepted_warnings")
        for lvl, msg in inspect_ass_subtitle(sub, task.get("renderer", "vsfm")):
            log(f"[字幕预检/{lvl}] {os.path.basename(sub)}: {msg}")
            if lvl == "warn":
                with lock:
                    stderr_buf.extend(("预检警告: " + msg).splitlines())
                if accepted is not None and msg not in accepted:
                    changed = True
        if changed:
            msg = "排队后出现新的字幕预检警告，已跳过本任务，请检查后重新入队"
            log(msg)
            with lock:
                stderr_buf.append(msg)
            return 1
    if sub and task.get("renderer") == "vsfm":
        return _encode_one_vsfm(task)
    if task["mode"] == "2pass":
        workdir = _work_tmpdir(task["video"])
        passlog = os.path.join(workdir, f"ffmpeg2pass-{os.getpid()}")
        log("[1/2] 第一遍 (分析, 含字幕烧录)...")
        rc = run_ffmpeg(build_cmd(task, passno=1, passlog=passlog))
        if rc == 0:
            log("[2/2] 第二遍 (编码)...")
            rc = run_ffmpeg(build_cmd(task, passno=2, passlog=passlog))
            if rc != 0 and not stop_event.is_set():
                _log_keep_passlog(passlog, workdir)
                return rc
        _rm_passlog(passlog)
        _rm_auto_tmpdir(workdir)
        return rc
    return run_ffmpeg(build_cmd(task))


# ---------------- 主程序 ----------------

def enqueue(task):
    """把任务加入队列并打印提示 (输出名与待处理任务重复时给出警告)."""
    with lock:
        queued = pending + ([current] if current else [])
        dup = any(x["output"] == task["output"] for x in queued)
        pending.append(task)
    rdesc = f" [{task['renderer']}]" if task.get("subtitle") else ""
    log(f"加入队列: {task['output']}{rdesc}")
    if dup:
        print(f"\n{C_RED}⚠ 输出名重复, 后面的任务会覆盖前面的文件!{C_RST}")
    print(f"\n{C_GRN}▶ 已加入队列: {task['output']}{rdesc}{C_RST}")


def parse_args(argv):
    """解析命令行预填参数; 无参数返回 None, 参数有误返回 False(已打印错误)."""
    if not argv:
        return None
    prog = os.path.basename(sys.argv[0])
    usage = f"用法: python3 {prog} [<视频文件> [<字幕文件>]]  (字幕传 - 表示无字幕)"
    if len(argv) > 2:
        eprint(f"{C_RED}{usage}{C_RST}")
        return False
    video = argv[0]
    if not os.path.isfile(video):
        eprint(f"{C_RED}视频文件不存在: {video}{C_RST}")
        return False
    subtitle = argv[1] if len(argv) > 1 else ""
    if subtitle.lower() in ("-", "none", "无字幕"):
        subtitle = ""
    if subtitle and not os.path.isfile(subtitle):
        eprint(f"{C_RED}字幕文件不存在: {subtitle}{C_RST}")
        return False
    if subtitle and not subtitle.lower().endswith(tuple(f".{e}" for e in SUB_EXTS)):
        eprint(f"{C_RED}不支持的字幕格式: {subtitle} (支持 {' / '.join(SUB_EXTS)}){C_RST}")
        return False
    return video, subtitle


def check_subtitles(argv):
    import argparse
    parser = argparse.ArgumentParser(prog="encode --check", description="仅检查 ASS/SSA 特效、资源和字体，不压制")
    parser.add_argument("--renderer", choices=("vsfm", "libass"), default="vsfm")
    parser.add_argument("subtitles", nargs="*", metavar="字幕.ass", help="不指定文件时检查当前目录的 ASS/SSA")
    args = parser.parse_args(argv)
    if not args.subtitles:
        args.subtitles = sorted(name for name in os.listdir(".")
                                if not name.startswith(".") and name.lower().endswith((".ass", ".ssa"))
                                and os.path.isfile(name))
        if not args.subtitles:
            print("[warn] 当前目录没有 ASS/SSA 字幕")
            return 1
    failed = False
    if args.renderer == "vsfm":
        env = detect_vs_env()
        if not env["available"]:
            print("[warn] [环境] VSFilterMod 不可用:", env["reason"])
            failed = True
        else:
            print("[info] VSFilterMod / TextSubMod 可用")
    else:
        filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                                 capture_output=True, text=True)
        if filters.returncode or not re.search(r"(?m)^\s*\S+\s+ass\s+V->V", filters.stdout):
            print("[warn] [环境] FFmpeg 缺少 libass 的 ass 滤镜")
            failed = True
        else:
            print("[info] FFmpeg / libass 可用")
    for path in args.subtitles:
        print(f"---- {path} ----")
        if not path.lower().endswith((".ass", ".ssa")) or not os.path.isfile(path):
            print("[warn] [文件] 请选择存在的 .ass 或 .ssa 文件")
            failed = True
            continue
        issues = inspect_ass_subtitle(path, args.renderer)
        for level, message in issues:
            print(f"[{level}] {message}")
        count = sum(level == "warn" for level, _ in issues)
        print(f"预检完成，{count} 条警告")
        failed |= bool(count)
    return int(failed)


def main():
    if sys.argv[1:] in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    if not shutil.which("ffmpeg"):
        eprint(f"{C_RED}未找到 ffmpeg, 请先安装{C_RST}")
        return 1
    if sys.argv[1:2] == ["--check"]:
        return check_subtitles(sys.argv[2:])
    preset = parse_args(sys.argv[1:])
    if preset is False:
        return 2
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        eprint(f"{C_RED}交互菜单需要在终端中运行 (stdin/stdout 不是 tty){C_RST}")
        return 1
    vs_env = detect_vs_env()
    if vs_env["available"]:
        log(f"VapourSynth + VSFilterMod 已就绪 (source={vs_env['source']}, plugin={vs_env['vsfm_plugin'] or 'autoload'})")
    else:
        log(f"VapourSynth + VSFilterMod 不可用: {vs_env['reason']}")
    wt = threading.Thread(target=worker, daemon=True)
    wt.start()

    def build_menu():
        with lock:
            busy = bool(pending or current)
            npend = len(pending)
        m = ["添加压制任务"]
        if busy or paused.is_set():
            m.append("继续处理" if paused.is_set() else "暂停处理")
        if npend:
            m.append("清空待处理")
        m.append("退出")
        return m

    try:
        # 命令行预填了视频/字幕: 先走完剩余交互 (渲染器/编码模式/参数/音频) 并入队
        if preset:
            t = make_task(*preset)
            if t:
                enqueue(t)
        while True:
            # 动态菜单: 每次重绘重算, 任务跑完后选项立即更新为 [添加, 退出]
            i = pick("主菜单", build_menu, header_fn=status_lines)
            if i < 0:
                break
            menu = build_menu()
            choice = menu[i] if i < len(menu) else "退出"
            if choice == "退出":
                with lock:
                    active = bool(pending or current)
                if active:
                    if pick("队列仍有任务在跑/待处理, 退出将终止当前任务并丢弃队列", ["取消", "退出"]) != 1:
                        continue
                break
            if choice == "添加压制任务":
                t = make_task()
                if t:
                    enqueue(t)
            elif choice == "暂停处理":
                paused.set()
                log("已暂停 (当前任务会继续跑完)")
            elif choice == "继续处理":
                paused.clear()
                log("已继续")
            elif choice == "清空待处理":
                if pick("确认清空全部待处理任务?", ["取消", "清空"]) == 1:
                    with lock:
                        n = len(pending)
                        pending.clear()
                    log(f"清空待处理: 移除 {n} 个")
    except KeyboardInterrupt:
        print("\n已取消")
    finally:
        stop_event.set()
        with lock:
            active_procs = list(procs)
        _terminate_procs(active_procs)
        wt.join(timeout=5)   # 等 worker 清理临时文件
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
