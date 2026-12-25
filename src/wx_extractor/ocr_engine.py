"""OCR 识别抽象层：主引擎使用 RapidOCR（高精度中英混排），备用引擎使用 Windows 原生 WinRT OCR。"""

from __future__ import annotations

import asyncio
import re
import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw


@dataclass
class OcrLine:
    """单行 OCR 识别结果及其在输入图像中的外接矩形。"""

    text: str
    bbox: Tuple[int, int, int, int]  # (x1, y1, x2, y2)
    score: float = 1.0

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.bbox[0] + self.bbox[2]) // 2, (self.bbox[1] + self.bbox[3]) // 2)

    @property
    def height(self) -> int:
        return max(1, self.bbox[3] - self.bbox[1])


def _clean_cjk_spaces(text: str) -> str:
    """清理 WinRT OCR 在中文字符之间额外插入的空格，保留英文单词间空格。"""
    # 连续两个中文/全角标点之间的空格去掉
    pattern = re.compile(r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])")
    return pattern.sub("", text).strip()


def mask_boxes_for_ocr(image: Image.Image, boxes: List[Tuple[int, int, int, int]]) -> Image.Image:
    """将已检测到的图片区域用窗口背景底色遮罩涂平，避免 OCR 耗时扫描图片内部并减少杂音。"""
    if not boxes:
        return image
    arr = np.asarray(image.convert("RGB"))
    w = arr.shape[1]
    sample = arr[:, max(0, int(w * 0.90)) : w]
    bg = tuple(int(c) for c in np.median(sample.reshape(-1, 3), axis=0))
    masked = image.copy()
    draw = ImageDraw.Draw(masked)
    for x1, y1, x2, y2 in boxes:
        draw.rectangle((x1, y1, x2, y2), fill=bg)
    return masked


class OcrEngineWrapper:
    """线程安全的 OCR 引擎封装，支持懒加载与后台预热。"""

    def __init__(self, backend: str = "auto") -> None:
        self.backend = backend
        self._rapid = None
        self._rapid_lock = threading.Lock()
        self._rapid_failed = False

    def warmup_async(self) -> None:
        """在后台线程预热 RapidOCR 模型，避免首次点击提取时等待。"""
        if self.backend == "winrt":
            return

        def _load() -> None:
            self._get_rapid()

        t = threading.Thread(target=_load, daemon=True, name="ocr-warmup")
        t.start()

    def _get_rapid(self):
        if self._rapid is not None:
            return self._rapid
        if self._rapid_failed:
            return None
        with self._rapid_lock:
            if self._rapid is not None:
                return self._rapid
            try:
                from rapidocr_onnxruntime import RapidOCR

                # 关闭方向分类器并限制 ORT 线程数，CPU 推理提速约 15 倍
                self._rapid = RapidOCR(use_angle_cls=False, intra_op_num_threads=4)
                return self._rapid
            except Exception:
                self._rapid_failed = True
                return None

    def recognize(self, image: Image.Image, prefer_fast: bool = False) -> List[OcrLine]:
        """对 PIL 图像执行文字识别，返回按从上到下、从左到右排序的文本行。"""
        if self.backend == "winrt" or (prefer_fast and self.backend == "auto"):
            lines = self._recognize_winrt(image)
            if lines or self.backend == "winrt":
                return lines

        if self.backend in {"auto", "rapidocr"}:
            rapid = self._get_rapid()
            if rapid is not None:
                return self._recognize_rapid(rapid, image)

        return self._recognize_winrt(image)

    def _recognize_rapid(self, rapid, image: Image.Image) -> List[OcrLine]:
        arr = np.array(image.convert("RGB"))[:, :, ::-1]  # 转 BGR 供 OpenCV/RapidOCR 使用
        result, _ = rapid(arr)
        if not result:
            return []
        lines: List[OcrLine] = []
        for box, text, score in result:
            xs = [int(p[0]) for p in box]
            ys = [int(p[1]) for p in box]
            lines.append(
                OcrLine(
                    text=str(text).strip(),
                    bbox=(min(xs), min(ys), max(xs), max(ys)),
                    score=float(score),
                )
            )
        lines.sort(key=lambda item: (item.bbox[1], item.bbox[0]))
        return lines

    def _recognize_winrt(self, image: Image.Image) -> List[OcrLine]:
        """调用 Windows 10/11 原生 Windows.Media.Ocr 接口。"""
        try:
            return asyncio.run(self._recognize_winrt_async(image))
        except RuntimeError:
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(self._recognize_winrt_async(image))
            finally:
                loop.close()
        except Exception:
            return []

    @staticmethod
    async def _recognize_winrt_async(image: Image.Image) -> List[OcrLine]:
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter

        rgba = image.convert("RGBA")
        writer = DataWriter()
        writer.write_bytes(rgba.tobytes())
        buf = writer.detach_buffer()
        sb = SoftwareBitmap.create_copy_from_buffer(buf, BitmapPixelFormat.RGBA8, rgba.width, rgba.height)

        engine = OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return []

        res = await engine.recognize_async(sb)
        lines: List[OcrLine] = []
        for line in res.lines:
            if not line.words:
                continue
            x1 = min(int(w.bounding_rect.x) for w in line.words)
            y1 = min(int(w.bounding_rect.y) for w in line.words)
            x2 = max(int(w.bounding_rect.x + w.bounding_rect.width) for w in line.words)
            y2 = max(int(w.bounding_rect.y + w.bounding_rect.height) for w in line.words)
            cleaned = _clean_cjk_spaces(line.text)
            if cleaned:
                lines.append(OcrLine(text=cleaned, bbox=(x1, y1, x2, y2), score=0.9))
        lines.sort(key=lambda item: (item.bbox[1], item.bbox[0]))
        return lines
