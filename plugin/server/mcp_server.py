"""Expose the local Gemini store over newline-delimited MCP stdio."""

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys

if __package__:
    from . import __version__, agy_reader, protocol
    from .store import BridgeStore
else:
    server_dir = str(Path(__file__).resolve().parent)
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    from __init__ import __version__
    import agy_reader
    import protocol
    from store import BridgeStore


PROTOCOL_VERSIONS = ("2025-11-25", "2025-03-26", "2024-11-05")
MAX_LINE_BYTES = 2 * 1024 * 1024
PANEL_URI = "ui://gemini-bridge/panel.html"
PANEL_MIME = "text/html;profile=mcp-app"
PANEL_RESOURCE = {"uri": PANEL_URI, "mimeType": PANEL_MIME,
                  "_meta": {"ui": {"prefersBorder": False}}}
APP_ONLY = {"ui": {"visibility": ["app"]}}


def _iso_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def panel_state(store, chat_id="", query="", limit=20):
    if query:
        # Search ranks turns. Keep the best hit per chat and fetch only its metadata.
        matches = {}
        for hit in store.search_chats(query, limit=50):
            key = hit["chat_id"]
            if key not in matches:
                hit["turns_count"] = store.get_chat_turns(key, end_turn=0)["total_turns"]
                matches[key] = hit
                if len(matches) == limit:
                    break
        chats = list(matches.values())
    else:
        chats = store.list_chats(limit=limit)
    bindings = store.list_bindings()
    active = next((b for b in bindings if b["chat_id"] == chat_id),
                  bindings[0] if bindings else None)
    return {
        "version": __version__, "generated_at": _iso_utc(), "token_cost": 0,
        "chats": chats, "bindings": bindings, "active_binding": active,
        "agy_conversations": agy_reader.list_agy_conversations(limit=20),
        "active_conv_hint": os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or None,
        "query": query,
    }


def open_bridge_panel(store, chat_id="", agy_conv_id="", agy_title=""):
    if chat_id and agy_conv_id:
        store.bind_chat(chat_id, agy_conv_id, agy_title=agy_title)
    return panel_state(store, chat_id=chat_id)


def bridge_bind_chat(store, chat_id, action="bind", agy_conv_id="", agy_title="",
                     auto_watch=True, mark_current_synced=False):
    if action == "unbind":
        store.unbind_chat(chat_id)
    elif action == "set_auto_watch":
        existing = store.get_sync_status(chat_id)
        if not existing["bound"]:
            raise protocol.ProtocolError("not_bound", "Chat is not bound")
        store.bind_chat(chat_id, existing["agy_conv_id"], agy_title=existing["agy_title"],
                        auto_watch=auto_watch)
    else:
        store.bind_chat(chat_id, agy_conv_id, agy_title=agy_title, auto_watch=auto_watch,
                        mark_current_synced=mark_current_synced)
    return panel_state(store, chat_id=chat_id)


def bridge_pull_delta(store, chat_id, max_chars=24000, mark_synced=True):
    delta = store.pull_gemini_delta(chat_id, max_chars=max_chars, mark_synced=mark_synced)
    return {"delta": delta, "state": panel_state(store, chat_id=chat_id)}


def _integer(default, minimum, maximum=None):
    schema = {"type": "integer", "default": default, "minimum": minimum}
    if maximum is not None:
        schema["maximum"] = maximum
    return schema


def _input_schema(required=(), **properties):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def _tool(operation, description, schema, *, title=None, meta=None):
    definition = {"description": description, "inputSchema": schema}
    if title:
        definition.update(title=title, _meta=meta)
    return operation, definition


