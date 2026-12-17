"""Build dist/PoE2-Coach.zip to give to other players.

Includes the app and the portable Python. Leaves out everything personal (config.json, characters/,
captures/, .venv, browser profile), so a new version can be unzipped over an old folder without
touching the player's settings or notes. Also writes dist/latest.json for the in-app update check.

Usage: .venv\\Scripts\\python.exe make_release.py
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
DIST = BASE / "dist"
ROOT = "PoE2 Coach"
REPO = "MONOSUKi/poe2-coach"   # GitHub repo whose releases hold the zip and latest.json

FILES = ["assistant.py", "claude_driver.py", "dashboard.py", "pob_sync.py", "gem_data.py", "cleanup.py", "wait_for_capture.py",
         "requirements.txt", "setup.bat", "start.bat", "README.md", "CLAUDE.md", "version.txt"]
FOLDERS = ["web", "prompts", "python"]
SKIP_PARTS = {"__pycache__"}



def main() -> None:
    DIST.mkdir(exist_ok=True)
    out = DIST / "PoE2-Coach.zip"
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in FILES:
            z.write(BASE / name, f"{ROOT}/{name}")
            count += 1
        for folder in FOLDERS:
            for path in (BASE / folder).rglob("*"):
                if path.is_file() and not SKIP_PARTS & set(path.parts):
                    z.write(path, f"{ROOT}/{path.relative_to(BASE).as_posix()}")
                    count += 1
    version = (BASE / "version.txt").read_text(encoding="utf-8").strip()
    latest = DIST / "latest.json"
    notes_file = BASE / "release-notes.txt"   # one or two lines in Thai about what changed
    notes = notes_file.read_text(encoding="utf-8").strip() if notes_file.exists() else ""
    url = f"https://github.com/{REPO}/releases/download/v{version}/{out.name}"
    latest.write_text(json.dumps({"version": version, "url": url, "notes": notes}, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print(f"{out} ({out.stat().st_size / 1e6:.0f} MB, {count} files), version {version}")
    print(f"{latest} -> {url}")
    print(f"publish: gh release create v{version} {out} {latest} --repo {REPO} --notes-file release-notes.txt")


if __name__ == "__main__":
    main()
