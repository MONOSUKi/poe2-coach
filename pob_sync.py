"""Sync the character's gear, gems and passives through Path of Building (PoE2).

PoB is the official route: it signs in to the user's Path of Exile account itself.
This module only drives the real PoB window (opens it, clicks its two Import
buttons, presses Ctrl+S, closes it) and then reads the saved build file.
It never touches PoB's login tokens.

One-time setup (done by the user, the app explains it):
  in PoB: Import/Export Build -> Authorize -> pick the character ->
  "Passive Tree and Jewels" + "Items and Skills" -> Save as "PoE2 Assistant Sync".

CLI:
  python pob_sync.py            sync now, then write characters/pob-sync.md
  python pob_sync.py --parse    only re-read the saved build file
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
BUILD_NAME = "PoE2 Assistant Sync"
SUMMARY = BASE / "characters" / "pob-sync.md"
ACCOUNT = BASE / "characters" / "account.json"   # the account's PoE2 characters, as PoB last fetched them
API_RESPONSE = "poe_api_response.json"           # PoB writes each API reply here (in its program folder)

APPDATA = Path(os.environ.get("APPDATA", ""))
DEFAULT_EXE = APPDATA / "Path of Building Community (PoE2)" / "Path of Building-PoE2.exe"


def _documents() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf)  # CSIDL_PERSONAL
    return Path(buf.value or Path.home() / "Documents")


POB_USER = _documents() / "Path of Building (PoE2)"


class SyncError(Exception):
    """Raised with a Thai message that tells the user what to do next."""


# ----------------------------------------------------------------------------
# Finding PoB and the build file
# ----------------------------------------------------------------------------

def find_exe(configured: str = "") -> Path | None:
    for p in (configured, str(DEFAULT_EXE)):
        if p and Path(p).is_file():
            return Path(p)
    return None


def builds_dir() -> Path:
    """PoB's build folder (Settings.xml may override the default)."""
    settings = POB_USER / "Settings.xml"
    try:
        root = ET.parse(settings).getroot()
        for node in root.iter():
            path = node.attrib.get("buildPath")
            if path:
                return Path(path)
    except (OSError, ET.ParseError):
        pass
    return POB_USER / "Builds"


def build_file() -> Path:
    return builds_dir() / f"{BUILD_NAME}.xml"


# ----------------------------------------------------------------------------
# Reading the build file
# ----------------------------------------------------------------------------

SLOT_TH = {
    "Weapon 1": "อาวุธมือหลัก", "Weapon 2": "มือรอง", "Weapon 1 Swap": "อาวุธสลับ (มือหลัก)",
    "Weapon 2 Swap": "อาวุธสลับ (มือรอง)", "Helmet": "หมวก", "Body Armour": "เสื้อ",
    "Gloves": "ถุงมือ", "Boots": "รองเท้า", "Amulet": "สร้อย", "Ring 1": "แหวน 1",
    "Ring 2": "แหวน 2", "Ring 3": "แหวน 3", "Belt": "เข็มขัด", "Flask 1": "ขวดเลือด",
    "Flask 2": "ขวดมานา", "Charm 1": "ชาร์ม 1", "Charm 2": "ชาร์ม 2", "Charm 3": "ชาร์ม 3",
}
SKIP_LINES = re.compile(r"^(Unique ID|LevelReq|Implicits|Item Level|Has Alt Variant|Selected Variant|Prefix|Suffix|Catalyst|Radius|League)\b")
STATS = [
    ("Life", "เลือด"), ("EnergyShield", "ES"), ("Mana", "มานา"), ("Spirit", "Spirit"),
    ("SpiritUnreserved", "Spirit เหลือ"), ("Evasion", "Evasion"), ("Armour", "Armour"),
    ("Str", "Str"), ("Dex", "Dex"), ("Int", "Int"), ("ReqStr", "Str ที่ต้องใช้"),
    ("ReqDex", "Dex ที่ต้องใช้"), ("ReqInt", "Int ที่ต้องใช้"),
    ("LifeRegenRecovery", "ฟื้นเลือด/วิ"), ("ManaRegenRecovery", "ฟื้นมานา/วิ"),
    ("FireResist", "ต้านไฟ*"), ("ColdResist", "ต้านน้ำแข็ง*"),
    ("LightningResist", "ต้านสายฟ้า*"), ("ChaosResist", "ต้านเคออส*"),
    ("TotalEHP", "EHP"), ("CombinedDPS", "DPS สกิลหลัก"), ("EffectiveMovementSpeedMod", "ความเร็วเดิน"),
]


