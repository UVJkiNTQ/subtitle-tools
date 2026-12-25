#!/usr/bin/env python3
"""
hardsub_patch_avs.py - 视频区段替换核心模块（AVS / RAW+字幕）

核心设计（避免接缝卡顿与音画不同步）：
- 音频不拆分：替换区间与原片等长，整条原音频直接 copy 封装，接缝零偏移
- 多区段批处理：支持一次传入多组替换区间，自动关键帧对齐、重叠合并、单次扫描与单次封装
- 参数对齐原片：保留精确分数帧率（CFR）、精确分段帧数、profile/level/pix_fmt/色彩/SAR
- 高速单次探测：通过 ffprobe packet 元数据单次扫描获取关键帧与精确帧数，并自动检测 GOP
- 自动 AVS 渲染：显式加载 LSMASHSource + VSFilterMod（TextSubMod），通过 Trim 随机寻址提速
- 绿色便携兼容：优先加载程序自带 runtime/ 中的 FFmpeg、AviSynth.dll 与插件，兼容中文路径
- 编码器增强：支持 libx264 / libx265 / h264_nvenc / hevc_nvenc / h264_qsv / hevc_qsv 与实时进度回调
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from fractions import Fraction
from typing import Any, Callable


class PatchCancelledError(RuntimeError):
    """用户主动取消处理任务时抛出。"""


ProgressCallback = Callable[[float, str, str], None]

_RE_FFMPEG_FRAME = re.compile(r'frame=\s*(\d+)')
_RE_FFMPEG_SPEED = re.compile(r'speed=\s*([^\s]+)')
_RE_LWI_PERCENT = re.compile(r'Creating lwi index file\s+(\d+)%')


# ==================== 运行环境与绿色便携目录探测 ====================


def _subprocess_creationflags() -> int:
    """返回 Windows 下隐藏子进程控制台窗口的创建标志。"""
    if os.name == 'nt':
        return getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    return 0


def get_app_dirs() -> list[str]:
    """返回程序根目录列表（PyInstaller 打包后的 exe 目录优先于源码目录）。"""
    dirs: list[str] = []
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        dirs.append(exe_dir)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in dirs:
        dirs.append(script_dir)
    return dirs


def get_portable_runtime_dirs() -> list[str]:
    """返回程序自带的绿色便携运行目录列表（按优先级排序，仅包含已存在目录）。"""
    dirs: list[str] = []
    for base in get_app_dirs():
        for sub in ('runtime', 'bin', 'plugins64+', 'plugins64', 'plugins', ''):
            path = os.path.join(base, sub) if sub else base
            if os.path.isdir(path) and path not in dirs:
                dirs.append(path)
    return dirs


def is_portable_path(path: str | None) -> bool:
    """判断给定路径是否位于程序自带目录内（用于区分内置绿色版与系统环境）。"""
    if not path:
        return False
    abs_path = os.path.normcase(os.path.abspath(path))
    for base in get_app_dirs():
        abs_base = os.path.normcase(os.path.abspath(base))
        if abs_path == abs_base or abs_path.startswith(abs_base + os.sep):
            return True
    return False


def find_ffmpeg_tool(tool_name: str) -> str | None:
    """查找 ffmpeg/ffprobe 可执行文件（优先绿色 runtime 目录，回退系统 PATH）。"""
    exe_name = f'{tool_name}.exe' if os.name == 'nt' else tool_name
    for directory in get_portable_runtime_dirs():
        candidate = os.path.join(directory, exe_name)
        if os.path.isfile(candidate):
            return candidate
    return shutil.which(tool_name)


def find_avisynth_dll() -> str | None:
    """查找 AviSynth.dll（优先绿色 runtime 目录，回退 Windows System32）。"""
    for directory in get_portable_runtime_dirs():
        for name in ('AviSynth.dll', 'avisynth.dll'):
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                return candidate
    if os.name == 'nt':
        sys_dll = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'AviSynth.dll')
        if os.path.isfile(sys_dll):
            return sys_dll
    return None


def check_avs_available() -> bool:
    """检查 AviSynth(+) 运行环境是否可用（支持绿色 runtime/AviSynth.dll 与系统安装版）。"""
    if os.name != 'nt':
        return False

    # 1. 优先验证绿色内置 AviSynth.dll
    avs_dll = find_avisynth_dll()
    if avs_dll and is_portable_path(avs_dll):
        dll_dir = os.path.dirname(avs_dll)
        dir_handle = None
        try:
            if hasattr(os, 'add_dll_directory'):
                dir_handle = os.add_dll_directory(dll_dir)
            ctypes.windll.LoadLibrary(avs_dll)
            return True
        except OSError:
            pass
        finally:
            if dir_handle is not None:
                try:
                    dir_handle.close()
                except Exception:
                    pass

    # 2. 尝试加载系统 AviSynth.dll
    try:
        ctypes.windll.LoadLibrary('avisynth')
        return True
    except OSError:
        pass

    # 3. 检查 Windows 注册表兜底
    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for subkey in (r'SOFTWARE\AviSynth', r'SOFTWARE\WOW6432Node\AviSynth'):
                try:
                    with winreg.OpenKey(root, subkey):
                        return True
                except OSError:
                    continue
    except ImportError:
        pass

    return False


def _build_subprocess_env() -> dict[str, str]:
    """将内置绿色 runtime 目录前置到子进程 PATH，确保优先加载绿色 AviSynth.dll 与运行库。"""
    env = os.environ.copy()
    portable_dirs = get_portable_runtime_dirs()
    if portable_dirs:
        old_path = env.get('PATH', '')
        env['PATH'] = os.pathsep.join(portable_dirs + ([old_path] if old_path else []))
    return env


def check_ffmpeg() -> tuple[str, str]:
    """检查 ffmpeg 与 ffprobe 是否可用，返回两者的可执行文件路径。"""
    ffmpeg_path = find_ffmpeg_tool('ffmpeg')
    ffprobe_path = find_ffmpeg_tool('ffprobe')
    missing = [name for name, path in (('ffmpeg', ffmpeg_path), ('ffprobe', ffprobe_path)) if not path]
    if missing:
        raise RuntimeError(
            f"未找到 {' / '.join(missing)}，请将其放入程序 runtime 目录或加入系统 PATH。"
        )
    assert ffmpeg_path and ffprobe_path
    return ffmpeg_path, ffprobe_path


# ==================== 时间、帧率与视频元信息解析 ====================


def parse_time(value: int | float | str) -> float:
    """
    解析时间输入为秒数。

    支持格式：纯秒数（如 83.5）、mm:ss.ms（如 01:23.5）、hh:mm:ss.ms（如 0:01:23.50）。
    """
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        raise ValueError('时间不能为空')
    if ':' in text:
        parts = text.split(':')
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        if len(parts) == 2:
            minutes, seconds = parts
            return int(minutes) * 60 + float(seconds)
        raise ValueError(f'无法解析时间格式：{text}')
    return float(text)


def format_timestamp(seconds: float) -> str:
    """将秒数格式化为 H:MM:SS.ms（保留 2 位小数）。"""
    total = max(0.0, float(seconds))
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total % 60
    return f'{hours}:{minutes:02d}:{secs:05.2f}'


def parse_fps_fraction(rate: str | None) -> Fraction | None:
    """将 '24000/1001' 等帧率字符串解析为 Fraction，无效时返回 None。"""
    if not rate or rate in ('0/0', 'N/A'):
        return None
    try:
        frac = Fraction(rate)
        return frac if frac > 0 else None
    except (ValueError, ZeroDivisionError):
        try:
            val = float(rate)
            return Fraction(val).limit_denominator(100000) if val > 0 else None
        except (ValueError, TypeError):
            return None


def run_ffprobe_json(args: list[str]) -> dict[str, Any]:
    """执行 ffprobe 并解析 JSON 输出（强制 UTF-8，隐藏控制台黑框）。"""
    ffprobe_bin = find_ffmpeg_tool('ffprobe') or 'ffprobe'
    cmd = [ffprobe_bin, '-v', 'error'] + args
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=_build_subprocess_env(),
        creationflags=_subprocess_creationflags(),
    )
    if result.returncode != 0:
        raise RuntimeError(f'ffprobe 失败：{result.stderr.strip()}')
    return json.loads(result.stdout)


def probe_video(path: str) -> tuple[dict[str, Any], float]:
    """
    单次 ffprobe 读取视频流参数、容器时长、估算码率与音频流数量。

    Returns:
        (stream, duration): 附带 _fps / _fps_frac / _fps_str / _duration / _audio_count 的视频流字典与时长（秒）。
    """
    info = run_ffprobe_json([
        '-hide_banner',
        '-show_entries',
        'stream=index,codec_type,codec_name,width,height,pix_fmt,bit_rate,profile,level,'
        'r_frame_rate,avg_frame_rate,time_base,sample_aspect_ratio,'
        'color_range,color_space,color_transfer,color_primaries,nb_frames',
        '-show_entries', 'format=duration,bit_rate,start_time',
        '-of', 'json',
        path,
    ])
    streams = info.get('streams', [])
    video_streams = [s for s in streams if s.get('codec_type') == 'video']
    if not video_streams:
        raise RuntimeError(f'输入文件中未找到视频流：{path}')

    stream = dict(video_streams[0])
    audio_streams = [s for s in streams if s.get('codec_type') == 'audio']
    fmt = info.get('format', {})
    duration_raw = fmt.get('duration') or stream.get('duration')
    if duration_raw is None:
        raise RuntimeError(f'无法获取视频时长：{path}')
    duration = float(duration_raw)

    # 优先保留精确分数帧率（如 24000/1001），避免转小数后产生长视频时间漂移
    fps_frac = parse_fps_fraction(stream.get('avg_frame_rate')) or parse_fps_fraction(stream.get('r_frame_rate'))
    r_frac = parse_fps_fraction(stream.get('r_frame_rate'))
    if fps_frac and r_frac and abs(float(fps_frac) - float(r_frac)) < 0.01:
        fps_frac = r_frac
    if fps_frac is None:
        fps_frac = Fraction(25, 1)

    # MKV 等容器常缺少单流 bit_rate，尝试用容器总码率扣除音频码率估算
    if not stream.get('bit_rate') or not str(stream.get('bit_rate')).isdigit():
        fmt_br = fmt.get('bit_rate')
        if fmt_br and str(fmt_br).isdigit() and int(fmt_br) > 0:
            audio_br = sum(
                int(a['bit_rate']) for a in audio_streams
                if a.get('bit_rate') and str(a['bit_rate']).isdigit()
            )
            stream['_estimated_bit_rate'] = str(max(100_000, int(fmt_br) - audio_br))

    stream['_fps'] = float(fps_frac)
    stream['_fps_frac'] = fps_frac
    stream['_fps_str'] = f'{fps_frac.numerator}/{fps_frac.denominator}'
    stream['_duration'] = duration
    # 容器起始时间（TS/M2TS 常不为 0）。ffmpeg 的 -ss 与播放器时间都以它为零点，
    # 而 ffprobe 的 packet 时间戳是绝对值，规划分段前需要扣除。
    try:
        stream['_start_time'] = float(fmt.get('start_time') or 0.0)
    except (ValueError, TypeError):
        stream['_start_time'] = 0.0
    stream['_audio_count'] = len(audio_streams)
    return stream, duration


def check_raw_compatibility(input_stream: dict[str, Any], raw_video: str) -> list[str]:
    """检查 RAW 源片与输入成品视频的分辨率、帧率一致性，返回告警列表。"""
    warnings: list[str] = []
    try:
        raw_stream, _ = probe_video(raw_video)
    except Exception as exc:
        warnings.append(f'无法探测 RAW 源片信息：{exc}')
        return warnings

    in_res = (input_stream.get('width'), input_stream.get('height'))
    raw_res = (raw_stream.get('width'), raw_stream.get('height'))
    if all(in_res) and all(raw_res) and in_res != raw_res:
        warnings.append(
            f'警告：RAW 分辨率 ({raw_res[0]}x{raw_res[1]}) 与原片 ({in_res[0]}x{in_res[1]}) 不一致，拼接可能导致花屏或播放异常！'
        )

    in_fps = float(input_stream.get('_fps') or 0)
    raw_fps = float(raw_stream.get('_fps') or 0)
    if in_fps > 0 and raw_fps > 0 and abs(in_fps - raw_fps) > 0.05:
        warnings.append(
            f'警告：RAW 帧率 ({raw_fps:.3f}fps) 与原片 ({in_fps:.3f}fps) 差异较大，已自动按原片帧率强制 CFR 对齐。'
        )
    return warnings


def probe_video_packets(
    path: str,
    time_offset: float = 0.0,
    info: dict[str, Any] | None = None,
) -> tuple[list[float], list[float]]:
    """
    仅读取视频流 packet 元数据（不解码视频帧），一次性获取全部帧 PTS 与关键帧 PTS。

    Args:
        time_offset: 容器起始时间，从全部时间戳中扣除，使结果与 ffmpeg -ss / 播放器时间同一零点。
        info: 可选输出字典；检测到 open-GOP（关键帧之后解码、却排在它之前显示的帧）时写入
              info['open_gop'] = True。

    Returns:
        (all_pts, kf_times): 升序排列的全部视频帧时间戳列表与关键帧时间戳列表（秒）。
    """
    data = run_ffprobe_json([
        '-select_streams', 'v:0',
        '-show_entries', 'packet=pts_time,dts_time,flags',
        '-of', 'json',
        path,
    ])
    all_pts: list[float] = []
    kf_times: list[float] = []
    last_kf: float | None = None
    open_gop = False
    for pkt in data.get('packets', []):   # ffprobe 按解码顺序输出
        t_raw = pkt.get('pts_time') or pkt.get('dts_time')
        if t_raw is None or t_raw == 'N/A':
            continue
        try:
            ts = float(t_raw) - time_offset
        except (ValueError, TypeError):
            continue
        all_pts.append(ts)
        if 'K' in (pkt.get('flags') or ''):
            kf_times.append(ts)
            last_kf = ts
        elif last_kf is not None and ts < last_kf - 1e-6:
            open_gop = True
    if info is not None:
        info['open_gop'] = open_gop
    all_pts.sort()
    kf_times.sort()
    return all_pts, kf_times


def detect_gop_size(kf_times: list[float], fps: float) -> int:
    """
    根据关键帧时间间隔估算固定 GOP 大小（帧数）。

    若关键帧数量不足或间隔波动超过 50%（动态场景切换 GOP），返回 0。
    """
    if not kf_times or len(kf_times) < 3:
        return 0

    intervals = [
        kf_times[i] - kf_times[i - 1]
        for i in range(1, min(len(kf_times), 11))
        if kf_times[i] - kf_times[i - 1] > 0
    ]
    if not intervals:
        return 0

    min_interval = min(intervals)
    max_interval = max(intervals)
    if min_interval > 0 and max_interval > min_interval * 1.5:
        return 0

    avg_interval = sum(intervals) / len(intervals)
    return max(1, round(avg_interval * fps))


def find_keyframe_bounds(kf_times: list[float], start: float, end: float, duration: float) -> tuple[float, float]:
    """将目标替换区间向外对齐到最近关键帧：seek_start <= start 且 seek_end >= end。"""
    seek_start = 0.0
    for ts in kf_times:
        if ts <= start + 1e-6:
            seek_start = ts
        else:
            break

    seek_end = duration
    for ts in reversed(kf_times):
        if ts >= end - 1e-6:
            seek_end = ts
        else:
            break

    if seek_start >= seek_end:
        print('警告：关键帧间距过大，将重压整个视频。')
        return 0.0, duration
    return seek_start, seek_end


def plan_segments(
    intervals: list[tuple[float, float]],
    kf_times: list[float],
    all_pts: list[float],
    duration: float,
    fps: float,
) -> tuple[list[dict[str, Any]], int, list[tuple[float, float]]]:
    """
    将多组用户区间对齐到关键帧、自动合并重叠/相邻区间，并生成覆盖全片的精确分段计划。

    Returns:
        (segments, total_frames, merged_encode_bounds)
        其中 segments 中每个元素为:
        {
            'kind': 'copy' | 'encode',
            'start_time': float,
            'end_time': float,
            'start_frame': int,
            'frame_count': int,
            'is_tail': bool,
        }
    """
    eps = 0.5 / max(fps, 1.0)

    # 1. 对齐到关键帧并排序合并重叠/相邻区间
    aligned = sorted(find_keyframe_bounds(kf_times, s, e, duration) for s, e in intervals)
    merged: list[tuple[float, float]] = []
    for s, e in aligned:
        if not merged or s > merged[-1][1] + eps:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))

    # 2. 基于实际 PTS 计算总帧数与每个时间边界对应的精确帧索引
    total_frames = len(all_pts) if all_pts else max(1, round(duration * fps))

    def _frame_index_at(ts: float) -> int:
        if ts <= eps:
            return 0
        if ts >= duration - max(0.01, eps):
            return total_frames
        if all_pts:
            # 统计严格早于 ts（带半帧容差）的帧数量，与关键帧位置精确对应
            return sum(1 for p in all_pts if p < ts - eps)
        return max(0, min(total_frames, round(ts * fps)))

    # 3. 构造交替的 copy / encode 分段列表，保证所有段 frame_count 之和严格等于 total_frames
    segments: list[dict[str, Any]] = []
    cursor_time = 0.0
    cursor_frame = 0

    for enc_start, enc_end in merged:
        f_start = max(cursor_frame, _frame_index_at(enc_start))
        f_end = max(f_start + 1, _frame_index_at(enc_end))
        f_end = min(total_frames, f_end)

        if f_start > cursor_frame:
            segments.append({
                'kind': 'copy',
                'start_time': cursor_time,
                'end_time': enc_start,
                'start_frame': cursor_frame,
                'frame_count': f_start - cursor_frame,
                'is_tail': False,
            })

        if f_end > f_start:
            segments.append({
                'kind': 'encode',
                'start_time': enc_start,
                'end_time': enc_end,
                'start_frame': f_start,
                'frame_count': f_end - f_start,
                'is_tail': f_end >= total_frames,
            })

        cursor_time = enc_end
        cursor_frame = f_end

    if cursor_frame < total_frames:
        segments.append({
            'kind': 'copy',
            'start_time': cursor_time,
            'end_time': duration,
            'start_frame': cursor_frame,
            'frame_count': total_frames - cursor_frame,
            'is_tail': True,
        })

    return segments, total_frames, merged


# ==================== 编码参数构造 ====================


_H264_PROFILE = {
    'constrained baseline': 'baseline',
    'baseline': 'baseline',
    'main': 'main',
    'high': 'high',
    'high 10': 'high10',
    'high 4:2:2': 'high422',
    'high 4:4:4 predictive': 'high444',
}
_HEVC_PROFILE = {
    'main': 'main',
    'main 10': 'main10',
    'main still picture': 'mainstillpicture',
}
_NVENC_PRESET_MAP = {
    'ultrafast': 'p1',
    'superfast': 'p2',
    'veryfast': 'p2',
    'faster': 'p3',
    'fast': 'p4',
    'medium': 'p5',
    'slow': 'p6',
    'slower': 'p6',
    'veryslow': 'p7',
}


def _level_str(level: Any) -> str | None:
    """将 ffprobe 返回的整型 level（如 41）转换为编码器参数字符串（如 '4.1'）。"""
    try:
        lv = int(level)
    except (ValueError, TypeError):
        return None
    if lv <= 0:
        return None
    return f'{lv // 10}.{lv % 10}'


def _hevc_level_str(level: Any) -> str | None:
    """ffprobe 的 HEVC level 是 general_level_idc (= 30 × level)，如 120 → 4.0、153 → 5.1。"""
    try:
        lv = int(level)
    except (ValueError, TypeError):
        return None
    if lv <= 0:
        return None
    return f'{lv // 30}.{(lv % 30) // 3}'


def _color_args(stream: dict[str, Any]) -> list[str]:
    """提取原片色彩空间、传输特性、色域与色阶范围参数。"""
    args: list[str] = []
    mapping = {
        'color_space': '-colorspace',
        'color_transfer': '-color_trc',
        'color_primaries': '-color_primaries',
        'color_range': '-color_range',
    }
    for key, flag in mapping.items():
        val = stream.get(key)
        if val and val not in ('unknown', 'reserved', 'unspecified'):
            args += [flag, val]
    return args


def _sar(stream: dict[str, Any]) -> str | None:
    """提取非 1:1 的采样宽高比（SAR）。"""
    sar = stream.get('sample_aspect_ratio')
    if not sar or sar in ('0:1', 'N/A', '1:1'):
        return None
    return sar


def _encoder_codec_name(encoder: str | None) -> str:
    """将编码器名称归一化为对应编码格式名（用于与原片编码一致性校验）。"""
    enc = (encoder or '').lower()
    if '265' in enc or 'hevc' in enc:
        return 'hevc'
    if '264' in enc:
        return 'h264'
    if 'mpeg4' in enc:
        return 'mpeg4'
    if 'av1' in enc:
        return 'av1'
    return enc


def _merge_codec_params(args: list[str], flag: str, extra_tokens: list[str]) -> list[str]:
    """当额外参数包含相同 -x264-params / -x265-params 时，以 ':' 合并避免互相覆盖。"""
    if flag not in args or flag not in extra_tokens:
        return args + extra_tokens

    idx_a = args.index(flag)
    idx_e = extra_tokens.index(flag)
    if idx_a + 1 < len(args) and idx_e + 1 < len(extra_tokens):
        merged = list(args)
        merged[idx_a + 1] = f'{args[idx_a + 1]}:{extra_tokens[idx_e + 1]}'
        rest = extra_tokens[:idx_e] + extra_tokens[idx_e + 2:]
        return merged + rest
    return args + extra_tokens


def build_encoder_args(
    stream: dict[str, Any],
    encoder: str | None = None,
    preset: str = 'fast',
    crf: str | float | None = None,
    extra: str | None = None,
    gop: int = 0,
) -> list[str]:
    """构造与原片尽量对齐的视频编码参数列表（支持软件 x264/x265 及硬件 NVENC/QSV）。"""
    if crf in (None, ''):
        crf = None
    codec = (stream.get('codec_name') or 'h264').lower()
    if not encoder:
        encoder = {'h264': 'libx264', 'hevc': 'libx265', 'mpeg4': 'mpeg4'}.get(codec, 'libx264')
    enc_lower = encoder.lower()

    is_nvenc = 'nvenc' in enc_lower
    is_qsv = 'qsv' in enc_lower
    is_x264 = 'libx264' in enc_lower
    is_x265 = 'libx265' in enc_lower

    extra_tokens = shlex.split(extra.strip()) if extra and extra.strip() else []
    args = [encoder]

    # 预设参数映射
    if preset:
        if is_nvenc:
            nv_preset = _NVENC_PRESET_MAP.get(preset.lower(), preset)
            args += ['-preset', nv_preset]
        elif is_qsv:
            # QSV 最快只到 veryfast，传入 ultrafast/superfast 会直接初始化失败
            qsv_preset = 'veryfast' if preset.lower() in ('ultrafast', 'superfast') else preset
            args += ['-preset', qsv_preset]
        elif is_x264 or is_x265:
            args += ['-preset', preset]

    # 码率 / 质量控制
    if crf is not None:
        if is_nvenc:
            args += ['-rc', 'vbr', '-cq', str(crf), '-b:v', '0']
        elif is_qsv:
            args += ['-global_quality', str(crf)]
        else:
            args += ['-crf', str(crf)]
    else:
        bit_rate = stream.get('bit_rate') or stream.get('_estimated_bit_rate')
        if bit_rate and str(bit_rate).isdigit() and int(bit_rate) > 0:
            if not stream.get('bit_rate') and stream.get('_estimated_bit_rate'):
                print(
                    f'提示：视频流未记录码率，使用估算码率 {int(bit_rate) // 1000} kbps'
                    '（建议手动开启 CRF 以获得更稳定画质）'
                )
            args += ['-b:v', str(bit_rate)]
        elif not any(flag in extra_tokens for flag in ('-b:v', '-crf', '-cq', '-global_quality')):
            raise ValueError(
                '未指定 CRF 且无法从输入视频获取有效码率。'
                '请使用 --crf 指定质量值，或通过 --extra 手动传入 -b:v 码率参数。'
            )

    pix_fmt = stream.get('pix_fmt')
    if pix_fmt:
        args += ['-pix_fmt', pix_fmt]

    profile = (stream.get('profile') or '').lower()
    if '264' in enc_lower and profile in _H264_PROFILE:
        args += ['-profile:v', _H264_PROFILE[profile]]
    elif ('265' in enc_lower or 'hevc' in enc_lower) and profile in _HEVC_PROFILE:
        args += ['-profile:v', _HEVC_PROFILE[profile]]

    is_hevc_enc = '265' in enc_lower or 'hevc' in enc_lower
    level = (_hevc_level_str if is_hevc_enc else _level_str)(stream.get('level'))
    if level and ('264' in enc_lower or '265' in enc_lower or 'hevc' in enc_lower) and not is_qsv:
        args += ['-level', level]

    args += _color_args(stream)

    # 强制 CFR 精确分数帧率，输出总帧数由调用方通过 -frames:v 精确控制
    fps_str = stream.get('_fps_str')
    if fps_str:
        args += ['-r', fps_str, '-fps_mode', 'cfr']
    elif stream.get('_fps'):
        args += ['-r', f"{stream['_fps']:.6f}", '-fps_mode', 'cfr']

    # 固定 GOP / 强制 closed-GOP IDR，提升拼接点兼容性
    if gop > 0:
        if is_x265:
            args += ['-x265-params', f'keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0']
        elif is_x264:
            args += [
                '-g', str(gop), '-keyint_min', str(gop), '-sc_threshold', '0',
                '-x264-params', f'keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0',
            ]
        elif is_nvenc:
            args += ['-g', str(gop), '-no-scenecut', '1']
        elif is_qsv:
            args += ['-g', str(gop)]

    if extra_tokens:
        if is_x265:
            args = _merge_codec_params(args, '-x265-params', extra_tokens)
        elif is_x264:
            args = _merge_codec_params(args, '-x264-params', extra_tokens)
        else:
            args += extra_tokens

    return args


def _movflags(output_video: str) -> list[str]:
    """MP4/MOV 输出自动启用 faststart，将 moov 移至文件头。"""
    return ['-movflags', '+faststart'] if output_video.lower().endswith(('.mp4', '.m4v', '.mov')) else []


# ==================== AviSynth+ 插件探测与自动 AVS 生成 ====================


def get_avisynth_plugin_dirs() -> list[str]:
    """
    收集 AviSynth+ 插件搜索目录（按优先级排序）：
    1. 程序内置绿色目录（runtime / bin / plugins64+ / plugins64 / plugins / 根目录）
    2. Windows 注册表配置的 AviSynth+ 插件目录
    3. 常见 AviSynth+ 与 Aegisub csri 安装目录
    """
    dirs = list(get_portable_runtime_dirs())

    if os.name == 'nt':
        # 2. 注册表读取 AviSynth+ 插件目录
        try:
            import winreg

            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for subkey in (r'SOFTWARE\AviSynth', r'SOFTWARE\WOW6432Node\AviSynth'):
                    try:
                        with winreg.OpenKey(root, subkey) as key:
                            for val_name in ('plugindir+', 'plugindir2_5', ''):
                                try:
                                    val, _ = winreg.QueryValueEx(key, val_name)
                                except OSError:
                                    continue
                                if not val or not os.path.isdir(val):
                                    continue
                                if val_name == '':
                                    for sub in ('plugins64+', 'plugins64', 'plugins+', 'plugins'):
                                        cand = os.path.join(val, sub)
                                        if os.path.isdir(cand) and cand not in dirs:
                                            dirs.append(cand)
                                elif val not in dirs:
                                    dirs.append(val)
                    except OSError:
                        continue
        except ImportError:
            pass

        # 3. 常见安装路径兜底
        for base in (
            r'C:\Program Files (x86)\AviSynth+',
            r'C:\Program Files\AviSynth+',
            r'C:\Program Files\Aegisub\csri',
            r'C:\Program Files (x86)\Aegisub\csri',
        ):
            if not os.path.isdir(base):
                continue
            if base.endswith('csri'):
                if base not in dirs:
                    dirs.append(base)
            else:
                for sub in ('plugins64+', 'plugins64', 'plugins+', 'plugins'):
                    cand = os.path.join(base, sub)
                    if os.path.isdir(cand) and cand not in dirs:
                        dirs.append(cand)

    return dirs


def find_avisynth_plugin(dll_names: str | tuple[str, ...], custom_path: str | None = None) -> str | None:
    """查找 AviSynth 插件 DLL，支持通过 custom_path 指定文件路径或所在目录。"""
    if isinstance(dll_names, str):
        dll_names = (dll_names,)

    if custom_path:
        custom_path = os.path.abspath(custom_path)
        if os.path.isfile(custom_path):
            return custom_path
        if os.path.isdir(custom_path):
            for name in dll_names:
                cand = os.path.join(custom_path, name)
                if os.path.isfile(cand):
                    return cand

    for directory in get_avisynth_plugin_dirs():
        for name in dll_names:
            cand = os.path.join(directory, name)
            if os.path.isfile(cand):
                return cand
    return None


def find_vsfiltermod_dll(custom_path: str | None = None) -> str | None:
    """查找 VSFilterMod.dll（优先内置绿色目录与 64 位插件目录）。"""
    return find_avisynth_plugin(
        ('VSFilterMod.dll', 'VSFilterMod64.dll', 'vsfiltermod.dll'),
        custom_path=custom_path,
    )


def find_lsmash_dll(custom_path: str | None = None) -> str | None:
    """查找 LSMASHSource.dll（优先内置绿色目录与 64 位插件目录）。"""
    return find_avisynth_plugin(
        ('LSMASHSource.dll', 'lsmashsource.dll'),
        custom_path=custom_path,
    )


def _avs_quote(path: str) -> str:
    """安全包裹 AviSynth 字符串字面量（保留原反斜杠不破坏 UNC 路径；含双引号时用三引号）。"""
    if '"' in path:
        return f'"""{path}"""'
    return f'"{path}"'


def _stage_ascii_file(
    src_path: str,
    target_name: str,
    temp_workdir: str | None = None,
    prefer_hardlink: bool = False,
    allow_copy: bool = True,
) -> str:
    """
    allow_copy=False 时只尝试短路径与硬链接，不复制文件（用于体积巨大的 RAW 视频）。

    将含非 ASCII 字符的文件路径转为纯 ASCII 路径，规避部分 AviSynth 插件的宽字符兼容问题：
    1. 路径本身为纯 ASCII 时直接返回；
    2. 尝试获取 Windows 8.3 短路径；
    3. 若仍含非 ASCII，在 temp_workdir 中创建硬链接（优先）或副本。
    """
    abs_path = os.path.abspath(src_path)
    if abs_path.isascii():
        return abs_path

    if os.name == 'nt':
        buf = ctypes.create_unicode_buffer(4096)
        n = ctypes.windll.kernel32.GetShortPathNameW(abs_path, buf, 4096)
        if n > 0 and buf.value.isascii() and os.path.isfile(buf.value):
            return buf.value

    if temp_workdir:
        dst = os.path.join(temp_workdir, target_name)
        if not os.path.exists(dst):
            linked = False
            if prefer_hardlink:
                try:
                    os.link(abs_path, dst)
                    linked = True
                except OSError:
                    linked = False
            if not linked:
                if not allow_copy:
                    return abs_path
                shutil.copy2(abs_path, dst)
        if dst.isascii():
            return dst
        if os.name == 'nt':
            buf = ctypes.create_unicode_buffer(4096)
            n = ctypes.windll.kernel32.GetShortPathNameW(dst, buf, 4096)
            if n > 0 and buf.value.isascii():
                return buf.value

    return abs_path


def _prepare_ascii_subtitle(subtitle_file: str, temp_workdir: str | None = None) -> str:
    """VSFilterMod.dll 的 TextSubMod() 无法直接打开非 ASCII 路径，自动转接为纯 ASCII 路径。"""
    ext = os.path.splitext(os.path.abspath(subtitle_file))[1] or '.ass'
    return _stage_ascii_file(subtitle_file, f'sub_input{ext}', temp_workdir=temp_workdir, prefer_hardlink=False)


def _write_avs_text(output_path: str, content: str) -> None:
    """
    写入 AviSynth+ 脚本文件：
    - 纯 ASCII 内容使用 utf-8（无 BOM）；
    - Windows 下含非 ASCII 路径且可无损编码为系统 ANSI（mbcs）时优先使用 mbcs，
      以兼容 AviSynth+ LoadPlugin 的 ANSI 路径解析；否则回退 utf-8（无 BOM）。
    """
    if content.isascii():
        encoding = 'utf-8'
    elif os.name == 'nt':
        try:
            content.encode('mbcs', errors='strict')
            encoding = 'mbcs'
        except UnicodeEncodeError:
            encoding = 'utf-8'
    else:
        encoding = 'utf-8'

    with open(output_path, 'w', encoding=encoding) as f:
        f.write(content)


def build_avs_script_content(
    raw_video: str,
    subtitle_file: str,
    stream_info: dict[str, Any] | None = None,
    vsfiltermod_path: str | None = None,
    lsmash_path: str | None = None,
    trim_start_frame: int | None = None,
    trim_frame_count: int | None = None,
    temp_workdir: str | None = None,
    cachefile: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    构造自动 AVS 脚本内容并返回 (avs_text, meta)，便于执行写入或 GUI 预览导出。
    """
    raw_video = os.path.abspath(raw_video)
    if os.name == 'nt':
        # 脚本按系统 ANSI 代码页读取；路径含代码页之外的字符（如 GBK 系统上的韩文/emoji）时
        # LWLibavVideoSource 打不开文件，改用 8.3 短路径或临时硬链接（不复制 RAW）。
        try:
            raw_video.encode('mbcs', errors='strict')
        except UnicodeEncodeError:
            raw_ext = os.path.splitext(raw_video)[1] or '.mkv'
            raw_video = _stage_ascii_file(
                raw_video, f'raw_input{raw_ext}', temp_workdir=temp_workdir,
                prefer_hardlink=True, allow_copy=False,
            )
    subtitle_for_avs = _prepare_ascii_subtitle(subtitle_file, temp_workdir=temp_workdir)

    vsf_dll = find_vsfiltermod_dll(vsfiltermod_path)
    if not vsf_dll:
        raise RuntimeError(
            '未找到 VSFilterMod.dll！请将其放入程序 runtime 目录或 AviSynth+ 插件目录，'
            '或通过 --vsfiltermod 手动指定 DLL 路径。'
        )

    lsmash_dll = find_lsmash_dll(lsmash_path)
    vsf_for_avs = _stage_ascii_file(vsf_dll, os.path.basename(vsf_dll), temp_workdir=temp_workdir, prefer_hardlink=True)
    lsmash_for_avs = (
        _stage_ascii_file(lsmash_dll, os.path.basename(lsmash_dll), temp_workdir=temp_workdir, prefer_hardlink=True)
        if lsmash_dll
        else None
    )

    lines = [
        '# 自动生成的 AviSynth+ 脚本',
        '# 使用 LSMASHSource 解码视频，显式加载 VSFilterMod (TextSubMod) 渲染字幕',
        '',
    ]

    if stream_info:
        fps_val = stream_info.get('_fps')
        fps_text = (
            f'{fps_val:.3f} fps ({stream_info.get("_fps_str", "")})'
            if isinstance(fps_val, (int, float))
            else 'N/A'
        )
        lines += [
            '# 原片视频信息:',
            f"# - 分辨率: {stream_info.get('width')}x{stream_info.get('height')}",
            f'# - 帧率: {fps_text}',
            f"# - 编码: {stream_info.get('codec_name', 'N/A')}",
            f"# - 像素格式: {stream_info.get('pix_fmt', 'N/A')}",
            '',
        ]

    lines.append('# 显式加载插件（脱离注册表自动加载，避免与普通 VSFilter.dll 冲突）')
    if lsmash_for_avs:
        lines.append(f'LoadPlugin({_avs_quote(lsmash_for_avs)})')
    lines.append(f'LoadPlugin({_avs_quote(vsf_for_avs)})')
    lines.append('')

    lines.append('# 加载源视频（LSMASHSource 会自动生成或复用 .lwi 索引）')
    src_args = [_avs_quote(raw_video)]
    if cachefile:
        src_args.append(f'cachefile={_avs_quote(cachefile)}')
    fps_frac = stream_info.get('_fps_frac') if stream_info else None
    if fps_frac is not None:
        src_args.append(f'fpsnum={fps_frac.numerator}')
        src_args.append(f'fpsden={fps_frac.denominator}')
    lines.append(f'video = LWLibavVideoSource({", ".join(src_args)})')
    lines.append('')

    sub_ext = os.path.splitext(subtitle_for_avs)[1].lower()
    sub_func = 'VobSub' if sub_ext in ('.idx', '.sub') else 'TextSubMod'
    lines.append('# 在 Trim 之前渲染字幕，确保字幕时间轴与原片完全一致')
    lines.append(f'video = {sub_func}(video, {_avs_quote(subtitle_for_avs)})')

    if trim_start_frame is not None and trim_frame_count is not None and trim_frame_count > 0:
        lines += [
            '',
            f'# 仅按需渲染目标替换区间（第 {trim_start_frame} 帧起共 {trim_frame_count} 帧，跳过前段解码）',
            f'video = Trim(video, {int(trim_start_frame)}, -{int(trim_frame_count)})',
        ]

    lines += ['', 'return video', '']

    meta = {
        'vsf_dll': vsf_dll,
        'lsmash_dll': lsmash_dll,
        'subtitle_for_avs': subtitle_for_avs,
    }
    return '\n'.join(lines), meta


