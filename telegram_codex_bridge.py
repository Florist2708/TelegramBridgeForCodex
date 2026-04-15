#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import logging
import mimetypes
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error, parse, request


MAX_TELEGRAM_TEXT = 3500
MAX_RECENT_SESSIONS = 12
SEND_FILE_PATTERN = re.compile(r"\[\[send_file:(.+?)\]\]")
SAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return int(raw.strip())


def normalize_text(value: str | None) -> str:
    return (value or "").strip()


def sanitize_filename(name: str, fallback: str) -> str:
    candidate = Path(name).name.strip() or fallback
    stem = SAFE_FILENAME_CHARS.sub("_", Path(candidate).stem).strip("._") or Path(fallback).stem or "upload"
    suffix = SAFE_FILENAME_CHARS.sub("_", Path(candidate).suffix)
    if suffix and not suffix.startswith("."):
        suffix = f".{suffix}"
    return f"{stem}{suffix}" if suffix else stem


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    counter = 1
    while True:
        candidate = path.with_name(f"{stem}-{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def short_command(command: str, limit: int = 180) -> str:
    squashed = " ".join(command.split())
    if len(squashed) <= limit:
        return squashed
    return squashed[: limit - 3] + "..."


def chunk_text(text: str, limit: int = MAX_TELEGRAM_TEXT) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return [chunk for chunk in chunks if chunk]


def extract_send_file_requests(text: str) -> tuple[str, list[str]]:
    paths: list[str] = []

    def replacer(match: re.Match[str]) -> str:
        raw_path = normalize_text(match.group(1))
        if raw_path:
            paths.append(raw_path)
        return ""

    cleaned = SEND_FILE_PATTERN.sub(replacer, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, paths


@dataclass(slots=True)
class IncomingAttachment:
    file_id: str
    kind: str
    file_unique_id: str | None = None
    filename: str | None = None
    mime_type: str | None = None


@dataclass(slots=True)
class Config:
    bot_token: str
    allowed_user_id: int | None
    bootstrap_secret: str | None
    workdir: Path
    telegram_inbox_dir: Path
    codex_bin: str
    exec_mode: str
    sandbox_mode: str
    skip_git_repo_check: bool
    model: str | None
    reasoning_effort: str | None
    profile: str | None
    extra_args: list[str]
    add_dirs: list[Path]
    poll_timeout: int
    status_edit_interval: float
    state_file: Path
    log_file: Path
    startup_note: str | None

    @property
    def telegram_base_url(self) -> str:
        return f"https://api.telegram.org/bot{self.bot_token}"


def load_config() -> Config:
    base_dir = Path(__file__).resolve().parent
    bot_token = normalize_text(os.environ.get("TELEGRAM_BOT_TOKEN"))
    if not bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required.")

    allowed_user_id = env_int("TELEGRAM_ALLOWED_USER_ID")
    bootstrap_secret = normalize_text(os.environ.get("TELEGRAM_BOOTSTRAP_SECRET")) or None
    workdir = Path(os.environ.get("CODEX_WORKDIR", str(Path.home()))).expanduser().resolve()
    telegram_inbox_dir = Path(
        os.environ.get("TELEGRAM_INBOX_DIR", str(base_dir.parent / "inbox"))
    ).expanduser().resolve()
    codex_bin = os.environ.get("CODEX_BIN", "codex")
    exec_mode = os.environ.get("CODEX_EXEC_MODE", "full-auto").strip().lower() or "full-auto"
    sandbox_mode = os.environ.get("CODEX_SANDBOX_MODE", "workspace-write").strip().lower() or "workspace-write"
    model = normalize_text(os.environ.get("CODEX_MODEL", "gpt-5.4")) or "gpt-5.4"
    reasoning_effort = normalize_text(os.environ.get("CODEX_REASONING_EFFORT", "xhigh")) or "xhigh"
    profile = normalize_text(os.environ.get("CODEX_PROFILE")) or None
    extra_args = shlex.split(os.environ.get("CODEX_EXTRA_ARGS", ""))
    add_dirs = [
        Path(part).expanduser().resolve()
        for part in os.environ.get("CODEX_ADD_DIRS", "").split(":")
        if part.strip()
    ]
    if not telegram_inbox_dir.is_relative_to(workdir) and telegram_inbox_dir not in add_dirs:
        add_dirs.append(telegram_inbox_dir)
    poll_timeout = int(os.environ.get("TELEGRAM_POLL_TIMEOUT", "30"))
    status_edit_interval = float(os.environ.get("STATUS_EDIT_INTERVAL_SECONDS", "2.5"))
    state_file = Path(os.environ.get("STATE_FILE", str(base_dir / "state.json"))).expanduser().resolve()
    log_file = Path(os.environ.get("LOG_FILE", str(base_dir / "telegram-codex-bridge.log"))).expanduser().resolve()
    startup_note = normalize_text(os.environ.get("STARTUP_NOTE")) or None

    if exec_mode not in {"full-auto", "dangerous", "sandbox"}:
        raise SystemExit("CODEX_EXEC_MODE must be one of: full-auto, dangerous, sandbox")
    if sandbox_mode not in {"read-only", "workspace-write", "danger-full-access"}:
        raise SystemExit("CODEX_SANDBOX_MODE must be read-only, workspace-write, or danger-full-access")
    if reasoning_effort not in {"low", "medium", "high", "xhigh"}:
        raise SystemExit("CODEX_REASONING_EFFORT must be one of: low, medium, high, xhigh")

    return Config(
        bot_token=bot_token,
        allowed_user_id=allowed_user_id,
        bootstrap_secret=bootstrap_secret,
        workdir=workdir,
        telegram_inbox_dir=telegram_inbox_dir,
        codex_bin=codex_bin,
        exec_mode=exec_mode,
        sandbox_mode=sandbox_mode,
        skip_git_repo_check=env_bool("CODEX_SKIP_GIT_REPO_CHECK", True),
        model=model,
        reasoning_effort=reasoning_effort,
        profile=profile,
        extra_args=extra_args,
        add_dirs=add_dirs,
        poll_timeout=poll_timeout,
        status_edit_interval=status_edit_interval,
        state_file=state_file,
        log_file=log_file,
        startup_note=startup_note,
    )


def setup_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


class StateStore:
    def __init__(self, path: Path, configured_allowed_user_id: int | None) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()
        if configured_allowed_user_id is not None:
            self.data["allowed_user_id"] = configured_allowed_user_id
            self._save_locked()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "allowed_user_id": None,
                "last_update_id": 0,
                "last_session_id": None,
                "recent_sessions": [],
                "last_chat_id": None,
                "last_run_started_at": None,
            }
        with self.path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        data.setdefault("allowed_user_id", None)
        data.setdefault("last_update_id", 0)
        data.setdefault("last_session_id", None)
        data.setdefault("recent_sessions", [])
        data.setdefault("last_chat_id", None)
        data.setdefault("last_run_started_at", None)
        return data

    def _save_locked(self) -> None:
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2, sort_keys=True)
        tmp_path.replace(self.path)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.data)

    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            return self.data.get(key, default)

    def set(self, **updates: Any) -> None:
        with self.lock:
            self.data.update(updates)
            self._save_locked()