def _clean_item(text: str) -> list[str]:
    lines = []
    for raw in text.strip().splitlines():
        line = raw.strip()
        if not line or SKIP_LINES.match(line):
            continue
        line = re.sub(r"\{(?:tags|range|variant):[^}]*\}", "", line)
        line = line.replace("{enchant}{rune}", "[รูน] ").replace("{enchant}", "[enchant] ")
        line = line.replace("{fractured}", "[fractured] ").replace("{crafted}", "[crafted] ")
        line = re.sub(r"\{[a-z]+\}", "", line)
        lines.append(line)
    return lines


def parse_build(path: Path | None = None) -> dict:
    path = path or build_file()
    root = ET.parse(path).getroot()
    build = root.find("Build")
    info = dict(build.attrib) if build is not None else {}
    stats = {s.get("stat"): s.get("value") for s in (build.findall("PlayerStat") if build is not None else [])}

    items_node = root.find("Items")
    items = {i.get("id"): _clean_item(i.text or "") for i in items_node.findall("Item")} if items_node is not None else {}
    gear = []
    if items_node is not None:
        active = items_node.get("activeItemSet", "1")
        sets = items_node.findall("ItemSet")
        item_set = next((s for s in sets if s.get("id") == active), sets[0] if sets else None)
        for slot in (item_set.findall("Slot") if item_set is not None else []):
            iid = slot.get("itemId", "0")
            if iid != "0" and iid in items:
                gear.append((slot.get("name"), items[iid]))

    skills = []
    skills_node = root.find("Skills")
    if skills_node is not None:
        active = skills_node.get("activeSkillSet", "1")
        sets = skills_node.findall("SkillSet")
        skill_set = next((s for s in sets if s.get("id") == active), sets[0] if sets else None)
        for sk in (skill_set.findall("Skill") if skill_set is not None else []):
            gems = [f"{g.get('nameSpec')} (เลเวล {g.get('level')}{', Q' + g.get('quality') if g.get('quality') not in (None, '0') else ''})"
                    for g in sk.findall("Gem") if g.get("nameSpec")]
            if gems:
                where = sk.get("slot") or sk.get("source") or ""
                skills.append((gems, where, sk.get("enabled") != "false"))

    tree = {}
    tree_node = root.find("Tree")
    if tree_node is not None:
        specs = tree_node.findall("Spec")
        active = int(tree_node.get("activeSpec", "1"))
        spec = specs[active - 1] if 0 < active <= len(specs) else (specs[0] if specs else None)
        if spec is not None:
            nodes = [n for n in (spec.get("nodes") or "").split(",") if n]
            url = (spec.findtext("URL") or "").strip()
            tree = {"points": len(nodes), "url": url, "version": spec.get("treeVersion")}

    imp = root.find("Import")
    import_info = dict(imp.attrib) if imp is not None else {}
    if info.get("ascendClassName") in ("None", "", None):   # no ascendancy yet: PoB writes "None"
        info["ascendClassName"] = info.get("className", "")
    return {"info": info, "stats": stats, "gear": gear, "skills": skills, "tree": tree, "import": import_info,
            "file_time": datetime.fromtimestamp(path.stat().st_mtime)}


TESTED_POB = ("0.26.",)   # PoB versions whose Import tab layout the clicks were measured on


def pob_version(exe_path: Path) -> str:
    try:
        m = re.search(r'<Version[^>]*number="([^"]+)"', (exe_path.parent / "manifest.xml").read_text(encoding="utf-8"))
        return m.group(1) if m else ""
    except OSError:
        return ""