def generate_avs_script(
    raw_video: str,
    subtitle_file: str,
    output_path: str,
    stream_info: dict[str, Any] | None = None,
    vsfiltermod_path: str | None = None,
    lsmash_path: str | None = None,
    trim_start_frame: int | None = None,
    trim_frame_count: int | None = None,
    temp_workdir: str | None = None,
    cachefile: str | None = None,
    verbose: bool = True,
) -> str:
    """自动生成 AviSynth+ 脚本并写入磁盘。"""
    content, meta = build_avs_script_content(
        raw_video=raw_video,
        subtitle_file=subtitle_file,
        stream_info=stream_info,
        vsfiltermod_path=vsfiltermod_path,
        lsmash_path=lsmash_path,
        trim_start_frame=trim_start_frame,
        trim_frame_count=trim_frame_count,
        temp_workdir=temp_workdir,
        cachefile=cachefile,
    )
    _write_avs_text(output_path, content)

    if verbose:
        print(f'已生成 AVS 脚本: {output_path}')
        print(f"  - VSFilterMod: {meta['vsf_dll']}")
        if meta['lsmash_dll']:
            print(f"  - LSMASHSource: {meta['lsmash_dll']}")
        if meta['subtitle_for_avs'] != os.path.abspath(subtitle_file):
            print(f"  - 字幕路径含非 ASCII 字符，已自动转接为: {meta['subtitle_for_avs']}")
    return output_path


