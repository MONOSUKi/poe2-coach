"""Setup + status window for the PoE2 assistant.

A tiny local web server (127.0.0.1 only) serves web/index.html and a JSON API; the page opens
in Microsoft Edge "app mode", so it looks like a normal app window. Stdlib only.

Every check on the page says what is wrong and offers a button that fixes it or tells the
player exactly what to do, so someone setting it up alone can get it working.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
WEB = BASE / "web"
CONFIG = BASE / "config.json"
EDITABLE = {"active_character", "characters", "hidden_characters", "keep_claude_days", "talk_key", "snap_key", "overlay_key", "pob_sync_key", "my_characters", "client_log",
            "answer_model", "advisor_model", "tts_enabled", "tts_rate", "tts_voice", "use_advisor", "claude_mode", "pob_sync", "pob_auto_sync", "whisper_model"}
NEW_CONSOLE = 0x00000010
NO_WINDOW = 0x08000000


def _ver(text: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(text))[:3]) or (0,)


def _window_size() -> tuple[int, int]:
    """1060x820, shrunk to fit the main screen's free area (Edge takes the size in scaled pixels)."""
    try:
        import ctypes
        import ctypes.wintypes as wt
        r = wt.RECT()
        ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)   # SPI_GETWORKAREA
        scale = ctypes.windll.user32.GetDpiForSystem() / 96 or 1.0
        aw, ah = (r.right - r.left) / scale, (r.bottom - r.top) / scale
        return int(min(1060, aw - 20)), int(min(820, ah - 20))
    except Exception:
        return 1060, 820


def _edge() -> str | None:
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", shutil.which("msedge")):
        if p and Path(p).is_file():
            return p
    return None


def save_config(changes: dict) -> dict:
    """Merge `changes` into config.json (only known keys) and return the new file content."""
    try:
        current = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    except (OSError, json.JSONDecodeError):
        current = {}
    for k, v in changes.items():
        if k in EDITABLE:
            current[k] = v
    CONFIG.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return current