class TelegramAPI:
    def __init__(self, config: Config) -> None:
        self.base_url = config.telegram_base_url
        self.file_base_url = f"https://api.telegram.org/file/bot{config.bot_token}"
        self.timeout = config.poll_timeout + 15

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/{method}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = request.Request(url=url, data=data, headers=headers, method="POST")
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram API {method} failed: {exc.code} {body}") from exc
        except error.URLError as exc:
            raise RuntimeError(f"Telegram API {method} failed: {exc.reason}") from exc

        parsed = json.loads(body)
        if not parsed.get("ok"):
            raise RuntimeError(f"Telegram API {method} returned an error: {body}")
        return parsed["result"]

    def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        payload = {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        return self.call("getUpdates", payload)

    def send_text(self, chat_id: int, text: str, reply_to_message_id: int | None = None) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        for chunk in chunk_text(text):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if reply_to_message_id is not None:
                payload["reply_to_message_id"] = reply_to_message_id
            sent.append(self.call("sendMessage", payload))
        return sent

    def edit_text(self, chat_id: int, message_id: int, text: str) -> None:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:MAX_TELEGRAM_TEXT],
            "disable_web_page_preview": True,
        }
        try:
            self.call("editMessageText", payload)
        except RuntimeError as exc:
            if "message is not modified" in str(exc):
                return
            raise

    def send_document(
        self,
        chat_id: int,
        file_path: Path,
        caption: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        parsed = parse.urlparse(f"{self.base_url}/sendDocument")
        boundary = f"telegram-codex-bridge-{uuid.uuid4().hex}"

        fields: list[tuple[str, str]] = [("chat_id", str(chat_id))]
        if caption:
            fields.append(("caption", caption[:900]))
        if reply_to_message_id is not None:
            fields.append(("reply_to_message_id", str(reply_to_message_id)))

        preamble_parts: list[bytes] = []
        for name, value in fields:
            preamble_parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        filename = file_path.name.replace('"', "'")
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        preamble_parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")
        content_length = sum(len(part) for part in preamble_parts) + file_path.stat().st_size + len(epilogue)

        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=self.timeout)
        try:
            connection.putrequest("POST", parsed.path)
            connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            connection.putheader("Content-Length", str(content_length))
            connection.endheaders()

            for part in preamble_parts:
                connection.send(part)

            with file_path.open("rb") as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    connection.send(chunk)

            connection.send(epilogue)
            response = connection.getresponse()
            body = response.read().decode("utf-8", errors="replace")
        except OSError as exc:
            raise RuntimeError(f"Telegram file upload failed: {exc}") from exc
        finally:
            connection.close()

        if response.status >= 400:
            raise RuntimeError(f"Telegram API sendDocument failed: {response.status} {body}")

        parsed_body = json.loads(body)
        if not parsed_body.get("ok"):
            raise RuntimeError(f"Telegram API sendDocument returned an error: {body}")
        return parsed_body["result"]

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self.call("getFile", {"file_id": file_id})

    def download_file(self, remote_file_path: str, destination: Path) -> None:
        encoded_path = parse.quote(remote_file_path, safe="/")
        url = f"{self.file_base_url}/{encoded_path}"
        tmp_destination = destination.with_suffix(destination.suffix + ".part")
        destination.parent.mkdir(parents=True, exist_ok=True)

        try:
            with request.urlopen(url, timeout=self.timeout) as response, tmp_destination.open("wb") as handle:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    handle.write(chunk)
            tmp_destination.replace(destination)
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram file download failed: {exc.code} {body}") from exc
        except error.URLError as exc:
            raise RuntimeError(f"Telegram file download failed: {exc.reason}") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not write downloaded file to {destination}: {exc}") from exc
        finally:
            if tmp_destination.exists():
                try:
                    tmp_destination.unlink()
                except OSError:
                    pass


