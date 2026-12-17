"""Answer captures by running the Claude Code CLI headless (`claude -p`).

This replaces typing "เริ่ม" in a Claude Code session: the app hands each capture in
captures/inbox to `claude -p` itself, using the player's own Claude Code login (Pro/Max).

- Answers run on a fast model (config "answer_model", default Sonnet 5.5).
- An `advisor` sub-agent on a stronger model (config "advisor_model", default Opus 5.5)
  is available for build-level decisions.
- One Claude session per app run (`--resume`), so it remembers the conversation.
- It keeps captures/watcher.heartbeat fresh, exactly like wait_for_capture.py, so the
  overlay shows "Claude is listening / answering".
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
INBOX = BASE / "captures" / "inbox"
DONE = BASE / "captures" / "done"
REPLIES = BASE / "captures" / "replies"
HEARTBEAT = BASE / "captures" / "watcher.heartbeat"
PROMPT_FILE = BASE / "prompts" / "answer.md"
SILENT = "[SILENT]"

ADVISOR_PROMPT = (
    "You are a senior Path of Exile 2 build advisor. The in-game coach asks you build-level "
    "questions for a player who is playing right now. Think it through, use the character notes in "
    "characters/ (Read/Glob/Grep) and the web when you need current build data, then answer in "
    "plain English with a clear recommendation, the reason, and the next 1-3 concrete steps. "
    "Be decisive; say what you would do."
)

NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW


def find_claude(configured: str = "") -> str | None:
    """Path to the Claude Code CLI, or None if it is not installed."""
    candidates = [configured, shutil.which("claude"),
                  str(Path.home() / ".local" / "bin" / "claude.exe"),
                  str(Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd")]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


class ClaudeError(Exception):
    """Raised with a Thai message that says what the player should do."""


class QuotaError(ClaudeError):
    """The Claude plan's usage limit is used up. `until` = when it resets (epoch seconds) or None."""

    def __init__(self, msg: str, until: float | None):
        super().__init__(msg)
        self.until = until


QUOTA_WORDS = ("usage limit", "limit reached", "hit your limit", "session limit", "weekly limit",
               "5-hour limit", "rate limit", "quota", "out of extra usage")


def parse_reset(text: str, now: datetime | None = None) -> float | None:
    """When the limit resets, from Claude Code's message. Knows "...limit reached|1734567890" and
    "... resets 3pm", "resets 10:30am (Asia/Bangkok)", "resets Dec 18, 9am"."""
    now = now or datetime.now()
    m = re.search(r"\|\s*(\d{10})\b", text)
    if m:
        return float(m.group(1))
    m = re.search(r"resets?\s+(?:at\s+)?(?:([A-Za-z]{3,9})\s+(\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
                  text, re.I)
    if not m:
        return None
    mon, day, hour, minute, ampm = m.groups()
    hour, minute = int(hour), int(minute or 0)
    if ampm:
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if mon and day:
        try:
            month = datetime.strptime(mon[:3].title(), "%b").month
            when = when.replace(month=month, day=int(day))
            if when < now - timedelta(days=1):
                when = when.replace(year=when.year + 1)
        except ValueError:
            pass
    elif when <= now:
        when += timedelta(days=1)
    return when.timestamp()


def quota_message(until: float | None) -> str:
    if not until:
        return ("ใช้ Claude ครบโควตาของแพ็กเกจแล้ว รอสักพักแล้วค่อยถามใหม่ "
                "ระหว่างนี้แอปยังเตือนเลเวลอัปและซิงค์ของได้ตามปกติ")
    when = datetime.fromtimestamp(until)
    day = "" if when.date() == datetime.now().date() else (
        "พรุ่งนี้ " if when.date() == (datetime.now() + timedelta(days=1)).date() else f"วันที่ {when.day} ")
    return f"ใช้ Claude ครบโควตาของแพ็กเกจแล้ว จะถามได้อีกตอน {day}{when:%H:%M} น."


