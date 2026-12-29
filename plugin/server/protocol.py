"""Native Messaging framing, request validation and local runtime helpers."""

import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import stat
import struct
import sys
from urllib.parse import urlsplit


PROTOCOL_VERSION = 1
HOST_NAME = "com.local.antigravity_gemini_bridge"
MAX_INBOUND_BYTES = 16 * 1024 * 1024
MAX_OUTBOUND_BYTES = 950 * 1024
MAX_BRIEF_BYTES = 512 * 1024
VALID_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class ProtocolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def validate_identifier(value: str, field: str = "id") -> str:
    if (not isinstance(value, str)
            or value.partition(".")[0].upper() in WINDOWS_RESERVED_NAMES
            or not VALID_ID_RE.fullmatch(value)):
        raise ProtocolError("invalid_id", f"Invalid {field}")
    return value


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # Python 3.10 has no Path.is_junction(). Reject Windows reparse points too.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def safe_child_path(base_dir: Path, filename: str) -> Path:
    if (not isinstance(filename, str) or not filename or filename == "."
            or any(part in filename for part in ("/", "\\", "..", ":", "\x00"))):
        raise ProtocolError("invalid_path", "Expected a single filename")
    candidate = base_dir / filename
    try:
        if (_is_link(base_dir) or _is_link(candidate)
                or candidate.resolve().parent != base_dir.resolve()):
            raise ProtocolError("invalid_path", "Unsafe child path")
    except (OSError, RuntimeError) as exc:
        raise ProtocolError("invalid_path", "Cannot resolve child path") from exc
    return candidate


def validate_url(url: str) -> str:
    if (not isinstance(url, str) or re.search(r"[\x00-\x20\x7f-\x9f]", url)
            or "\\" in url):
        raise ProtocolError("invalid_url", "Invalid Gemini URL")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ProtocolError("invalid_url", "Malformed Gemini URL") from exc
    if parsed.scheme != "https" or parsed.netloc.lower() != "gemini.google.com":
        raise ProtocolError("invalid_url", "Expected https://gemini.google.com/")
    return url


def read_exact(stream, n: int) -> bytes:
    data = bytearray()
    while len(data) < n:
        chunk = stream.read(n - len(data))
        if not chunk:
            if data:
                raise ProtocolError("truncated_frame", "Unexpected EOF inside frame")
            return b""
        data.extend(chunk)
    return bytes(data)


def _invalid_constant(value):
    # The stdlib decoder otherwise accepts NaN and infinities outside JSON.
    raise ValueError(f"Invalid JSON constant {value}")


