import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from plugin.server import __version__, protocol
from plugin.server.store import BridgeStore


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugin" / "server" / "mcp_server.py"
CHAT_FIXTURE = ROOT / "tests" / "fixtures" / "sample_chat_cjk.json"


class MCPServerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name) / "bridge"
        self.responses = Queue()
        self.process = subprocess.Popen(
            [sys.executable, str(SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ, AGY_GEMINI_BRIDGE_HOME=str(self.data_dir)),
        )
        self.reader = Thread(target=self._read_stdout, daemon=True)
        self.reader.start()
        self.addCleanup(self._finish_process)

    def _read_stdout(self):
        for line in self.process.stdout:
            self.responses.put(line)

    def _finish_process(self):
        try:
            self.process.stdin.close()
            exit_code = self.process.wait(timeout=5)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.reader.join(timeout=5)
            self.process.stdout.close()
            stderr = self.process.stderr.read()
            self.process.stderr.close()

        self.assertEqual(stderr, b"")
        self.assertEqual(exit_code, 0)
        while not self.responses.empty():
            self.fail(f"Unexpected stdout response: {self._response()!r}")

    def _write(self, raw):
        self.process.stdin.write(raw)
        self.process.stdin.flush()

    def _send(self, message):
        self._write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))

    def _response(self):
        try:
            line = self.responses.get(timeout=5)
        except Empty:
            self.fail("Timed out waiting for a flushed MCP response")
        self.assertTrue(line.endswith(b"\n"), line)
        message = json.loads(line.decode("utf-8"))
        self.assertEqual(message["jsonrpc"], "2.0")
        return message

    def _request(self, method, params=None, request_id=1):
        message = {"jsonrpc": "2.0", "method": method, "id": request_id}
        if params is not None:
            message["params"] = params
        self._send(message)
        response = self._response()
        self.assertEqual(response["id"], request_id)
        return response

    def _call(self, name, arguments=None, *, error=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        result = self._request("tools/call", params)["result"]
        self.assertIs(result["isError"], error is not None)
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(result["content"][0]["type"], "text")
        value = json.loads(result["content"][0]["text"])
        if error:
            self.assertIs(value["ok"], False)
            self.assertEqual(value["error"]["code"], error)
            self.assertTrue(value["error"]["message"])
        else:
            self.assertEqual(result["content"][0]["text"],
                             json.dumps(value, ensure_ascii=False, indent=2))
        return value

    def _seed(self):
        store = BridgeStore(self.data_dir)
        chat = json.loads(CHAT_FIXTURE.read_text(encoding="utf-8"))
        chat["turns"][-1]["content"] += "后续内容🧪" * 75
        store.upsert_chat(chat)
        store.upsert_chat(dict(chat, chat_id="other_chat", project_tag="other",
                               url="https://gemini.google.com/app/other_chat"))
        return store, chat

    def test_initialize_negotiates_protocol_without_touching_disk(self):
        versions = [
            (0, "2025-11-25", "2025-11-25"),
            ("init-旧版", "2025-03-26", "2025-03-26"),
            (2, "2024-11-05", "2024-11-05"),
            ("future", "2100-01-01", "2025-11-25"),
        ]
        for request_id, client, expected in versions:
            with self.subTest(client=client):
                response = self._request("initialize", {"protocolVersion": client}, request_id)
                self.assertEqual(response["result"], {
                    "protocolVersion": expected,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "gemini-bridge-web", "version": __version__},
                })
                self.assertFalse(self.data_dir.exists())

    def test_notifications_are_silent_and_ping_responds(self):
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._send({"jsonrpc": "2.0", "method": "notifications/unknown", "id": 9})
        self._send({"jsonrpc": "2.0", "method": "unknown"})
        self._send({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "list_gemini_chats"}})
        self.assertEqual(self._request("ping", request_id="ping")["result"], {})
        self.assertFalse(self.data_dir.exists())

    def test_list_tools_and_input_schemas(self):
        tools = self._request("tools/list")["result"]["tools"]
        expected = {
            "list_gemini_chats": (set(), {"limit": (15, 1, 100), "project": ""}),
            "get_latest_gemini_chat": (
                set(), {"last_n_turns": (6, 1, 200), "max_chars": (12000, 200, 64000),
                        "project": ""},
            ),
            "search_gemini_chats": ({"query"}, {"limit": (10, 1, 50), "project": ""}),
            "get_gemini_chat_turns": (
                {"chat_id"}, {"start_turn": (0, 0, None), "end_turn": (10, 0, None),
                              "max_chars": (16000, 200, 64000), "char_offset": (0, 0, None)},
            ),
            "publish_to_gemini": (
                {"chat_id", "title", "markdown_brief"}, {"workspace": "", "overwrite": False},
            ),
        }
        self.assertEqual(len(tools), 5)
        self.assertEqual({tool["name"] for tool in tools}, set(expected))
        for tool in tools:
            name = tool["name"]
            with self.subTest(tool=name):
                self.assertLessEqual(len("mcp_gemini-bridge_web_" + name), 64)
                self.assertTrue(tool["description"])
                required, optional = expected[name]
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertEqual(set(schema.get("required", [])), required)
                fields = schema["properties"]
                self.assertEqual(set(fields), required | optional.keys())
                for key in required:
                    self.assertEqual(fields[key], {"type": "string"})
                for key, value in optional.items():
                    if isinstance(value, tuple):
                        default, minimum, maximum = value
                        spec = {"type": "integer", "default": default, "minimum": minimum}
                        if maximum is not None:
                            spec["maximum"] = maximum
                    elif isinstance(value, bool):
                        spec = {"type": "boolean", "default": value}
                    else:
                        spec = {"type": "string", "default": value}
                    self.assertEqual(fields[key], spec)
        self.assertFalse(self.data_dir.exists())

    def test_list_latest_and_search_with_project_scope(self):
        _, chat = self._seed()
        chat_id, project = chat["chat_id"], chat["project_tag"]
        self.assertEqual({row["chat_id"] for row in self._call("list_gemini_chats")},
                         {chat_id, "other_chat"})
        chats = self._call("list_gemini_chats", {"limit": 1, "project": project})
        self.assertEqual([row["chat_id"] for row in chats], [chat_id])
        self.assertNotIn("turns", chats[0])
        latest = self._call("get_latest_gemini_chat", {
            "project": project, "last_n_turns": 1, "max_chars": 200,
        })
        self.assertEqual(latest["chat_id"], chat_id)
        self.assertEqual(latest["total_turns"], len(chat["turns"]))
        self.assertIs(latest["truncated"], True)
        self.assertEqual(latest["turns"], [
            dict(chat["turns"][-1], turn_index=len(chat["turns"]) - 1,
                 content=chat["turns"][-1]["content"][-200:])
        ])
        self.assertIsNone(self._call("get_latest_gemini_chat", {"project": "empty"}))
        for query in ("中文检索", "检", "SQLite"):
            with self.subTest(query=query):
                hits = self._call("search_gemini_chats", {"project": project, "query": query})
                self.assertEqual({hit["chat_id"] for hit in hits}, {chat_id})
                self.assertTrue(any(query in hit["snippet"] for hit in hits))
                self.assertTrue(all("turn_index" in hit for hit in hits))
        log = (self.data_dir / "bridge.log").read_text(encoding="utf-8")
        self.assertIn("tool=search_gemini_chats status=ok", log)
        self.assertNotIn("中文检索", log)
        self.assertNotIn(chat["title"], log)

    def test_get_turns_paginates_within_a_long_turn(self):
        _, chat = self._seed()
        content = chat["turns"][-1]["content"]
        last_index = len(chat["turns"]) - 1
        args = {"chat_id": chat["chat_id"], "start_turn": last_index,
                "end_turn": last_index + 1, "max_chars": 200}
        pieces = []
        for offset in range(0, len(content), 200):
            page = self._call("get_gemini_chat_turns", args)
            self.assertEqual(len(page["turns"]), 1)
            self.assertEqual(page["turns"][0]["turn_index"], last_index)
            pieces.append(page["turns"][0]["content"])
            cursor = page["next_cursor"]
            expect_more = offset + 200 < len(content)
            self.assertIs(page["truncated"], expect_more)
            if expect_more:
                self.assertEqual(cursor, {"start_turn": last_index, "char_offset": offset + 200})
                args.update(cursor)
            else:
                self.assertIsNone(cursor)
        self.assertEqual("".join(pieces), content)
        self._call("get_gemini_chat_turns", {"chat_id": "missing"}, error="chat_not_found")
        self._call("get_gemini_chat_turns", {"chat_id": "../bad"}, error="invalid_id")

    def test_publish_pending_overwrite_and_byte_limit(self):
        store, chat = self._seed()
        chat_id = chat["chat_id"]
        args = {"chat_id": chat_id, "title": "状态更新", "markdown_brief": "本地测试通过🧪",
                "workspace": "notes"}
        first = self._call("publish_to_gemini", args)
        pending = store.get_outbox(chat_id)
        self.assertEqual(first, {"ok": True, "chat_id": chat_id, "brief_id": pending["brief_id"],
                                 "created_at": pending["created_at"]})
        self.assertEqual(pending["markdown"], args["markdown_brief"])
        self.assertEqual(pending["title"], args["title"])

        replacement = dict(args, markdown_brief="更新后的摘要")
        self._call("publish_to_gemini", dict(replacement, overwrite=False), error="outbox_pending")
        self.assertEqual(store.get_outbox(chat_id), pending)
        second = self._call("publish_to_gemini", dict(replacement, overwrite=True))
        self.assertNotEqual(first["brief_id"], second["brief_id"])
        self.assertTrue((self.data_dir / "outbox" / "superseded" /
                         f"{chat_id}__{first['brief_id']}.md").is_file())
        pending = store.get_outbox(chat_id)
        self.assertEqual(pending["brief_id"], second["brief_id"])
        self.assertEqual(pending["markdown"], replacement["markdown_brief"])

        too_large = "🧪" * (protocol.MAX_BRIEF_BYTES // 4 + 1)
        self._call("publish_to_gemini", dict(args, markdown_brief=too_large, overwrite=True),
                   error="brief_too_large")
        self.assertEqual(store.get_outbox(chat_id), pending)
        log = (self.data_dir / "bridge.log").read_text(encoding="utf-8")
        self.assertIn("tool=publish_to_gemini status=outbox_pending", log)
        for text in (args["title"], args["markdown_brief"], replacement["markdown_brief"]):
            self.assertNotIn(text, log)

    def test_rpc_errors_and_invalid_arguments(self):
        for raw, code in (
            (b'{"jsonrpc":\n', -32700),
            (b'{"jsonrpc":"2.0","method":"ping","id":"\xff"}\n', -32700),
            (b'{"jsonrpc":"2.0","method":"ping","id":NaN}\n', -32700),
            (b'[]\n', -32600),
            (b'{"method":"ping","id":2}\n', -32600),
            (b'{"jsonrpc":"2.0","method":false,"id":3}\n', -32600),
        ):
            with self.subTest(raw=raw):
                self._write(raw)
                response = self._response()
                self.assertIsNone(response["id"])
                self.assertEqual(response["error"]["code"], code)
        unknown = self._request("unknown", request_id="unknown")
        self.assertEqual(unknown["error"], {"code": -32601, "message": "Method not found"})
        for params in (
            {"name": "unknown"},
            {"name": []},
            {"name": "list_gemini_chats", "arguments": []},
            {"name": "list_gemini_chats", "arguments": {"limit": True}},
            {"name": "list_gemini_chats", "arguments": {"limit": 101}},
            {"name": "list_gemini_chats", "arguments": {"extra": 1}},
            {"name": "search_gemini_chats", "arguments": {"query": 1}},
            {"name": "search_gemini_chats", "arguments": {}},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._request("tools/call", params)["error"]["code"], -32602)
        self.assertFalse(self.data_dir.exists())
        self.assertEqual(self._request("ping")["result"], {})

    def test_oversized_line_is_drained_before_next_request(self):
        self._write(b" " * (2 * 1024 * 1024) + b'{"id": 42}\n')
        response = self._response()
        self.assertIn(response["error"]["code"], (-32600, -32700))
        self.assertIsNone(response["id"])
        self.assertEqual(self._request("ping")["result"], {})


if __name__ == "__main__":
    unittest.main()
