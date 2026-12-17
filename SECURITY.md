# Security Policy

`telegram-ai-bridge` lets a Telegram chat drive an AI coding agent that can read, edit and run
code on your machine. Treat access to the bot like shell access to the computer.

## Built-in protections

- **Allowlist.** Only numeric Telegram user IDs in `ALLOWED_TELEGRAM_USER_IDS` are served.
  Messages and button taps from anyone else are ignored (no reply) and logged to `bridge.log`.
  The bridge refuses to start with an empty allowlist unless a pairing code is set.
- **One-time pairing.** `--init` can generate a random `PAIRING_CODE`. The first user who sends
  `/pair <code>` becomes the only allowed user; the code is then deleted from `.env`. The check is
  constant-time, and pairing is disabled after 5 wrong attempts until the bridge restarts.
- **`ALLOWED_ROOTS` path jail (optional).** A comma-separated list of folders. When set, `/cd`,
  `/project`, `/project add` and `/get` refuse any path outside them (symlinks and `..` are
  resolved first), and the bridge will not start if `WORKSPACE_DIR` is outside them.
  **Note:** this limits the bridge's own commands only. The AI CLI itself can still touch any
  file your user account can, unless you also use that CLI's own sandbox or permission settings.
- **No inbound ports.** The bridge long-polls the Telegram Bot API over HTTPS.
- **Upload hygiene.** Uploaded file names are sanitised and stored in `inbox/`.
- **Windows `.cmd` shims.** For backends that receive the prompt as an argument, prompts with
  `cmd.exe` metacharacters are rejected when the CLI is a `.cmd`/`.bat` shim. Prefer
  `"input_mode": "stdin"` where the CLI supports it.
- `.env` is written with `0600` permissions on POSIX and is git-ignored.

## Best practices

1. Keep your bot token secret. If it leaks, revoke it with @BotFather (`/revoke`) and update `.env`.
2. Keep the allowlist to yourself; do not add the bot to group chats.
3. Set `ALLOWED_ROOTS` to the folders you actually work in.
4. Prefer conservative CLI permission modes (for example `acceptEdits` rather than a mode that
   skips all approvals). Edit `backends.json` to match your risk appetite.
5. Run the bridge as a normal user, never elevated or as root.
6. Review `bridge.log` periodically for unauthorised attempts.

## Reporting a vulnerability

Please **do not** open a public issue for security problems. Use GitHub's
"Report a vulnerability" button (Security tab → private vulnerability reporting) on this
repository. Include steps to reproduce, the affected version and your OS. We aim to acknowledge
reports within 7 days and to ship a fix or mitigation as soon as practical.

## Supported versions

Only the latest release receives security fixes.
