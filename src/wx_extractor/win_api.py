"""Windows 底层交互封装：DPI 感知、微信窗口探测、截图、滚轮滚动与剪贴板原图读取。"""

from __future__ import annotations

import ctypes
import io
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import List, Optional, Tuple

import psutil
import pyautogui
import win32api
import win32clipboard
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageGrab

# 禁用 PyAutoGUI 角落触发异常与每步隐藏的 100ms 停顿，由业务流程自行精准控制节奏
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.0

WECHAT_PROCESS_NAMES = {"weixin.exe", "wechat.exe", "wechatappex.exe"}
WECHAT_MAIN_TITLES = {"微信", "WeChat"}


def enable_dpi_awareness() -> None:
    """开启 Per-Monitor v2 DPI 感知，保证物理像素坐标与截图区域完全对齐。"""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


@dataclass
class WindowInfo:
    """描述一个可见微信窗口的元数据。"""

    hwnd: int
    pid: int
    process_name: str
    class_name: str
    title: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom)

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)


def _get_process_name(pid: int) -> str:
    try:
        return psutil.Process(pid).name().lower()
    except Exception:
        return ""


def list_wechat_windows() -> List[WindowInfo]:
    """枚举当前所有可见且尺寸合理的微信窗口（兼容微信 4.x 与 3.9）。"""
    results: List[WindowInfo] = []

    def _enum_cb(hwnd: int, _: object) -> None:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return
        try:
            rect = win32gui.GetWindowRect(hwnd)
        except Exception:
            return
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        if w < 180 or h < 180:
            return

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        proc_name = _get_process_name(pid)
        if proc_name not in WECHAT_PROCESS_NAMES:
            return

        cls = win32gui.GetClassName(hwnd)
        title = win32gui.GetWindowText(hwnd) or ""
        results.append(
            WindowInfo(
                hwnd=hwnd,
                pid=pid,
                process_name=proc_name,
                class_name=cls,
                title=title,
                rect=rect,
            )
        )

    win32gui.EnumWindows(_enum_cb, None)
    return results


def find_wechat_main_window() -> Optional[WindowInfo]:
    """查找微信主窗口。优先匹配标题为'微信'/'WeChat'或面积最大的主窗口。"""
    wins = list_wechat_windows()
    if not wins:
        return None

    for w in wins:
        if w.title in WECHAT_MAIN_TITLES or w.class_name == "WeChatMainWndForPC":
            return w

    # 兜底：排除已知聊天记录窗后取面积最大者
    candidates = [w for w in wins if "聊天记录" not in w.title]
    if candidates:
        return max(candidates, key=lambda x: x.area)
    return max(wins, key=lambda x: x.area)


def find_chat_record_windows() -> List[WindowInfo]:
    """查找已打开的「聊天记录」详情弹窗。"""
    wins = list_wechat_windows()
    explicit = [
        w
        for w in wins
        if ("聊天记录" in w.title or w.class_name in {"ChatRecordWnd", "MsgRecordWnd"})
    ]
    if explicit:
        return explicit

    # 微信 4.x 某些情况下弹窗标题可能不固定，排除主窗口和极小窗口作为候选
    main_win = find_wechat_main_window()
    main_hwnd = main_win.hwnd if main_win else None
    return [
        w
        for w in wins
        if w.hwnd != main_hwnd
        and w.title not in WECHAT_MAIN_TITLES
        and 300 <= w.width <= 1100
        and 350 <= w.height <= 1200
    ]


def find_new_windows_by_pid(
    target_pids: set[int],
    exclude_hwnds: set[int],
    min_size: int = 160,
) -> List[int]:
    """极速枚举属于指定 PID 集合的新弹出可见窗口（纯 Win32 整数比对，避免 psutil 开销）。"""
    found: List[int] = []

    def _cb(hwnd: int, _: object) -> None:
        if hwnd in exclude_hwnds or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid not in target_pids:
            return
        try:
            rect = win32gui.GetWindowRect(hwnd)
        except Exception:
            return
        if (rect[2] - rect[0]) >= min_size and (rect[3] - rect[1]) >= min_size:
            found.append(hwnd)

    win32gui.EnumWindows(_cb, None)
    return found


