"""核心提取引擎：自动滚动微信聊天记录窗口，去重提取全部文字与高清图片。"""

from __future__ import annotations

import difflib
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
from PIL import Image

from .card_locator import open_latest_chat_record
from .config import AppConfig
from .image_detector import DetectedImageBox, detect_chat_images, is_duplicate_image
from .ocr_engine import OcrEngineWrapper, OcrLine
from .win_api import (
    WindowInfo,
    capture_rect,
    click_at,
    find_chat_record_windows,
    focus_window,
    get_clipboard_seq,
    get_window_rect,
    list_wechat_windows,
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

    # 在 existing 末尾最多取 30 行作为重叠窗口进行后缀-前缀对齐
    tail_len = min(len(existing), 30)
    tail = existing[-tail_len:]
    tail_norm = [_normalize_line(x) for x in tail]
    new_norm = [_normalize_line(x) for x in cleaned_new]

    best_overlap = 0
    max_k = min(len(tail_norm), len(new_norm))
    for k in range(max_k, 0, -1):
        # 比较 tail 的最后 k 行与 new 的前 k 行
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
    # 额外防护：如果首行未形成连续块匹配，但刚好和 existing 最后 5 行某行高度相似，也去重
    if best_overlap == 0 and added:
        recent = set(tail_norm[-6:])
        while added and _normalize_line(added[0]) in recent:
            added.pop(0)
    return added


def _frames_almost_identical(img_a: Image.Image, img_b: Image.Image, mad_threshold: float = 1.2) -> bool:
    """判断两张同尺寸窗口截图是否几乎完全一致（用于判定已滚动到底部）。"""
    if img_a.size != img_b.size:
        return False
    a = np.asarray(img_a.resize((320, 320)), dtype=np.int16)
    b = np.asarray(img_b.resize((320, 320)), dtype=np.int16)
    mad = float(np.mean(np.abs(a - b)))
    return mad < mad_threshold


def _line_inside_boxes(line: OcrLine, boxes: List[DetectedImageBox]) -> bool:
    """判断 OCR 文字行是否大面积落入已识别的图片缩略图内部（避免把图片内文字混作普通聊天文本）。"""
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
    """协调自动打开卡片、滚动截图、文字识别与原图抓取的提取器。"""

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
        time.sleep(0.35)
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

        def _log(msg: str) -> None:
            if log_cb:
                log_cb(msg)

        images_dir = save_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        title = win.title.strip() or "群聊的聊天记录"
        result = ExtractionResult(title=title, output_dir=save_dir)

        focus_window(win.hwnd)
        time.sleep(0.2)

        seen_text_lines: List[str] = []
        seen_image_hashes: List[int] = []
        prev_frame: Optional[Image.Image] = None
        same_frame_streak = 0
        image_seq = 0

        for page in range(1, self.config.max_scroll_pages + 1):
            if stop_event.is_set():
                result.cancelled = True
                _log("收到停止指令，正在保存已提取内容...")
                break

            rect = get_window_rect(win.hwnd)
            if rect is None:
                _log("目标聊天记录窗口已关闭，提前结束提取。")
                break

            # 内容区裁剪：跳过顶部标题栏 (56px) 和边框
            content_rect = self._compute_content_rect(rect)
            frame = capture_rect(content_rect)

            if prev_frame is not None and _frames_almost_identical(prev_frame, frame):
                same_frame_streak += 1
                if same_frame_streak >= 2:
                    _log("已滚动到底部，内容采集完成。")
                    break
            else:
                same_frame_streak = 0
            prev_frame = frame
            result.pages_scrolled = page

            # 1. 检测图片区域
            img_boxes = detect_chat_images(frame)
            # 2. OCR 文字识别
            ocr_lines = self.ocr.recognize(frame, prefer_fast=False)

            # 过滤掉图片内部的文字噪点 & 本窗口标题栏/纯时间戳微小噪点
            text_lines = [ln for ln in ocr_lines if not _line_inside_boxes(ln, img_boxes)]

            # 先保存本帧新出现的不重复图片，并记录其在帧中的 Y 坐标
            saved_img_events: List[Tuple[int, ExtractedItem]] = []
            for box in img_boxes:
                if stop_event.is_set():
                    break
                # 忽略贴着最上边/最下边被严重切半的过渡缩略图，等滚动完整后再抓（但最后一页仍抓）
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
                    hd = self._try_fetch_hd_image(win, content_rect, box, stop_event)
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

            # 增量去重文本行，并与本帧新图片按 Y 坐标交错插入时间流
            raw_strs = [ln.text for ln in text_lines]
            added_strs = merge_incremental_lines(seen_text_lines, raw_strs)
            seen_text_lines.extend(added_strs)

            # 为新增文本行回查其 Y 坐标，实现图文混排顺序还原
            added_set_queue = list(added_strs)
            text_events: List[Tuple[int, ExtractedItem]] = []
            search_start = max(0, len(text_lines) - len(added_strs) - 3)
            for s in added_set_queue:
                y_pos = content_rect[3] - content_rect[1]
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
                progress_cb(page, result.text_count, result.image_count)

            # 向下滚动一屏
            scroll_x = (content_rect[0] + content_rect[2]) // 2
            scroll_y = (content_rect[1] + content_rect[3]) // 2
            focus_window(win.hwnd)
            scroll_at(scroll_x, scroll_y, self.config.scroll_clicks)
            time.sleep(self.config.scroll_delay_sec)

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
        content_rect: Tuple[int, int, int, int],
        box: DetectedImageBox,
        stop_event: threading.Event,
    ) -> Optional[Image.Image]:
        """尝试点击缩略图打开微信看图窗口，用 Ctrl+C 提取无损原图，然后 Esc 返回。"""
        if stop_event.is_set():
            return None

        before_hwnds = {w.hwnd for w in list_wechat_windows()}
        before_seq = get_clipboard_seq()

        cx = content_rect[0] + box.center[0]
        cy = content_rect[1] + box.center[1]
        click_at(cx, cy, move_duration=0.04)

        # 等待看图预览窗出现
        viewer_hwnd: Optional[int] = None
        deadline = time.time() + max(0.35, self.config.click_delay_sec)
        while time.time() < deadline:
            time.sleep(0.08)
            now_wins = list_wechat_windows()
            new_wins = [w for w in now_wins if w.hwnd not in before_hwnds and w.hwnd != record_win.hwnd]
            if new_wins:
                viewer_hwnd = new_wins[0].hwnd
                break

        if viewer_hwnd is None:
            # 点击的可能不是独立图片（例如嵌套卡片/表情包未弹窗），不干扰主流程
            focus_window(record_win.hwnd)
            return None

        try:
            focus_window(viewer_hwnd)
            time.sleep(0.12)
            send_ctrl_c()
            # 等待剪贴板序号变化
            clip_deadline = time.time() + 0.65
            while time.time() < clip_deadline:
                if get_clipboard_seq() != before_seq:
                    img = read_clipboard_image()
                    if img is not None:
                        return img
                time.sleep(0.06)
        finally:
            send_esc()
            time.sleep(0.15)
            # 若 Esc 未关闭，再补一次 Esc 并切回聊天记录窗口
            if any(w.hwnd == viewer_hwnd for w in list_wechat_windows()):
                send_esc()
                time.sleep(0.12)
            focus_window(record_win.hwnd)

        return None