def read_message(stream=None, max_bytes: int = MAX_INBOUND_BYTES) -> dict | None:
    if stream is None:
        stream = sys.stdin.buffer
    header = read_exact(stream, 4)
    if not header:
        return None
    length, = struct.unpack("=I", header)
    if length == 0:
        raise ProtocolError("invalid_length", "Empty frame")
    if length > max_bytes:
        raise ProtocolError("message_too_large", "Inbound frame exceeds byte limit")
    body = read_exact(stream, length)
    if not body:
        raise ProtocolError("truncated_frame", "Missing frame body")
    try:
        msg = json.loads(body.decode("utf-8"), parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid_json", "Invalid UTF-8 JSON") from exc
    if not isinstance(msg, dict):
        raise ProtocolError("invalid_request", "Expected a JSON object")
    return msg


def encode_frame(payload: dict, max_bytes: int = MAX_OUTBOUND_BYTES) -> bytes:
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("invalid_json", "Cannot encode JSON response") from exc
    if len(raw) > max_bytes:
        raise ProtocolError("message_too_large", "Outbound frame exceeds byte limit")
    return struct.pack("=I", len(raw)) + raw


def write_message(payload: dict, stream=None, max_bytes: int = MAX_OUTBOUND_BYTES) -> None:
    if stream is None:
        stream = sys.stdout.buffer
    stream.write(encode_frame(payload, max_bytes))
    stream.flush()


def make_error_response(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _string(value, field: str) -> str:
    if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
        raise ProtocolError("invalid_request", f"Expected a UTF-8 string for {field}")
    return value


def validate_chat(chat: dict) -> dict:
    if not isinstance(chat, dict):
        raise ProtocolError("invalid_chat", "Expected a chat object")
    normalized = {
        "chat_id": validate_identifier(chat.get("chat_id"), "chat_id"),
        "url": validate_url(_string(chat.get("url"), "url")),
        "title": _string(chat.get("title"), "title"),
        "project_tag": _string(chat.get("project_tag", ""), "project_tag"),
    }
    if "captured_at" in chat:
        normalized["captured_at"] = _string(chat["captured_at"], "captured_at")
    turns = chat.get("turns")
    if not isinstance(turns, list) or not turns:
        raise ProtocolError("invalid_chat", "Expected a non-empty list of turns")
    normalized["turns"] = []
    for turn in turns:
        if not isinstance(turn, dict) or turn.get("role") not in ("user", "model"):
            raise ProtocolError("invalid_chat", "Invalid turn role")
        normalized["turns"].append({
            "role": turn["role"], "content": _string(turn.get("content"), "content")
        })
    return normalized


def validate_sync_step(value: int) -> int:
    if type(value) is not int or value < -1 or value > 2**63 - 1:
        raise ProtocolError("invalid_request", "to_step must be an integer between -1 and 2^63-1")
    return value


def validate_request(msg: dict) -> dict:
    if not isinstance(msg, dict):
        raise ProtocolError("invalid_request", "Expected a request object")
    version = msg.get("protocol_version", PROTOCOL_VERSION)
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_version", "Unsupported protocol version")
    action = msg.get("action")
    if action not in ("ping", "upsert_chat", "get_outbox", "ack_outbox",
                      "get_sync_status", "pull_agy_delta", "ack_agy_sync"):
        raise ProtocolError("invalid_action", "Unknown action")
    result = {"action": action, "protocol_version": version}
    if action == "upsert_chat":
        force = msg.get("force_replace", False)
        if not isinstance(force, bool):
            raise ProtocolError("invalid_request", "force_replace must be boolean")
        auto_watch = msg.get("auto_watch", False)
        if not isinstance(auto_watch, bool):
            raise ProtocolError("invalid_request", "auto_watch must be boolean")
        result.update(chat=validate_chat(msg.get("chat")), force_replace=force,
                      auto_watch=auto_watch)
    elif action != "ping":
        result["chat_id"] = validate_identifier(msg.get("chat_id"), "chat_id")
        if action == "ack_agy_sync":
            result["to_step"] = validate_sync_step(msg.get("to_step"))
            if msg.get("agy_conv_id") is not None:
                result["agy_conv_id"] = validate_identifier(msg.get("agy_conv_id"), "agy_conv_id")
        if action == "ack_outbox" or (action == "ack_agy_sync" and msg.get("brief_id") is not None):
            result["brief_id"] = validate_identifier(msg.get("brief_id"), "brief_id")
    return result


def configure_binary_stdio() -> None:
    if sys.platform == "win32":
        import msvcrt
        for stream in (sys.stdin, sys.stdout):
            msvcrt.setmode(stream.fileno(), os.O_BINARY)


def get_data_dir() -> Path:
    home = os.environ.get("AGY_GEMINI_BRIDGE_HOME")
    return Path(home).expanduser() if home else Path.home() / ".gemini" / "gemini-web-context"


def setup_logger(data_dir: Path | None = None, name: str = "agb") -> logging.Logger:
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    for old in logger.handlers[:]:
        logger.removeHandler(old)
        old.close()
    directory = data_dir or get_data_dir()
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        log_path = safe_child_path(directory, "bridge.log")
        handler = RotatingFileHandler(log_path,
                                      maxBytes=2 * 1024 * 1024, backupCount=2,
                                      encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    except (OSError, ProtocolError):
        handler = logging.NullHandler()
    logger.addHandler(handler)
    return logger
