"""核心提取引擎：PrintWindow 无遮挡截屏 + 像素级滚动位移对齐 + 原图字节/感知双重去重。"""

from __future__ import annotations

import difflib
import hashlib
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

import cv2
import numpy as np
import win32gui
from PIL import Image

from .card_locator import open_latest_chat_record
from .config import AppConfig
from .image_detector import DetectedImageBox, compute_dhash, detect_chat_images, is_duplicate_image
from .ocr_engine import OcrEngineWrapper, OcrLine, mask_boxes_for_ocr
from .win_api import (
    WindowInfo,
    capture_window_client,
    click_at,
    close_window_async,
    find_chat_record_windows,
    find_new_windows_by_pid,
    focus_window,
    get_clipboard_seq,
    get_wechat_pids,
    get_window_rect,
    is_esc_pressed,
    read_clipboard_image,
    scroll_at,
    send_ctrl_c,
    send_esc,
)


@dataclass
class ExtractedItem:
    """提取出的单条内容项（按时间流顺序排列的文字段落或图片）。"""

    kind: str  # "text" | "image"
    content: str  # text 时为正文，image 时为相对路径如 "images/img_001.png"
    image_path: Optional[Path] = None
    width: int = 0
    height: int = 0
    hd_from_clipboard: bool = False


@dataclass
class ExtractionResult:
    """单次提取任务的汇总结果。"""

    title: str
    items: List[ExtractedItem] = field(default_factory=list)
    output_dir: Optional[Path] = None
    markdown_path: Optional[Path] = None
    text_path: Optional[Path] = None
    html_path: Optional[Path] = None
    zip_path: Optional[Path] = None
    pages_scrolled: int = 0
    elapsed_sec: float = 0.0
    cancelled: bool = False

    @property
    def text_count(self) -> int:
        return sum(1 for it in self.items if it.kind == "text")

    @property
    def image_count(self) -> int:
        return sum(1 for it in self.items if it.kind == "image")


_PUNCT_TABLE = str.maketrans("（）：，。！？；【】“”‘’", "():,.!?;[]\"\"''")
_TIMESTAMP_RE = re.compile(
    r"^(?:"
    r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日(?:\s*\d{1,2}[:：]\d{2})?"
    r"|昨天(?:\s*\d{1,2}[:：]\d{2})?"
    r"|星期[一二三四五六日天](?:\s*\d{1,2}[:：]\d{2})?"
    r"|\d{1,2}[:：]\d{2}"
    r")$"
)


def _normalize_line(text: str) -> str:
    """规范化文本用于跨帧重叠匹配（去除多余空白并统一全角/半角标点）。"""
    return "".join(text.split()).translate(_PUNCT_TABLE)


def is_timestamp_line(text: str) -> bool:
    """判断一行是否为微信消息时间分隔行（如 '2026年12月24日13:29'）。"""
    return bool(_TIMESTAMP_RE.match(_normalize_line(text)))


def filter_and_compact_lines(
    lines: List[str],
    last_timestamp: Optional[str],
    window_title: str,
    compact_timestamps: bool = True,
) -> Tuple[List[str], Optional[str]]:
    """过滤重复时间戳与单行标题回显，返回清理后的文本行及最新时间戳。"""
    cleaned: List[str] = []
    cur_ts = last_timestamp
    title_norm = _normalize_line(window_title)

    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        norm = _normalize_line(s)
        if not norm:
            continue
        # 跳过纯年份截断碎片（如被裁掉半截的 '2026'）或孤立标点
        if re.fullmatch(r"20\d{2}", norm) or re.fullmatch(r"[|\-—.。,，:：]+", norm):
            continue
        # 跳过窗口标题回显
        if title_norm and norm == title_norm:
            continue
        if is_timestamp_line(s):
            if compact_timestamps:
                if cur_ts is not None and norm == _normalize_line(cur_ts):
                    continue
                cur_ts = s
        cleaned.append(s)
    return cleaned, cur_ts


