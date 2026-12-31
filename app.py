"""Playlist2Notebook — Prepare YouTube playlists for Google NotebookLM."""

from __future__ import annotations

import base64
import html as html_lib
import http.cookiejar
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlparse

try:
    import yt_dlp as _yt_dlp_mod
except ImportError:
    _yt_dlp_mod = None

try:
    from curl_cffi import requests as _cffi_requests
except ImportError:
    _cffi_requests = None


THEMES = {
    "dark": {
        "bg": "#18181b",
        "surface": "#27272a",
        "surface_alt": "#3f3f46",
        "fg": "#f4f4f5",
        "muted": "#a1a1aa",
        "accent": "#3b82f6",
        "accent_hover": "#2563eb",
        "success": "#22c55e",
        "warning": "#f59e0b",
        "error": "#ef4444",
        "border": "#3f3f46",
        "input_bg": "#1f1f23",
    },
    "light": {
        "bg": "#f4f4f5",
        "surface": "#ffffff",
        "surface_alt": "#e4e4e7",
        "fg": "#18181b",
        "muted": "#52525b",
        "accent": "#2563eb",
        "accent_hover": "#1d4ed8",
        "success": "#16a34a",
        "warning": "#d97706",
        "error": "#dc2626",
        "border": "#d4d4d8",
        "input_bg": "#ffffff",
    },
}

DEFAULT_PROXY = "http://127.0.0.1:10808"
DEFAULT_OUTPUT_DIR = str(Path.home() / "Documents" / "Playlist2Notebook")
SETTINGS_PATH = Path.home() / ".playlist2notebook.json"
P2N_COOKIES_PATH = Path.home() / ".p2n_cookies.txt"
P2N_PROFILE_DIR = Path.home() / ".p2n_browser"
LANG_PRESETS = ["en", "fa", "en,fa", "en,fa,ar", "en,es,fr,de"]
WORKER_PRESETS = ["1", "2", "4", "6", "8"]
COOKIE_PRESETS = ["None", "firefox", "chrome", "edge", "brave", "opera", "cookies.txt..."]

SRT_TIMECODE_RE = re.compile(
    r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}.*$"
)
VTT_TIMECODE_RE = re.compile(
    r"^(?:\d{2}:)?\d{2}:\d{2}\.\d{3}\s*-->\s*(?:\d{2}:)?\d{2}:\d{2}\.\d{3}.*$"
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
MULTI_SPACE_RE = re.compile(r"\s+")

# Windows virtual-key codes for layout-independent Ctrl+A/C/V/X (works in Persian/non-Latin layouts)
VK_A, VK_C, VK_V, VK_X = 65, 67, 86, 88


def is_local_proxy_open(proxy_url: str) -> bool:
    """Return True if the configured local proxy host:port accepts TCP connections."""
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 10808
        with socket.create_connection((host, port), timeout=0.35):
            return True
    except OSError:
        return False


def find_ytdlp_cmd() -> list[str] | None:
    """Return the command prefix to invoke yt-dlp, or None if unavailable."""
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    try:
        res = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if res.returncode == 0:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


def clean_subtitle_text(content: str, merge_paragraphs: bool = True) -> str:
    """Strip SRT/VTT timestamps, indices, tags, and rolling duplicates."""
    lines: list[str] = []
    prev_line = ""
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.isdigit():
            continue
        if line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        if SRT_TIMECODE_RE.match(line) or VTT_TIMECODE_RE.match(line):
            continue
        line = HTML_TAG_RE.sub("", line).strip()
        line = MULTI_SPACE_RE.sub(" ", line)
        if not line or line == prev_line:
            continue
        # Skip if current line is an exact suffix/prefix overlap from YouTube rolling captions
        if lines and line.startswith(lines[-1]) and len(line) > len(lines[-1]):
            lines[-1] = line
            prev_line = line
            continue
        lines.append(line)
        prev_line = line

    if not lines:
        return ""
    if not merge_paragraphs:
        return "\n".join(lines)

    return _lines_to_paragraphs(lines)


def _lines_to_paragraphs(lines: list[str]) -> str:
    """Group cleaned caption lines into NotebookLM-friendly paragraphs."""
    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for line in lines:
        buf.append(line)
        buf_len += len(line) + 1
        if buf_len >= 900 and line.endswith((".", "!", "?", "؟", "。")):
            paragraphs.append(" ".join(buf))
            buf.clear()
            buf_len = 0
    if buf:
        paragraphs.append(" ".join(buf))
    return "\n\n".join(paragraphs)


def parse_json3_subtitles(raw: str, merge_paragraphs: bool = True) -> str:
    """Extract clean text from YouTube json3 subtitle payload."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    lines: list[str] = []
    prev = ""
    for ev in data.get("events", []):
        segs = ev.get("segs") or []
        txt = "".join(s.get("utf8", "") for s in segs)
        txt = MULTI_SPACE_RE.sub(" ", html_lib.unescape(txt)).strip()
        if not txt or txt == prev:
            continue
        lines.append(txt)
        prev = txt
    if not lines:
        return ""
    return _lines_to_paragraphs(lines) if merge_paragraphs else "\n".join(lines)


def parse_xml_subtitles(raw: str, merge_paragraphs: bool = True) -> str:
    """Extract clean text from YouTube srv1/srv2/srv3 or ttml XML captions."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return clean_subtitle_text(raw, merge_paragraphs=merge_paragraphs)
    lines: list[str] = []
    prev = ""
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag in ("text", "p", "s"):
            # Skip container <p> when it has child <s> elements (handled individually)
            if tag == "p" and any(ch.tag.split("}")[-1] == "s" for ch in elem):
                continue
            txt = "".join(elem.itertext())
            txt = MULTI_SPACE_RE.sub(" ", html_lib.unescape(txt)).strip()
            if not txt or txt == prev:
                continue
            lines.append(txt)
            prev = txt
    if not lines:
        return ""
    return _lines_to_paragraphs(lines) if merge_paragraphs else "\n".join(lines)


def parse_any_subtitle(raw: str, ext: str, merge_paragraphs: bool = True) -> str:
    """Parse srt, vtt, json3, srv1/2/3, or ttml subtitles into clean text."""
    ext_l = ext.lower().lstrip(".")
    if ext_l == "json3" or raw.lstrip().startswith("{"):
        return parse_json3_subtitles(raw, merge_paragraphs=merge_paragraphs)
    if ext_l in ("srv1", "srv2", "srv3", "ttml", "xml") or raw.lstrip().startswith("<"):
        return parse_xml_subtitles(raw, merge_paragraphs=merge_paragraphs)
    return clean_subtitle_text(raw, merge_paragraphs=merge_paragraphs)


def load_cookie_header(cookiefile_path: str | None) -> str | None:
    """Read Netscape cookies.txt and return a Cookie HTTP header for youtube.com."""
    if not cookiefile_path or not os.path.exists(cookiefile_path):
        return None
    jar = http.cookiejar.MozillaCookieJar(cookiefile_path)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return None
    pairs = [f"{c.name}={c.value}" for c in jar if "youtube.com" in c.domain]
    return "; ".join(pairs) if pairs else None


def has_youtube_auth_cookies(cookiefile_path: str | None) -> bool:
    """Return True if cookiefile contains authenticated .youtube.com session cookies."""
    if not cookiefile_path or not os.path.exists(cookiefile_path):
        return False
    jar = http.cookiejar.MozillaCookieJar(cookiefile_path)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return False
    auth_names = {"SAPISID", "SID", "__Secure-3PSID", "LOGIN_INFO", "__Secure-1PSID"}
    return any("youtube.com" in c.domain and c.name in auth_names for c in jar)


def find_chromium_browser() -> str | None:
    """Return path to Google Chrome (preferred) or Microsoft Edge."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("msedge")


def cdp_get_all_cookies(port: int) -> list[dict]:
    """Read decrypted cookies from a Chromium CDP endpoint using stdlib WebSocket."""
    tabs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3).read())
    target = next((t for t in tabs if t.get("type") == "page"), tabs[0])
    ws_url = target["webSocketDebuggerUrl"]
    host_port = ws_url.split("/")[2]
    path = "/" + "/".join(ws_url.split("/")[3:])
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(4096)

        payload = json.dumps({"id": 1, "method": "Network.getAllCookies"}).encode()
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        def read_exact(count: int) -> bytes:
            out = bytearray()
            while len(out) < count:
                chunk = s.recv(count - len(out))
                if not chunk:
                    raise EOFError("CDP socket closed")
                out.extend(chunk)
            return bytes(out)

        while True:
            _, b2 = read_exact(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", read_exact(8))[0]
            if b2 & 0x80:
                read_exact(4)
            msg = json.loads(read_exact(ln).decode("utf-8"))
            if msg.get("id") == 1:
                return msg.get("result", {}).get("cookies", [])
    finally:
        s.close()


def write_netscape_cookies(cookies: list[dict], out_path: Path) -> int:
    """Save CDP cookie dicts in Netscape cookies.txt format for yt-dlp."""
    lines = ["# Netscape HTTP Cookie File"]
    kept = 0
    for c in cookies:
        domain = c.get("domain", "")
        if "youtube.com" not in domain and "google.com" not in domain:
            continue
        inc_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.get("path") or "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        raw_exp = int(c.get("expires") or 0)
        if raw_exp <= 0:
            raw_exp = int(time.time()) + 30 * 86400
        exp = str(raw_exp)
        name = c.get("name", "")
        value = c.get("value", "")
        if not name:
            continue
        lines.append(f"{domain}\t{inc_sub}\t{path}\t{secure}\t{exp}\t{name}\t{value}")
        kept += 1
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return kept


def fetch_caption_url(
    url: str, proxy_url: str | None, cookie_header: str | None = None
) -> tuple[int, str]:
    """Fetch a subtitle URL using curl_cffi TLS Chrome impersonation (or urllib fallback)."""
    headers = {"Referer": "https://www.youtube.com/"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    if _cffi_requests is not None:
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        resp = _cffi_requests.get(
            url, impersonate="chrome", proxies=proxies, headers=headers, timeout=15
        )
        return resp.status_code, resp.text or ""
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    opener_headers = [
        (
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ),
        ("Referer", "https://www.youtube.com/"),
    ]
    if cookie_header:
        opener_headers.append(("Cookie", cookie_header))
    opener.addheaders = opener_headers
    try:
        with opener.open(url, timeout=15) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as he:
        return he.code, ""


def sanitize_filename(name: str) -> str:
    """Sanitize a string for safe use as a filename."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")
    return cleaned[:80] or "merged_playlist"