# ==================== FFmpeg 执行与多区段替换主流程 ====================


def _emit_progress(cb: ProgressCallback | None, percent: float, stage: str, detail: str = '') -> None:
    if cb is not None:
        cb(max(0.0, min(100.0, percent)), stage, detail)


def run_ffmpeg(
    cmd: list[str],
    description: str = '',
    cancel_event: Any = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_range: tuple[float, float] | None = None,
    expected_frames: int = 0,
    stage_label: str = '',
) -> None:
    """执行 ffmpeg 命令，实时输出日志与帧级进度，支持绿色内置版与外部取消。"""
    if cancel_event and cancel_event.is_set():
        raise PatchCancelledError('任务已取消')

    if description:
        print(f'\n--- {description} ---')
    cmd = list(cmd)
    if cmd and cmd[0] == 'ffmpeg':
        cmd[0] = find_ffmpeg_tool('ffmpeg') or 'ffmpeg'
        if '-hide_banner' not in cmd[1:3]:
            cmd.insert(1, '-hide_banner')
    print(' '.join(cmd))

    p_start, p_end = progress_range if progress_range else (0.0, 0.0)
    stage = stage_label or description or '正在处理'
    if progress_range:
        _emit_progress(progress_callback, p_start, stage, '启动中...')

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
        env=_build_subprocess_env(),
        creationflags=_subprocess_creationflags(),
    )
    if process_callback:
        process_callback(process)

    try:
        assert process.stdout is not None
        for line in iter(process.stdout.readline, ''):
            if cancel_event and cancel_event.is_set():
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise PatchCancelledError('任务已取消')
            if not line:
                continue
            clean = line.rstrip('\n\r')
            if clean:
                print(clean)

            if progress_callback and progress_range:
                m_lwi = _RE_LWI_PERCENT.search(clean)
                if m_lwi:
                    idx_pct = int(m_lwi.group(1))
                    _emit_progress(progress_callback, p_start, stage, f'生成源片索引 {idx_pct}%')
                    continue

                if expected_frames > 0:
                    m_frame = _RE_FFMPEG_FRAME.search(clean)
                    if m_frame:
                        cur = min(expected_frames, int(m_frame.group(1)))
                        ratio = cur / max(1, expected_frames)
                        pct = p_start + (p_end - p_start) * ratio
                        m_spd = _RE_FFMPEG_SPEED.search(clean)
                        spd = f' · {m_spd.group(1)}' if m_spd else ''
                        _emit_progress(progress_callback, pct, stage, f'{cur}/{expected_frames} 帧{spd}')
        process.wait()
    finally:
        # 任何异常（Ctrl+C、回调或输出报错）都不能留下仍占用临时文件的 ffmpeg 孤儿进程
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout:
            process.stdout.close()
        if process_callback:
            process_callback(None)

    if cancel_event and cancel_event.is_set():
        raise PatchCancelledError('任务已取消')
    if process.returncode != 0:
        raise subprocess.CalledProcessError(process.returncode, cmd)
    if progress_range:
        _emit_progress(progress_callback, p_end, stage, '已完成')
    print('完成。')


