"""Command-line entry point: run the bridge, --init wizard, --list-backends, --self-test."""

import argparse
import os
import shutil
import sys
from pathlib import Path

from . import __version__, bridge


def list_backends(home: Path) -> int:
    try:
        backends = bridge.load_backends(home)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"Backends from {bridge.backends_path(home)}:")
    for name, spec in backends.items():
        found = shutil.which(spec["command"])
        print(f"  [{'x' if found else ' '}] {name:<10} {spec['command']:<10} {found or 'not found on PATH'}")
    return 0


def _ask_until(ask, prompt: str, check):
    """Repeat a question until check(answer) returns a value that is not None."""
    while True:
        value = check(ask(prompt).strip())
        if value is not None:
            return value


def run_init(home: Path, ask=input) -> int:
    """Interactive setup: writes <home>/.env and <home>/projects.json."""
    home.mkdir(parents=True, exist_ok=True)
    backends = bridge.load_backends(home)
    print("Detected AI CLIs:")
    installed = []
    for name, spec in backends.items():
        found = shutil.which(spec["command"])
        installed += [name] if found else []
        print(f"  [{'x' if found else ' '}] {name:<10} {found or 'not found on PATH'}")
    if not installed:
        print("None of the configured CLIs is on PATH yet; install one before running the bridge.")

    print("\nCreate a bot with @BotFather in Telegram (/newbot) and paste its token.")
    token = _ask_until(ask, "Bot token: ", lambda v: v or None)
    try:
        me = bridge.Telegram(token).call("getMe", timeout=15)
        print(f"Token OK: @{me.get('username')}")
    except Exception as e:
        print(f"Warning: could not verify the token ({e}); saving it anyway.")

    default = "claude" if "claude" in installed else (installed or ["claude"])[0]
    backend = _ask_until(ask, f"Default backend [{default}]: ",
                         lambda v: (v or default) if (v or default) in backends else None)

    workspace = _ask_until(ask, f"Workspace directory [{Path.cwd()}]: ",
                           lambda v: bridge.to_abs(v or str(Path.cwd()), home)
                           if bridge.to_abs(v or str(Path.cwd()), home).is_dir() else None)

    def check_roots(v):
        roots = bridge.parse_roots(v, home)
        if bridge.within_roots(workspace, roots):
            return v
        print(f"The workspace {workspace} must be inside ALLOWED_ROOTS.")
        return None
    roots = _ask_until(ask, "ALLOWED_ROOTS - comma-separated folders /cd, /get and /project may use "
                            "(blank = unrestricted): ", check_roots)

    updates = {"TELEGRAM_BOT_TOKEN": token, "DEFAULT_BACKEND": backend,
               "WORKSPACE_DIR": str(workspace), "ALLOWED_ROOTS": roots}
    mode = _ask_until(ask, "Authorize your Telegram account:\n  1) one-time pairing code (recommended)\n"
                           "  2) enter your numeric user ID (from @userinfobot)\nChoice [1]: ",
                      lambda v: (v or "1") if (v or "1") in ("1", "2") else None)
    code = None
    if mode == "2":
        def check_ids(v):
            try:
                ids = [int(x) for x in v.split(",") if x.strip()]
            except ValueError:
                return None
            return ",".join(map(str, ids)) or None
        updates["ALLOWED_TELEGRAM_USER_IDS"] = _ask_until(ask, "User ID(s), comma-separated: ", check_ids)
        updates["PAIRING_CODE"] = None
    else:
        code = bridge.generate_pairing_code()
        updates["ALLOWED_TELEGRAM_USER_IDS"] = ""
        updates["PAIRING_CODE"] = code

    env_file = home / ".env"
    bridge.update_env_file(env_file, updates)
    projects_file = home / "projects.json"
    if not projects_file.is_file():
        bridge.save_projects({"default": str(workspace)}, projects_file)
    print(f"\nWrote {env_file} and {projects_file}.")
    print(f"Start the bridge with:  telegram-ai-bridge --home \"{home}\"")
    if code:
        print(f"Then send this to your bot from your Telegram account:  /pair {code}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="telegram-ai-bridge",
                                description="Drive desktop AI coding CLIs from Telegram.")
    p.add_argument("--home", type=Path,
                   default=Path(os.environ.get("TELEGRAM_AI_BRIDGE_HOME", ".")),
                   help="folder holding .env, projects.json, backends.json, inbox/ and bridge.log "
                        "(default: $TELEGRAM_AI_BRIDGE_HOME or the current directory)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="interactive setup wizard")
    mode.add_argument("--list-backends", action="store_true", help="show backends and whether each is on PATH")
    mode.add_argument("--self-test", action="store_true", help="run offline sanity checks")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = p.parse_args(argv)
    home = a.home.expanduser().resolve()
    if a.self_test:
        bridge.self_test()
        return 0
    if a.list_backends:
        return list_backends(home)
    if a.init:
        try:
            return run_init(home)
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return 1
    bridge.run(home)
    return 0
