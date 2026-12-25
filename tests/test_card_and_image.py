"""卡片定位单元测试：验证从真实微信界面结构中定位「群聊的聊天记录」卡片。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wx_extractor.card_locator import locate_cards_in_image
from wx_extractor.ocr_engine import OcrLine


class _StubOcr:
    """用模拟 OCR 结果测试卡片配对与点击坐标计算，避免测试依赖特定外部文件。"""

    def __init__(self, lines):
        self._lines = lines

    def recognize(self, image, prefer_fast=False):
        return list(self._lines)


class TestCardLocator(unittest.TestCase):
    def test_locate_forwarded_card_and_click_center(self) -> None:
        img = Image.new("RGB", (1300, 900), (245, 245, 245))
        # crop 区域从 (min_x=403, min_y=63) 开始
        stub = _StubOcr(
            [
                OcrLine(text="群聊的聊天记录", bbox=(170, 290, 310, 314), score=0.99),
                OcrLine(text="。：这本书里前四个单元...", bbox=(170, 325, 420, 345), score=0.95),
                OcrLine(text="聊天记录", bbox=(170, 425, 235, 444), score=0.99),
            ]
        )
        cards = locate_cards_in_image(img, stub, window_origin=(100, 50), exclude_left_sidebar=True)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.title, "群聊的聊天记录")
        # 点击坐标应落在卡片中上部区域（加上窗口偏移与 crop 偏移）
        self.assertGreater(card.screen_click_pos[0], 500)
        self.assertGreater(card.screen_click_pos[1], 350)


if __name__ == "__main__":
    unittest.main()
