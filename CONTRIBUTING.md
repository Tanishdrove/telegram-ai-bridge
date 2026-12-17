# Contributing

Thanks for helping! The project has one hard rule: **standard library only** — no runtime
dependencies. Optional extras (such as `faster-whisper` for voice) must stay optional.

## Adding a new AI backend

Most CLIs need no code at all — just an entry in `backends.json`:

```json
"mycli": {
  "command": "mycli",
  "args": ["run", "--non-interactive", "{prompt}"],
  "continue_args": ["--resume-last"],
  "input_mode": "arg",
  "output_parser": "text"
}
```

| Field | Meaning |
|---|---|
| `command` | Executable name (looked up on `PATH`) or an absolute path. |
| `args` | Arguments. `{prompt}` is replaced with the user's message. |
| `continue_args` | Appended when continuing the previous conversation. `[]` = every prompt is fresh. |
| `edit_args` / `plan_args` | Optional. Appended in `/mode edit` / `/mode plan` (e.g. the CLI's permission mode). |
| `resume_args` | Optional. Used once instead of `continue_args` after `/resume <id>`; must contain `{session_id}` (e.g. `["--resume", "{session_id}"]`). |
| `input_mode` | `"arg"`: prompt substituted into `args` (needs a `{prompt}` placeholder). `"stdin"`: prompt piped on stdin (safest for quoting). |
| `output_parser` | `"stream-json"`: NDJSON events (Claude Code style) with live progress. `"text"`: plain stdout. |

Checklist for a PR that adds a preset:

1. Edit **both** `backends.json` and `src/telegram_ai_bridge/backends.json` (a test checks they match).
2. Make sure the CLI runs non-interactively (no prompts, no TTY required).
3. Add a row to the "Supported AI CLIs" table in `README.md`.
4. Run the tests.

Users can also put a private `backends.json` in their bridge home folder; it replaces the bundled one.

### PC chat discovery (`/chats`, `/resume`)

`/chats` lists chats via `discover_local_chats(backend, cwd)` in `bridge.py`, which knows where
Claude Code (`~/.claude/projects/<encoded cwd>/*.jsonl`) and Antigravity
(`~/.gemini/antigravity/brain/<id>/`) store them. To support another CLI, add a branch there that
returns `[{"id", "mtime", "snippet"}]` newest first, and give the backend `resume_args`.
`/sessions` / `/session` need no per-backend code: they read `SESSION_CONTEXT.md` (or
`session.md` / `SESSIONS.md`) and `.sessions/*.md` in the working directory.

## Running tests

```bash
python -m unittest discover -s tests -v
python -m telegram_ai_bridge --self-test   # with src/ on PYTHONPATH, or after `pip install -e .`
```

CI runs the suite on Linux, macOS and Windows with Python 3.10 and 3.12.

## Submitting a pull request

1. Fork, then create a branch: `git checkout -b feature/my-change`.
2. Keep changes focused and add or update tests for new behaviour.
3. Never commit `.env`, tokens, user IDs, personal paths or logs.
4. Open a PR describing what changed, why, and how you tested it (include the OS).