def get_wechat_pids() -> set[int]:
    """获取当前所有微信相关进程 PID 集合。"""
    pids: set[int] = set()
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in WECHAT_PROCESS_NAMES:
                pids.add(int(proc.info["pid"]))
        except Exception:
            continue
    return pids


def focus_window(hwnd: int) -> bool:
    """安全将目标窗口恢复并置顶激活（若已在前台则零等待直接返回）。"""
    if not win32gui.IsWindow(hwnd):
        return False
    try:
        if win32gui.GetForegroundWindow() == hwnd and not win32gui.IsIconic(hwnd):
            return True
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        # 通过 AttachThreadInput 提高 SetForegroundWindow 成功率
        fg = win32gui.GetForegroundWindow()
        cur_tid = win32api.GetCurrentThreadId()
        fg_tid, _ = win32process.GetWindowThreadProcessId(fg) if fg else (0, 0)
        attached = False
        if fg_tid and fg_tid != cur_tid:
            try:
                win32process.AttachThreadInput(cur_tid, fg_tid, True)
                attached = True
            except Exception:
                attached = False
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                try:
                    win32process.AttachThreadInput(cur_tid, fg_tid, False)
                except Exception:
                    pass
        time.sleep(0.06)
        return True
    except Exception:
        return False


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """获取窗口实时矩形坐标，失败返回 None。"""
    if not win32gui.IsWindow(hwnd):
        return None
    try:
        return win32gui.GetWindowRect(hwnd)
    except Exception:
        return None


def capture_rect(rect: Tuple[int, int, int, int]) -> Image.Image:
    """截取屏幕指定物理像素矩形区域，返回 RGB PIL.Image。"""
    img = ImageGrab.grab(bbox=rect, all_screens=True)
    return img.convert("RGB")


def capture_window_client(
    hwnd: int,
    crop_offsets: Tuple[int, int, int, int],
    use_print_window: bool = True,
) -> Optional[Image.Image]:
    """优先通过 PrintWindow(PW_RENDERFULLCONTENT) 离屏捕获指定窗口并裁剪掉边框/标题栏。

    优点：即使悬浮窗、任务栏或其他窗口覆盖在目标窗口上方，也不会污染截图内容。
    若 PrintWindow 失败或返回纯黑/空白，自动降级为屏幕矩形截图。
    """
    rect = get_window_rect(hwnd)
    if rect is None:
        return None
    l, t, r, b = rect
    w, h = r - l, b - t
    if w <= 20 or h <= 20:
        return None

    left_pad, top_pad, right_pad, bottom_pad = crop_offsets
    if use_print_window:
        hwnd_dc = None
        mfc_dc = None
        save_dc = None
        bmp = None
        try:
            hwnd_dc = win32gui.GetWindowDC(hwnd)
            mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(mfc_dc, w, h)
            save_dc.SelectObject(bmp)
            # PW_RENDERFULLCONTENT = 2，支持 Qt/Chromium/DirectComposition 离屏渲染内容
            ok = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
            if ok:
                info = bmp.GetInfo()
                raw = bmp.GetBitmapBits(True)
                full_im = Image.frombuffer(
                    "RGB",
                    (info["bmWidth"], info["bmHeight"]),
                    raw,
                    "raw",
                    "BGRX",
                    0,
                    1,
                )
                # 确认非全黑无效帧
                extrema = full_im.convert("L").getextrema()
                if extrema and extrema[1] > 10:
                    cx1 = max(0, left_pad)
                    cy1 = max(0, top_pad)
                    cx2 = max(cx1 + 10, w - max(0, right_pad))
                    cy2 = max(cy1 + 10, h - max(0, bottom_pad))
                    return full_im.crop((cx1, cy1, cx2, cy2))
        except Exception:
            pass
        finally:
            try:
                if bmp is not None:
                    win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            try:
                if save_dc is not None:
                    save_dc.DeleteDC()
            except Exception:
                pass
            try:
                if mfc_dc is not None:
                    mfc_dc.DeleteDC()
            except Exception:
                pass
            try:
                if hwnd_dc is not None:
                    win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    return capture_rect((l + left_pad, t + top_pad, r - right_pad, b - bottom_pad))


