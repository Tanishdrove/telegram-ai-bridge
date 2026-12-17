# telegram-ai-bridge

**Drive the AI coding CLIs on your computer from Telegram.** Send a message from your phone;
the bridge runs it through Claude Code, Gemini CLI, Codex, Aider, Ollama (or any CLI you add)
in your project folder, streams progress back and replies with the result.

- Zero runtime dependencies — Python 3.10+ standard library only
- No inbound ports, no server: it long-polls the Telegram Bot API
- Windows, macOS and Linux, with auto-start scripts for each
- Declarative `backends.json` — add a new AI CLI without touching code
- Live progress with a **Cancel** button, FIFO prompt queue, project bookmarks
- Replies rendered with Telegram formatting (code blocks, inline code, bold, headings)
- One conversation per project and backend: switching projects back and forth keeps `--continue`
- Safe **plan mode** for read-only analysis, one-tap **Git Diff**, scheduled prompts with `/every`
- Send photos, files and voice notes; download results with `/get`
- Allowlist + one-time pairing code + optional `ALLOWED_ROOTS` path jail

## How it works

```mermaid
flowchart LR
    Phone["Telegram app<br/>(your phone)"] -- message / voice / file --> TG["Telegram Bot API"]
    TG -- long poll (HTTPS, outbound only) --> Bridge
    subgraph PC["Your computer"]
        Bridge["telegram-ai-bridge<br/>allowlist · queue · path jail"]
        Bridge -- argv / stdin --> CLI["AI CLI<br/>claude · gemini · codex · aider · ollama · agy"]
        CLI -- stream-json / text --> Bridge
        CLI <--> Repo[("Project folder")]
    end
    Bridge -- progress edits & replies --> TG --> Phone
```

```
 Telegram  <──HTTPS long-poll──  bridge ──spawn──>  AI CLI  ──>  your project
    ▲                              │                  │
    └──── live progress / result ──┴──── stdout ──────┘
```

## Supported AI CLIs

Presets ship in [`backends.json`](backends.json). Install whichever you use and make sure it is on `PATH`.