def _layout_hint(exe_path: Path) -> str:
    """Extra advice when PoB has updated past the version the clicks were measured on."""
    ver = pob_version(exe_path)
    if not ver or ver.startswith(TESTED_POB):
        return ""
    return (f" (PoB เพิ่งอัปเดตเป็นเวอร์ชัน {ver} หน้าตาอาจเปลี่ยนจนแอปกดปุ่มไม่ถูก ระหว่างนี้ทำเองได้: เปิด PoB "
            f"บิว {BUILD_NAME} แท็บ Import/Export Build กด Passive Tree and Jewels กับ Items and Skills แล้ว Save "
            "แอปจะอ่านไฟล์ที่บันทึกให้เองตอนกด F11 ครั้งถัดไป)")


def account_characters() -> list[dict]:
    """The player's PoE2 characters from the last sync: [{name, class, league, level}] ([] if unknown)."""
    try:
        return json.loads(ACCOUNT.read_text(encoding="utf-8")).get("characters", [])
    except (OSError, ValueError):
        return []


def _read_character_list(path: Path, since: float) -> list[dict] | None:
    """PoB saves the character-list reply to poe_api_response.json; read it if it is fresh."""
    try:
        if path.stat().st_mtime < since:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    chars = data.get("characters") if isinstance(data, dict) else None
    if not isinstance(chars, list):
        return None
    out = [{"name": c.get("name"), "class": c.get("class"), "league": c.get("league"),
            "level": c.get("level"), "realm": c.get("realm")} for c in chars if isinstance(c, dict)]
    return [c for c in out if c["name"] and (c.get("realm") in (None, "poe2", "pc2"))] or None