@contextmanager
def temp_dir():
    """创建并在退出时自动清理的临时工作目录上下文管理器。"""
    workdir = tempfile.mkdtemp(prefix='patch_avs_')
    try:
        yield workdir
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _escape_concat_path(path: str) -> str:
    """转义 ffmpeg concat demuxer 文件列表中的单引号。"""
    return path.replace("'", "'\\''")


def _escape_subtitles_filter_path(path: str) -> str:
    """转义 ffmpeg subtitles 滤镜参数中的路径特殊字符。"""
    escaped = os.path.abspath(path).replace('\\', '/')
    for ch in (':', "'", '[', ']', ',', ';'):
        escaped = escaped.replace(ch, f'\\{ch}')
    return escaped


def _build_encode_cmd(
    replace_src: str,
    stream: dict[str, Any],
    seek_start: float,
    seek_end: float,
    frame_count: int,
    use_avs: bool,
    avs_pretrimmed: bool,
    subtitle_file: str | None,
    enc_args: list[str],
    output_path: str,
    output_format: str = 'mpegts',
) -> list[str]:
    """
    构造单个重压段的 ffmpeg 命令：
    - auto_avs（avs_pretrimmed=True）：已在 AVS 内部 Trim，直接显式 `-f avisynth` 编码；
    - 手动 AVS：利用输入端 `-ss` 配合 `-f avisynth` 快速定位；
    - RAW+字幕（ffmpeg libass）：提前 2 秒 `-copyts -ss` 粗定位后再精确 `trim` 并归零 PTS。
    """
    fps_str = stream.get('_fps_str') or f"{stream.get('_fps') or 25.0:.6f}"
    sar = _sar(stream)

    if use_avs and avs_pretrimmed:
        vf_parts = [f'setsar={sar}'] if sar else []
        cmd = ['ffmpeg', '-y', '-f', 'avisynth', '-i', replace_src, '-an']
        if vf_parts:
            cmd += ['-vf', ','.join(vf_parts)]
    elif use_avs:
        vf_parts = [f'fps={fps_str}', 'setpts=PTS-STARTPTS']
        if sar:
            vf_parts.append(f'setsar={sar}')
        cmd = ['ffmpeg', '-y']
        if seek_start > 0.0:
            cmd += ['-ss', f'{seek_start:.6f}']
        cmd += ['-f', 'avisynth', '-i', replace_src, '-an', '-vf', ','.join(vf_parts)]
    else:
        assert subtitle_file is not None
        safe_sub = _escape_subtitles_filter_path(subtitle_file)
        vf_parts = [
            # 单引号内反斜杠不转义，字面单引号须写成 '\''（先闭合、转义、再重开）
            "subtitles='" + safe_sub.replace("'", "'\\''") + "'",
            f'fps={fps_str}',
            f'trim=start={seek_start:.6f}:end={seek_end:.6f}',
            'setpts=PTS-STARTPTS',
        ]
        if sar:
            vf_parts.append(f'setsar={sar}')
        # 提前 2 秒 coarse seek，保证解码器拿到 seek_start 前的参考关键帧同时避免从 0 秒扫描
        pre_seek = max(0.0, seek_start - 2.0)
        cmd = ['ffmpeg', '-y']
        if pre_seek > 0.0:
            cmd += ['-copyts', '-ss', f'{pre_seek:.6f}']
        cmd += ['-i', replace_src, '-an', '-vf', ','.join(vf_parts)]

    cmd += ['-c:v'] + enc_args + ['-frames:v', str(frame_count)]
    if output_format:
        cmd += ['-f', output_format]
    cmd.append(output_path)
    return cmd


