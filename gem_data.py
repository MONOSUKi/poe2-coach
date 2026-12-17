"""Write data/gems.md: every PoE2 skill and support gem with its tier and level requirements, taken from
the Path of Building (PoE2) install, so the in-game Claude looks facts up instead of guessing them.

Rebuilt when PoB's gem data is newer than the file (PoB updates itself with each game patch).

CLI: python gem_data.py   (rebuild now)
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pob_sync

BASE = Path(__file__).resolve().parent
OUT = BASE / "data" / "gems.md"
# Skill names as the Thai client shows them (from poe2db.tw/th). Support gems keep their English names there.
THAI_NAMES = BASE / "prompts" / "gem-names-th.json"


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _thai_names() -> dict[str, str]:
    try:
        return {_key(k): v for k, v in json.loads(THAI_NAMES.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError):
        return {}

_ENTRY = re.compile(r'^\t\["(Metadata/[^"]+)"\] = \{\n(.*?)^\t\},?$', re.M | re.S)
_SKILL = re.compile(r'^skills\["(\w+)"\] = \{\n(.*?)^\}', re.M | re.S)
_LEVEL = re.compile(r'^\t\t\[(\d+)\] = \{[^\n]*?levelRequirement = (\d+)', re.M)


def _field(body: str, name: str) -> str:
    m = re.search(rf'^\t\t{name} = (?:"([^"]*)"|([^,\n]*)),', body, re.M)
    return (m.group(1) if m.group(1) is not None else m.group(2)) if m else ""


def _level_tables(data: Path) -> dict[str, list[int]]:
    """grantedEffectId -> character level needed for gem level 1, 2, 3..."""
    tables = {}
    for lua in (data / "Skills").glob("*.lua"):
        text = lua.read_text(encoding="utf-8", errors="replace")
        for m in _SKILL.finditer(text):
            levels = sorted((int(a), int(b)) for a, b in _LEVEL.findall(m.group(2)))
            if levels:
                tables[m.group(1)] = [req for _, req in levels]
    return tables


def build(exe: str = "") -> Path | None:
    found = pob_sync.find_exe(exe)
    if not found:
        return None
    data = found.parent / "Data"
    gems_lua = data / "Gems.lua"
    if not gems_lua.is_file():
        return None
    newest = max(gems_lua.stat().st_mtime, THAI_NAMES.stat().st_mtime if THAI_NAMES.exists() else 0)
    if OUT.exists() and OUT.stat().st_mtime >= newest:
        return OUT
    tables = _level_tables(data)
    common = Counter(tuple(t) for t in tables.values() if len(t) >= 20).most_common(1)
    common = list(common[0][0])[:20] if common else []

    # one entry per name; a gem listed twice (e.g. as a variant of another gem with Tier 0) keeps its real tier
    entries: dict[str, str] = {}
    for _gid, body in _ENTRY.findall(gems_lua.read_text(encoding="utf-8", errors="replace")):
        name = _field(body, "name")
        if name and (name not in entries or _field(entries[name], "Tier") in ("", "0")):
            entries[name] = body
    thai = _thai_names()
    skills, supports = [], []
    for name, body in entries.items():
        kind, tier = _field(body, "gemType"), _field(body, "Tier")
        tags = _field(body, "tagString")
        req = tables.get(_field(body, "grantedEffectId"), [])
        if kind == "Support":
            first = req[0] if req else 0
            supports.append(f"{name} | tier {tier or '?'}" + (f" | ต้องเลเวลตัวละคร {first}" if first else ""))
        else:
            own = "" if not req or req[:len(common)] == common[:len(req)] else \
                " | เลเวลหิน→ตัวละคร " + ", ".join(f"{i + 1}:{max(r, 1)}" for i, r in enumerate(req[:20]))
            where = " | tier 0 (ไม่ได้ตัดจาก Uncut ทั่วไป: มากับอาวุธ ไอเทม Ascendancy หรือเป็นหินเริ่มต้น)" if tier in ("", "0") else f" | tier {tier}"
            th = thai.get(_key(name))
            skills.append(f"{name}{' (ในเกมไทย: ' + th + ')' if th else ''} | {kind}{' (' + tags + ')' if tags else ''}{where}{own}")

    table = ", ".join(f"{i + 1}:{max(r, 1)}" for i, r in enumerate(common))
    text = (
        "# หินสกิลและหินเสริมของ PoE2 (สร้างอัตโนมัติจากข้อมูลของ Path of Building อย่าแก้เอง)\n\n"
        "ใช้ไฟล์นี้ตอบเรื่องเลเวลกับ tier ของหิน ห้ามเดาจากความจำ\n\n"
        "## กฎ\n"
        "- tier ของหินสกิล = เลเวลขั้นต่ำของ Uncut Skill Gem ที่ใช้ตัดเป็นหินนั้นได้ "
        "(Uncut เลเวล N ตัดได้ทุกหินที่ tier ไม่เกิน N และหินที่ได้จะเป็นเลเวล N)\n"
        "- หินเสริม: tier = เลเวลขั้นต่ำของ Uncut Support Gem ที่ใช้ตัดได้\n"
        f"- เลเวลหิน → เลเวลตัวละครที่ต้องมีถึงจะใช้ได้ (หินส่วนใหญ่ใช้ตารางนี้): {table}\n"
        "- หินที่ใช้ตารางอื่นจะเขียนตารางของมันไว้ท้ายบรรทัด\n"
        "- เกมภาษาไทยแสดงชื่อหินสกิลเป็นภาษาไทย (ในวงเล็บ) ตอนพูดกับผู้เล่นให้ใช้ชื่อไทยนั้น "
        "ส่วนหินเสริมในเกมไทยยังเป็นชื่ออังกฤษ\n\n"
        "## หินสกิล (ชื่อ | ชนิด (แท็ก) | tier)\n" + "\n".join(sorted(skills)) +
        "\n\n## หินเสริม (ชื่อ | tier)\n" + "\n".join(sorted(supports)) + "\n")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    return OUT


def lines_for(text: str) -> list[str]:
    """The data/gems.md lines of every gem named in `text` (the character's notes and PoB gear)."""
    try:
        rows = OUT.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    found = []
    for row in rows:
        if " | " not in row:
            continue
        name = row.split(" | ")[0].split(" (ในเกมไทย")[0]
        if re.search(rf"(?<![\w']){re.escape(name)}(?![\w'])", text):
            found.append(row)
    return found


if __name__ == "__main__":
    print(build() or "ไม่เจอ Path of Building (PoE2)")