def open_folder(path: str) -> None:
    """Open a directory in the system file manager."""
    os.makedirs(path, exist_ok=True)
    system = platform.system()
    if system == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def pick_best_sub_file(files: list[Path], langs: list[str]) -> Path | None:
    """Pick the best matching subtitle file based on language priority."""
    if not files:
        return None
    exts = (".srv1", ".ttml", ".vtt", ".srt", ".json3", ".srv2", ".srv3")
    for ext in exts:
        for lang in langs:
            prefix = f".{lang.strip()}"
            for f in files:
                if f.suffix == ext and (
                    f.stem.endswith(prefix) or f"{prefix}-" in f.name
                ):
                    return f
    for ext in exts:
        for f in files:
            if f.suffix == ext:
                return f
    return files[0]


class Playlist2NotebookApp:
    """Main Tkinter application for Playlist2Notebook."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Playlist2Notebook")
        self.root.geometry("820x740")
        self.root.minsize(680, 620)

        self.theme_name = "dark"
        self.is_busy = False
        self.cancel_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[str]] = set()
        self.ytdlp_cmd: list[str] | None = find_ytdlp_cmd()

        self.url_var = tk.StringVar()
        self.proxy_enabled_var = tk.BooleanVar(value=is_local_proxy_open(DEFAULT_PROXY))
        self.proxy_var = tk.StringVar(value=DEFAULT_PROXY)
        self.lang_var = tk.StringVar(value="en,fa")
        self.workers_var = tk.StringVar(value="2")
        self.cookies_var = tk.StringVar(
            value="cookies.txt..." if P2N_COOKIES_PATH.exists() else "None"
        )
        self.cookies_file_var = tk.StringVar(
            value=str(P2N_COOKIES_PATH) if P2N_COOKIES_PATH.exists() else ""
        )
        self.output_dir_var = tk.StringVar(value=DEFAULT_OUTPUT_DIR)
        self.separate_files_var = tk.BooleanVar(value=True)
        self.merged_file_var = tk.BooleanVar(value=False)
        self.paragraph_mode_var = tk.BooleanVar(value=True)
        self.include_urls_var = tk.BooleanVar(value=True)
        self.count_var = tk.StringVar(value="Links: 0 videos")
        self.status_var = tk.StringVar(value="Ready.")
        self.last_failed_urls: list[str] = []

        self._load_settings()
        self._build_context_menu()
        self._build_ui()
        self._bind_clipboard_shortcuts()
        self._apply_theme()
        self._refresh_ytdlp_banner()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _load_settings(self) -> None:
        if not SETTINGS_PATH.exists():
            return
        try:
            cfg = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return
        self.theme_name = cfg.get("theme", self.theme_name)
        if cfg.get("proxy"):
            self.proxy_var.set(cfg["proxy"])
        if "proxy_enabled" in cfg:
            self.proxy_enabled_var.set(bool(cfg["proxy_enabled"]) or is_local_proxy_open(self.proxy_var.get()))
        if cfg.get("lang"):
            self.lang_var.set(cfg["lang"])
        if cfg.get("workers") in WORKER_PRESETS:
            self.workers_var.set(cfg["workers"])
        if cfg.get("cookies") in COOKIE_PRESETS:
            self.cookies_var.set(cfg["cookies"])
        if cfg.get("cookies_file"):
            self.cookies_file_var.set(cfg["cookies_file"])
        if cfg.get("output_dir"):
            self.output_dir_var.set(cfg["output_dir"])
        for key, var in (
            ("separate_files", self.separate_files_var),
            ("merged_file", self.merged_file_var),
            ("paragraph_mode", self.paragraph_mode_var),
            ("include_urls", self.include_urls_var),
        ):
            if key in cfg:
                var.set(bool(cfg[key]))

    def _save_settings(self) -> None:
        cfg = {
            "theme": self.theme_name,
            "proxy_enabled": self.proxy_enabled_var.get(),
            "proxy": self.proxy_var.get().strip(),
            "lang": self.lang_var.get().strip(),
            "workers": self.workers_var.get(),
            "cookies": self.cookies_var.get(),
            "cookies_file": self.cookies_file_var.get(),
            "output_dir": self.output_dir_var.get().strip(),
            "separate_files": self.separate_files_var.get(),
            "merged_file": self.merged_file_var.get(),
            "paragraph_mode": self.paragraph_mode_var.get(),
            "include_urls": self.include_urls_var.get(),
        }
        try:
            SETTINGS_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _on_close(self) -> None:
        self._save_settings()
        self._on_cancel()
        self.root.destroy()

    def _build_context_menu(self) -> None:
        self.ctx_menu = tk.Menu(self.root, tearoff=0)
        self.ctx_menu.add_command(
            label="Cut", command=lambda: self._ctx_action("<<Cut>>")
        )
        self.ctx_menu.add_command(
            label="Copy", command=lambda: self._ctx_action("<<Copy>>")
        )
        self.ctx_menu.add_command(
            label="Paste", command=lambda: self._ctx_action("<<Paste>>")
        )
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(
            label="Select All", command=self._ctx_select_all
        )
        self._ctx_target: tk.Widget | None = None

    def _ctx_action(self, virtual_ev: str) -> None:
        if self._ctx_target is not None:
            self._ctx_target.focus_set()
            self._ctx_target.event_generate(virtual_ev)

    def _ctx_select_all(self) -> None:
        w = self._ctx_target
        if isinstance(w, tk.Entry):
            w.focus_set()
            w.selection_range(0, tk.END)
            w.icursor(tk.END)
        elif isinstance(w, tk.Text):
            w.focus_set()
            w.tag_add(tk.SEL, "1.0", tk.END)
            w.mark_set(tk.INSERT, tk.END)

    def _show_context_menu(self, event: tk.Event) -> str:
        self._ctx_target = event.widget
        try:
            self.ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.ctx_menu.grab_release()
        return "break"

    def _bind_clipboard_shortcuts(self) -> None:
        """Bind layout-independent Ctrl+A/C/V/X and right-click menu on all inputs."""
        def on_ctrl_key(event: tk.Event) -> str | None:
            w = event.widget
            if not isinstance(w, (tk.Entry, tk.Text, ttk.Combobox)):
                return None
            kc = event.keycode
            if kc == VK_V:
                w.event_generate("<<Paste>>")
                return "break"
            if kc == VK_C:
                w.event_generate("<<Copy>>")
                return "break"
            if kc == VK_X:
                w.event_generate("<<Cut>>")
                return "break"
            if kc == VK_A:
                self._ctx_target = w
                self._ctx_select_all()
                return "break"
            return None

        for widget in (
            self.url_entry,
            self.proxy_entry,
            self.lang_combo,
            self.output_entry,
            self.links_text,
            self.single_urls_text,
        ):
            widget.bind("<Control-KeyPress>", on_ctrl_key)
            widget.bind("<Button-3>", self._show_context_menu)

    def _build_ui(self) -> None:
        self.main_frame = tk.Frame(self.root, padx=18, pady=14)
        self.main_frame.pack(fill=tk.BOTH, expand=True)

        # Header
        header = tk.Frame(self.main_frame)
        header.pack(fill=tk.X, pady=(0, 10))
        self.header_frame = header

        self.title_lbl = tk.Label(
            header, text="Playlist2Notebook", font=("Segoe UI", 16, "bold"), anchor="w"
        )
        self.title_lbl.pack(side=tk.LEFT)

        self.subtitle_lbl = tk.Label(
            header,
            text="  YouTube -> NotebookLM",
            font=("Segoe UI", 10),
            anchor="w",
        )
        self.subtitle_lbl.pack(side=tk.LEFT, pady=(4, 0))

        self.theme_btn = tk.Button(
            header,
            text="Light Mode",
            command=self._toggle_theme,
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.theme_btn.pack(side=tk.RIGHT)

        self.signin_btn = tk.Button(
            header,
            text="Sign In YouTube",
            command=self._sign_in_youtube,
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        self.signin_btn.pack(side=tk.RIGHT, padx=(0, 8))

        # Missing yt-dlp banner
        self.ytdlp_banner = tk.Frame(self.main_frame, padx=10, pady=8)
        self.ytdlp_warn_lbl = tk.Label(
            self.ytdlp_banner,
            text="yt-dlp not found. Install it via: pip install -U yt-dlp",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.ytdlp_warn_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.install_ytdlp_btn = tk.Button(
            self.ytdlp_banner,
            text="Install yt-dlp",
            command=self._install_ytdlp,
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        self.install_ytdlp_btn.pack(side=tk.RIGHT)

        # Input Card
        self.input_card = tk.Frame(self.main_frame, padx=14, pady=12)
        self.input_card.pack(fill=tk.X, pady=(0, 10))

        self.url_lbl = tk.Label(
            self.input_card,
            text="YouTube Playlist URL",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.url_lbl.pack(fill=tk.X, pady=(0, 4))

        url_row = tk.Frame(self.input_card)
        url_row.pack(fill=tk.X, pady=(0, 10))
        self.url_row = url_row

        self.url_entry = tk.Entry(
            url_row, textvariable=self.url_var, font=("Segoe UI", 10), relief=tk.FLAT, bd=6
        )
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.paste_url_btn = tk.Button(
            url_row,
            text="Paste",
            command=self._paste_url,
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        self.paste_url_btn.pack(side=tk.RIGHT)

        self.clear_url_btn = tk.Button(
            url_row,
            text="Clear",
            command=lambda: self.url_var.set(""),
            relief=tk.FLAT,
            padx=8,
            pady=4,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.clear_url_btn.pack(side=tk.RIGHT, padx=(0, 4))

        # Row 2: Proxy + Languages + Workers
        options_row = tk.Frame(self.input_card)
        options_row.pack(fill=tk.X, pady=(0, 10))
        self.options_row = options_row

        proxy_col = tk.Frame(options_row)
        proxy_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 12))
        self.proxy_col = proxy_col

        self.proxy_chk = tk.Checkbutton(
            proxy_col,
            text="Use Local Proxy",
            variable=self.proxy_enabled_var,
            command=self._toggle_proxy_state,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            cursor="hand2",
        )
        self.proxy_chk.pack(fill=tk.X, pady=(0, 3))

        self.proxy_entry = tk.Entry(
            proxy_col, textvariable=self.proxy_var, font=("Segoe UI", 10), relief=tk.FLAT, bd=6
        )
        self.proxy_entry.pack(fill=tk.X)

        lang_col = tk.Frame(options_row)
        lang_col.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 12))
        self.lang_col = lang_col

        self.lang_lbl = tk.Label(
            lang_col,
            text="Subtitle Languages",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.lang_lbl.pack(fill=tk.X, pady=(0, 4))

        self.lang_combo = ttk.Combobox(
            lang_col,
            textvariable=self.lang_var,
            values=LANG_PRESETS,
            font=("Segoe UI", 10),
            width=16,
        )
        self.lang_combo.pack(fill=tk.X, ipady=3)

        workers_col = tk.Frame(options_row)
        workers_col.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 12))
        self.workers_col = workers_col

        self.workers_lbl = tk.Label(
            workers_col,
            text="Parallel Jobs",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.workers_lbl.pack(fill=tk.X, pady=(0, 4))

        self.workers_combo = ttk.Combobox(
            workers_col,
            textvariable=self.workers_var,
            values=WORKER_PRESETS,
            state="readonly",
            font=("Segoe UI", 10),
            width=6,
        )
        self.workers_combo.pack(fill=tk.X, ipady=3)

        cookies_col = tk.Frame(options_row)
        cookies_col.pack(side=tk.RIGHT, fill=tk.Y)
        self.cookies_col = cookies_col

        self.cookies_lbl = tk.Label(
            cookies_col,
            text="Cookies (Bypass 429)",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.cookies_lbl.pack(fill=tk.X, pady=(0, 4))

        self.cookies_combo = ttk.Combobox(
            cookies_col,
            textvariable=self.cookies_var,
            values=COOKIE_PRESETS,
            state="readonly",
            font=("Segoe UI", 10),
            width=13,
        )
        self.cookies_combo.pack(fill=tk.X, ipady=3)
        self.cookies_combo.bind("<<ComboboxSelected>>", self._on_cookie_selected)

        # Row 3: Output folder + formatting toggles
        out_dir_row = tk.Frame(self.input_card)
        out_dir_row.pack(fill=tk.X, pady=(0, 6))
        self.out_dir_row = out_dir_row

        self.out_dir_lbl = tk.Label(
            out_dir_row,
            text="Output Folder:",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.out_dir_lbl.pack(side=tk.LEFT, padx=(0, 8))

        self.output_entry = tk.Entry(
            out_dir_row,
            textvariable=self.output_dir_var,
            font=("Segoe UI", 9),
            relief=tk.FLAT,
            bd=5,
        )
        self.output_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.browse_btn = tk.Button(
            out_dir_row,
            text="Browse",
            command=self._browse_output_dir,
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.browse_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.open_out_btn = tk.Button(
            out_dir_row,
            text="Open",
            command=lambda: open_folder(self.output_dir_var.get().strip() or DEFAULT_OUTPUT_DIR),
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.open_out_btn.pack(side=tk.RIGHT)

        toggles_row = tk.Frame(self.input_card)
        toggles_row.pack(fill=tk.X)
        self.toggles_row = toggles_row

        self.sep_chk = tk.Checkbutton(
            toggles_row,
            text="Separate .txt per Video",
            variable=self.separate_files_var,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        self.sep_chk.pack(side=tk.LEFT, padx=(0, 12))

        self.merged_chk = tk.Checkbutton(
            toggles_row,
            text="Also Merge into One File",
            variable=self.merged_file_var,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.merged_chk.pack(side=tk.LEFT, padx=(0, 12))

        self.para_chk = tk.Checkbutton(
            toggles_row,
            text="Clean Paragraphs",
            variable=self.paragraph_mode_var,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.para_chk.pack(side=tk.LEFT, padx=(0, 12))

        self.inc_url_chk = tk.Checkbutton(
            toggles_row,
            text="Include URL",
            variable=self.include_urls_var,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.inc_url_chk.pack(side=tk.LEFT)

        # Action Buttons
        btn_row = tk.Frame(self.main_frame)
        btn_row.pack(fill=tk.X, pady=(0, 10))
        self.btn_row = btn_row

        self.extract_btn = tk.Button(
            btn_row,
            text="Extract All Video Links",
            command=self._on_extract_links,
            relief=tk.FLAT,
            padx=14,
            pady=8,
            cursor="hand2",
            font=("Segoe UI", 10, "bold"),
        )
        self.extract_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.merge_btn = tk.Button(
            btn_row,
            text="Download Transcripts for NotebookLM",
            command=self._on_merge_transcripts,
            relief=tk.FLAT,
            padx=14,
            pady=8,
            cursor="hand2",
            font=("Segoe UI", 10, "bold"),
        )
        self.merge_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))

        # Output Card (Tabbed: Video Links + Activity Log)
        self.output_card = tk.Frame(self.main_frame, padx=12, pady=10)
        self.output_card.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        self.notebook = ttk.Notebook(self.output_card)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        # Tab 1: Video Links
        self.links_tab = tk.Frame(self.notebook, padx=6, pady=6)
        self.notebook.add(self.links_tab, text=" Video Links ")

        out_top = tk.Frame(self.links_tab)
        out_top.pack(fill=tk.X, pady=(0, 6))
        self.out_top = out_top

        self.count_lbl = tk.Label(
            out_top, textvariable=self.count_var, font=("Segoe UI", 9, "bold"), anchor="w"
        )
        self.count_lbl.pack(side=tk.LEFT)

        self.save_btn = tk.Button(
            out_top,
            text="Save as .txt",
            command=self._save_links,
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.save_btn.pack(side=tk.RIGHT, padx=(6, 0))

        self.copy_btn = tk.Button(
            out_top,
            text="Copy All Links",
            command=self._copy_links,
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.copy_btn.pack(side=tk.RIGHT)

        text_wrap = tk.Frame(self.links_tab)
        text_wrap.pack(fill=tk.BOTH, expand=True)
        self.text_wrap = text_wrap

        self.links_text = tk.Text(
            text_wrap, wrap=tk.NONE, font=("Consolas", 10), relief=tk.FLAT, bd=6, undo=False
        )
        self.links_scroll_y = ttk.Scrollbar(
            text_wrap, orient=tk.VERTICAL, command=self.links_text.yview
        )
        self.links_scroll_x = ttk.Scrollbar(
            text_wrap, orient=tk.HORIZONTAL, command=self.links_text.xview
        )
        self.links_text.configure(
            yscrollcommand=self.links_scroll_y.set,
            xscrollcommand=self.links_scroll_x.set,
        )

        self.links_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        self.links_scroll_x.pack(side=tk.BOTTOM, fill=tk.X)
        self.links_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Tab 2: Activity Log
        self.log_tab = tk.Frame(self.notebook, padx=6, pady=6)
        self.notebook.add(self.log_tab, text=" Activity Log ")

        log_top = tk.Frame(self.log_tab)
        log_top.pack(fill=tk.X, pady=(0, 6))
        self.log_top = log_top

        self.log_hint_lbl = tk.Label(
            log_top,
            text="Live per-video transcript status",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.log_hint_lbl.pack(side=tk.LEFT)

        self.clear_log_btn = tk.Button(
            log_top,
            text="Clear Log",
            command=self._clear_log,
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.clear_log_btn.pack(side=tk.RIGHT)

        log_wrap = tk.Frame(self.log_tab)
        log_wrap.pack(fill=tk.BOTH, expand=True)
        self.log_wrap = log_wrap

        self.log_text = tk.Text(
            log_wrap,
            wrap=tk.WORD,
            font=("Consolas", 9),
            relief=tk.FLAT,
            bd=6,
            state=tk.DISABLED,
        )
        self.log_scroll_y = ttk.Scrollbar(
            log_wrap, orient=tk.VERTICAL, command=self.log_text.yview
        )
        self.log_text.configure(yscrollcommand=self.log_scroll_y.set)
        self.log_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Tab 3: Single Videos / Local Files
        self.single_tab = tk.Frame(self.notebook, padx=6, pady=6)
        self.notebook.add(self.single_tab, text=" Single / Local ")

        single_top = tk.Frame(self.single_tab)
        single_top.pack(fill=tk.X, pady=(0, 6))
        self.single_top = single_top

        self.single_hint_lbl = tk.Label(
            single_top,
            text="Paste single YouTube URL(s) (1 per line) or load local video/subtitle files:",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.single_hint_lbl.pack(side=tk.LEFT)

        self.single_clear_btn = tk.Button(
            single_top,
            text="Clear",
            command=lambda: self.single_urls_text.delete("1.0", tk.END),
            relief=tk.FLAT,
            padx=8,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.single_clear_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self.single_paste_btn = tk.Button(
            single_top,
            text="Paste",
            command=self._paste_single_urls,
            relief=tk.FLAT,
            padx=8,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.single_paste_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self.load_failed_btn = tk.Button(
            single_top,
            text="Load Failed URLs",
            command=self._load_failed_urls,
            relief=tk.FLAT,
            padx=8,
            pady=3,
            cursor="hand2",
            font=("Segoe UI", 9),
        )
        self.load_failed_btn.pack(side=tk.RIGHT)

        single_wrap = tk.Frame(self.single_tab)
        single_wrap.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.single_wrap = single_wrap

        self.single_urls_text = tk.Text(
            single_wrap, wrap=tk.NONE, font=("Consolas", 9), relief=tk.FLAT, bd=6, height=6
        )
        self.single_scroll_y = ttk.Scrollbar(
            single_wrap, orient=tk.VERTICAL, command=self.single_urls_text.yview
        )
        self.single_urls_text.configure(yscrollcommand=self.single_scroll_y.set)
        self.single_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        self.single_urls_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        single_actions = tk.Frame(self.single_tab)
        single_actions.pack(fill=tk.X)
        self.single_actions = single_actions

        self.single_extract_btn = tk.Button(
            single_actions,
            text="Extract Single URL(s) Transcript",
            command=self._on_extract_single_urls,
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        self.single_extract_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.local_file_btn = tk.Button(
            single_actions,
            text="Load Local Video / Sub File(s) (.mp4, .mkv, .srt, .vtt)",
            command=self._on_load_local_files,
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )
        self.local_file_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))

        # Progress + Status Bar
        self.progress = ttk.Progressbar(self.main_frame, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X, pady=(0, 6))

        self.status_bar = tk.Frame(self.main_frame, padx=10, pady=6)
        self.status_bar.pack(fill=tk.X)

        self.status_lbl = tk.Label(
            self.status_bar, textvariable=self.status_var, font=("Segoe UI", 9), anchor="w"
        )
        self.status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.cancel_btn = tk.Button(
            self.status_bar,
            text="Cancel",
            command=self._on_cancel,
            relief=tk.FLAT,
            padx=8,
            pady=2,
            cursor="hand2",
            font=("Segoe UI", 8, "bold"),
        )
        self.cancel_btn.pack(side=tk.RIGHT)
        self.cancel_btn.pack_forget()

        self._toggle_proxy_state()

    def _apply_theme(self) -> None:
        t = THEMES[self.theme_name]
        self.root.configure(bg=t["bg"])
        self.main_frame.configure(bg=t["bg"])
        self.header_frame.configure(bg=t["bg"])
        self.btn_row.configure(bg=t["bg"])

        self.title_lbl.configure(bg=t["bg"], fg=t["fg"])
        self.subtitle_lbl.configure(bg=t["bg"], fg=t["muted"])
        self.theme_btn.configure(
            bg=t["surface"],
            fg=t["fg"],
            activebackground=t["surface_alt"],
            activeforeground=t["fg"],
            text="Light Mode" if self.theme_name == "dark" else "Dark Mode",
        )
        has_p2n_cookies = (
            self.cookies_var.get() == "cookies.txt..."
            and has_youtube_auth_cookies(self.cookies_file_var.get())
        )
        self.signin_btn.configure(
            bg=t["success"] if has_p2n_cookies else t["warning"],
            fg="#18181b",
            activebackground=t["accent_hover"],
            activeforeground="#ffffff",
            text="YT Cookies Ready" if has_p2n_cookies else "Sign In YouTube",
        )

        self.ytdlp_banner.configure(bg=t["warning"])
        self.ytdlp_warn_lbl.configure(bg=t["warning"], fg="#18181b")
        self.install_ytdlp_btn.configure(
            bg="#18181b", fg="#ffffff", activebackground="#27272a", activeforeground="#ffffff"
        )

        for frame in (
            self.input_card,
            self.url_row,
            self.options_row,
            self.proxy_col,
            self.lang_col,
            self.workers_col,
            self.cookies_col,
            self.out_dir_row,
            self.toggles_row,
            self.output_card,
            self.links_tab,
            self.out_top,
            self.text_wrap,
            self.log_tab,
            self.log_top,
            self.log_wrap,
            self.single_tab,
            self.single_top,
            self.single_wrap,
            self.single_actions,
            self.status_bar,
        ):
            frame.configure(bg=t["surface"])

        for bordered in (self.input_card, self.output_card, self.status_bar):
            bordered.configure(highlightthickness=1, highlightbackground=t["border"])

        for lbl in (
            self.url_lbl,
            self.lang_lbl,
            self.workers_lbl,
            self.cookies_lbl,
            self.out_dir_lbl,
            self.count_lbl,
            self.log_hint_lbl,
            self.single_hint_lbl,
        ):
            lbl.configure(bg=t["surface"], fg=t["fg"])

        self.status_lbl.configure(bg=t["surface"], fg=t["muted"])

        for chk in (
            self.proxy_chk,
            self.sep_chk,
            self.merged_chk,
            self.para_chk,
            self.inc_url_chk,
        ):
            chk.configure(
                bg=t["surface"],
                fg=t["fg"],
                selectcolor=t["input_bg"],
                activebackground=t["surface"],
                activeforeground=t["fg"],
            )

        for entry in (self.url_entry, self.proxy_entry, self.output_entry):
            entry.configure(
                bg=t["input_bg"],
                fg=t["fg"],
                insertbackground=t["fg"],
                disabledbackground=t["surface_alt"],
                disabledforeground=t["muted"],
            )

        self.links_text.configure(bg=t["input_bg"], fg=t["fg"], insertbackground=t["fg"])
        self.log_text.configure(bg=t["input_bg"], fg=t["fg"], insertbackground=t["fg"])
        self.single_urls_text.configure(bg=t["input_bg"], fg=t["fg"], insertbackground=t["fg"])
        self.log_text.tag_configure("ok", foreground=t["success"])
        self.log_text.tag_configure("skip", foreground=t["accent"])
        self.log_text.tag_configure("warn", foreground=t["warning"])
        self.log_text.tag_configure("err", foreground=t["error"])
        self.log_text.tag_configure("info", foreground=t["muted"])

        for btn in (self.extract_btn, self.merge_btn, self.single_extract_btn, self.local_file_btn):
            btn.configure(
                bg=t["accent"],
                fg="#ffffff",
                activebackground=t["accent_hover"],
                activeforeground="#ffffff",
                disabledforeground="#d4d4d8",
            )

        for btn in (
            self.paste_url_btn,
            self.clear_url_btn,
            self.browse_btn,
            self.open_out_btn,
            self.copy_btn,
            self.save_btn,
            self.clear_log_btn,
            self.load_failed_btn,
            self.single_paste_btn,
            self.single_clear_btn,
        ):
            btn.configure(
                bg=t["surface_alt"],
                fg=t["fg"],
                activebackground=t["border"],
                activeforeground=t["fg"],
            )

        self.cancel_btn.configure(
            bg=t["error"], fg="#ffffff", activebackground="#b91c1c", activeforeground="#ffffff"
        )

        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "TCombobox",
            fieldbackground=t["input_bg"],
            background=t["surface_alt"],
            foreground=t["fg"],
            borderwidth=0,
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=t["surface"],
            background=t["accent"],
            borderwidth=0,
        )
        style.configure("TNotebook", background=t["surface"], borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=t["surface_alt"],
            foreground=t["muted"],
            padding=[12, 5],
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", t["accent"])],
            foreground=[("selected", "#ffffff")],
        )

    def _toggle_theme(self) -> None:
        self.theme_name = "light" if self.theme_name == "dark" else "dark"
        self._apply_theme()

    def _toggle_proxy_state(self) -> None:
        state = tk.NORMAL if self.proxy_enabled_var.get() else tk.DISABLED
        self.proxy_entry.configure(state=state)

    def _paste_url(self) -> None:
        try:
            text = self.root.clipboard_get().strip()
            if text:
                self.url_var.set(text)
                self._set_status("Pasted URL from clipboard.")
        except tk.TclError:
            self._set_status("Clipboard is empty.")

    def _browse_output_dir(self) -> None:
        chosen = filedialog.askdirectory(
            title="Select Output Folder",
            initialdir=self.output_dir_var.get().strip() or DEFAULT_OUTPUT_DIR,
        )
        if chosen:
            self.output_dir_var.set(chosen)

    def _refresh_ytdlp_banner(self) -> None:
        self.ytdlp_cmd = find_ytdlp_cmd()
        if self.ytdlp_cmd is None:
            self.ytdlp_banner.pack(fill=tk.X, pady=(0, 10), before=self.input_card)
        else:
            self.ytdlp_banner.pack_forget()

    def _set_busy(self, busy: bool, indeterminate: bool = False) -> None:
        self.is_busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for btn in (
            self.extract_btn,
            self.merge_btn,
            self.single_extract_btn,
            self.local_file_btn,
        ):
            btn.configure(state=state)
        if busy:
            self.cancel_event.clear()
            self.cancel_btn.pack(side=tk.RIGHT)
            if indeterminate:
                self.progress.configure(mode="indeterminate")
                self.progress.start(12)
            else:
                self.progress.stop()
                self.progress.configure(mode="determinate", value=0)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            self.cancel_btn.pack_forget()

    def _set_progress(self, value: float) -> None:
        self.root.after(0, lambda: self.progress.configure(value=value))

    def _set_status(self, msg: str) -> None:
        self.root.after(0, lambda: self.status_var.set(msg))

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _log(self, msg: str, tag: str = "info") -> None:
        def append() -> None:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, msg + "\n", tag)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.root.after(0, append)

    def _on_cancel(self) -> None:
        self.cancel_event.set()
        with self._proc_lock:
            for proc in list(self._active_procs):
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._set_status("Cancelling...")

    def _run_cancellable(self, cmd: list[str]) -> tuple[int, str, str]:
        """Run a subprocess with Popen so Cancel terminates it immediately."""
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        with self._proc_lock:
            self._active_procs.add(proc)
        try:
            stdout, stderr = proc.communicate()
            return proc.returncode, stdout or "", stderr or ""
        finally:
            with self._proc_lock:
                self._active_procs.discard(proc)

    def _format_ytdlp_error(self, stderr: str, fallback: str) -> str:
        err = stderr.strip() or fallback
        if "timed out" in err.lower() and not self.proxy_enabled_var.get():
            err += "\n\nHint: Connection timed out. Enable 'Use Local Proxy' and try again."
        return err[:600]

    def _on_cookie_selected(self, _event: tk.Event | None = None) -> None:
        if self.cookies_var.get() == "cookies.txt...":
            path = filedialog.askopenfilename(
                title="Select YouTube cookies.txt",
                filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")],
            )
            if path:
                self.cookies_file_var.set(path)
                self._set_status(f"Using cookies file: {Path(path).name}")
            else:
                self.cookies_var.set("None")
                self.cookies_file_var.set("")
        self._apply_theme()

    def _sign_in_youtube(self) -> None:
        """Open a dedicated Chromium window, capture authenticated YouTube cookies via CDP."""
        browser = find_chromium_browser()
        if not browser:
            messagebox.showerror(
                "Browser Not Found",
                "Could not find Microsoft Edge or Google Chrome.\n"
                "Please export cookies.txt manually and select it from Cookies dropdown.",
            )
            return
        if self.is_busy:
            return

        self._set_status("Opening browser for YouTube sign-in...")
        cdp_port = 19229
        start_url = (
            "https://www.youtube.com/"
            if P2N_PROFILE_DIR.exists()
            else "https://accounts.google.com/ServiceLogin?continue=https://www.youtube.com/"
        )
        cmd = [
            browser,
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={P2N_PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            start_url,
        ]
        if self.proxy_enabled_var.get() and self.proxy_var.get().strip():
            cmd.insert(3, f"--proxy-server={self.proxy_var.get().strip()}")

        def worker() -> None:
            try:
                proc = subprocess.Popen(cmd)
            except Exception as exc:
                self._set_status(f"Could not launch browser: {exc}")
                return

            self._set_status("Sign in on YouTube.com in the opened window (auto-saving cookies)...")
            saved_count = 0
            auth_names = {"SAPISID", "SID", "__Secure-3PSID", "LOGIN_INFO", "__Secure-1PSID"}
            deadline = time.time() + 300  # 5 minutes max

            while time.time() < deadline and proc.poll() is None:
                try:
                    cookies = cdp_get_all_cookies(cdp_port)
                    yt_auth = {
                        c.get("name")
                        for c in cookies
                        if "youtube.com" in c.get("domain", "")
                    }
                    if yt_auth & auth_names:
                        time.sleep(2.0)  # allow remaining .youtube.com cookies to finish landing
                        cookies = cdp_get_all_cookies(cdp_port)
                        saved_count = write_netscape_cookies(cookies, P2N_COOKIES_PATH)
                        if saved_count > 0:
                            break
                except Exception:
                    pass
                time.sleep(1.5)

            # One final read if user closed the window manually after login
            if saved_count == 0:
                try:
                    cookies = cdp_get_all_cookies(cdp_port)
                    saved_count = write_netscape_cookies(cookies, P2N_COOKIES_PATH)
                except Exception:
                    pass

            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

            if saved_count > 0:
                def apply_cookies() -> None:
                    self.cookies_var.set("cookies.txt...")
                    self.cookies_file_var.set(str(P2N_COOKIES_PATH))
                    self._apply_theme()
                    self._save_settings()
                    self._set_status(f"YouTube signed in! Saved {saved_count} cookies (429 bypass active).")
                    messagebox.showinfo(
                        "YouTube Sign-In Complete",
                        f"Captured {saved_count} YouTube cookies automatically.\n"
                        "Click 'Download Transcripts for NotebookLM' to resume!",
                    )
                self.root.after(0, apply_cookies)
            else:
                self._set_status("YouTube sign-in cancelled or no cookies captured.")

        threading.Thread(target=worker, daemon=True).start()

    def _common_ytdlp_args(self, include_cookies: bool = True) -> list[str]:
        args: list[str] = ["--ignore-errors", "--socket-timeout", "15"]
        if self.proxy_enabled_var.get():
            proxy = self.proxy_var.get().strip()
            if proxy:
                args.extend(["--proxy", proxy])
        if include_cookies:
            cookie_src = self.cookies_var.get()
            if cookie_src == "cookies.txt..." and self.cookies_file_var.get():
                args.extend(["--cookies", self.cookies_file_var.get()])
            elif cookie_src and cookie_src not in ("None", "cookies.txt..."):
                args.extend(["--cookies-from-browser", cookie_src])
        return args

    def _build_ydl_opts(self, client: str | None = None, use_cookies: bool = True) -> dict:
        opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "ignore_no_formats_error": True,
            "socket_timeout": 15,
        }
        if shutil.which("node"):
            opts["js_runtimes"] = {"node": {}}
        if self.proxy_enabled_var.get():
            proxy = self.proxy_var.get().strip()
            if proxy:
                opts["proxy"] = proxy
        if use_cookies:
            cookie_src = self.cookies_var.get()
            if cookie_src == "cookies.txt..." and self.cookies_file_var.get():
                opts["cookiefile"] = self.cookies_file_var.get()
            elif cookie_src and cookie_src not in ("None", "cookies.txt..."):
                opts["cookiesfrombrowser"] = (cookie_src,)
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        return opts

    def _fetch_transcript_inproc(
        self,
        vid_url: str,
        langs_list: list[str],
        merge_para: bool,
        out_title: list[str] | None = None,
    ) -> tuple[str | None, bool, bool, str | None]:
        """Try in-process yt_dlp + curl_cffi multi-format & multi-client fallback.

        Returns (cleaned_text_or_None, has_any_track, hit_429, last_error).
        """
        if _yt_dlp_mod is None:
            return None, False, False, None
        proxy_url = (
            self.proxy_var.get().strip() if self.proxy_enabled_var.get() else None
        ) or None
        cookie_header = (
            load_cookie_header(self.cookies_file_var.get())
            if self.cookies_var.get() == "cookies.txt..."
            else None
        )
        preferred_exts = ("srv1", "ttml", "vtt", "srt", "json3", "srv2", "srv3")
        has_any_track = False
        hit_429 = False
        last_error: str | None = None

        for client_idx, client in enumerate((None, "android_vr", "web", "ios")):
            if self.cancel_event.is_set():
                return None, has_any_track, hit_429, last_error
            info = None
            for use_cookies in (False, True):
                for retry in range(2):
                    try:
                        with _yt_dlp_mod.YoutubeDL(self._build_ydl_opts(client, use_cookies=use_cookies)) as ydl:
                            info = ydl.extract_info(vid_url, download=False)
                        last_error = None
                        break
                    except Exception as exc:
                        msg = str(exc)
                        if "cookie database" in msg.lower() and use_cookies:
                            break
                        if "429" in msg:
                            hit_429 = True
                        last_error = msg.splitlines()[-1][:140]
                        if retry == 0:
                            time.sleep(1.5)
                if info is not None:
                    break
                if use_cookies is False and self.cookies_var.get() == "None":
                    break

            if not info:
                continue
            if out_title is not None and info.get("title"):
                if not out_title:
                    out_title.append(info["title"])
                else:
                    out_title[0] = info["title"]
            subs = info.get("subtitles") or {}
            autos = info.get("automatic_captions") or {}

            ordered_tracks: list[tuple[str, str]] = []
            seen_urls: set[str] = set()
            for lang in langs_list or ["en"]:
                lang_l = lang.strip().lower()
                for src in (subs, autos):
                    matching_keys = [
                        k for k in src.keys()
                        if k.lower() == lang_l
                        or k.lower() == f"{lang_l}-orig"
                        or k.lower().startswith(f"{lang_l}-")
                    ]
                    matching_keys.sort(
                        key=lambda k: (0 if k.lower().endswith("-orig") else 1 if k.lower() == lang_l else 2)
                    )
                    for k in matching_keys:
                        tracks = src.get(k) or []
                        # Prefer native non-translated tracks (without &tlang=) and never overwrite first match
                        native_tracks = [t for t in tracks if t.get("url") and "tlang=" not in t["url"]]
                        fallback_tracks = [t for t in tracks if t.get("url") and "tlang=" in t["url"]]
                        by_ext: dict[str, str] = {}
                        for t in native_tracks + fallback_tracks:
                            ext_name = t.get("ext")
                            if ext_name and ext_name not in by_ext:
                                by_ext[ext_name] = t["url"]
                        for ext in preferred_exts:
                            u = by_ext.get(ext)
                            if u and u not in seen_urls:
                                seen_urls.add(u)
                                ordered_tracks.append((ext, u))

            if ordered_tracks:
                has_any_track = True

            for ext, u in ordered_tracks[:15]:
                if self.cancel_event.is_set():
                    return None, has_any_track, hit_429, last_error
                hdr_attempts = (cookie_header, None) if cookie_header else (None,)
                for hdr in hdr_attempts:
                    try:
                        status, body = fetch_caption_url(u, proxy_url, cookie_header=hdr)
                    except Exception as exc:
                        last_error = str(exc)[:140]
                        continue
                    if status == 200 and body.strip():
                        cleaned = parse_any_subtitle(body, ext, merge_paragraphs=merge_para)
                        if cleaned:
                            return cleaned, True, False, None
                    elif status == 429:
                        hit_429 = True
                        time.sleep(0.4)

            if hit_429 and client_idx == 0:
                time.sleep(1.8)

        return None, has_any_track, hit_429, last_error

    def _validate_inputs(self) -> str | None:
        self._refresh_ytdlp_banner()
        if self.ytdlp_cmd is None:
            messagebox.showerror(
                "yt-dlp Missing",
                "yt-dlp is not installed. Click 'Install yt-dlp' or run:\npip install -U yt-dlp",
            )
            return None
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Missing URL", "Please enter a YouTube playlist URL.")
            return None
        return url

    def _install_ytdlp(self) -> None:
        if self.is_busy:
            return
        self._set_busy(True, indeterminate=True)
        self._set_status("Installing yt-dlp via pip...")

        def worker() -> None:
            try:
                res = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
                    capture_output=True,
                    text=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if res.returncode == 0:
                    self.root.after(0, self._refresh_ytdlp_banner)
                    self._set_status("yt-dlp installed successfully!")
                else:
                    err = res.stderr.strip() or res.stdout.strip()
                    self._set_status("Failed to install yt-dlp.")
                    self.root.after(0, lambda: messagebox.showerror("Install Failed", err[:500]))
            except Exception as exc:
                self._set_status(f"Install error: {exc}")
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_extract_links(self) -> None:
        url = self._validate_inputs()
        if not url or self.is_busy:
            return
        assert self.ytdlp_cmd is not None
        cmd = [
            *self.ytdlp_cmd,
            "--flat-playlist",
            "--print",
            "%(id)s",
            *self._common_ytdlp_args(include_cookies=False),
            url,
        ]
        self.notebook.select(self.links_tab)
        self._set_busy(True, indeterminate=True)
        self._set_status("Fetching playlist links...")

        def worker() -> None:
            try:
                rc, stdout, stderr = self._run_cancellable(cmd)
                if self.cancel_event.is_set():
                    self._set_status("Cancelled.")
                    return
                if rc != 0 and not stdout.strip():
                    err = self._format_ytdlp_error(stderr, "Failed to fetch playlist.")
                    self._set_status("Error fetching playlist.")
                    self.root.after(0, lambda: messagebox.showerror("yt-dlp Error", err))
                    return

                links: list[str] = []
                for line in stdout.splitlines():
                    vid = line.strip()
                    if not vid or vid == "NA":
                        continue
                    if vid.startswith(("http://", "https://")):
                        links.append(vid)
                    else:
                        links.append(f"https://www.youtube.com/watch?v={vid}")

                def update_ui() -> None:
                    self.links_text.delete("1.0", tk.END)
                    self.links_text.insert("1.0", "\n".join(links))
                    self.count_var.set(f"Links: {len(links)} videos")
                    self._set_status(f"Done! Extracted {len(links)} video links.")

                self.root.after(0, update_ui)
            except Exception as exc:
                self._set_status(f"Error: {exc}")
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_merge_transcripts(self) -> None:
        url = self._validate_inputs()
        if not url or self.is_busy:
            return

        out_dir = self.output_dir_var.get().strip() or DEFAULT_OUTPUT_DIR
        os.makedirs(out_dir, exist_ok=True)

        assert self.ytdlp_cmd is not None
        ytdlp_cmd = list(self.ytdlp_cmd)
        common_args = self._common_ytdlp_args()
        meta_common_args = self._common_ytdlp_args(include_cookies=False)
        langs_raw = self.lang_var.get().strip() or "en"
        langs_list = [x.strip() for x in langs_raw.split(",") if x.strip()]
        merge_para = self.paragraph_mode_var.get()
        include_urls = self.include_urls_var.get()
        save_separate = self.separate_files_var.get()
        save_merged = self.merged_file_var.get() or not save_separate
        try:
            max_workers = max(1, min(8, int(self.workers_var.get())))
        except ValueError:
            max_workers = 4

        self._clear_log()
        self.notebook.select(self.log_tab)
        self._log("Fetching playlist metadata...", "info")
        self._set_busy(True, indeterminate=True)
        self._set_status("Fetching playlist metadata...")

        def worker() -> None:
            try:
                meta_cmd = [
                    *ytdlp_cmd,
                    "--flat-playlist",
                    "--dump-single-json",
                    *meta_common_args,
                    url,
                ]
                rc, stdout, stderr = self._run_cancellable(meta_cmd)
                if self.cancel_event.is_set():
                    self._set_status("Cancelled.")
                    return
                if rc != 0 or not stdout.strip():
                    err = self._format_ytdlp_error(stderr, "Could not load playlist metadata.")
                    self._set_status("Error loading playlist.")
                    self.root.after(0, lambda: messagebox.showerror("yt-dlp Error", err))
                    return

                data = json.loads(stdout)
                playlist_title = data.get("title") or "merged_playlist"
                entries = data.get("entries") or ([data] if data.get("id") else [])
                entries = [e for e in entries if e and e.get("id")]
                total = len(entries)
                if total == 0:
                    self._set_status("No videos found in playlist.")
                    return

                # Populate links box automatically from metadata
                all_links = [f"https://www.youtube.com/watch?v={e['id']}" for e in entries]
                self.root.after(
                    0,
                    lambda: (
                        self.links_text.delete("1.0", tk.END),
                        self.links_text.insert("1.0", "\n".join(all_links)),
                        self.count_var.set(f"Links: {total} videos"),
                    ),
                )

                self.root.after(
                    0, lambda: (self.progress.stop(), self.progress.configure(mode="determinate", value=0))
                )

                safe_playlist = sanitize_filename(playlist_title)
                target_dir = Path(out_dir) / safe_playlist if save_separate else Path(out_dir)
                target_dir.mkdir(parents=True, exist_ok=True)

                results: dict[int, tuple[str, str, str]] = {}
                completed = 0
                ok_subs = 0
                rate_limited_count = 0
                lock = threading.Lock()

                with tempfile.TemporaryDirectory(prefix="p2n_") as tmp_dir:
                    tmp_path = Path(tmp_dir)

                    def process_video(idx: int, entry: dict) -> tuple[int, str, str, str, bool, bool]:
                        if self.cancel_event.is_set():
                            return idx, "", "", "", False, False
                        vid_id = entry["id"]
                        title = entry.get("title") or vid_id
                        vid_url = f"https://www.youtube.com/watch?v={vid_id}"

                        # Smart resume: skip already-downloaded valid transcripts
                        if save_separate:
                            existing_file = target_dir / f"{idx:03d} - {sanitize_filename(title)}.txt"
                            if existing_file.exists():
                                existing_txt = existing_file.read_text(encoding="utf-8", errors="replace")
                                if not any(
                                    marker in existing_txt
                                    for marker in (
                                        "[No transcript available]",
                                        "[Rate-limited by YouTube",
                                        "[Empty transcript]",
                                        "[Error:",
                                    )
                                ):
                                    parts = existing_txt.split("\n\n", 1)
                                    body_part = parts[1].strip() if len(parts) > 1 else existing_txt.strip()
                                    if body_part:
                                        self._log(f"[SKIP] {idx:03d} - {title[:55]} (already exists)", "skip")
                                        return idx, title, vid_url, body_part, True, False

                        cleaned: str | None = None
                        hit_429 = False
                        has_any_track = False
                        last_error: str | None = None

                        if _yt_dlp_mod is not None:
                            cleaned, has_any_track, hit_429, last_error = self._fetch_transcript_inproc(
                                vid_url, langs_list, merge_para
                            )
                        else:
                            sub_files: list[Path] = []
                            for lang in langs_list or ["en"]:
                                if self.cancel_event.is_set() or sub_files:
                                    break
                                lang_pattern = f"{lang},{lang}-orig,{lang}.*"
                                for attempt in range(3):
                                    if self.cancel_event.is_set():
                                        break
                                    sub_cmd = [
                                        *ytdlp_cmd,
                                        "--skip-download",
                                        "--write-subs",
                                        "--write-auto-subs",
                                        "--sub-langs",
                                        lang_pattern,
                                        "--sub-format",
                                        "srv1/ttml/vtt/srt/best",
                                        "-o",
                                        str(tmp_path / f"{idx:04d}_%(id)s.%(ext)s"),
                                        *common_args,
                                        vid_url,
                                    ]
                                    _, _, sub_err = self._run_cancellable(sub_cmd)
                                    sub_files = sorted(tmp_path.glob(f"{idx:04d}_{vid_id}*.*"))
                                    if sub_files:
                                        break
                                    if "429" in sub_err:
                                        hit_429 = True
                                        time.sleep(2.5 * (attempt + 1))
                                    elif "timed out" in sub_err.lower():
                                        time.sleep(2.0 * (attempt + 1))
                                    else:
                                        break

                            best_sub = pick_best_sub_file(sub_files, langs_list)
                            if best_sub and best_sub.exists():
                                has_any_track = True
                                raw = best_sub.read_text(encoding="utf-8", errors="replace")
                                cleaned = parse_any_subtitle(
                                    raw, best_sub.suffix, merge_paragraphs=merge_para
                                )

                        has_sub = False
                        if cleaned:
                            body = cleaned
                            has_sub = True
                            self._log(
                                f"[OK]   {idx:03d} - {title[:55]} ({len(cleaned.split()):,} words)",
                                "ok",
                            )
                        elif hit_429:
                            body = (
                                "[Rate-limited by YouTube (HTTP 429) — click 'Sign In YouTube (Fix 429)' "
                                "or switch VPN node and re-run]"
                            )
                            self._log(f"[429]  {idx:03d} - {title[:55]} (YouTube HTTP 429)", "err")
                        elif last_error:
                            body = f"[Error: {last_error}]"
                            self._log(f"[ERR]  {idx:03d} - {title[:55]} ({last_error[:60]})", "err")
                        elif has_any_track:
                            body = "[Empty transcript]"
                            self._log(f"[WARN] {idx:03d} - {title[:55]} (empty)", "warn")
                        else:
                            body = "[No transcript available]"
                            self._log(f"[NONE] {idx:03d} - {title[:55]} (no transcript)", "warn")

                        # Write individual file immediately so progress is preserved on Cancel
                        if save_separate and not self.cancel_event.is_set():
                            fname = f"{idx:03d} - {sanitize_filename(title)}.txt"
                            single_header = f"# {title}\n"
                            if include_urls:
                                single_header += f"URL: {vid_url}\n"
                            (target_dir / fname).write_text(
                                f"{single_header}\n{body}\n", encoding="utf-8"
                            )

                        return idx, title, vid_url, body, has_sub, (hit_429 and not has_sub)

                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = [
                            pool.submit(process_video, idx, entry)
                            for idx, entry in enumerate(entries, start=1)
                        ]
                        for fut in as_completed(futures):
                            if self.cancel_event.is_set():
                                self._set_status("Cancelled.")
                                return
                            idx, title, vid_url, body, has_sub, is_429 = fut.result()
                            with lock:
                                results[idx] = (title, vid_url, body)
                                completed += 1
                                if has_sub:
                                    ok_subs += 1
                                if is_429:
                                    rate_limited_count += 1
                                pct = (completed / total) * 100
                                self._set_progress(pct)
                                self._set_status(
                                    f"Processed {completed}/{total} videos ({ok_subs} transcripts found)..."
                                )

                    # Automatic cooldown & retry passes for any 429 / transient failures
                    for round_idx, cooldown in enumerate((4, 8, 12, 20, 30, 45)):
                        if self.cancel_event.is_set():
                            self._set_status("Cancelled.")
                            return
                        retry_markers = (
                            ("[Rate-limited by YouTube", "[Error:", "[No transcript available]")
                            if round_idx == 0
                            else ("[Rate-limited by YouTube", "[Error:")
                        )
                        retry_indices = [
                            i for i in range(1, total + 1)
                            if i in results
                            and any(m in results[i][2] for m in retry_markers)
                        ]
                        if not retry_indices:
                            break
                        self._log(
                            f"[RETRY] Cooling down {cooldown}s before auto-retrying {len(retry_indices)} video(s)...",
                            "info",
                        )
                        for sec in range(cooldown, 0, -1):
                            if self.cancel_event.is_set():
                                self._set_status("Cancelled.")
                                return
                            self._set_status(
                                f"Cooling down {sec}s before auto-retrying {len(retry_indices)} video(s)..."
                            )
                            time.sleep(1)

                        for idx in retry_indices:
                            if self.cancel_event.is_set():
                                self._set_status("Cancelled.")
                                return
                            self._set_status(
                                f"Auto-retrying video {idx}/{total}..."
                            )
                            _, title, vid_url, body, has_sub, is_429 = process_video(
                                idx, entries[idx - 1]
                            )
                            results[idx] = (title, vid_url, body)

                    ok_subs = sum(
                        1 for i in range(1, total + 1)
                        if i in results
                        and not any(
                            m in results[i][2]
                            for m in (
                                "[No transcript available]",
                                "[Rate-limited by YouTube",
                                "[Empty transcript]",
                                "[Error:",
                            )
                        )
                    )
                    rate_limited_count = sum(
                        1 for i in range(1, total + 1)
                        if i in results and "[Rate-limited by YouTube" in results[i][2]
                    )

                total_words = 0
                merged_sections: list[str] = []

                failed_urls: list[str] = []
                for i in range(1, total + 1):
                    if i not in results:
                        continue
                    title, vid_url, body = results[i]
                    total_words += len(body.split())
                    if any(
                        m in body
                        for m in (
                            "[No transcript available]",
                            "[Rate-limited by YouTube",
                            "[Empty transcript]",
                            "[Error:",
                        )
                    ):
                        failed_urls.append(vid_url)

                    if save_merged:
                        m_header = f"=== [{i}] {title} ==="
                        if include_urls:
                            m_header += f"\nURL: {vid_url}"
                        merged_sections.append(f"{m_header}\n{body}\n")

                self.last_failed_urls = failed_urls

                if save_merged and merged_sections:
                    (target_dir / "merged_playlist.txt").write_text(
                        "\n".join(merged_sections), encoding="utf-8"
                    )

                mode_note = f"{total} separate files" if save_separate else "merged_playlist.txt"
                if rate_limited_count > 0:
                    self._set_status(
                        f"Done with {rate_limited_count} HTTP 429 rate-limits! {ok_subs}/{total} OK — select Cookies or switch VPN and re-run."
                    )
                    self.root.after(
                        0,
                        lambda: messagebox.showwarning(
                            "YouTube Rate Limit (HTTP 429)",
                            f"{ok_subs}/{total} transcripts downloaded.\n"
                            f"{rate_limited_count} videos were blocked by YouTube (HTTP 429).\n\n"
                            "To fix this permanently:\n"
                            "1. Click 'Sign In YouTube (Fix 429)' at top-right once (auto-captures cookies), OR\n"
                            "2. Switch your VPN server/IP, and click Download again.\n"
                            "(Completed transcripts will be skipped automatically!)",
                        ),
                    )
                else:
                    self._set_status(
                        f"Done! {ok_subs}/{total} transcripts ({total_words:,} words) -> {mode_note}"
                    )
                self.root.after(0, lambda: open_folder(str(target_dir)))
            except Exception as exc:
                self._set_status(f"Error: {exc}")
                self.root.after(0, lambda: messagebox.showerror("Error", str(exc)))
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _copy_links(self) -> None:
        content = self.links_text.get("1.0", tk.END).strip()
        if not content:
            self._set_status("Nothing to copy.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self._set_status("Copied all links to clipboard.")

    def _save_links(self) -> None:
        content = self.links_text.get("1.0", tk.END).strip()
        if not content:
            self._set_status("Nothing to save.")
            return
        path = filedialog.asksaveasfilename(
            title="Save Links As",
            defaultextension=".txt",
            initialfile="playlist_links.txt",
            filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")],
        )
        if not path:
            return
        Path(path).write_text(content + "\n", encoding="utf-8")
        self._set_status(f"Saved links to {Path(path).name}.")

    def _paste_single_urls(self) -> None:
        try:
            text = self.root.clipboard_get().strip()
        except tk.TclError:
            self._set_status("Clipboard is empty.")
            return
        if not text:
            return
        existing = self.single_urls_text.get("1.0", tk.END).strip()
        if existing:
            self.single_urls_text.insert(tk.END, "\n" + text)
        else:
            self.single_urls_text.insert("1.0", text)
        self._set_status("Pasted URL(s) into Single / Local tab.")

    def _load_failed_urls(self) -> None:
        if not self.last_failed_urls:
            messagebox.showinfo(
                "No Failed URLs",
                "No failed or rate-limited URLs from the current session.",
            )
            return
        self.single_urls_text.delete("1.0", tk.END)
        self.single_urls_text.insert("1.0", "\n".join(self.last_failed_urls))
        self._set_status(f"Loaded {len(self.last_failed_urls)} failed URL(s).")

    def _on_extract_single_urls(self) -> None:
        if self.is_busy:
            return
        raw = self.single_urls_text.get("1.0", tk.END).strip()
        urls = [line.strip() for line in raw.splitlines() if line.strip()]
        if not urls:
            messagebox.showwarning(
                "No URLs", "Paste one or more YouTube video URLs (one per line)."
            )
            return
        self._refresh_ytdlp_banner()
        if _yt_dlp_mod is None and self.ytdlp_cmd is None:
            messagebox.showerror("yt-dlp Missing", "Please install yt-dlp first.")
            return

        out_dir = Path(self.output_dir_var.get().strip() or DEFAULT_OUTPUT_DIR) / "Single_Videos"
        out_dir.mkdir(parents=True, exist_ok=True)
        langs_raw = self.lang_var.get().strip() or "en"
        langs_list = [x.strip() for x in langs_raw.split(",") if x.strip()]
        merge_para = self.paragraph_mode_var.get()
        include_urls = self.include_urls_var.get()

        self._clear_log()
        self.notebook.select(self.log_tab)
        self._set_busy(True, indeterminate=False)
        self._set_status(f"Extracting {len(urls)} single video(s)...")

        def worker() -> None:
            total = len(urls)
            outcomes: dict[int, tuple[str, str, str | None, bool, str | None]] = {}
            try:
                def fetch_one(idx: int, vid_url: str) -> tuple[str, str | None, bool, str | None]:
                    title_box: list[str] = []
                    cleaned: str | None = None
                    hit_429 = False
                    last_err: str | None = None
                    if _yt_dlp_mod is not None:
                        cleaned, _, hit_429, last_err = self._fetch_transcript_inproc(
                            vid_url, langs_list, merge_para, out_title=title_box
                        )
                    title = title_box[0] if title_box else vid_url
                    if cleaned:
                        fname = f"{sanitize_filename(title)}.txt"
                        header = f"# {title}\n"
                        if include_urls:
                            header += f"URL: {vid_url}\n"
                        (out_dir / fname).write_text(f"{header}\n{cleaned}\n", encoding="utf-8")
                        self._log(
                            f"[OK]   {idx}/{total} - {title[:55]} ({len(cleaned.split()):,} words)",
                            "ok",
                        )
                    elif hit_429:
                        self._log(f"[429]  {idx}/{total} - {title[:55]} (YouTube HTTP 429)", "err")
                    elif last_err:
                        self._log(f"[ERR]  {idx}/{total} - {title[:55]} ({last_err[:60]})", "err")
                    else:
                        self._log(f"[NONE] {idx}/{total} - {title[:55]} (no transcript)", "warn")
                    return title, cleaned, hit_429, last_err

                for idx, vid_url in enumerate(urls, start=1):
                    if self.cancel_event.is_set():
                        self._set_status("Cancelled.")
                        return
                    self._set_status(f"Single video {idx}/{total}...")
                    title, cleaned, hit_429, last_err = fetch_one(idx, vid_url)
                    outcomes[idx] = (vid_url, title, cleaned, hit_429, last_err)
                    self._set_progress((idx / total) * 100)

                for cooldown in (4, 8, 12, 20):
                    if self.cancel_event.is_set():
                        self._set_status("Cancelled.")
                        return
                    rem = [
                        i for i, (_, _, cl, h429, lerr) in outcomes.items()
                        if not cl and (h429 or lerr)
                    ]
                    if not rem:
                        break
                    self._log(f"[RETRY] Cooling down {cooldown}s for {len(rem)} video(s)...", "info")
                    for sec in range(cooldown, 0, -1):
                        if self.cancel_event.is_set():
                            self._set_status("Cancelled.")
                            return
                        self._set_status(f"Cooling down {sec}s before retrying {len(rem)} video(s)...")
                        time.sleep(1)
                    for i in rem:
                        if self.cancel_event.is_set():
                            self._set_status("Cancelled.")
                            return
                        vurl = outcomes[i][0]
                        title, cleaned, hit_429, last_err = fetch_one(i, vurl)
                        outcomes[i] = (vurl, title, cleaned, hit_429, last_err)

                ok_count = sum(1 for (_, _, cl, _, _) in outcomes.values() if cl)
                self._set_status(f"Done! Extracted {ok_count}/{total} single video(s).")
                if ok_count > 0:
                    self.root.after(0, lambda: open_folder(str(out_dir)))
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_load_local_files(self) -> None:
        if self.is_busy:
            return
        paths = filedialog.askopenfilenames(
            title="Select Local Video or Subtitle Files",
            filetypes=[
                (
                    "Video & Subtitle Files",
                    "*.mp4 *.mkv *.webm *.mov *.avi *.srt *.vtt *.ttml *.json3",
                ),
                ("Subtitle Files", "*.srt *.vtt *.ttml *.json3"),
                ("Video Files", "*.mp4 *.mkv *.webm *.mov *.avi"),
                ("All Files", "*.*"),
            ],
        )
        if not paths:
            return

        out_dir = Path(self.output_dir_var.get().strip() or DEFAULT_OUTPUT_DIR) / "Single_Videos"
        out_dir.mkdir(parents=True, exist_ok=True)
        merge_para = self.paragraph_mode_var.get()
        sub_exts = {".srt", ".vtt", ".ttml", ".json3", ".srv1", ".srv2", ".srv3"}

        self._clear_log()
        self.notebook.select(self.log_tab)
        self._set_busy(True, indeterminate=False)
        self._set_status(f"Processing {len(paths)} local file(s)...")

        def worker() -> None:
            ok_count = 0
            total = len(paths)
            ffmpeg_bin = shutil.which("ffmpeg")
            try:
                with tempfile.TemporaryDirectory(prefix="p2n_local_") as tmp_dir:
                    for idx, raw_path in enumerate(paths, start=1):
                        if self.cancel_event.is_set():
                            self._set_status("Cancelled.")
                            return
                        src = Path(raw_path)
                        title = src.stem
                        self._set_status(f"Local file {idx}/{total}: {src.name}...")

                        cleaned = ""
                        if src.suffix.lower() in sub_exts:
                            raw_txt = src.read_text(encoding="utf-8", errors="replace")
                            cleaned = parse_any_subtitle(
                                raw_txt, src.suffix, merge_paragraphs=merge_para
                            )
                        else:
                            if not ffmpeg_bin:
                                self._log(
                                    f"[ERR]  {src.name} — ffmpeg not found to extract embedded subtitles",
                                    "err",
                                )
                                self._set_progress((idx / total) * 100)
                                continue
                            tmp_srt = Path(tmp_dir) / f"{idx:04d}.srt"
                            res = subprocess.run(
                                [
                                    ffmpeg_bin,
                                    "-y",
                                    "-i",
                                    str(src),
                                    "-map",
                                    "0:s:0",
                                    str(tmp_srt),
                                ],
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                            )
                            if res.returncode == 0 and tmp_srt.exists():
                                raw_txt = tmp_srt.read_text(encoding="utf-8", errors="replace")
                                cleaned = clean_subtitle_text(
                                    raw_txt, merge_paragraphs=merge_para
                                )
                            else:
                                self._log(
                                    f"[NONE] {src.name} — no embedded subtitle track in video file",
                                    "warn",
                                )
                                self._set_progress((idx / total) * 100)
                                continue

                        if cleaned:
                            ok_count += 1
                            out_file = out_dir / f"{sanitize_filename(title)}.txt"
                            out_file.write_text(
                                f"# {title}\n\n{cleaned}\n", encoding="utf-8"
                            )
                            self._log(
                                f"[OK]   {src.name} -> {out_file.name} ({len(cleaned.split()):,} words)",
                                "ok",
                            )
                        else:
                            self._log(f"[WARN] {src.name} — empty subtitle", "warn")

                        self._set_progress((idx / total) * 100)

                self._set_status(f"Done! Extracted {ok_count}/{total} local file(s).")
                if ok_count > 0:
                    self.root.after(0, lambda: open_folder(str(out_dir)))
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    root = tk.Tk()
    Playlist2NotebookApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
