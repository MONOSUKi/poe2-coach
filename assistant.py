"""PoE2 voice assistant: hold a key, ask a question out loud, and Claude answers about your screen.

Flow
  F7 down  -> screenshot of the game + microphone starts
  F7 up    -> Whisper transcribes the Thai speech locally
           -> captures/inbox/<id>.json is written (question + screenshot path)
  claude_driver.py runs `claude -p` on it (or, in manual mode, a Claude Code session running
  wait_for_capture.py picks it up) and the answer lands in captures/replies/<id>.txt
  This app shows that reply in a small overlay and reads it aloud (edge-tts, Thai voice).

Other keys: F9 = screenshot only (no question), F10 = show/hide overlay, F11 = sync gear via PoB.
A setup/status window (dashboard.py) opens in Edge app mode.
Settings live in config.json next to this file.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import tkinter as tk
import winsound
from datetime import datetime
from pathlib import Path

import keyboard
import mss
import numpy as np
import sounddevice as sd
from PIL import Image

BASE = Path(__file__).resolve().parent
CAPTURES = BASE / "captures"
INBOX = CAPTURES / "inbox"
DONE = CAPTURES / "done"
REPLIES = CAPTURES / "replies"
SHOTS = CAPTURES / "shots"
HEARTBEAT = CAPTURES / "watcher.heartbeat"
CHARACTERS = BASE / "characters"
VERSION = (BASE / "version.txt").read_text(encoding="utf-8").strip() if (BASE / "version.txt").exists() else "dev"


def ensure_character_index() -> None:
    """characters/README.md is the player's own file; make it from the template only when missing."""
    CHARACTERS.mkdir(exist_ok=True)
    index = CHARACTERS / "README.md"
    template = BASE / "prompts" / "characters-readme.md"
    if not index.exists() and template.exists():
        index.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")

DEFAULTS = {
    "talk_key": "f7",                   # not F8: that is the game's own screenshot key
    "snap_key": "f9",
    "overlay_key": "f10",
    "monitor": 0,                       # 0 = the screen the game is on; 1, 2... = that screen
    "max_image_width": 1920,
    "whisper_model": "auto",            # auto = medium on a strong PC, small on a weak one; or tiny/base/small/medium
    "whisper_device": "auto",           # auto = graphics card if it works, else CPU
    "whisper_compute_type": "auto",
    "tts_enabled": True,
    "tts_voice": "th-TH-NiwatNeural",
    "tts_rate": "+0%",
    "overlay_x": 20,
    "overlay_y": 180,
    "overlay_width": 520,
    "overlay_alpha": 0.88,
    "font": "Leelawadee UI",
    "font_size": 13,
    "keep_shots_days": 3,
    "client_log": "",                   # path to the game's Client.txt ("" = search common Steam folders)
    "my_characters": [],                # names of your own characters; level-ups of other names (party members) are ignored
    "tap_seconds": 0.5,                # talk key held shorter than this = screenshot only, no speech
    "event_alerts": True,               # tell Claude about level-ups, town visits and new acts
    "town_alert_minutes": 15,           # at most one town alert per this many minutes
    "clipboard_items": True,            # item text copied with Ctrl+C in game is sent to Claude
    "overlay_hide_seconds": 15,         # hide the overlay this long after a reply (0 = never)
    "delete_after_reply_seconds": 60,   # -1 = never delete answered screenshots
    "delete_unanswered_minutes": 30,    # -1 = never delete unanswered screenshots
    "pob_sync": True,                   # sync gear/passives through Path of Building when the app starts
    "pob_sync_key": "f11",              # press to sync again (opens PoB for ~15 s, so do it in town)
    "pob_auto_sync": True,              # sync by itself on entering a town or hideout after a level-up / a while
    "pob_auto_sync_minutes": 10,        # ...or when the last sync is older than this
    "pob_exe": "",                      # "" = the default PoB (PoE2) install folder
    "claude_mode": "auto",              # auto = the app runs Claude Code itself; manual = type "เริ่ม" in a session
    "answer_model": "claude-sonnet-5-5",  # answers while playing
    "advisor_model": "opus",
    "use_advisor": True,                # False = Sonnet answers everything (saves Claude usage)            # sub-agent for build-level decisions (Opus)
    "claude_path": "",                  # "" = find the claude CLI automatically
    "dashboard": True,                  # open the setup/status window on start
    "active_character": "",             # the character being played now (picked in the setup window)
    "characters": {},                   # name -> {"cls", "notes", "league"} remembered per character
    "keep_claude_days": 14,
    # where new versions are announced; "" = don't check
    "update_url": "https://github.com/MONOSUKi/poe2-coach/releases/latest/download/latest.json",             # delete the app's Claude conversations unused this long (-1 = keep)
}

# Words Whisper should expect, so game terms come out spelled right.
# These are the words the Thai game client actually shows on screen.
WHISPER_PROMPT = (
    "คำถามเกี่ยวกับเกม Path of Exile 2 ภาษาไทย เช่น หมวก เสื้อเกราะ ถุงมือ รองเท้า เข็มขัด "
    "สร้อย แหวน โล่ หอก ขวดยา ของขลัง หินเสริม หินสกิล ช่องหิน ช่องล็อก ปลดล็อก "
    "เกลียวพายุ ฟันเรียกพายุ แทงด้วยหอก ขว้างหอก ยกโล่ Twister Whirling Slash "
    "ค่าเกราะ หลบหลีก โล่พลังงาน ต้านทานไฟ น้ำแข็ง สายฟ้า พลังชีวิต มานา ม็อด ดาเมจ "
    "แรร์ ยูนีค เมจิก Ascendancy passive tree เลเวล ใส่อันนี้ดีกว่าไหม ควรเลือกอันไหน"
)

# ---------- game log: current level and zone ----------
# The game writes Client.txt. We only read three kinds of line (level-ups, loading screens
# that name the zone, area generation) and never look at chat.
_TS = r"^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) "
LEVELUP_RE = re.compile(_TS + r".*\] : (.+) \((\w+)\) ขึ้นเลเวล (\d+) แล้ว")  # ts, name, class, level
ZONE_RE = re.compile(_TS + r".*\[LOADING SCREEN\] \((.+?)\) Duration")
PARTY_RE = re.compile(r".*\] : (.+) เข้าสู่ด่าน\s*$")  # another player entered your area (party member)
AREA_RE = re.compile(_TS + r'.*Generating level (\d+) area "(\w+)"')
_LOG_TAIL_BYTES = 4 * 1024 * 1024


