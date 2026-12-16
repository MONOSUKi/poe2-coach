# PoE2 in-game voice assistant

The player plays Path of Exile 2 (Thai client) and asks questions by voice while playing.
`assistant.py` (run via `start.bat`) records the question, transcribes it to Thai text, screenshots the
game, and drops `captures/inbox/<id>.json`. Claude answers with the player's own Claude Code login
(Pro/Max) — no Anthropic API key is used.

**How to answer a capture, what you know about the character, and the reply style are all in
`prompts/answer.md`. Read and follow it in both modes below.**

## Two ways captures get answered
1. **Automatic (default).** `claude_driver.py`, started by the app, runs `claude -p` for each capture with
   `prompts/answer.md` as extra instructions: Sonnet answers, an `advisor` sub-agent on Opus handles
   build-level decisions. A prompt that starts with `[capture]` or `[captures:` is this mode: answer only
   that capture, final message = the words to speak (or `[SILENT]`). Do not start any watcher.
2. **Manual, in an interactive Claude Code session** (config `"claude_mode": "manual"`), when the user
   types "เริ่ม" / "start":
   1. Start the watcher with the Bash tool and `run_in_background: true`:
      `.venv/Scripts/python.exe wait_for_capture.py` (from this folder).
   2. When it exits, its output is one JSON line per capture. Answer as `prompts/answer.md` says.
   3. Write the spoken answer to the capture's `reply_file` with the Write tool (skip it for `[SILENT]`
      events), and in the same message restart the watcher. For a burst of captures, write one reply to the
      last capture's `reply_file`. Longer explanation, if useful, goes in the chat message.
   4. Stop when the user says "หยุด" / "stop" or is taking a break / going to sleep ("พัก", "นอน"), and
      close the app too (`assistant.py` and the `start.bat` window) without being asked.

## Files
- `assistant.py`: hotkeys, recording, Whisper speech-to-text, screenshots, game-log events, overlay, TTS.
- `claude_driver.py`: automatic mode (headless Claude Code).
- `pob_sync.py`: drives Path of Building to import the character, writes `characters/pob-sync.md`.
- `dashboard.py` + `web/`: setup and status window (opens in Edge app mode).
- `characters/`: per-character notes; `README.md` says which one is active. Build goals live in each
  character's file, not here.
- `config.json`: the player's settings (defaults in `assistant.py` DEFAULTS).
