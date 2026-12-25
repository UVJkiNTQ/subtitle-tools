#!/usr/bin/env python3
"""
hardsub_patch_gui.py - 硬字幕 Rev 小助手（现代高分屏 Windows 图形界面）

特性：
- Windows High-DPI 感知 + Microsoft YaHei UI 现代卡片式布局（零外部 GUI 依赖）
- 顶部实时环境状态胶囊（FFmpeg / AviSynth+ / VSFilterMod，自动区分内置绿色版与系统环境）
- 支持三种渲染模式切换（自动 AVS / 自定义 AVS / FFmpeg libass），按模式动态精简表单
- 支持单段快填与多区段批量列表（一次扫描、自动合并重叠关键帧、一次封装）
- 实时进度条与阶段/帧率/速度反馈、支持软件与 NVENC/QSV 硬件编码、支持预览/导出自动 AVS
- 自动记忆常用编码设置与上次浏览目录，兼容 PyInstaller console=False 无控制台模式
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from hardsub_patch_avs import (
    PatchCancelledError,
    build_avs_script_content,
    check_avs_available,
    check_ffmpeg,
    find_avisynth_dll,
    find_ffmpeg_tool,
    find_lsmash_dll,
    find_vsfiltermod_dll,
    format_timestamp,
    get_app_dirs,
    is_portable_path,
    parse_time,
    patch_video_multi,
    probe_video,
    _write_avs_text,
)


# ==================== 配色与字体主题 ====================

COLORS = {
    'bg': '#F4F6FA',
    'card': '#FFFFFF',
    'border': '#E2E8F0',
    'header_bg': '#FFFFFF',
    'text': '#0F172A',
    'text_sub': '#475569',
    'text_muted': '#64748B',
    'primary': '#2563EB',
    'primary_hover': '#1D4ED8',
    'primary_disabled': '#93C5FD',
    'danger': '#DC2626',
    'danger_hover': '#B91C1C',
    'seg_idle': '#F1F5F9',
    'seg_hover': '#E2E8F0',
    'chip_bg': '#EFF6FF',
    'chip_fg': '#1D4ED8',
    'ok_bg': '#ECFDF5',
    'ok_fg': '#059669',
    'err_bg': '#FEF2F2',
    'err_fg': '#DC2626',
    'warn_bg': '#FFFBEB',
    'warn_fg': '#B45309',
    'log_bg': '#0F172A',
    'log_fg': '#E2E8F0',
    'log_stage': '#38BDF8',
    'log_ok': '#4ADE80',
    'log_warn': '#FBBF24',
    'log_err': '#F87171',
    'log_dim': '#94A3B8',
}

FONT_FAMILY = 'Microsoft YaHei UI'
MONO_FAMILY = 'Consolas'


def enable_high_dpi() -> None:
    """在创建 Tk 窗口前启用 Windows High-DPI 感知，避免高分屏字体发虚。"""
    if os.name != 'nt':
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _settings_file_path() -> str:
    """便携版优先存放在程序同级目录，否则存放在 %APPDATA%/HardsubPatch/settings.json。"""
    app_dir = get_app_dirs()[0]
    if os.path.isdir(os.path.join(app_dir, 'runtime')) and os.access(app_dir, os.W_OK):
        return os.path.join(app_dir, 'settings.json')
    appdata = os.environ.get('APPDATA')
    if appdata:
        cfg_dir = os.path.join(appdata, 'HardsubPatch')
        os.makedirs(cfg_dir, exist_ok=True)
        return os.path.join(cfg_dir, 'settings.json')
    return os.path.join(app_dir, 'settings.json')


def load_settings() -> dict[str, Any]:
    path = _settings_file_path()
    try:
        if os.path.isfile(path):
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def save_settings(data: dict[str, Any]) -> None:
    path = _settings_file_path()
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class QueueWriter:
    """将 stdout 转发到 Tkinter 队列；兼容 PyInstaller console=False 下 terminal 为 None。"""

    def __init__(self, log_queue: queue.Queue[str], terminal: Any) -> None:
        self.q = log_queue
        self.terminal = terminal

    def write(self, msg: str) -> None:
        if not msg:
            return
        for line in msg.splitlines():
            if line.strip():
                self.q.put(line)
        if self.terminal is not None:
            try:
                self.terminal.write(msg)
            except UnicodeEncodeError:
                enc = getattr(self.terminal, 'encoding', None) or 'utf-8'
                safe = msg.encode(enc, errors='replace').decode(enc, errors='replace')
                self.terminal.write(safe)
            except Exception:
                pass
            try:
                self.terminal.flush()
            except Exception:
                pass

    def flush(self) -> None:
        if self.terminal is not None:
            try:
                self.terminal.flush()
            except Exception:
                pass


class FlatButton(tk.Label):
    """现代扁平交互按钮（绕过 Windows 原生 Button 样式限制，支持 hover/disabled 状态）。"""

    def __init__(
        self,
        master: tk.Widget,
        text: str,
        command: Any = None,
        bg: str = '#F1F5F9',
        fg: str = '#0F172A',
        hover_bg: str = '#E2E8F0',
        disabled_bg: str = '#E2E8F0',
        disabled_fg: str = '#94A3B8',
        font: tuple[Any, ...] = (FONT_FAMILY, 9),
        padx: int = 12,
        pady: int = 5,
        border_color: str | None = None,
        **kwargs: Any,
    ) -> None:
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg
        self._disabled_bg = disabled_bg
        self._disabled_fg = disabled_fg
        self._command = command
        self._enabled = True

        super().__init__(
            master,
            text=text,
            bg=bg,
            fg=fg,
            font=font,
            padx=padx,
            pady=pady,
            cursor='hand2',
            highlightthickness=1 if border_color else 0,
            highlightbackground=border_color or bg,
            highlightcolor=border_color or bg,
            **kwargs,
        )
        self.bind('<Enter>', self._on_enter)
        self.bind('<Leave>', self._on_leave)
        self.bind('<ButtonRelease-1>', self._on_click)

    def _on_enter(self, _event: Any) -> None:
        if self._enabled:
            self.configure(bg=self._hover_bg)

    def _on_leave(self, _event: Any) -> None:
        if self._enabled:
            self.configure(bg=self._bg)

    def _on_click(self, _event: Any) -> None:
        if self._enabled and callable(self._command):
            self._command()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if enabled:
            self.configure(bg=self._bg, fg=self._fg, cursor='hand2')
        else:
            self.configure(bg=self._disabled_bg, fg=self._disabled_fg, cursor='')

    def set_text(self, text: str) -> None:
        self.configure(text=text)

    def set_palette(self, bg: str, fg: str, hover_bg: str) -> None:
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg
        if self._enabled:
            self.configure(bg=bg, fg=fg)


class App:
    """硬字幕 Rev 小助手现代图形界面主控类。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.settings = load_settings()

        root.title('硬字幕 Rev 小助手')
        root.configure(bg=COLORS['bg'])
        root.geometry('860x840')
        root.minsize(760, 700)
        root.resizable(True, True)
        root.protocol('WM_DELETE_WINDOW', self.on_close)

        self._setup_styles()

        # 核心路径与区间状态
        self.last_dir: str = str(self.settings.get('last_dir') or '')
        self.input_var = tk.StringVar()
        self.input_stream_cache: dict[str, Any] | None = None
        self.input_duration_cache: float | None = None
        self.input_info_var = tk.StringVar(value='请选择需要局部替换的原视频文件')

        self.mode_var = tk.StringVar(value=str(self.settings.get('mode') or 'auto_avs'))
        self.avs_var = tk.StringVar()
        self.raw_video_var = tk.StringVar()
        self.subtitle_var = tk.StringVar()

        saved_vsf = str(self.settings.get('vsfiltermod_path') or '').strip()
        detected_vsf = find_vsfiltermod_dll(saved_vsf or None) or saved_vsf
        self.vsfiltermod_var = tk.StringVar(value=detected_vsf)
        self.output_var = tk.StringVar()

        # 替换区间输入与批量列表 [(start_str, end_str, start_sec, end_sec)]
        self.start_var = tk.StringVar(value='0:00:00.00')
        self.end_var = tk.StringVar(value='0:00:00.00')
        self.intervals: list[tuple[str, str, float, float]] = []

        # 编码参数状态（自动恢复上次偏好）
        self.encoder_var = tk.StringVar(value=str(self.settings.get('encoder') or '自动'))
        self.preset_var = tk.StringVar(value=str(self.settings.get('preset') or 'fast'))
        self.crf_enabled = tk.BooleanVar(value=bool(self.settings.get('crf_enabled', False)))
        self.crf_var = tk.StringVar(value=str(self.settings.get('crf') or ('20' if self.crf_enabled.get() else '')))
        self.gop_var = tk.StringVar(value=str(self.settings.get('gop') or '0'))
        self.extra_var = tk.StringVar(value=str(self.settings.get('extra') or ''))

        # 进度与日志状态
        self.progress_var = tk.DoubleVar(value=0.0)
        self.stage_var = tk.StringVar(value='就绪')
        self.percent_var = tk.StringVar(value='0%')
        self.queue: queue.Queue[str] = queue.Queue()
        self.running = False
        self.worker: threading.Thread | None = None
        self.closing = False
        self.close_deadline = 0.0
        self.cancel_event = threading.Event()
        self.active_process: subprocess.Popen[str] | None = None
        self.process_lock = threading.Lock()

        self.mode_buttons: dict[str, FlatButton] = {}
        self._build_ui()

        if not self._check_ffmpeg_on_start():
            return

        self._refresh_env_badges()
        self._apply_mode_ui(self.mode_var.get(), check_avs=True)
        self._toggle_crf_state()
        self._poll_log_queue()

    # ==================== 样式与界面构建 ====================

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use('clam')
        except tk.TclError:
            pass

        style.configure(
            'Modern.TEntry',
            fieldbackground='#FFFFFF',
            background='#FFFFFF',
            foreground=COLORS['text'],
            bordercolor=COLORS['border'],
            lightcolor=COLORS['border'],
            darkcolor=COLORS['border'],
            padding=(8, 5),
            font=(FONT_FAMILY, 9),
        )
        style.map(
            'Modern.TEntry',
            bordercolor=[('focus', COLORS['primary'])],
            lightcolor=[('focus', COLORS['primary'])],
        )

        style.configure(
            'Modern.TCombobox',
            fieldbackground='#FFFFFF',
            background='#F8FAFC',
            foreground=COLORS['text'],
            bordercolor=COLORS['border'],
            arrowcolor=COLORS['text_sub'],
            padding=(6, 4),
            font=(FONT_FAMILY, 9),
        )
        style.map(
            'Modern.TCombobox',
            fieldbackground=[('readonly', '#FFFFFF')],
            bordercolor=[('focus', COLORS['primary'])],
        )

        style.configure(
            'Modern.Horizontal.TProgressbar',
            troughcolor='#E2E8F0',
            background=COLORS['primary'],
            bordercolor='#E2E8F0',
            lightcolor=COLORS['primary'],
            darkcolor=COLORS['primary'],
            thickness=8,
        )

        style.configure(
            'Modern.Treeview',
            background='#FFFFFF',
            fieldbackground='#FFFFFF',
            foreground=COLORS['text'],
            bordercolor=COLORS['border'],
            rowheight=24,
            font=(FONT_FAMILY, 9),
        )
        style.configure(
            'Modern.Treeview.Heading',
            background='#F8FAFC',
            foreground=COLORS['text_sub'],
            bordercolor=COLORS['border'],
            font=(FONT_FAMILY, 8, 'bold'),
            relief='flat',
        )
        style.map(
            'Modern.Treeview',
            background=[('selected', '#DBEAFE')],
            foreground=[('selected', '#1E3A8A')],
        )

    def _make_card(self, parent: tk.Widget, title: str, right_widget_factory: Any = None) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=COLORS['card'],
            highlightthickness=1,
            highlightbackground=COLORS['border'],
        )
        outer.pack(fill='x', pady=(0, 10))

        head = tk.Frame(outer, bg=COLORS['card'])
        head.pack(fill='x', padx=14, pady=(10, 4))
        tk.Label(
            head,
            text=title,
            bg=COLORS['card'],
            fg=COLORS['text'],
            font=(FONT_FAMILY, 10, 'bold'),
        ).pack(side='left')
        if right_widget_factory is not None:
            right_widget_factory(head)

        body = tk.Frame(outer, bg=COLORS['card'])
        body.pack(fill='x', padx=14, pady=(2, 12))
        return body

    def _build_ui(self) -> None:
        # 1. 顶部 Header 栏
        header = tk.Frame(self.root, bg=COLORS['header_bg'])
        header.pack(fill='x')
        tk.Frame(self.root, bg=COLORS['border'], height=1).pack(fill='x')

        hdr_inner = tk.Frame(header, bg=COLORS['header_bg'])
        hdr_inner.pack(fill='x', padx=16, pady=12)

        title_box = tk.Frame(hdr_inner, bg=COLORS['header_bg'])
        title_box.pack(side='left')
        tk.Label(
            title_box,
            text='硬字幕 Rev 小助手',
            bg=COLORS['header_bg'],
            fg=COLORS['text'],
            font=(FONT_FAMILY, 13, 'bold'),
        ).pack(anchor='w')
        tk.Label(
            title_box,
            text='关键帧精准局域重压 · 整条原音频无损复用 · 多区段一键批处理',
            bg=COLORS['header_bg'],
            fg=COLORS['text_muted'],
            font=(FONT_FAMILY, 8),
        ).pack(anchor='w', pady=(1, 0))

        self.badge_box = tk.Frame(hdr_inner, bg=COLORS['header_bg'])
        self.badge_box.pack(side='right')
        self.badge_ffmpeg = self._make_badge(self.badge_box, 'FFmpeg')
        self.badge_avs = self._make_badge(self.badge_box, 'AviSynth+')
        self.badge_vsf = self._make_badge(self.badge_box, 'VSFilterMod')
        FlatButton(
            self.badge_box,
            text='环境详情',
            command=self.show_env_check,
            bg='#F8FAFC',
            fg=COLORS['text_sub'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            font=(FONT_FAMILY, 8),
            padx=9,
            pady=3,
        ).pack(side='left', padx=(6, 0))

        # 主内容容器
        main = tk.Frame(self.root, bg=COLORS['bg'])
        main.pack(fill='both', expand=True, padx=14, pady=12)

        # 2. 卡片一：文件与渲染模式
        self._build_files_card(main)

        # 3. 卡片二：替换区间（单段快填 + 多段批量）
        self._build_intervals_card(main)

        # 4. 卡片三：编码参数
        self._build_encoder_card(main)

        # 5. 操作与实时进度栏
        self._build_action_bar(main)

        # 6. 暗色日志终端
        self._build_log_panel(main)

    def _make_badge(self, parent: tk.Widget, text: str) -> tk.Label:
        lbl = tk.Label(
            parent,
            text=text,
            bg=COLORS['seg_idle'],
            fg=COLORS['text_sub'],
            font=(FONT_FAMILY, 8),
            padx=8,
            pady=3,
        )
        lbl.pack(side='left', padx=3)
        return lbl

    def _build_files_card(self, parent: tk.Widget) -> None:
        def _mode_bar(head: tk.Frame) -> None:
            seg = tk.Frame(head, bg=COLORS['seg_idle'], padx=2, pady=2)
            seg.pack(side='right')
            modes = [
                ('auto_avs', '自动 AVS (VSFilterMod)'),
                ('manual_avs', '自定义 AVS'),
                ('libass', 'FFmpeg libass'),
            ]
            for key, label in modes:
                btn = FlatButton(
                    seg,
                    text=label,
                    command=lambda k=key: self._apply_mode_ui(k, check_avs=True),
                    bg=COLORS['seg_idle'],
                    fg=COLORS['text_sub'],
                    hover_bg=COLORS['seg_hover'],
                    font=(FONT_FAMILY, 8),
                    padx=10,
                    pady=3,
                )
                btn.pack(side='left', padx=1)
                self.mode_buttons[key] = btn

        body = self._make_card(parent, '文件与渲染源', right_widget_factory=_mode_bar)
        body.columnconfigure(1, weight=1)

        # 输入视频
        self._add_path_row(
            body, 0, '输入视频', self.input_var,
            lambda: self._browse_file(
                self.input_var,
                '选择待替换的已压制视频',
                [('视频文件', '*.mp4 *.mkv *.avi *.mov *.ts *.m2ts'), ('所有文件', '*.*')],
                on_selected=self.on_input_selected,
            ),
        )

        # 元数据芯片条
        meta_wrap = tk.Frame(body, bg=COLORS['card'])
        meta_wrap.grid(row=1, column=1, columnspan=2, sticky='ew', padx=(6, 0), pady=(0, 6))
        self.lbl_input_info = tk.Label(
            meta_wrap,
            textvariable=self.input_info_var,
            bg=COLORS['chip_bg'],
            fg=COLORS['chip_fg'],
            font=(FONT_FAMILY, 8),
            padx=8,
            pady=2,
            anchor='w',
        )
        self.lbl_input_info.pack(side='left')

        # 动态模式表单容器（只展示当前模式需要的输入项）
        self.mode_fields_frame = tk.Frame(body, bg=COLORS['card'])
        self.mode_fields_frame.grid(row=2, column=0, columnspan=3, sticky='ew')
        self.mode_fields_frame.columnconfigure(1, weight=1)

        # 预创建所有动态行，切换模式时仅 grid / grid_remove
        self.row_avs = self._create_path_row_widgets(
            self.mode_fields_frame, 'AVS 脚本', self.avs_var,
            lambda: self._browse_file(
                self.avs_var, '选择 AviSynth 脚本', [('AVS 脚本', '*.avs'), ('所有文件', '*.*')]
            ),
        )
        self.row_raw = self._create_path_row_widgets(
            self.mode_fields_frame, 'RAW 源片', self.raw_video_var,
            lambda: self._browse_file(
                self.raw_video_var,
                '选择无字幕 RAW 源视频',
                [('视频文件', '*.mp4 *.mkv *.avi *.mov *.ts *.m2ts'), ('所有文件', '*.*')],
            ),
        )
        self.row_sub = self._create_path_row_widgets(
            self.mode_fields_frame, '字幕文件', self.subtitle_var,
            lambda: self._browse_file(
                self.subtitle_var,
                '选择字幕文件 (.ass/.ssa/.srt)',
                [('字幕文件', '*.ass *.ssa *.srt *.idx *.sub'), ('所有文件', '*.*')],
            ),
        )
        self.row_vsf = self._create_path_row_widgets(
            self.mode_fields_frame, 'VSFilterMod', self.vsfiltermod_var,
            lambda: self._browse_file(
                self.vsfiltermod_var,
                '选择 VSFilterMod.dll',
                [('DLL 插件', '*.dll'), ('所有文件', '*.*')],
                on_selected=lambda _p: self._refresh_env_badges(),
            ),
        )

        # 输出文件 + 打开目录按钮
        tk.Label(
            body, text='输出文件', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9), width=10, anchor='w'
        ).grid(row=3, column=0, sticky='w', pady=(4, 0))
        ttk.Entry(body, textvariable=self.output_var, style='Modern.TEntry').grid(
            row=3, column=1, sticky='ew', padx=6, pady=(4, 0)
        )
        out_btns = tk.Frame(body, bg=COLORS['card'])
        out_btns.grid(row=3, column=2, sticky='e', pady=(4, 0))
        FlatButton(
            out_btns,
            text='浏览',
            command=lambda: self._browse_file(
                self.output_var,
                '设置输出视频路径',
                [('MKV 文件', '*.mkv'), ('MP4 文件', '*.mp4'), ('所有文件', '*.*')],
                save=True,
            ),
            bg='#F1F5F9',
            fg=COLORS['text'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            padx=12,
            pady=4,
        ).pack(side='left')
        FlatButton(
            out_btns,
            text='打开目录',
            command=self.open_output_dir,
            bg='#F8FAFC',
            fg=COLORS['text_sub'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            font=(FONT_FAMILY, 8),
            padx=8,
            pady=5,
        ).pack(side='left', padx=(5, 0))

    def _add_path_row(
        self,
        parent: tk.Frame,
        row: int,
        label: str,
        var: tk.StringVar,
        cmd: Any,
    ) -> None:
        tk.Label(
            parent, text=label, bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9), width=10, anchor='w'
        ).grid(row=row, column=0, sticky='w', pady=3)
        ttk.Entry(parent, textvariable=var, style='Modern.TEntry').grid(
            row=row, column=1, sticky='ew', padx=6, pady=3
        )
        FlatButton(
            parent,
            text='浏览',
            command=cmd,
            bg='#F1F5F9',
            fg=COLORS['text'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            padx=12,
            pady=4,
        ).grid(row=row, column=2, sticky='e', pady=3)

    def _create_path_row_widgets(
        self,
        parent: tk.Frame,
        label: str,
        var: tk.StringVar,
        cmd: Any,
    ) -> tuple[tk.Label, ttk.Entry, FlatButton]:
        lbl = tk.Label(
            parent, text=label, bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9), width=10, anchor='w'
        )
        ent = ttk.Entry(parent, textvariable=var, style='Modern.TEntry')
        btn = FlatButton(
            parent,
            text='浏览',
            command=cmd,
            bg='#F1F5F9',
            fg=COLORS['text'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            padx=12,
            pady=4,
        )
        return lbl, ent, btn

    def _build_intervals_card(self, parent: tk.Widget) -> None:
        def _hint(head: tk.Frame) -> None:
            tk.Label(
                head,
                text='单段可直接填完点开始 · 多段点「加入列表」一次批处理（重叠自动合并）',
                bg=COLORS['card'],
                fg=COLORS['text_muted'],
                font=(FONT_FAMILY, 8),
            ).pack(side='right')

        body = self._make_card(parent, '替换区间', right_widget_factory=_hint)

        row_in = tk.Frame(body, bg=COLORS['card'])
        row_in.pack(fill='x')

        tk.Label(row_in, text='起始', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9)).pack(side='left')
        ttk.Entry(row_in, textvariable=self.start_var, width=14, style='Modern.TEntry').pack(side='left', padx=(6, 12))

        tk.Label(row_in, text='结束', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9)).pack(side='left')
        ttk.Entry(row_in, textvariable=self.end_var, width=14, style='Modern.TEntry').pack(side='left', padx=(6, 12))

        FlatButton(
            row_in,
            text='+ 加入列表',
            command=self.add_interval,
            bg=COLORS['chip_bg'],
            fg=COLORS['chip_fg'],
            hover_bg='#DBEAFE',
            border_color='#BFDBFE',
            font=(FONT_FAMILY, 8, 'bold'),
            padx=10,
            pady=4,
        ).pack(side='left')

        FlatButton(
            row_in,
            text='移除选中',
            command=self.remove_selected_interval,
            bg='#F8FAFC',
            fg=COLORS['text_sub'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            font=(FONT_FAMILY, 8),
            padx=9,
            pady=4,
        ).pack(side='left', padx=(6, 0))

        FlatButton(
            row_in,
            text='清空',
            command=self.clear_intervals,
            bg='#F8FAFC',
            fg=COLORS['text_sub'],
            hover_bg='#E2E8F0',
            border_color=COLORS['border'],
            font=(FONT_FAMILY, 8),
            padx=9,
            pady=4,
        ).pack(side='left', padx=(6, 0))

        self.lbl_interval_count = tk.Label(
            row_in,
            text='当前：单段快速模式',
            bg=COLORS['card'],
            fg=COLORS['text_muted'],
            font=(FONT_FAMILY, 8),
        )
        self.lbl_interval_count.pack(side='right')

        # 多区段列表容器（列表为空时自动隐藏，保持界面极简清爽）
        self.interval_list_frame = tk.Frame(body, bg=COLORS['card'])
        self.tree_intervals = ttk.Treeview(
            self.interval_list_frame,
            columns=('idx', 'start', 'end', 'dur'),
            show='headings',
            height=3,
            style='Modern.Treeview',
        )
        self.tree_intervals.heading('idx', text='#')
        self.tree_intervals.heading('start', text='起始时间')
        self.tree_intervals.heading('end', text='结束时间')
        self.tree_intervals.heading('dur', text='区段时长')
        self.tree_intervals.column('idx', width=40, anchor='center')
        self.tree_intervals.column('start', width=180, anchor='center')
        self.tree_intervals.column('end', width=180, anchor='center')
        self.tree_intervals.column('dur', width=140, anchor='center')
        self.tree_intervals.bind('<Delete>', lambda _e: self.remove_selected_interval())

        sb = ttk.Scrollbar(self.interval_list_frame, orient='vertical', command=self.tree_intervals.yview)
        self.tree_intervals.configure(yscrollcommand=sb.set)
        self.tree_intervals.pack(side='left', fill='x', expand=True)
        sb.pack(side='right', fill='y')

    def _build_encoder_card(self, parent: tk.Widget) -> None:
        def _right_tools(head: tk.Frame) -> None:
            self.btn_preview_avs = FlatButton(
                head,
                text='预览 / 导出 AVS',
                command=self.preview_auto_avs,
                bg='#F8FAFC',
                fg=COLORS['text_sub'],
                hover_bg='#E2E8F0',
                border_color=COLORS['border'],
                font=(FONT_FAMILY, 8),
                padx=9,
                pady=3,
            )
            self.btn_preview_avs.pack(side='right')

        body = self._make_card(parent, '编码参数', right_widget_factory=_right_tools)
        body.columnconfigure(1, weight=1)

        row0 = tk.Frame(body, bg=COLORS['card'])
        row0.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 6))

        tk.Label(row0, text='编码器', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9)).pack(side='left')
        enc_cb = ttk.Combobox(
            row0,
            textvariable=self.encoder_var,
            values=('自动', 'libx264', 'libx265', 'h264_nvenc', 'hevc_nvenc', 'h264_qsv', 'hevc_qsv'),
            state='readonly',
            width=12,
            style='Modern.TCombobox',
        )
        enc_cb.pack(side='left', padx=(6, 14))

        tk.Label(row0, text='Preset', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9)).pack(side='left')
        ttk.Combobox(
            row0,
            textvariable=self.preset_var,
            values=('ultrafast', 'veryfast', 'fast', 'medium', 'slow', 'veryslow'),
            state='readonly',
            width=10,
            style='Modern.TCombobox',
        ).pack(side='left', padx=(6, 14))

        tk.Checkbutton(
            row0,
            text='CRF/CQ',
            variable=self.crf_enabled,
            command=self._toggle_crf_state,
            bg=COLORS['card'],
            activebackground=COLORS['card'],
            fg=COLORS['text_sub'],
            font=(FONT_FAMILY, 9),
            bd=0,
            highlightthickness=0,
        ).pack(side='left')
        self.ent_crf = ttk.Entry(row0, textvariable=self.crf_var, width=6, style='Modern.TEntry')
        self.ent_crf.pack(side='left', padx=(4, 14))

        tk.Label(row0, text='GOP', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9)).pack(side='left')
        ttk.Entry(row0, textvariable=self.gop_var, width=6, style='Modern.TEntry').pack(side='left', padx=(6, 4))
        tk.Label(row0, text='(0=自动)', bg=COLORS['card'], fg=COLORS['text_muted'], font=(FONT_FAMILY, 8)).pack(side='left')

        tk.Label(
            body, text='额外参数', bg=COLORS['card'], fg=COLORS['text_sub'], font=(FONT_FAMILY, 9), width=10, anchor='w'
        ).grid(row=1, column=0, sticky='w')
        ttk.Entry(body, textvariable=self.extra_var, style='Modern.TEntry').grid(
            row=1, column=1, sticky='ew', padx=(6, 0)
        )

    def _build_action_bar(self, parent: tk.Widget) -> None:
        bar = tk.Frame(
            parent,
            bg=COLORS['card'],
            highlightthickness=1,
            highlightbackground=COLORS['border'],
        )
        bar.pack(fill='x', pady=(0, 10))

        inner = tk.Frame(bar, bg=COLORS['card'])
        inner.pack(fill='x', padx=14, pady=10)

        left = tk.Frame(inner, bg=COLORS['card'])
        left.pack(side='left', fill='x', expand=True, padx=(0, 14))

        status_line = tk.Frame(left, bg=COLORS['card'])
        status_line.pack(fill='x', pady=(0, 5))
        tk.Label(
            status_line,
            textvariable=self.stage_var,
            bg=COLORS['card'],
            fg=COLORS['text'],
            font=(FONT_FAMILY, 9, 'bold'),
        ).pack(side='left')
        tk.Label(
            status_line,
            textvariable=self.percent_var,
            bg=COLORS['card'],
            fg=COLORS['primary'],
            font=(FONT_FAMILY, 9, 'bold'),
        ).pack(side='right')

        self.progressbar = ttk.Progressbar(
            left,
            variable=self.progress_var,
            maximum=100.0,
            mode='determinate',
            style='Modern.Horizontal.TProgressbar',
        )
        self.progressbar.pack(fill='x')

        right = tk.Frame(inner, bg=COLORS['card'])
        right.pack(side='right')

        self.btn_start = FlatButton(
            right,
            text='开始处理',
            command=self.start_processing,
            bg=COLORS['primary'],
            fg='#FFFFFF',
            hover_bg=COLORS['primary_hover'],
            disabled_bg=COLORS['primary_disabled'],
            disabled_fg='#FFFFFF',
            font=(FONT_FAMILY, 10, 'bold'),
            padx=22,
            pady=7,
        )
        self.btn_start.pack(side='left')

        self.btn_cancel = FlatButton(
            right,
            text='取消',
            command=self.cancel_processing,
            bg=COLORS['danger'],
            fg='#FFFFFF',
            hover_bg=COLORS['danger_hover'],
            disabled_bg='#E2E8F0',
            disabled_fg='#94A3B8',
            font=(FONT_FAMILY, 9, 'bold'),
            padx=14,
            pady=7,
        )
        self.btn_cancel.set_enabled(False)
        self.btn_cancel.pack(side='left', padx=(8, 0))

    def _build_log_panel(self, parent: tk.Widget) -> None:
        outer = tk.Frame(
            parent,
            bg=COLORS['log_bg'],
            highlightthickness=1,
            highlightbackground='#1E293B',
        )
        outer.pack(fill='both', expand=True)

        head = tk.Frame(outer, bg='#1E293B')
        head.pack(fill='x')
        tk.Label(
            head,
            text='运行日志',
            bg='#1E293B',
            fg='#CBD5E1',
            font=(FONT_FAMILY, 8, 'bold'),
            padx=10,
            pady=5,
        ).pack(side='left')

        FlatButton(
            head,
            text='清空',
            command=self.clear_log,
            bg='#1E293B',
            fg='#94A3B8',
            hover_bg='#334155',
            font=(FONT_FAMILY, 8),
            padx=8,
            pady=3,
        ).pack(side='right', padx=(0, 6))

        FlatButton(
            head,
            text='复制日志',
            command=self.copy_log,
            bg='#1E293B',
            fg='#94A3B8',
            hover_bg='#334155',
            font=(FONT_FAMILY, 8),
            padx=8,
            pady=3,
        ).pack(side='right', padx=2)

        body = tk.Frame(outer, bg=COLORS['log_bg'])
        body.pack(fill='both', expand=True, padx=8, pady=6)

        self.log_text = tk.Text(
            body,
            bg=COLORS['log_bg'],
            fg=COLORS['log_fg'],
            insertbackground='#FFFFFF',
            relief='flat',
            wrap=tk.WORD,
            font=(MONO_FAMILY, 9),
            height=10,
            state='disabled',
            selectbackground='#1D4ED8',
        )
        sb = ttk.Scrollbar(body, orient='vertical', command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')

        # 日志着色标签
        self.log_text.tag_configure('stage', foreground=COLORS['log_stage'], font=(MONO_FAMILY, 9, 'bold'))
        self.log_text.tag_configure('ok', foreground=COLORS['log_ok'], font=(MONO_FAMILY, 9, 'bold'))
        self.log_text.tag_configure('warn', foreground=COLORS['log_warn'])
        self.log_text.tag_configure('err', foreground=COLORS['log_err'], font=(MONO_FAMILY, 9, 'bold'))
        self.log_text.tag_configure('dim', foreground=COLORS['log_dim'])

    # ==================== 环境检测与模式切换 ====================

    def _check_ffmpeg_on_start(self) -> bool:
        try:
            check_ffmpeg()
            return True
        except Exception as exc:
            messagebox.showerror('缺少 FFmpeg', str(exc))
            self.root.destroy()
            return False

    def _refresh_env_badges(self) -> None:
        ff = find_ffmpeg_tool('ffmpeg')
        fp = find_ffmpeg_tool('ffprobe')
        if ff and fp:
            tag = '便携' if is_portable_path(ff) else '系统'
            self.badge_ffmpeg.configure(text=f'● FFmpeg ({tag})', bg=COLORS['ok_bg'], fg=COLORS['ok_fg'])
        else:
            self.badge_ffmpeg.configure(text='● FFmpeg 缺失', bg=COLORS['err_bg'], fg=COLORS['err_fg'])

        avs_ok = check_avs_available()
        avs_dll = find_avisynth_dll()
        if avs_ok:
            tag = '便携' if is_portable_path(avs_dll) else '系统'
            self.badge_avs.configure(text=f'● AviSynth+ ({tag})', bg=COLORS['ok_bg'], fg=COLORS['ok_fg'])
        else:
            self.badge_avs.configure(text='● AviSynth+ 未装', bg=COLORS['warn_bg'], fg=COLORS['warn_fg'])

        vsf = find_vsfiltermod_dll(self.vsfiltermod_var.get().strip() or None)
        if vsf:
            if not self.vsfiltermod_var.get().strip():
                self.vsfiltermod_var.set(vsf)
            tag = '便携' if is_portable_path(vsf) else '系统'
            self.badge_vsf.configure(text=f'● VSFilterMod ({tag})', bg=COLORS['ok_bg'], fg=COLORS['ok_fg'])
        else:
            self.badge_vsf.configure(text='● VSFilterMod 未找到', bg=COLORS['warn_bg'], fg=COLORS['warn_fg'])

    def _apply_mode_ui(self, mode: str, check_avs: bool = False) -> None:
        if mode in ('auto_avs', 'manual_avs') and check_avs and not check_avs_available():
            messagebox.showwarning(
                'AviSynth+ 未就绪',
                '未检测到 AviSynth(+) 环境，已自动切换为 FFmpeg libass 模式。\n'
                '如需使用 AVS，请将 AviSynth.dll 放入 runtime 目录或安装 AviSynth+。',
            )
            mode = 'libass'

        self.mode_var.set(mode)

        # 更新分段按钮高亮
        for key, btn in self.mode_buttons.items():
            if key == mode:
                btn.set_palette(COLORS['primary'], '#FFFFFF', COLORS['primary_hover'])
            else:
                btn.set_palette(COLORS['seg_idle'], COLORS['text_sub'], COLORS['seg_hover'])

        # 先隐藏所有动态行，再按当前模式顺序排版
        for row_widgets in (self.row_avs, self.row_raw, self.row_sub, self.row_vsf):
            for widget in row_widgets:
                widget.grid_remove()

        if mode == 'auto_avs':
            visible_rows = (self.row_raw, self.row_sub, self.row_vsf)
            if not self.vsfiltermod_var.get().strip():
                found = find_vsfiltermod_dll()
                if found:
                    self.vsfiltermod_var.set(found)
            self.btn_preview_avs.set_enabled(True)
        elif mode == 'manual_avs':
            visible_rows = (self.row_avs,)
            self.btn_preview_avs.set_enabled(False)
        else:
            visible_rows = (self.row_raw, self.row_sub)
            self.btn_preview_avs.set_enabled(False)

        for r_idx, (lbl, ent, btn) in enumerate(visible_rows):
            lbl.grid(row=r_idx, column=0, sticky='w', pady=3)
            ent.grid(row=r_idx, column=1, sticky='ew', padx=6, pady=3)
            btn.grid(row=r_idx, column=2, sticky='e', pady=3)

        self._refresh_env_badges()

    def _toggle_crf_state(self) -> None:
        if self.crf_enabled.get():
            if not self.crf_var.get().strip():
                self.crf_var.set('20')
            self.ent_crf.configure(state='normal')
        else:
            self.crf_var.set('')
            self.ent_crf.configure(state='disabled')

    # ==================== 文件浏览与辅助操作 ====================

    def _browse_file(
        self,
        var: tk.StringVar,
        title: str,
        filetypes: list[tuple[str, str]],
        save: bool = False,
        on_selected: Any = None,
    ) -> None:
        current = var.get().strip()
        init_dir = os.path.dirname(current) if current and os.path.isdir(os.path.dirname(current)) else self.last_dir
        if init_dir and not os.path.isdir(init_dir):
            init_dir = ''

        if save:
            path = filedialog.asksaveasfilename(
                title=title,
                initialdir=init_dir or None,
                defaultextension='.mkv',
                filetypes=filetypes,
            )
        else:
            path = filedialog.askopenfilename(
                title=title,
                initialdir=init_dir or None,
                filetypes=filetypes,
            )
        if path:
            var.set(path)
            self.last_dir = os.path.dirname(path)
            if on_selected:
                on_selected(path)

    def on_input_selected(self, path: str) -> None:
        """选定输入视频后：异步探测元信息 + 建议输出路径 + 同目录同名 .ass 嗅探。"""
        stem, ext = os.path.splitext(path)
        if not self.output_var.get().strip():
            out_ext = ext if ext.lower() in ('.mkv', '.mp4') else '.mkv'
            self.output_var.set(f'{stem}_patched{out_ext}')

        # 同目录存在同名 .ass 且字幕框为空时自动填入
        if not self.subtitle_var.get().strip():
            for sub_ext in ('.ass', '.ssa', '.srt'):
                cand = stem + sub_ext
                if os.path.isfile(cand):
                    self.subtitle_var.set(cand)
                    break

        self.input_info_var.set('正在分析视频信息...')
        self.lbl_input_info.configure(bg=COLORS['seg_idle'], fg=COLORS['text_sub'])

        def _probe() -> None:
            try:
                stream, duration = probe_video(path)
                br = stream.get('bit_rate') or stream.get('_estimated_bit_rate')
                br_str = f'{int(br) // 1000} kbps' if br and str(br).isdigit() else '未知码率'
                audio_str = f"{stream.get('_audio_count', 0)} 音轨"
                summary = (
                    f"{stream.get('width')}×{stream.get('height')}  ·  "
                    f"{stream.get('_fps_str', '')} ({stream.get('_fps', 0):.3f} fps)  ·  "
                    f'时长 {format_timestamp(duration)}  ·  '
                    f"{stream.get('codec_name', '?')}  ·  {br_str}  ·  {audio_str}"
                )
                self.root.after(0, lambda: self._set_input_probe_result(stream, duration, summary, ok=True))
            except Exception as exc:
                # exc 在 except 块结束后即被解除绑定，必须先求值再交给主线程回调
                message = f'读取失败: {exc}'
                self.root.after(0, lambda: self._set_input_probe_result(None, None, message, ok=False))

        threading.Thread(target=_probe, daemon=True).start()

    def _set_input_probe_result(
        self,
        stream: dict[str, Any] | None,
        duration: float | None,
        text: str,
        ok: bool,
    ) -> None:
        self.input_stream_cache = stream
        self.input_duration_cache = duration
        self.input_info_var.set(text)
        if ok:
            self.lbl_input_info.configure(bg=COLORS['chip_bg'], fg=COLORS['chip_fg'])
        else:
            self.lbl_input_info.configure(bg=COLORS['err_bg'], fg=COLORS['err_fg'])

    def open_output_dir(self) -> None:
        out = self.output_var.get().strip() or self.input_var.get().strip()
        folder = os.path.dirname(os.path.abspath(out)) if out else ''
        if folder and os.path.isdir(folder):
            if os.name == 'nt':
                os.startfile(folder)
        else:
            messagebox.showinfo('提示', '请先选择有效的输出文件路径。')

    def show_env_check(self) -> None:
        self._refresh_env_badges()

        def _tag(path: str) -> str:
            return '[内置绿色版]' if is_portable_path(path) else '[系统环境]'

        lines: list[str] = []
        ff = find_ffmpeg_tool('ffmpeg')
        fp = find_ffmpeg_tool('ffprobe')
        lines.append(f"{'✅' if ff else '❌'} FFmpeg: {f'{_tag(ff)} {ff}' if ff else '未找到'}")
        lines.append(f"{'✅' if fp else '❌'} FFprobe: {f'{_tag(fp)} {fp}' if fp else '未找到'}")

        avs_ok = check_avs_available()
        avs_dll = find_avisynth_dll()
        if avs_ok and avs_dll:
            lines.append(f'✅ AviSynth+: {_tag(avs_dll)} {avs_dll}')
        elif avs_ok:
            lines.append('✅ AviSynth+: [系统环境] 已安装')
        else:
            lines.append('❌ AviSynth+: 未检测到')

        lsmash = find_lsmash_dll()
        lines.append(
            f"{'✅' if lsmash else '⚠️'} LSMASHSource.dll: "
            f"{f'{_tag(lsmash)} {lsmash}' if lsmash else '未找到'}"
        )

        vsf = find_vsfiltermod_dll(self.vsfiltermod_var.get().strip() or None)
        lines.append(
            f"{'✅' if vsf else '❌'} VSFilterMod.dll: "
            f"{f'{_tag(vsf)} {vsf}' if vsf else '未找到'}"
        )

        messagebox.showinfo('运行环境检测', '\n'.join(lines))

    def preview_auto_avs(self) -> None:
        """预览并可选导出当前配置生成的 AVS 脚本。"""
        raw = self.raw_video_var.get().strip()
        sub = self.subtitle_var.get().strip()
        if not raw or not os.path.isfile(raw):
            messagebox.showwarning('提示', '请先选择有效的 RAW 源片。')
            return
        if not sub or not os.path.isfile(sub):
            messagebox.showwarning('提示', '请先选择有效的字幕文件。')
            return

        try:
            content, _meta = build_avs_script_content(
                raw_video=raw,
                subtitle_file=sub,
                stream_info=self.input_stream_cache,
                vsfiltermod_path=self.vsfiltermod_var.get().strip() or None,
            )
        except Exception as exc:
            messagebox.showerror('生成预览失败', str(exc))
            return

        win = tk.Toplevel(self.root)
        win.title('自动 AVS 脚本预览')
        win.geometry('700x420')
        win.configure(bg=COLORS['bg'])
        win.transient(self.root)

        txt = tk.Text(
            win,
            bg=COLORS['log_bg'],
            fg=COLORS['log_fg'],
            font=(MONO_FAMILY, 9),
            relief='flat',
            padx=10,
            pady=10,
        )
        txt.pack(fill='both', expand=True, padx=12, pady=(12, 8))
        txt.insert('1.0', content)
        txt.configure(state='disabled')

        bar = tk.Frame(win, bg=COLORS['bg'])
        bar.pack(fill='x', padx=12, pady=(0, 12))

        def _copy() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            messagebox.showinfo('已复制', 'AVS 脚本内容已复制到剪贴板。', parent=win)

        def _export() -> None:
            out = filedialog.asksaveasfilename(
                parent=win,
                title='导出 AVS 脚本',
                defaultextension='.avs',
                filetypes=[('AVS 脚本', '*.avs'), ('所有文件', '*.*')],
            )
            if out:
                # 与实际运行时相同的编码规则（含中文路径时写系统 ANSI），导出的脚本才能直接使用
                _write_avs_text(out, content)
                messagebox.showinfo('导出成功', f'已保存到：\n{out}', parent=win)

        FlatButton(
            bar, text='复制脚本', command=_copy,
            bg=COLORS['primary'], fg='#FFFFFF', hover_bg=COLORS['primary_hover'], padx=14, pady=5,
        ).pack(side='left')
        FlatButton(
            bar, text='导出 .avs 文件', command=_export,
            bg='#FFFFFF', fg=COLORS['text'], hover_bg='#E2E8F0', border_color=COLORS['border'], padx=14, pady=5,
        ).pack(side='left', padx=(8, 0))
        FlatButton(
            bar, text='关闭', command=win.destroy,
            bg='#F1F5F9', fg=COLORS['text_sub'], hover_bg='#E2E8F0', border_color=COLORS['border'], padx=14, pady=5,
        ).pack(side='right')

    # ==================== 多区段列表管理 ====================

    def add_interval(self) -> None:
        s_str = self.start_var.get().strip()
        e_str = self.end_var.get().strip()
        try:
            s_sec = parse_time(s_str)
            e_sec = parse_time(e_str)
        except Exception:
            messagebox.showerror('时间格式错误', '请使用 纯秒数（如 83.5）或 H:MM:SS.ms（如 0:01:23.50）。')
            return
        if s_sec < 0 or e_sec <= s_sec:
            messagebox.showerror('区间无效', '结束时间必须大于起始时间，且起始时间不能为负数。')
            return
        if self.input_duration_cache and e_sec > self.input_duration_cache + 0.05:
            messagebox.showwarning(
                '超出视频时长',
                f'结束时间 ({format_timestamp(e_sec)}) 超出原片总长 ({format_timestamp(self.input_duration_cache)})。',
            )
            return

        self.intervals.append((format_timestamp(s_sec), format_timestamp(e_sec), s_sec, e_sec))
        self.intervals.sort(key=lambda item: (item[2], item[3]))
        self._refresh_interval_table()

    def remove_selected_interval(self) -> None:
        sel = self.tree_intervals.selection()
        if not sel:
            return
        indices = sorted((int(iid) for iid in sel), reverse=True)
        for idx in indices:
            if 0 <= idx < len(self.intervals):
                self.intervals.pop(idx)
        self._refresh_interval_table()

    def clear_intervals(self) -> None:
        self.intervals.clear()
        self._refresh_interval_table()

    def _refresh_interval_table(self) -> None:
        for item in self.tree_intervals.get_children():
            self.tree_intervals.delete(item)

        if not self.intervals:
            self.interval_list_frame.pack_forget()
            self.lbl_interval_count.configure(text='当前：单段快速模式', fg=COLORS['text_muted'])
            return

        for idx, (s_str, e_str, s_sec, e_sec) in enumerate(self.intervals):
            self.tree_intervals.insert(
                '', 'end', iid=str(idx),
                values=(idx + 1, s_str, e_str, f'{e_sec - s_sec:.2f} s'),
            )
        if not self.interval_list_frame.winfo_ismapped():
            self.interval_list_frame.pack(fill='x', pady=(8, 0))
        self.lbl_interval_count.configure(
            text=f'批量模式：已添加 {len(self.intervals)} 个区段',
            fg=COLORS['primary'],
        )

    # ==================== 日志与进度刷新 ====================

    def clear_log(self) -> None:
        self.log_text.configure(state='normal')
        self.log_text.delete('1.0', tk.END)
        self.log_text.configure(state='disabled')

    def copy_log(self) -> None:
        content = self.log_text.get('1.0', tk.END).strip()
        if content:
            self.root.clipboard_clear()
            self.root.clipboard_append(content)

    def _append_log_line(self, line: str) -> None:
        tag = None
        if line.startswith('===') or line.startswith('---'):
            tag = 'stage'
        elif '✅' in line or '处理成功' in line or line == '完成。':
            tag = 'ok'
        elif line.startswith('警告') or line.startswith('提示：'):
            tag = 'warn'
        elif '错误' in line or '失败' in line or 'Error' in line:
            tag = 'err'
        elif line.startswith('  ') or line.startswith('frame=') or line.startswith('['):
            tag = 'dim'

        self.log_text.configure(state='normal')
        if tag:
            self.log_text.insert(tk.END, line + '\n', tag)
        else:
            self.log_text.insert(tk.END, line + '\n')
        self.log_text.see(tk.END)
        self.log_text.configure(state='disabled')

    def _poll_log_queue(self) -> None:
        try:
            for _ in range(80):
                self._append_log_line(self.queue.get_nowait())
        except queue.Empty:
            pass
        self.root.after(80, self._poll_log_queue)

    def _on_progress_update(self, percent: float, stage: str, detail: str) -> None:
        def _apply() -> None:
            self.progress_var.set(percent)
            self.percent_var.set(f'{int(round(percent))}%')
            text = f'{stage}  ·  {detail}' if detail else stage
            self.stage_var.set(text)

        self.root.after(0, _apply)

    # ==================== 校验、执行与持久化 ====================

    def _collect_target_intervals(self) -> list[tuple[str | float, str | float]] | None:
        if self.intervals:
            # 传解析后的秒数；显示用的字符串只保留 10 ms 精度，会把区间取整到别的 GOP
            return [(s_sec, e_sec) for _, _, s_sec, e_sec in self.intervals]

        s_str = self.start_var.get().strip()
        e_str = self.end_var.get().strip()
        try:
            t_start = parse_time(s_str)
            t_end = parse_time(e_str)
        except Exception:
            messagebox.showerror('时间格式错误', '请使用 纯秒数 或 H:MM:SS.ms。')
            return None
        if t_start < 0 or t_end <= t_start:
            messagebox.showerror('区间无效', '结束时间必须大于起始时间，且起始时间不能为负数。')
            return None
        return [(s_str, e_str)]

    def _validate_inputs(self) -> list[tuple[str, str]] | None:
        inp = self.input_var.get().strip()
        if not inp or not os.path.isfile(inp):
            messagebox.showerror('错误', '请选择有效的输入视频文件。')
            return None

        mode = self.mode_var.get()
        if mode in ('auto_avs', 'manual_avs') and not check_avs_available():
            messagebox.showerror('AVS 依赖错误', '未检测到 AviSynth+ 环境，无法使用 AVS 模式。')
            return None

        if mode == 'manual_avs':
            if not self.avs_var.get().strip() or not os.path.isfile(self.avs_var.get().strip()):
                messagebox.showerror('错误', '请选择有效的 AVS 脚本文件。')
                return None
        else:
            if not self.raw_video_var.get().strip() or not os.path.isfile(self.raw_video_var.get().strip()):
                messagebox.showerror('错误', '请选择有效的 RAW 源视频文件。')
                return None
            if not self.subtitle_var.get().strip() or not os.path.isfile(self.subtitle_var.get().strip()):
                messagebox.showerror('错误', '请选择有效的字幕文件。')
                return None
            if mode == 'auto_avs':
                vsf = self.vsfiltermod_var.get().strip() or None
                if not find_vsfiltermod_dll(vsf):
                    messagebox.showerror(
                        '缺少 VSFilterMod',
                        '未找到 VSFilterMod.dll。\n请在“VSFilterMod”栏浏览指定 DLL，或将其放到 runtime / 插件目录。',
                    )
                    return None

        intervals = self._collect_target_intervals()
        if not intervals:
            return None

        try:
            gop_val = int(self.gop_var.get().strip() or '0')
            if gop_val < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror('错误', 'GOP 必须为大于等于 0 的整数。')
            return None

        if self.crf_enabled.get():
            try:
                crf_num = float(self.crf_var.get().strip())
                if not (0 <= crf_num <= 51):
                    raise ValueError
            except ValueError:
                messagebox.showerror('错误', 'CRF / CQ 必须为 0 ~ 51 之间的数值。')
                return None

        out = self.output_var.get().strip()
        if not out:
            messagebox.showerror('错误', '请指定输出文件路径。')
            return None
        if os.path.abspath(out) == os.path.abspath(inp):
            messagebox.showerror('错误', '输出文件路径不能与输入视频相同。')
            return None

        return intervals

    def _save_current_preferences(self) -> None:
        save_settings({
            'mode': self.mode_var.get(),
            'encoder': self.encoder_var.get(),
            'preset': self.preset_var.get(),
            'crf_enabled': self.crf_enabled.get(),
            'crf': self.crf_var.get().strip(),
            'gop': self.gop_var.get().strip() or '0',
            'extra': self.extra_var.get(),
            'vsfiltermod_path': self.vsfiltermod_var.get().strip(),
            'last_dir': self.last_dir,
        })

    def _set_active_process(self, proc: subprocess.Popen[str] | None) -> None:
        with self.process_lock:
            self.active_process = proc

    def cancel_processing(self) -> None:
        if not self.running:
            return
        self.cancel_event.set()
        self.btn_cancel.set_enabled(False)
        self.btn_cancel.set_text('取消中...')
        self.stage_var.set('正在终止 FFmpeg...')
        self.queue.put('正在取消任务并终止 FFmpeg...')
        with self.process_lock:
            proc = self.active_process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def start_processing(self) -> None:
        if self.running:
            messagebox.showwarning('提示', '任务正在运行中...')
            return

        intervals = self._validate_inputs()
        if not intervals:
            return

        self._save_current_preferences()

        mode = self.mode_var.get()
        params = {
            'input_video': self.input_var.get().strip(),
            'intervals': intervals,
            'avs_script': self.avs_var.get().strip(),
            'output_video': self.output_var.get().strip(),
            'encoder': None if self.encoder_var.get() == '自动' else self.encoder_var.get(),
            'preset': self.preset_var.get(),
            'crf': self.crf_var.get().strip() if self.crf_enabled.get() else None,
            'extra_enc_params': self.extra_var.get(),
            'use_avs': mode in ('auto_avs', 'manual_avs'),
            'auto_avs': mode == 'auto_avs',
            'raw_video': self.raw_video_var.get().strip() if mode != 'manual_avs' else None,
            'subtitle_file': self.subtitle_var.get().strip() if mode != 'manual_avs' else None,
            'gop': int(self.gop_var.get().strip() or '0'),
            'vsfiltermod_path': self.vsfiltermod_var.get().strip() or None,
        }

        self.running = True
        self.cancel_event.clear()
        self.progress_var.set(0.0)
        self.percent_var.set('0%')
        self.stage_var.set('任务初始化...')
        self.btn_start.set_enabled(False)
        self.btn_start.set_text('处理中...')
        self.btn_cancel.set_enabled(True)
        self.btn_cancel.set_text('取消')
        self.queue.put(f'========== 开始处理（共 {len(intervals)} 个目标区间）==========')

        self.worker = threading.Thread(target=self._worker_thread, args=(params,), daemon=True)
        self.worker.start()

    def _worker_thread(self, params: dict[str, Any]) -> None:
        original_stdout = sys.stdout
        status = 'success'
        err_msg = ''

        try:
            sys.stdout = QueueWriter(self.queue, original_stdout)  # type: ignore[assignment]
            patch_video_multi(
                input_video=params['input_video'],
                intervals=params['intervals'],
                avs_script=params['avs_script'],
                output_video=params['output_video'],
                encoder=params['encoder'],
                preset=params['preset'],
                crf=params['crf'],
                extra_enc_params=params['extra_enc_params'],
                use_avs=params['use_avs'],
                raw_video=params['raw_video'],
                subtitle_file=params['subtitle_file'],
                gop=params['gop'],
                auto_avs=params['auto_avs'],
                vsfiltermod_path=params['vsfiltermod_path'],
                cancel_event=self.cancel_event,
                process_callback=self._set_active_process,
                progress_callback=self._on_progress_update,
            )
            self.queue.put('========== 处理成功结束 ==========')
        except PatchCancelledError as exc:
            status = 'cancelled'
            err_msg = str(exc)
            self.queue.put(f'========== {err_msg} ==========')
        except (Exception, SystemExit) as exc:
            status = 'error'
            err_msg = str(exc)
            self.queue.put(f'发生错误: {err_msg}')
        finally:
            sys.stdout = original_stdout
            self.root.after(0, lambda: self._on_processing_done(status, err_msg, params['output_video']))

    def _on_processing_done(self, status: str, err_msg: str, output_video: str) -> None:
        self.running = False
        if self.closing:
            return   # 窗口正在关闭，由 _close_when_worker_done 负责销毁，不再弹窗
        self.btn_start.set_enabled(True)
        self.btn_start.set_text('开始处理')
        self.btn_cancel.set_enabled(False)
        self.btn_cancel.set_text('取消')

        if status == 'success':
            self.progress_var.set(100.0)
            self.percent_var.set('100%')
            self.stage_var.set('处理完成')
            if messagebox.askyesno('处理完成', f'视频已输出至：\n{output_video}\n\n是否打开输出文件夹？'):
                self.open_output_dir()
        elif status == 'cancelled':
            self.stage_var.set('已取消')
            messagebox.showinfo('已取消', '任务已取消。')
        else:
            self.stage_var.set('处理失败')
            messagebox.showerror('处理失败', f'处理过程中发生错误：\n{err_msg}')

    def on_close(self) -> None:
        if self.closing:
            return
        self._save_current_preferences()
        if self.running:
            if not messagebox.askyesno('确认退出', '当前仍有处理任务在运行，确定要终止并退出吗？'):
                return
            # 等工作线程结束（终止 FFmpeg 并清理临时目录）后再销毁窗口，
            # 否则守护线程随解释器退出被强杀，会在 %TEMP% 留下整片大小的分段文件。
            self.closing = True
            self.cancel_processing()
            self.close_deadline = time.monotonic() + 15.0
            self._close_when_worker_done()
            return
        self.root.destroy()

    def _close_when_worker_done(self) -> None:
        worker = self.worker
        if worker is not None and worker.is_alive() and time.monotonic() < self.close_deadline:
            self.root.after(100, self._close_when_worker_done)
            return
        self.root.destroy()


def main() -> None:
    enable_high_dpi()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
