# 依赖来源与第三方许可证（encode）

`encode.py` 是一个调度脚本，运行时调用以下**外部**组件；本仓库不打包、不分发它们的二进制，仅在此声明来源与许可证，使用/再分发时请遵守各自条款。`encode.py` 本身采用 [MIT](LICENSE) 许可证，与这些依赖相互独立。

## VSFilterMod（特效字幕渲染，可选）

- 来源：https://github.com/cgyihai/VSFilterMod
- 许可证：**GNU GPL v2.0 or later**（GPL-2.0-or-later）
- 说明：基于 Gabest（Guliverkli）的 **VSFilter** 与 **VSFilterMod**。脚本通过 VapourSynth 插件接口加载 `vsfiltermod.so`（可用环境变量 `VSFM_PLUGIN` 指定路径），不内联其源码。
- 边界：VSFilterMod 是**独立的外部依赖**，本仓库未包含其源码或二进制；仅在你**分发** `vsfiltermod.so` 等 GPL 组件时才需履行 GPL（附源码等）。`encode.py` 以 MIT 发布，不受此约束。

## VapourSynth（帧服务器，特效字幕路径必需）

- 来源：https://github.com/vapoursynth/vapoursynth
- 许可证：**LGPL-2.1**（其 `VapourSynth4.h` 等头文件亦为 LGPL 2.1）

## FFmpeg / FFprobe（编码、探测、混流，必需）

- 来源：https://ffmpeg.org
- 许可证：**LGPL-2.1-or-later**（若所用构建启用了 `--enable-gpl` 等 GPL 组件，则对应部分为 **GPL**，以该构建为准）
- 说明：脚本调用系统 `ffmpeg`/`ffprobe`（需 `libx264`、`libsoxr`），不内联其代码。

## 视频源插件（VapourSynth 路径，可选）

脚本按 bestsource → FFMS2 → L-SMASH 顺序自动探测，缺失时回退 ffmpeg 管道。

- BestSource：https://github.com/vapoursynth/bestsource
- FFMS2：https://github.com/FFMS/ffms2
- L-SMASH Works：https://github.com/HomeOfAviSynthPlusEvolution/L-SMASH-Works

各插件许可证以其各自仓库为准，使用/分发时请一并遵守。
