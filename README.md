# Playlist2Notebook

Desktop GUI tool (Python + Tkinter) to download, clean, and merge YouTube playlist transcripts into study-ready text files for **Google NotebookLM**.

ابزار دسکتاپ (Python + Tkinter) برای دانلود، پاک‌سازی و ادغام متن/زیرنویس تمام ویدیوهای یک پلی‌لیست یوتیوب، آماده بارگذاری در **Google NotebookLM**.

## Features / امکانات
- Batch downloads subtitles/transcripts from YouTube playlists via `yt-dlp` (supports `json3`, `xml`, `srt`, and `vtt`).
- Cleans timestamps, HTML tags, and duplicate lines; optionally merges text into readable paragraphs.
- Multi-threaded worker pool for faster playlist processing.
- Language preference presets (`en`, `fa`, `en,fa`, `en,fa,ar`, `en,es,fr,de`).
- Saves individual transcripts per video plus a merged output file ready for NotebookLM.
- Optional browser cookie support (Firefox, Chrome, Edge, Brave, Opera, or `cookies.txt`) for login-gated videos.
- Optional local proxy detection (defaults to `http://127.0.0.1:10808` only if open).
- Dark & light themes with layout-independent `Ctrl+A/C/V/X` shortcuts (works with Persian and other non-Latin keyboard layouts).

## Installation / نصب

```bash
git clone https://github.com/healer3883-arch/playlist2notebook.git
cd playlist2notebook
pip install -r requirements.txt
```

> Requires Python 3.10+ with `tkinter` enabled.

## Usage / اجرا

```bash
python app.py
```

1. Paste a YouTube playlist URL.
2. Choose language preferences, worker count, and output folder (defaults to `~/Documents/Playlist2Notebook`).
3. Start the download and upload the generated `.txt` files to NotebookLM.

## Notes
- Downloaded transcripts, local settings (`~/.playlist2notebook.json`), and browser cookie files are stored locally on your machine and are **never** included in this repository.
- Use responsibly and respect YouTube's Terms of Service and content creators' copyrights.

## License
MIT
