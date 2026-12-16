"""Block until assistant.py drops a new capture, print it as JSON, then exit.

Claude Code runs this in the background; when it exits, Claude is woken up with the
question and screenshot path, answers, and starts it again. While it is waiting it
touches captures/watcher.heartbeat so the overlay can show "Claude is listening"; when it
hands captures to Claude it writes "busy ..." there so the app knows Claude is answering.

Usage: python wait_for_capture.py [timeout_seconds]   (0 or omitted = wait forever)
Stdlib only.
"""

import json
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
INBOX = BASE / "captures" / "inbox"
DONE = BASE / "captures" / "done"
HEARTBEAT = BASE / "captures" / "watcher.heartbeat"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    timeout = float(sys.argv[1]) if len(sys.argv) > 1 else 0.0
    INBOX.mkdir(parents=True, exist_ok=True)
    DONE.mkdir(parents=True, exist_ok=True)
    start = time.time()
    last_beat = 0.0
    while True:
        now = time.time()
        if now - last_beat >= 2:
            HEARTBEAT.write_text(str(now), encoding="utf-8")
            last_beat = now
        files = sorted(INBOX.glob("*.json"))
        if files:
            for path in files:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    data = {"error": f"could not read {path.name}: {exc}"}
                path.replace(DONE / path.name)
                print(json.dumps(data, ensure_ascii=False))
            # Claude is now answering; the app shows "busy" (not "not listening") until it restarts us.
            HEARTBEAT.write_text(f"busy {time.time()}", encoding="utf-8")
            return 0
        if timeout and now - start > timeout:
            print("TIMEOUT")
            HEARTBEAT.unlink(missing_ok=True)
            return 2
        time.sleep(0.4)


if __name__ == "__main__":
    sys.exit(main())
