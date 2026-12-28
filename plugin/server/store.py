"""Canonical Markdown files, rebuildable SQLite search index and brief delivery."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile

if __package__:
    from . import protocol
else:
    import protocol


DATA_MARKER_NAME = ".bridge_data_marker.json"
DATA_MARKER_PAYLOAD = {"managed_by": "antigravity-gemini-bridge", "schema_version": 1}
LOCK_FILENAME = ".bridge.lock"
FORMAT_VERSION = 1

_CJK_CLASS = r"\u4e00-\u9fff\u3400-\u4dbf\u3040-\u309f\u30a0-\u30ff\uac00-\ud7af"
_CJK_RUN = re.compile(f"[{_CJK_CLASS}]+")
_NON_CJK_PART = re.compile(f"[^{_CJK_CLASS}]+|[{_CJK_CLASS}]+")
_WORDS = re.compile(r"\w+", re.UNICODE)


def _tokens(text):
    for match in _WORDS.finditer(text):
        for part in _NON_CJK_PART.findall(match.group()):
            if _CJK_RUN.fullmatch(part):
                if len(part) == 1:
                    yield part
                else:
                    for i in range(len(part) - 1):
                        yield part[i:i + 2]
            else:
                yield part.lower()


def tokenize_for_fts(text: str) -> str:
    return " ".join(_tokens(text))


def build_fts_plan(query: str) -> tuple[str | None, list[str]]:
    terms, singles = [], []
    for token in dict.fromkeys(_tokens(query)):
        if len(token) == 1 and _CJK_RUN.fullmatch(token):
            singles.append(token)
        else:
            terms.append('"' + token.replace('"', '""') + '"')
    return " AND ".join(terms) or None, singles


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def compute_content_hash(turns: list[dict], title: str = "", project_tag: str = "") -> str:
    data = {"title": title, "project_tag": project_tag,
            "turns": [{"role": t["role"], "content": t["content"]} for t in turns]}
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _frontmatter(fields: dict) -> str:
    lines = [f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()]
    return "---\n" + "\n".join(lines) + "\n---\n"


def _line(text, pos):
    end = text.find("\n", pos)
    if end < 0:
        raise ValueError("Truncated Markdown record")
    return text[pos:end], end + 1


def _parse_header(text):
    if not text.startswith("---\n"):
        raise ValueError("Missing frontmatter")
    fields = {}
    pos = 4
    while True:
        line, pos = _line(text, pos)
        if line == "---":
            return fields, pos
        key, sep, raw = line.partition(": ")
        if not sep or not key or key in fields:
            raise ValueError("Invalid frontmatter field")
        fields[key] = json.loads(raw)


def _parse_marker(text, pos, kind):
    line, pos = _line(text, pos)
    prefix = f"<!-- agb-{kind}-v1 "
    if not line.startswith(prefix) or not line.endswith(" -->"):
        raise ValueError(f"Invalid {kind} marker")
    meta = json.loads(line[len(prefix):-4])
    if (not isinstance(meta, dict) or type(meta.get("chars")) is not int
            or meta["chars"] < 0):
        raise ValueError("Invalid content length")
    return meta, pos


def _chat_fields(chat):
    turns = chat["turns"]
    project = chat.get("project_tag", "")
    return {
        "format_version": FORMAT_VERSION,
        "chat_id": chat["chat_id"],
        "title": chat["title"],
        "url": chat["url"],
        "project_tag": project,
        "updated_at": chat.get("updated_at") or _now(),
        "turns_count": len(turns),
        "content_hash": compute_content_hash(turns, chat["title"], project),
    }


def _render_chat(fields, turns):
    parts = [_frontmatter(fields)]
    for index, turn in enumerate(turns):
        role, content = turn["role"], turn["content"]
        meta = {"index": index, "role": role, "chars": len(content)}
        parts.extend((f"<!-- agb-turn-v1 {json.dumps(meta)} -->\n",
                      f"### Turn {index} — {role.title()}\n\n", content, "\n\n"))
    return "".join(parts)


def render_chat_markdown(chat: dict) -> str:
    return _render_chat(_chat_fields(chat), chat["turns"])


def parse_chat_markdown(text: str) -> dict:
    fields, pos = _parse_header(text)
    count = fields.get("turns_count")
    if (type(fields.get("format_version")) is not int
            or fields["format_version"] != FORMAT_VERSION
            or type(count) is not int or count < 1
            or not isinstance(fields.get("updated_at"), str)
            or not fields["updated_at"] or "project_tag" not in fields):
        raise ValueError("Invalid chat frontmatter")
    turns = []
    for index in range(count):
        meta, pos = _parse_marker(text, pos, "turn")
        role = meta.get("role")
        if (type(meta.get("index")) is not int or meta["index"] != index
                or role not in ("user", "model")):
            raise ValueError("Invalid turn metadata")
        heading = f"### Turn {index} — {role.title()}\n\n"
        if not text.startswith(heading, pos):
            raise ValueError("Invalid turn heading")
        pos += len(heading)
        end = pos + meta["chars"]
        if end > len(text) or not text.startswith("\n\n", end):
            raise ValueError("Invalid turn boundary")
        turns.append({"role": role, "content": text[pos:end]})
        pos = end + 2
    if pos != len(text):
        raise ValueError("Unexpected data after final turn")
    fields["turns"] = turns
    try:
        protocol.validate_chat(fields)
    except protocol.ProtocolError as exc:
        raise ValueError(exc.message) from exc
    fields["updated_at"].encode("utf-8")
    digest = compute_content_hash(turns, fields["title"], fields["project_tag"])
    if fields.get("content_hash") != digest:
        raise ValueError("Chat content hash mismatch")
    return fields


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            if os.name != "nt":
                raise
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class FileLock:
    """Open a separate handle per acquisition so threads also serialize."""

    def __init__(self, lock_path: Path):
        self.path = lock_path

    def __enter__(self):
        self.file = self.path.open("a+b")
        if os.name != "nt":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        try:
            if os.name == "nt":
                import msvcrt
                if self.file.tell() == 0:
                    self.file.write(b"\0")
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX)
        except BaseException:
            self.file.close()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
    project_tag TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
    turns_count INTEGER NOT NULL, content_hash TEXT NOT NULL, md_path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    chat_id TEXT NOT NULL REFERENCES chats(chat_id), turn_index INTEGER NOT NULL,
    role TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY(chat_id, turn_index)
);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    chat_id UNINDEXED, turn_index UNINDEXED, title, content, tokenize='unicode61'
);
"""