def get_cursor_pos() -> Tuple[int, int]:
    """获取当前鼠标物理屏幕坐标。"""
    return win32api.GetCursorPos()


def set_cursor_pos(x: int, y: int) -> None:
    """瞬间设置鼠标位置（不带动画）。"""
    ctypes.windll.user32.SetCursorPos(int(x), int(y))


def click_at(x: int, y: int, move_duration: float = 0.0, restore_cursor: bool = False) -> None:
    """点击指定屏幕物理坐标，可选点击后立刻归还鼠标指针位置。"""
    prev = get_cursor_pos() if restore_cursor else None
    if move_duration > 0:
        pyautogui.moveTo(x, y, duration=move_duration)
    else:
        set_cursor_pos(x, y)
    pyautogui.click(x, y)
    if prev is not None:
        set_cursor_pos(prev[0], prev[1])


def scroll_at(x: int, y: int, clicks_down: int, restore_cursor: bool = True) -> None:
    """在指定坐标处向下滚动鼠标滚轮，并默认立刻归还鼠标原位，避免锁死用户鼠标。"""
    prev = get_cursor_pos() if restore_cursor else None
    set_cursor_pos(x, y)
    pyautogui.scroll(-abs(clicks_down) * 120, x=x, y=y)
    if prev is not None:
        set_cursor_pos(prev[0], prev[1])


def send_ctrl_c() -> None:
    """发送 Ctrl+C 组合键。"""
    pyautogui.hotkey("ctrl", "c")


def send_esc() -> None:
    """发送 Esc 键（用于关闭看图预览窗口）。"""
    pyautogui.press("esc")


def close_window_async(hwnd: int) -> None:
    """向指定窗口发送 WM_CLOSE 消息，仅关闭目标弹窗而不影响其他窗口。"""
    if win32gui.IsWindow(hwnd):
        win32api.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)


def is_esc_pressed() -> bool:
    """检测用户当前是否按下物理 Esc 键。"""
    return bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000)


def get_clipboard_seq() -> int:
    """获取当前系统剪贴板变更序号，用于判断是否写入了新内容。"""
    return ctypes.windll.user32.GetClipboardSequenceNumber()


def read_clipboard_image() -> Optional[Image.Image]:
    """从 Windows 剪贴板无损读取图片（优先 PNG 格式，其次 DIB/ImageGrab）。"""
    # 先尝试 Pillow 原生剪贴板读取（支持 CF_DIB / 文件列表）
    try:
        grabbed = ImageGrab.grabclipboard()
        if isinstance(grabbed, Image.Image):
            return grabbed.convert("RGB")
        if isinstance(grabbed, list):
            for p in grabbed:
                try:
                    return Image.open(p).convert("RGB")
                except Exception:
                    continue
    except Exception:
        pass

    # 兜底：尝试直接读取注册的 PNG 剪贴板格式
    try:
        png_fmt = win32clipboard.RegisterClipboardFormat("PNG")
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(png_fmt):
                data = win32clipboard.GetClipboardData(png_fmt)
                return Image.open(io.BytesIO(data)).convert("RGB")
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass
    return None


def register_global_hotkey(hotkey_id: int, modifiers: int, vk: int) -> bool:
    """在当前线程消息循环中注册全局热键。"""
    return bool(ctypes.windll.user32.RegisterHotKey(None, hotkey_id, modifiers, vk))


def unregister_global_hotkey(hotkey_id: int) -> None:
    """注销已注册的全局热键。"""
    ctypes.windll.user32.UnregisterHotKey(None, hotkey_id)


def poll_hotkey_messages() -> List[int]:
    """非阻塞轮询当前线程的 WM_HOTKEY 消息，返回触发的 hotkey_id 列表。"""
    triggered: List[int] = []
    msg = wintypes.MSG()
    pm_remove = 0x0001
    wm_hotkey = 0x0312
    while ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, wm_hotkey, wm_hotkey, pm_remove):
        if msg.message == wm_hotkey:
            triggered.append(int(msg.wParam))
    return triggered
