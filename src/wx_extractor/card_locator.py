"""聊天记录卡片定位模块：在微信主窗口中识别“群聊的聊天记录”/“聊天记录”卡片并计算点击坐标。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from PIL import Image

from .ocr_engine import OcrEngineWrapper, OcrLine
from .win_api import (
    WindowInfo,
    capture_window_client,
    click_at,
    find_chat_record_windows,
    find_wechat_main_window,
    focus_window,
)


@dataclass
class ChatRecordCard:
    """识别到的合并转发聊天记录卡片信息。"""

    title: str
    bbox_in_window: Tuple[int, int, int, int]  # (x1, y1, x2, y2) 相对于窗口左上角
    screen_click_pos: Tuple[int, int]  # 屏幕物理点击坐标 (x, y)
    score: float


def locate_cards_in_image(
    image: Image.Image,
    ocr: OcrEngineWrapper,
    window_origin: Tuple[int, int] = (0, 0),
    exclude_left_sidebar: bool = True,
) -> List[ChatRecordCard]:
    """在给定微信窗口截图中定位所有合并转发「聊天记录」卡片，按从下到上（最新优先）排序。"""
    w, h = image.size
    # 微信主界面左侧为会话导航+列表（约占 31%），底部的输入框约占底部 15%，顶部标题栏约占 7%
    min_x = int(w * 0.31) if exclude_left_sidebar else int(w * 0.08)
    max_x = int(w * 0.96)
    min_y = int(h * 0.07)
    max_y = int(h * 0.86) if exclude_left_sidebar else int(h * 0.96)

    crop = image.crop((min_x, min_y, max_x, max_y))
    lines: List[OcrLine] = ocr.recognize(crop, prefer_fast=True)

    # 先找标题行（包含“的聊天记录”）或底栏“聊天记录”标记
    title_candidates: List[OcrLine] = []
    footer_candidates: List[OcrLine] = []

    for line in lines:
        cleaned = line.text.replace(" ", "")
        if "的聊天记录" in cleaned:
            title_candidates.append(line)
        elif cleaned == "聊天记录" or cleaned.endswith("聊天记录"):
            footer_candidates.append(line)

    cards: List[ChatRecordCard] = []
    used_footers = set()

    # 将标题行与下方 40~260px 内的“聊天记录”底标配对
    for t_line in title_candidates:
        tx1, ty1, tx2, ty2 = t_line.bbox
        matched_footer: Optional[OcrLine] = None
        for idx, f_line in enumerate(footer_candidates):
            if idx in used_footers:
                continue
            fx1, fy1, fx2, fy2 = f_line.bbox
            dy = fy1 - ty2
            if 20 <= dy <= 280 and abs(fx1 - tx1) <= 120:
                matched_footer = f_line
                used_footers.add(idx)
                break

        if matched_footer is not None:
            bx1 = min(tx1, matched_footer.bbox[0])
            by1 = ty1
            bx2 = max(tx2, matched_footer.bbox[2])
            by2 = matched_footer.bbox[3]
            score = 0.98
        else:
            # 只有标题行（例如卡片部分被截断），依然可以点击标题下方 40px 处打开
            bx1, by1, bx2, by2 = tx1, ty1, tx2, ty2 + 70
            score = 0.85

        abs_x1 = min_x + bx1
        abs_y1 = min_y + by1
        abs_x2 = min_x + bx2
        abs_y2 = min_y + by2

        # 点击位置选在卡片中上部偏左（避开可能的链接文字，稳妥落在卡片正文区）
        click_x = window_origin[0] + abs_x1 + max(40, (abs_x2 - abs_x1) // 2)
        click_y = window_origin[1] + abs_y1 + min(65, max(25, (abs_y2 - abs_y1) // 2))

        cards.append(
            ChatRecordCard(
                title=t_line.text.strip(),
                bbox_in_window=(abs_x1, abs_y1, abs_x2, abs_y2),
                screen_click_pos=(click_x, click_y),
                score=score,
            )
        )

    # 若未命中完整标题行，兜底匹配独立出现的“聊天记录”底标（点击其上方 55px）
    if not cards:
        for idx, f_line in enumerate(footer_candidates):
            if idx in used_footers:
                continue
            fx1, fy1, fx2, fy2 = f_line.bbox
            abs_x1 = min_x + fx1
            abs_y1 = max(min_y, min_y + fy1 - 95)
            abs_x2 = min_x + fx2 + 80
            abs_y2 = min_y + fy2
            click_x = window_origin[0] + abs_x1 + 60
            click_y = window_origin[1] + max(min_y + 10, min_y + fy1 - 45)
            cards.append(
                ChatRecordCard(
                    title="聊天记录",
                    bbox_in_window=(abs_x1, abs_y1, abs_x2, abs_y2),
                    screen_click_pos=(click_x, click_y),
                    score=0.72,
                )
            )

    # 按 y2 从大到小排序：优先打开当前视野最下方（最新）的聊天记录卡片
    cards.sort(key=lambda c: c.bbox_in_window[3], reverse=True)
    return cards


def open_latest_chat_record(
    ocr: OcrEngineWrapper,
    log_cb: Optional[Callable[[str], None]] = None,
    timeout_sec: float = 2.8,
) -> Optional[WindowInfo]:
    """定位微信主窗口中最新的「聊天记录」卡片，点击打开并等待详情弹窗出现。"""
    def _log(msg: str) -> None:
        if log_cb:
            log_cb(msg)

    main_win = find_wechat_main_window()
    if main_win is None:
        _log("未检测到运行中的微信窗口，请先打开微信桌面端。")
        return None

    existing_hwnds = {w.hwnd for w in find_chat_record_windows()}

    focus_window(main_win.hwnd)
    time.sleep(0.06)
    shot = capture_window_client(main_win.hwnd, (0, 0, 0, 0), use_print_window=True)
    if shot is None:
        _log("未能捕获微信主窗口画面。")
        return None
    cards = locate_cards_in_image(
        shot,
        ocr,
        window_origin=(main_win.rect[0], main_win.rect[1]),
        exclude_left_sidebar=True,
    )

    if not cards:
        _log("当前微信聊天界面未识别到「聊天记录」卡片，请确保该卡片显示在聊天区视野内。")
        return None

    target = cards[0]
    _log(f"已识别卡片「{target.title}」，点击坐标 {target.screen_click_pos} 正在打开...")
    click_at(target.screen_click_pos[0], target.screen_click_pos[1], restore_cursor=True)

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        time.sleep(0.06)
        now_wins = find_chat_record_windows()
        new_wins = [w for w in now_wins if w.hwnd not in existing_hwnds]
        if new_wins:
            _log(f"已成功打开聊天记录窗口：{new_wins[0].title or '聊天记录'}")
            return new_wins[0]

    # 如果点击之前该记录窗口其实已经打开，点击后会切到前台
    now_wins = find_chat_record_windows()
    if now_wins:
        _log(f"已定位聊天记录窗口：{now_wins[0].title or '聊天记录'}")
        return now_wins[0]

    _log("已点击卡片，但未检测到新弹出的「聊天记录」窗口，请确认卡片是否可点击。")
    return None