def _count_video_packets(path: str) -> int | None:
    """统计分段文件的视频 packet 数（不解码）；探测失败返回 None，不影响主流程。"""
    try:
        data = run_ffprobe_json([
            '-select_streams', 'v:0', '-count_packets',
            '-show_entries', 'stream=nb_read_packets',
            '-of', 'json', path,
        ])
        return int(data['streams'][0]['nb_read_packets'])
    except Exception:
        return None


def _resolve_lwi_cachefile(raw_video: str, tmp: str) -> str | None:
    """
    若源视频所在目录不可写（例如只读盘），将 .lwi 索引放到临时目录，
    否则返回 None 让 LSMASHSource 复用源视频旁的 .lwi 索引（多次 Rev 无需重建）。
    """
    raw_dir = os.path.dirname(os.path.abspath(raw_video))
    if raw_dir and os.access(raw_dir, os.W_OK):
        return None
    return os.path.join(tmp, 'source.lwi')


def patch_video_multi(
    input_video: str,
    intervals: list[tuple[str | float, str | float]],
    avs_script: str,
    output_video: str,
    encoder: str | None = None,
    preset: str = 'fast',
    crf: str | float | None = None,
    extra_enc_params: str = '',
    use_avs: bool = True,
    raw_video: str | None = None,
    subtitle_file: str | None = None,
    gop: int = 0,
    auto_avs: bool = False,
    vsfiltermod_path: str | None = None,
    lsmash_path: str | None = None,
    cancel_event: Any = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> None:
    """
    多区段替换核心入口：支持一次替换一个或多个时间区间，自动合并重叠关键帧区间，
    单次扫描、按序切分/重压，最终一步拼接并复用整条原音频。
    """
    check_ffmpeg()

    if not input_video or not os.path.isfile(input_video):
        raise FileNotFoundError(f'输入视频不存在：{input_video}')
    if not intervals:
        raise ValueError('至少需要指定一个替换区间')

    if auto_avs:
        if not raw_video or not os.path.isfile(raw_video):
            raise FileNotFoundError(f'auto_avs 模式需要有效的 RAW 视频文件：{raw_video}')
        if not subtitle_file or not os.path.isfile(subtitle_file):
            raise FileNotFoundError(f'auto_avs 模式需要有效的字幕文件：{subtitle_file}')
        if not find_vsfiltermod_dll(vsfiltermod_path):
            raise FileNotFoundError('未找到 VSFilterMod.dll，请放入 runtime / 插件目录或手动指定路径。')
    elif use_avs:
        if not avs_script or not os.path.isfile(avs_script):
            raise FileNotFoundError(f'AVS 脚本不存在：{avs_script}')
    else:
        if not raw_video or not os.path.isfile(raw_video):
            raise FileNotFoundError(f'RAW 视频文件不存在：{raw_video}')
        if not subtitle_file or not os.path.isfile(subtitle_file):
            raise FileNotFoundError(f'字幕文件不存在：{subtitle_file}')

    if not output_video:
        raise ValueError('未指定输出文件路径')

    out_dir = os.path.dirname(os.path.abspath(output_video))
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)

    _emit_progress(progress_callback, 2.0, '分析视频', '读取视频流参数...')
    print('分析视频...')
    stream, duration = probe_video(input_video)
    has_audio = stream.get('_audio_count', 0) > 0
    fps = stream['_fps']

    # 检查 RAW 与原片分辨率/帧率一致性
    if (auto_avs or not use_avs) and raw_video:
        for warn in check_raw_compatibility(stream, raw_video):
            print(warn)

    # 解析并校验全部替换区间
    parsed_intervals: list[tuple[float, float]] = []
    for idx, (s_raw, e_raw) in enumerate(intervals, start=1):
        start = parse_time(s_raw)
        end = parse_time(e_raw)
        if start < 0 or end > duration + 0.05 or start >= end:
            raise ValueError(
                f'第 {idx} 个时间区间无效 ({start:.3f}s - {end:.3f}s，视频总长 {duration:.3f}s)'
            )
        parsed_intervals.append((start, min(end, duration)))

    if cancel_event and cancel_event.is_set():
        raise PatchCancelledError('任务已取消')

    _emit_progress(progress_callback, 5.0, '扫描关键帧', '读取容器帧索引...')
    print('扫描关键帧与帧索引...')
    start_time = float(stream.get('_start_time') or 0.0)
    if abs(start_time) > 1e-6:
        print(f'容器起始时间为 {start_time:.3f}s，已按播放时间（从 0 起）对齐关键帧。')
    packet_info: dict[str, Any] = {}
    all_pts, kf_times = probe_video_packets(input_video, time_offset=start_time, info=packet_info)
    if not kf_times:
        kf_times = [0.0]
    if packet_info.get('open_gop'):
        print(
            '警告：原片使用 open-GOP（x265 默认），关键帧后的前导帧依赖上一个 GOP，'
            '无损切分的接缝处可能出现花屏、重复帧或丢帧，请重点检查替换区段两端。'
        )

    if gop == 0:
        detected_gop = detect_gop_size(kf_times, fps)
        if detected_gop > 0:
            gop = detected_gop
            print(f'自动检测 GOP: {gop} 帧 ({detected_gop / fps:.2f}秒)')
        else:
            print('提示：原片为动态 GOP（场景切换关键帧），重压段使用编码器默认 GOP')
    else:
        print(f'使用指定 GOP: {gop} 帧')

    segments, total_frames, merged_bounds = plan_segments(parsed_intervals, kf_times, all_pts, duration, fps)
    encode_count = sum(1 for s in segments if s['kind'] == 'encode')
    print(
        f'规划完成：共 {len(segments)} 段（其中重压 {encode_count} 段，合并后共 {len(merged_bounds)} 处区间），'
        f'帧率 {stream["_fps_str"]} ≈ {fps:.3f}fps，总帧数 {total_frames}'
    )
    for i, seg in enumerate(segments, start=1):
        tag = '重压' if seg['kind'] == 'encode' else '无损copy'
        print(
            f'  [{i}/{len(segments)}] {tag}: '
            f'{format_timestamp(seg["start_time"])} → {format_timestamp(seg["end_time"])} '
            f'(第 {seg["start_frame"]} 帧起, {seg["frame_count"]} 帧)'
        )

    enc_args = build_encoder_args(stream, encoder, preset, crf, extra_enc_params, gop)
    target_encoder = enc_args[0]

    _emit_progress(progress_callback, 8.0, '准备分段处理', f'共 {len(segments)} 段')

    with temp_dir() as tmp:
        _execute_segment_plan(
            input_video=input_video,
            segments=segments,
            stream=stream,
            use_avs=use_avs,
            auto_avs=auto_avs,
            avs_script=avs_script,
            raw_video=raw_video,
            subtitle_file=subtitle_file,
            vsfiltermod_path=vsfiltermod_path,
            lsmash_path=lsmash_path,
            enc_args=enc_args,
            target_encoder=target_encoder,
            has_audio=has_audio,
            output_video=output_video,
            tmp=tmp,
            cancel_event=cancel_event,
            process_callback=process_callback,
            progress_callback=progress_callback,
        )

    _emit_progress(progress_callback, 100.0, '全部完成', os.path.basename(output_video))
    print(f'✅ 全部处理完毕 → {output_video}')


