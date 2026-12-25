"""核心提取引擎：采用“极速滚屏抓图 + 后台并发遮罩 OCR”流水线提取全部文字与高清图片。"""

from __future__ import annotations

import difflib
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
import win32gui
from PIL import Image

from .card_locator import open_latest_chat_record
from .config import AppConfig
from .image_detector import DetectedImageBox, detect_chat_images, is_duplicate_image
from .ocr_engine import OcrEngineWrapper, OcrLine, mask_boxes_for_ocr
from .win_api import (
    WindowInfo,
    capture_rect,
    click_at,
    find_chat_record_windows,
    find_new_windows_by_pid,
    focus_window,
    get_clipboard_seq,
    get_wechat_pids,
    get_window_rect,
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


def _normalize_line(text: str) -> str:
    """规范化文本用于跨帧重叠匹配（去除多余空白并统一全角/半角标点）。"""
    return "".join(text.split()).translate(_PUNCT_TABLE)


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


class ChatRecordExtractor:
    """协调自动打开卡片、并发抓图与遮罩 OCR 去重的提取器。"""

    def __init__(self, config: AppConfig, ocr: OcrEngineWrapper) -> None:
        self.config = config
        self.ocr = ocr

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
        seen_image_hashes: List[int] = []
        prev_frame: Optional[Image.Image] = None
        same_frame_streak = 0
        image_seq = 0

        # 生产者-消费者队列：主线程极速抓屏与原图点击，后台线程同步遮罩 OCR 与增量去重
        ocr_queue: "queue.Queue[Optional[Tuple[int, Image.Image, List[DetectedImageBox], List[Tuple[int, ExtractedItem]], int]]]" = queue.Queue()
        ocr_errors: List[Exception] = []

        def _ocr_worker() -> None:
            prefer_fast = self.config.ocr_backend == "winrt"
            while True:
                task = ocr_queue.get()
                if task is None:
                    ocr_queue.task_done()
                    break
                page_idx, frame_img, img_boxes, saved_img_events, content_h = task
                try:
                    # 关键加速：将已识别图片区域用底色涂平后再送入 OCR，大幅缩短推理时间
                    ocr_input = mask_boxes_for_ocr(frame_img, [b.bbox for b in img_boxes])
                    ocr_lines = self.ocr.recognize(ocr_input, prefer_fast=prefer_fast)
                    text_lines = [ln for ln in ocr_lines if not _line_inside_boxes(ln, img_boxes)]

                    raw_strs = [ln.text for ln in text_lines]
                    added_strs = merge_incremental_lines(seen_text_lines, raw_strs)
                    seen_text_lines.extend(added_strs)

                    text_events: List[Tuple[int, ExtractedItem]] = []
                    search_start = max(0, len(text_lines) - len(added_strs) - 3)
                    for s in added_strs:
                        y_pos = content_h
                        for idx in range(search_start, len(text_lines)):
                            if text_lines[idx].text.strip() == s:
                                y_pos = text_lines[idx].center[1]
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
                if stop_event.is_set():
                    result.cancelled = True
                    _log("收到停止指令，正在收尾并保存已提取内容...")
                    break

                rect = get_window_rect(win.hwnd)
                if rect is None:
                    _log("目标聊天记录窗口已关闭，提前结束提取。")
                    break

                content_rect = self._compute_content_rect(rect)
                frame = capture_rect(content_rect)

                if prev_frame is not None and _frames_almost_identical(prev_frame, frame):
                    same_frame_streak += 1
                    if same_frame_streak >= 2:
                        _log("已滚动到底部，等待后台文字识别收尾...")
                        break
                else:
                    same_frame_streak = 0
                prev_frame = frame
                result.pages_scrolled = page

                # 仅做 ~5ms 的 OpenCV 图片区域检测，不阻塞滚屏
                img_boxes = detect_chat_images(frame)
                saved_img_events: List[Tuple[int, ExtractedItem]] = []

                for box in img_boxes:
                    if stop_event.is_set():
                        break
                    if box.bbox[1] <= 3 and box.height < 90 and same_frame_streak == 0:
                        continue

                    thumb = frame.crop(box.bbox)
                    dup, dhash = is_duplicate_image(thumb, seen_image_hashes)
                    if dup:
                        continue
                    seen_image_hashes.append(dhash)

                    image_seq += 1
                    img_name = f"img_{image_seq:03d}.png"
                    img_path = images_dir / img_name

                    final_img = thumb
                    from_clipboard = False
                    if self.config.hd_image_mode:
                        hd = self._try_fetch_hd_image(win, wechat_pids, content_rect, box, stop_event)
                        if hd is not None:
                            final_img = hd
                            from_clipboard = True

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

                # 投递到后台 OCR 线程并发识别，同时主线程立刻滚向下一屏
                ocr_queue.put((page, frame, img_boxes, saved_img_events, content_rect[3] - content_rect[1]))

                if progress_cb:
                    progress_cb(page, result.text_count, image_seq)

                scroll_x = (content_rect[0] + content_rect[2]) // 2
                scroll_y = (content_rect[1] + content_rect[3]) // 2
                focus_window(win.hwnd)
                scroll_at(scroll_x, scroll_y, self.config.scroll_clicks)
                time.sleep(self.config.scroll_delay_sec)
        finally:
            ocr_queue.put(None)
            worker.join()

        if ocr_errors:
            _log(f"OCR 后台识别部分帧出现异常：{ocr_errors[0]}")

        result.elapsed_sec = round(time.perf_counter() - t_start, 2)
        _log(f"提取完成，共耗时 {result.elapsed_sec:.1f}s（{result.text_count} 行文字 / {result.image_count} 张图片）。")
        return result

    @staticmethod
    def _compute_content_rect(rect: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        l, t, r, b = rect
        w = r - l
        h = b - t
        top_pad = min(64, max(44, int(h * 0.075)))
        side_pad = min(14, max(6, int(w * 0.015)))
        bottom_pad = min(18, max(8, int(h * 0.02)))
        return (l + side_pad, t + top_pad, r - side_pad, b - bottom_pad)

    def _try_fetch_hd_image(
        self,
        record_win: WindowInfo,
        wechat_pids: set[int],
        content_rect: Tuple[int, int, int, int],
        box: DetectedImageBox,
        stop_event: threading.Event,
    ) -> Optional[Image.Image]:
        """尝试点击缩略图打开微信看图窗口，用 Ctrl+C 提取无损原图，然后 Esc 返回。"""
        if stop_event.is_set():
            return None

        before_hwnds = self._snapshot_pid_hwnds(wechat_pids)
        before_seq = get_clipboard_seq()

        cx = content_rect[0] + box.center[0]
        cy = content_rect[1] + box.center[1]
        click_at(cx, cy, move_duration=0.0)

        # 使用纯 Win32 整数 PID 轮询新窗口（耗时 < 0.05ms/次）
        viewer_hwnd: Optional[int] = None
        deadline = time.time() + max(0.22, self.config.click_delay_sec)
        while time.time() < deadline:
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
            clip_deadline = time.time() + 0.45
            while time.time() < clip_deadline:
                if get_clipboard_seq() != before_seq:
                    img = read_clipboard_image()
                    if img is not None:
                        return img
                time.sleep(0.025)
        finally:
            send_esc()
            time.sleep(0.08)
            if win32gui.IsWindow(viewer_hwnd) and win32gui.IsWindowVisible(viewer_hwnd):
                send_esc()
                time.sleep(0.06)
            if win32gui.GetForegroundWindow() != record_win.hwnd:
                focus_window(record_win.hwnd)

        return None

    @staticmethod
    def _snapshot_pid_hwnds(target_pids: set[int]) -> set[int]:
        """快速记录当前属于微信进程集合的可见窗口句柄。"""
        return set(find_new_windows_by_pid(target_pids, set(), min_size=100))
