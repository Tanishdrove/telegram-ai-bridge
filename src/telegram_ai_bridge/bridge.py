"""Telegram -> desktop AI CLI bridge.

Zero-dependency (Python stdlib only). Long-polls the Telegram Bot API, so no
inbound ports are required. Only Telegram user IDs in ALLOWED_TELEGRAM_USER_IDS
are served (or the first user who sends the one-time /pair code); everyone else
is ignored and logged.

Backends (claude, gemini, codex, aider, ollama, agy, ...) are declared in
backends.json, so adding a new CLI needs no code changes.
"""

import hmac
import html
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
BUNDLED_BACKENDS = PACKAGE_DIR / "backends.json"
MSG_LIMIT = 3900          # Telegram hard limit is 4096; leave headroom
DOC_THRESHOLD = 15000     # above this, send summary + full output as a file
PROGRESS_INTERVAL = 5     # seconds between live-progress edits (well under Telegram's edit rate limit)
UPLOAD_LIMIT = 50 * 1024 * 1024   # Bot API sendDocument limit
PAIRING_MAX_ATTEMPTS = 5  # wrong /pair codes before pairing is disabled until restart
# cmd.exe metacharacters: unsafe to pass in argv when the CLI is a .cmd/.bat shim
CMD_META = set('&|<>^%"\r\n')
NAME_RE = re.compile(r"^[\w.-]{1,40}$")   # project/backend names; keeps callback_data under 64 bytes
ID_RE = re.compile(r"^[\w-]{1,100}$")     # desktop chat ids passed to the CLI in argv
SESSION_POINTERS = ("SESSION_CONTEXT.md", "session.md", "SESSIONS.md")
SESSION_CONTEXT_LIMIT = 20000             # chars of a session .md inlined into the next prompt
INPUT_MODES = ("arg", "stdin")
OUTPUT_PARSERS = ("stream-json", "text")
DEFAULT_FILE_PROMPT = "Look at the attached file and summarise what it contains."
VOICE_SETUP_HELP = (
    "No speech-to-text engine is available. Set up one of:\n"
    "1) TRANSCRIBE_API_URL (+ TRANSCRIBE_API_KEY, TRANSCRIBE_MODEL) in .env - any "
    "OpenAI-compatible /v1/audio/transcriptions endpoint\n"
    "2) pip install faster-whisper\n"
    "3) the `whisper` CLI on PATH (pip install openai-whisper)\n"
    "Then restart the bridge."
)

log = logging.getLogger("telegram_ai_bridge")


def button(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def grid(names, prefix: str, per_row: int = 3) -> dict:
    names = list(names)
    return {"inline_keyboard": [[button(n, prefix + n) for n in names[i:i + per_row]]
                                for i in range(0, len(names), per_row)]}


def actions_kb(mode: str = "edit") -> dict:
    return {"inline_keyboard": [
        [button("New Session", "new"), button("Switch Backend", "backends"),
         button(f"Mode: {mode.title()}", "mode")],
        [button("Git Diff", "diff"), button("Projects", "projects"),
         button("Queue", "queue"), button("Status", "status")],
        [button("Chats", "chats"), button("Sessions", "sessions")],
    ]}


CANCEL_KB = {"inline_keyboard": [[button("Cancel", "cancel")]]}
MODES = ("edit", "plan")
SCHEDULER_TICK = 20       # seconds between scheduler checks


# --------------------------------------------------------------------------- config

def load_env_file(path: Path) -> dict:
    """Parse a simple KEY=VALUE .env file (comments and blank lines ignored)."""
    values = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        values[key.strip()] = val
    return values


def update_env_file(path: Path, updates: dict) -> None:
    """Set keys in a .env file in place (value None removes the key); other lines are kept."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    out, seen = [], set()
    for line in lines:
        stripped = line.strip()
        key = stripped.partition("=")[0].strip() if "=" in stripped and not stripped.startswith("#") else None
        if key is not None and key in updates:
            seen.add(key)
            if updates[key] is not None:
                out.append(f"{key}={updates[key]}")
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in seen and v is not None]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)  # holds the bot token
    except OSError:
        pass


def parse_backends(data) -> dict:
    """Validate a backends.json mapping and fill defaults; raises ValueError."""
    if not isinstance(data, dict) or not data:
        raise ValueError("backends.json must be a non-empty JSON object")
    out = {}
    for name, spec in data.items():
        if not NAME_RE.match(name):
            raise ValueError(f"backend name {name!r} must match {NAME_RE.pattern}")
        if not isinstance(spec, dict) or not isinstance(spec.get("command"), str) or not spec["command"]:
            raise ValueError(f"backend {name}: 'command' must be a non-empty string")
        lists = {k: spec.get(k, []) for k in ("args", "continue_args", "edit_args", "plan_args", "resume_args")}
        for key, val in lists.items():
            if not isinstance(val, list) or not all(isinstance(a, str) for a in val):
                raise ValueError(f"backend {name}: '{key}' must be a list of strings")
        if lists["resume_args"] and not any("{session_id}" in a for a in lists["resume_args"]):
            raise ValueError(f"backend {name}: 'resume_args' needs a '{{session_id}}' placeholder")
        args = lists["args"]
        mode = spec.get("input_mode", "arg")
        parser = spec.get("output_parser", "text")
        if mode not in INPUT_MODES:
            raise ValueError(f"backend {name}: input_mode must be one of {INPUT_MODES}")
        if parser not in OUTPUT_PARSERS:
            raise ValueError(f"backend {name}: output_parser must be one of {OUTPUT_PARSERS}")
        if mode == "arg" and not any("{prompt}" in a for a in args):
            raise ValueError(f"backend {name}: input_mode 'arg' needs a '{{prompt}}' placeholder in args")
        out[name] = {"command": spec["command"], **lists, "input_mode": mode, "output_parser": parser}
    return out


def backends_path(home: Path) -> Path:
    """A backends.json in the home folder overrides the bundled default."""
    local = home / "backends.json"
    return local if local.is_file() else BUNDLED_BACKENDS


def load_backends(home: Path) -> dict:
    path = backends_path(home)
    try:
        return parse_backends(json.loads(path.read_text(encoding="utf-8")))
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None


def to_abs(path: str, base: Path) -> Path:
    p = Path(path.strip().strip('"')).expanduser()
    return (p if p.is_absolute() else base / p).resolve()


def parse_roots(value: str, base: Path) -> list:
    """ALLOWED_ROOTS: comma-separated directories; empty means no restriction."""
    return [to_abs(p, base) for p in (value or "").split(",") if p.strip()]


def within_roots(path: Path, roots: list) -> bool:
    """True if path (symlinks resolved) is inside one of roots, or roots is empty."""
    if not roots:
        return True
    p = Path(path).resolve()
    return any(p.is_relative_to(r) for r in roots)


def parse_config(env: dict, backends: dict, home: Path) -> dict:
    """Validate settings from a mapping; raises ValueError with a readable message."""
    get = lambda k, d="": (env.get(k) or d).strip()  # noqa: E731
    token = get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN is not set (run --init or see .env.example)")
    try:
        allowed = {int(x) for x in get("ALLOWED_TELEGRAM_USER_IDS").split(",") if x.strip()}
    except ValueError:
        raise ValueError("ALLOWED_TELEGRAM_USER_IDS must be comma-separated integers") from None
    pairing_code = get("PAIRING_CODE")
    if not allowed and not pairing_code:
        raise ValueError("ALLOWED_TELEGRAM_USER_IDS is required - refusing to run open to everyone "
                         "(run --init to set up a one-time pairing code)")
    backend = get("DEFAULT_BACKEND", "claude")
    if backend not in backends:
        raise ValueError(f"DEFAULT_BACKEND {backend!r} is not in backends.json ({', '.join(backends)})")
    workspace = to_abs(get("WORKSPACE_DIR", "."), home)
    if not workspace.is_dir():
        raise ValueError(f"WORKSPACE_DIR does not exist: {workspace}")
    roots = parse_roots(get("ALLOWED_ROOTS"), home)
    if not within_roots(workspace, roots):
        raise ValueError(f"WORKSPACE_DIR {workspace} is outside ALLOWED_ROOTS")
    try:
        timeout = int(get("COMMAND_TIMEOUT_SEC", "1800"))
    except ValueError:
        raise ValueError("COMMAND_TIMEOUT_SEC must be an integer") from None
    if timeout <= 0:
        raise ValueError("COMMAND_TIMEOUT_SEC must be positive")
    return {
        "home": home,
        "token": token,
        "allowed": allowed,
        "pairing_code": "" if allowed else pairing_code,
        "backend": backend,
        "workspace": workspace,
        "roots": roots,
        "timeout": timeout,
        "transcribe_url": get("TRANSCRIBE_API_URL"),
        "transcribe_key": get("TRANSCRIBE_API_KEY"),
        "transcribe_model": get("TRANSCRIBE_MODEL", "whisper-1"),
        "host_label": get("HOST_LABEL"),
    }


def load_projects(path: Path, workspace: Path) -> dict:
    """Read bookmarks, creating the file with {"default": workspace} on first run."""
    if not path.is_file():
        save_projects({"default": str(workspace)}, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def save_projects(projects: dict, path: Path) -> None:
    path.write_text(json.dumps(projects, indent=2) + "\n", encoding="utf-8")


def load_schedules(path: Path) -> list:
    """[{id, chat_id, minutes, prompt, next}]; a missing file means no schedules."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def save_schedules(schedules: list, path: Path) -> None:
    path.write_text(json.dumps(schedules, indent=2) + "\n", encoding="utf-8")


def generate_pairing_code() -> str:
    return secrets.token_hex(4).upper()


def verify_pairing_code(given: str, expected: str) -> bool:
    """Constant-time, case-insensitive comparison; an empty expected code never matches."""
    if not expected or not given:
        return False
    return hmac.compare_digest(given.strip().upper().encode(), expected.strip().upper().encode())


# --------------------------------------------------------------------------- helpers

def chunk_text(text: str, limit: int = MSG_LIMIT) -> list:
    """Split text into <= limit chunks, breaking on line boundaries where possible."""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # a single overlong line: hard split
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current.strip():
        chunks.append(current)
    return chunks or ["(empty output)"]


def popen_kwargs() -> dict:
    """Own process group on POSIX (so kill_tree reaches children); no console window on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def kill_tree(proc: subprocess.Popen, grace: float = 5.0) -> None:
    """Kill a process and its children (CLI shims spawn node/child processes)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)  # stragglers that ignored SIGTERM
    except ProcessLookupError:
        pass


