"""资料整理与导出模块：生成 Markdown、纯文本、离线 HTML 及用于云盘上传的 ZIP 打包文件。"""

from __future__ import annotations

import html
import re
import zipfile
from datetime import datetime
from pathlib import Path

from .config import AppConfig
from .extractor import ExtractionResult


def sanitize_filename(name: str, max_len: int = 40) -> str:
    """清理文件名中的非法字符，保留中文、字母、数字与常见连接符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" ._")
    if not cleaned:
        cleaned = "微信聊天记录"
    return cleaned[:max_len]


def allocate_task_dir(base_output_dir: Path, title: str = "微信聊天记录") -> Path:
    """为单次提取任务创建带时间戳的独立整理目录。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_title = sanitize_filename(title)
    task_dir = base_output_dir / f"{stamp}_{safe_title}"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "images").mkdir(exist_ok=True)
    return task_dir


def export_extraction_result(result: ExtractionResult, config: AppConfig) -> ExtractionResult:
    """将提取结果导出为 Markdown、TXT、HTML 以及云盘上传 ZIP 压缩包。"""
    if result.output_dir is None:
        result.output_dir = allocate_task_dir(config.resolved_output_dir(), result.title)

    out_dir = result.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. 生成 Markdown 文档 (README.md)
    md_lines = [
        f"# {result.title}",
        "",
        f"- **提取时间**：{now_str}",
        f"- **耗时**：{result.elapsed_sec:.1f} 秒" if result.elapsed_sec > 0 else "- **耗时**：--",
        f"- **文字行数**：{result.text_count}",
        f"- **图片数量**：{result.image_count}",
        f"- **滚动页数**：{result.pages_scrolled}",
        f"- **任务状态**：{'已手动中止（已保存当前进度）' if result.cancelled else '已完成'}",
        "",
        "---",
        "",
        "## 图文整理正文",
        "",
    ]

    txt_lines = [
        f"标题：{result.title}",
        f"提取时间：{now_str}",
        f"统计：{result.text_count} 行文字 / {result.image_count} 张图片",
        "=" * 48,
        "",
    ]

    for item in result.items:
        if item.kind == "text":
            md_lines.append(item.content)
            md_lines.append("")
            txt_lines.append(item.content)
        elif item.kind == "image":
            tag = "高清原图" if item.hd_from_clipboard else "截图裁剪"
            img_name = Path(item.content).name
            md_lines.append(f"![{img_name} ({item.width}x{item.height}, {tag})]({item.content})")
            md_lines.append("")
            txt_lines.append(f"[图片: {item.content} | {item.width}x{item.height} | {tag}]")

    md_path = out_dir / "README.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    result.markdown_path = md_path

    # 2. 生成纯文本归档 (notes.txt)
    txt_path = out_dir / "notes.txt"
    txt_path.write_text("\n".join(txt_lines), encoding="utf-8")
    result.text_path = txt_path

    # 3. 生成离线 HTML 阅读页 (index.html)，方便直接打印为 PDF
    if config.create_html:
        html_path = out_dir / "index.html"
        html_path.write_text(_build_html(result, now_str), encoding="utf-8")
        result.html_path = html_path

    # 4. 生成一键云盘上传 ZIP 压缩包
    if config.create_zip:
        zip_name = f"{sanitize_filename(result.title)}_{datetime.now().strftime('%Y%m%d_%H%M')}.zip"
        zip_path = out_dir / zip_name
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(out_dir.rglob("*")):
                if file_path.is_file() and file_path != zip_path:
                    zf.write(file_path, arcname=file_path.relative_to(out_dir))
        result.zip_path = zip_path

    return result


def _build_html(result: ExtractionResult, now_str: str) -> str:
    """构建简洁可打印的离线 HTML 图文整理页。"""
    body_blocks = []
    for item in result.items:
        if item.kind == "text":
            escaped = html.escape(item.content)
            body_blocks.append(f'<p class="msg-text">{escaped}</p>')
        elif item.kind == "image":
            rel = html.escape(item.content)
            meta = f"{item.width}x{item.height} · {'高清原图' if item.hd_from_clipboard else '截图'}"
            body_blocks.append(
                f'<figure class="msg-img">'
                f'<a href="{rel}" target="_blank"><img src="{rel}" alt="{rel}" loading="lazy"/></a>'
                f"<figcaption>{html.escape(Path(item.content).name)} ({html.escape(meta)})</figcaption>"
                f"</figure>"
            )

    content_html = "\n".join(body_blocks) if body_blocks else "<p>暂无提取内容。</p>"
    safe_title = html.escape(result.title)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    body {{
      font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
      background: #f5f6f7;
      color: #1f2329;
      margin: 0;
      padding: 24px 16px;
      line-height: 1.7;
    }}
    .container {{
      max-width: 860px;
      margin: 0 auto;
      background: #ffffff;
      border-radius: 12px;
      padding: 28px 32px;
      box-shadow: 0 2px 12px rgba(0, 0, 0, 0.06);
    }}
    h1 {{
      margin: 0 0 8px;
      font-size: 22px;
      color: #111827;
    }}
    .meta {{
      color: #6b7280;
      font-size: 13px;
      margin-bottom: 20px;
      padding-bottom: 14px;
      border-bottom: 1px solid #e5e7eb;
    }}
    .msg-text {{
      margin: 6px 0;
      font-size: 15px;
      word-break: break-word;
    }}
    .msg-img {{
      margin: 14px 0;
      padding: 10px;
      background: #f9fafb;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      text-align: center;
    }}
    .msg-img img {{
      max-width: 100%;
      height: auto;
      border-radius: 4px;
    }}
    .msg-img figcaption {{
      margin-top: 6px;
      font-size: 12px;
      color: #6b7280;
    }}
    @media print {{
      body {{ background: #fff; padding: 0; }}
      .container {{ box-shadow: none; max-width: 100%; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <h1>{safe_title}</h1>
    <div class="meta">
      提取时间：{html.escape(now_str)} ｜ 文字：{result.text_count} 行 ｜ 图片：{result.image_count} 张
    </div>
    {content_html}
  </div>
</body>
</html>
"""
