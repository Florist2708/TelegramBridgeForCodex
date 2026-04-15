# Telegram Codex Bridge

This is a small self-hosted Telegram bot that runs the local `codex` CLI on your machine and sends the model's replies back to you over Telegram.

It does not depend on third-party Python packages. The bridge:

- accepts messages from a single Telegram user
- starts a fresh `codex exec` run with `/new <prompt>`
- resumes the active Codex session when you send plain text
- automatically downloads incoming Telegram attachments to a local inbox directory
- forwards the saved local attachment paths into Codex so uploaded files are usable in-chat
- keeps a recent session list so you can switch between conversations
- can have Codex send matching local files back to Telegram when you ask naturally
- streams intermediate agent messages back to Telegram
- can send a local file from your machine to the Telegram chat
- edits a status message while Codex is working
- can run as a `systemd --user` service

By default it runs Codex with `gpt-5.4` and `xhigh` reasoning effort unless you override that in `.env`.

## Why a bot and not a Telegram user account?

Because Telegram bots are the stable and sane route. A user-account "selfbot" needs MTProto client code, has more failure modes, and is closer to the kind of nonsense that gets accounts rate-limited or banned. This bridge uses a normal bot that only accepts messages from your Telegram account.

## Setup

1. Create a bot with `@BotFather` and copy the token.
2. Copy `.env.example` to `.env`.
3. Fill in at least:

   - `TELEGRAM_BOT_TOKEN`
   - `CODEX_WORKDIR`
   - either `TELEGRAM_ALLOWED_USER_ID` or `TELEGRAM_BOOTSTRAP_SECRET`

   The shipped defaults already set:

   - `CODEX_MODEL=gpt-5.4`
   - `CODEX_REASONING_EFFORT=xhigh`

4. Make the scripts executable:

   ```bash
   chmod +x /home/user/TelegramBridge/codex-bridge/run.sh
   chmod +x /home/user/TelegramBridge/codex-bridge/install-systemd-user.sh
   ```

5. Start it manually first:

   ```bash
   cd /home/user/TelegramBridge/codex-bridge
   cp .env.example .env
   ./run.sh
   ```

6. In Telegram:

   - if you set `TELEGRAM_ALLOWED_USER_ID`, message the bot `/start`
   - if you set `TELEGRAM_BOOTSTRAP_SECRET` instead, message the bot `/claim <secret>`
   - if you left both blank, message `/whoami`, then put that numeric id into `TELEGRAM_ALLOWED_USER_ID` and restart

## Commands

- `/new <prompt>` starts a fresh Codex session
- plain text resumes the active session if one is selected
- `/resume <prompt>` resumes the active session explicitly
- `/sessions` lists recent sessions
- `/use <number-or-session-id>` switches the active session
- `/status` shows whether Codex is busy
- `/session` prints the active session id
- `/reset` clears the active session choice
- `/cancel` interrupts the current Codex run
- `/get <path-to-file>` sends a local file to your Telegram chat
- sending a document/photo/video/audio/voice note/animation downloads it to `TELEGRAM_INBOX_DIR` and forwards the saved path to Codex
- `/whoami` prints your Telegram user id

You can also ask in normal language, for example:

- `send me the latest report pdf`
- `find the screenshot from this morning and send it here`
- `export the results as csv and send me the file`

The bridge now tells Codex how to request Telegram file uploads automatically, so `/get` is just the manual fallback when you already know the exact path.

## Service Mode

After `.env` is configured:

```bash
/home/user/TelegramBridge/codex-bridge/install-systemd-user.sh
```

Useful service commands:

```bash
systemctl --user restart telegram-codex-bridge
systemctl --user status telegram-codex-bridge --no-pager
journalctl --user -u telegram-codex-bridge -f
```

## Important Notes

- `CODEX_EXEC_MODE=full-auto` maps to Codex `--full-auto`, which uses `workspace-write`.
- The bridge also passes `model="gpt-5.4"` and `model_reasoning_effort="xhigh"` by default unless you override them in `.env`.
- `CODEX_EXEC_MODE=dangerous` gives Codex full unsandboxed access. Only use that if you actually mean it.
- The bridge stores recent session ids in `state.json`, so you can continue a conversation later from Telegram and switch between them.
- If you want Codex to work outside `CODEX_WORKDIR`, add paths with `CODEX_ADD_DIRS=/path/one:/path/two`.
- `TELEGRAM_INBOX_DIR` defaults to a sibling inbox at `../inbox` next to the bridge project directory, and the bridge adds that path to Codex automatically if it sits outside `CODEX_WORKDIR`.
- Keep `.env`, `state.json`, logs, and any runtime-downloaded files out of Git. This repo intentionally ships only `.env.example`.