def _index_chat(db, fields, turns, path, *, replace=False):
    chat_id = fields["chat_id"]
    db.execute("""
        INSERT INTO chats VALUES (:chat_id, :title, :url, :project_tag, :updated_at,
                                 :turns_count, :content_hash, :md_path)
        ON CONFLICT(chat_id) DO UPDATE SET
            title=excluded.title, url=excluded.url, project_tag=excluded.project_tag,
            updated_at=excluded.updated_at, turns_count=excluded.turns_count,
            content_hash=excluded.content_hash, md_path=excluded.md_path
    """, {**fields, "md_path": str(path)})
    if replace:
        db.execute("DELETE FROM turns WHERE chat_id=?", (chat_id,))
        db.execute("DELETE FROM turns_fts WHERE chat_id=?", (chat_id,))
    db.executemany("INSERT INTO turns VALUES (?, ?, ?, ?)", (
        (chat_id, i, t["role"], t["content"]) for i, t in enumerate(turns)
    ))
    title = tokenize_for_fts(fields["title"])
    db.executemany("INSERT INTO turns_fts VALUES (?, ?, ?, ?)", (
        (chat_id, i, title, tokenize_for_fts(t["content"])) for i, t in enumerate(turns)
    ))


def _bounded(value, low, high):
    return min(high, max(low, int(value)))


def _read_text(path):
    # Universal newline conversion would invalidate the stored codepoint counts.
    return path.read_bytes().decode("utf-8")


_KNOWN_DATA_ENTRIES = frozenset({
    DATA_MARKER_NAME, LOCK_FILENAME, "chats", "outbox", "runtime", "extension",
    "index.db", "index.db-wal", "index.db-shm",
    "bridge.log", "bridge.log.1", "bridge.log.2",
})


def _tighten_mode(path: Path, mode: int) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