def _default_log_paths() -> list[str]:
    tails = [
        r"\SteamLibrary\steamapps\common\Path of Exile 2\logs\Client.txt",
        r"\Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
        r"\Program Files (x86)\Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
        r"\Program Files\Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
        r"\Program Files (x86)\Grinding Gear Games\Path of Exile 2\logs\Client.txt",
    ]
    return [f"{d}:{t}" for d in "DCEFGH" for t in tails]


def find_client_log(configured: str = "") -> str | None:
    return next((p for p in [configured, *_default_log_paths()] if p and os.path.isfile(p)), None)


def read_game_state(configured: str = "", names: list | None = None) -> dict:
    """Latest character level, class and zone from Client.txt ({} if the log isn't found).
    The log also records level-ups of party members, so `names` limits it to the user's own characters."""
    path = find_client_log(configured)
    if not path:
        return {}
    for tail in (_LOG_TAIL_BYTES, None):  # widen to the whole file if the tail has no level-up
        try:
            with open(path, "rb") as fh:
                if tail is not None:
                    fh.seek(max(0, os.path.getsize(path) - tail))
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return {}
        state: dict = {}
        for line in reversed(text.splitlines()):
            if "level" not in state:
                m = LEVELUP_RE.match(line)
                if m and (not names or m.group(2) in names):
                    state.update(level=int(m.group(4)), cls=m.group(3), level_seen=m.group(1),
                                 name=m.group(2))
            if "zone" not in state:
                m = ZONE_RE.match(line)
                if m:
                    state.update(zone=m.group(2), zone_seen=m.group(1))
            if "area_code" not in state:
                m = AREA_RE.match(line)
                if m:
                    state.update(area_level=int(m.group(2)), area_code=m.group(3))
            if {"level", "zone", "area_code"} <= state.keys():
                break
        if "level" in state or tail is None:
            return state
    return {}


def list_characters(configured: str = "", limit_bytes: int = 30_000_000) -> list[dict]:
    """Characters seen levelling up in Client.txt, newest first: [{name, cls, level, seen}].
    Party members' level-ups are in the log too, so the player picks their own in the setup window."""
    path = find_client_log(configured)
    if not path:
        return []
    chars: dict[str, dict] = {}
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - limit_bytes))
            for raw in fh:
                if "] : ".encode() not in raw:
                    continue
                m = LEVELUP_RE.match(raw.decode("utf-8", "replace").rstrip("\r\n"))
                if m:
                    chars[m.group(2)] = {"name": m.group(2), "cls": m.group(3),
                                         "level": int(m.group(4)), "seen": m.group(1)}
    except OSError:
        return []
    return sorted(chars.values(), key=lambda c: c["seen"], reverse=True)


def party_names(configured: str = "", limit_bytes: int = 30_000_000) -> set[str]:
    """Names of other players who have entered the player's area (party members) according to Client.txt."""
    path = find_client_log(configured)
    names: set[str] = set()
    if not path:
        return names
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - limit_bytes))
            for raw in fh:
                if "เข้าสู่ด่าน".encode() in raw:
                    m = PARTY_RE.match(raw.decode("utf-8", "replace").rstrip("\r\n"))
                    if m:
                        names.add(m.group(1))
    except OSError:
        pass
    return names


def notes_file_for(name: str, cfg: dict) -> str:
    """characters/<file> holding this character's notes (remembered in config, else made from the name)."""
    known = (cfg.get("characters") or {}).get(name, {}).get("notes")
    if known:
        return known
    safe = re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "character"
    return f"{safe}.md"


def claude_state() -> str:
    """'on' = Claude is waiting for captures, 'busy' = answering one, 'off' = not listening."""
    try:
        age = time.time() - HEARTBEAT.stat().st_mtime
        busy = HEARTBEAT.read_text(encoding="utf-8").startswith("busy")
    except OSError:
        return "off"
    if busy:
        return "busy" if age < 180 else "off"  # an answer never takes 3 minutes
    return "on" if age < 6 else "off"


def looks_like_item(text: str) -> bool:
    """Item text copied from the game with Ctrl+C is split into sections by '--------' lines."""
    return 2 <= text.count("--------") and len(text) < 8000


SAMPLE_RATE = 16000
# Voices that read Thai with English game terms mixed in. (th-TH-PremwadeeNeural, the female Thai voice,
# refuses most sentences on the free service and any English word, so it is not offered.)
THAI_VOICES = ["th-TH-NiwatNeural", "en-US-EmmaMultilingualNeural", "en-US-AvaMultilingualNeural"]


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    path = BASE / "config.json"
    if path.exists():
        try:
            cfg.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:  # keep running on a broken config
            print(f"[config] อ่าน config.json ไม่ได้ ใช้ค่าเริ่มต้นแทน: {exc}")
    return cfg


def new_id() -> str:
    now = datetime.now()
    return now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond // 1000:03d}"


GAME_TITLE = "Path of Exile 2"


def game_rect() -> dict | None:
    """The game window's client area in screen pixels, or None when the game isn't running/minimized."""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, GAME_TITLE)
    if not hwnd or user32.IsIconic(hwnd):
        return None
    r = ctypes.wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    p = ctypes.wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(p))
    if r.right < 200 or r.bottom < 200:
        return None
    return {"left": p.x, "top": p.y, "width": r.right, "height": r.bottom}


def screen_of(rect: dict | None, monitors: list[dict]) -> dict:
    """The monitor holding the centre of `rect` (the main screen when rect is None)."""
    if rect:
        cx, cy = rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2
        for mon in monitors[1:]:
            if mon["left"] <= cx < mon["left"] + mon["width"] and mon["top"] <= cy < mon["top"] + mon["height"]:
                return mon
    return monitors[1]