def _explain(stderr: str, result: str) -> str:
    text = f"{stderr}\n{result}".lower()
    if any(k in text for k in QUOTA_WORDS):
        until = parse_reset(f"{stderr}\n{result}")
        raise QuotaError(quota_message(until), until)
    if any(k in text for k in ("login", "log in", "logged in", "authenticat", "api key", "/login", "oauth")):
        return "Claude Code ยังไม่ได้ล็อกอิน เปิดหน้าตั้งค่าแล้วกด ล็อกอิน Claude"
    if any(k in text for k in ("network", "connect", "timed out", "enotfound", "econn")):
        return "ต่อ Claude ไม่ได้ เช็กอินเทอร์เน็ตแล้วถามใหม่"
    return "Claude ตอบไม่สำเร็จ ลองถามใหม่อีกครั้ง ถ้ายังไม่ได้ เปิดหน้าตั้งค่าแล้วกด ทดสอบ Claude"


def run_claude(prompt: str, cfg: dict, session_id: str | None = None, timeout: float = 240,
               on_interim=None) -> dict:
    """Run `claude -p` once. Returns the final result (keys: result, session_id, ...).
    on_interim(text) is called with what the model says right before it asks the advisor."""
    exe = find_claude(cfg.get("claude_path", ""))
    if not exe:
        raise ClaudeError("ยังไม่ได้ติดตั้ง Claude Code เปิดหน้าตั้งค่าแล้วกด ติดตั้ง Claude Code")
    use_advisor = cfg.get("use_advisor", True)
    system = PROMPT_FILE.read_text(encoding="utf-8")
    tools = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Edit(characters/**)", "Write(characters/**)"]
    # --strict-mcp-config with no --mcp-config: none of the player's MCP servers or claude.ai connectors
    # (Google Drive, ...) are loaded. The coach doesn't need them, and their notices leaked into replies.
    args = [exe, "-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
            "--disable-slash-commands",
            "--model", cfg.get("answer_model", "claude-sonnet-5-5")]
    if use_advisor:
        agents = {"advisor": {
            "description": "Senior PoE2 build advisor on a stronger model. Use for build-level decisions "
                           "(build choice, passive/Ascendancy plans, skill to commit to, expensive gear). "
                           "Not for quick item checks.",
            "prompt": ADVISOR_PROMPT,
            "model": cfg.get("advisor_model", "opus"),
            "tools": ["Read", "Glob", "Grep", "WebSearch", "WebFetch"],
        }}
        args += ["--agents", json.dumps(agents, ensure_ascii=False)]
        tools.append("Agent")
    else:
        system += "\n\nThe advisor is off (the player turned it off to save usage). Answer build questions yourself."
    args += ["--append-system-prompt", system, "--allowedTools", *tools, "--permission-mode", "dontAsk"]
    if session_id:
        args += ["--resume", session_id]

    env = dict(os.environ, ENABLE_CLAUDEAI_MCP_SERVERS="false")
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(BASE), creationflags=NO_WINDOW, env=env)
    result: dict = {}
    err_chunks: list[bytes] = []
    told = [False]

    def read_out():
        for raw in proc.stdout:
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "result":
                result.update(ev)
            elif ev.get("type") == "assistant" and on_interim and not told[0] and not ev.get("parent_tool_use_id"):
                content = (ev.get("message") or {}).get("content") or []
                calls_advisor = any(c.get("type") == "tool_use" and c.get("name") in ("Agent", "Task")
                                    for c in content)
                if calls_advisor:
                    told[0] = True
                    said = " ".join(c.get("text", "") for c in content if c.get("type") == "text").strip()
                    try:
                        on_interim(said or "เรื่องนี้ขอเช็กกับที่ปรึกษาก่อนนะครับ ประมาณหนึ่งนาที")
                    except Exception as exc:
                        print(f"[claude] interim: {exc}")

    reader = threading.Thread(target=read_out, daemon=True)
    err_reader = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    reader.start()
    err_reader.start()
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise ClaudeError("Claude คิดนานเกินไป ลองถามใหม่ให้สั้นลง")
    reader.join(5)
    err_reader.join(5)
    err = b"".join(err_chunks).decode("utf-8", "replace").strip()
    if not result or result.get("is_error") or proc.returncode != 0:
        text = str(result.get("result", "")) if result else ""
        print(f"[claude] exit {proc.returncode}: {err[-600:]} {text[-600:]}")
        raise ClaudeError(_explain(err, text))
    return result


CHARACTERS = BASE / "characters"


_SYSTEM_NOISE = re.compile(r"mcp__|deferred tools?|no longer available in this session|system-reminder|"
                           r"tool definitions|ToolSearch", re.I)


def clean_reply(text: str) -> str:
    """Drop paragraphs that are Claude Code housekeeping notices rather than words for the player."""
    paras = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    kept = [p for p in paras if not _SYSTEM_NOISE.search(p)]
    return "\n\n".join(kept).strip()


def build_prompt(captures: list[dict], context: str = "") -> str:
    lines = ["[capture]" if len(captures) == 1 else f"[captures: {len(captures)} at once, give one combined answer]"]
    lines += [json.dumps({k: v for k, v in c.items() if k != "reply_file"}, ensure_ascii=False) for c in captures]
    if context:
        lines.append(context)
    lines.append("Answer as the in-game coach. Final message = only the words to speak, or [SILENT].")
    return "\n".join(lines)


class Driver:
    """Background thread: inbox -> claude -p -> reply file."""

    def __init__(self, cfg: dict, on_error=None, on_state=None):
        self.cfg = cfg
        self.on_error = on_error or (lambda msg: None)
        self.on_state = on_state or (lambda state: None)
        self.session_id: str | None = None
        self.blocked_until: float | None = None   # usage limit hit: don't call Claude until then
        self.blocked_msg = ""
        self.sent: dict[str, float] = {}         # character files already given to this session (path -> mtime)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        INBOX.mkdir(parents=True, exist_ok=True)
        DONE.mkdir(parents=True, exist_ok=True)
        REPLIES.mkdir(parents=True, exist_ok=True)
        self.thread.start()

    def _beat(self, busy: bool = False) -> None:
        try:
            HEARTBEAT.write_text(f"busy {time.time()}" if busy else str(time.time()), encoding="utf-8")
        except OSError:
            pass

    def _take(self) -> list[dict]:
        caps = []
        for path in sorted(INBOX.glob("*.json")):
            try:
                caps.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[claude] skip {path.name}: {exc}")
            try:
                path.replace(DONE / path.name)
            except OSError:
                pass
        return caps

    def _loop(self) -> None:
        last_beat = 0.0
        while not self.stop.is_set():
            if time.time() - last_beat >= 2:
                self._beat()
                last_beat = time.time()
            if not any(INBOX.glob("*.json")):
                time.sleep(0.4)
                continue
            time.sleep(0.6)               # let a burst of Ctrl+C items arrive together
            caps = self._take()
            if not caps:
                continue
            self._answer(caps)
            last_beat = 0.0

    def _context(self, caps: list[dict]) -> str:
        """The character's PoB gear and notes, put straight into the prompt whenever this Claude session
        hasn't seen the current version yet, so it never has to remember to read them (or asks the player
        to hover gear that PoB already has)."""
        if self.session_id is None:
            self.sent = {}
        active = (caps[-1].get("active_character") or {}) if isinstance(caps[-1].get("active_character"), dict) else {}
        name = active.get("name", "")
        files = []
        pob = CHARACTERS / "pob-sync.md"
        if pob.exists():
            head = pob.read_text(encoding="utf-8").splitlines()[2:3]
            if not name or (head and f"— {name} " in head[0]):
                files.append(pob)
        notes = Path(active.get("notes_file") or "")
        if notes.name and not notes.is_absolute():
            notes = BASE / notes
        if notes.name and notes.exists():
            files.append(notes)
        parts = []
        for f in files:
            mtime = f.stat().st_mtime
            if self.sent.get(str(f)) == mtime:
                continue
            self.sent[str(f)] = mtime
            parts.append(f"=== {f.relative_to(BASE).as_posix()} (current version, already read for you) ===\n"
                         + f.read_text(encoding="utf-8").strip())
        if parts:   # tiers, level requirements and Thai in-game names of the gems those files mention
            try:
                import gem_data
                rows = gem_data.lines_for("\n".join(f.read_text(encoding="utf-8") for f in files))
            except Exception:
                rows = []
            if rows:
                parts.append("=== data/gems.md, the lines for this character's gems (rules at the top of that "
                             "file: gem level N needs character level 1:1, 2:3, 3:6, 4:10, 5:14, 6:18, 7:22, 8:26, "
                             "9:31, 10:36, 11:41, 12:46, 13:52, 14:58, 15:64, 16:66, 17:72, 18:78, 19:84, 20:90) ===\n"
                             + "\n".join(rows))
        return "\n\n".join(parts)

    def quota_blocked(self) -> bool:
        if self.blocked_msg and (self.blocked_until or 0) <= time.time():
            self.blocked_until, self.blocked_msg = None, ""      # reset time passed: try again
        return bool(self.blocked_msg)

    def _answer(self, caps: list[dict]) -> None:
        if self.quota_blocked():
            if any(c.get("type") != "event" for c in caps):
                reply = Path(caps[-1].get("reply_file") or REPLIES / f"{caps[-1].get('id', time.time())}.txt")
                reply.write_text(self.blocked_msg, encoding="utf-8")
            return                                   # events are dropped quietly until the reset
        self._beat(busy=True)
        self.on_state("busy")
        # keep the heartbeat "busy" while Claude works (claude_state() treats 3 min as stale)
        working = threading.Event()

        def keep_busy():
            while not working.wait(20):
                self._beat(busy=True)
        threading.Thread(target=keep_busy, daemon=True).start()
        reply_file = Path(caps[-1].get("reply_file") or REPLIES / f"{caps[-1].get('id', time.time())}.txt")
        # spoken at once while the advisor thinks (its own file, so the final answer still shows after it)
        interim = lambda text: reply_file.with_name(reply_file.stem + "-wait.txt").write_text(text, encoding="utf-8")
        try:
            prompt = build_prompt(caps, self._context(caps))
            try:
                data = run_claude(prompt, self.cfg, self.session_id, on_interim=interim)
            except QuotaError:
                raise
            except ClaudeError:
                if not self.session_id:
                    raise
                self.session_id = None     # the old session may be gone; retry fresh once
                prompt = build_prompt(caps, self._context(caps))
                data = run_claude(prompt, self.cfg, None, on_interim=interim)
            self.session_id = data.get("session_id") or self.session_id
            try:
                import cleanup
                cleanup.record_session(self.session_id, self.cfg.get("active_character", ""))
            except Exception as exc:
                print(f"[claude] record session: {exc}")
            text = clean_reply(str(data.get("result", "")))
            if text and text != SILENT and not text.startswith(SILENT):
                reply_file.write_text(text, encoding="utf-8")
            needs_reply = any(c.get("type") != "event" for c in caps)
            if needs_reply and (not text or text.startswith(SILENT)):
                reply_file.write_text("ได้ยินแล้วครับ แต่ยังไม่มีอะไรต้องทำตอนนี้", encoding="utf-8")
            self.on_state("answered")
        except QuotaError as exc:
            # no reset time in the message: try again in 5 minutes
            self.blocked_until = exc.until or time.time() + 5 * 60
            self.blocked_msg = str(exc)
            if any(c.get("type") != "event" for c in caps):
                reply_file.write_text(str(exc), encoding="utf-8")
            self.on_error(str(exc))
        except ClaudeError as exc:
            if any(c.get("type") != "event" for c in caps):
                reply_file.write_text(f"⚠ {exc}", encoding="utf-8")
            self.on_error(str(exc))
        finally:
            working.set()
            self._beat()
            self.on_state("on")


def auth_status(cfg: dict) -> dict:
    """`claude auth status` (fast, no model call). {} if the CLI is missing or fails."""
    exe = find_claude(cfg.get("claude_path", ""))
    if not exe:
        return {}
    try:
        proc = subprocess.run([exe, "auth", "status", "--json"], capture_output=True, timeout=20,
                              creationflags=NO_WINDOW)
        return json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}


def check_login(cfg: dict) -> tuple[bool, str]:
    """Quick end-to-end test used by the setup page."""
    try:
        data = run_claude("ตอบคำเดียวว่า พร้อม", {**cfg}, None, timeout=120)
    except ClaudeError as exc:
        return False, str(exc)
    return True, str(data.get("result", "")).strip()[:200]


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    print(check_login({}))
