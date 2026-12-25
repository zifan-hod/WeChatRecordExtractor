"""图像检测与感知哈希去重模块：从聊天记录窗口截图中精确识别图片区域，过滤纯文字与 UI 气泡卡片。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

import cv2
import numpy as np
from PIL import Image


@dataclass
class DetectedImageBox:
    """识别到的聊天图片区域（相对于输入截图的像素坐标）。"""

    bbox: Tuple[int, int, int, int]  # (x1, y1, x2, y2)

    @property
    def width(self) -> int:
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self) -> int:
        return self.bbox[3] - self.bbox[1]

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.bbox[0] + self.bbox[2]) // 2, (self.bbox[1] + self.bbox[3]) // 2)


def compute_dhash(image: Image.Image, hash_size: int = 8) -> int:
    """计算 64 位差异感知哈希（dHash），对轻微压缩和缩放鲁棒。"""
    gray = image.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    arr = np.asarray(gray, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    val = 0
    for bit in diff.flatten():
        val = (val << 1) | int(bool(bit))
    return val


def hamming_distance(h1: int, h2: int) -> int:
    """计算两个 64 位整数哈希的汉明距离。"""
    return (h1 ^ h2).bit_count()


def is_duplicate_image(candidate: Image.Image, known_hashes: List[int], max_dist: int = 6) -> Tuple[bool, int]:
    """判断候选图片是否与已保存图片重复，返回 (是否重复, 当前 dHash)。"""
    h = compute_dhash(candidate)
    for kh in known_hashes:
        if hamming_distance(h, kh) <= max_dist:
            return True, h
    return False, h


def _estimate_bg_color(bgr: np.ndarray) -> np.ndarray:
    """采样右侧留白区域中位色作为窗口背景底色（兼容浅色/深色模式）。"""
    _, w, _ = bgr.shape
    sample = bgr[:, max(0, int(w * 0.90)) : w]
    return np.median(sample.reshape(-1, 3), axis=0).astype(np.uint8)


def _dominant_color_ratio(bgr_roi: np.ndarray) -> float:
    """计算 ROI 内最主要单色（按 16 级量化）的像素占比，用于区分纯色气泡卡片与真实图片。"""
    small = cv2.resize(bgr_roi, (64, 64), interpolation=cv2.INTER_AREA)
    quant = (small // 16).astype(np.int32)
    keys = (quant[:, :, 0] << 8) | (quant[:, :, 1] << 4) | quant[:, :, 2]
    _, counts = np.unique(keys, return_counts=True)
    return float(counts.max()) / float(keys.size)


def detect_chat_images(
    image: Image.Image,
    min_width: int = 75,
    min_height: int = 75,
) -> List[DetectedImageBox]:
    """从「聊天记录」窗口内容区截图中检测嵌入式图片区域，严格过滤头像、纯文字行和单色文本气泡。"""
    rgb = np.array(image.convert("RGB"))
    bgr = rgb[:, :, ::-1]
    img_h, img_w, _ = bgr.shape

    bg = _estimate_bg_color(bgr)
    diff = np.max(np.abs(bgr.astype(np.int16) - bg.astype(np.int16)), axis=2).astype(np.uint8)

    # 非背景像素掩码：仅使用 3x3 单次闭运算，避免把多行聊天文字粘连成块
    mask = (diff > 8).astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    avatar_limit_x = int(img_w * 0.14)
    raw_boxes: List[Tuple[int, int, int, int]] = []

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_width or h < min_height:
            continue
        # 排除左侧头像列
        if x < avatar_limit_x and (x + w) < int(img_w * 0.22) and w <= 72 and h <= 72:
            continue
        # 排除占满整个窗口的异常外框
        if w > int(img_w * 0.90) and h > int(img_h * 0.90):
            continue

        roi_bgr = bgr[y : y + h, x : x + w]
        roi_diff = diff[y : y + h, x : x + w]
        non_bg_ratio = float(np.count_nonzero(roi_diff > 8)) / float(w * h)

        # 纯文字多行若碰巧边缘连接，中间大量像素仍是窗口背景色
        if non_bg_ratio < 0.45:
            continue

        # 过滤单色扁平卡片/气泡（如微信白色/绿色气泡或聊天记录转发摘要卡片：单一底色占 > 84%）
        dom_ratio = _dominant_color_ratio(roi_bgr)
        gray_roi = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray_roi, 60, 160)
        edge_density = float(np.count_nonzero(edges)) / float(w * h)
        std_val = float(np.mean(np.std(roi_bgr.astype(np.float32), axis=(0, 1))))

        if dom_ratio > 0.84 and edge_density < 0.08:
            continue
        if std_val < 5.0 and edge_density < 0.015:
            continue

        # 过滤扁长横条卡片（链接/文件/转发摘要条）
        aspect = w / float(h)
        if aspect > 4.2 and h < 100:
            continue

        raw_boxes.append((x, y, x + w, y + h))

    merged = _merge_overlapping_boxes(raw_boxes)
    merged.sort(key=lambda b: (b[1], b[0]))
    return [DetectedImageBox(bbox=b) for b in merged]


def _merge_overlapping_boxes(boxes: List[Tuple[int, int, int, int]]) -> List[Tuple[int, int, int, int]]:
    """合并互相包含或 IoU 较高的矩形框。"""
    if not boxes:
        return []
    ordered = sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    kept: List[Tuple[int, int, int, int]] = []
    for box in ordered:
        x1, y1, x2, y2 = box
        area = max(1, (x2 - x1) * (y2 - y1))
        duplicate = False
        for kx1, ky1, kx2, ky2 in kept:
            ix1, iy1 = max(x1, kx1), max(y1, ky1)
            ix2, iy2 = min(x2, kx2), min(y2, ky2)
            if ix2 > ix1 and iy2 > iy1:
                inter = (ix2 - ix1) * (iy2 - iy1)
                if inter / float(area) > 0.65:
                    duplicate = True
                    break
        if not duplicate:
            kept.append(box)
    return kept
