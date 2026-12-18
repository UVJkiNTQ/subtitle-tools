# 交互式批量压片脚本（encode.py）

基于 **ffmpeg + VapourSynth** 的交互式批量压制工具，支持任务队列（可边压边加），方向键菜单操作。硬字幕可选用 **VSFilterMod**（完整特效）或 **libass**（ffmpeg 原生）。

## 主要特性

- **后台任务队列**：串行压制，编码进行中仍可继续添加任务，支持暂停 / 继续 / 清空。
- **编码模式**：CRF（默认 23）或 2-pass（默认 6M）。
- **硬字幕双渲染**：
  - VSFilterMod（VapourSynth + `vsfiltermod.so`），完整支持 `\glow`、`\mgrad`、`\extrude`、`\1img` 等扩展特效标签；
  - libass（ffmpeg 原生）。
- **自动探测视频源插件**：bestsource / FFMS2 / L-SMASH；均缺失时回退到 ffmpeg 管道解码入 VapourSynth。
- **音轨检测**：音频菜单显示源音轨编码 / 声道 / 采样率；源编码无法直接封装进 MP4（如 `pcm_bluray`、`dts`）时自动改为 FLAC，避免写文件头失败。
- **视频 / 音频分离管线**：视频仅编码（`-an`），音频单独抽取编码，最后 `-c copy` 混流，避免同一进程同时编码音视频导致的时间戳/交错问题。
- **容器按音频自动选择**：FLAC → `.mkv`（避免 FLAC-in-MP4 在部分播放器卡顿）；其余（copy / AAC / mp4a / mp3 等）→ `.mp4`。
- **2-pass 分析缓存落盘**：`.mbtree` 可达数 GB，临时文件写入输出同盘的 `.encode_tmp/`（可用环境变量 `ENCODE_TMPDIR` 覆盖），防止 `/tmp`（tmpfs）被写满；第二遍 / 混流失败时**保留分析缓存**便于重跑。
- **字幕预检**会显示警告对应的行号和原文。libass 遇到 VSFilterMod 专属标签会提示切换渲染器，跳过贴图检查。VSFilterMod 会校验特效参数、`\1img` 至 `\7img` 的路径和 PNG 可用性（使用 Pillow，未安装时调用 FFmpeg）。

## 依赖与来源

| 依赖 | 来源 | 许可证 | 作用 |
| --- | --- | --- | --- |
| Python 3 | https://www.python.org | PSF | 运行脚本 |
| FFmpeg / FFprobe | https://ffmpeg.org | LGPL-2.1-or-later（GPL 构建则为 GPL） | 编码 / 探测 / 混流（需 `libx264`、`libsoxr`） |
| VapourSynth | https://github.com/vapoursynth/vapoursynth | LGPL-2.1 | 帧服务器（特效字幕路径） |
| VSFilterMod | https://github.com/cgyihai/VSFilterMod | **GPL-2.0-or-later** | 特效字幕渲染插件 `vsfiltermod.so` |
| BestSource / FFMS2 / L-SMASH Works | 各自仓库 | 见各自仓库 | VapourSynth 视频源插件（可选） |

- VSFilterMod 基于 Gabest（Guliverkli）的 **VSFilter** 与 **VSFilterMod**；本脚本通过 VapourSynth 插件接口加载其 `.so`，不内联其源码。
- `vsfiltermod.so` 查找顺序：环境变量 `VSFM_PLUGIN` → 脚本同目录 → `~/.local/lib/vapoursynth/` → 系统目录；找不到时自动回退 libass。
- 详细的第三方来源与许可证见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 依赖安装与配置

分两档：
- **仅 libass（无 VapourSynth）**：只需 Python 3 + 带 `libx264`/`libsoxr` 的 ffmpeg。
- **VSFilterMod 特效字幕**：额外需 VapourSynth（`vspipe`）+ `vsfiltermod.so` + 一个视频源插件（可选）。

### 1. FFmpeg / FFprobe（必需）

需包含 `libx264`、`libsoxr`。校验：

```bash
ffmpeg -hide_banner -buildconf | grep -E 'enable-(libx264|libsoxr)'
ffmpeg -hide_banner -encoders | grep libx264
```

安装：Debian/Ubuntu `sudo apt install ffmpeg`；Arch/Manjaro `sudo pacman -S ffmpeg`。若发行版包缺 libx264/soxr，改用官方静态构建或自行编译。

### 2. Python 3（必需）

无第三方 pip 依赖，`python3 --version` 可用即可。交互菜单依赖 POSIX `termios`（见「可用平台」）。

