"""文本增量去重与图像感知哈希去重单元测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wx_extractor.extractor import (
    _image_sha256,
    compute_vertical_scroll_shift,
    filter_and_compact_lines,
    merge_incremental_lines,
)
from wx_extractor.image_detector import compute_dhash, detect_chat_images, is_duplicate_image
from wx_extractor.ocr_engine import mask_boxes_for_ocr


class TestMergeIncrementalLines(unittest.TestCase):
    def test_exact_overlap_removed(self) -> None:
        existing = ["张三 10:00", "第一条消息", "第二条消息", "第三条消息"]
        new_lines = ["第二条消息", "第三条消息", "第四条消息", "第五条消息"]
        added = merge_incremental_lines(existing, new_lines)
        self.assertEqual(added, ["第四条消息", "第五条消息"])

    def test_fuzzy_ocr_overlap_removed(self) -> None:
        existing = ["这本书里前四个单元第二部分4个", "sectionB里选一个还有sectionC里八篇", "选2个（这本书后面有答案的）"]
        new_lines = ["sectionB里选一个还有sectionC里八篇", "选2个(这本书后面有答案的)", "新的一行总结"]
        added = merge_incremental_lines(existing, new_lines)
        self.assertEqual(added, ["新的一行总结"])

    def test_no_overlap_keeps_all(self) -> None:
        existing = ["A", "B"]
        new_lines = ["C", "D"]
        self.assertEqual(merge_incremental_lines(existing, new_lines), ["C", "D"])

    def test_filter_and_compact_lines_collapses_timestamps(self) -> None:
        raw = [
            "群聊的聊天记录",
            "这本书里前四个单元第二部分4个section",
            "2026年12月24日13:29",
            "选2个 (这本书后面有答案的）",
            "2026年12月24日13:29",
            "2026",
            "这四篇里面选一个",
            "2026年12月24日13:29",
            "还有这两个翻译选一个",
        ]
        cleaned, ts = filter_and_compact_lines(raw, last_timestamp=None, window_title="群聊的聊天记录", compact_timestamps=True)
        self.assertEqual(ts, "2026年12月24日13:29")
        self.assertEqual(
            cleaned,
            [
                "这本书里前四个单元第二部分4个section",
                "2026年12月24日13:29",
                "选2个 (这本书后面有答案的）",
                "这四篇里面选一个",
                "还有这两个翻译选一个",
            ],
        )

    def test_vertical_scroll_shift_exact(self) -> None:
        tall = Image.new("RGB", (400, 900), (245, 245, 245))
        draw = ImageDraw.Draw(tall)
        for idx, y in enumerate(range(40, 860, 70)):
            draw.rectangle((70, y, 320, y + 32), fill=((idx * 37) % 200 + 20, 90, (idx * 53) % 200 + 20))
        prev_frame = tall.crop((0, 0, 400, 500))
        curr_frame = tall.crop((0, 180, 400, 680))
        dy = compute_vertical_scroll_shift(prev_frame, curr_frame)
        self.assertEqual(dy, 180)

    def test_image_sha256_identical_for_same_content(self) -> None:
        a = Image.new("RGB", (120, 160), (40, 120, 200))
        b = Image.new("RGB", (120, 160), (40, 120, 200))
        self.assertEqual(_image_sha256(a), _image_sha256(b))


class TestImageDetectionAndDhash(unittest.TestCase):
    def test_dhash_dedup(self) -> None:
        img1 = Image.new("RGB", (200, 150), (245, 245, 245))
        d1 = ImageDraw.Draw(img1)
        d1.rectangle((20, 20, 160, 120), fill=(30, 144, 255))
        d1.ellipse((50, 40, 120, 100), fill=(255, 200, 40))

        # 轻微缩放 + 亮度微调仍应判定为同一张图片
        img2 = img1.resize((180, 135), Image.Resampling.BILINEAR)
        h1 = compute_dhash(img1)
        dup, _ = is_duplicate_image(img2, [h1])
        self.assertTrue(dup)

        # 完全不同构图的图片不应判重
        img3 = Image.new("RGB", (200, 150), (20, 20, 20))
        d3 = ImageDraw.Draw(img3)
        d3.polygon([(10, 140), (100, 10), (190, 140)], fill=(0, 220, 120))
        dup2, _ = is_duplicate_image(img3, [h1])
        self.assertFalse(dup2)

    def test_detect_chat_images_skips_avatar(self) -> None:
        canvas = Image.new("RGB", (560, 620), (245, 245, 245))
        draw = ImageDraw.Draw(canvas)
        # 左侧小头像（应被过滤）
        draw.rectangle((18, 30, 56, 68), fill=(80, 160, 220))
        # 正文区嵌入式图片（应被识别）
        draw.rectangle((85, 110, 385, 340), fill=(45, 110, 180))
        draw.ellipse((140, 150, 310, 300), fill=(240, 190, 60))

        boxes = detect_chat_images(canvas)
        self.assertEqual(len(boxes), 1)
        bx1, by1, bx2, by2 = boxes[0].bbox
        self.assertGreaterEqual(bx1, 75)
        self.assertGreaterEqual(bx2 - bx1, 250)
        self.assertGreaterEqual(by2 - by1, 200)

    def test_detect_chat_images_skips_flat_text_card(self) -> None:
        canvas = Image.new("RGB", (560, 620), (240, 240, 240))
        draw = ImageDraw.Draw(canvas)
        # 模拟纯白单色文本卡片（占满单一白底，不应被误判为图片）
        draw.rectangle((85, 80, 385, 220), fill=(255, 255, 255))
        draw.text((100, 100), "Title Line", fill=(30, 30, 30))
        boxes = detect_chat_images(canvas)
        self.assertEqual(boxes, [])

    def test_mask_boxes_for_ocr_fills_background(self) -> None:
        canvas = Image.new("RGB", (300, 200), (245, 245, 245))
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((40, 40, 160, 140), fill=(20, 120, 220))
        masked = mask_boxes_for_ocr(canvas, [(40, 40, 160, 140)])
        self.assertEqual(masked.getpixel((100, 90)), (245, 245, 245))


if __name__ == "__main__":
    unittest.main()
