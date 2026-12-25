"""图像检测与感知哈希去重模块：从聊天记录窗口截图中识别图片区域并避免重复保存。"""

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
    """采样右侧留白与边缘中位色作为窗口背景底色（兼容浅色/深色模式）。"""
    h, w, _ = bgr.shape
    sample = bgr[:, max(0, int(w * 0.90)) : w]
    return np.median(sample.reshape(-1, 3), axis=0).astype(np.uint8)


def detect_chat_images(
    image: Image.Image,
    min_width: int = 75,
    min_height: int = 75,
) -> List[DetectedImageBox]:
    """从「聊天记录」窗口内容区截图中检测嵌入式图片区域，过滤左侧头像和纯文字行。

    设计思路：
    1. 估算背景底色并计算绝对色差掩码；
    2. 通过闭运算连接图片内部纹理，但不过度合并纵向文字行；
    3. 按位置（排除左侧头像列）、尺寸（>= 75x75）、像素占比与视觉复杂度过滤；
    4. 结合边缘矩形检测捕获白底文档/PPT 截图。
    """
    rgb = np.array(image.convert("RGB"))
    bgr = rgb[:, :, ::-1]
    img_h, img_w, _ = bgr.shape

    bg = _estimate_bg_color(bgr)
    diff = np.max(np.abs(bgr.astype(np.int16) - bg.astype(np.int16)), axis=2).astype(np.uint8)

    # 非背景像素掩码
    mask = (diff > 10).astype(np.uint8) * 255
    # 适度形态学闭运算：填补图片内部细小留白，但不把分散聊天行粘连成大块
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    # 左侧头像区域上限（聊天记录窗口中头像一般在左侧 ~14% 内）
    avatar_limit_x = int(img_w * 0.14)
    # 若图片区域位于窗口顶/底边缘被截断过半，仍可保留供后续滚动帧完整提取
    raw_boxes: List[Tuple[int, int, int, int]] = []

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_width or h < min_height:
            continue
        # 排除左侧小头像
        if x < avatar_limit_x and (x + w) < int(img_w * 0.20) and w <= 68 and h <= 68:
            continue
        # 排除占满整个窗口的异常外框
        if w > int(img_w * 0.92) and h > int(img_h * 0.92):
            continue

        roi_bgr = bgr[y : y + h, x : x + w]
        roi_diff = diff[y : y + h, x : x + w]
        non_bg_ratio = float(np.count_nonzero(roi_diff > 10)) / float(w * h)

        # 纯文字气泡外框背景若接近窗口背景，non_bg_ratio 会偏低（< 0.35）；
        # 但如果是白底截图或浅灰卡片，也检查色彩标准差 / 梯度能量
        std_val = float(np.mean(np.std(roi_bgr.astype(np.float32), axis=(0, 1))))
        gray_roi = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray_roi, 60, 160)
        edge_density = float(np.count_nonzero(edges)) / float(w * h)

        # 过滤掉极单调纯色块（例如空白占位）或极稀疏的孤立文字
        if non_bg_ratio < 0.32 and std_val < 12.0:
            continue
        if std_val < 4.0 and edge_density < 0.01:
            continue

        # 如果是横跨很宽但很扁的条状卡片（多半是合并转发卡片/链接卡片或单行文字粘连）
        aspect = w / float(h)
        if aspect > 4.5 and h < 95:
            continue

        raw_boxes.append((x, y, x + w, y + h))

    # 合并轻微重叠或嵌套的子框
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
