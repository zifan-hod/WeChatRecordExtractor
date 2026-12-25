"""PyInstaller 打包脚本：生成可独立分发的 Windows 单目录/单文件可执行程序。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def build_exe() -> int:
    root = Path(__file__).resolve().parent
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onefile",
        "--name",
        "WeChatRecordExtractor",
        "--paths",
        str(root / "src"),
        "--collect-all",
        "rapidocr_onnxruntime",
        str(root / "main.py"),
    ]
    print("Executing:", " ".join(cmd))
    return subprocess.call(cmd, cwd=str(root))


if __name__ == "__main__":
    raise SystemExit(build_exe())
