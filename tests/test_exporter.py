"""导出器单元测试：验证 Markdown、TXT、HTML 与 ZIP 压缩包的完整生成。"""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wx_extractor.config import AppConfig
from wx_extractor.exporter import export_extraction_result
from wx_extractor.extractor import ExtractedItem, ExtractionResult


class TestExporter(unittest.TestCase):
    def test_export_markdown_html_and_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            images_dir = tmp_dir / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            img_path = images_dir / "img_001.png"
            Image.new("RGB", (120, 90), (7, 193, 96)).save(img_path)

            res = ExtractionResult(
                title="高数期末复习资料",
                output_dir=tmp_dir,
                pages_scrolled=3,
                items=[
                    ExtractedItem(kind="text", content="第一部分：极限与连续重点题型"),
                    ExtractedItem(
                        kind="image",
                        content="images/img_001.png",
                        image_path=img_path,
                        width=120,
                        height=90,
                        hd_from_clipboard=True,
                    ),
                    ExtractedItem(kind="text", content="第二部分：课后习题答案页"),
                ],
            )
            cfg = AppConfig(create_zip=True, create_html=True)
            out = export_extraction_result(res, cfg)

            self.assertIsNotNone(out.markdown_path)
            self.assertTrue(out.markdown_path.exists())
            md_text = out.markdown_path.read_text(encoding="utf-8")
            self.assertIn("# 高数期末复习资料", md_text)
            self.assertIn("![img_001.png (120x90, 高清原图)](images/img_001.png)", md_text)

            self.assertTrue(out.text_path.exists())
            self.assertTrue(out.html_path.exists())
            self.assertIsNotNone(out.zip_path)
            self.assertTrue(out.zip_path.exists())

            with zipfile.ZipFile(out.zip_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("README.md", names)
                self.assertIn("notes.txt", names)
                self.assertIn("index.html", names)
                self.assertIn("images/img_001.png", names)


if __name__ == "__main__":
    unittest.main()