def name_hash(name: str) -> str:
    """PoB remembers the imported character as sha1(name)."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()


def select_character(name: str, league: str | None = None, path: Path | None = None) -> None:
    """Tell PoB which character (and league) to pick next time it opens our build."""
    path = path or build_file()
    tree = ET.parse(path)
    imp = tree.getroot().find("Import")
    if imp is None:
        imp = ET.SubElement(tree.getroot(), "Import")
    imp.set("lastCharacterHash", name_hash(name))
    if league:
        imp.set("lastLeague", league)
    tree.write(path, encoding="UTF-8", xml_declaration=True)


def _fmt_stat(key: str, value: str) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if key == "EffectiveMovementSpeedMod":
        return f"{num * 100:.0f}%"
    if key.endswith("Resist"):
        return f"{num:.0f}%"
    return f"{num:.1f}".rstrip("0").rstrip(".")


def write_summary(data: dict, out: Path = SUMMARY) -> Path:
    info, stats = data["info"], data["stats"]
    lines = [
        "# ข้อมูลจาก Path of Building (ซิงค์อัตโนมัติ)",
        "",
        f"ซิงค์เมื่อ {data['file_time']:%Y-%m-%d %H:%M} — {data.get('character') or ''} "
        f"{info.get('className', '?')}"
        f"{'/' + info['ascendClassName'] if info.get('ascendClassName') not in (None, '', info.get('className')) else ''} เลเวล {info.get('level', '?')}",
        "ไฟล์นี้แอปเขียนทับทุกครั้งที่ซิงค์ อย่าแก้ด้วยมือ ใช้เป็นข้อมูลของที่ใส่อยู่ที่เชื่อถือได้ที่สุด",
        "",
        "## ค่าสถานะ (คำนวณโดย PoB)",
        "",
    ]
    lines.append(", ".join(f"{label} {_fmt_stat(key, stats[key])}" for key, label in STATS if key in stats))
    lines += ["",
              "*ต้านทานใน PoB คิดโทษต้านทานของช่วงท้ายเกมไว้แล้ว จึงต่ำกว่าในเกมระหว่างเนื้อเรื่อง "
              "ถ้าจะบอกค่าต้านทานตอนนี้ ให้ใช้ตัวเลขจากหน้าตัวละครในเกม (ปุ่ม C)",
              "", "## ของที่ใส่อยู่", ""]
    for slot, item in data["gear"]:
        lines.append(f"### {SLOT_TH.get(slot, slot)} ({slot})")
        lines += [f"- {line}" for line in item]
        lines.append("")
    lines += ["## สกิลและหินเสริม", ""]
    for gems, where, enabled in data["skills"]:
        mark = "" if enabled else " (ปิดอยู่)"
        lines.append(f"- {' + '.join(gems)}{f' — {where}' if where else ''}{mark}")
    if data["tree"]:
        t = data["tree"]
        lines += ["", "## Passive tree", "",
                  f"- ใช้ไป {t['points']} จุด (tree {t.get('version')})",
                  f"- ลิงก์ต้นไม้: {t['url']}" if t.get("url") else ""]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return out


# ----------------------------------------------------------------------------
# Driving the PoB window (Win32)
# ----------------------------------------------------------------------------

user32 = ctypes.windll.user32
WM_CLOSE = 0x0010
SW_RESTORE, SW_MAXIMIZE, SW_MINIMIZE = 9, 3, 6
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL, VK_MENU, VK_S, VK_RETURN = 0x11, 0x12, 0x53, 0x0D

# Positions in PoB's own UI units (before Windows display scaling), measured
# from the top-left of PoB's client area. They come from PoB's layout code:
# the side bar and the Import tab are anchored to the top-left corner.
POS_IMPORT_TAB = (66, 69)
POS_START = (746, 98)        # "Start" = fetch the character list (realm already PoE2)
POS_IMPORT_TREE = (462, 170)
POS_IMPORT_ITEMS = (432, 207)
STATUS_BOX = (318, 62, 760, 78)  # "Character import status: ..." line


def _windows() -> list[tuple[int, str]]:
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.endswith("Path of Building (PoE2)"):
                found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(cb, 0)
    # the main window is the largest one
    def area(h):
        r = wt.RECT()
        user32.GetClientRect(h, ctypes.byref(r))
        return r.right * r.bottom
    return sorted(found, key=lambda x: area(x[0]), reverse=True)


def _title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _pob_scale() -> float | None:
    try:
        root = ET.parse(POB_USER / "Settings.xml").getroot()
        for node in root.iter("Misc"):
            pct = float(node.attrib.get("dpiScaleOverridePercent", "0") or 0)
            if pct > 0:
                return pct / 100
    except (OSError, ET.ParseError, ValueError):
        pass
    return None


class _Driver:
    def __init__(self, hwnd: int):
        self.hwnd = hwnd
        self.scale = _pob_scale() or user32.GetDpiForWindow(hwnd) / 96 or 1.0

    def origin(self) -> tuple[int, int]:
        p = wt.POINT(0, 0)
        user32.ClientToScreen(self.hwnd, ctypes.byref(p))
        return p.x, p.y

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        ox, oy = self.origin()
        return int(ox + x * self.scale), int(oy + y * self.scale)

    def focus(self) -> None:
        user32.ShowWindow(self.hwnd, SW_MAXIMIZE)
        # Windows only lets the foreground app hand over focus; a tap of Alt unlocks it.
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        user32.SetForegroundWindow(self.hwnd)
        time.sleep(0.4)

    def click(self, pos: tuple[float, float]) -> None:
        if user32.GetForegroundWindow() != self.hwnd:
            self.focus()
        x, y = self.to_screen(*pos)
        user32.SetCursorPos(x, y)
        time.sleep(0.08)
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.05)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def key(self, vk: int, ctrl: bool = False) -> None:
        if user32.GetForegroundWindow() != self.hwnd:
            self.focus()
        if ctrl:
            user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.05)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        if ctrl:
            user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

    def status(self) -> tuple[str, str]:
        """('ok'|'error'|'other', hash) read from the colour of PoB's import-status line."""
        import mss
        x0, y0 = self.to_screen(STATUS_BOX[0], STATUS_BOX[1])
        x1, y1 = self.to_screen(STATUS_BOX[2], STATUS_BOX[3])
        with getattr(mss, "MSS", mss.mss)() as sct:
            shot = sct.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0})
        raw = shot.rgb
        green = warn = 0
        for i in range(0, len(raw), 3):
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            if g > 180 and r < 120 and b < 170:
                green += 1          # PoB "POSITIVE" green: ...successfully imported
            elif r > 180 and g < 170 and b < 90:
                warn += 1           # orange/red: Not authenticated / errors
        digest = hashlib.md5(raw).hexdigest()
        if green > 25:
            return "ok", digest
        if warn > 25:
            return "error", digest
        return "other", digest