### 3. VapourSynth + vspipe（特效字幕必备）

校验 `vspipe --version`。安装：Arch/Manjaro `sudo pacman -S vapoursynth`；Debian/Ubuntu `sudo apt install vapoursynth`（或按上游文档安装）；其他平台见 https://github.com/vapoursynth/vapoursynth 。

### 4. VSFilterMod 插件（特效字幕必备）

从源码编译（需 Meson ≥ 0.59、Ninja、C++17 编译器、FreeType、libpng；Linux/BSD 还需 fontconfig）：

```bash
git clone https://github.com/cgyihai/VSFilterMod
cd VSFilterMod
meson setup build
ninja -C build          # 产物: build/vsfiltermod.so (macOS 为 .dylib)
```

把产物放到下列任一位置，或设环境变量：
- `~/.local/lib/vapoursynth/vsfiltermod.so`
- 与 `encode.py` 同目录
- `export VSFM_PLUGIN=/绝对路径/vsfiltermod.so`

校验：启动脚本，日志首行出现 `VapourSynth + VSFilterMod 已就绪 (source=..., plugin=...)` 即加载成功。

### 5. 视频源插件（可选，建议 BestSource）

脚本按 bestsource → FFMS2 → L-SMASH 自动探测；均缺失时回退 ffmpeg 管道解码（`vspipe -r 1`，较慢但可用）。通过发行版包或各仓库自行编译安装。

### 6. 字体

两种渲染器都会核对样式和行内 `\fn` 引用的字体。脚本使用 fontconfig 的 `fc-list` 查询系统字体，并用 `fc-scan` 读取 ASS `[Fonts]` 段内每个附件的内部字体名称。缺少字体或无法核验时会显示警告。

### 7. 环境变量

| 变量 | 作用 |
| --- | --- |
| `VSFM_PLUGIN` | 显式指定 `vsfiltermod.so` 路径 |
| `ENCODE_TMPDIR` | 2-pass 临时目录（默认输出同盘 `.encode_tmp/`） |

## 许可证

本脚本（`encode.py`）是独立的调度脚本，不内联任何第三方源码，采用宽松的 **[MIT](LICENSE)** 许可证，可自由使用/修改/再分发。它运行时调用的组件（FFmpeg、VapourSynth、VSFilterMod 等）遵循**各自的许可证**——例如 VSFilterMod 为 GPL-2.0-or-later；本仓库不打包这些组件的二进制，因此 GPL 义务仅在你**再分发这些组件**时适用。来源与许可详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 可用平台

主要用于 **Linux 服务器压片**，支持 **VSFilterMod** 特效字幕。

| 平台 | 支持情况 |
| --- | --- |
| **Linux（主要）** | 目标使用场景：Linux 服务器批量压片，支持 VSFilterMod。需 Python 3、`ffmpeg`/`ffprobe`，特效字幕另需 VapourSynth（`vspipe`）与 `vsfiltermod.so`。 |
| **macOS** | 理论可用（POSIX，`termios`/`tty` 交互可用），未重点测试；`vsfiltermod.so` 需按上游自行编译为对应动态库。 |
| **Windows** | **原生不支持**：脚本使用 `termios`/`tty` 做方向键交互菜单，无 Windows 实现。可在 **WSL** 中按 Linux 方式使用；纯 Windows 建议用 [`hardsub_patch`](../hardsub_patch/) 的 GUI/CLI。 |

## 用法

```bash
# 在视频目录内交互选择
cd <视频目录> && python3 encode.py

# 预填源文件与字幕（字幕传 - 表示不烧录）
python3 encode.py 00000.m2ts sub.ass

# 仅预检，默认使用 VSFilterMod 检查当前目录的 ASS 和 SSA 文件
python3 encode.py --check
python3 encode.py --check --renderer libass sub.ass
```

菜单流程：选择视频 → 选择字幕 → 字幕渲染器（VSFilterMod / libass）→ 编码模式 → 参数 → 音频处理。

`--check` 发现警告时返回 1，无警告时返回 0。交互模式下可选「查看全部警告和原文」，按 `q` 返回菜单。完整预检记录也会写入 `encode.log`。

## 说明

- 2-pass 的 `.mbtree` 体积约为十几 KB/帧（1080p 长片可达数 GB），因此默认落到输出同盘 `.encode_tmp/`；任务成功自动清理，第二遍 / 混流失败时保留。
- 输出容器：选「转 24bit FLAC」，或源音频需转码时 → `.mkv`；「复制原音轨」等其余情况 → `.mp4`。
