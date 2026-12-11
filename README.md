# subtitle-tools

字幕 / 压制相关的脚本集合。

## 目录说明

| 目录 | 说明 |
| --- | --- |
| [`encode/`](encode/) | 基于 **ffmpeg + VapourSynth** 的交互式批量压片脚本：任务队列、CRF / 2-pass、VSFilterMod / libass 硬字幕、音轨检测、视频/音频分离混流。主要用于 **Linux 服务器压片，支持 VSFilterMod**；macOS 理论可用，Windows 需 WSL。 |
| [`hardsub_patch/`](hardsub_patch/) | **硬字幕 Rev 小助手（replaceAB）**：局部区段无损替换，仅重压对齐到关键帧的目标区段，其余视频段 copy，原音频整条复用，解决接缝卡顿与音画漂移。**仅支持 Windows**（Tkinter GUI + CLI）。 |

### encode —— 交互式批量压片

- 交互式任务队列，可边压边加、暂停 / 清空。
- 硬字幕双渲染：**VSFilterMod**（完整特效标签：`\glow`、`\mgrad`、`\extrude`、`\1img` 等）与 **libass**。
- 自动探测 bestsource / FFMS2 / L-SMASH 视频源插件，缺失时回退 ffmpeg 管道。
- 音轨检测：无法封装进 MP4 的源编码（如 `pcm_bluray`、`dts`）自动转 FLAC。
- 视频/音频分离管线，最后 `-c copy` 混流；**FLAC 用 mkv、其余用 mp4**，规避 FLAC-in-MP4 播放卡顿。
- 2-pass 分析缓存落盘（`.encode_tmp/`），避免 `/tmp` 写满；失败时保留缓存便于重跑。

### hardsub_patch —— 硬字幕 Rev 局部替换

- **音频零拆分**：整条原音频直接复制封装，接缝无爆音、无延迟偏移。
- **自动 AVS + VSFilterMod 渲染**：显式 `LoadPlugin` 加载 LSMASHSource / VSFilterMod，`TextSubMod` 支持扩展特效标签。
- **高速局部定位**：单次 `ffprobe` packet 扫描获取关键帧与分段帧数，按 GOP 只重压目标区段。
- **参数对齐原片**：保留分数帧率、profile/level、像素格式、色彩信息与 SAR。
- **绿色便携**：优先加载同级 `runtime/` 中的 ffmpeg / AviSynth / 插件。

## 许可证

- [`encode/`](encode/) 为独立调度脚本，采用宽松的 **MIT** 许可证（[`encode/LICENSE`](encode/LICENSE)）。它运行时调用的外部组件（FFmpeg、VapourSynth、VSFilterMod、插件等）遵循各自许可证，但本仓库不打包其二进制；GPL 义务仅在你再分发这些组件时适用。来源与许可见 [`encode/THIRD_PARTY_NOTICES.md`](encode/THIRD_PARTY_NOTICES.md)。
- [`hardsub_patch/`](hardsub_patch/) 的许可证见该目录说明。
