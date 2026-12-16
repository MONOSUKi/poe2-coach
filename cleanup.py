"""Keep the app's data from piling up.

- delete_character(): removes everything kept about one character (notes file, PoB summary if it
  is that character's, its Claude conversations, its entries in config) — files go to the
  Recycle Bin, so a mistake can be undone there.
- Claude conversations made by the app are listed in captures/claude_sessions.json with the
  character they belong to; prune_sessions() deletes the ones older than N days.
- prune_files(): old replies/screenshots/captures.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import re
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
CHARACTERS = BASE / "characters"
CAPTURES = BASE / "captures"
SESSIONS = CAPTURES / "claude_sessions.json"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"


# ---------------- Recycle Bin ----------------
class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wt.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wt.LPCWSTR)]


def to_recycle_bin(path: Path) -> bool:
    """Move a file to the Recycle Bin (recoverable). Returns True when it is gone."""
    if not path.exists():
        return False
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = _SHFILEOPSTRUCTW(None, FO_DELETE, str(path.resolve()) + "\0", None,
                          FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return not path.exists()


# ---------------- Claude sessions made by the app ----------------
def _load_sessions() -> dict:
    try:
        return json.loads(SESSIONS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_sessions(data: dict) -> None:
    SESSIONS.parent.mkdir(parents=True, exist_ok=True)
    SESSIONS.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def record_session(session_id: str, character: str) -> None:
    if not session_id:
        return
    data = _load_sessions()
    entry = data.get(session_id) or {"character": character, "created": time.time()}
    entry["last_used"] = time.time()
    data[session_id] = entry
    _save_sessions(data)


def _session_files(session_id: str) -> list[Path]:
    """Claude Code keeps each conversation as <projects>/<folder>/<id>.jsonl (+ an <id>/ folder)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{8,}", session_id):
        return []
    found = list(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"))
    found += [p for p in CLAUDE_PROJECTS.glob(f"*/{session_id}") if p.is_dir()]
    return found


def _delete_session(session_id: str) -> int:
    n = 0
    for p in _session_files(session_id):
        try:
            if p.is_dir():
                for f in sorted(p.rglob("*"), reverse=True):
                    f.unlink() if f.is_file() else f.rmdir()
                p.rmdir()
            else:
                p.unlink()
            n += 1
        except OSError:
            pass
    return n


def prune_sessions(days: float) -> int:
    """Delete the app's own Claude conversations not used for `days` days. Only ids the app recorded."""
    if days < 0:
        return 0
    data = _load_sessions()
    cutoff = time.time() - days * 86400
    old = [sid for sid, e in data.items() if e.get("last_used", 0) < cutoff]
    removed = sum(_delete_session(sid) for sid in old)
    for sid in old:
        data.pop(sid, None)
    if old:
        _save_sessions(data)
    return removed


# ---------------- old capture files ----------------
def prune_files(days: float) -> int:
    if days < 0:
        return 0
    cutoff = time.time() - days * 86400
    n = 0
    for folder in ("shots", "done", "replies"):
        for p in (CAPTURES / folder).glob("*"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            except OSError:
                pass
    return n


# ---------------- one character ----------------
def character_data(name: str, cfg: dict) -> dict:
    """What would be removed for this character (shown to the player before deleting)."""
    from assistant import notes_file_for
    info = (cfg.get("characters") or {}).get(name, {})
    notes = CHARACTERS / (info.get("notes") or notes_file_for(name, cfg))
    files = [notes] if notes.exists() else []
    pob = CHARACTERS / "pob-sync.md"
    if pob.exists():
        lines = pob.read_text(encoding="utf-8").splitlines()
        if len(lines) > 2 and f"— {name} " in lines[2]:
            files.append(pob)
    sessions = [sid for sid, e in _load_sessions().items() if e.get("character") == name]
    return {"files": files, "sessions": sessions, "in_config": name in (cfg.get("characters") or {})
            or name in (cfg.get("my_characters") or [])}


def delete_character(name: str, cfg: dict, save_config) -> dict:
    """Remove everything kept about `name`. Files go to the Recycle Bin. Returns a summary."""
    what = character_data(name, cfg)
    moved = [p.name for p in what["files"] if to_recycle_bin(p)]
    sessions = 0
    data = _load_sessions()
    for sid in what["sessions"]:
        sessions += _delete_session(sid) > 0
        data.pop(sid, None)
    _save_sessions(data)

    # the character index: drop rows that point at the removed notes file
    readme = CHARACTERS / "README.md"
    if readme.exists() and moved:
        lines = readme.read_text(encoding="utf-8").splitlines()
        keep = [ln for ln in lines if not (ln.startswith("|") and any(f"`{m}`" in ln for m in moved))]
        if keep != lines:
            readme.write_text("\n".join(keep) + "\n", encoding="utf-8")

    chars = dict(cfg.get("characters") or {})
    chars.pop(name, None)
    mine = [n for n in (cfg.get("my_characters") or []) if n != name]
    hidden = list(cfg.get("hidden_characters") or [])
    if name not in hidden:
        hidden.append(name)          # the game log still has it; keep it out of the list
    changes = {"characters": chars, "my_characters": mine, "hidden_characters": hidden}
    if cfg.get("active_character") == name:
        changes["active_character"] = ""
    cfg.update(changes)
    save_config(changes)
    return {"files": moved, "sessions": sessions}