def merge_incremental_lines(existing: List[str], new_lines: List[str]) -> List[str]:
    """将新滚动帧识别到的文字行增量拼接到已有行列表末尾，消除滚动重叠重复。"""
    cleaned_new = [ln.strip() for ln in new_lines if ln and ln.strip()]
    if not cleaned_new:
        return []
    if not existing:
        return cleaned_new

    tail_len = min(len(existing), 30)
    tail = existing[-tail_len:]
    tail_norm = [_normalize_line(x) for x in tail]
    new_norm = [_normalize_line(x) for x in cleaned_new]

    best_overlap = 0
    max_k = min(len(tail_norm), len(new_norm))
    for k in range(max_k, 0, -1):
        matched = 0
        for i in range(k):
            a = tail_norm[len(tail_norm) - k + i]
            b = new_norm[i]
            if a == b or (a and b and difflib.SequenceMatcher(None, a, b).ratio() >= 0.84):
                matched += 1
        if matched == k or (k >= 3 and matched >= k - 1):
            best_overlap = k
            break

    added = cleaned_new[best_overlap:]
    if best_overlap == 0 and added:
        recent = set(tail_norm[-6:])
        while added and _normalize_line(added[0]) in recent:
            added.pop(0)
    return added


def compute_vertical_scroll_shift(prev_frame: Image.Image, curr_frame: Image.Image) -> Optional[int]:
    """通过 OpenCV 模板匹配计算两帧之间的精确向下滚动像素位移 dy。

    成功时返回 dy (> 0)，失败（如滚过整屏无重叠或纯空白）返回 None。
    """
    if prev_frame.size != curr_frame.size:
        return None
    w, h = prev_frame.size
    if w < 120 or h < 200:
        return None

    x1 = int(w * 0.14)
    x2 = int(w * 0.88)
    prev_gray = cv2.cvtColor(np.asarray(prev_frame)[:, x1:x2], cv2.COLOR_RGB2GRAY)
    curr_gray = cv2.cvtColor(np.asarray(curr_frame)[:, x1:x2], cv2.COLOR_RGB2GRAY)

    # 先尝试常规中段条带（覆盖 dy <= 0.55*H），再尝试下段条带（覆盖 dy <= 0.82*H）
    bands = [
        (int(h * 0.42), int(h * 0.60), 0, int(h * 0.65)),
        (int(h * 0.68), int(h * 0.85), 0, int(h * 0.45)),
    ]
    for ty1, ty2, sy1, sy2 in bands:
        tpl = prev_gray[ty1:ty2, :]
        # 若模板区域几乎纯色，信息量不足则跳过该条带
        if float(np.std(tpl)) < 4.0:
            continue
        search = curr_gray[sy1:sy2, :]
        if search.shape[0] <= tpl.shape[0] or search.shape[1] < tpl.shape[1]:
            continue
        res = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if max_val >= 0.90:
            dy = ty1 - (sy1 + max_loc[1])
            if 10 <= dy <= int(h * 0.90):
                return int(dy)
    return None


def _frames_almost_identical(img_a: Image.Image, img_b: Image.Image, mad_threshold: float = 1.2) -> bool:
    """判断两张同尺寸窗口截图是否几乎完全一致（用于判定已滚动到底部）。"""
    if img_a.size != img_b.size:
        return False
    a = np.asarray(img_a.resize((240, 240)), dtype=np.int16)
    b = np.asarray(img_b.resize((240, 240)), dtype=np.int16)
    mad = float(np.mean(np.abs(a - b)))
    return mad < mad_threshold


def _line_inside_boxes(line: OcrLine, boxes: List[DetectedImageBox]) -> bool:
    """判断 OCR 文字行是否大面积落入已识别的图片缩略图内部。"""
    lx1, ly1, lx2, ly2 = line.bbox
    l_area = max(1, (lx2 - lx1) * (ly2 - ly1))
    for box in boxes:
        bx1, by1, bx2, by2 = box.bbox
        ix1, iy1 = max(lx1, bx1), max(ly1, by1)
        ix2, iy2 = min(lx2, bx2), min(ly2, by2)
        if ix2 > ix1 and iy2 > iy1:
            inter = (ix2 - ix1) * (iy2 - iy1)
            if inter / float(l_area) >= 0.72:
                return True
    return False


def _image_sha256(img: Image.Image) -> str:
    """计算图像解码像素的 SHA256 哈希，用于 100% 精准拦截重复保存的原图。"""
    return hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()