| Backend | CLI | Prompt via | Output | Continues conversation |
|---|---|---|---|---|
| `claude` | [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | stdin | stream-json (live tool progress) | yes (`--continue`) |
| `agy` | Antigravity CLI | argument | stream-json | yes (`--continue`) |
| `gemini` | [Gemini CLI](https://github.com/google-gemini/gemini-cli) | argument | text | no |
| `codex` | [OpenAI Codex CLI](https://github.com/openai/codex) | argument | text | no |
| `aider` | [Aider](https://aider.chat) | argument | text | no (Aider keeps its own chat history file) |
| `ollama` | [Ollama](https://ollama.com) (`llama3.2`) | stdin | text | no |

Run `telegram-ai-bridge --list-backends` to see which are installed.

## Quick start

1. **Create a bot**: in Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot`, copy the token.
2. **Install**:

   ```bash
   pipx install git+https://github.com/Tanishdrove/telegram-ai-bridge
   # or, from a clone, without installing anything:
   git clone https://github.com/Tanishdrove/telegram-ai-bridge && cd telegram-ai-bridge
   export PYTHONPATH=src            # PowerShell: $env:PYTHONPATH="src"
   ```

3. **Run the setup wizard** in the folder that should hold your config (the *home* folder):

   ```bash
   telegram-ai-bridge --init        # or: python -m telegram_ai_bridge --init
   ```

   It detects installed AI CLIs, asks for the bot token, your default backend, workspace and
   optional `ALLOWED_ROOTS`, then authorises you either with a **one-time pairing code** or your
   numeric user ID (get it from [@userinfobot](https://t.me/userinfobot)). It writes `.env` and `projects.json`.

4. **Start it**:

   ```bash
   telegram-ai-bridge               # or: python -m telegram_ai_bridge
   ```

   If you chose pairing, send `/pair <code>` to your bot. You're the only allowed user from then on.

The home folder defaults to the current directory; override with `--home <dir>` or
`TELEGRAM_AI_BRIDGE_HOME`. It holds `.env`, `projects.json`, `schedules.json`, an optional
`backends.json`, `inbox/` (uploads) and `bridge.log`.

### Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from @BotFather (required) |
| `ALLOWED_TELEGRAM_USER_IDS` | — | Comma-separated numeric user IDs (required unless `PAIRING_CODE` is set) |
| `PAIRING_CODE` | — | One-time code for `/pair`; removed automatically after pairing |
| `DEFAULT_BACKEND` | `claude` | Backend name from `backends.json` |
| `WORKSPACE_DIR` | `.` | Starting working directory (relative to the home folder) |
| `ALLOWED_ROOTS` | empty | Comma-separated folders `/cd`, `/project` and `/get` may use |
| `COMMAND_TIMEOUT_SEC` | `1800` | Kill a run after this many seconds |
| `HOST_LABEL` | empty | Prefix replies and status with `[<label>] ` to tell several machines apart |
| `TRANSCRIBE_API_URL` / `_KEY` / `_MODEL` | empty / empty / `whisper-1` | OpenAI-compatible speech-to-text endpoint for voice notes |

Real environment variables override `.env`. See [`.env.example`](.env.example).

## Telegram commands

| Command | What it does |
|---|---|
| `/start`, `/help` | Show help and quick-action buttons |
| `/status` | Backend, working directory, allowed roots, running task, queue, last run |
| `/backends` | List backends, whether each is on PATH; tap to switch |
| `/backend <name>` | Switch backend |
| `/new` | Start a fresh conversation for the current project and backend |
| `/chats` | List up to 8 recent chats the active CLI saved on this PC for the working directory (Claude Code: `~/.claude/projects/`, Antigravity: `~/.gemini/antigravity/brain/`), with tap-to-resume buttons; also the **Chats** button |
| `/resume <id>` | The next prompt resumes that PC chat (via the backend's `resume_args`, an id prefix is enough); later prompts `--continue` it |
| `/sessions` | Show `SESSION_CONTEXT.md` (or `session.md` / `SESSIONS.md`) and up to 8 recent `.sessions/*.md` files as buttons; also the **Sessions** button |
| `/session <name or #>` | Preview a session file and prepend it once to your next prompt as `Context from <path>:` (no argument: `SESSION_CONTEXT.md`; `0` = pointer, `1..8` = list position). Then send e.g. `continue` |
| `/mode plan` / `/mode edit` | Read-only planning (`plan_args`) or file edits (`edit_args`); also the **Mode** button |
| `/diff` | `git status -s` and `git diff --stat` of the working directory, plus the diff (attached as `changes.diff` if long); also the **Git Diff** button |
| `/every <minutes> <prompt>` | Queue a prompt every N minutes (minimum 1) |
| `/schedules` / `/unschedule <id>` | List / remove scheduled prompts |
| `/cancel` | Kill the running task (whole process tree) |
| `/queue` / `/clearqueue` | Show / drop pending prompts |
| `/projects` | List bookmarks as buttons |
| `/project <name>` | Switch to a bookmark |
| `/project add <name> <path>` | Save a bookmark |
| `/cd <path>` | Change working directory (no argument: show it) |
| `/get <path>` | Download a file (≤ 50 MB) |
| `/pair <code>` | Claim the bot with the one-time pairing code (pairing mode only) |

Any other text is a prompt. Prompts sent while a task runs are queued (FIFO).
**Photos and documents** are saved to `inbox/` and the caption becomes the prompt.
**Voice notes** are transcribed with, in order: `TRANSCRIBE_API_URL`, the
[`faster-whisper`](https://github.com/SYSTRAN/faster-whisper) package
(`pip install faster-whisper`), or the `whisper` CLI. Long output arrives as a summary plus a
Markdown file.

**Sessions** are tracked per working directory *and* backend: after a successful run, the next
prompt in that same project on that same backend continues the conversation, even if you switch
to `/project B` and later return to `/project A`. `/new` only resets the current pair.

**PC chats and session files**: `/resume` and `/session` are one-time and per project + backend;
they are used up by the next *successful* run, so a failed run can simply be retried. Backends
that read the prompt as an argument (not stdin) get a one-line "First read <path>" pointer instead
of the inlined file, to stay within command-line limits.

**Scheduled prompts** are stored in `schedules.json`, survive restarts, and are added to the normal
queue. They run in whichever project, backend and mode is active when they fire. A schedule is
skipped while an identical prompt is still waiting in the queue.

## Adding a custom backend

Add an entry to `backends.json` — either the repo copy, or a `backends.json` in your home folder
(which replaces the bundled list):

```json
{
  "my-llm": {
    "command": "llm",
    "args": ["-m", "gpt-4o-mini"],
    "continue_args": ["--continue"],
    "input_mode": "stdin",
    "output_parser": "text"
  }
}
```

- `args` may contain `{prompt}`; with `"input_mode": "arg"` it is required.
- `"input_mode": "stdin"` pipes the prompt to the CLI and avoids all shell quoting issues.
- `"output_parser": "stream-json"` understands Claude-Code-style NDJSON events and shows live
  tool use; `"text"` relays stdout as-is.
- `continue_args` are appended after a successful run so the next prompt continues the conversation.
- `edit_args` / `plan_args` (optional) are appended in `/mode edit` / `/mode plan`. The `claude`
  and `agy` presets use them for their permission modes. Backends without `plan_args` run with
  their plain `args` in plan mode, so plan mode is only read-only if the CLI supports it.

Then `telegram-ai-bridge --list-backends` and `/backend my-llm`. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Run at login / as a service

All scripts treat the repo root as the home folder unless `TELEGRAM_AI_BRIDGE_HOME` is set.

**Windows** (keeps the PC awake while running, restarts on crash):

```powershell
.\scripts\start-bridge.ps1              # foreground
.\scripts\install-autostart.ps1         # Scheduled Task at logon (hidden window)
Start-ScheduledTask -TaskName TelegramAIBridge
.\scripts\uninstall-autostart.ps1       # remove
```

**Linux** (systemd user service; assumes the clone is at `~/telegram-ai-bridge`):

```bash
mkdir -p ~/.config/systemd/user
cp scripts/telegram-ai-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now telegram-ai-bridge
loginctl enable-linger "$USER"          # keep running after logout
journalctl --user -u telegram-ai-bridge -f
```

**macOS** (launchd agent; `caffeinate` keeps the Mac awake):

```bash
sed "s#__INSTALL_DIR__#$PWD#g" scripts/com.telegram-ai-bridge.plist \
  > ~/Library/LaunchAgents/com.telegram-ai-bridge.plist
launchctl load -w ~/Library/LaunchAgents/com.telegram-ai-bridge.plist
```

Or just run `./scripts/start-bridge.sh` in a terminal (restart loop).

Service managers start with a minimal `PATH`; edit the unit/plist if your AI CLIs live elsewhere.

## Security best practices

The bot can make an AI agent edit and run code on your machine — guard it like SSH access.

- Keep `ALLOWED_TELEGRAM_USER_IDS` to yourself and never add the bot to groups.
- Set `ALLOWED_ROOTS` to the folders you work in. It restricts the bridge's own `/cd`, `/project`
  and `/get`; the AI CLI's file access is governed by that CLI's permission mode, so keep presets
  conservative (e.g. Claude Code `acceptEdits`, not a skip-all-permissions mode).
- Never commit `.env`; revoke a leaked token with @BotFather `/revoke`.
- Run as a normal user, never elevated or as root. Review `bridge.log` for unauthorised attempts.

Details and vulnerability reporting: [SECURITY.md](SECURITY.md).

## Example mobile workflow

```text
You:      /project my-api
Bot:      Switched to my-api (/home/you/code/my-api). Fresh session started.

You:      Run the test suite, fix any failing test, and summarize what changed.
Bot:      Running on claude (0s)...   [Cancel]
          Running on claude (12s) — Running pytest...
          ...
          Fixed 1 failing assertion in tests/test_auth.py. All 42 tests pass.
          [New Session] [Switch Backend] [Mode: Edit]
          [Git Diff] [Projects] [Queue] [Status]

You:      /get pytest-report.txt
Bot:      (attaches pytest-report.txt)
```

## Troubleshooting

- **Bot doesn't reply:** Check `bridge.log` in your home folder. Make sure `TELEGRAM_BOT_TOKEN` is valid and your user ID is in `ALLOWED_TELEGRAM_USER_IDS` (or complete `/pair <code>`).
- **AI CLI not found when running as a service:** `systemd` and `launchd` use a minimal `PATH`. Add the CLI's directory (e.g. `~/.local/bin` or npm global bin) to the service file.
- **Voice notes say transcription isn't configured:** Install `pip install faster-whisper` or set `TRANSCRIBE_API_URL` in `.env`.
- **Laptop went to sleep:** On Windows use `scripts/start-bridge.ps1` (calls `SetThreadExecutionState`); on macOS use the `launchd` plist (`caffeinate`); on Linux disable suspend while plugged in.

## Development

```bash
python -m unittest discover -s tests -v
PYTHONPATH=src python -m telegram_ai_bridge --self-test
```

## License

[MIT](LICENSE)