def take_screenshot(monitor: int, max_width: int) -> Path:
    with getattr(mss, "MSS", mss.mss)() as sct:
        monitors = sct.monitors
        if 0 < monitor < len(monitors):
            area = monitors[monitor]                 # the player picked a screen
        else:
            # the game window itself (windowed or fullscreen), on whichever screen it is
            game = game_rect()
            mon = screen_of(game, monitors)
            if game:   # clip to its screen, in case part of the window hangs off it
                x0, y0 = max(game["left"], mon["left"]), max(game["top"], mon["top"])
                x1 = min(game["left"] + game["width"], mon["left"] + mon["width"])
                y1 = min(game["top"] + game["height"], mon["top"] + mon["height"])
                area = {"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0}
            else:
                area = mon
        raw = sct.grab(area)
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    if img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)), Image.LANCZOS)
    path = SHOTS / f"{new_id()}.png"
    img.save(path)
    return path


def clean_for_speech(text: str) -> str:
    text = re.sub(r"[*_#`>|~]", " ", text)
    text = text.replace("→", " ").replace("•", " ")
    return re.sub(r"\s+", " ", text).strip()


def play_mp3(path: Path, stop: threading.Event) -> None:
    """Play an mp3 with Windows MCI; returns early when `stop` is set."""
    winmm = ctypes.windll.winmm

    def mci(cmd: str) -> str:
        buf = ctypes.create_unicode_buffer(128)
        winmm.mciSendStringW(cmd, buf, 127, None)
        return buf.value

    alias = "poe2tts"
    mci(f'open "{path}" type mpegvideo alias {alias}')
    mci(f"play {alias}")
    time.sleep(0.2)
    while not stop.is_set() and mci(f"status {alias} mode") == "playing":
        time.sleep(0.1)
    mci(f"stop {alias}")
    mci(f"close {alias}")


