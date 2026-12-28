"""Expose the local Gemini store over newline-delimited MCP stdio."""

import json
import logging
import sqlite3
import sys

if __package__:
    from . import __version__, protocol
    from .store import BridgeStore
else:
    from __init__ import __version__
    import protocol
    from store import BridgeStore


PROTOCOL_VERSIONS = ("2025-11-25", "2025-03-26", "2024-11-05")
MAX_LINE_BYTES = 2 * 1024 * 1024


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


TOOLS = {
    "list_gemini_chats": (
        "List metadata for recently synced Gemini chats.",
        BridgeStore.list_chats,
        _input_schema(limit=_integer(15, 1, 100), project={"type": "string", "default": ""}),
    ),
    "get_latest_gemini_chat": (
        "Read the tail of the most recently synced Gemini chat within a character budget.",
        BridgeStore.get_latest_chat,
        _input_schema(
            last_n_turns=_integer(6, 1, 200), max_chars=_integer(12000, 200, 64000),
            project={"type": "string", "default": ""},
        ),
    ),
    "search_gemini_chats": (
        "Search synced Gemini chats and return matching turn indices and snippets.",
        BridgeStore.search_chats,
        _input_schema(
            required=("query",), query={"type": "string"}, limit=_integer(10, 1, 50),
            project={"type": "string", "default": ""},
        ),
    ),
    "get_gemini_chat_turns": (
        "Read a zero-based turn range with an exclusive end and a continuation cursor.",
        BridgeStore.get_chat_turns,
        _input_schema(
            required=("chat_id",), chat_id={"type": "string"},
            start_turn=_integer(0, 0), end_turn=_integer(10, 0),
            max_chars=_integer(16000, 200, 64000), char_offset=_integer(0, 0),
        ),
    ),
    "publish_to_gemini": (
        "Queue a Markdown brief for review in the matching Gemini tab.",
        BridgeStore.publish_outbox,
        _input_schema(
            required=("chat_id", "title", "markdown_brief"),
            chat_id={"type": "string"}, title={"type": "string"},
            markdown_brief={"type": "string"}, workspace={"type": "string", "default": ""},
            overwrite={"type": "boolean", "default": False},
        ),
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
            if not _valid_string(value):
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
        if method not in ("initialize", "ping", "tools/list", "tools/call"):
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
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gemini-bridge-web", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [
                {"name": name, "description": description, "inputSchema": schema}
                for name, (description, _, schema) in TOOLS.items()
            ]}
        else:
            return self.call_tool(request_id, params)
        return _result(request_id, result)

    def call_tool(self, request_id, params):
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return _error(-32602, "Unknown tool", request_id)
        _, operation, schema = TOOLS[name]
        arguments = params.get("arguments", {})
        if not _valid_arguments(arguments, schema):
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
            return _result(request_id, _tool_result(value))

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
