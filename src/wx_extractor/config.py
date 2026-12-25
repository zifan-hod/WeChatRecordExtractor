"""配置管理模块：负责插件运行参数的默认值、读取与持久化保存。"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path


def get_app_base_dir() -> Path:
    """获取程序运行根目录（兼容源码运行与 PyInstaller 打包运行）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


@dataclass
class AppConfig:
    """插件全局配置项。"""

    output_dir: str = ""
    ocr_backend: str = "auto"  # "auto" | "rapidocr" | "winrt"
    hd_image_mode: bool = True  # True: 尝试点击图片并用 Ctrl+C 提取原图；False: 仅高分截图裁剪
    scroll_clicks: int = 8  # 每次滚动的滚轮刻度数（正整数，内部转为向下负数）
    scroll_delay_sec: float = 0.25  # 滚动后等待界面稳定的时间
    max_scroll_pages: int = 120  # 单次最大滚动页数保护，防止异常死循环
    create_zip: bool = True  # 是否自动生成用于云盘上传的 ZIP 压缩包
    create_html: bool = True  # 是否生成便于浏览器阅读/打印 PDF 的离线 HTML
    follow_wechat: bool = True  # 悬浮条是否自动贴合微信主窗口右侧
    topmost: bool = True  # 悬浮条是否保持置顶
    click_delay_sec: float = 0.35  # 点击图片等待预览窗口打开的超时缓冲
    compact_timestamps: bool = True  # 是否折叠连续重复的时间戳（如 2026年12月24日13:29）
    use_print_window: bool = True  # 使用 PrintWindow 离屏捕获，避免悬浮窗或其它窗口遮挡污染

    def resolved_output_dir(self) -> Path:
        """返回最终生效的输出目录路径，并确保目录存在。"""
        base = Path(self.output_dir) if self.output_dir else get_app_base_dir() / "output"
        base.mkdir(parents=True, exist_ok=True)
        return base


def get_config_path() -> Path:
    """返回用户配置文件路径。"""
    return get_app_base_dir() / "user_config.json"


def load_config() -> AppConfig:
    """加载本地配置，若不存在或解析失败则返回默认配置。"""
    path = get_config_path()
    if not path.exists():
        return AppConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        defaults = AppConfig()
        valid = {k: raw[k] for k in asdict(defaults) if k in raw}
        return AppConfig(**valid)
    except Exception:
        return AppConfig()


def save_config(cfg: AppConfig) -> None:
    """保存配置到本地 JSON 文件。"""
    path = get_config_path()
    path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
