"""桌面悬浮插件界面与系统托盘：贴合微信窗口停靠，支持一键快速打开与全局快捷键触发。"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, scrolledtext
from typing import Optional

from PIL import Image, ImageDraw
import pystray

from .config import AppConfig, save_config
from .exporter import allocate_task_dir, export_extraction_result
from .extractor import ChatRecordExtractor, ExtractionResult
from .ocr_engine import OcrEngineWrapper
from .win_api import (
    find_chat_record_windows,
    find_wechat_main_window,
    poll_hotkey_messages,
    register_global_hotkey,
    unregister_global_hotkey,
)

# Win32 热键修饰符常量
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
VK_E = 0x45
VK_X = 0x58
VK_S = 0x53
VK_F8 = 0x77
HOTKEY_OPEN_AND_EXTRACT = 1  # Ctrl + Shift + E
HOTKEY_EXTRACT_CURRENT = 2   # Ctrl + Shift + X
HOTKEY_STOP_F8 = 3           # F8 急停
HOTKEY_STOP_CTRL_S = 4       # Ctrl + Shift + S 急停


def _create_tray_icon_image() -> Image.Image:
    """绘制微信绿风格的轻量托盘图标。"""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(7, 193, 96, 255))
    draw.rounded_rectangle((16, 16, 48, 38), radius=6, fill=(255, 255, 255, 255))
    draw.polygon([(24, 38), (32, 38), (22, 48)], fill=(255, 255, 255, 255))
    return img


class FloatingPluginApp:
    """微信合并转发聊天记录提取悬浮插件主程序。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.ocr = OcrEngineWrapper(backend=config.ocr_backend)
        self.extractor = ChatRecordExtractor(config=config, ocr=self.ocr)

        self.root = tk.Tk()
        self.root.title("微信资料提取插件")
        self.root.overrideredirect(True)  # 无边框悬浮插件条
        self.root.attributes("-topmost", config.topmost)
        self.root.configure(bg="#1E2329")

        self._ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._is_running = False
        self._expanded = False
        self._user_dragged = False
        self._snap_tick = 0
        self._last_result: Optional[ExtractionResult] = None

        self._drag_start_x = 0
        self._drag_start_y = 0

        self.var_hd = tk.BooleanVar(value=config.hd_image_mode)
        self.var_fast_ocr = tk.BooleanVar(value=config.ocr_backend == "winrt")
        self.var_compact_ts = tk.BooleanVar(value=config.compact_timestamps)
        self.var_zip = tk.BooleanVar(value=config.create_zip)
        self.var_follow = tk.BooleanVar(value=config.follow_wechat)
        self.var_topmost = tk.BooleanVar(value=config.topmost)

        self._build_ui()
        self._position_initial()

        self._tray_icon: Optional[pystray.Icon] = None
        self._hotkey_thread: Optional[threading.Thread] = None
        self._hotkey_stop = threading.Event()

    def _build_ui(self) -> None:
        """构建简洁现代的深色悬浮条与可折叠详情面板。"""
        outer = tk.Frame(self.root, bg="#1E2329", highlightbackground="#363D47", highlightthickness=1)
        outer.pack(fill="both", expand=True)

        # 顶部拖动标题栏
        header = tk.Frame(outer, bg="#262C34", height=32)
        header.pack(fill="x")
        header.bind("<ButtonPress-1>", self._on_drag_start)
        header.bind("<B1-Motion>", self._on_drag_move)

        title_lbl = tk.Label(
            header,
            text="📎 微信资料提取助手",
            bg="#262C34",
            fg="#E5E7EB",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=8,
            pady=5,
        )
        title_lbl.pack(side="left")
        title_lbl.bind("<ButtonPress-1>", self._on_drag_start)
        title_lbl.bind("<B1-Motion>", self._on_drag_move)

        btn_hide = tk.Button(
            header,
            text="—",
            command=self.hide_to_tray,
            bg="#262C34",
            fg="#9CA3AF",
            activebackground="#374151",
            activeforeground="#FFFFFF",
            bd=0,
            padx=7,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        )
        btn_hide.pack(side="right")

        btn_close = tk.Button(
            header,
            text="✕",
            command=self.quit_app,
            bg="#262C34",
            fg="#9CA3AF",
            activebackground="#B91C1C",
            activeforeground="#FFFFFF",
            bd=0,
            padx=7,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        )
        btn_close.pack(side="right")

        # 主操作区
        actions = tk.Frame(outer, bg="#1E2329", padx=10, pady=8)
        actions.pack(fill="x")

        self.btn_quick = tk.Button(
            actions,
            text="⚡ 一键打开并提取 (Ctrl+Shift+E)",
            command=lambda: self.start_extraction(auto_open_card=True),
            bg="#07C160",
            fg="#FFFFFF",
            activebackground="#06AD56",
            activeforeground="#FFFFFF",
            bd=0,
            pady=7,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.btn_quick.pack(fill="x", pady=(0, 6))

        row2 = tk.Frame(actions, bg="#1E2329")
        row2.pack(fill="x")

        self.btn_current = tk.Button(
            row2,
            text="📄 提取已打开窗口 (Ctrl+Shift+X)",
            command=lambda: self.start_extraction(auto_open_card=False),
            bg="#2E3640",
            fg="#E5E7EB",
            activebackground="#3B4552",
            activeforeground="#FFFFFF",
            bd=0,
            pady=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        )
        self.btn_current.pack(side="left", fill="x", expand=True)

        self.btn_stop = tk.Button(
            row2,
            text="⏹ 停止 (F8/Esc)",
            command=self.stop_extraction,
            bg="#7F1D1D",
            fg="#FECACA",
            activebackground="#991B1B",
            activeforeground="#FFFFFF",
            bd=0,
            padx=10,
            pady=6,
            cursor="hand2",
            state="disabled",
            font=("Microsoft YaHei UI", 8),
        )
        self.btn_stop.pack(side="left", padx=(6, 0))

        # 状态提示 + 展开开关
        status_row = tk.Frame(outer, bg="#1E2329", padx=10, pady=2)
        status_row.pack(fill="x")

        self.lbl_status = tk.Label(
            status_row,
            text="就绪：可识别「聊天记录」卡片并自动提取",
            bg="#1E2329",
            fg="#9CA3AF",
            anchor="w",
            font=("Microsoft YaHei UI", 8),
        )
        self.lbl_status.pack(side="left", fill="x", expand=True)

        self.btn_toggle = tk.Button(
            status_row,
            text="⚙ 详情 ▾",
            command=self._toggle_panel,
            bg="#1E2329",
            fg="#60A5FA",
            activebackground="#262C34",
            activeforeground="#93C5FD",
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        )
        self.btn_toggle.pack(side="right")

        # 完成后的快捷结果栏（默认隐藏，提取完成后显示）
        self.result_bar = tk.Frame(outer, bg="#17202A", padx=10, pady=6)
        tk.Button(
            self.result_bar,
            text="📂 打开目录",
            command=self._open_last_dir,
            bg="#263238",
            fg="#E5E7EB",
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", expand=True, fill="x", padx=(0, 4))

        tk.Button(
            self.result_bar,
            text="📝 看 Markdown",
            command=self._open_last_md,
            bg="#263238",
            fg="#E5E7EB",
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", expand=True, fill="x", padx=4)

        tk.Button(
            self.result_bar,
            text="📦 定位 ZIP",
            command=self._reveal_last_zip,
            bg="#065F46",
            fg="#D1FAE5",
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", expand=True, fill="x", padx=(4, 0))

        # 可折叠设置与日志面板
        self.detail_panel = tk.Frame(outer, bg="#181C20", padx=10, pady=8)

        opts = tk.Frame(self.detail_panel, bg="#181C20")
        opts.pack(fill="x", pady=(0, 6))

        for text, var, cmd in [
            ("提取高清原图（取消勾选可提速，直接裁剪）", self.var_hd, self._sync_config),
            ("极速 OCR 模式（Windows 原生，速度快 8 倍）", self.var_fast_ocr, self._sync_config),
            ("精简重复时间戳（避免每条消息重复日期）", self.var_compact_ts, self._sync_config),
            ("自动生成云盘上传 ZIP 包", self.var_zip, self._sync_config),
            ("悬浮窗自动贴合微信窗口", self.var_follow, self._on_follow_toggle),
            ("始终窗口置顶", self.var_topmost, self._on_topmost_toggle),
        ]:
            cb = tk.Checkbutton(
                opts,
                text=text,
                variable=var,
                command=cmd,
                bg="#181C20",
                fg="#D1D5DB",
                selectcolor="#111827",
                activebackground="#181C20",
                activeforeground="#FFFFFF",
                font=("Microsoft YaHei UI", 8),
                anchor="w",
            )
            cb.pack(fill="x")

        dir_row = tk.Frame(self.detail_panel, bg="#181C20")
        dir_row.pack(fill="x", pady=(2, 6))
        tk.Button(
            dir_row,
            text="📁 更改导出目录",
            command=self._choose_output_dir,
            bg="#2E3640",
            fg="#E5E7EB",
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        tk.Button(
            dir_row,
            text="打开总输出文件夹",
            command=lambda: self._open_path(self.config.resolved_output_dir()),
            bg="#2E3640",
            fg="#93C5FD",
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            self.detail_panel,
            height=7,
            width=36,
            bg="#111417",
            fg="#D1D5DB",
            insertbackground="#FFFFFF",
            bd=0,
            font=("Consolas", 8),
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True)

    def _position_initial(self) -> None:
        self.root.update_idletasks()
        self._snap_to_wechat(force=True)

    def _snap_to_wechat(self, force: bool = False) -> None:
        if not force and (not self.var_follow.get() or self._user_dragged):
            return
        win = find_wechat_main_window()
        win_w = max(295, self.root.winfo_reqwidth())
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()

        if win is not None:
            _, top, right, _ = win.rect
            x = right + 8
            if x + win_w > screen_w - 10:
                x = max(10, right - win_w - 12)
            y = max(10, min(top + 42, screen_h - 220))
        else:
            x = screen_w - win_w - 24
            y = 80
        self.root.geometry(f"+{x}+{y}")

    def _on_drag_start(self, event: tk.Event) -> None:
        self._drag_start_x = event.x
        self._drag_start_y = event.y

    def _on_drag_move(self, event: tk.Event) -> None:
        self._user_dragged = True
        x = self.root.winfo_x() + (event.x - self._drag_start_x)
        y = self.root.winfo_y() + (event.y - self._drag_start_y)
        self.root.geometry(f"+{x}+{y}")

    def _toggle_panel(self) -> None:
        self._expanded = not self._expanded
        if self._expanded:
            self.detail_panel.pack(fill="both", expand=True)
            self.btn_toggle.configure(text="⚙ 收起 ▴")
        else:
            self.detail_panel.pack_forget()
            self.btn_toggle.configure(text="⚙ 详情 ▾")

    def _sync_config(self) -> None:
        self.config.hd_image_mode = self.var_hd.get()
        self.config.ocr_backend = "winrt" if self.var_fast_ocr.get() else "auto"
        self.ocr.backend = self.config.ocr_backend
        self.config.compact_timestamps = self.var_compact_ts.get()
        self.config.create_zip = self.var_zip.get()
        self.config.follow_wechat = self.var_follow.get()
        self.config.topmost = self.var_topmost.get()
        save_config(self.config)

    def _on_follow_toggle(self) -> None:
        self._user_dragged = False
        self._sync_config()
        if self.var_follow.get():
            self._snap_to_wechat(force=True)

    def _on_topmost_toggle(self) -> None:
        self._sync_config()
        self.root.attributes("-topmost", self.var_topmost.get())

    def _choose_output_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=str(self.config.resolved_output_dir()), title="选择资料保存目录")
        if chosen:
            self.config.output_dir = chosen
            save_config(self.config)
            self._append_log(f"导出目录已更新：{chosen}")

    def _append_log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{stamp}] {msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _set_running_state(self, running: bool) -> None:
        self._is_running = running
        self.btn_quick.configure(state="disabled" if running else "normal")
        self.btn_current.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _dodge_record_window(self) -> None:
        """运行提取时将悬浮条主动避让到聊天记录弹窗外侧，防止遮挡原图点击区域。"""
        wins = find_chat_record_windows()
        if not wins:
            return
        l, t, r, _ = wins[0].rect
        win_w = max(295, self.root.winfo_width())
        screen_w = self.root.winfo_screenwidth()
        # 优先放弹窗右侧，放不下则放弹窗左侧，再放不下放屏幕左上角
        if r + 12 + win_w <= screen_w:
            nx = r + 12
        elif l - win_w - 12 >= 8:
            nx = l - win_w - 12
        else:
            nx = 12
        ny = max(12, t)
        self.root.geometry(f"+{nx}+{ny}")

    def start_extraction(self, auto_open_card: bool) -> None:
        """在后台线程启动提取任务，避免阻塞 GUI 主循环。"""
        if self._is_running:
            return
        self._sync_config()
        self._stop_event.clear()
        self.result_bar.pack_forget()
        self._set_running_state(True)
        self._dodge_record_window()
        self.lbl_status.configure(text="正在提取...（按 Esc 或 F8 可随时急停）", fg="#FBBF24")
        self._append_log("开始任务：" + ("自动识别卡片并提取" if auto_open_card else "提取当前已打开窗口"))

        def _worker() -> None:
            try:
                save_dir = allocate_task_dir(self.config.resolved_output_dir())
                log_fn = lambda m: self._ui_queue.put(("log", m))
                prog_fn = lambda p, t, i: self._ui_queue.put(("prog", p, t, i))

                if auto_open_card:
                    res = self.extractor.run_quick_open_and_extract(
                        save_dir=save_dir,
                        stop_event=self._stop_event,
                        log_cb=log_fn,
                        progress_cb=prog_fn,
                    )
                else:
                    res = self.extractor.extract_current_window(
                        save_dir=save_dir,
                        stop_event=self._stop_event,
                        log_cb=log_fn,
                        progress_cb=prog_fn,
                    )

                if res is not None:
                    export_extraction_result(res, self.config)
                    self._ui_queue.put(("done", res))
                else:
                    # 清理空目录
                    try:
                        if not any((save_dir / "images").iterdir()):
                            (save_dir / "images").rmdir()
                        if not any(save_dir.iterdir()):
                            save_dir.rmdir()
                    except Exception:
                        pass
                    self._ui_queue.put(("fail", "未检测到目标聊天记录，请确认微信窗口可见。"))
            except Exception as exc:
                self._ui_queue.put(("fail", f"提取异常：{exc}"))

        self._worker_thread = threading.Thread(target=_worker, daemon=True, name="extract-worker")
        self._worker_thread.start()

    def stop_extraction(self) -> None:
        if self._is_running:
            self._stop_event.set()
            self.lbl_status.configure(text="正在停止并整理已抓取的内容...", fg="#F87171")

    def _poll_ui_queue(self) -> None:
        while not self._ui_queue.empty():
            ev = self._ui_queue.get_nowait()
            kind = ev[0]
            if kind == "log":
                self._append_log(ev[1])
            elif kind == "prog":
                _, page, text_cnt, img_cnt = ev
                self.lbl_status.configure(
                    text=f"第 {page} 屏 | 文字 {text_cnt} 行 | 图片 {img_cnt} 张",
                    fg="#60A5FA",
                )
            elif kind == "done":
                res: ExtractionResult = ev[1]
                self._last_result = res
                self._set_running_state(False)
                self.lbl_status.configure(
                    text=f"完成({res.elapsed_sec:.1f}s)！{res.text_count} 行文字 / {res.image_count} 张图片",
                    fg="#34D399",
                )
                self._append_log(f"导出目录：{res.output_dir}")
                if res.zip_path:
                    self._append_log(f"云盘上传 ZIP：{res.zip_path.name}")
                if self._expanded:
                    self.result_bar.pack(fill="x", before=self.detail_panel)
                else:
                    self.result_bar.pack(fill="x")
            elif kind == "fail":
                self._set_running_state(False)
                self.lbl_status.configure(text=ev[1], fg="#F87171")
                self._append_log(ev[1])
            elif kind == "hotkey":
                hk_id = ev[1]
                if hk_id == HOTKEY_OPEN_AND_EXTRACT:
                    self.start_extraction(auto_open_card=True)
                elif hk_id == HOTKEY_EXTRACT_CURRENT:
                    self.start_extraction(auto_open_card=False)
                elif hk_id in {HOTKEY_STOP_F8, HOTKEY_STOP_CTRL_S}:
                    self.stop_extraction()
            elif kind == "show":
                self.show_window()
            elif kind == "quit":
                self.quit_app()
                return

        self._snap_tick += 1
        if self._is_running:
            if self._snap_tick % 4 == 0:
                self._dodge_if_overlapping()
        elif self._snap_tick % 8 == 0:
            self._snap_to_wechat(force=False)

        self.root.after(120, self._poll_ui_queue)

    def _dodge_if_overlapping(self) -> None:
        """若运行期间新弹出的聊天记录窗与悬浮条矩形重叠，立刻移开避免点击原图时误触。"""
        wins = find_chat_record_windows()
        if not wins:
            return
        rl, rt, rr, rb = wins[0].rect
        fx1 = self.root.winfo_x()
        fy1 = self.root.winfo_y()
        fx2 = fx1 + max(295, self.root.winfo_width())
        fy2 = fy1 + max(120, self.root.winfo_height())
        if not (fx2 <= rl or fx1 >= rr or fy2 <= rt or fy1 >= rb):
            self._dodge_record_window()

    def _open_path(self, path: Optional[Path]) -> None:
        if path and path.exists():
            os.startfile(str(path))

    def _open_last_dir(self) -> None:
        if self._last_result:
            self._open_path(self._last_result.output_dir)

    def _open_last_md(self) -> None:
        if self._last_result:
            self._open_path(self._last_result.markdown_path)

    def _reveal_last_zip(self) -> None:
        if self._last_result and self._last_result.zip_path and self._last_result.zip_path.exists():
            subprocess.Popen(["explorer", "/select,", str(self._last_result.zip_path)])
        elif self._last_result:
            self._open_path(self._last_result.output_dir)

    def _start_hotkey_loop(self) -> None:
        """在独立线程注册并监听 Windows 全局热键。"""
        def _loop() -> None:
            ok1 = register_global_hotkey(HOTKEY_OPEN_AND_EXTRACT, MOD_CONTROL | MOD_SHIFT, VK_E)
            ok2 = register_global_hotkey(HOTKEY_EXTRACT_CURRENT, MOD_CONTROL | MOD_SHIFT, VK_X)
            ok3 = register_global_hotkey(HOTKEY_STOP_F8, 0, VK_F8)
            ok4 = register_global_hotkey(HOTKEY_STOP_CTRL_S, MOD_CONTROL | MOD_SHIFT, VK_S)
            if ok1:
                self._ui_queue.put(("log", "全局热键已就绪：Ctrl+Shift+E 打开并提取"))
            if ok2:
                self._ui_queue.put(("log", "全局热键已就绪：Ctrl+Shift+X 提取当前窗口"))
            if ok3 or ok4:
                self._ui_queue.put(("log", "急停热键已就绪：Esc / F8 / Ctrl+Shift+S"))
            try:
                while not self._hotkey_stop.is_set():
                    for hk_id in poll_hotkey_messages():
                        self._ui_queue.put(("hotkey", hk_id))
                    time.sleep(0.04)
            finally:
                if ok1:
                    unregister_global_hotkey(HOTKEY_OPEN_AND_EXTRACT)
                if ok2:
                    unregister_global_hotkey(HOTKEY_EXTRACT_CURRENT)
                if ok3:
                    unregister_global_hotkey(HOTKEY_STOP_F8)
                if ok4:
                    unregister_global_hotkey(HOTKEY_STOP_CTRL_S)

        self._hotkey_thread = threading.Thread(target=_loop, daemon=True, name="hotkey-pump")
        self._hotkey_thread.start()

    def _start_tray(self) -> None:
        """启动系统托盘图标。"""
        menu = pystray.Menu(
            pystray.MenuItem("显示悬浮插件条", lambda: self._ui_queue.put(("show",))),
            pystray.MenuItem(
                "一键打开卡片并提取 (Ctrl+Shift+E)",
                lambda: self._ui_queue.put(("hotkey", HOTKEY_OPEN_AND_EXTRACT)),
            ),
            pystray.MenuItem(
                "提取当前聊天记录窗口 (Ctrl+Shift+X)",
                lambda: self._ui_queue.put(("hotkey", HOTKEY_EXTRACT_CURRENT)),
            ),
            pystray.MenuItem("打开输出目录", lambda: self._open_path(self.config.resolved_output_dir())),
            pystray.MenuItem("退出", lambda: self._ui_queue.put(("quit",))),
        )
        self._tray_icon = pystray.Icon("wx_record_extractor", _create_tray_icon_image(), "微信资料提取助手", menu)
        threading.Thread(target=self._tray_icon.run, daemon=True, name="tray-thread").start()

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.attributes("-topmost", self.var_topmost.get())
        self._snap_to_wechat(force=False)

    def hide_to_tray(self) -> None:
        self.root.withdraw()

    def quit_app(self) -> None:
        self._stop_event.set()
        self._hotkey_stop.set()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()

    def run(self) -> None:
        """启动 OCR 预热、全局热键、系统托盘与界面事件循环。"""
        self.ocr.warmup_async()
        self._start_hotkey_loop()
        self._start_tray()
        self.root.after(120, self._poll_ui_queue)
        self.root.mainloop()
