import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from plugin.server import agy_reader as reader, protocol


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.brain = Path(temp.name)
        env = patch.dict(os.environ, AGY_BRAIN_DIR=temp.name, ANTIGRAVITY_LS_ADDRESS="")
        env.start()
        self.addCleanup(env.stop)

    def write(self, conv_id, rows):
        path = self.brain / conv_id / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\n{bad\n\xff\nnull\n" + b"".join(
            json.dumps(row).encode() + b"\n" for row in rows))
        return path

    def test_paths_and_missing(self):
        with patch.dict(os.environ, ANTIGRAVITY_APP_DATA_DIR="app"):
            self.assertEqual(reader.get_brain_dir(), self.brain)
            self.assertEqual(reader.get_brain_dir(Path("custom")), Path("custom"))
            with patch.dict(os.environ, AGY_BRAIN_DIR=""):
                self.assertEqual(reader.get_brain_dir(), Path("app/brain"))
        self.assertEqual(reader.read_conversation_turns("abc", after_step=7),
                         dict(exists=False, conv_id="abc", total_turns=0, latest_step=7,
                              turns=[], first_user_text="", updated_at=None))
        with self.assertRaises(protocol.ProtocolError):
            reader.read_conversation_turns("../abc")

    def test_visible_turns_only(self):
        user = dict(source="USER_EXPLICIT", type="USER_INPUT", step_index="2",
                    content="<USER_REQUEST>\nFirst\nline\n</USER_REQUEST>\n"
                            "<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>")
        model = dict(source="MODEL", type="PLANNER_RESPONSE", step_index=8,
                     content="Answer", thinking="secret", created_at="2026-05-01T00:00:00Z")
        self.write("abc", [dict(user, type="SYSTEM_MESSAGE"), user,
                           dict(user, step_index=5, content="Next<USER_SETTINGS_CHANGE>"
                                "private</USER_SETTINGS_CHANGE>"),
                           model, dict(model, type="GENERIC", step_index=9),
                           dict(model, tool_calls=[{}], step_index=10),
                           dict(model, content=" ", step_index=11), dict(model, step_index=None),
                           dict(user, content="<USER_REQUEST> </USER_REQUEST>", step_index=12)])
        result = reader.read_conversation_turns("abc")
        self.assertTrue(result["exists"])
        self.assertEqual(result["total_turns"], 3)
        self.assertEqual(result["latest_step"], 8)
        self.assertEqual(result["first_user_text"], "First\nline")
        self.assertEqual(result["updated_at"], model["created_at"])
        self.assertEqual([t["content"] for t in result["turns"]], ["First\nline", "Next", "Answer"])
        delta = reader.read_conversation_turns("abc", after_step=5)
        self.assertEqual(delta["turns"], [dict(step_index=8, role="model", content="Answer",
                                               created_at=model["created_at"])])
        self.assertEqual(delta["total_turns"], 3)
        self.assertEqual(delta["first_user_text"], "First\nline")

    def test_list_filters_before_limit_and_uses_metadata(self):
        user = dict(source="USER_EXPLICIT", type="USER_INPUT", content="A  question", step_index=1)
        for i, name in enumerate(("older", "newer", "child", "empty")):
            rows = [user] if i < 2 else [dict(user, source="MODEL", type="PLANNER_RESPONSE")]
            path = self.write(name, [] if name == "empty" else rows)
            os.utime(path, (100 + i, 100 + i))
        with patch.object(reader, "fetch_ls_conversations",
                          return_value={"newer": {"title": "From LS", "run_state": "RUNNING"}}):
            items = reader.list_agy_conversations()
            self.assertEqual([i["conv_id"] for i in items], ["newer", "older"])
            self.assertEqual(items[0]["title"], "From LS")
            self.assertEqual(items[0]["run_state"], "RUNNING")
            self.assertEqual(items[1]["short_title"], "A question")
            self.assertEqual(items[1]["turns_count"], 1)
            self.assertEqual(reader.list_agy_conversations(0), items[:1])
        self.assertEqual(reader.short_title("  A \n  title  ", 5), "A ti…")

    def test_symlinks(self):
        path = self.write("real", [])
        try:
            (self.brain / "link").symlink_to(self.brain / "real", target_is_directory=True)
            path.unlink()
            path.symlink_to(self.brain / "missing")
        except OSError as exc:
            self.skipTest(str(exc))
        for name in ("real", "link"):
            with self.assertRaises(protocol.ProtocolError):
                reader.read_conversation_turns(name)
        self.assertEqual(reader.list_agy_conversations(), [])

    def test_ls_local_only_and_fallback(self):
        with patch("http.client.HTTPConnection") as connect, patch.dict(
                os.environ, ANTIGRAVITY_CSRF_TOKEN="token"):
            for address in ("", "remote:80", "localhost@remote:80", "127.0.0.1:80/path"):
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = address
                self.assertEqual(reader.fetch_ls_conversations(), {})
            connect.assert_not_called()
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = "localhost:1234"
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"conversations": [
                {"id": "abc", "annotations": {"title": "Title"},
                 "state": {"summary": "Summary", "runState": "READY"}, "updateTime": "now"}
            ]}).encode()
            self.assertEqual(reader.fetch_ls_conversations(3),
                             {"abc": dict(title="Title", summary="Summary",
                                          run_state="READY", update_time="now")})
            self.assertEqual(connect.call_args.kwargs["timeout"], 1.5)
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/product.v1.ConversationService/ListConversations"))
            self.assertEqual(json.loads(body), {"pageSize": 3, "includeArchived": False})
            self.assertEqual(headers["x-antigravity-csrf-token"], "token")
            self.assertEqual(headers["Connect-Protocol-Version"], "1")
            response.read.return_value = b'{"conversations":[{"id":"bad","annotations":{"title":5}}]}'
            self.assertEqual(reader.fetch_ls_conversations(), {})
            conn.getresponse.side_effect = TimeoutError
            self.assertEqual(reader.fetch_ls_conversations(), {})

    def test_long_title_does_not_displace_latest_turn(self):
        turns = [dict(role="user", content="old" * 500), dict(role="model", content="recent 🧪")]
        for size in (80, 128, 256):
            result = reader.render_agy_delta_markdown("abc12345-0123-4567-890a-123456789abc",
                                                      "窗口" * 60, turns, size)
            self.assertLessEqual(len(result["markdown"].encode()), size)
            self.assertIn("recent 🧪", result["markdown"])
            self.assertEqual(result["turns_included"], 1)

    def test_markdown_utf8_budget(self):
        turns = [dict(role="user", content="old" * 500), dict(role="model", content="new 🧪")]
        result = reader.render_agy_delta_markdown("abc_123456", "Title", turns)
        self.assertRegex(result["suggested_filename"], r"^antigravity-sync-abc_1234-[0-9TZ]+\.txt$")
        self.assertIn("## User", result["markdown"])
        self.assertIn("## Antigravity", result["markdown"])
        self.assertFalse(result["truncated"])
        for size in (0, 10, 64, 256):
            result = reader.render_agy_delta_markdown("abc", "Title", turns, size)
            self.assertLessEqual(len(result["markdown"].encode()), size)
            self.assertTrue(result["truncated"])
        self.assertIn("new 🧪", result["markdown"])
        self.assertIn("[truncated]", result["markdown"])
        self.assertEqual(result["turns_included"], 1)
        with self.assertRaises(protocol.ProtocolError):
            reader.render_agy_delta_markdown("../abc", "Title", turns)

    def test_summary_db_project_titles_and_subagent_filter(self):
        from contextlib import closing
        import sqlite3
        root = self.brain / "nested" / "brain"
        for cid, text in (
            ("conv_main", "@[/some/path]"),
            ("conv_sibling", "follow up"),
            ("conv_solo", "solo prompt"),
            ("conv_sub", "subtask"),
        ):
            path = root / cid / ".system_generated/logs/transcript.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(
                source="USER_EXPLICIT", type="USER_INPUT", content=text, step_index=0
            )) + "\n", encoding="utf-8")
        db_path = root.parent / "conversation_summaries.db"
        with closing(sqlite3.connect(db_path)) as conn:
            with conn:
                conn.execute("""
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT, project_id TEXT,
                        non_top_level INTEGER, parent_conversation_id TEXT,
                        last_modified_time TEXT
                    )
                """)
                conn.execute("CREATE TABLE conversations_fts (conversation_id TEXT, project TEXT)")
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        ("conv_main", "Bridge Implementation", "pid_eng", 0, "", "2026-12-29T10:00:00Z"),
                        ("conv_sibling", "Sibling Chat", "pid_eng", 0, "", "2026-12-29T10:01:00Z"),
                        ("conv_solo", "Standalone Chat", "", 0, "", "2026-12-29T10:02:00Z"),
                        ("conv_sub", "Worker Subagent", "pid_eng", 1, "conv_main", "2026-12-29T10:03:00Z"),
                    ],
                )
                conn.execute("INSERT INTO conversations_fts VALUES ('conv_main', 'Engineering')")
        with patch.dict(os.environ, AGY_BRAIN_DIR=str(root)):
            items = {item["conv_id"]: item for item in reader.list_agy_conversations(10)}
            self.assertNotIn("conv_sub", items)
            self.assertEqual(items["conv_main"]["title"], "Engineering/Bridge Implementation")
            self.assertEqual(items["conv_main"]["short_title"], "Bridge Implementa…")
            self.assertEqual(items["conv_sibling"]["title"], "Engineering/Sibling Chat")
            self.assertEqual(items["conv_solo"]["title"], "Standalone Chat")
            resolved = reader.resolve_conversation_display("conv_main")
            self.assertEqual(resolved["title"], "Engineering/Bridge Implementation")
            self.assertEqual(resolved["project"], "Engineering")