class BridgeStore:
    def __init__(self, data_dir: Path | None = None):
        self.data_dir = data_dir or protocol.get_data_dir()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _tighten_mode(self.data_dir, 0o700)
        with self._lock():
            marker = protocol.safe_child_path(self.data_dir, DATA_MARKER_NAME)
            if marker.exists():
                payload = json.loads(_read_text(marker))
                if (not isinstance(payload, dict)
                        or payload.get("managed_by") != DATA_MARKER_PAYLOAD["managed_by"]):
                    raise protocol.ProtocolError("invalid_marker", "Data directory owner mismatch")
            else:
                unknown = [entry.name for entry in self.data_dir.iterdir()
                           if entry.name not in _KNOWN_DATA_ENTRIES]
                if unknown:
                    raise protocol.ProtocolError(
                        "invalid_marker",
                        f"Refusing to adopt non-empty directory without bridge marker: {', '.join(sorted(unknown))}",
                    )
                atomic_write_text(marker, json.dumps(DATA_MARKER_PAYLOAD) + "\n")
            self.chats_dir = protocol.safe_child_path(self.data_dir, "chats")
            self.outbox_dir = protocol.safe_child_path(self.data_dir, "outbox")
            for directory in (self.chats_dir, self.outbox_dir,
                              protocol.safe_child_path(self.outbox_dir, "sent"),
                              protocol.safe_child_path(self.outbox_dir, "superseded")):
                directory.mkdir(mode=0o700, exist_ok=True)
                _tighten_mode(directory, 0o700)
            with self._connect(initialize=True):
                pass

    def _lock(self):
        return FileLock(protocol.safe_child_path(self.data_dir, LOCK_FILENAME))

    @contextmanager
    def _connect(self, initialize=False):
        db_path = protocol.safe_child_path(self.data_dir, "index.db")
        db = sqlite3.connect(db_path, timeout=3)
        try:
            _tighten_mode(db_path, 0o600)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=3000")
            db.execute("PRAGMA foreign_keys=ON")
            if initialize:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(db_path) + suffix)
                if sidecar.exists() and not sidecar.is_symlink():
                    _tighten_mode(sidecar, 0o600)
            with db:
                yield db
        finally:
            db.close()

    def upsert_chat(self, chat: dict, force_replace: bool = False) -> dict:
        chat = protocol.validate_chat(chat)
        if not isinstance(force_replace, bool):
            raise protocol.ProtocolError("invalid_request", "force_replace must be boolean")
        chat_id, turns = chat["chat_id"], chat["turns"]
        with self._lock(), self._connect() as db:
            path = protocol.safe_child_path(self.chats_dir, chat_id + ".md")
            previous = db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
            pending = self._pending(chat_id)
            count = previous["turns_count"] if previous else 0
            result = {"ok": True, "chat_id": chat_id, "turns_count": len(turns),
                      "previous_turns_count": count, "has_outbox": pending is not None,
                      "outbox_brief_id": pending["brief_id"] if pending else None}
            if len(turns) < count and not force_replace:
                return dict(result, status="partial_shrink_blocked")
            fields = _chat_fields(chat)
            if previous and previous["content_hash"] == fields["content_hash"]:
                if not path.exists():
                    fields.update(updated_at=previous["updated_at"], url=previous["url"])
                    atomic_write_text(path, _render_chat(fields, turns))
                return dict(result, status="unchanged")
            atomic_write_text(path, _render_chat(fields, turns))
            db.execute("BEGIN IMMEDIATE")
            _index_chat(db, fields, turns, path, replace=previous is not None)
            return dict(result, status="updated" if previous else "created")

    def list_chats(self, limit: int = 15, project: str = "") -> list[dict]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT * FROM chats WHERE (?='' OR project_tag=?)
                ORDER BY updated_at DESC, chat_id ASC LIMIT ?
            """, (project, project, _bounded(limit, 1, 100)))
            return [dict(row) for row in rows]

    def get_latest_chat(self, last_n_turns: int = 6, max_chars: int = 12000,
                        project: str = "") -> dict | None:
        limit = _bounded(last_n_turns, 1, 200)
        budget = _bounded(max_chars, 200, 64000)
        with self._connect() as db:
            db.execute("BEGIN")
            chat = db.execute("""
                SELECT * FROM chats WHERE (?='' OR project_tag=?)
                ORDER BY updated_at DESC, chat_id ASC LIMIT 1
            """, (project, project)).fetchone()
            if not chat:
                return None
            rows = db.execute("""
                SELECT turn_index, role, content FROM turns
                WHERE chat_id=? ORDER BY turn_index DESC LIMIT ?
            """, (chat["chat_id"], limit))
            turns = []
            truncated = chat["turns_count"] > limit
            for row in rows:
                turn = dict(row)
                if len(turn["content"]) > budget:
                    truncated = True
                    if budget:
                        turn["content"] = turn["content"][-budget:]
                        turns.append(turn)
                    break
                turns.append(turn)
                budget -= len(turn["content"])
            return dict(chat, total_turns=chat["turns_count"], truncated=truncated,
                        turns=turns[::-1])

    def get_chat_turns(self, chat_id: str, start_turn: int = 0, end_turn: int = 10,
                       max_chars: int = 16000, char_offset: int = 0) -> dict:
        protocol.validate_identifier(chat_id, "chat_id")
        budget = _bounded(max_chars, 200, 64000)
        with self._connect() as db:
            db.execute("BEGIN")
            chat = db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
            if not chat:
                raise protocol.ProtocolError("chat_not_found", "Chat not found")
            total = chat["turns_count"]
            start = _bounded(start_turn, 0, total)
            end = _bounded(end_turn, start, total)
            rows = db.execute("""
                SELECT turn_index, role, content FROM turns
                WHERE chat_id=? AND turn_index>=? AND turn_index<? ORDER BY turn_index
            """, (chat_id, start, end))
            turns, cursor = [], None
            offset = max(0, int(char_offset))
            for row in rows:
                turn = dict(row)
                content = turn["content"]
                turn["content"] = content[offset:offset + budget]
                if turn["content"] or not content:
                    turns.append(turn)
                if offset + budget < len(content):
                    cursor = {"start_turn": row["turn_index"], "char_offset": offset + budget}
                    break
                budget -= len(turn["content"])
                offset = 0
            return dict(chat, turns=turns, total_turns=total, truncated=cursor is not None,
                        next_cursor=cursor)

    def search_chats(self, query: str, limit: int = 10, project: str = "") -> list[dict]:
        match, singles = build_fts_plan(query)
        if not match and not singles:
            return []
        rank = "bm25(turns_fts)" if match else "0.0"
        sql = f"""
            SELECT c.chat_id, c.title, c.url, c.project_tag, c.updated_at,
                   t.turn_index, t.role, t.content, {rank} AS score
            FROM turns t JOIN chats c ON c.chat_id=t.chat_id
        """
        conditions, params = [], []
        if match:
            sql += """ JOIN turns_fts ON turns_fts.chat_id=t.chat_id
                       AND turns_fts.turn_index=t.turn_index"""
            conditions.append("turns_fts MATCH ?")
            params.append(match)
        if singles:
            # Keep the SQL expression depth constant even for many isolated characters.
            conditions.append("""NOT EXISTS (
                SELECT 1 FROM single_terms
                WHERE t.content NOT LIKE pattern AND c.title NOT LIKE pattern
            )""")
        if project:
            conditions.append("c.project_tag=?")
            params.append(project)
        sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY score, c.updated_at DESC, c.chat_id, t.turn_index LIMIT ?"
        params.append(_bounded(limit, 1, 50))
        # FTS stores pre-tokenized text. Build snippets from the original instead.
        first = next(_tokens(query))
        results = []
        with self._connect() as db:
            if singles:
                db.execute("CREATE TEMP TABLE single_terms(pattern TEXT)")
                db.executemany("INSERT INTO single_terms VALUES (?)",
                               ((f"%{term}%",) for term in singles))
            for row in db.execute(sql, params):
                hit = dict(row)
                content = hit.pop("content")
                start = max(0, content.lower().find(first) - 80)
                hit["snippet"] = content[start:start + 320]
                results.append(hit)
        return results

    def _pending_path(self, chat_id):
        return protocol.safe_child_path(self.outbox_dir, chat_id + ".md")

    def _archive_path(self, folder, chat_id, brief_id):
        archive = protocol.safe_child_path(self.outbox_dir, folder)
        return protocol.safe_child_path(archive, f"{chat_id}__{brief_id}.md")

    def _pending(self, chat_id):
        path = self._pending_path(chat_id)
        if not path.exists():
            return None
        text = _read_text(path)
        fields, pos = _parse_header(text)
        meta, pos = _parse_marker(text, pos, "brief")
        protocol.validate_identifier(fields.get("brief_id"), "brief_id")
        if (fields.get("chat_id") != chat_id or len(text) - pos != meta["chars"]
                or not isinstance(fields.get("created_at"), str)
                or not isinstance(fields.get("title"), str)):
            raise ValueError("Invalid pending brief")
        return dict(fields, markdown=text[pos:])

    @staticmethod
    def _brief_text(brief):
        fields = brief.copy()
        body = fields.pop("markdown")
        meta = json.dumps({"chars": len(body)})
        return _frontmatter(fields) + f"<!-- agb-brief-v1 {meta} -->\n" + body

    @staticmethod
    def _response(chat_id, brief):
        fields = ("brief_id", "title", "markdown", "created_at")
        return {"ok": True, "exists": brief is not None, "chat_id": chat_id,
                **{key: brief[key] if brief else None for key in fields}}

    def publish_outbox(self, chat_id: str, title: str, markdown_brief: str,
                       workspace: str = "", overwrite: bool = False) -> dict:
        protocol.validate_identifier(chat_id, "chat_id")
        if (not all(isinstance(s, str) for s in (title, markdown_brief, workspace))
                or not isinstance(overwrite, bool)):
            raise protocol.ProtocolError("invalid_request", "Invalid brief fields")
        if len(markdown_brief.encode("utf-8")) > protocol.MAX_BRIEF_BYTES:
            raise protocol.ProtocolError("brief_too_large", "Brief exceeds UTF-8 byte limit")
        with self._lock():
            pending = self._pending(chat_id)
            if pending and not overwrite:
                raise protocol.ProtocolError(
                    "outbox_pending", f"Pending brief {pending['brief_id']} already exists"
                )
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            brief_id = f"b_{timestamp}_{secrets.token_hex(8)}"
            brief = {"brief_id": brief_id, "title": title, "created_at": _now(),
                     "source_workspace": workspace, "chat_id": chat_id, "markdown": markdown_brief}
            # Escapes and metadata can push a valid raw brief over the wire limit.
            protocol.encode_frame(self._response(chat_id, brief))
            path = self._pending_path(chat_id)
            text = self._brief_text(brief)
            if pending:
                archive = self._archive_path("superseded", chat_id, pending["brief_id"])
                os.replace(path, archive)
                try:
                    atomic_write_text(path, text)
                except BaseException:
                    os.replace(archive, path)
                    raise
            else:
                atomic_write_text(path, text)
            return {"ok": True, "chat_id": chat_id, "brief_id": brief_id,
                    "created_at": brief["created_at"]}

    def get_outbox(self, chat_id: str) -> dict:
        protocol.validate_identifier(chat_id, "chat_id")
        with self._lock():
            return self._response(chat_id, self._pending(chat_id))

    def ack_outbox(self, chat_id: str, brief_id: str) -> dict:
        protocol.validate_identifier(chat_id, "chat_id")
        protocol.validate_identifier(brief_id, "brief_id")
        result = {"ok": True, "chat_id": chat_id, "brief_id": brief_id}
        with self._lock():
            sent = self._archive_path("sent", chat_id, brief_id)
            if sent.is_file():
                return dict(result, status="already_acked")
            brief = self._pending(chat_id)
            if brief and brief["brief_id"] != brief_id:
                raise protocol.ProtocolError("brief_id_mismatch", "Pending brief ID changed")
            if not brief:
                raise protocol.ProtocolError("outbox_not_found", "No pending brief")
            brief.update(delivery_state="injected_into_composer", acked_at=_now())
            path = self._pending_path(chat_id)
            atomic_write_text(path, self._brief_text(brief))
            os.replace(path, sent)
            return dict(result, status="acked")

    def rebuild_index(self) -> dict:
        errors = []
        chats_indexed = turns_indexed = 0
        with self._lock(), self._connect(initialize=True) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM turns_fts")
            db.execute("DELETE FROM turns")
            db.execute("DELETE FROM chats")
            for path in sorted(self.chats_dir.glob("*.md")):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    protocol.safe_child_path(self.chats_dir, path.name)
                    fields = parse_chat_markdown(_read_text(path))
                    if fields["chat_id"] != path.stem:
                        raise ValueError("Chat ID does not match filename")
                except (ValueError, OSError, protocol.ProtocolError, RecursionError) as exc:
                    errors.append({"file": path.name, "error": str(exc)})
                    continue
                turns = fields.pop("turns")
                _index_chat(db, fields, turns, path)
                chats_indexed += 1
                turns_indexed += len(turns)
        return {"ok": True, "chats_indexed": chats_indexed, "turns_indexed": turns_indexed,
                "errors": errors}