def _wait(pred, timeout: float, step: float = 0.3):
    end = time.time() + timeout
    while time.time() < end:
        got = pred()
        if got:
            return got
        time.sleep(step)
    return None


def sync(exe: str = "", log=print, character: str = "", league: str = "", _retry: bool = True) -> dict:
    """Run PoB, import gear + passives, save, close. Returns parse_build() data."""
    exe_path = find_exe(exe)
    if not exe_path:
        raise SyncError("ไม่เจอ Path of Building (PoE2) ในเครื่อง ติดตั้งจาก pathofbuilding.community ก่อน แล้วกดซิงค์ใหม่")
    target = build_file()
    if not target.is_file():
        raise SyncError(
            "ยังไม่ได้ตั้งค่า PoB ครั้งแรก เปิด PoB แล้วไปที่ Import/Export Build กด Authorize "
            "เลือกตัวละคร กด Passive Tree and Jewels กับ Items and Skills แล้วกด Save ตั้งชื่อว่า "
            f"{BUILD_NAME}")
    if _windows():
        raise SyncError("Path of Building เปิดค้างอยู่ ปิดหน้าต่าง PoB ก่อน แล้วกดซิงค์ใหม่")

    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # real pixels
    prev_window = user32.GetForegroundWindow()
    prev_cursor = wt.POINT()
    user32.GetCursorPos(ctypes.byref(prev_cursor))
    if character and not league:   # the league is known once a sync has fetched the account list
        league = next((c["league"] for c in account_characters() if c["name"] == character), "")
    if character:
        select_character(character, league or None, target)
    before = target.stat().st_mtime
    launched = time.time()
    account = None

    log("เปิด Path of Building...")
    proc = subprocess.Popen([str(exe_path)], cwd=str(exe_path.parent))
    hwnd = None
    try:
        got = _wait(lambda: next((h for h, t in _windows() if " - Path of Building" in t), None), 60, 0.5)
        if not got:
            raise SyncError("PoB เปิดไม่ขึ้นภายในหนึ่งนาที ลองเปิด PoB เองดูว่ามีอะไรค้างอยู่ไหม เช่นหน้าต่างอัปเดต")
        hwnd = got
        title = _title(hwnd)
        if not title.startswith(BUILD_NAME):
            raise SyncError(
                f"PoB เปิดบิวอื่นอยู่ ({title.split(' - ')[0]}) เปิด PoB แล้วเลือกบิว {BUILD_NAME} "
                "ทิ้งไว้ ปิด PoB แล้วกดซิงค์ใหม่")
        drv = _Driver(hwnd)
        drv.focus()
        time.sleep(1.0)
        r = wt.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(r))
        if r.right / drv.scale < POS_START[0] + 40 or r.bottom / drv.scale < POS_IMPORT_ITEMS[1] + 40:
            raise SyncError(
                f"หน้าจอเล็กเกินไปสำหรับ PoB ที่ขยาย {round(drv.scale * 100)}% ปุ่มที่ต้องกดอยู่นอกจอ "
                "เปิด PoB ไปที่ Options ตั้ง Display scaling ให้เล็กลง (เช่น 100%) หรือลดการขยายของ Windows "
                "(Settings > Display > Scale) แล้วกดซิงค์ใหม่")
        drv.click(POS_IMPORT_TAB)

        # PoB refreshes its login at start-up; "Start" then fetches the character
        # list and re-selects the character saved in the build.
        log("รอ PoB ล็อกอินและโหลดรายชื่อตัวละคร...")
        time.sleep(1.5)
        state = None
        for attempt in range(10):     # up to ~30 s
            if attempt >= 4 and drv.status()[0] == "error":
                break                 # still orange/red after ~10 s: not signed in
            if attempt % 3 == 0:
                drv.click(POS_START)
                time.sleep(1.0)
                if account is None:   # grab the character list before the imports overwrite the file
                    account = _wait(lambda: _read_character_list(exe_path.parent / API_RESPONSE, launched), 5, 0.25)
                    if account:
                        ACCOUNT.write_text(json.dumps({"synced": datetime.now().isoformat(timespec="seconds"),
                                                       "characters": account}, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
            drv.click(POS_IMPORT_TREE)
            time.sleep(0.7)
            drv.key(VK_RETURN)        # confirm "Importing the passive tree will overwrite..."
            state = _wait(lambda: (lambda s: s if s[0] in ("ok", "error") else None)(drv.status()), 2.5, 0.25)
            if state and state[0] == "ok":
                break
        if not state or state[0] != "ok":
            raise SyncError(
                "PoB ยังไม่ได้ล็อกอินบัญชี Path of Exile หรือล็อกอินหมดอายุ เปิด PoB ไปที่ Import/Export Build "
                f"กด Authorize with Path of Exile แล้วล็อกอิน เปิดบิว {BUILD_NAME} ทิ้งไว้ แล้วกดซิงค์ใหม่"
                + _layout_hint(exe_path))
        tree_hash = state[1]

        log("ดึงของและสกิล...")
        drv.click(POS_IMPORT_ITEMS)
        items_ok = _wait(lambda: (lambda s: s[0] == "ok" and s[1] != tree_hash)(drv.status()), 15, 0.25)
        if not items_ok:
            raise SyncError("ดึงของจาก PoB ไม่สำเร็จ อาจเพราะ GGG จำกัดจำนวนครั้ง รอสักนาทีแล้วกดซิงค์ใหม่"
                            + _layout_hint(exe_path))
        time.sleep(0.5)
        drv.key(VK_RETURN)            # closes an "Unrecognised Gems" message, if PoB showed one
        time.sleep(0.3)
        drv.key(VK_S, ctrl=True)
        if not _wait(lambda: target.stat().st_mtime > before, 10, 0.25):
            raise SyncError("PoB ไม่ยอมบันทึกไฟล์ ลองเปิด PoB แล้วกด Save เอง" + _layout_hint(exe_path))
        log("ซิงค์เสร็จ")
    finally:
        if hwnd:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        elif proc.poll() is None:
            proc.kill()
        user32.SetCursorPos(prev_cursor.x, prev_cursor.y)
        if prev_window:
            user32.SetForegroundWindow(prev_window)

    data = parse_build(target)
    data["account"] = account or []
    if character and data["import"].get("lastCharacterHash") != name_hash(character):
        right = next((c["league"] for c in (account or []) if c["name"] == character), "")
        if _retry and right and right != league:
            log(f"ตัวนี้อยู่ลีก {right} ซิงค์ใหม่อีกรอบ...")
            return sync(exe, log, character, right, _retry=False)
        if account and not any(c["name"] == character for c in account):
            raise SyncError(f"ไม่มีตัว {character} ในบัญชี Path of Exile 2 นี้แล้ว (อาจลบไปแล้ว) เลือกตัวอื่นในหน้าแอป")
        raise SyncError(
            f"PoB ดึงตัวละครอื่นมาแทน {character} น่าจะเพราะตัวนี้อยู่คนละลีก เปิด PoB ที่บิว {BUILD_NAME} "
            f"เลือกลีกและตัว {character} ในแท็บ Import/Export Build กด Passive Tree and Jewels กับ Items and Skills "
            "แล้วกด Save หนึ่งครั้ง จากนั้นแอปจะจำลีกไว้เอง")
    data["character"] = character
    write_summary(data)
    return data


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        if "--parse" in sys.argv:
            data = parse_build()
            write_summary(data)
        else:
            data = sync()
    except SyncError as exc:
        print(f"[PoB] {exc}")
        return 1
    except FileNotFoundError:
        print(f"[PoB] ไม่เจอไฟล์ {build_file()}")
        return 1
    info = data["info"]
    print(f"[PoB] {info.get('ascendClassName')} เลเวล {info.get('level')}: ของ {len(data['gear'])} ชิ้น, "
          f"สกิล {len(data['skills'])} กลุ่ม, พาสซีฟ {data['tree'].get('points', 0)} จุด -> {SUMMARY}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