class Dashboard:
    def __init__(self, app):
        self.app = app                  # assistant.App
        self.claude_check: dict = {"state": "unknown", "detail": ""}
        self.auth: dict = {}
        self.auth_at = 0.0
        self.chars_cache: tuple[float, tuple] = (0.0, ([], "log"))
        self.mic_check: dict = {"state": "unknown", "detail": ""}
        self.server: ThreadingHTTPServer | None = None
        self.url = ""

    # ---------------- checks ----------------
    def _step(self, sid, title, state, detail, help_text="", actions=None, inputs=None):
        return {"id": sid, "title": title, "state": state, "detail": detail, "help": help_text,
                "actions": actions or [], "inputs": inputs or []}

    def steps(self) -> list[dict]:
        import assistant as a
        import claude_driver as cd
        import pob_sync as ps
        cfg = self.app.cfg
        out = []

        # 1. Claude Code
        auto = cfg.get("claude_mode", "auto") == "auto"
        exe = cd.find_claude(cfg.get("claude_path", ""))
        if not auto:
            out.append(self._step("claude", "Claude", "ok",
                                  "โหมดตอบเอง: พิมพ์ เริ่ม ในแอป Claude Code แล้ว Claude จะรอฟัง",
                                  actions=[{"id": "mode_auto", "label": "เปลี่ยนเป็นโหมดอัตโนมัติ"}]))
        elif not exe:
            out.append(self._step(
                "claude", "ติดตั้ง Claude Code", "bad", "ยังไม่พบ Claude Code ในเครื่อง",
                "แอปนี้ใช้ Claude Code ที่ล็อกอินด้วยบัญชี Claude ของคุณเอง (ต้องเป็นแพ็กเกจ Pro หรือ Max) "
                "กดปุ่มติดตั้ง จะมีหน้าต่าง PowerShell เปิดขึ้นมาติดตั้งจากเว็บ claude.ai รอจนเสร็จแล้วปิดหน้าต่าง "
                "จากนั้นกด ตรวจอีกครั้ง",
                [{"id": "install_claude", "label": "ติดตั้ง Claude Code"}, {"id": "recheck", "label": "ตรวจอีกครั้ง"}]))
        else:
            if time.time() - self.auth_at > 15 and self.claude_check["state"] != "busy":
                self.auth_at = time.time()
                threading.Thread(target=lambda: setattr(self, "auth", cd.auth_status(cfg)), daemon=True).start()
            st = self.claude_check["state"]
            if st == "unknown" and self.auth.get("loggedIn"):
                st = "ok"
                self.claude_check = {"state": "ok", "detail": ""}
            elif st == "unknown" and self.auth and not self.auth.get("loggedIn"):
                self.claude_check = {"state": "unknown", "detail": "ติดตั้งแล้ว แต่ยังไม่ได้ล็อกอิน"}
            drv = self.app.driver
            if drv and drv.quota_blocked():
                out.append(self._step("claude", "โควต้า Claude หมด", "warn", drv.blocked_msg,
                                      "แพ็กเกจ Pro/Max มีโควต้าต่อช่วงเวลา พอครบแล้วแอปจะรอจนถึงเวลารีเซ็ต "
                                      "ระหว่างนั้นกดถามได้ แอปจะบอกเวลาให้ทันที ไม่เปลืองโควต้า "
                                      "ถ้าโควต้าหมดบ่อย ปิด ใช้ที่ปรึกษา Opus ในการ์ดตั้งค่า",
                                      actions=[{"id": "test_claude", "label": "ลองใหม่ตอนนี้"}]))
            elif st == "ok":
                adv = f"ที่ปรึกษา {cfg.get('advisor_model')}" if cfg.get("use_advisor", True) else "ปิดที่ปรึกษา"
                out.append(self._step("claude", "Claude พร้อมตอบ", "ok",
                                      f"ตอบด้วย {cfg.get('answer_model')} · {adv}",
                                      actions=[{"id": "test_claude", "label": "ทดสอบอีกครั้ง"}]))
            elif st == "busy":
                out.append(self._step("claude", "กำลังทดสอบ Claude...", "busy", "รอสักครู่ (ไม่เกินหนึ่งนาที)"))
            else:
                bad = st == "bad"
                out.append(self._step(
                    "claude", "ล็อกอินและทดสอบ Claude", "bad" if bad else "warn",
                    self.claude_check["detail"] or "ติดตั้งแล้ว ยังไม่ได้ทดสอบว่าล็อกอินแล้วหรือยัง",
                    "กด ล็อกอิน Claude จะมีหน้าต่างดำเปิดขึ้นมาพร้อมเปิดเบราว์เซอร์ ล็อกอินบัญชี Claude ที่มีแพ็กเกจ "
                    "Pro หรือ Max แล้วกดอนุญาต (Authorize) เสร็จแล้วปิดหน้าต่างดำ แล้วกด ทดสอบ Claude",
                    [{"id": "login_claude", "label": "ล็อกอิน Claude"}, {"id": "test_claude", "label": "ทดสอบ Claude"}]))

        # 2. Game log
        log = a.find_client_log(cfg.get("client_log", ""))
        if log:
            out.append(self._step("game", "เจอไฟล์ log ของเกม", "ok", log))
        else:
            out.append(self._step(
                "game", "หาไฟล์ log ของเกม", "warn", "ยังหา Client.txt ของ Path of Exile 2 ไม่เจอ",
                "แอปใช้ไฟล์นี้รู้เลเวล โซน และแจ้งตอนเลเวลอัป ถ้าเกมลงไว้ที่อื่น ใน Steam คลิกขวาที่เกม > Manage > "
                "Browse local files แล้วเปิดโฟลเดอร์ logs คัดลอกที่อยู่ไฟล์ Client.txt มาวางในช่องนี้ "
                "(ถ้ายังไม่เคยเปิดเกม ให้เปิดเกมหนึ่งครั้งก่อน)",
                [{"id": "find_log", "label": "หาให้อัตโนมัติ"}],
                [{"key": "client_log", "label": "ที่อยู่ไฟล์ Client.txt", "value": cfg.get("client_log", "")}]))

        # 3. Microphone + speech model
        try:
            import sounddevice as sd
            dev = sd.query_devices(kind="input")["name"]
        except Exception as exc:  # no input device at all
            dev = None
            mic_err = str(exc)
        if not dev:
            out.append(self._step("mic", "ไมโครโฟน", "bad", "ไม่พบไมโครโฟน",
                                  "เสียบไมค์หรือหูฟังที่มีไมค์ แล้วตั้งเป็นอุปกรณ์อัดเสียงหลักใน Windows "
                                  "(Settings > System > Sound > Input) แล้วเปิดแอปใหม่"))
        else:
            model = (f"พร้อม ({getattr(self.app, 'model_info', '')})" if self.app.model_ready.is_set()
                     else "โหลดไม่สำเร็จ" if self.app.model_failed else "กำลังโหลด (ครั้งแรกอาจนานหลายนาที)")
            mc = self.mic_check
            # the mic test is optional: once the speech model is loaded the step counts as done
            state = "bad" if self.app.model_failed or mc["state"] == "bad" else (
                "busy" if mc["state"] == "busy" else
                "ok" if self.app.model_ready.is_set() else "busy")
            detail = f"ไมค์: {dev} · ตัวแปลงเสียง: {model}"
            if self.app.model_failed and getattr(self.app, "model_error", ""):
                detail += f" · {self.app.model_error}"
            if mc["detail"]:
                detail += f" · {mc['detail']}"
            out.append(self._step(
                "mic", "ไมโครโฟนและตัวแปลงเสียง", state, detail,
                "กด ทดสอบไมค์ แล้วพูดอะไรก็ได้ 3 วินาที ถ้าไม่ได้ยินเสียง ให้ตั้งไมค์ที่ถูกต้องเป็นอุปกรณ์หลักใน "
                "Windows (Settings > System > Sound > Input) แล้วเปิดแอปใหม่",
                [{"id": "mic_test", "label": "ทดสอบไมค์"}]))

        # 4. Path of Building
        exe_pob = ps.find_exe(cfg.get("pob_exe", ""))
        build = ps.build_file()
        last = self.app.pob_last
        if not exe_pob:
            out.append(self._step(
                "pob", "ติดตั้ง Path of Building", "warn", "ไม่พบ Path of Building (PoE2) — ไม่บังคับ แต่แนะนำ",
                "PoB ทำให้แอปรู้ของที่ใส่ หินสกิล และพาสซีฟทั้งหมดโดยไม่ต้อง Ctrl+C ทีละชิ้น "
                "ดาวน์โหลดตัว PoE2 จาก pathofbuilding.community ติดตั้งแล้วกด ตรวจอีกครั้ง",
                [{"id": "open_pob_site", "label": "เปิดเว็บ PoB"}, {"id": "recheck", "label": "ตรวจอีกครั้ง"}]))
        elif not build.is_file():
            out.append(self._step(
                "pob", "ตั้งค่า PoB ครั้งแรก", "warn", "ยังไม่มีบิวชื่อ " + ps.BUILD_NAME,
                "กด เปิด PoB แล้วทำครั้งเดียว: 1) แท็บ Import/Export Build 2) กด Authorize with Path of Exile "
                "แล้วล็อกอินในเบราว์เซอร์ 3) เลือก realm PoE2 กด Start เลือกตัวละคร 4) กด Passive Tree and Jewels "
                f"(ถ้ามีถามให้กด Import) แล้วกด Items and Skills 5) กด Save ตั้งชื่อว่า {ps.BUILD_NAME} "
                "6) ปิด PoB แล้วกด ซิงค์ตอนนี้",
                [{"id": "open_pob", "label": "เปิด PoB"}, {"id": "sync_pob", "label": "ซิงค์ตอนนี้"}]))
        else:
            if self.app.pob_busy.locked():
                state, detail = "busy", "กำลังซิงค์... อย่าเพิ่งขยับเมาส์"
            elif last.get("error"):
                state, detail = "bad", last["error"]
            else:
                synced = datetime.fromtimestamp(build.stat().st_mtime)
                state, detail = "ok", f"ซิงค์ล่าสุด {synced:%d/%m %H:%M}" + (f" · {last['summary']}" if last.get("summary") else "")
            out.append(self._step(
                "pob", "ซิงค์ของผ่าน Path of Building", state, detail,
                ("แอปเปิด PoB ดึงของให้เองตอนเปิดแอป และตอนเข้าเมืองหรือ Hideout หลังขึ้นเลเวลหรือทุก 10 นาที "
                 if cfg.get("pob_auto_sync", True) else "แอปเปิด PoB ดึงของให้เองตอนเปิดแอป ")
                + f"กด {cfg.get('pob_sync_key', 'f11').upper()} ในเกมเพื่อซิงค์ทันที "
                "(ประมาณ 15 วินาที PoB เด้งขึ้นมาแวบๆ รวมไม่ถึง 4 วินาที) ถ้าขึ้นว่ายังไม่ได้ล็อกอิน ให้กด เปิด PoB แล้วกด "
                "Authorize with Path of Exile",
                [{"id": "sync_pob", "label": "ซิงค์ตอนนี้"}, {"id": "open_pob", "label": "เปิด PoB"}]))

        # 5. Character names
        names = cfg.get("my_characters") or []
        seen = self._recent_names(log)
        if names:
            out.append(self._step("names", "ชื่อตัวละครของคุณ", "ok", ", ".join(names),
                                  inputs=[{"key": "my_characters", "label": "ชื่อตัวละคร (คั่นด้วยจุลภาค)",
                                           "value": ", ".join(names)}]))
        else:
            out.append(self._step(
                "names", "บอกชื่อตัวละครของคุณ", "warn",
                "ยังไม่ได้ตั้ง" + (f" · ในเกมเห็นชื่อ: {', '.join(seen)}" if seen else ""),
                "ใช้แยกว่าใครเลเวลอัปตอนเล่นปาร์ตี้ ใส่ชื่อตัวละครของคุณ (หลายตัวคั่นด้วยจุลภาค)",
                inputs=[{"key": "my_characters", "label": "ชื่อตัวละคร", "value": ", ".join(seen[:1])}]))
        return out

    def _recent_names(self, log: str | None) -> list[str]:
        if not log:
            return []
        import assistant as a
        names: list[str] = []
        try:
            with open(log, "rb") as fh:
                fh.seek(max(0, os.path.getsize(log) - 2_000_000))
                for raw in fh:
                    m = a.LEVELUP_RE.match(raw.decode("utf-8", "replace").rstrip("\r\n"))
                    if m and m.group(2) not in names:
                        names.append(m.group(2))
        except OSError:
            return []
        return names[-5:][::-1]

    def characters(self) -> tuple[list[dict], str]:
        """Characters for the picker and where the list came from ('account' or 'log')."""
        import assistant as a
        import pob_sync as ps
        cfg = self.app.cfg
        active = cfg.get("active_character", "")
        at, cached = self.chars_cache
        if time.time() - at > 20:
            seen = {c["name"]: c for c in a.list_characters(cfg.get("client_log", ""))}
            account = ps.account_characters()
            if account:
                # the API gives the base class as e.g. "Shadow2"; the game log has the ascendancy name
                chars = [{"name": c["name"], "level": c.get("level"),
                          "cls": seen.get(c["name"], {}).get("cls") or re.sub(r"\d+$", "", c.get("class") or ""),
                          "league": c.get("league") or "", "seen": seen.get(c["name"], {}).get("seen", "")}
                         for c in account]
                source = "account"
            else:   # before the first sync: only the player's own names from the game log
                mine = set(cfg.get("my_characters") or []) | set((cfg.get("characters") or {}).keys())
                chars = [dict(c, league="") for c in seen.values() if c["name"] in mine]
                source = "log"
            # most recently played first, then by level
            chars.sort(key=lambda c: (c.get("seen") or "", c.get("level") or 0), reverse=True)
            cached = (chars, source)
            self.chars_cache = (time.time(), cached)
        chars, source = cached
        return [dict(c, active=c["name"] == active) for c in chars], source

    def status(self) -> dict:
        import assistant as a
        cfg = self.app.cfg
        steps = self.steps()
        chars, source = self.characters()
        must = [s for s in steps if s["id"] in ("claude", "mic") and s["state"] == "bad"]
        char = {}
        sync_md = BASE / "characters" / "pob-sync.md"
        if sync_md.exists():
            head = sync_md.read_text(encoding="utf-8").splitlines()[2:3]
            char["pob"] = head[0] if head else ""
        try:
            game = a.read_game_state(cfg.get("client_log", ""), cfg.get("my_characters"))
        except Exception:
            game = {}
        return {
            "ready": not must and any(s["id"] == "claude" and s["state"] == "ok" for s in steps),
            "version": a.VERSION,
            "update": self.update_info(),
            "steps": steps,
            "claude_state": a.claude_state(),
            "mode": cfg.get("claude_mode", "auto"),
            "keys": {k: str(cfg.get(k, "")).upper() for k in ("talk_key", "snap_key", "overlay_key", "pob_sync_key")},
            "last_question": self.app.last_question,
            "last_reply": self.app.last_reply_text,
            "last_error": self.app.last_error,
            "game": game,
            "character": char,
            "characters": chars,
            "characters_source": source,
            "active_character": cfg.get("active_character", ""),
            "settings": {k: cfg.get(k) for k in sorted(EDITABLE)},
        }

    # ---------------- new version ----------------
    def update_info(self) -> dict | None:
        """{version, url, notes} when update_url names a newer version (checked once an hour)."""
        import assistant as a
        url = str(self.app.cfg.get("update_url") or "").strip()
        if not url.startswith("https://"):
            return None
        if time.time() - getattr(self, "update_at", 0) > 3600:
            self.update_at = time.time()

            def fetch():
                import urllib.request
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "PoE2-Coach"})
                    with urllib.request.urlopen(req, timeout=8) as r:
                        info = json.loads(r.read().decode("utf-8"))
                    newer = _ver(info.get("version", "")) > _ver(a.VERSION)
                    self.update = info if newer and str(info.get("url", "")).startswith("https://") else None
                except Exception as exc:
                    print(f"[update] {exc}")
            threading.Thread(target=fetch, daemon=True).start()
        return getattr(self, "update", None)

    # ---------------- actions ----------------
    def action(self, name: str, body: dict) -> dict:
        import claude_driver as cd
        import pob_sync as ps
        cfg = self.app.cfg
        if name == "recheck":
            return {"ok": True}
        if name == "install_claude":
            subprocess.Popen(["powershell", "-NoExit", "-Command",
                              "Write-Host 'Installing Claude Code from claude.ai ...'; "
                              "irm https://claude.ai/install.ps1 | iex; "
                              "Write-Host ''; Write-Host 'Done. Close this window and press recheck in the app.'"],
                             creationflags=NEW_CONSOLE)
            return {"ok": True, "message": "เปิดหน้าต่างติดตั้งแล้ว รอจนเสร็จ แล้วกด ตรวจอีกครั้ง"}
        if name == "login_claude":
            exe = cd.find_claude(cfg.get("claude_path", ""))
            if not exe:
                return {"ok": False, "message": "ยังไม่ได้ติดตั้ง Claude Code"}
            subprocess.Popen(["cmd", "/k", exe, "auth", "login", "--claudeai"], cwd=str(BASE), creationflags=NEW_CONSOLE)
            self.auth_at = 0.0
            return {"ok": True, "message": "ล็อกอินในเบราว์เซอร์ที่เปิดขึ้นมา เสร็จแล้วปิดหน้าต่างดำ แล้วกด ทดสอบ Claude"}
        if name == "test_claude":
            if self.claude_check["state"] != "busy":
                self.claude_check = {"state": "busy", "detail": ""}

                def run():
                    ok, detail = cd.check_login(cfg)
                    if ok and self.app.driver:          # the limit has reset: answer again
                        self.app.driver.blocked_until, self.app.driver.blocked_msg = None, ""
                    self.claude_check = {"state": "ok" if ok else "bad",
                                         "detail": f"Claude ตอบว่า: {detail}" if ok else detail}
                threading.Thread(target=run, daemon=True).start()
            return {"ok": True}
        if name == "mode_auto":
            cfg["claude_mode"] = "auto"
            save_config({"claude_mode": "auto"})
            return {"ok": True, "message": "เปลี่ยนแล้ว ปิดแล้วเปิดแอปใหม่"}
        if name == "find_log":
            found = self._search_log()
            if found:
                cfg["client_log"] = found
                save_config({"client_log": found})
                return {"ok": True, "message": f"เจอแล้ว: {found}"}
            return {"ok": False, "message": "หาไม่เจอ ใส่ที่อยู่ไฟล์เองในช่องด้านล่าง"}
        if name == "mic_test":
            if self.mic_check["state"] != "busy":
                self.mic_check = {"state": "busy", "detail": "พูดอะไรก็ได้ 3 วินาที..."}
                threading.Thread(target=self._mic_test, daemon=True).start()
            return {"ok": True}
        if name == "open_pob":
            exe = ps.find_exe(cfg.get("pob_exe", ""))
            if exe:
                subprocess.Popen([str(exe)], cwd=str(exe.parent))
                return {"ok": True}
            return {"ok": False, "message": "ไม่พบ PoB"}
        if name == "open_pob_site":
            os.startfile("https://pathofbuilding.community/")
            return {"ok": True}
        if name == "sync_pob":
            threading.Thread(target=self.app.pob_sync, args=("dashboard",), daemon=True).start()
            return {"ok": True}
        if name == "select_character":
            who = str((body or {}).get("name", "")).strip()
            if not who:
                return {"ok": False, "message": "ใส่ชื่อตัวละครก่อน"}
            self.app.set_active_character(who, sync=bool((body or {}).get("sync", True)))
            self.chars_cache = (0.0, ([], "log"))
            msg = f"เลือกตัว {who} แล้ว"
            if self.app.cfg.get("pob_sync") and (body or {}).get("sync", True):
                msg += " กำลังซิงค์ของจาก PoB (ประมาณ 15 วินาที PoB จะเด้งขึ้นมาแวบๆ)"
            return {"ok": True, "message": msg}
        if name == "open_update":
            info = self.update_info() or {}
            if str(info.get("url", "")).startswith("https://"):
                os.startfile(info["url"])
                return {"ok": True, "message": "เปิดหน้าดาวน์โหลดแล้ว"}
            return {"ok": False, "message": "ไม่มีเวอร์ชันใหม่"}
        if name == "open_notes":
            os.startfile(str(BASE / "characters"))
            return {"ok": True}
        if name == "save":
            changes = dict(body or {})
            if isinstance(changes.get("my_characters"), str):
                changes["my_characters"] = [n.strip() for n in re.split(r"[,\n]", changes["my_characters"]) if n.strip()]
            for k in ("talk_key", "snap_key", "overlay_key", "pob_sync_key"):
                if k in changes:
                    changes[k] = str(changes[k]).strip().lower()
            save_config(changes)
            restart = any(k in changes and changes[k] != cfg.get(k)
                          for k in ("talk_key", "snap_key", "overlay_key", "pob_sync_key", "claude_mode", "whisper_model"))
            cfg.update({k: v for k, v in changes.items() if k in EDITABLE})
            return {"ok": True, "message": "บันทึกแล้ว" + (" ปิดแล้วเปิดแอปใหม่เพื่อใช้ปุ่มใหม่" if restart else "")}
        return {"ok": False, "message": f"ไม่รู้จักคำสั่ง {name}"}

    def _search_log(self) -> str | None:
        import string
        tails = [r"SteamLibrary\steamapps\common\Path of Exile 2\logs\Client.txt",
                 r"Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
                 r"Program Files (x86)\Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
                 r"Program Files\Steam\steamapps\common\Path of Exile 2\logs\Client.txt",
                 r"Program Files (x86)\Grinding Gear Games\Path of Exile 2\logs\Client.txt",
                 r"Program Files\Grinding Gear Games\Path of Exile 2\logs\Client.txt",
                 r"Games\Path of Exile 2\logs\Client.txt", r"Path of Exile 2\logs\Client.txt"]
        for d in string.ascii_uppercase:
            if not os.path.exists(f"{d}:\\"):
                continue
            for t in tails:
                p = f"{d}:\\{t}"
                if os.path.isfile(p):
                    return p
        # Steam may list extra library folders
        vdf = Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf")
        if vdf.exists():
            for lib in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="replace")):
                p = Path(lib.replace("\\\\", "\\")) / r"steamapps\common\Path of Exile 2\logs\Client.txt"
                if p.is_file():
                    return str(p)
        return None

    def _mic_test(self) -> None:
        try:
            import numpy as np
            import sounddevice as sd
            audio = sd.rec(int(3 * 16000), samplerate=16000, channels=1, dtype="float32")
            sd.wait()
            peak = float(np.abs(audio).max())
            if peak < 0.02:
                self.mic_check = {"state": "bad", "detail": "ไม่ได้ยินเสียงเลย เช็กว่าเลือกไมค์ถูกตัวและไม่ได้ปิดเสียงไว้"}
                return
            text = ""
            if self.app.model_ready.is_set():
                with self.app.model_lock:
                    segs, _ = self.app.model.transcribe(audio[:, 0], language="th")
                    text = "".join(s.text for s in segs).strip()
            self.mic_check = {"state": "ok",
                              "detail": f"ได้ยินแล้ว: “{text}”" if text else "ได้ยินเสียงแล้ว"}
        except Exception as exc:
            self.mic_check = {"state": "bad", "detail": f"ทดสอบไมค์ไม่ได้: {exc}"}

    # ---------------- server ----------------
    def start(self, open_window: bool = True, port: int = 0) -> str:
        dash = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, data, code=200):
                self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

            def do_GET(self):
                if self.path.startswith("/api/status"):
                    try:
                        return self._json(dash.status())
                    except Exception as exc:
                        return self._json({"error": str(exc)}, 500)
                name = "index.html" if self.path in ("/", "/index.html") else None
                if name:
                    return self._send(200, (WEB / name).read_bytes(), "text/html; charset=utf-8")
                self._send(404, b"not found", "text/plain")

            def do_POST(self):
                # same-origin only: the page is served by us on 127.0.0.1
                origin = self.headers.get("Origin", "")
                if origin and origin != dash.url.rstrip("/"):
                    return self._json({"ok": False, "message": "forbidden"}, 403)
                m = re.fullmatch(r"/api/action/(\w+)", self.path)
                if not m:
                    return self._json({"ok": False}, 404)
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                except json.JSONDecodeError:
                    body = {}
                try:
                    self._json(dash.action(m.group(1), body))
                except Exception as exc:
                    self._json({"ok": False, "message": str(exc)}, 500)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        if open_window:
            self.open_window()
        return self.url

    def open_window(self) -> None:  # noqa: D401
        edge = _edge()
        if edge:
            profile = BASE / ".dashboard-profile"
            w, h = _window_size()
            subprocess.Popen([edge, f"--app={self.url}", f"--window-size={w},{h}",
                              f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                              "--inprivate"])   # no "we signed you in / syncing" popup
        else:
            os.startfile(self.url)