class ChatRecordExtractor:
    """协调自动打开卡片、无遮挡滚屏抓图与并发条带 OCR 的提取器。"""

    def __init__(self, config: AppConfig, ocr: OcrEngineWrapper) -> None:
        self.config = config
        self.ocr = ocr
        self._internal_esc = False

    def _check_user_abort(self, stop_event: threading.Event) -> bool:
        if stop_event.is_set():
            return True
        if not self._internal_esc and is_esc_pressed():
            stop_event.set()
            return True
        return False

    def run_quick_open_and_extract(
        self,
        save_dir: Path,
        stop_event: threading.Event,
        log_cb: Optional[Callable[[str], None]] = None,
        progress_cb: Optional[Callable[[int, int, int], None]] = None,
    ) -> Optional[ExtractionResult]:
        """先在微信主窗口自动识别并打开最新「聊天记录」卡片，再执行全量提取。"""
        win = open_latest_chat_record(self.ocr, log_cb=log_cb)
        if win is None:
            return None
        time.sleep(0.20)
        return self.extract_from_window(
            win=win,
            save_dir=save_dir,
            stop_event=stop_event,
            log_cb=log_cb,
            progress_cb=progress_cb,
        )

    def extract_current_window(
        self,
        save_dir: Path,
        stop_event: threading.Event,
        log_cb: Optional[Callable[[str], None]] = None,
        progress_cb: Optional[Callable[[int, int, int], None]] = None,
    ) -> Optional[ExtractionResult]:
        """提取当前已经打开的「聊天记录」窗口。"""
        wins = find_chat_record_windows()
        if not wins:
            if log_cb:
                log_cb("未检测到已打开的「聊天记录」窗口，请先打开一张聊天记录卡片或使用「一键打开并提取」。")
            return None
        return self.extract_from_window(
            win=wins[0],
            save_dir=save_dir,
            stop_event=stop_event,
            log_cb=log_cb,
            progress_cb=progress_cb,
        )

    def extract_from_window(
        self,
        win: WindowInfo,
        save_dir: Path,
        stop_event: threading.Event,
        log_cb: Optional[Callable[[str], None]] = None,
        progress_cb: Optional[Callable[[int, int, int], None]] = None,
    ) -> ExtractionResult:
        """从指定聊天记录窗口滚动提取文字与图片，保存到 save_dir。"""
        t_start = time.perf_counter()

        def _log(msg: str) -> None:
            if log_cb:
                log_cb(msg)

        images_dir = save_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        title = win.title.strip() or "群聊的聊天记录"
        result = ExtractionResult(title=title, output_dir=save_dir)

        focus_window(win.hwnd)
        wechat_pids = get_wechat_pids()
        if win.pid:
            wechat_pids.add(win.pid)

        seen_text_lines: List[str] = []
        last_timestamp: Optional[str] = None
        seen_thumb_hashes: List[int] = []
        seen_hd_hashes: List[int] = []
        seen_hd_sha256: Set[str] = set()
        seen_img_positions: List[Tuple[int, int]] = []  # (x, global_y)

        prev_frame: Optional[Image.Image] = None
        same_frame_streak = 0
        cum_scroll_y = 0
        image_seq = 0

        # 任务队列：(page_idx, strip_img, strip_y_offset, strip_boxes, saved_img_events, content_h)
        ocr_queue: "queue.Queue[Optional[Tuple[int, Image.Image, int, List[DetectedImageBox], List[Tuple[int, ExtractedItem]], int]]]" = queue.Queue()
        ocr_errors: List[Exception] = []

        def _ocr_worker() -> None:
            nonlocal last_timestamp
            prefer_fast = self.config.ocr_backend == "winrt"
            while True:
                task = ocr_queue.get()
                if task is None:
                    ocr_queue.task_done()
                    break
                page_idx, strip_img, y_offset, img_boxes, saved_img_events, content_h = task
                try:
                    # 将框选到该条带里的图片位置偏移到 strip 坐标后涂平
                    shifted_boxes = [
                        DetectedImageBox(
                            bbox=(
                                b.bbox[0],
                                max(0, b.bbox[1] - y_offset),
                                b.bbox[2],
                                max(0, b.bbox[3] - y_offset),
                            )
                        )
                        for b in img_boxes
                        if b.bbox[3] > y_offset
                    ]
                    ocr_input = mask_boxes_for_ocr(strip_img, [b.bbox for b in shifted_boxes])
                    ocr_lines = self.ocr.recognize(ocr_input, prefer_fast=prefer_fast)
                    text_lines = [ln for ln in ocr_lines if not _line_inside_boxes(ln, shifted_boxes)]

                    raw_strs = [ln.text for ln in text_lines]
                    added_strs = merge_incremental_lines(seen_text_lines, raw_strs)
                    seen_text_lines.extend(added_strs)

                    cleaned_strs, last_timestamp = filter_and_compact_lines(
                        added_strs,
                        last_timestamp=last_timestamp,
                        window_title=title,
                        compact_timestamps=self.config.compact_timestamps,
                    )

                    text_events: List[Tuple[int, ExtractedItem]] = []
                    search_start = max(0, len(text_lines) - len(added_strs) - 3)
                    for s in cleaned_strs:
                        y_pos = content_h
                        for idx in range(search_start, len(text_lines)):
                            if text_lines[idx].text.strip() == s:
                                y_pos = y_offset + text_lines[idx].center[1]
                                search_start = idx + 1
                                break
                        text_events.append((y_pos, ExtractedItem(kind="text", content=s)))

                    merged_events = sorted(text_events + saved_img_events, key=lambda pair: pair[0])
                    for _, ev in merged_events:
                        result.items.append(ev)

                    if progress_cb:
                        progress_cb(page_idx, result.text_count, result.image_count)
                except Exception as exc:
                    ocr_errors.append(exc)
                finally:
                    ocr_queue.task_done()

        worker = threading.Thread(target=_ocr_worker, daemon=True, name="ocr-consumer")
        worker.start()

        try:
            for page in range(1, self.config.max_scroll_pages + 1):
                if self._check_user_abort(stop_event):
                    result.cancelled = True
                    _log("收到停止指令（或按下 Esc），正在保存已提取内容...")
                    break

                rect = get_window_rect(win.hwnd)
                if rect is None:
                    _log("目标聊天记录窗口已关闭，提前结束提取。")
                    break

                crop_offsets = self._compute_crop_offsets(rect)
                content_rect = (
                    rect[0] + crop_offsets[0],
                    rect[1] + crop_offsets[1],
                    rect[2] - crop_offsets[2],
                    rect[3] - crop_offsets[3],
                )
                frame = capture_window_client(
                    win.hwnd,
                    crop_offsets=crop_offsets,
                    use_print_window=self.config.use_print_window,
                )
                if frame is None:
                    _log("窗口不可见，提前结束提取。")
                    break

                if prev_frame is not None and _frames_almost_identical(prev_frame, frame):
                    same_frame_streak += 1
                    if same_frame_streak >= 2:
                        _log("已滚动到底部，等待收尾...")
                        break
                else:
                    same_frame_streak = 0

                content_h = frame.height
                dy: Optional[int] = None
                if prev_frame is not None and same_frame_streak == 0:
                    dy = compute_vertical_scroll_shift(prev_frame, frame)
                    if dy is not None:
                        cum_scroll_y += dy
                    else:
                        cum_scroll_y += int(content_h * 0.55)

                prev_frame = frame
                result.pages_scrolled = page

                img_boxes = detect_chat_images(frame)
                saved_img_events: List[Tuple[int, ExtractedItem]] = []
                is_bottom_pass = same_frame_streak >= 1

                for box in img_boxes:
                    if self._check_user_abort(stop_event):
                        break
                    # 关键防重策略：除非已经到达底部，否则跳过紧贴上下边缘的半截缩略图，等滚入完整视野后再抓
                    if not is_bottom_pass and (box.bbox[1] <= 10 or box.bbox[3] >= content_h - 10):
                        continue

                    global_y = cum_scroll_y + box.center[1]
                    if any(abs(box.bbox[0] - px) < 42 and abs(global_y - py) < 58 for px, py in seen_img_positions):
                        continue

                    thumb = frame.crop(box.bbox)
                    dup_thumb, thumb_hash = is_duplicate_image(thumb, seen_thumb_hashes, max_dist=7)
                    if dup_thumb:
                        continue

                    final_img = thumb
                    from_clipboard = False
                    if self.config.hd_image_mode:
                        hd = self._try_fetch_hd_image(win, wechat_pids, content_rect, box, stop_event)
                        if hd is not None:
                            final_img = hd
                            from_clipboard = True

                    # 终极防重：抓到原图后校验像素 SHA256 与原图 dHash，彻底杜绝同一张图多次保存！
                    img_sha = _image_sha256(final_img)
                    dup_hd, hd_hash = is_duplicate_image(final_img, seen_hd_hashes, max_dist=5)
                    if img_sha in seen_hd_sha256 or dup_hd:
                        seen_thumb_hashes.append(thumb_hash)
                        seen_img_positions.append((box.bbox[0], global_y))
                        continue

                    seen_thumb_hashes.append(thumb_hash)
                    seen_hd_hashes.append(hd_hash)
                    seen_hd_sha256.add(img_sha)
                    seen_img_positions.append((box.bbox[0], global_y))

                    image_seq += 1
                    img_name = f"img_{image_seq:03d}.png"
                    img_path = images_dir / img_name
                    final_img.save(img_path, format="PNG")

                    item = ExtractedItem(
                        kind="image",
                        content=f"images/{img_name}",
                        image_path=img_path,
                        width=final_img.width,
                        height=final_img.height,
                        hd_from_clipboard=from_clipboard,
                    )
                    saved_img_events.append((box.center[1], item))

                # 按实际滚屏位移仅裁出新露出的下半部分条带送去 OCR，消除重复文字
                if dy is not None:
                    y_offset = max(0, content_h - dy - 28)
                    strip_img = frame.crop((0, y_offset, frame.width, content_h))
                else:
                    y_offset = 0
                    strip_img = frame

                ocr_queue.put((page, strip_img, y_offset, img_boxes, saved_img_events, content_h))

                if progress_cb:
                    progress_cb(page, result.text_count, image_seq)

                if self._check_user_abort(stop_event):
                    result.cancelled = True
                    break

                scroll_x = (content_rect[0] + content_rect[2]) // 2
                scroll_y = (content_rect[1] + content_rect[3]) // 2
                focus_window(win.hwnd)
                scroll_at(scroll_x, scroll_y, self.config.scroll_clicks, restore_cursor=True)
                # 分片等待，确保用户随时按 Esc 可 30ms 内响应
                sleep_end = time.time() + self.config.scroll_delay_sec
                while time.time() < sleep_end:
                    if self._check_user_abort(stop_event):
                        break
                    time.sleep(0.03)
        finally:
            ocr_queue.put(None)
            worker.join()

        if ocr_errors:
            _log(f"OCR 后台识别部分帧出现异常：{ocr_errors[0]}")

        result.elapsed_sec = round(time.perf_counter() - t_start, 2)
        _log(f"提取完成，共耗时 {result.elapsed_sec:.1f}s（{result.text_count} 行文字 / {result.image_count} 张图片）。")
        return result

    @staticmethod
    def _compute_crop_offsets(rect: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        """计算相对于窗口矩形的 (left_pad, top_pad, right_pad, bottom_pad)，避开阴影与标题栏。"""
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        top_pad = min(76, max(54, int(h * 0.078)))
        side_pad = min(18, max(12, int(w * 0.018)))
        bottom_pad = min(18, max(12, int(h * 0.018)))
        return (side_pad, top_pad, side_pad, bottom_pad)

    def _try_fetch_hd_image(
        self,
        record_win: WindowInfo,
        wechat_pids: set[int],
        content_rect: Tuple[int, int, int, int],
        box: DetectedImageBox,
        stop_event: threading.Event,
    ) -> Optional[Image.Image]:
        """尝试点击缩略图打开微信看图窗口，用 Ctrl+C 提取无损原图，然后 Esc 返回并归还鼠标位置。"""
        if stop_event.is_set():
            return None

        before_hwnds = self._snapshot_pid_hwnds(wechat_pids)
        before_seq = get_clipboard_seq()

        cx = content_rect[0] + box.center[0]
        cy = content_rect[1] + box.center[1]
        click_at(cx, cy, move_duration=0.0, restore_cursor=True)

        viewer_hwnd: Optional[int] = None
        deadline = time.time() + max(0.25, self.config.click_delay_sec)
        while time.time() < deadline:
            if self._check_user_abort(stop_event):
                return None
            time.sleep(0.025)
            new_wins = find_new_windows_by_pid(wechat_pids, before_hwnds, min_size=160)
            candidates = [h for h in new_wins if h != record_win.hwnd]
            if candidates:
                viewer_hwnd = candidates[0]
                break

        if viewer_hwnd is None:
            if win32gui.GetForegroundWindow() != record_win.hwnd:
                focus_window(record_win.hwnd)
            return None

        try:
            focus_window(viewer_hwnd)
            time.sleep(0.06)
            send_ctrl_c()
            clip_deadline = time.time() + 0.75
            while time.time() < clip_deadline:
                if self._check_user_abort(stop_event):
                    break
                if get_clipboard_seq() != before_seq:
                    img = read_clipboard_image()
                    if img is not None:
                        return img
                time.sleep(0.025)
        finally:
            close_window_async(viewer_hwnd)
            time.sleep(0.07)
            if win32gui.IsWindow(viewer_hwnd) and win32gui.IsWindowVisible(viewer_hwnd):
                self._internal_esc = True
                try:
                    send_esc()
                    time.sleep(0.06)
                finally:
                    self._internal_esc = False
            if win32gui.GetForegroundWindow() != record_win.hwnd:
                focus_window(record_win.hwnd)

        return None

    @staticmethod
    def _snapshot_pid_hwnds(target_pids: set[int]) -> set[int]:
        """快速记录当前属于微信进程集合的可见窗口句柄。"""
        return set(find_new_windows_by_pid(target_pids, set(), min_size=100))