TOOLS = {
    "list_gemini_chats": _tool(
        BridgeStore.list_chats,
        "List metadata for recently synced Gemini chats.",
        _input_schema(limit=_integer(15, 1, 100), project={"type": "string", "default": ""}),
    ),
    "get_latest_gemini_chat": _tool(
        BridgeStore.get_latest_chat,
        "Read the tail of the most recently synced Gemini chat within a character budget.",
        _input_schema(
            last_n_turns=_integer(6, 1, 200), max_chars=_integer(12000, 200, 64000),
            project={"type": "string", "default": ""},
        ),
    ),
    "search_gemini_chats": _tool(
        BridgeStore.search_chats,
        "Search synced Gemini chats and return matching turn indices and snippets.",
        _input_schema(
            required=("query",), query={"type": "string"}, limit=_integer(10, 1, 50),
            project={"type": "string", "default": ""},
        ),
    ),
    "get_gemini_chat_turns": _tool(
        BridgeStore.get_chat_turns,
        "Read a zero-based turn range with an exclusive end and a continuation cursor.",
        _input_schema(
            required=("chat_id",), chat_id={"type": "string"},
            start_turn=_integer(0, 0), end_turn=_integer(10, 0),
            max_chars=_integer(16000, 200, 64000), char_offset=_integer(0, 0),
        ),
    ),
    "publish_to_gemini": _tool(
        BridgeStore.publish_outbox,
        "Queue a Markdown brief for review in the matching Gemini tab.",
        _input_schema(
            required=("chat_id", "title", "markdown_brief"),
            chat_id={"type": "string"}, title={"type": "string"},
            markdown_brief={"type": "string"}, workspace={"type": "string", "default": ""},
            overwrite={"type": "boolean", "default": False},
        ),
    ),
    "open_bridge_panel": _tool(
        open_bridge_panel,
        "Open Gemini Bridge. Providing both IDs binds the chat to the Antigravity conversation.",
        _input_schema(chat_id={"type": "string", "default": ""},
                      agy_conv_id={"type": "string", "default": ""},
                      agy_title={"type": "string", "default": ""}),
        title="Gemini Bridge",
        meta={
            "ui": {"resourceUri": PANEL_URI, "visibility": ["model", "app"]},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": "Gemini Bridge"},
                {"type": "global", "title": "Gemini Bridge"},
            ]},
        },
    ),
    "bridge_panel_state": _tool(
        panel_state,
        "Refresh local chats, bindings and Antigravity conversations without using LLM tokens.",
        _input_schema(chat_id={"type": "string", "default": ""},
                      query={"type": "string", "default": ""}, limit=_integer(20, 1, 50)),
        title="Bridge Panel State", meta=APP_ONLY,
    ),
    "bridge_bind_chat": _tool(
        bridge_bind_chat,
        "Bind or unbind a Gemini chat, or change its auto-watch setting.",
        _input_schema(
            required=("chat_id",), chat_id={"type": "string"},
            action={"type": "string", "enum": ["bind", "unbind", "set_auto_watch"],
                    "default": "bind"},
            agy_conv_id={"type": "string", "default": ""},
            agy_title={"type": "string", "default": ""},
            auto_watch={"type": "boolean", "default": True},
            mark_current_synced={"type": "boolean", "default": False},
        ),
        title="Bind Gemini Chat", meta=APP_ONLY,
    ),
    "bridge_pull_delta": _tool(
        bridge_pull_delta,
        "Read unsynced Gemini turns as untrusted Markdown and optionally advance the cursor.",
        _input_schema(required=("chat_id",), chat_id={"type": "string"},
                      max_chars=_integer(24000, 500, 64000),
                      mark_synced={"type": "boolean", "default": True}),
        title="Pull Gemini Delta", meta=APP_ONLY,
    ),
}