def make_click_through(root: tk.Tk) -> None:
    """Let mouse clicks pass through the overlay to the game, and keep it out of Alt+Tab."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetParent(root.winfo_id())
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
    WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x08000000
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(
        hwnd, GWL_EXSTYLE,
        style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
    )


def beep(freq: int) -> None:
    threading.Thread(target=winsound.Beep, args=(freq, 90), daemon=True).start()


class App:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.ui_q: queue.Queue = queue.Queue()
        self.tts_q: queue.Queue = queue.Queue()
        self.stop_speech = threading.Event()
        self.model_ready = threading.Event()
        self.model = None
        self.model_failed = False
        self.model_lock = threading.Lock()
        self.rec_lock = threading.Lock()
        self.recording = False
        self.snap_down = False
        self.toggle_down = False
        self.last_sweep = 0.0
        self.hide_at: float | None = None
        self.clip_seq = ctypes.windll.user32.GetClipboardSequenceNumber()  # ignore what was copied before start
        self.last_item_text = ""
        self.last_item_at = 0.0
        self.current_act: str | None = None
        self.pending_area: tuple[str, int] | None = None
        self.last_town_alert = 0.0
        self.last_warn_spoken = 0.0
        self.warn_until = 0.0
        self.frames: list[np.ndarray] = []
        self.stream: sd.InputStream | None = None
        self.pending_shot: Path | None = None
        self.last_sent = 0.0
        self.last_reply = 0.0
        self.visible = True
        self.pob_busy = threading.Lock()
        self.party: set[str] | None = None   # other players seen entering the area (loaded on first need)
        self.pob_last: dict = {}
        self.last_sync_ok = 0.0
        self.changed_since_sync = True       # a level-up (new passive point, gem level) since the last sync
        self.auto_sync_after = 0.0          # no automatic sync before this time (after a failed one)
        self.last_question = ""
        self.last_reply_text = ""
        self.last_error = ""
        self.driver = None

    # ---------- helpers ----------
    def status(self, text: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {text}")
        self.ui_q.put(("status", text))

    def _write_capture(self, cid: str, fields: dict, expect_reply: bool = True) -> None:
        """Drop one capture into the inbox for Claude (atomic rename so it is never read half-written)."""
        data = {"id": cid, "time": datetime.now().isoformat(timespec="seconds"), **fields,
                "reply_file": str(REPLIES / f"{cid}.txt")}
        try:
            game = read_game_state(self.cfg["client_log"], self.cfg["my_characters"])
        except Exception as exc:  # never block a question because the log could not be read
            print(f"[log] {exc}")
            game = {}
        if game:
            data["game"] = game
        active = self.cfg.get("active_character")
        if active:
            info = (self.cfg.get("characters") or {}).get(active, {})
            data["active_character"] = {"name": active, "class": info.get("cls", ""),
                                        "notes_file": "characters/" + notes_file_for(active, self.cfg)}
        tmp = INBOX / f"{cid}.json.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(INBOX / f"{cid}.json")
        if expect_reply:
            self.last_sent = time.time()
            if claude_state() == "off":
                self.warn_not_listening()

    def warn_not_listening(self) -> None:
        """The question is kept in the inbox; Claude answers it once the loop is started again."""
        beep(330)
        threading.Timer(0.25, beep, args=(330,)).start()
        if self.cfg["claude_mode"] == "auto":
            shown = "⚠ Claude ยังไม่พร้อม คำถามถูกเก็บไว้แล้ว เปิดหน้าตั้งค่าดูว่าต้องทำอะไร"
            spoken = "Claude ยังไม่พร้อม เปิดหน้าตั้งค่าของแอปดูว่าต้องทำอะไรต่อ"
        else:
            shown = "⚠ Claude ไม่ได้รอฟัง คำถามถูกเก็บไว้แล้ว พิมพ์ \"เริ่ม\" ในแอป Claude"
            spoken = "Claude ไม่ได้รอฟังอยู่ พิมพ์คำว่า เริ่ม ในแอป Claude แล้วผมจะตอบคำถามที่ค้างไว้"
        self.ui_q.put(("warn", shown))
        if self.cfg["tts_enabled"] and time.time() - self.last_warn_spoken > 60:
            self.last_warn_spoken = time.time()
            self.tts_q.put(spoken)

    def send_item(self, text: str) -> None:
        first = [ln for ln in text.strip().splitlines() if ln and not ln.startswith(("ชนิด", "ความหายาก", "Item Class", "Rarity"))]
        self.last_question = "Ctrl+C: " + (first[0] if first else "ไอเทม")
        self._write_capture(new_id(), {"type": "item", "question": "", "image": None,
                                       "item_text": text.strip()})
        self.status("📋 ส่งไอเทมให้ Claude เช็กแล้ว")
        beep(1000)

    def send_event(self, event: str, detail: dict, label: str) -> None:
        # Events never block the "Claude is answering" indicator: Claude may choose to stay quiet.
        self._write_capture(new_id(), {"type": "event", "event": event, "detail": detail,
                                       "question": "", "image": None}, expect_reply=False)
        self.status(f"🔔 {label}")

    def send(self, shot: Path | None, question: str, seconds: float, note: str = "") -> None:
        if shot is None:
            self.status("❌ แคปหน้าจอไม่สำเร็จ เลยไม่ได้ส่ง")
            return
        self._write_capture(shot.stem, {
            "type": "question",
            "question": question,
            "image": str(shot),
            "audio_seconds": round(seconds, 1),
        })
        shown = f"“{question}”" if question else "(ส่งภาพอย่างเดียว)"
        self.last_question = question or "(ให้ดูหน้าจอ)"
        self.status(f"📨 ส่งให้ Claude แล้ว {shown}{note}")

    # ---------- hotkeys ----------
    def on_talk_down(self, _event) -> None:
        with self.rec_lock:
            if self.recording:
                return  # key auto-repeat while held
            self.recording = True
            self.frames = []
        self.stop_speech.set()
        try:
            self.pending_shot = take_screenshot(self.cfg["monitor"], self.cfg["max_image_width"])
        except Exception as exc:
            self.pending_shot = None
            print(f"[shot] {exc}")
        try:
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=self._audio_cb
            )
            self.stream.start()
        except Exception as exc:
            with self.rec_lock:
                self.recording = False
            self.status(f"❌ เปิดไมค์ไม่ได้: {exc}")
            return
        beep(880)
        self.status(f"🎙 กำลังฟัง... ปล่อย {self.cfg['talk_key'].upper()} เมื่อพูดจบ")

    def _audio_cb(self, indata, _frames, _time, _status) -> None:
        self.frames.append(indata.copy())

    def on_talk_up(self, _event) -> None:
        with self.rec_lock:
            if not self.recording:
                return
            self.recording = False
        stream, self.stream = self.stream, None
        if stream is not None:
            stream.stop()
            stream.close()
        beep(660)
        audio = np.concatenate(self.frames)[:, 0] if self.frames else np.zeros(0, np.float32)
        threading.Thread(target=self._finish, args=(audio, self.pending_shot), daemon=True).start()

    def on_snap(self, _event) -> None:
        if self.snap_down:
            return  # key auto-repeat while held: one screenshot per press
        self.snap_down = True
        self.stop_speech.set()
        try:
            shot = take_screenshot(self.cfg["monitor"], self.cfg["max_image_width"])
        except Exception as exc:
            print(f"[shot] {exc}")
            shot = None
        beep(1000)
        self.send(shot, "", 0.0)

    def on_snap_up(self, _event) -> None:
        self.snap_down = False

    def on_toggle(self, _event) -> None:
        if self.toggle_down:
            return
        self.toggle_down = True
        self.ui_q.put(("toggle", None))

    def on_toggle_up(self, _event) -> None:
        self.toggle_down = False

    # ---------- speech to text ----------
    def _speech_plan(self) -> list[tuple[str, str, str]]:
        """(model, device, compute type) to try in order. On "auto": the graphics card when its CUDA
        libraries work, else the CPU, with a smaller model on a PC with few cores or little memory."""
        name, device, ctype = (self.cfg["whisper_model"], self.cfg["whisper_device"],
                               self.cfg["whisper_compute_type"])
        cores = os.cpu_count() or 4
        mem_gb = 8.0
        try:
            class MS(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("ae", ctypes.c_ulonglong)]
            ms = MS(); ms.len = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            mem_gb = ms.total / 2**30
        except Exception:
            pass
        cpu_model = name if name != "auto" else ("medium" if cores >= 8 and mem_gb >= 12 else "small")
        plan = []
        def cuda_ready() -> bool:   # an NVIDIA card plus the CUDA libraries faster-whisper needs
            try:
                import ctranslate2
                if ctranslate2.get_cuda_device_count() < 1:
                    return False
                ctypes.WinDLL("cublas64_12.dll")
                return True
            except Exception:
                return False
        if device == "cuda" or (device == "auto" and cuda_ready()):
            plan.append((name if name != "auto" else "medium", "cuda",
                         ctype if ctype != "auto" else "float16"))
        if device in ("auto", "cpu"):
            plan.append((cpu_model, "cpu", ctype if ctype not in ("auto", "float16") else "int8"))
        return plan

    def _load_model(self) -> None:
        self.status("⏳ กำลังโหลดโมเดลแปลงเสียง ครั้งแรกต้องดาวน์โหลด อาจใช้เวลาหลายนาที")
        try:
            from faster_whisper import WhisperModel
            last = None
            for name, device, ctype in self._speech_plan():
                try:
                    model = WhisperModel(name, device=device, compute_type=ctype)
                    if device == "cuda":   # missing CUDA libraries only show up on the first run
                        list(model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="th")[0])
                    self.model, self.model_info = model, f"{name} บน{'การ์ดจอ' if device == 'cuda' else ' CPU'}"
                    print(f"[whisper] {name} on {device} ({ctype})")
                    break
                except Exception as exc:
                    print(f"[whisper] {name} on {device} failed: {exc}")
                    last = exc
            else:
                raise last or RuntimeError("no speech model")
        except Exception as exc:
            self.model_failed = True
            text = str(exc)
            if isinstance(exc, (ImportError, OSError)) and ("DLL" in text or "dll" in text):
                self.model_error = ("เครื่องนี้ขาด Microsoft Visual C++ Redistributable ติดตั้งจาก "
                                    "https://aka.ms/vs/17/release/vc_redist.x64.exe แล้วเปิดแอปใหม่")
            elif any(w in text.lower() for w in ("connection", "timed out", "resolve", "huggingface", "offline")):
                self.model_error = ("ดาวน์โหลดตัวแปลงเสียงไม่สำเร็จ (ประมาณ 1.5 GB ครั้งแรกครั้งเดียว) "
                                    "เช็กอินเทอร์เน็ตแล้วเปิดแอปใหม่")
            else:
                self.model_error = f"โหลดตัวแปลงเสียงไม่ได้: {text}"
            self.status("❌ " + self.model_error)
            return
        self.model_ready.set()
        self.status(f"✅ พร้อมแล้ว กด {self.cfg['talk_key'].upper()} ค้างไว้แล้วพูด")

    def _finish(self, audio: np.ndarray, shot: Path | None) -> None:
        seconds = len(audio) / SAMPLE_RATE
        question = ""
        note = ""
        if seconds < self.cfg["tap_seconds"]:
            pass  # a quick tap of the talk key means "just look at my screen"
        else:
            if self.model_failed or not self.model_ready.wait(timeout=600):
                note = " ⚠ โมเดลแปลงเสียงยังไม่พร้อม"
            else:
                self.status("📝 กำลังแปลงเสียงเป็นข้อความ...")
                try:
                    with self.model_lock:
                        segments, _info = self.model.transcribe(
                            audio, language="th", beam_size=5, vad_filter=True,
                            initial_prompt=WHISPER_PROMPT,
                        )
                        question = "".join(seg.text for seg in segments).strip()
                    if not question:
                        note = " ⚠ ฟังไม่ได้ข้อความ ลองพูดให้ดังและช้าลง"
                except Exception as exc:
                    print(f"[whisper] {exc}")
                    note = " ⚠ แปลงเสียงไม่สำเร็จ"
        self.send(shot, question, seconds, note)

    # ---------- replies + voice ----------
    def _watch_replies(self) -> None:
        seen = {p.name for p in REPLIES.glob("*.txt")}
        while True:
            for path in sorted(REPLIES.glob("*.txt")):
                if path.name in seen:
                    continue
                time.sleep(0.2)  # let the writer finish
                try:
                    text = path.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                seen.add(path.name)
                self._schedule_cleanup(path.stem)
                if not text:
                    continue
                self.last_reply = time.time()
                self.last_reply_text = text
                self.ui_q.put(("reply", text))
                if self.cfg["tts_enabled"]:
                    self.stop_speech.set()
                    self.tts_q.put(text)
            if time.time() - self.last_sweep > 60:
                self.last_sweep = time.time()
                self._sweep_stale()
            time.sleep(0.4)

    def _schedule_cleanup(self, cid: str) -> None:
        """Delete the screenshot of an answered capture shortly after the reply arrives."""
        delay = self.cfg["delete_after_reply_seconds"]
        if delay < 0:
            return

        def run() -> None:
            for path in (SHOTS / f"{cid}.png", DONE / f"{cid}.json"):
                try:
                    path.unlink()
                except OSError:
                    pass

        threading.Timer(delay, run).start()

    def _sweep_stale(self) -> None:
        """Delete screenshots that never got a reply (e.g. key-repeat spam) after a while."""
        minutes = self.cfg["delete_unanswered_minutes"]
        if minutes < 0:
            return
        cutoff = time.time() - minutes * 60
        for folder in (SHOTS, DONE):
            for path in folder.glob("*"):
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass

    def _synthesize(self, edge_tts, text: str, mp3: Path) -> None:
        """Try the configured voice, then the others (the service sometimes refuses one voice with
        NoAudioReceived)."""
        voices = [self.cfg["tts_voice"]] + [v for v in THAI_VOICES if v != self.cfg["tts_voice"]]
        last_exc: Exception | None = None
        for voice in voices:
            try:
                communicate = edge_tts.Communicate(text, voice, rate=self.cfg["tts_rate"])
                asyncio.run(communicate.save(str(mp3)))
                return
            except Exception as exc:
                print(f"[tts] {voice}: {type(exc).__name__}")
                last_exc = exc
        raise last_exc

    def _tts_worker(self) -> None:
        try:
            import edge_tts
        except ImportError:
            print("[tts] ไม่มี edge-tts ปิดเสียงพูด")
            return
        while True:
            text = self.tts_q.get()
            while not self.tts_q.empty():  # only speak the newest reply
                text = self.tts_q.get_nowait()
            self.stop_speech.clear()
            mp3 = Path(tempfile.gettempdir()) / f"poe2_tts_{int(time.time() * 1000)}.mp3"
            try:
                self._synthesize(edge_tts, clean_for_speech(text), mp3)
                if not self.stop_speech.is_set():
                    play_mp3(mp3, self.stop_speech)
            except Exception as exc:
                print(f"[tts] {exc}")
            finally:
                try:
                    mp3.unlink()
                except OSError:
                    pass

    # ---------- overlay ----------
    def _build_ui(self) -> tk.Tk:
        c = self.cfg
        root = tk.Tk()
        root.title("PoE2 Assistant")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", c["overlay_alpha"])
        root.configure(bg="#14110d")
        root.geometry(f"+{c['overlay_x']}+{c['overlay_y']}")
        wrap = c["overlay_width"] - 24
        font, size = c["font"], c["font_size"]

        self.watch_lbl = tk.Label(root, text="", fg="#8fa3b8", bg="#14110d",
                                  font=(font, size - 3), anchor="w", justify="left")
        self.watch_lbl.pack(fill="x", padx=12, pady=(8, 0))
        self.status_lbl = tk.Label(root, text="", fg="#c8b48a", bg="#14110d", font=(font, size - 2),
                                   anchor="w", justify="left", wraplength=wrap)
        self.status_lbl.pack(fill="x", padx=12)
        self.reply_lbl = tk.Label(
            root, fg="#f2e8d5", bg="#14110d", font=(font, size), anchor="w", justify="left",
            wraplength=wrap,
            text=(f"กด {c['talk_key'].upper()} ค้าง = พูดถาม  •  แตะ {c['talk_key'].upper()} = ส่งภาพ"
                  f"  •  Ctrl+C ที่ไอเทม = เช็กไอเทม  •  {c['overlay_key'].upper()} ซ่อน/แสดง"),
        )
        self.reply_lbl.pack(fill="x", padx=12, pady=(4, 10))

        root.update_idletasks()
        try:
            make_click_through(root)
        except Exception as exc:
            print(f"[overlay] {exc}")
        return root

    def _set_visible(self, show: bool) -> None:
        """Show/hide by fading (the window stays click-through and keeps its style)."""
        if show:
            self._place_overlay()
        self.visible = show
        self.root.attributes("-alpha", self.cfg["overlay_alpha"] if show else 0.0)

    def _place_overlay(self) -> None:
        """Keep the box at (overlay_x, overlay_y) from the corner of the game's screen, inside that screen."""
        try:
            with getattr(mss, "MSS", mss.mss)() as sct:
                mon = screen_of(game_rect(), sct.monitors)
            self.root.update_idletasks()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            x = mon["left"] + min(max(self.cfg["overlay_x"], 0), max(mon["width"] - w, 0))
            y = mon["top"] + min(max(self.cfg["overlay_y"], 0), max(mon["height"] - h, 0))
            if (x, y) != getattr(self, "_overlay_at", None):
                self.root.geometry(f"+{x}+{y}")
                self._overlay_at = (x, y)
        except Exception as exc:
            print(f"[overlay] {exc}")

    def _pump(self) -> None:
        try:
            while True:
                kind, value = self.ui_q.get_nowait()
                if kind == "status":
                    if time.time() > self.warn_until:  # keep a not-listening warning readable
                        self.status_lbl.config(text=value)
                elif kind == "warn":
                    self.status_lbl.config(text=value)
                    self.warn_until = time.time() + 8
                    self._set_visible(True)
                    hide_s = self.cfg["overlay_hide_seconds"]
                    self.hide_at = time.time() + max(hide_s, 8) if hide_s > 0 else None
                elif kind == "reply":
                    self.reply_lbl.config(text=value)
                    self.status_lbl.config(text=f"💬 ตอบเมื่อ {datetime.now():%H:%M:%S}")
                    self._set_visible(True)
                    hide_s = self.cfg["overlay_hide_seconds"]
                    self.hide_at = time.time() + hide_s if hide_s > 0 else None
                elif kind == "toggle":
                    self._set_visible(not self.visible)
                    self.hide_at = None
        except queue.Empty:
            pass

        if self.visible and self.hide_at is not None and time.time() > self.hide_at:
            self._set_visible(False)
            self.hide_at = None

        state = claude_state()
        if state == "on":
            watch = "🟢 Claude รอฟังอยู่"
        elif state == "busy":
            watch = "⏳ Claude กำลังตอบ..."
        else:
            watch = "⚪ Claude ไม่ได้รอฟัง (พิมพ์ \"เริ่ม\" ในแอป Claude)"
            if self.last_sent > self.last_reply:
                watch += " • มีคำถามค้างอยู่"
        self.watch_lbl.config(text=watch)
        self._check_clipboard()
        self.root.attributes("-topmost", True)
        self.root.after(150, self._pump)

    # ---------- Ctrl+C item check ----------
    def _check_clipboard(self) -> None:
        """Runs on the Tk thread. Sends item text the user copied in game with Ctrl+C.
        The app only reads the clipboard; it never presses keys in the game."""
        if not self.cfg["clipboard_items"]:
            return
        seq = ctypes.windll.user32.GetClipboardSequenceNumber()
        if seq == self.clip_seq:
            return
        self.clip_seq = seq
        try:
            text = self.root.clipboard_get()
        except tk.TclError:  # clipboard holds no text (e.g. an image)
            return
        if not looks_like_item(text):
            return
        if text == self.last_item_text and time.time() - self.last_item_at < 5:
            return  # the same item copied twice in a row
        self.last_item_text, self.last_item_at = text, time.time()
        self.stop_speech.set()
        self.send_item(text)

    # ---------- game log events ----------
    def _watch_log(self) -> None:
        """Follow Client.txt and tell Claude about level-ups, town visits and new acts."""
        path = find_client_log(self.cfg["client_log"])
        if not path:
            print("[log] ไม่เจอไฟล์ Client.txt ของเกม ปิดการแจ้งเตือนอัตโนมัติ")
            return
        start = read_game_state(path, self.cfg["my_characters"])
        act = (start.get("area_code") or "").split("_")[0]
        self.current_act = act if re.fullmatch(r"G\d+", act) else None
        try:
            pos = os.path.getsize(path)  # only lines written from now on
        except OSError:
            return
        buf = b""
        while True:
            time.sleep(1.0)
            try:
                size = os.path.getsize(path)
                if size < pos:  # the log was cleared or replaced
                    pos, buf = 0, b""
                if size == pos:
                    continue
                with open(path, "rb") as fh:
                    fh.seek(pos)
                    chunk = fh.read(size - pos)
                pos += len(chunk)
            except OSError:
                continue
            *lines, buf = (buf + chunk).split(b"\n")
            for raw in lines:
                try:
                    self._on_log_line(raw.decode("utf-8", errors="replace").rstrip("\r"))
                except Exception as exc:
                    print(f"[log] {exc}")

    def _on_log_line(self, line: str) -> None:
        m = LEVELUP_RE.match(line)
        if m:
            names = self.cfg["my_characters"]
            if names and m.group(2) not in names:
                if self.party is None:
                    self.party = party_names(self.cfg["client_log"])
                if m.group(2) in self.party:
                    return  # a party member levelled up, not the user's character
                # never seen entering the area as another player: a character the player just made
                print(f"[log] ตัวใหม่ของผู้เล่น: {m.group(2)}")
            level, cls = int(m.group(4)), m.group(3)
            self.changed_since_sync = True
            if names and m.group(2) != self.cfg.get("active_character"):
                # one of the player's own characters levelled up: they switched characters
                self.set_active_character(m.group(2), sync=False, cls=cls)
            self.send_event("level_up", {"level": level, "cls": cls, "who": m.group(2)},
                            f"ขึ้นเลเวล {level} แล้ว ให้ Claude ดูว่ามีอะไรต้องทำ")
            return
        m = PARTY_RE.match(line)
        if m:
            if self.party is None:
                self.party = party_names(self.cfg["client_log"])
            self.party.add(m.group(1))
            return
        m = AREA_RE.match(line)
        if m:
            self.pending_area = (m.group(3), int(m.group(2)))
            return
        m = ZONE_RE.match(line)
        if m and self.pending_area:
            code, area_level = self.pending_area
            self.pending_area = None
            zone = m.group(2)
            act = code.split("_")[0]
            safe = code.endswith("_town") or code.startswith("Hideout")  # no monsters: PoB may take the screen
            town_event = None
            if re.fullmatch(r"G\d+", act):   # campaign; hideouts and maps get no act/town alerts
                if self.current_act and act != self.current_act:
                    self.send_event("new_act", {"zone": zone, "area_code": code, "area_level": area_level,
                                                "previous_act": self.current_act},
                                    f"เข้า Act ใหม่ ({zone})")
                elif code.endswith("_town") and \
                        time.time() - self.last_town_alert > self.cfg["town_alert_minutes"] * 60:
                    self.last_town_alert = time.time()
                    town_event = ("town", {"zone": zone, "area_code": code}, f"เข้าเมือง {zone}")
                self.current_act = act
            if safe and self._auto_sync_due():
                # sync first, so Claude's town advice sees the gear and passives as they are now
                threading.Thread(target=self._auto_sync, args=(town_event,), daemon=True).start()
            elif town_event:
                self.send_event(*town_event)

    # ---------- Path of Building sync ----------
    def _gem_data(self) -> None:
        """data/gems.md: gem tiers and level requirements from PoB, so Claude looks them up."""
        try:
            import gem_data
            gem_data.build(self.cfg["pob_exe"])
        except Exception as exc:
            print(f"[gems] {exc}")

    def _auto_sync_due(self) -> bool:
        c = self.cfg
        if not (c["pob_sync"] and c["pob_auto_sync"]) or self.pob_busy.locked():
            return False
        now = time.time()
        if now < self.auto_sync_after:
            return False
        return self.changed_since_sync or now - self.last_sync_ok > c["pob_auto_sync_minutes"] * 60

    def _auto_sync(self, town_event: tuple | None) -> None:
        """Entered a town or hideout: wait for the loading screen, then sync while the player is safe."""
        time.sleep(4)
        for _ in range(40):       # wait while the player is talking or has the game in the background
            if self._game_in_front() and not self.recording:
                break
            time.sleep(0.5)
        else:
            if town_event:
                self.send_event(*town_event)
            return
        if self.cfg["tts_enabled"]:
            self.tts_q.put("ซิงค์ของนะ จอจะกระพริบแป๊บนึง")
        ok = self.pob_sync("auto")
        if not ok:
            self.auto_sync_after = time.time() + 30 * 60   # don't retry on every town visit
        if town_event:
            self.send_event(*town_event)

    def _game_in_front(self) -> bool:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value.strip() == "Path of Exile 2"

    def _pob_manual_fallback(self) -> bool:
        """When driving PoB fails but the player imported and saved the build in PoB by hand (e.g. after a
        PoB update moved the buttons), use that file."""
        try:
            import pob_sync
            build, summary = pob_sync.build_file(), pob_sync.SUMMARY
            if not build.exists() or (summary.exists() and build.stat().st_mtime <= summary.stat().st_mtime):
                return False
            data = pob_sync.parse_build(build)
            active = self.cfg.get("active_character", "")
            if active and data["import"].get("lastCharacterHash") != pob_sync.name_hash(active):
                return False
            data["character"] = active
            pob_sync.write_summary(data)
            info = data["info"]
            self.pob_last = {"summary": f"{info.get('ascendClassName', '')} เลเวล {info.get('level', '?')}, "
                                        f"ของ {len(data['gear'])} ชิ้น (จากไฟล์ที่บันทึกเองใน PoB)"}
            self.status("✅ ใช้ข้อมูลที่คุณบันทึกเองใน PoB แทน: " + self.pob_last["summary"])
            return True
        except Exception as exc:
            print(f"[PoB] manual fallback: {exc}")
            return False

    def pob_sync(self, reason: str) -> bool:
        """Run in a thread: drive PoB to re-import the character, then report in the overlay."""
        if not self.pob_busy.acquire(blocking=False):
            return False
        try:
            import pob_sync
            self.status("🔄 กำลังซิงค์ของผ่าน Path of Building (ประมาณ 15 วินาที PoB จะเด้งขึ้นมาแวบๆ ไม่กี่ครั้ง)")
            active = self.cfg.get("active_character", "")
            known = (self.cfg.get("characters") or {}).get(active, {})
            data = pob_sync.sync(self.cfg["pob_exe"], log=lambda m: print(f"[PoB] {m}"),
                                 character=active, league=known.get("league", ""))
            if data.get("account"):
                self.reconcile_account(data["account"])
            if active:   # remember the league PoB found this character in
                self.remember_character(active, league=data["import"].get("lastLeague", ""),
                                        cls=data["info"].get("ascendClassName") or data["info"].get("className", ""))
            info = data["info"]
            self.pob_last = {"summary": f"{info.get('ascendClassName', '')} เลเวล {info.get('level', '?')}, "
                                        f"ของ {len(data['gear'])} ชิ้น"}
            self.status(f"✅ ซิงค์ของแล้ว: {info.get('ascendClassName', '')} เลเวล {info.get('level', '?')}, "
                        f"ของ {len(data['gear'])} ชิ้น, พาสซีฟ {data['tree'].get('points', 0)} จุด")
            beep(880)
            self.last_sync_ok, self.changed_since_sync = time.time(), False
            self._gem_data()   # PoB may have updated itself for a new game patch
            return True
        except Exception as exc:
            msg = str(exc) if exc.__class__.__name__ == "SyncError" else f"ซิงค์ไม่สำเร็จ: {exc}"
            print(f"[PoB] {reason}: {msg}")
            if self._pob_manual_fallback():
                self.last_sync_ok, self.changed_since_sync = time.time(), False
                return True
            self.pob_last = {"error": msg}
            self.ui_q.put(("reply", f"⚠ ซิงค์ของไม่สำเร็จ\n{msg}"))
            if self.cfg["tts_enabled"]:
                self.tts_q.put(f"ซิงค์ของไม่สำเร็จ {msg}")
            return False
        finally:
            self.pob_busy.release()

    def reconcile_account(self, account: list[dict]) -> None:
        """The account list is the truth: own characters = these; data of ones deleted in game goes away."""
        import cleanup
        import dashboard
        owned = [c["name"] for c in account]
        if not owned:
            return
        self.cfg["my_characters"] = owned
        dashboard.save_config({"my_characters": owned})
        gone = [n for n in (self.cfg.get("characters") or {}) if n not in owned]
        for name in gone:
            res = cleanup.delete_character(name, self.cfg, dashboard.save_config)
            print(f"[account] {name} ไม่มีในบัญชีแล้ว ลบข้อมูล: {res}")
            self.status(f"🗑 ตัว {name} ถูกลบในเกมแล้ว เลยลบโน้ตกับบทสนทนาของตัวนี้ด้วย (โน้ตอยู่ในถังขยะ)")
        if not self.cfg.get("active_character"):
            # the active one was deleted: carry on with the most recently played one
            recent = next((c["name"] for c in list_characters(self.cfg["client_log"]) if c["name"] in owned), owned[0])
            self.set_active_character(recent, sync=False)

    def remember_character(self, name: str, **fields) -> None:
        import dashboard
        chars = dict(self.cfg.get("characters") or {})
        entry = dict(chars.get(name, {}))
        entry.setdefault("notes", notes_file_for(name, self.cfg))
        entry.update({k: v for k, v in fields.items() if v})
        chars[name] = entry
        self.cfg["characters"] = chars
        dashboard.save_config({"characters": chars})

    def set_active_character(self, name: str, sync: bool = True, cls: str = "") -> None:
        """Switch the character being played: notes file, PoB import and a fresh Claude session."""
        import dashboard
        name = name.strip()
        if not name:
            return
        found = next((c for c in list_characters(self.cfg["client_log"]) if c["name"] == name), {})
        if cls and not found.get("cls"):
            found = dict(found, cls=cls)
        self.cfg["active_character"] = name
        mine = list(self.cfg.get("my_characters") or [])
        if name not in mine:
            mine.append(name)
        self.cfg["my_characters"] = mine
        dashboard.save_config({"active_character": name, "my_characters": mine})
        self.remember_character(name, cls=found.get("cls", ""))
        notes = CHARACTERS / notes_file_for(name, self.cfg)
        if not notes.exists():
            text = (f"# {name} ({found.get('cls', '?')})\n\nสร้างเมื่อ {datetime.now():%Y-%m-%d} ตอนผู้เล่นเลือกตัวนี้ในแอป "
                    "Claude จะจดเป้าหมายบิว ของที่ใส่ และสิ่งที่ตกลงกันไว้ที่นี่\n")
            # a build plan written before the character existed goes to the first new character picked
            plan = CHARACTERS / "next-build.md"
            if plan.exists():
                text += "\n" + plan.read_text(encoding="utf-8")
                plan.unlink()
            notes.write_text(text, encoding="utf-8")
        if self.driver:
            self.driver.session_id = None   # don't mix the old character's conversation in
        self.status(f"🎮 เล่นตัว {name} แล้ว")
        if sync and self.cfg["pob_sync"]:
            threading.Thread(target=self.pob_sync, args=("switch",), daemon=True).start()

    def on_pob_key(self, _event) -> None:
        threading.Thread(target=self.pob_sync, args=("hotkey",), daemon=True).start()

    # ---------- main ----------
    def run(self) -> None:
        self.root = self._build_ui()
        threading.Thread(target=self._load_model, daemon=True).start()
        threading.Thread(target=self._watch_replies, daemon=True).start()
        threading.Thread(target=self._tts_worker, daemon=True).start()
        threading.Thread(target=self._gem_data, daemon=True).start()
        keyboard.on_press_key(self.cfg["talk_key"], self.on_talk_down)
        keyboard.on_release_key(self.cfg["talk_key"], self.on_talk_up)
        keyboard.on_press_key(self.cfg["snap_key"], self.on_snap)
        keyboard.on_release_key(self.cfg["snap_key"], self.on_snap_up)
        keyboard.on_press_key(self.cfg["overlay_key"], self.on_toggle)
        keyboard.on_release_key(self.cfg["overlay_key"], self.on_toggle_up)
        if self.cfg["event_alerts"]:
            threading.Thread(target=self._watch_log, daemon=True).start()
        if self.cfg["claude_mode"] == "auto":
            import claude_driver

            def on_err(msg: str) -> None:
                self.last_error = msg
                print(f"[claude] {msg}")

            def on_state(state: str) -> None:
                if state == "answered":
                    self.last_error = ""
            self.driver = claude_driver.Driver(self.cfg, on_error=on_err, on_state=on_state)
            self.driver.start()
        if self.cfg["dashboard"]:
            try:
                import dashboard
                self.dash = dashboard.Dashboard(self)
                url = self.dash.start()
                print(f"หน้าตั้งค่า: {url}")
            except Exception as exc:
                print(f"[dashboard] เปิดหน้าตั้งค่าไม่ได้: {exc}")
        if self.cfg["pob_sync_key"]:
            keyboard.on_press_key(self.cfg["pob_sync_key"], self.on_pob_key)
        if self.cfg["pob_sync"]:
            if self._game_in_front():
                self.status("เกมเปิดอยู่ เลยยังไม่ซิงค์ของ จะซิงค์เองตอนเข้าเมืองหรือ Hideout"
                            if self.cfg["pob_auto_sync"] else
                            f"เกมเปิดอยู่ เลยยังไม่ซิงค์ของ กด {self.cfg['pob_sync_key'].upper()} ตอนอยู่ในเมืองเพื่อซิงค์")
            else:
                threading.Timer(2.0, self.pob_sync, args=("startup",)).start()
        print("ปิดโปรแกรม: ปิดหน้าต่างดำนี้")
        self.root.after(150, self._pump)
        self.root.mainloop()


def cleanup_old_shots(days: float) -> None:
    cutoff = time.time() - days * 86400
    for folder in (SHOTS, DONE):
        for path in folder.glob("*"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    for folder in (INBOX, DONE, REPLIES, SHOTS):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    ensure_character_index()
    cleanup_old_shots(cfg["keep_shots_days"])
    try:
        import cleanup
        cleanup.prune_files(cfg["keep_shots_days"])
        gone = cleanup.prune_sessions(cfg["keep_claude_days"])
        if gone:
            print(f"ลบบทสนทนา Claude เก่า {gone} ไฟล์")
    except Exception as exc:
        print(f"[cleanup] {exc}")
    App(cfg).run()


if __name__ == "__main__":
    main()
