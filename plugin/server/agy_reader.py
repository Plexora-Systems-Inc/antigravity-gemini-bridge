"""Local Antigravity transcripts and optional loopback conversation metadata."""

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote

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


def read_summary_db_metadata(brain_dir: Path | None = None) -> dict[str, dict]:
    """Read sidebar titles and project names from conversation_summaries.db (read-only)."""
    root = get_brain_dir(brain_dir)
    if root.is_symlink():
        return {}
    try:
        db_path = protocol.safe_child_path(root.parent, "conversation_summaries.db")
    except protocol.ProtocolError:
        return {}
    if not db_path.is_file():
        return {}
    uri = f"file:{quote(str(db_path))}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT conversation_id, title, project_id, non_top_level,
                       parent_conversation_id, last_modified_time
                FROM conversation_summaries
            """).fetchall()
            project_by_conv: dict[str, str] = {}
            try:
                for prow in conn.execute("""
                    SELECT conversation_id, MAX(project) AS project
                    FROM conversations_fts
                    WHERE project != ''
                    GROUP BY conversation_id
                """):
                    cid = prow["conversation_id"]
                    proj = prow["project"]
                    if isinstance(cid, str) and isinstance(proj, str) and proj.strip():
                        project_by_conv[cid] = proj.strip()
            except sqlite3.Error:
                pass
    except (OSError, sqlite3.Error):
        return {}

    project_by_pid: dict[str, str] = {}
    for row in rows:
        cid = row["conversation_id"]
        pid = row["project_id"] or ""
        if pid and cid in project_by_conv and pid not in project_by_pid:
            project_by_pid[pid] = project_by_conv[cid]

    meta: dict[str, dict] = {}
    for row in rows:
        cid = row["conversation_id"]
        if not isinstance(cid, str) or not cid:
            continue
        raw_title = (row["title"] or "").strip() if isinstance(row["title"], str) else ""
        pid = row["project_id"] or ""
        project = project_by_conv.get(cid) or project_by_pid.get(pid) or ""
        display = f"{project}/{raw_title}" if project and raw_title else raw_title
        meta[cid] = {
            "raw_title": raw_title,
            "project": project,
            "display_title": display,
            "is_subagent": bool(row["non_top_level"]) or bool(row["parent_conversation_id"]),
            "update_time": str(row["last_modified_time"] or ""),
        }
    return meta


def resolve_conversation_display(conv_id: str, brain_dir: Path | None = None) -> dict:
    """Return canonical title/project/short_title for one Antigravity conversation."""
    db_info = read_summary_db_metadata(brain_dir).get(conv_id, {})
    raw_title = db_info.get("raw_title", "")
    project = db_info.get("project", "")
    display = db_info.get("display_title", "")
    if not display:
        ls_info = fetch_ls_conversations(25).get(conv_id, {})
        ls_title = (ls_info.get("title") or "").strip()
        if ls_title:
            raw_title = ls_title
            display = f"{project}/{ls_title}" if project else ls_title
    return {
        "title": display,
        "raw_title": raw_title,
        "project": project,
        "short_title": short_title(raw_title or display),
    }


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
    summary_meta = read_summary_db_metadata(root)
    ls_meta = fetch_ls_conversations(max(25, limit))
    result = []
    for _, conv_id in sorted(candidates, reverse=True):
        db_info = summary_meta.get(conv_id, {})
        if db_info.get("is_subagent"):
            continue
        try:
            transcript = read_conversation_turns(conv_id, root)
        except (OSError, protocol.ProtocolError):
            continue
        if not transcript["first_user_text"]:
            continue
        ls_info = ls_meta.get(conv_id, {})
        project = db_info.get("project", "")
        conv_title = db_info.get("raw_title") or ls_info.get("title") or ""
        if db_info.get("display_title"):
            title = db_info["display_title"]
        elif ls_info.get("title"):
            title = f"{project}/{ls_info['title']}" if project else ls_info["title"]
        else:
            title = transcript["first_user_text"]
        result.append(dict(
            conv_id=conv_id,
            title=title,
            conversation_title=conv_title or title,
            project_name=project,
            short_title=short_title(conv_title or title),
            turns_count=transcript["total_turns"],
            latest_step=transcript["latest_step"],
            updated_at=transcript["updated_at"],
            run_state=ls_info.get("run_state", ""),
        ))
        if len(result) == limit:
            break
    return result
