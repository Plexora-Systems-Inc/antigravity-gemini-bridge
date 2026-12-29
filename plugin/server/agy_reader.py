"""Local Antigravity transcripts and optional loopback conversation metadata."""

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re

if __package__:
    from . import protocol
    from .store import (
        _transcript_path, get_brain_dir, read_conversation_turns,
        render_agy_delta_markdown, short_title, validate_conv_id,
    )
else:
    import protocol
    from store import (
        _transcript_path, get_brain_dir, read_conversation_turns,
        render_agy_delta_markdown, short_title, validate_conv_id,
    )


def fetch_ls_conversations(limit: int = 25) -> dict[str, dict]:
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    if not token.strip() or not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", address):
        return {}
    try:
        # HTTPConnection neither follows redirects nor consults proxy settings.
        with closing(http.client.HTTPConnection(address, timeout=1.5)) as conn:
            conn.request("POST", "/product.v1.ConversationService/ListConversations",
                         json.dumps({"pageSize": limit, "includeArchived": False}),
                         {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                          "x-antigravity-csrf-token": token})
            response = conn.getresponse()
            if response.status != 200:
                return {}
            data = json.loads(response.read())
        conversations = {}
        for item in data.get("conversations", []):
            conv_id = item.get("conversationId") or item.get("id")
            if not conv_id:
                continue
            state = item.get("state") or {}
            summary = state.get("summary") or ""
            title = (item.get("annotations") or {}).get("title") or summary
            info = {
                "title": title, "summary": summary,
                "run_state": state.get("runState") or item.get("runState") or "",
                "update_time": item.get("updateTime") or state.get("updateTime") or "",
            }
            if not isinstance(conv_id, str) or not all(isinstance(v, str) for v in info.values()):
                return {}
            conversations[conv_id] = info
        return conversations
    except Exception:
        return {}


def list_agy_conversations(limit: int = 20, brain_dir: Path | None = None) -> list[dict]:
    limit = min(50, max(1, int(limit)))
    root = get_brain_dir(brain_dir)
    if root.is_symlink() or not root.is_dir():
        return []
    candidates = []
    for entry in root.iterdir():
        try:
            path = _transcript_path(root, entry.name)
            if path.is_file():
                candidates.append((path.stat().st_mtime_ns, entry.name))
        except (OSError, protocol.ProtocolError):
            continue
    metadata = fetch_ls_conversations(max(25, limit))
    result = []
    for _, conv_id in sorted(candidates, reverse=True):
        try:
            transcript = read_conversation_turns(conv_id, root)
        except (OSError, protocol.ProtocolError):
            continue
        if not transcript["first_user_text"]:
            continue
        info = metadata.get(conv_id, {})
        title = info.get("title") or transcript["first_user_text"]
        result.append(dict(conv_id=conv_id, title=title, short_title=short_title(title),
                           turns_count=transcript["total_turns"], latest_step=transcript["latest_step"],
                           updated_at=transcript["updated_at"], run_state=info.get("run_state", "")))
        if len(result) == limit:
            break
    return result