@dataclass
class ActiveRun:
    chat_id: int
    prompt: str
    resume_session_id: str | None
    started_at: float = field(default_factory=time.time)
    session_id: str | None = None
    status_message_id: int | None = None
    process: subprocess.Popen[str] | None = None
    recent_steps: list[str] = field(default_factory=list)
    last_status_push: float = 0.0
    final_message_count: int = 0
    output_tail: list[str] = field(default_factory=list)


class CodexTelegramBridge:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.state = StateStore(config.state_file, config.allowed_user_id)
        self.telegram = TelegramAPI(config)
        self.run_lock = threading.Lock()
        self.active_run: ActiveRun | None = None
        self.stop_event = threading.Event()

    def effective_allowed_user_id(self) -> int | None:
        stored = self.state.get("allowed_user_id")
        if stored is not None:
            return int(stored)
        return self.config.allowed_user_id

    def recent_sessions(self) -> list[dict[str, Any]]:
        sessions = self.state.get("recent_sessions", [])
        if not isinstance(sessions, list):
            return []
        cleaned: list[dict[str, Any]] = []
        for item in sessions:
            if not isinstance(item, dict):
                continue
            session_id = normalize_text(str(item.get("session_id", "")))
            if not session_id:
                continue
            cleaned.append(
                {
                    "session_id": session_id,
                    "prompt_preview": normalize_text(str(item.get("prompt_preview", ""))),
                    "updated_at": normalize_text(str(item.get("updated_at", ""))),
                }
            )
        return cleaned[:MAX_RECENT_SESSIONS]

    def remember_session(self, session_id: str, prompt: str) -> None:
        preview = " ".join(prompt.split())[:120]
        updated_at = time.strftime("%Y-%m-%d %H:%M:%S")
        sessions = [item for item in self.recent_sessions() if item["session_id"] != session_id]
        sessions.insert(
            0,
            {
                "session_id": session_id,
                "prompt_preview": preview,
                "updated_at": updated_at,
            },
        )
        self.state.set(last_session_id=session_id, recent_sessions=sessions[:MAX_RECENT_SESSIONS])

    def format_sessions_text(self) -> str:
        sessions = self.recent_sessions()
        active_id = self.state.get("last_session_id")
        if not sessions:
            return "No saved sessions yet."

        lines = ["Recent sessions:"]
        for index, item in enumerate(sessions, start=1):
            marker = "*" if item["session_id"] == active_id else " "
            preview = item["prompt_preview"] or "(no prompt preview)"
            updated = item["updated_at"] or "unknown time"
            lines.append(f"{marker}{index}. {item['session_id']} | {updated} | {preview}")
        lines.append("")
        lines.append("Use /use <number-or-session-id> to switch the active session.")
        return "\n".join(lines)

    def resolve_session_ref(self, ref: str) -> str | None:
        ref = normalize_text(ref)
        if not ref:
            return None
        sessions = self.recent_sessions()
        if ref.isdigit():
            index = int(ref)
            if 1 <= index <= len(sessions):
                return sessions[index - 1]["session_id"]
        for item in sessions:
            if item["session_id"] == ref:
                return item["session_id"]
        prefix_matches = [item["session_id"] for item in sessions if item["session_id"].startswith(ref)]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        return None

    def resolve_local_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = self.config.workdir / candidate
        return candidate.resolve()

    def extract_attachments(self, message: dict[str, Any]) -> list[IncomingAttachment]:
        attachments: list[IncomingAttachment] = []

        def append_attachment(kind: str, payload: dict[str, Any], filename: str | None = None) -> None:
            file_id = normalize_text(payload.get("file_id"))
            if not file_id:
                return
            attachments.append(
                IncomingAttachment(
                    file_id=file_id,
                    kind=kind,
                    file_unique_id=normalize_text(payload.get("file_unique_id")) or None,
                    filename=normalize_text(filename) or None,
                    mime_type=normalize_text(payload.get("mime_type")) or None,
                )
            )

        document = message.get("document")
        if isinstance(document, dict):
            append_attachment("document", document, filename=document.get("file_name"))

        video = message.get("video")
        if isinstance(video, dict):
            append_attachment("video", video, filename=video.get("file_name"))

        audio = message.get("audio")
        if isinstance(audio, dict):
            append_attachment("audio", audio, filename=audio.get("file_name"))

        voice = message.get("voice")
        if isinstance(voice, dict):
            append_attachment("voice", voice)

        animation = message.get("animation")
        if isinstance(animation, dict):
            append_attachment("animation", animation, filename=animation.get("file_name"))

        photo = message.get("photo")
        if isinstance(photo, list):
            best_photo: dict[str, Any] | None = None
            best_size = -1
            for item in photo:
                if not isinstance(item, dict):
                    continue
                file_id = normalize_text(item.get("file_id"))
                if not file_id:
                    continue
                size = int(item.get("file_size") or 0)
                if size >= best_size:
                    best_photo = item
                    best_size = size
            if best_photo is not None:
                append_attachment("photo", best_photo)

        return attachments

    def build_attachment_filename(
        self,
        attachment: IncomingAttachment,
        message_id: int,
        remote_file_path: str,
    ) -> str:
        remote_suffix = Path(remote_file_path).suffix
        guessed_suffix = remote_suffix or mimetypes.guess_extension(attachment.mime_type or "") or ""
        fallback_name = f"telegram-{attachment.kind}-{message_id}"
        if guessed_suffix:
            fallback_name += guessed_suffix
        original_name = attachment.filename or fallback_name
        safe_name = sanitize_filename(original_name, fallback_name)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        return f"{timestamp}-msg{message_id}-{safe_name}"

    def download_attachments(self, attachments: list[IncomingAttachment], message_id: int) -> list[Path]:
        saved_paths: list[Path] = []
        self.config.telegram_inbox_dir.mkdir(parents=True, exist_ok=True)

        for attachment in attachments:
            file_info = self.telegram.get_file(attachment.file_id)
            remote_file_path = normalize_text(file_info.get("file_path"))
            if not remote_file_path:
                raise RuntimeError(f"Telegram did not return a file_path for {attachment.kind}.")

            filename = self.build_attachment_filename(attachment, message_id=message_id, remote_file_path=remote_file_path)
            destination = unique_path(self.config.telegram_inbox_dir / filename)
            self.telegram.download_file(remote_file_path, destination)
            saved_paths.append(destination)

        return saved_paths

    def build_attachment_prompt(self, saved_paths: list[Path], caption: str | None) -> str:
        lines = [
            "The user uploaded one or more files through Telegram.",
            "They were downloaded to these local paths:",
        ]
        lines.extend(f"- {path}" for path in saved_paths)
        lines.append("")
        if caption:
            lines.append("The user's caption or instruction was:")
            lines.append(caption)
        else:
            lines.append(
                "The user did not include a caption. Briefly acknowledge receipt and mention the saved path(s) so the user can refer to them later."
            )
        return "\n".join(lines)

    def handle_attachment_message(
        self,
        chat_id: int,
        message_id: int,
        caption: str | None,
        attachments: list[IncomingAttachment],
    ) -> None:
        try:
            saved_paths = self.download_attachments(attachments=attachments, message_id=message_id)
        except Exception as exc:
            logging.exception("Failed to download Telegram attachment(s)")
            self.telegram.send_text(
                chat_id,
                f"Could not download the uploaded file(s): {exc}",
                reply_to_message_id=message_id,
            )
            return

        if self.active_snapshot() is not None:
            saved_list = "\n".join(f"- {path}" for path in saved_paths)
            self.telegram.send_text(
                chat_id,
                "Saved the uploaded file(s) locally, but Codex is busy right now.\n\n"
                f"{saved_list}\n\n"
                "Send a follow-up message after the current run finishes if you want Codex to use them.",
                reply_to_message_id=message_id,
            )
            return

        session_id = self.state.get("last_session_id")
        prompt = self.build_attachment_prompt(saved_paths=saved_paths, caption=caption)
        started = self.start_run(
            chat_id=chat_id,
            prompt=prompt,
            resume_session_id=str(session_id) if session_id else None,
            reply_to_message_id=message_id,
        )
        if started:
            return

        saved_list = "\n".join(f"- {path}" for path in saved_paths)
        self.telegram.send_text(
            chat_id,
            "Saved the uploaded file(s) locally, but Codex is busy right now.\n\n"
            f"{saved_list}\n\n"
            "Send a follow-up message after the current run finishes if you want Codex to use them.",
            reply_to_message_id=message_id,
        )

    def send_local_file(self, chat_id: int, raw_path: str, reply_to_message_id: int | None) -> None:
        target_path = self.resolve_local_path(raw_path)
        if not target_path.exists():
            self.telegram.send_text(chat_id, f"Path not found: {target_path}", reply_to_message_id=reply_to_message_id)
            return
        if target_path.is_dir():
            self.telegram.send_text(
                chat_id,
                f"That path is a directory, not a file: {target_path}",
                reply_to_message_id=reply_to_message_id,
            )
            return
        if not target_path.is_file():
            self.telegram.send_text(
                chat_id,
                f"That path is not a regular file: {target_path}",
                reply_to_message_id=reply_to_message_id,
            )
            return

        caption = f"From {target_path}"
        try:
            self.telegram.send_document(
                chat_id=chat_id,
                file_path=target_path,
                caption=caption,
                reply_to_message_id=reply_to_message_id,
            )
        except Exception as exc:
            logging.exception("Failed to send file %s", target_path)
            self.telegram.send_text(
                chat_id,
                f"Could not send file {target_path}: {exc}",
                reply_to_message_id=reply_to_message_id,
            )

    def build_codex_prompt(self, prompt: str) -> str:
        bridge_note = (
            "<telegram_bridge>\n"
            "You are replying through a Telegram bridge.\n"
            "If and only if the user wants one or more local files sent back to Telegram, include one separate line per file in this exact format:\n"
            "[[send_file:/absolute/path/to/file]]\n"
            "You may also use a relative path, which will be resolved from the working directory.\n"
            "Only emit send_file markers for files that already exist or that you just created.\n"
            "Do not emit markers for directories. Do not invent paths.\n"
            "Do not wrap send_file markers in code fences.\n"
            "</telegram_bridge>\n\n"
        )
        return bridge_note + prompt

    def serve(self) -> None:
        logging.info("Telegram Codex bridge starting")
        if self.config.startup_note and self.effective_allowed_user_id() and self.state.get("last_chat_id"):
            try:
                self.telegram.send_text(int(self.state.get("last_chat_id")), self.config.startup_note)
            except Exception:
                logging.exception("Failed to send startup note")

        while not self.stop_event.is_set():
            offset = int(self.state.get("last_update_id", 0)) + 1
            try:
                updates = self.telegram.get_updates(offset=offset, timeout=self.config.poll_timeout)
            except Exception:
                logging.exception("Polling Telegram failed; retrying")
                time.sleep(3)
                continue

            for update in updates:
                update_id = int(update["update_id"])
                try:
                    self.handle_update(update)
                except Exception:
                    logging.exception("Failed to handle update %s", update_id)
                finally:
                    self.state.set(last_update_id=update_id)

    def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        if not message:
            return

        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return

        user = message.get("from", {})
        user_id = user.get("id")
        if not user_id:
            return

        text = normalize_text(message.get("text"))
        caption = normalize_text(message.get("caption"))
        attachments = self.extract_attachments(message)
        auth_text = text or caption

        if not self.is_authorized(user_id, auth_text):
            self.handle_unauthorized(user_id=user_id, chat_id=chat["id"], text=auth_text, message_id=message["message_id"])
            return

        self.state.set(last_chat_id=chat["id"])
        if attachments:
            self.handle_attachment_message(
                chat_id=int(chat["id"]),
                message_id=int(message["message_id"]),
                caption=caption or None,
                attachments=attachments,
            )
            return

        if not text:
            return

        self.handle_command(
            chat_id=int(chat["id"]),
            user_id=int(user_id),
            text=text,
            message_id=int(message["message_id"]),
        )

    def is_authorized(self, user_id: int, text: str) -> bool:
        del text
        allowed_user_id = self.effective_allowed_user_id()
        if allowed_user_id is None:
            return False
        return int(user_id) == int(allowed_user_id)

    def handle_unauthorized(self, user_id: int, chat_id: int, text: str, message_id: int) -> None:
        logging.warning("Unauthorized Telegram user %s tried to use the bridge", user_id)
        if self.effective_allowed_user_id() is not None:
            return

        if text == "/whoami":
            self.telegram.send_text(
                chat_id,
                f"Your Telegram user id is {user_id}.\n\n"
                "Set TELEGRAM_ALLOWED_USER_ID to that value and restart the bridge.\n"
                "Or set TELEGRAM_BOOTSTRAP_SECRET and claim the bot with /claim <secret>.",
                reply_to_message_id=message_id,
            )
            return

        if text.startswith("/claim ") and self.config.bootstrap_secret:
            provided = text.split(" ", 1)[1].strip()
            if provided == self.config.bootstrap_secret:
                self.state.set(allowed_user_id=user_id, last_chat_id=chat_id)
                self.telegram.send_text(
                    chat_id,
                    f"Claimed. This bot is now locked to Telegram user {user_id}.",
                    reply_to_message_id=message_id,
                )
                logging.info("Telegram user %s claimed the bridge", user_id)
                return
            self.telegram.send_text(chat_id, "Claim secret did not match.", reply_to_message_id=message_id)
            return

        if text in {"/start", "/help"}:
            bootstrap_line = (
                "Use /claim <secret> to lock the bot to your Telegram account."
                if self.config.bootstrap_secret
                else "Use /whoami to get your Telegram user id, then set TELEGRAM_ALLOWED_USER_ID."
            )
            self.telegram.send_text(
                chat_id,
                "This bot is not claimed yet.\n\n"
                f"{bootstrap_line}",
                reply_to_message_id=message_id,
            )

    def handle_command(self, chat_id: int, user_id: int, text: str, message_id: int) -> None:
        if text in {"/start", "/help"}:
            self.telegram.send_text(chat_id, self.help_text(), reply_to_message_id=message_id)
            return

        if text == "/whoami":
            self.telegram.send_text(chat_id, f"Your Telegram user id is {user_id}.", reply_to_message_id=message_id)
            return

        if text == "/status":
            self.telegram.send_text(chat_id, self.status_text(), reply_to_message_id=message_id)
            return

        if text == "/session":
            session_id = self.state.get("last_session_id")
            if session_id:
                self.telegram.send_text(chat_id, f"Active session: {session_id}", reply_to_message_id=message_id)
            else:
                self.telegram.send_text(chat_id, "No active session selected.", reply_to_message_id=message_id)
            return

        if text == "/sessions":
            self.telegram.send_text(chat_id, self.format_sessions_text(), reply_to_message_id=message_id)
            return

        if text.startswith("/use "):
            session_ref = text.split(" ", 1)[1].strip()
            session_id = self.resolve_session_ref(session_ref)
            if not session_id:
                self.telegram.send_text(
                    chat_id,
                    "Unknown session. Use /sessions and pick a listed number or id.",
                    reply_to_message_id=message_id,
                )
                return
            self.state.set(last_session_id=session_id)
            self.telegram.send_text(chat_id, f"Active session set to {session_id}", reply_to_message_id=message_id)
            return

        if text == "/reset":
            self.state.set(last_session_id=None)
            self.telegram.send_text(chat_id, "Cleared the active session. The next plain message starts fresh.", reply_to_message_id=message_id)
            return

        if text == "/cancel":
            self.cancel_active_run(chat_id=chat_id, reply_to_message_id=message_id)
            return

        if text.startswith("/get "):
            raw_path = text.split(" ", 1)[1].strip()
            if not raw_path:
                self.telegram.send_text(chat_id, "Use /get <path-to-file>.", reply_to_message_id=message_id)
                return
            self.send_local_file(chat_id=chat_id, raw_path=raw_path, reply_to_message_id=message_id)
            return

        if text.startswith("/new "):
            prompt = text.split(" ", 1)[1].strip()
            if not prompt:
                self.telegram.send_text(chat_id, "Use /new <prompt>.", reply_to_message_id=message_id)
                return
            self.start_run(chat_id=chat_id, prompt=prompt, resume_session_id=None, reply_to_message_id=message_id)
            return

        if text.startswith("/resume "):
            prompt = text.split(" ", 1)[1].strip()
            session_id = self.state.get("last_session_id")
            if not session_id:
                self.telegram.send_text(chat_id, "There is no active session to resume. Use /sessions and /use first, or start with /new.", reply_to_message_id=message_id)
                return
            if not prompt:
                self.telegram.send_text(chat_id, "Use /resume <prompt>.", reply_to_message_id=message_id)
                return
            self.start_run(chat_id=chat_id, prompt=prompt, resume_session_id=str(session_id), reply_to_message_id=message_id)
            return

        if text.startswith("/"):
            self.telegram.send_text(chat_id, self.help_text(), reply_to_message_id=message_id)
            return

        session_id = self.state.get("last_session_id")
        self.start_run(chat_id=chat_id, prompt=text, resume_session_id=str(session_id) if session_id else None, reply_to_message_id=message_id)

    def help_text(self) -> str:
        return (
            f"This bridge runs the local Codex CLI in {self.config.workdir}.\n\n"
            "Commands:\n"
            "/new <prompt> starts a fresh Codex session\n"
            "plain text resumes the active session if one is selected, otherwise starts fresh\n"
            "/resume <prompt> resumes the active session explicitly\n"
            "/sessions lists recent sessions\n"
            "/use <number-or-session-id> switches the active session\n"
            "/status shows whether Codex is busy and which session is active\n"
            "/session prints the active session id\n"
            "/reset clears the active session\n"
            "/cancel stops the current run\n"
            "/get <path> sends a local file from this machine to Telegram\n"
            "Sending a document, photo, video, audio, voice note, or animation downloads it to the local Telegram inbox and forwards the saved path into Codex\n"
            "/whoami prints your Telegram user id\n\n"
            f"Execution mode: {self.config.exec_mode}\n"
            f"Sandbox mode: {self.config.sandbox_mode}\n"
            f"Telegram inbox: {self.config.telegram_inbox_dir}\n"
            f"Model: {self.config.model}\n"
            f"Reasoning: {self.config.reasoning_effort}"
        )

    def status_text(self) -> str:
        active = self.active_snapshot()
        session_id = self.state.get("last_session_id")
        recent_count = len(self.recent_sessions())
        lines = [
            f"Workdir: {self.config.workdir}",
            f"Active session: {session_id or 'none'}",
            f"Known sessions: {recent_count}",
            f"Mode: {self.config.exec_mode}",
            f"Sandbox: {self.config.sandbox_mode}",
            f"Telegram inbox: {self.config.telegram_inbox_dir}",
            f"Model: {self.config.model}",
            f"Reasoning: {self.config.reasoning_effort}",
        ]
        if active is None:
            lines.append("State: idle")
        else:
            lines.extend(
                [
                    "State: busy",
                    f"Current prompt: {active.prompt[:240]}",
                    f"Current session: {active.session_id or active.resume_session_id or 'starting'}",
                ]
            )
            if active.recent_steps:
                lines.append("Recent steps:")
                lines.extend(f"- {step}" for step in active.recent_steps[-3:])
        return "\n".join(lines)

    def active_snapshot(self) -> ActiveRun | None:
        with self.run_lock:
            return self.active_run

    def start_run(self, chat_id: int, prompt: str, resume_session_id: str | None, reply_to_message_id: int | None) -> bool:
        prompt = prompt.strip()
        if not prompt:
            self.telegram.send_text(chat_id, "The prompt was empty.", reply_to_message_id=reply_to_message_id)
            return False

        with self.run_lock:
            if self.active_run is not None:
                self.telegram.send_text(
                    chat_id,
                    "Codex is already busy. Wait for it to finish or send /cancel.",
                    reply_to_message_id=reply_to_message_id,
                )
                return False
            run = ActiveRun(chat_id=chat_id, prompt=prompt, resume_session_id=resume_session_id)
            self.active_run = run

        self.state.set(last_run_started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        thread = threading.Thread(target=self._run_codex, args=(run, reply_to_message_id), daemon=True)
        thread.start()
        return True

    def cancel_active_run(self, chat_id: int, reply_to_message_id: int | None) -> None:
        run = self.active_snapshot()
        if run is None or run.process is None:
            self.telegram.send_text(chat_id, "No active Codex run.", reply_to_message_id=reply_to_message_id)
            return

        self.telegram.send_text(chat_id, "Stopping the current Codex run...", reply_to_message_id=reply_to_message_id)
        try:
            run.process.send_signal(signal.SIGINT)
            try:
                run.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                run.process.terminate()
                try:
                    run.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    run.process.kill()
        except Exception:
            logging.exception("Failed to cancel Codex process")

    def _run_codex(self, run: ActiveRun, reply_to_message_id: int | None) -> None:
        cmd = self.build_codex_command(run.prompt, run.resume_session_id)
        logging.info("Launching Codex: %s", shlex.join(cmd))

        intro = (
            f"Starting Codex in {self.config.workdir}\n"
            f"Session mode: {'resume' if run.resume_session_id else 'new'}\n"
            f"Prompt: {run.prompt[:500]}"
        )
        sent = self.telegram.send_text(run.chat_id, intro, reply_to_message_id=reply_to_message_id)
        if sent:
            run.status_message_id = sent[-1]["message_id"]

        try:
            process = subprocess.Popen(
                cmd,
                cwd=self.config.workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            run.process = process
            assert process.stdout is not None

            for raw_line in process.stdout:
                line = raw_line.rstrip("\n")
                if not line or line == "Reading additional input from stdin...":
                    continue
                if not line.startswith("{"):
                    logging.info("codex: %s", line)
                    run.output_tail.append(line)
                    run.output_tail = run.output_tail[-20:]
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logging.warning("Could not parse Codex JSON line: %s", line)
                    run.output_tail.append(line)
                    run.output_tail = run.output_tail[-20:]
                    continue
                self.handle_codex_event(run, event)

            exit_code = process.wait()
            self.finish_run(run, exit_code)
        except Exception as exc:
            logging.exception("Codex run crashed")
            self.telegram.send_text(run.chat_id, f"Codex bridge crashed: {exc}")
            self.finish_run(run, exit_code=None)
        finally:
            with self.run_lock:
                if self.active_run is run:
                    self.active_run = None

    def build_codex_command(self, prompt: str, resume_session_id: str | None) -> list[str]:
        cmd = [self.config.codex_bin, "exec", "--json"]
        prompt_with_bridge_rules = self.build_codex_prompt(prompt)

        if self.config.exec_mode == "full-auto":
            cmd.append("--full-auto")
        elif self.config.exec_mode == "dangerous":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            cmd.extend(["-s", self.config.sandbox_mode])

        if self.config.skip_git_repo_check:
            cmd.append("--skip-git-repo-check")
        if self.config.model:
            cmd.extend(["-m", self.config.model])
        if self.config.reasoning_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{self.config.reasoning_effort}"'])
        if self.config.profile:
            cmd.extend(["-p", self.config.profile])
        for add_dir in self.config.add_dirs:
            cmd.extend(["--add-dir", str(add_dir)])
        if self.config.workdir:
            cmd.extend(["-C", str(self.config.workdir)])
        cmd.extend(self.config.extra_args)

        if resume_session_id:
            cmd.extend(["resume", resume_session_id, prompt_with_bridge_rules])
        else:
            cmd.append(prompt_with_bridge_rules)
        return cmd

    def handle_codex_event(self, run: ActiveRun, event: dict[str, Any]) -> None:
        event_type = event.get("type")

        if event_type == "thread.started":
            run.session_id = event.get("thread_id")
            if run.session_id:
                self.remember_session(session_id=run.session_id, prompt=run.prompt)
                self.state.set(last_chat_id=run.chat_id)
                run.recent_steps.append(f"Session {run.session_id} opened")
                self.push_status(run, force=True)
            return

        if event_type == "turn.started":
            run.recent_steps.append("Turn started")
            self.push_status(run)
            return

        if event_type == "turn.completed":
            run.recent_steps.append("Turn completed")
            self.push_status(run, force=True)
            return

        item = event.get("item")
        if not isinstance(item, dict):
            return

        item_type = item.get("type")
        if event_type == "item.started" and item_type == "command_execution":
            command = short_command(str(item.get("command", "")))
            run.recent_steps.append(f"Running: {command}")
            run.recent_steps = run.recent_steps[-6:]
            self.push_status(run)
            return

        if event_type == "item.completed" and item_type == "command_execution":
            command = short_command(str(item.get("command", "")))
            exit_code = item.get("exit_code")
            if exit_code not in (None, 0):
                run.recent_steps.append(f"Command failed ({exit_code}): {command}")
            else:
                run.recent_steps.append(f"Done: {command}")
            run.recent_steps = run.recent_steps[-6:]
            self.push_status(run)
            return

        if event_type == "item.completed" and item_type == "agent_message":
            text = normalize_text(item.get("text"))
            if text:
                cleaned_text, file_requests = extract_send_file_requests(text)
                run.final_message_count += 1
                if cleaned_text:
                    self.telegram.send_text(run.chat_id, cleaned_text)
                for raw_path in file_requests:
                    self.send_local_file(run.chat_id, raw_path=raw_path, reply_to_message_id=None)
            return

    def render_status(self, run: ActiveRun, final_note: str | None = None) -> str:
        elapsed = int(time.time() - run.started_at)
        lines = [
            f"Workdir: {self.config.workdir}",
            f"Session: {run.session_id or run.resume_session_id or 'starting'}",
            f"Elapsed: {elapsed}s",
        ]
        if run.recent_steps:
            lines.append("Recent steps:")
            lines.extend(f"- {step}" for step in run.recent_steps[-4:])
        if final_note:
            lines.append(final_note)
        return "\n".join(lines)

    def push_status(self, run: ActiveRun, force: bool = False, final_note: str | None = None) -> None:
        if run.status_message_id is None:
            return

        now = time.monotonic()
        if not force and now - run.last_status_push < self.config.status_edit_interval:
            return

        text = self.render_status(run, final_note=final_note)
        try:
            self.telegram.edit_text(run.chat_id, run.status_message_id, text)
            run.last_status_push = now
        except Exception:
            logging.exception("Failed to push status update")

    def finish_run(self, run: ActiveRun, exit_code: int | None) -> None:
        if exit_code == 0:
            final_note = "Status: done"
        elif exit_code is None:
            final_note = "Status: crashed before completion"
        else:
            final_note = f"Status: exited with code {exit_code}"

        self.push_status(run, force=True, final_note=final_note)

        if exit_code != 0:
            tail = "\n".join(run.output_tail[-8:])
            message = final_note
            if tail:
                message += f"\n\nRecent output:\n{tail}"
            self.telegram.send_text(run.chat_id, message)
        elif run.final_message_count == 0:
            self.telegram.send_text(run.chat_id, "Codex finished without emitting a final message.")


def main() -> None:
    config = load_config()
    setup_logging(config.log_file)
    bridge = CodexTelegramBridge(config)

    try:
        bridge.serve()
    except KeyboardInterrupt:
        logging.info("Telegram Codex bridge stopped")


if __name__ == "__main__":
    main()
