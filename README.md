# subtitle-tools

字幕 / 压制相关的脚本集合。

## 目录说明

| 目录 | 说明 |
| --- | --- |
| [`encode/`](encode/) | Linux 终端批量压片工具，支持 Windows 下的 WSL。 |
| [`hardsub_patch/`](hardsub_patch/) | **硬字幕 Rev 小助手（replaceAB）**：局部区段无损替换，仅重压对齐到关键帧的目标区段，其余视频段 copy，原音频整条复用，解决接缝卡顿与音画漂移。**仅支持 Windows**（Tkinter GUI + CLI）。 |

### [encode · 交互式批量压片](encode/README.md)

- 支持 CRF 和 2-pass。压制时可继续添加任务，也可暂停或清空队列。
- 用 libass 或 VSFilterMod 烧录字幕，压制前可检查特效标签、贴图和字体。
- 可复制原音轨或按 B 站 Hi-Res 投稿规格转为 FLAC。详见[音轨与封装](encode/README.md#音轨与封装)。

### hardsub_patch —— 硬字幕 Rev 局部替换

- **音频零拆分**：整条原音频直接复制封装，接缝无爆音、无延迟偏移。
- **自动 AVS + VSFilterMod 渲染**：显式 `LoadPlugin` 加载 LSMASHSource / VSFilterMod，`TextSubMod` 支持扩展特效标签。
- **高速局部定位**：单次 `ffprobe` packet 扫描获取关键帧与分段帧数，按 GOP 只重压目标区段。
- **参数对齐原片**：保留分数帧率、profile/level、像素格式、色彩信息与 SAR。
- **绿色便携**：优先加载同级 `runtime/` 中的 ffmpeg / AviSynth / 插件。

## 许可证

- [`encode/`](encode/) 为独立调度脚本，采用宽松的 **MIT** 许可证（[`encode/LICENSE`](encode/LICENSE)）。它运行时调用的外部组件（FFmpeg、VapourSynth、VSFilterMod、插件等）遵循各自许可证，但本仓库不打包其二进制；GPL 义务仅在你再分发这些组件时适用。来源与许可见 [`encode/THIRD_PARTY_NOTICES.md`](encode/THIRD_PARTY_NOTICES.md)。
- [`hardsub_patch/`](hardsub_patch/) 的许可证见该目录说明。
