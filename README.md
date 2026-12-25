# WeChatRecordExtractor（微信合并聊天记录快速提取插件）

一款专为 Windows 桌面版微信（兼容微信 4.x `Weixin.exe` 与 3.9 `WeChat.exe`）打造的**轻量级桌面悬浮辅助插件**。  
针对群友转发的**「群聊的聊天记录 / 合并转发聊天记录卡片」**，一键快速定位打开，自动滚动并提取其中的**全部文字与高清原图**，整理为结构化的 **Markdown + 图片文件夹 + 离线网页 + 一键云盘上传 ZIP 压缩包**。

---

## 核心痛点解决

1. **快速定位打开「聊天记录」卡片**：
   - 自动识别当前微信聊天界面中显示的 `群聊的聊天记录` / `xxx的聊天记录` 卡片并点击打开弹窗，无需手动来回查找点击。
2. **图文按序全量提取 + 自动去重**：
   - **文字提取**：内置离线高精度中英混排 `RapidOCR (PP-OCRv4)`（并支持 Windows 原生 `WinRT OCR` 自动兜底），配合跨帧重叠行对齐算法，消除滚动拼接产生的重复文本。
   - **高清图片提取**：OpenCV 自动识别正文图片区域（过滤头像与纯文本），支持**点击打开看图窗口 + `Ctrl+C` 剪贴板读取无损原图**（失败时自动降级为高清截图裁剪），并通过 64 位感知哈希（`dHash`）去重。
3. **专为「资料整理 & 云盘上传」设计**：
   - 每次提取自动生成独立整理包：
     - `README.md`：按消息先后顺序图文混排的 Markdown 笔记（支持直接导入 Obsidian / Notion / 语雀）。
     - `notes.txt`：纯文本归档，方便检索或直接发送给 AI 总结复习。
     - `index.html`：离线排版阅读页，支持浏览器一键 `Ctrl+P` 导出 PDF。
     - `images/`：按顺序命名的高清图片目录（`img_001.png`, `img_002.png`, ...）。
     - `*.zip`：标准结构压缩包，可直接拖入百度网盘、阿里云盘、夸克网盘、OneDrive、Google Drive 上传备份。
4. **微信风格悬浮条 + 全局热键 + 系统托盘**：
   - 自动贴合微信主窗口右侧停靠，支持自由拖动与最小化到系统托盘。
   - `Ctrl + Shift + E`：一键扫描、打开最新「聊天记录」卡片并自动提取。
   - `Ctrl + Shift + X`：直接提取当前已打开的「聊天记录」详情窗口。

---

## 技术原理（零内存注入、安全合规）

本工具完全通过 Windows 官方公开能力与计算机视觉实现，**不读取微信加密数据库、不进行 DLL 注入或内存破解**：
- **DPI 感知与离屏捕获**：开启 `Per-Monitor v2 DPI Awareness` 并使用 `PrintWindow (PW_RENDERFULLCONTENT)` 离屏采集目标窗口，即使悬浮条或其他窗口遮挡也不会污染截图或文字。
- **像素级条带拼接与双重原图去重**：通过 `cv2.matchTemplate` 精确对齐相邻帧垂直位移，仅对新增区域执行遮罩 OCR；提取高清原图后执行像素 `SHA256` 与 `dHash` 双重去重，避免跨屏重复保存。
- **防鼠标失控与急停保护**：每次键鼠操作后瞬时归还鼠标原位，提取过程中支持随时按 `Esc` / `F8` / `Ctrl+Shift+S` 中止。

---

## 快速开始

### 1. 源码运行

> 环境要求：Windows 10 / 11，Python 3.10+

```bash
git clone https://github.com/zifan-hod/WeChatRecordExtractor.git
cd WeChatRecordExtractor
pip install -r requirements.txt
python main.py
```

### 2. 打包为独立 `.exe` 可执行文件

```bash
python build.py
```

打包完成后可在 `dist/WeChatRecordExtractor.exe` 找到单文件程序，双击即可直接运行。

---

## 使用说明

1. 打开电脑版微信，进入包含「群聊的聊天记录」卡片的对话界面。
2. 启动本插件，悬浮条会自动停靠在微信窗口右侧：
   - 点击 **「⚡ 一键打开并提取 (Ctrl+Shift+E)」**：自动查找聊天窗口中的最新「聊天记录」卡片并打开，随后自动向下滚动抓取全部文字和图片。
   - 若你已经手动打开了「聊天记录」弹窗，可直接点击 **「📄 提取已打开窗口 (Ctrl+Shift+X)」**。
3. 提取过程中可随时点击 **「⏹ 停止」** 中断，程序会自动保存已经提取到的内容。
4. 提取完成后，点击底部的 **「📂 打开目录」**、**「📝 看 Markdown」** 或 **「📦 定位 ZIP」** 即可直接整理或上传云盘。

---

## 目录结构

```text
WeChatRecordExtractor/
├── main.py                     # 程序入口
├── build.py                    # PyInstaller 单文件打包脚本
├── requirements.txt            # Python 依赖列表
├── src/wx_extractor/
│   ├── config.py               # 配置读写与路径管理
│   ├── win_api.py              # Win32 窗口、热键、截图、剪贴板原图读取
│   ├── ocr_engine.py           # RapidOCR + Windows WinRT OCR 抽象层
│   ├── card_locator.py         # 聊天记录卡片识别与自动点击打开
│   ├── image_detector.py       # OpenCV 图片区域检测与 dHash 去重
│   ├── extractor.py            # 自动滚动、图文交错抓取与文本去重流水线
│   ├── exporter.py             # Markdown / TXT / HTML / ZIP 导出引擎
│   └── ui_floating.py          # 悬浮插件条、设置面板与系统托盘
└── tests/                      # 单元测试
```

---

## 注意事项

- 若对速度有极致要求，可在悬浮条 `⚙ 详情` 中勾选 **「极速 OCR 模式（Windows 原生）」**，或取消勾选 **「提取高清原图」** 切换为直接原分辨率裁剪模式（整体耗时通常仅需数秒）。
- 自动滚动和点击提取原图期间会接管鼠标滚轮与剪贴板，建议等待当前任务完成后再操作鼠标（或随时点「停止」）。

## License

[MIT License](LICENSE)