def build_command(spec: dict, prompt: str, continue_session: bool = False, mode: str = "edit",
                  resume_id: str | None = None) -> tuple:
    """Return (argv, stdin_text) for a backend spec; mode adds edit_args or plan_args (if any).

    resume_id (with resume_args defined) resumes that specific chat instead of continue_args.
    """
    exe = shutil.which(spec["command"]) or spec["command"]
    if spec["input_mode"] == "arg":
        if exe.lower().endswith((".cmd", ".bat")) and CMD_META & set(prompt):
            raise ValueError("Prompt contains characters (& | < > ^ % \" or newlines) that are unsafe "
                             f"to pass to the {spec['command']} .cmd shim. Rephrase it, or use a backend "
                             "with input_mode 'stdin'.")
        args = [a.replace("{prompt}", prompt) for a in spec["args"]]
    else:
        args = list(spec["args"])
    args += spec.get(f"{mode}_args", [])
    if resume_id and spec.get("resume_args"):
        args += [a.replace("{session_id}", resume_id) for a in spec["resume_args"]]
    elif continue_session:
        args += spec["continue_args"]
    return [exe, *args], (prompt if spec["input_mode"] == "stdin" else None)


def first_user_text(path: Path) -> str:
    """Text of the first real user message in a Claude Code .jsonl transcript ('' if none)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or ev.get("type") != "user" or ev.get("isMeta"):
                    continue
                msg = ev.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):  # skip tool_result-only turns
                    content = " ".join(str(b.get("text") or "") for b in content
                                       if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(content, str) and content.strip():
                    return content
    except OSError:
        pass
    return ""


def discover_local_chats(backend: str, cwd: Path, limit: int = 8) -> list:
    """Recent chats the backend's desktop CLI saved on this PC: [{id, mtime, snippet}], newest first.

    Knows Claude Code (~/.claude/projects/<encoded cwd>/*.jsonl) and Antigravity
    (~/.gemini/antigravity/brain/<id>/); other backends return [].
    """
    mtime = lambda p: p.stat().st_mtime  # noqa: E731
    if backend == "claude":
        root = Path.home() / ".claude" / "projects"
        resolved = str(Path(cwd).resolve())
        # Claude Code replaces path separators (and other non-alphanumerics) with "-"; drive case varies
        names = {re.sub(r"[:\\/.]", "-", resolved).lower(), re.sub(r"[^A-Za-z0-9]", "-", resolved).lower()}
        dirs = [d for d in root.iterdir() if d.is_dir() and d.name.lower() in names] if root.is_dir() else []
        files = sorted((f for d in dirs for f in d.glob("*.jsonl")), key=mtime, reverse=True)[:limit]
        return [{"id": f.stem, "mtime": mtime(f), "snippet": snippet(first_user_text(f), 60)} for f in files]
    if backend == "agy":
        # shortcut: brain/ is not split per workspace, so this lists all recent agy chats
        root = Path.home() / ".gemini" / "antigravity" / "brain"
        dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=mtime, reverse=True) if root.is_dir() else []
        out = []
        for d in dirs[:limit]:
            md = d / "task.md" if (d / "task.md").is_file() else next(iter(sorted(d.glob("*.md"))), None)
            lines = md.read_text(encoding="utf-8", errors="replace").splitlines() if md else []
            title = next((ln.lstrip("#-*> ").strip() for ln in lines if ln.strip()), "")
            out.append({"id": d.name, "mtime": mtime(d), "snippet": snippet(title, 60)})
        return out
    return []


def safe_filename(name: str) -> str:
    """Strip directories and odd characters from an untrusted filename."""
    cleaned = re.sub(r"[^\w.-]", "_", Path(name or "file").name).strip("._")
    return cleaned[:100] or "file"


def multipart(fields: dict, files: dict) -> tuple:
    """Build a multipart/form-data body. files: {field: (filename, bytes, content_type)}."""
    boundary = uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        out += [f"--{boundary}".encode(),
                f'Content-Disposition: form-data; name="{name}"'.encode(), b"",
                str(value).encode("utf-8")]
    for name, (filename, data, ctype) in files.items():
        filename = filename.replace('"', "_").replace("\r", "").replace("\n", "")
        out += [f"--{boundary}".encode(),
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'.encode("utf-8"),
                f"Content-Type: {ctype}".encode(), b"", data]
    out += [f"--{boundary}--".encode(), b""]
    return b"\r\n".join(out), f"multipart/form-data; boundary={boundary}"


def drain_queue(q: queue.Queue) -> int:
    """Remove all pending items; return how many were dropped."""
    n = 0
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            return n
        n += 1


MD_TOKEN_RE = re.compile(r"```(?:[^\n`]*\n)?(.*?)```|`([^`\n]+)`", re.S)
MD_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
MD_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$", re.M)


def markdown_to_telegram_html(text: str) -> str:
    """Render the common AI Markdown subset (fences, `code`, **bold**, # headings) as Telegram HTML.

    Everything else is HTML-escaped, so the result is always well-formed; an unclosed fence
    (e.g. split across chunks) simply stays literal text.
    """
    def prose(s: str) -> str:
        s = html.escape(s, quote=False)
        return MD_HEADING_RE.sub(r"<b>\1</b>", MD_BOLD_RE.sub(r"<b>\1</b>", s))

    out, pos = [], 0
    for m in MD_TOKEN_RE.finditer(text):
        out.append(prose(text[pos:m.start()]))
        if m.group(2) is None:
            out.append(f"<pre><code>{html.escape(m.group(1).rstrip(chr(10)), quote=False)}</code></pre>")
        else:
            out.append(f"<code>{html.escape(m.group(2), quote=False)}</code>")
        pos = m.end()
    out.append(prose(text[pos:]))
    return "".join(out)


def snippet(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


class StreamState:
    """Accumulates NDJSON events from `--output-format stream-json`.

    Understands Claude Code events (system/assistant/user/result) and degrades to
    generic keys (result/text/content) for other CLIs; non-JSON lines are kept as raw text.
    """

    def __init__(self):
        self.result = None
        self.is_error = False
        self.texts = []
        self.raw = []
        self.latest = "starting..."

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            self.raw.append(line)
            self.latest = line
            return
        etype = str(ev.get("type", ""))
        if isinstance(ev.get("result"), str):
            self.result = ev["result"]
            self.is_error = bool(ev.get("is_error")) or ev.get("subtype", "success") != "success"
            self.latest = "finishing..."
            return
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else ev.get("content", ev.get("text"))
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text" and block.get("text") and etype != "user":
                    self.texts.append(block["text"])
                    self.latest = block["text"]
                elif kind == "tool_use":
                    self.latest = f"tool: {block.get('name', '?')}"
            return
        if etype:
            self.latest = f"{etype} {ev.get('subtype', '')}".strip()

    def final_text(self) -> str:
        if self.result:
            return self.result
        if self.texts:
            return "\n\n".join(self.texts)
        return "\n".join(self.raw)


class TextState:
    """Plain-text output: keep everything verbatim, show the last non-empty line as progress."""

    def __init__(self):
        self.lines = []
        self.is_error = False
        self.latest = "starting..."

    def feed(self, line: str) -> None:
        self.lines.append(line)
        if line.strip():
            self.latest = line.strip()

    def final_text(self) -> str:
        return "".join(self.lines).strip()


def make_parser(name: str):
    return StreamState() if name == "stream-json" else TextState()


# --------------------------------------------------------------------------- telegram

class TelegramError(RuntimeError):
    def __init__(self, message: str, retry_after=None, code=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.code = code


class Telegram:
    """Minimal Telegram Bot API client using urllib."""

    def __init__(self, token: str):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}/"

    def _post(self, method: str, data: bytes, ctype: str, timeout: int):
        req = urllib.request.Request(self.base + method, data=data, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:  # 4xx/5xx still carry a JSON body (e.g. 429 retry_after)
            try:
                body = json.loads(e.read().decode("utf-8"))
            except ValueError:
                raise TelegramError(f"{method} HTTP {e.code}", code=e.code) from None
        if not body.get("ok"):
            raise TelegramError(f"{method} failed: {body.get('description')}",
                                (body.get("parameters") or {}).get("retry_after"), body.get("error_code"))
        return body["result"]

    def call(self, method: str, http_timeout: int = 60, **params):
        """POST JSON to a Bot API method and return its `result`."""
        return self._post(method, json.dumps(params).encode("utf-8"), "application/json", http_timeout)

    def call_text(self, method: str, params: dict, parse_mode=None, timeout: int = 60):
        """Call a text method; with parse_mode="HTML" render params["text"] from Markdown and
        resend it as plain text if Telegram rejects the formatting (HTTP 400)."""
        if parse_mode == "HTML":
            try:
                return self.call(method, timeout, **{
                    **params, "parse_mode": "HTML", "text": markdown_to_telegram_html(params["text"])})
            except TelegramError as e:
                if e.code != 400 or "not modified" in str(e):
                    raise
                log.info("%s rejected HTML (%s); resending as plain text", method, e)
        return self.call(method, timeout, **params)

    def send(self, chat_id: int, text: str, markup: dict = None, parse_mode: str = None):
        """Send text in safe chunks; markup goes on the last chunk. Returns last message or None.

        parse_mode="HTML" treats text as Markdown and renders each chunk separately, so a
        chunk boundary can never leave an open tag.
        """
        parts = chunk_text(text)
        last = None
        for i, part in enumerate(parts):
            params = {"chat_id": chat_id, "text": part}
            if markup and i == len(parts) - 1:
                params["reply_markup"] = markup
            for attempt in (1, 2):
                try:
                    last = self.call_text("sendMessage", params, parse_mode)
                    break
                except TelegramError as e:
                    if e.retry_after and attempt == 1:
                        time.sleep(e.retry_after)
                        continue
                    log.warning("sendMessage failed: %s", e)
                    break
                except Exception:
                    log.exception("sendMessage failed")
                    break
        return last

    def edit(self, chat_id: int, message_id: int, text: str, markup: dict = None, parse_mode: str = None) -> None:
        """Edit a message in place; raises TelegramError (caller decides on retry_after)."""
        params = {"chat_id": chat_id, "message_id": message_id, "text": text[:MSG_LIMIT]}
        if markup:
            params["reply_markup"] = markup
        try:
            self.call_text("editMessageText", params, parse_mode, timeout=20)
        except TelegramError as e:
            if "not modified" not in str(e):
                raise

    def send_file(self, chat_id: int, filename: str, data: bytes, caption: str = "") -> bool:
        """Upload a document via multipart/form-data."""
        body, ctype = multipart({"chat_id": chat_id, "caption": caption[:1000]},
                                {"document": (filename, data, "application/octet-stream")})
        try:
            self._post("sendDocument", body, ctype, timeout=300)
            return True
        except Exception:
            log.exception("sendDocument failed")
            self.send(chat_id, "Failed to upload file; check bridge.log.")
            return False

    def download(self, file_id: str, dest: Path) -> Path:
        """getFile + download to dest (bots can fetch files up to 20 MB)."""
        info = self.call("getFile", file_id=file_id)
        url = f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}"
        with urllib.request.urlopen(url, timeout=300) as resp, open(dest, "wb") as f:
            shutil.copyfileobj(resp, f)
        return dest


# --------------------------------------------------------------------------- transcription

def transcribe(path: Path, cfg: dict) -> tuple:
    """Return (text, engine) or (None, error_summary) if no engine works."""
    errors = []
    if cfg.get("transcribe_url"):
        try:
            body, ctype = multipart({"model": cfg["transcribe_model"]},
                                    {"file": (path.name, path.read_bytes(), "application/octet-stream")})
            headers = {"Content-Type": ctype}
            if cfg.get("transcribe_key"):
                headers["Authorization"] = f"Bearer {cfg['transcribe_key']}"
            req = urllib.request.Request(cfg["transcribe_url"], data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read().decode("utf-8"))["text"].strip(), "api"
        except Exception as e:
            errors.append(f"api: {e}")
    try:
        import faster_whisper  # optional dependency
    except ImportError:
        pass
    else:
        try:
            # shortcut: model reloads per note and size is fixed at "base"; cache/config it if latency matters
            model = faster_whisper.WhisperModel("base", device="auto", compute_type="int8")
            segments, _ = model.transcribe(str(path))
            return " ".join(s.text.strip() for s in segments).strip(), "faster-whisper"
        except Exception as e:
            errors.append(f"faster-whisper: {e}")
    exe = shutil.which("whisper")
    if exe:
        try:
            subprocess.run([exe, str(path), "--model", "base", "--output_format", "txt",
                            "--output_dir", str(path.parent)],
                           capture_output=True, timeout=900, check=True, **popen_kwargs())
            return path.with_suffix(".txt").read_text(encoding="utf-8").strip(), "whisper-cli"
        except Exception as e:
            errors.append(f"whisper-cli: {e}")
    return None, "; ".join(errors)


# --------------------------------------------------------------------------- bridge

class Bridge:
    """Holds runtime state and dispatches Telegram updates."""

    def __init__(self, cfg: dict, backends: dict):
        self.cfg = cfg
        self.backends = backends
        self.home = Path(cfg["home"])
        self.inbox = self.home / "inbox"
        self.projects_file = self.home / "projects.json"
        self.env_file = self.home / ".env"
        self.tg = Telegram(cfg["token"])
        self.backend = cfg["backend"]
        self.cwd = cfg["workspace"]
        self.sessions = set()          # (cwd, backend) pairs whose next prompt continues the CLI session
        self.pending_resume = {}       # (cwd, backend) -> desktop chat id the next prompt resumes (/resume)
        self.session_prefix = {}       # (cwd, backend) -> one-time context prepended to the next prompt (/session)
        self.mode = "edit"
        self.tag = f"[{cfg['host_label']}] " if cfg.get("host_label") else ""
        self.schedules_file = self.home / "schedules.json"
        self.sched_lock = threading.Lock()
        self.pairing_attempts = 0
        self.proc = None
        self.kill_reason = None        # "cancelled" / "timeout" for the active run
        self.lock = threading.Lock()   # guards self.proc / running state
        self.running = False
        self.current = ""
        self.last_run = "none yet"
        self.queue = queue.Queue()

    def projects(self) -> dict:
        return load_projects(self.projects_file, self.cfg["workspace"])

    @property
    def continue_session(self) -> bool:
        """Whether the active (cwd, backend) pair continues its previous CLI session."""
        return (str(self.cwd), self.backend) in self.sessions

    @continue_session.setter
    def continue_session(self, value: bool) -> None:
        key = (str(self.cwd), self.backend)
        if value:
            self.sessions.add(key)
        else:
            self.sessions.discard(key)

    def session_note(self) -> str:
        return "Continuing this project's previous session." if self.continue_session \
            else "Next prompt starts a fresh session."

    # ---- pairing / auth

    def pairing_active(self) -> bool:
        return (not self.cfg["allowed"] and bool(self.cfg["pairing_code"])
                and self.pairing_attempts < PAIRING_MAX_ATTEMPTS)

    def cmd_pair(self, chat_id: int, user: dict, code: str) -> None:
        if not verify_pairing_code(code, self.cfg["pairing_code"]):
            self.pairing_attempts += 1
            log.warning("Wrong pairing code from id=%s username=%s (%d/%d)", user.get("id"),
                        user.get("username"), self.pairing_attempts, PAIRING_MAX_ATTEMPTS)
            if not self.pairing_active():
                log.warning("Pairing disabled after too many attempts; restart the bridge to retry")
            self.tg.send(chat_id, "Wrong pairing code.")
            return
        uid = int(user["id"])
        self.cfg["allowed"] = {uid}
        self.cfg["pairing_code"] = ""
        update_env_file(self.env_file, {"ALLOWED_TELEGRAM_USER_IDS": str(uid), "PAIRING_CODE": None})
        os.environ.pop("PAIRING_CODE", None)
        log.info("Paired Telegram user id=%s username=%s", uid, user.get("username"))
        self.tg.send(chat_id, f"Paired! Your user ID {uid} is now the only allowed user.", actions_kb(self.mode))

    def authorized(self, user: dict, what: str) -> bool:
        if user.get("id") in self.cfg["allowed"]:
            return True
        log.warning("Unauthorized %s from id=%s username=%s", what, user.get("id"), user.get("username"))
        return False

    # ---- queue

    def enqueue(self, chat_id: int, prompt: str) -> None:
        with self.lock:
            busy = self.running or not self.queue.empty()
            self.queue.put((chat_id, prompt))
            pos = self.queue.qsize()
        if busy:
            self.tg.send(chat_id, f"Queued at #{pos}. /queue to view, /clearqueue to drop pending.")

    def worker(self) -> None:
        while True:
            chat_id, prompt = self.queue.get()
            with self.lock:
                self.running = True
                self.current = prompt
            try:
                self.run_prompt(chat_id, prompt)
            except Exception:
                log.exception("worker: run_prompt crashed")
            finally:
                with self.lock:
                    self.running = False
                    self.current = ""

    # ---- update handling

    def handle(self, msg: dict) -> None:
        """Route one incoming message."""
        chat_id = msg["chat"]["id"]
        user = msg.get("from", {})
        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()  # strip /cmd@BotName
        if cmd == "/pair":
            if self.pairing_active():
                self.cmd_pair(chat_id, user, arg)
            elif user.get("id") in self.cfg["allowed"]:
                self.tg.send(chat_id, "Already paired.")
            return
        if not self.authorized(user, f"message {text[:100]!r}"):
            return
        if any(k in msg for k in ("photo", "document", "voice", "audio")):
            threading.Thread(target=self.handle_media, args=(chat_id, msg), daemon=True).start()
            return
        if not text:
            return
        if text.startswith("/"):
            handler = {
                "/start": self.cmd_help, "/help": self.cmd_help, "/status": self.cmd_status,
                "/backends": self.cmd_backends, "/backend": self.cmd_backend, "/new": self.cmd_new,
                "/cancel": self.cmd_cancel, "/cd": self.cmd_cd, "/get": self.cmd_get,
                "/projects": self.cmd_projects, "/project": self.cmd_project,
                "/queue": self.cmd_queue, "/clearqueue": self.cmd_clearqueue,
                "/diff": self.cmd_diff, "/mode": self.cmd_mode, "/every": self.cmd_every,
                "/schedules": self.cmd_schedules, "/unschedule": self.cmd_unschedule,
                "/chats": self.cmd_chats, "/resume": self.cmd_resume,
                "/sessions": self.cmd_sessions, "/session": self.cmd_session,
            }.get(cmd)
            if handler:
                handler(chat_id, arg.strip())
            else:
                self.tg.send(chat_id, f"Unknown command {cmd}. Send /help.")
            return
        self.enqueue(chat_id, text)

    def handle_callback(self, cq: dict) -> None:
        """Handle an inline-button tap."""
        try:
            self.tg.call("answerCallbackQuery", http_timeout=15, callback_query_id=cq["id"])
        except Exception:
            log.debug("answerCallbackQuery failed", exc_info=True)
        if not self.authorized(cq.get("from", {}), f"callback {cq.get('data')!r}"):
            return
        chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
        data = cq.get("data") or ""
        if chat_id is None:
            return
        if data.startswith("proj:"):
            self.switch_project(chat_id, data[5:])
        elif data.startswith("be:"):
            self.cmd_backend(chat_id, data[3:])
        elif data.startswith("cb:resume:"):
            self.cmd_resume(chat_id, data[10:])
        elif data.startswith("cb:sess:"):
            self.cmd_session(chat_id, data[8:])
        else:
            handler = {
                "new": self.cmd_new, "status": self.cmd_status, "projects": self.cmd_projects,
                "backends": self.cmd_backends, "queue": self.cmd_queue, "cancel": self.cmd_cancel,
                "diff": self.cmd_diff, "chats": self.cmd_chats, "sessions": self.cmd_sessions,
                "mode": lambda c, _: self.cmd_mode(c, "plan" if self.mode == "edit" else "edit"),
            }.get(data)
            if handler:
                handler(chat_id, "")

    def handle_media(self, chat_id: int, msg: dict) -> None:
        """Download photo/document/voice/audio into inbox/ and queue a prompt."""
        try:
            self.inbox.mkdir(exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            if "photo" in msg:
                file_id, name = msg["photo"][-1]["file_id"], "photo.jpg"
            else:
                kind = next(k for k in ("document", "voice", "audio") if k in msg)
                obj = msg[kind]
                ext = {"voice": ".ogg", "audio": ".mp3"}.get(kind, "")
                file_id, name = obj["file_id"], obj.get("file_name") or f"{kind}{ext}"
            path = self.tg.download(file_id, self.inbox / f"{stamp}_{safe_filename(name)}")
        except Exception as e:
            log.exception("download failed")
            self.tg.send(chat_id, f"Could not download the file (bots can only fetch <= 20 MB): {e}")
            return
        log.info("Saved upload to %s", path)
        if "voice" in msg or "audio" in msg:
            self.tg.send(chat_id, f"Voice note saved: {path}\nTranscribing...")
            text, info = transcribe(path, self.cfg)
            if not text:
                detail = f"\n\nErrors: {info}" if info else ""
                self.tg.send(chat_id, f"{VOICE_SETUP_HELP}\n\nAudio saved at: {path}{detail}")
                return
            self.tg.send(chat_id, f"Heard ({info}):\n{text}")
            self.enqueue(chat_id, text)
            return
        caption = (msg.get("caption") or "").strip() or DEFAULT_FILE_PROMPT
        # single line so it also passes the .cmd-shim newline guard
        self.enqueue(chat_id, f"{caption} (Attached file saved at: {path})")

    # ---- commands

    def cmd_help(self, chat_id, _arg):
        self.tg.send(chat_id, (
            f"{self.tag}Telegram AI bridge\n"
            f"Backend: {self.backend}\nWorkspace: {self.cwd}\nMode: {self.mode}\n\n"
            "Commands:\n"
            "/status - backend, workspace, running task, queue\n"
            "/backends - list AI CLIs; /backend <name> - switch\n"
            "/new - fresh conversation for this project + backend\n"
            "/chats - recent chats on this PC; /resume <id> - continue one\n"
            "/sessions - SESSION_CONTEXT.md + .sessions/*.md; /session <name|#> - load one as context\n"
            "/mode plan|edit - read-only planning or file edits\n"
            "/diff - git status and diff of the working directory\n"
            "/every <minutes> <prompt> - repeat a prompt; /schedules; /unschedule <id>\n"
            "/cancel - stop the running task\n"
            "/queue - show pending prompts; /clearqueue - drop them\n"
            "/cd <path> - change working directory\n"
            "/projects - list bookmarks; /project <name> - switch\n"
            "/project add <name> <path> - save a bookmark\n"
            "/get <path> - download a file (<= 50 MB)\n"
            "Text, photos, files and voice notes are sent as prompts."
        ), actions_kb(self.mode))

    def cmd_status(self, chat_id, _arg):
        running = f"yes - {self.current[:80]!r}" if self.running else "no"
        roots = ", ".join(map(str, self.cfg["roots"])) or "(unrestricted)"
        if not self.backends[self.backend]["continue_args"]:
            session = "n/a (backend has no continue_args; every prompt is fresh)"
        else:
            session = "yes" if self.continue_session else "no (fresh)"
        self.tg.send(chat_id, (
            f"{self.tag}Backend: {self.backend}\nWorkspace: {self.cwd}\nAllowed roots: {roots}\n"
            f"Mode: {self.mode}\nRunning: {running}\nQueued: {self.queue.qsize()}\n"
            f"Schedules: {len(load_schedules(self.schedules_file))}\n"
            f"Continue session: {session}\nLast run: {self.last_run}"
        ), actions_kb(self.mode))

    def cmd_backends(self, chat_id, _arg):
        lines = [f"{'*' if n == self.backend else '-'} {n} ({s['command']}): "
                 f"{'found' if shutil.which(s['command']) else 'NOT on PATH'}"
                 for n, s in self.backends.items()]
        self.tg.send(chat_id, "Backends (* = active):\n" + "\n".join(lines) +
                     "\n\n/backend <name> or tap to switch.", grid(self.backends, "be:"))

    def cmd_backend(self, chat_id, arg):
        if not arg:
            self.cmd_backends(chat_id, "")
            return
        if arg not in self.backends:
            self.tg.send(chat_id, f"Unknown backend {arg!r}. Available: {', '.join(self.backends)}")
            return
        self.backend = arg  # sessions are keyed by (cwd, backend), so each CLI keeps its own history
        self.tg.send(chat_id, f"Backend set to {self.backend}. {self.session_note()}")

    def cmd_new(self, chat_id, _arg):
        self.continue_session = False
        self.pending_resume.pop((str(self.cwd), self.backend), None)
        self.tg.send(chat_id, f"Next prompt starts a fresh {self.backend} session in {self.cwd}.")

    # ---- desktop chats / session files

    def cmd_chats(self, chat_id, _arg):
        if not self.backends[self.backend]["resume_args"]:
            self.tg.send(chat_id, f"{self.backend} has no resume_args in backends.json, so its PC chats "
                                  "cannot be resumed.")
            return
        chats = discover_local_chats(self.backend, self.cwd)
        if not chats:
            self.tg.send(chat_id, f"No {self.backend} chats found on this PC for {self.cwd}.")
            return
        stamp = lambda c: time.strftime("%Y-%m-%d %H:%M", time.localtime(c["mtime"]))  # noqa: E731
        lines = [f"{i}. {stamp(c)} [{c['id'][:8]}] {c['snippet'] or '(no text)'}" for i, c in enumerate(chats, 1)]
        kb = {"inline_keyboard": [[button(f"{i}. {(c['snippet'] or c['id'])[:30]}", "cb:resume:" + c["id"][:8])]
                                  for i, c in enumerate(chats, 1)]}
        self.tg.send(chat_id, f"{self.tag}Recent {self.backend} chats in {self.cwd}:\n" + "\n".join(lines)
                     + "\n\nTap one, or /resume <id>, to continue it with your next prompt.", kb)

    def cmd_resume(self, chat_id, arg):
        if not arg:
            self.cmd_chats(chat_id, "")
            return
        if not self.backends[self.backend]["resume_args"]:
            self.cmd_chats(chat_id, "")  # explains that this backend cannot resume
            return
        matches = {c["id"] for c in discover_local_chats(self.backend, self.cwd, limit=50) if c["id"].startswith(arg)}
        if len(matches) > 1:
            self.tg.send(chat_id, f"{arg!r} matches {len(matches)} chats; send more of the id.")
            return
        sid = matches.pop() if matches else arg  # unknown ids go to the CLI as typed
        if not ID_RE.match(sid):
            self.tg.send(chat_id, f"Invalid chat id {arg!r}. Send /chats.")
            return
        self.pending_resume[(str(self.cwd), self.backend)] = sid
        self.tg.send(chat_id, f"Next prompt resumes {self.backend} chat {sid} in {self.cwd}; "
                              "later prompts continue it.")

    def session_files(self) -> tuple:
        """(pointer file or None, newest-first .sessions/*.md) in the working directory."""
        pointer = next((self.cwd / n for n in SESSION_POINTERS if (self.cwd / n).is_file()), None)
        files = sorted((self.cwd / ".sessions").glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        return pointer, files

    def cmd_sessions(self, chat_id, _arg):
        pointer, files = self.session_files()
        files = files[:8]
        if not pointer and not files:
            self.tg.send(chat_id, f"No {' / '.join(SESSION_POINTERS)} or .sessions/*.md in {self.cwd}.")
            return
        text = f"{self.tag}Session files in {self.cwd}:\n"
        if pointer:
            text += f"\n{pointer.name}:\n{pointer.read_text(encoding='utf-8', errors='replace')[:800].strip()}\n"
        text += "".join(f"\n{i}. {f.stem} ({time.strftime('%Y-%m-%d %H:%M', time.localtime(f.stat().st_mtime))})"
                        for i, f in enumerate(files, 1))
        rows = [[button(pointer.name, "cb:sess:0")]] if pointer else []
        rows += [[button(f"{i}. {f.stem[:40]}", f"cb:sess:{i}")] for i, f in enumerate(files, 1)]
        self.tg.send(chat_id, text + "\n\nTap one, or /session <name|#>, to load it as context for your next prompt.",
                     {"inline_keyboard": rows})

    def cmd_session(self, chat_id, arg):
        pointer, files = self.session_files()
        arg = arg.strip().lower().removesuffix(".md")
        if arg.isdigit():
            i = int(arg)
            path = pointer if i == 0 else (files[i - 1] if i <= min(len(files), 8) else None)
        elif not arg or arg in {n.lower().removesuffix(".md") for n in SESSION_POINTERS}:
            path = pointer
        else:
            exact = [f for f in files if f.stem.lower() == arg]
            found = [f for f in files if arg in f.stem.lower()]
            path = exact[0] if exact else (found[0] if len(found) == 1 else None)
            if not exact and len(found) > 1:
                self.tg.send(chat_id, f"{arg!r} matches: " + ", ".join(f.stem for f in found[:10]))
                return
        if path is None:
            self.tg.send(chat_id, f"No session file {arg!r} in {self.cwd}. Send /sessions.")
            return
        if not self.allowed_path(chat_id, path):  # a symlinked .md must not leak files outside the roots
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(self.cwd).as_posix()
        # arg-mode CLIs get a one-line pointer: argv length limits and the .cmd-shim newline guard
        self.session_prefix[(str(self.cwd), self.backend)] = (
            f"Context from {rel}:\n{text[:SESSION_CONTEXT_LIMIT]}\n\n"
            if self.backends[self.backend]["input_mode"] == "stdin"
            else f"First read {rel} in the working directory for context. ")
        self.tg.send(chat_id, f"{self.tag}Loaded {rel}:\n\n{text[:1500].strip()}\n\nYour next prompt includes "
                              "this context - send \"continue\" to pick up where it left off.")

    def cmd_mode(self, chat_id, arg):
        arg = arg.lower()
        if arg not in MODES:
            self.tg.send(chat_id, f"Mode: {self.mode}. Usage: /mode plan | /mode edit", actions_kb(self.mode))
            return
        self.mode = arg
        note = ""
        if arg == "plan" and not self.backends[self.backend]["plan_args"]:
            note = f"\nNote: {self.backend} has no plan_args, so it still runs with its default args."
        self.tg.send(chat_id, f"Mode set to {arg}.{note}", actions_kb(self.mode))

    def git(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30, **popen_kwargs())

    def cmd_diff(self, chat_id, _arg):
        try:
            status = self.git("status", "-s")
            if status.returncode != 0:
                self.tg.send(chat_id, f"{self.tag}Not a git repository: {self.cwd}")
                return
            stat, full = self.git("diff", "--stat").stdout.strip(), self.git("diff").stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            self.tg.send(chat_id, f"git failed: {e}")
            return
        text = (f"{self.tag}git status in {self.cwd}:\n```\n{status.stdout.rstrip() or '(clean)'}\n```\n"
                + (f"```\n{stat}\n```\n" if stat else ""))
        small = full and len(full) <= MSG_LIMIT
        if small:
            text += f"```diff\n{full.rstrip()}\n```"
        self.tg.send(chat_id, text, actions_kb(self.mode), parse_mode="HTML")
        if full and not small:
            self.tg.send_file(chat_id, "changes.diff", full.encode("utf-8"), caption=f"git diff in {self.cwd}")

    # ---- schedules

    def cmd_every(self, chat_id, arg):
        minutes, _, prompt = arg.partition(" ")
        if not minutes.isdigit() or int(minutes) < 1 or not prompt.strip():
            self.tg.send(chat_id, "Usage: /every <minutes> <prompt> (minimum 1 minute)")
            return
        with self.sched_lock:
            schedules = load_schedules(self.schedules_file)
            sid = max((s["id"] for s in schedules), default=0) + 1
            schedules.append({"id": sid, "chat_id": chat_id, "minutes": int(minutes),
                              "prompt": prompt.strip(), "next": time.time() + int(minutes) * 60})
            save_schedules(schedules, self.schedules_file)
        self.tg.send(chat_id, f"Schedule #{sid}: every {minutes} min. /unschedule {sid} to stop.")

    def cmd_schedules(self, chat_id, _arg):
        schedules = load_schedules(self.schedules_file)
        lines = [f"#{s['id']} every {s['minutes']} min (next in {max(0, int((s['next'] - time.time()) / 60))} min): "
                 f"{s['prompt'][:80]}" for s in schedules]
        self.tg.send(chat_id, "Schedules:\n" + ("\n".join(lines) or "(none)") +
                     "\n\n/every <minutes> <prompt> to add, /unschedule <id> to remove.")

    def cmd_unschedule(self, chat_id, arg):
        with self.sched_lock:
            schedules = load_schedules(self.schedules_file)
            kept = [s for s in schedules if str(s["id"]) != arg.lstrip("#")]
            save_schedules(kept, self.schedules_file)
        self.tg.send(chat_id, f"Removed schedule #{arg.lstrip('#')}." if len(kept) < len(schedules)
                     else f"No schedule {arg!r}. Send /schedules.")

    def run_due_schedules(self, now: float = None) -> int:
        """Enqueue every due schedule and re-arm it; returns how many fired.

        shortcut: prompts run in whatever project/backend/mode is active when they fire;
        store those per schedule if users need pinned targets.
        """
        now = time.time() if now is None else now
        fired = 0
        with self.sched_lock:
            schedules = load_schedules(self.schedules_file)
            for s in schedules:
                if s["next"] > now:
                    continue
                s["next"] = now + s["minutes"] * 60
                with self.lock:
                    pending = (s["chat_id"], s["prompt"]) in list(self.queue.queue)
                if not pending:  # a slow run must not pile up copies of the same prompt
                    self.enqueue(s["chat_id"], s["prompt"])
                    fired += 1
            if schedules:
                save_schedules(schedules, self.schedules_file)
        return fired

    def scheduler(self) -> None:
        while True:
            time.sleep(SCHEDULER_TICK)
            try:
                self.run_due_schedules()
            except Exception:
                log.exception("scheduler failed")

    def cmd_cancel(self, chat_id, _arg):
        with self.lock:
            proc = self.proc
        if proc is None or proc.poll() is not None:
            self.tg.send(chat_id, "Nothing is running.")
            return
        self.kill_reason = "cancelled"
        kill_tree(proc)
        log.info("Cancelled pid %s", proc.pid)
        self.tg.send(chat_id, f"Cancelled. {self.queue.qsize()} prompt(s) still queued.")

    def cmd_queue(self, chat_id, _arg):
        self.tg.send(chat_id, f"Running: {'yes' if self.running else 'no'}\n"
                              f"Pending in queue: {self.queue.qsize()}")

    def cmd_clearqueue(self, chat_id, _arg):
        self.tg.send(chat_id, f"Cleared {drain_queue(self.queue)} pending prompt(s).")

    def resolve(self, arg: str) -> Path:
        return to_abs(arg, self.cwd)

    def allowed_path(self, chat_id, path: Path) -> bool:
        if within_roots(path, self.cfg["roots"]):
            return True
        log.warning("Blocked path outside ALLOWED_ROOTS: %s", path)
        self.tg.send(chat_id, f"Refused: {path} is outside ALLOWED_ROOTS.")
        return False

    def set_cwd(self, chat_id, target: Path, label: str = "") -> None:
        if not self.allowed_path(chat_id, target):
            return
        if not target.is_dir():
            self.tg.send(chat_id, f"Not a directory: {target}")
            return
        self.cwd = target
        self.tg.send(chat_id, f"{label}Working directory: {self.cwd}\n{self.session_note()}")

    def cmd_cd(self, chat_id, arg):
        if not arg:
            self.tg.send(chat_id, f"Current directory: {self.cwd}")
            return
        self.set_cwd(chat_id, self.resolve(arg))

    def cmd_get(self, chat_id, arg):
        if not arg:
            self.tg.send(chat_id, "Usage: /get <path> (relative to the working directory or absolute)")
            return
        path = self.resolve(arg)
        if not self.allowed_path(chat_id, path):
            return
        if not path.is_file():
            self.tg.send(chat_id, f"Not a file: {path}")
            return
        size = path.stat().st_size
        if size > UPLOAD_LIMIT:
            self.tg.send(chat_id, f"{path.name} is {size / 1048576:.1f} MB; Telegram bots can send <= 50 MB.")
            return
        threading.Thread(target=lambda: self.tg.send_file(chat_id, path.name, path.read_bytes(), str(path)),
                         daemon=True).start()

    def cmd_projects(self, chat_id, _arg):
        projects = self.projects()
        lines = [f"{name}: {path}" for name, path in projects.items()] or ["(no bookmarks)"]
        self.tg.send(chat_id, "Projects:\n" + "\n".join(lines) +
                     "\n\n/project <name> to switch, /project add <name> <path> to save.",
                     grid(projects, "proj:"))

    def cmd_project(self, chat_id, arg):
        if not arg:
            self.cmd_projects(chat_id, "")
            return
        first, _, rest = arg.partition(" ")
        if first.lower() != "add":
            self.switch_project(chat_id, arg)
            return
        name, _, path = rest.strip().partition(" ")
        if not NAME_RE.match(name) or not path.strip():
            self.tg.send(chat_id, "Usage: /project add <name> <path> (name: letters, digits, . _ -, max 40)")
            return
        target = self.resolve(path)
        if not self.allowed_path(chat_id, target):
            return
        if not target.is_dir():
            self.tg.send(chat_id, f"Not a directory: {target}")
            return
        projects = self.projects()
        projects[name] = str(target)
        save_projects(projects, self.projects_file)
        self.tg.send(chat_id, f"Saved bookmark {name} -> {target}")

    def switch_project(self, chat_id, name: str) -> None:
        path = self.projects().get(name.strip())
        if not path:
            self.tg.send(chat_id, f"Unknown project {name!r}. Send /projects.")
            return
        self.set_cwd(chat_id, Path(path).resolve(), f"Project {name}\n")

    # ---- execution

    def progress_loop(self, chat_id, message_id, state, started: float, stop: threading.Event) -> None:
        """Edit the status message every PROGRESS_INTERVAL seconds until stopped."""
        wait = PROGRESS_INTERVAL
        while not stop.wait(wait):
            wait = PROGRESS_INTERVAL
            text = (f"{self.tag}Running on {self.backend}... {int(time.time() - started)}s"
                    f" | queued: {self.queue.qsize()}\n\n{snippet(state.latest)}")
            try:
                self.tg.edit(chat_id, message_id, text, CANCEL_KB)
            except TelegramError as e:
                wait = max(PROGRESS_INTERVAL, e.retry_after or 0)  # back off on 429
            except Exception:
                log.debug("progress edit failed", exc_info=True)

    def on_timeout(self, proc) -> None:
        self.kill_reason = "timeout"
        kill_tree(proc)

    def run_prompt(self, chat_id: int, prompt: str) -> None:
        """Run the prompt in the selected CLI with live progress, then reply with its output."""
        started = time.time()
        status = "error"
        stop = threading.Event()
        status_msg = None
        self.kill_reason = None
        backend, cwd, mode = self.backend, self.cwd, self.mode
        session = (str(cwd), backend)  # the user may switch project mid-run
        spec = self.backends[backend]
        try:
            cont = session in self.sessions
            resume_id = self.pending_resume.get(session)
            prefix = self.session_prefix.get(session, "")
            argv, stdin_text = build_command(spec, prefix + prompt, cont, mode, resume_id)
            log.info("Running %s in %s (continue=%s, resume=%s, mode=%s)", backend, cwd, cont, resume_id, mode)
            status_msg = self.tg.send(chat_id, f"{self.tag}Running on {backend} ({mode})...", CANCEL_KB)
            proc = subprocess.Popen(
                argv, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **popen_kwargs(),
            )
            with self.lock:
                self.proc = proc
            timer = threading.Timer(self.cfg["timeout"], self.on_timeout, args=(proc,))
            timer.daemon = True
            timer.start()
            state = make_parser(spec["output_parser"])
            if status_msg:
                threading.Thread(target=self.progress_loop, daemon=True,
                                 args=(chat_id, status_msg["message_id"], state, started, stop)).start()
            if stdin_text is not None:
                try:
                    proc.stdin.write(stdin_text)
                    proc.stdin.close()
                except OSError:
                    log.warning("could not write prompt to stdin", exc_info=True)
            for line in proc.stdout:
                state.feed(line)
            proc.wait()
            timer.cancel()
            output = state.final_text()
            if self.kill_reason == "timeout":
                status = "timeout"
                output = f"[Timed out after {self.cfg['timeout']}s]\n\n{output}"
            elif self.kill_reason == "cancelled":
                status = "cancelled"
            else:
                status = f"exit {proc.returncode}"
                if proc.returncode == 0 and not state.is_error:
                    if spec["continue_args"]:
                        self.sessions.add(session)
                    # one-time: used up only by a successful run, so a failed one can be retried
                    self.pending_resume.pop(session, None)
                    self.session_prefix.pop(session, None)
                elif not output:
                    output = "[Process ended with no output - failed]"
            self.reply(chat_id, backend, output or "(no output)", status)
        except ValueError as e:
            self.tg.send(chat_id, str(e))
        except FileNotFoundError:
            self.tg.send(chat_id, f"'{spec['command']}' not found on PATH. Install it or pick another /backend.")
        except Exception as e:
            log.exception("run_prompt failed")
            self.tg.send(chat_id, f"Error: {e}")
        finally:
            stop.set()
            elapsed = int(time.time() - started)
            if status_msg:
                try:
                    self.tg.edit(chat_id, status_msg["message_id"],
                                 f"{self.tag}Finished on {backend}: {status} ({elapsed}s)")
                except Exception:
                    log.debug("final status edit failed", exc_info=True)
            self.last_run = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {backend} | "
                             f"{status} | {elapsed}s | {prompt[:60]!r}")
            log.info("Finished: %s", self.last_run)
            with self.lock:
                self.proc = None

    def reply(self, chat_id: int, backend: str, output: str, status: str) -> None:
        """Send output as messages, or summary + document if very long."""
        header = f"{self.tag}[{backend} | {status}]\n"
        kb = actions_kb(self.mode)
        if len(output) <= DOC_THRESHOLD:
            self.tg.send(chat_id, header + output, kb, parse_mode="HTML")
            return
        summary = output[:3000].rsplit("\n", 1)[0]
        self.tg.send(chat_id, f"{header}Output is {len(output)} chars; full text attached.\n\n"
                              f"{summary}\n...", kb, parse_mode="HTML")
        name = f"output-{time.strftime('%Y%m%d-%H%M%S')}.md"
        self.tg.send_file(chat_id, name, output.encode("utf-8"), caption=f"Full {backend} output")

    # ---- polling

    def poll_forever(self) -> None:
        """Long-poll getUpdates with offset tracking."""
        me = self.tg.call("getMe")
        self.projects()  # create projects.json on first run
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.scheduler, daemon=True).start()
        log.info("Bridge started as @%s; backend=%s cwd=%s", me.get("username"), self.backend, self.cwd)
        if self.pairing_active():
            log.info("Pairing mode: send /pair <code> to @%s from your Telegram account", me.get("username"))
        offset = None
        while True:
            try:
                params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    params["offset"] = offset
                updates = self.tg.call("getUpdates", http_timeout=45, **params)
            except (urllib.error.URLError, TimeoutError, ConnectionError, RuntimeError) as e:
                log.warning("getUpdates failed: %s; retrying in 5s", e)
                time.sleep(5)
                continue
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    if upd.get("message"):
                        self.handle(upd["message"])
                    elif upd.get("callback_query"):
                        self.handle_callback(upd["callback_query"])
                except Exception:
                    log.exception("handle failed")


# --------------------------------------------------------------------------- entry

def self_test() -> None:
    """Quick offline checks of the installed package (the full suite lives in tests/)."""
    backends = parse_backends(json.loads(BUNDLED_BACKENDS.read_text(encoding="utf-8")))
    assert {"claude", "agy", "gemini", "codex", "aider", "ollama"} <= set(backends)
    chunks = chunk_text("a" * 10000)
    assert all(len(c) <= MSG_LIMIT for c in chunks) and "".join(chunks) == "a" * 10000
    s = StreamState()
    s.feed(json.dumps({"type": "result", "subtype": "success", "result": "Done!"}))
    assert s.final_text() == "Done!" and not s.is_error
    root = Path.cwd().resolve()
    assert within_roots(root / "x", [root]) and not within_roots(root.parent, [root])
    assert verify_pairing_code("ab12", "AB12") and not verify_pairing_code("x", "")
    argv, stdin_text = build_command(backends["claude"], "hi", continue_session=True)
    assert "--continue" in argv and "hi" not in argv and stdin_text == "hi"
    argv, _ = build_command(backends["claude"], "hi", continue_session=True, resume_id="abc")
    assert argv[-2:] == ["--resume", "abc"] and "--continue" not in argv
    print("self-test OK")


def run(home: Path) -> None:
    """Load .env (real env vars win), validate config and poll forever."""
    if not home.is_dir():
        sys.exit(f"Home folder does not exist: {home}")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(home / "bridge.log", encoding="utf-8"), logging.StreamHandler()],
    )
    for k, v in load_env_file(home / ".env").items():
        os.environ.setdefault(k, v)
    try:
        backends = load_backends(home)
        cfg = parse_config(os.environ, backends, home)
    except ValueError as e:
        sys.exit(str(e))
    Bridge(cfg, backends).poll_forever()
