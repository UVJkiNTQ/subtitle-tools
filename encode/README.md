# encode · 交互式批量压制

在 Linux 终端用 FFmpeg 压制视频，可烧录字幕、批量排队，压制期间也能添加任务。Windows 请用 WSL，macOS 未充分测试。

## 快速开始

安装 Python 3、FFmpeg 和 ffprobe。FFmpeg 需支持 `libx264` 和 `libsoxr`，使用 libass 烧录 ASS 字幕还需 `ass` 滤镜。

在视频目录中运行，按实际位置修改第一行的脚本路径。

```bash
ENCODE="$HOME/gh/subtitle-tools/encode/encode.py"
python3 "$ENCODE"                         # 交互选择视频和字幕
python3 "$ENCODE" 00000.m2ts sub.ass      # 预选视频和字幕
python3 "$ENCODE" 00000.m2ts -            # 不烧录字幕
python3 "$ENCODE" --check                 # 用 VSFilterMod 预检当前目录的 ASS/SSA
python3 "$ENCODE" --check --renderer libass sub.ass
```

用 ↑↓ 选择，Enter 确认，`q` 退出当前菜单。视频编码可选 CRF（默认 23）或 2-pass（默认 6M）。输出文件保存在源视频目录，运行日志写入当前目录的 `encode.log`。

## 字幕预检

`--check` 只检查字幕，不压制。无警告时返回 0，有警告时返回 1。交互模式可选「查看全部警告和原文」定位问题行。

| 渲染器 | 检查内容 |
| --- | --- |
| libass | 遇到 VSFilterMod 专属标签时提示切换渲染器，跳过贴图检查 |
| VSFilterMod | 检查特效参数、`\1img` 至 `\7img` 的路径和 PNG 可用性。优先用 Pillow 解码，未安装时调用 FFmpeg |

两者都检查样式和行内 `\fn` 引用的字体。请安装 fontconfig，脚本用 `fc-list` 查询系统字体，用 `fc-scan` 读取 ASS 内嵌字体的名称。

## 音轨与封装

- **复制音轨**保留 AAC、MP3、AC3、EAC3、ALAC 或 FLAC，输出 MP4。其他常见编码（如 DTS、蓝光 PCM）自动转为 FLAC，输出 MKV。
- **B 站 Hi-Res** 按[投稿规格](https://www.bilibili.com/blackboard/activity-m1vS5T9l2t.html)转为 FLAC，输出 MKV。仅低于 48 kHz 时用 SOXR 升采样，位深至少为 24 bit。原有的更高采样率和位深会保留。编码、位深和采样率都达标时隐藏该选项。

菜单显示转换前后的规格，例如 `FLAC 16 bit 96 kHz → FLAC 24 bit 96 kHz`。源位深未知时省略该字段。超过 32 bit 时只提供原音轨复制，输出 MKV。将 AAC 转为 FLAC 无法恢复有损压缩丢失的细节。

## 可选配置

**特效字幕**需要 [VapourSynth](https://github.com/vapoursynth/vapoursynth)（含 `vspipe`）和 [VSFilterMod](https://github.com/cgyihai/VSFilterMod)。可将 `vsfiltermod.so` 放在脚本旁或 `~/.local/lib/vapoursynth/`，也可在编译后直接指定路径。

```bash
git clone https://github.com/cgyihai/VSFilterMod
meson setup VSFilterMod/build VSFilterMod
ninja -C VSFilterMod/build
export VSFM_PLUGIN="$PWD/VSFilterMod/build/vsfiltermod.so"
```

脚本依次检测 BestSource、FFMS2 和 L-SMASH。都未安装时使用 FFmpeg 管道解码。

**2-pass 缓存**可能占用数 GB，默认放在输出目录下的 `.encode_tmp/`，可用 `ENCODE_TMPDIR` 指定其他位置。成功后自动清理，第二遍编码或混流失败时保留分析缓存。

[MIT 许可证](LICENSE) · [第三方组件与许可](THIRD_PARTY_NOTICES.md)
