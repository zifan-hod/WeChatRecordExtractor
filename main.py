"""程序入口：初始化 Windows DPI 感知并启动微信资料提取悬浮插件。"""

from __future__ import annotations

import sys
from pathlib import Path

# 确保直接运行 python main.py 时可以正确导入 src/wx_extractor
SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from wx_extractor.config import load_config
from wx_extractor.ui_floating import FloatingPluginApp
from wx_extractor.win_api import enable_dpi_awareness


def main() -> None:
    enable_dpi_awareness()
    cfg = load_config()
    app = FloatingPluginApp(cfg)
    app.run()


if __name__ == "__main__":
    main()