def patch_video(
    input_video: str,
    start_str: str | float,
    end_str: str | float,
    avs_script: str,
    output_video: str,
    encoder: str | None = None,
    preset: str = 'fast',
    crf: str | float | None = None,
    extra_enc_params: str = '',
    use_avs: bool = True,
    raw_video: str | None = None,
    subtitle_file: str | None = None,
    gop: int = 0,
    auto_avs: bool = False,
    vsfiltermod_path: str | None = None,
    lsmash_path: str | None = None,
    cancel_event: Any = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> None:
    """单区段替换入口（兼容旧接口，内部委托给 patch_video_multi）。"""
    patch_video_multi(
        input_video=input_video,
        intervals=[(start_str, end_str)],
        avs_script=avs_script,
        output_video=output_video,
        encoder=encoder,
        preset=preset,
        crf=crf,
        extra_enc_params=extra_enc_params,
        use_avs=use_avs,
        raw_video=raw_video,
        subtitle_file=subtitle_file,
        gop=gop,
        auto_avs=auto_avs,
        vsfiltermod_path=vsfiltermod_path,
        lsmash_path=lsmash_path,
        cancel_event=cancel_event,
        process_callback=process_callback,
        progress_callback=progress_callback,
    )


def _execute_segment_plan(
    input_video: str,
    segments: list[dict[str, Any]],
    stream: dict[str, Any],
    use_avs: bool,
    auto_avs: bool,
    avs_script: str,
    raw_video: str | None,
    subtitle_file: str | None,
    vsfiltermod_path: str | None,
    lsmash_path: str | None,
    enc_args: list[str],
    target_encoder: str,
    has_audio: bool,
    output_video: str,
    tmp: str,
    cancel_event: Any = None,
    process_callback: Callable[[subprocess.Popen[str] | None], None] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> None:
    """按分段计划依次切分/重压，并最终一次 concat + 原音频封装。"""
    # 为进度条分配每段权重：重压段权重更高（8x），copy 段权重较低（1x）
    weights = [max(1, seg['frame_count']) * (8 if seg['kind'] == 'encode' else 1) for seg in segments]
    total_weight = max(1, sum(weights))
    prog_cursor = 8.0
    prog_span = 84.0  # 8% -> 92%

    cachefile = _resolve_lwi_cachefile(raw_video, tmp) if (auto_avs and raw_video) else None
    seg_files: list[str] = []
    first_auto_avs = True

    for idx, (seg, weight) in enumerate(zip(segments, weights), start=1):
        seg_p_start = prog_cursor
        seg_p_end = prog_cursor + prog_span * (weight / total_weight)
        prog_cursor = seg_p_end

        seg_path = os.path.join(tmp, f'seg_{idx:03d}.ts')
        t_start = seg['start_time']
        t_end = seg['end_time']
        f_start = seg['start_frame']
        f_count = seg['frame_count']

        if seg['kind'] == 'copy':
            if f_start == 0:
                cmd = [
                    'ffmpeg', '-y', '-i', input_video,
                    '-an', '-map', '0:v:0', '-c:v', 'copy',
                    '-frames:v', str(f_count),
                    '-f', 'mpegts', seg_path,
                ]
            elif seg['is_tail']:
                cmd = [
                    'ffmpeg', '-y',
                    '-ss', f'{t_start:.6f}', '-i', input_video,
                    '-an', '-map', '0:v:0', '-c:v', 'copy',
                    '-f', 'mpegts', seg_path,
                ]
            else:
                cmd = [
                    'ffmpeg', '-y',
                    '-ss', f'{t_start:.6f}', '-i', input_video,
                    '-an', '-map', '0:v:0', '-c:v', 'copy',
                    '-frames:v', str(f_count),
                    '-f', 'mpegts', seg_path,
                ]
            label = f'分段 {idx}/{len(segments)} · 无损复制'
            desc = f'分段 {idx}/{len(segments)} 无损复制 ({t_start:.3f}s - {t_end:.3f}s, {f_count} 帧)'
            run_ffmpeg(
                cmd,
                desc,
                cancel_event=cancel_event,
                process_callback=process_callback,
                progress_callback=progress_callback,
                progress_range=(seg_p_start, seg_p_end),
                expected_frames=f_count,
                stage_label=label,
            )
            copied = _count_video_packets(seg_path)
            if copied is not None and copied != f_count:
                print(
                    f'警告：分段 {idx} 无损复制得到 {copied} 帧，规划为 {f_count} 帧。'
                    '切点可能没有落在预期关键帧上，成品在该接缝处可能丢帧/重复帧并导致音画不同步，'
                    '请检查输出。'
                )
        else:
            avs_pretrimmed = False
            eff_use_avs = use_avs
            if auto_avs:
                assert raw_video and subtitle_file
                avs_path = os.path.join(tmp, f'auto_hardsub_{idx:03d}.avs')
                if first_auto_avs:
                    print('\n自动生成 AVS 脚本模式')
                    print(f'  - 源视频: {raw_video}')
                    print(f'  - 字幕: {subtitle_file}')
                generate_avs_script(
                    raw_video,
                    subtitle_file,
                    avs_path,
                    stream_info=stream,
                    vsfiltermod_path=vsfiltermod_path,
                    lsmash_path=lsmash_path,
                    trim_start_frame=f_start,
                    trim_frame_count=f_count,
                    temp_workdir=tmp,
                    cachefile=cachefile,
                    verbose=first_auto_avs,
                )
                first_auto_avs = False
                replace_src = avs_path
                eff_use_avs = True
                avs_pretrimmed = True
            elif use_avs:
                replace_src = avs_script
            else:
                assert raw_video
                replace_src = raw_video

            cmd = _build_encode_cmd(
                replace_src=replace_src,
                stream=stream,
                seek_start=t_start,
                seek_end=t_end,
                frame_count=f_count,
                use_avs=eff_use_avs,
                avs_pretrimmed=avs_pretrimmed,
                subtitle_file=subtitle_file,
                enc_args=enc_args,
                output_path=seg_path,
                output_format='mpegts',
            )
            label = f'分段 {idx}/{len(segments)} · 重压渲染'
            desc = f'分段 {idx}/{len(segments)} 重压视频 ({t_start:.3f}s - {t_end:.3f}s, {f_count} 帧)'
            run_ffmpeg(
                cmd,
                desc,
                cancel_event=cancel_event,
                process_callback=process_callback,
                progress_callback=progress_callback,
                progress_range=(seg_p_start, seg_p_end),
                expected_frames=f_count,
                stage_label=label,
            )

        seg_files.append(seg_path)

    # 封装输出：单段直接与原音频封装，多段先 concat 再与原音频一步封装
    if len(seg_files) == 1:
        mux_cmd = (
            ['ffmpeg', '-y', '-i', seg_files[0], '-i', input_video, '-map', '0:v:0']
            + (['-map', '1:a?'] if has_audio else [])
            + ['-c', 'copy']
            + _movflags(output_video)
            + [output_video]
        )
        mux_desc = '封装整条原音频'
    else:
        concat_list = os.path.join(tmp, 'list.txt')
        with open(concat_list, 'w', encoding='utf-8') as f:
            for seg_file in seg_files:
                f.write(f"file '{_escape_concat_path(seg_file)}'\n")
        mux_cmd = (
            [
                'ffmpeg', '-y',
                '-f', 'concat', '-safe', '0', '-i', concat_list,
                '-i', input_video,
                '-map', '0:v:0',
            ]
            + (['-map', '1:a?'] if has_audio else [])
            + ['-c', 'copy']
            + _movflags(output_video)
            + [output_video]
        )
        mux_desc = '拼接视频 + 封装整条原音频（一步完成）'

    run_ffmpeg(
        mux_cmd,
        mux_desc,
        cancel_event=cancel_event,
        process_callback=process_callback,
        progress_callback=progress_callback,
        progress_range=(92.0, 99.0),
        stage_label='拼接与封装音频',
    )

    src_codec = (stream.get('codec_name') or '').lower()
    dst_codec = _encoder_codec_name(target_encoder)
    if output_video.lower().endswith('.mp4') and src_codec and dst_codec and src_codec != dst_codec:
        print(
            f'提示：原片编码 ({src_codec}) 与重压段编码 ({dst_codec}) 不同，'
            'MP4 接缝可能存在兼容性问题；建议改用 .mkv 输出或选择与原片相同的编码器。'
        )


# ==================== 命令行入口 ====================


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='视频区段替换工具（支持多区段一次处理，音频不拆分，接缝无延迟）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
使用示例:

1. 自动生成 AVS 模式（推荐，自动加载 VSFilterMod）:
   python hardsub_patch_avs.py input.mp4 10.5 20.3 output.mkv --auto-avs --raw-video raw.mp4 --subtitle sub.ass

2. 一次替换多个区段（可多次追加 --range）:
   python hardsub_patch_avs.py input.mp4 10.5 20.3 output.mkv --range 01:12.0 01:18.5 --auto-avs --raw-video raw.mp4 --subtitle sub.ass

3. 使用现有 AVS 脚本:
   python hardsub_patch_avs.py input.mp4 10.5 20.3 script.avs output.mkv

4. 使用 RAW+字幕模式（ffmpeg libass 渲染）:
   python hardsub_patch_avs.py input.mp4 10.5 20.3 output.mkv --no-avs --raw-video raw.mp4 --subtitle sub.ass
        ''',
    )
    parser.add_argument('input', help='被替换的原视频文件')
    parser.add_argument('start', help='首个替换区间起始时间（秒 或 hh:mm:ss.ms）')
    parser.add_argument('end', help='首个替换区间结束时间（秒 或 hh:mm:ss.ms）')
    parser.add_argument(
        'rest',
        nargs='+',
        metavar='[avs] output',
        help='手动 AVS 模式传 <avs> <output>；--auto-avs 或 --no-avs 模式直接传 <output>',
    )
    parser.add_argument(
        '--range',
        action='append',
        nargs=2,
        metavar=('START', 'END'),
        default=[],
        help='追加额外替换区间（可重复使用多次，自动合并重叠关键帧区间）',
    )
    parser.add_argument('--encoder', default=None, help='视频编码器（如 libx264/libx265/h264_nvenc/hevc_nvenc）')
    parser.add_argument('--preset', default='fast', help='编码预设（默认 fast）')
    parser.add_argument('--crf', default=None, help='质量值（x264/x265 为 CRF，NVENC 自动映射为 CQ）')
    parser.add_argument('--extra', default='', help='额外编码参数')
    parser.add_argument('--gop', type=int, default=0, help='固定 GOP 大小（帧数），0 为自动检测原片 GOP')
    parser.add_argument('--auto-avs', action='store_true', help='自动生成 AVS 脚本（显式加载 LSMASHSource + VSFilterMod）')
    parser.add_argument('--use-avs', dest='use_avs', action='store_true', help='使用 AVS 脚本模式（默认）')
    parser.add_argument('--no-avs', dest='use_avs', action='store_false', help='使用 RAW+字幕模式（ffmpeg libass 渲染）')
    parser.add_argument('--raw-video', help='RAW 视频文件（--auto-avs 或 --no-avs 模式必选）')
    parser.add_argument('--subtitle', help='字幕文件（--auto-avs 或 --no-avs 模式必选）')
    parser.add_argument('--vsfiltermod', default=None, help='可选：手动指定 VSFilterMod.dll 路径')
    parser.add_argument('--lsmash', default=None, help='可选：手动指定 LSMASHSource.dll 路径')
    parser.set_defaults(use_avs=True)
    return parser


def main(argv: list[str] | None = None) -> None:
    """命令行程序主入口。"""
    # 输出被重定向到 GBK 等编码时，✅ 之类的字符不能让已完成的任务以报错退出
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    parser = _build_cli_parser()
    args = parser.parse_args(argv)

    if len(args.rest) == 1:
        avs_path = ''
        output_path = args.rest[0]
    elif len(args.rest) == 2:
        avs_path, output_path = args.rest
    else:
        parser.error('位置参数过多，请传入 [avs] output')

    if args.auto_avs:
        if not args.raw_video or not args.subtitle:
            parser.error('--auto-avs 模式需要 --raw-video 和 --subtitle 参数')
    elif args.use_avs:
        if not avs_path:
            parser.error('手动 AVS 模式需要传入 <avs> 和 <output> 两个参数（或使用 --auto-avs 模式）')
    elif not args.raw_video or not args.subtitle:
        parser.error('--no-avs 模式需要 --raw-video 和 --subtitle 参数')

    intervals: list[tuple[str | float, str | float]] = [(args.start, args.end)]
    for extra_start, extra_end in args.range:
        intervals.append((extra_start, extra_end))

    try:
        patch_video_multi(
            args.input,
            intervals,
            avs_path,
            output_path,
            encoder=args.encoder,
            preset=args.preset,
            crf=args.crf,
            extra_enc_params=args.extra,
            use_avs=args.use_avs,
            raw_video=args.raw_video,
            subtitle_file=args.subtitle,
            gop=args.gop,
            auto_avs=args.auto_avs,
            vsfiltermod_path=args.vsfiltermod,
            lsmash_path=args.lsmash,
        )
    except Exception as exc:
        print(f'错误：{exc}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