def _valid_string(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_arguments(arguments, schema):
    if not isinstance(arguments, dict):
        return False
    if not all(key in arguments for key in schema.get("required", ())):
        return False
    for key, value in arguments.items():
        field = schema["properties"].get(key)
        if field is None:
            return False
        if field["type"] == "integer":
            if type(value) is not int or value < field["minimum"]:
                return False
            if "maximum" in field and value > field["maximum"]:
                return False
        elif field["type"] == "string":
            if not _valid_string(value) or ("enum" in field and value not in field["enum"]):
                return False
        elif type(value) is not bool:
            return False
    return True


def _error(code, message, request_id=None):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _tool_result(value, is_error=False):
    return {
        "content": [
            {"type": "text", "text": json.dumps(value, ensure_ascii=False,
                                               indent=None if is_error else 2)}
        ],
        "isError": is_error,
    }


def _panel_result(value):
    if "delta" in value:
        summary = f"Pulled {value['delta']['delta_turns']} Gemini turns as untrusted data."
    else:
        summary = (f"Gemini Bridge · {len(value['chats'])} chats shown · "
                   f"{len(value['bindings'])} bindings · 0 tokens per refresh")
    return {"content": [{"type": "text", "text": summary}],
            "structuredContent": value, "isError": False}


class MCPServer:
    def __init__(self):
        self.store = None
        self.logger = None

    def handle_request(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _error(-32600, "Invalid Request")
        method = request.get("method")
        if not isinstance(method, str):
            return _error(-32600, "Invalid Request")
        if method.startswith("notifications/") or "id" not in request:
            return None

        request_id = request["id"]
        if request_id is not None and type(request_id) is not int and not _valid_string(request_id):
            return _error(-32600, "Invalid Request")
        if method not in ("initialize", "ping", "tools/list", "tools/call",
                          "resources/list", "resources/read"):
            return _error(-32601, "Method not found", request_id)
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(-32602, "Invalid params", request_id)

        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in PROTOCOL_VERSIONS:
                version = PROTOCOL_VERSIONS[0]
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False},
                                 "resources": {"listChanged": False}},
                "serverInfo": {"name": "gemini-bridge-web", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "resources/list":
            result = {"resources": [{
                **PANEL_RESOURCE, "name": "Gemini Bridge Panel",
                "description": "Interactive panel to browse, bind, watch, and sync Gemini web "
                               "conversations with Antigravity.",
            }]}
        elif method == "resources/read":
            if params.get("uri") != PANEL_URI:
                return _error(-32602, "Unknown resource URI", request_id)
            override = os.environ.get("AGB_PANEL_HTML", "").strip()
            try:
                path = (Path(override).expanduser() if override
                        else Path(__file__).resolve().parent / "panel.html")
                html = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError, RuntimeError):
                return _error(-32603, "Could not load Gemini Bridge panel", request_id)
            result = {"contents": [{**PANEL_RESOURCE, "text": html}]}
        elif method == "tools/list":
            result = {"tools": [
                {"name": name, **definition} for name, (_, definition) in TOOLS.items()
            ]}
        else:
            return self.call_tool(request_id, params)
        return _result(request_id, result)

    def call_tool(self, request_id, params):
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return _error(-32602, "Unknown tool", request_id)
        operation, definition = TOOLS[name]
        arguments = params.get("arguments", {})
        if not _valid_arguments(arguments, definition["inputSchema"]):
            return _error(-32602, "Invalid tool arguments", request_id)

        try:
            if self.store is None:
                data_dir = protocol.get_data_dir()
                if self.logger is None:
                    self.logger = protocol.setup_logger(data_dir, name="agb.mcp")
                self.store = BridgeStore(data_dir)
            value = operation(self.store, **arguments)
        except protocol.ProtocolError as exc:
            code, message = exc.code, exc.message
        except KeyError:
            code, message = "chat_not_found", "Chat not found"
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            code, message = "store_error", "Unable to access the Gemini bridge store"
        else:
            self.logger.info("method=tools/call tool=%s status=ok", name)
            result = _panel_result(value) if "_meta" in definition else _tool_result(value)
            return _result(request_id, result)

        if self.logger is not None:
            self.logger.warning("method=tools/call tool=%s status=%s", name, code)
        return _result(request_id, _tool_result(protocol.make_error_response(code, message), True))


def _reject_constant(value):
    raise ValueError("Non-JSON numeric constant")


def _write_response(stream, response):
    stream.write((json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
    stream.flush()


def main():
    protocol.configure_binary_stdio()
    # File logging failures must stay off the stdio transport.
    logging.raiseExceptions = False
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    server = MCPServer()
    while line := stdin.readline(MAX_LINE_BYTES + 1):
        if len(line) > MAX_LINE_BYTES:
            _write_response(stdout, _error(-32600, "Invalid Request"))
            while line and not line.endswith(b"\n"):
                line = stdin.readline(MAX_LINE_BYTES + 1)
            continue
        try:
            request = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            response = _error(-32700, "Parse error")
        else:
            response = server.handle_request(request)
        if response is not None:
            _write_response(stdout, response)
    return 0


if __name__ == "__main__":
    sys.exit(main())
