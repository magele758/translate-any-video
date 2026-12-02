# Translate Any Video — 30 秒免费拉出可阅读中文字幕

拿到一段生肉英文演示视频，模型已在本机时 30 秒内免费拉出可阅读的中文字幕，用来先验证翻译质量。

**[中文文档](README.zh.md)**

## 90 秒快速体验

下面的命令都在本仓库里，对应 `server/env.yaml`、`server/requirements.txt`、`server/download_models.py` 和 `server/main.py`。第一次拉模型大约要 1–2 分钟；模型已经在本机时，起服务后打开英文视频就能看到中文字幕。

```bash
cd server
conda env create -f env.yaml
conda activate asr-translate
pip install -r requirements.txt
python download_models.py
python main.py
```

另开一个终端确认服务已经起来：

```bash
curl -sf http://localhost:8765/health
```

也可以在仓库根目录执行 `./server/start.sh`，它等价于在 conda 环境 `asr-translate` 里运行 `python main.py`。然后在 Chrome 打开扩展管理页，打开开发者模式，选择「加载未打包的扩展程序」，选中本仓库的 `extension/` 目录。

## 诚实对比（/vs）

| 维度 | 本项目 | 常见替代方案 / 旧工作流 |
| --- | --- | --- |
| 先看翻译质量 | 模型已在本机时，30 秒内免费叠出可阅读中文字幕 | 打开庞大剪辑软件，导入视频，等自动识别，再付费导出字幕 |
| 零安装看平台字幕 | 要先在本机准备 Python 环境和浏览器扩展 | YouTube 自带字幕零安装，这一项替代方案仍然更合适 |
| 剪辑、调色、多轨 | 只做听写和中文字幕，不做剪辑 | 剪辑软件在剪切、调色、多轨上仍然更好 |
| 有版权保护的片源 | 这类页面经常抓不到声音 | 官方播放器或已购字幕在这些片源上仍然更合适 |

## 不适用边界（When Not to Use）

- 不适合只想剪辑、调色或做多轨成片的人，请继续用剪辑软件。
- 不适合 Netflix 等有版权保护、页面禁止采集声音的片源。
- Limitations：口型对齐的配音还没做完，长课实时配音不是这个免费楔子要交付的能力。
- When not to use：没有 macOS、Python 3.11 或 Chrome 时不要装；你只要平台已经附带的字幕、并不想在本机跑模型时，用视频网站自带字幕更快。

## 实机演示与验证

仓库里没有产品演示 GIF。可复现的 60 秒体验：模型已在本机时，在 `server/` 里执行下面的命令。不带文件时用一段静音样例，终端打印 `Pipeline OK` 即表示听写和翻译链路通了。

```bash
conda activate asr-translate
cd server
python test_pipeline.py
python test_pipeline.py your.wav
```

有一段英文 wav 时，第二条命令会跑完听写和英译中。浏览器里的 30 秒体验：健康检查通过后，打开 YouTube 或 Bilibili 的英文视频，点扩展图标，确认地址是 `ws://localhost:8765/ws`，点 Start 再播放，中文字幕叠在画面上。

字幕质量看顺眼之后，再去尖刀产品做页面级解读。桥接尖刀：`pagelens-interpret`

https://github.com/magele758/pagelens-interpret

---


## Requirements

- macOS (Apple Silicon recommended)
- Python 3.11+
- Chrome browser
- ffmpeg (installed via conda)

## Quick Start

### 1. Create conda environment and install dependencies

```bash
cd server
conda env create -f env.yaml
conda activate asr-translate
pip install -r requirements.txt
```

First run will download the Whisper base model and argos-translate en→zh language pack (requires internet).

**Pre-download (recommended)** — models go to `server/models/`:
```bash
cd server
conda activate asr-translate
# For users in China, use mirror for faster download
HF_ENDPOINT=https://hf-mirror.com python download_models.py
# Or download directly
python download_models.py
```

**Acceleration**: `export HF_TOKEN=your_token` or `HF_ENDPOINT=https://hf-mirror.com` (China mirror)

### 2. Start the local server

```bash
cd server
conda activate asr-translate
python main.py
```

Or use the script: `./server/start.sh`

Server listens on `http://0.0.0.0:8765`, WebSocket at `ws://localhost:8765/ws`.
**First startup takes ~1–2 minutes** for model loading. Use `curl http://localhost:8765/health` to check status.

### 3. Install the Chrome extension

1. Open Chrome → Extensions → Manage extensions
2. Enable "Developer mode"
3. Click "Load unpacked"
4. Select the `extension` folder in this project

### 4. Usage

1. Open a page with an English video (e.g. YouTube, Bilibili)
2. Click the extension icon, confirm server URL is `ws://localhost:8765/ws`
3. Click "Start", then play the video
4. Chinese subtitles appear overlaid on the video

## Project structure

```
├── extension/          # Chrome extension
│   ├── manifest.json
│   ├── popup/          # Popup UI
│   └── content/        # Content script (capture, display)
├── server/             # Python backend
│   ├── main.py         # FastAPI + WebSocket
│   ├── asr.py          # Whisper ASR
│   ├── translate.py    # argos-translate en→zh
│   └── requirements.txt
└── README.md
```

## Configuration

- **Server URL**: Default `ws://localhost:8765/ws`, can point to another machine
- **Font size**: 16/18/20/24px
- **Position**: Bottom center / Top center

## DRM videos (e.g. Netflix)

`captureStream()` may fail on DRM content. Try non-DRM video sources instead.

## TODO

- [ ] Real-time audio playback replacement (TTS) not fully working yet
- [ ] System-level real-time subtitle generation
- [ ] Multi-language support (optional)
- [ ] Integrate voice model services for same-timbre audio generation
- [ ] Webcam-based real-time audio replacement

## Pipeline test

```bash
conda activate asr-translate
cd server
python test_pipeline.py              # Silent test
python test_pipeline.py your.wav    # Test with WAV file
```
