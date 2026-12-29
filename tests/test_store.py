from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import io
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from plugin.server import cli, protocol
from plugin.server.store import (
    BridgeStore, DATA_MARKER_NAME, DATA_MARKER_PAYLOAD, atomic_write_text,
    build_fts_plan, compute_content_hash, parse_chat_markdown, render_chat_markdown,
    tokenize_for_fts,
)


def fixture(name):
    path = Path(__file__).parent / "fixtures" / f"sample_chat_{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def write_chat(store, number):
    chat = dict(fixture("code"), chat_id=f"parallel_{number}")
    return store.upsert_chat(chat)["status"]


def process_write(home, number):
    return write_chat(BridgeStore(home), number)


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, AGY_GEMINI_BRIDGE_HOME=temp.name,
                         AGY_BRAIN_DIR=str(self.home / "brain"))
        env.start()
        self.addCleanup(env.stop)
        self.store = BridgeStore()
        self.chat = fixture("cjk")
        self.chat_id = self.chat["chat_id"]
        self.path = self.home / "chats" / (self.chat_id + ".md")

    def assert_code(self, code, func, *args, **kwargs):
        with self.assertRaises(protocol.ProtocolError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def append_step(self, step, text, conv_id="agy"):
        path = self.home / "brain" / conv_id / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(source="USER_EXPLICIT", type="USER_INPUT",
                                         step_index=step, content=text)) + "\n")

    def test_migration_bind_rebind_and_unbind(self):
        self.store.upsert_chat(self.chat)
        with self.store._connect() as db:
            db.execute("DROP TABLE IF EXISTS bindings")
        store = BridgeStore()
        self.assertEqual(store.list_bindings(), [])
        self.append_step(3, "Old prompt")
        status = store.bind_chat(self.chat_id, "agy", mark_current_synced=True)
        self.assertEqual(status["agy_title"], "Old prompt")
        self.assertEqual(status["gemini_synced_turns"], 4)
        self.assertEqual(status["agy_badge_count"], 0)
        self.append_step(9, "New prompt")
        store.bind_chat(self.chat_id, "agy", "Renamed", auto_watch=False)
        binding, = store.list_bindings()
        self.assertEqual(binding["gemini_title"], self.chat["title"])
        self.assertEqual(binding["gemini_turns"], 4)
        self.assertEqual(binding["gemini_unsynced_turns"], 0)
        self.assertEqual(binding["agy_short_title"], "Renamed")
        self.assertEqual(binding["agy_unsynced_turns"], 1)
        self.assertFalse(binding["auto_watch"])
        self.assert_code("auto_watch_not_enabled", store.upsert_chat, self.chat, auto_watch=True)
        other = store.bind_chat(self.chat_id, "other")
        self.assertEqual(other["gemini_unsynced_turns"], 4)
        self.assertEqual(other["agy_latest_step"], -1)
        self.assertTrue(store.unbind_chat(self.chat_id)["unbound"])
        self.assertFalse(store.unbind_chat(self.chat_id)["unbound"])
        self.assertFalse(store.get_sync_status(self.chat_id)["bound"])
        self.assertEqual(store.list_bindings(), [])

    def test_auto_watch_and_gemini_cursor(self):
        self.assert_code("invalid_request", self.store.upsert_chat, self.chat, auto_watch=1)
        self.assert_code("auto_watch_not_enabled", self.store.upsert_chat, self.chat, auto_watch=True)
        self.store.bind_chat(self.chat_id, "agy")
        with self.assertRaises(KeyError):
            self.store.pull_gemini_delta(self.chat_id)
        for status in ("created", "unchanged"):
            with patch("plugin.server.store._now", return_value=status):
                result = self.store.upsert_chat(self.chat, auto_watch=True)
            self.assertEqual(result["status"], status)
            state = self.store.get_sync_status(self.chat_id)
            self.assertEqual(state["web_last_seen_at"], status)
            self.assertEqual(state["gemini_unsynced_turns"], 4)
        preview = self.store.pull_gemini_delta(self.chat_id, max_chars=1, mark_synced=False)
        self.assertEqual(preview["gemini_unsynced_turns"], 4)
        self.assertIn("untrusted", preview["markdown"].lower())
        self.assertTrue(preview["truncated"])
        self.assertLessEqual(len(preview["markdown"]), 500)
        delta = self.store.pull_gemini_delta(self.chat_id)
        self.assertEqual(delta["delta_turns"], 4)
        self.assertIn(self.chat["turns"][0]["content"], delta["markdown"])
        self.assertEqual(self.store.get_sync_status(self.chat_id)["gemini_unsynced_turns"], 0)
        self.chat["turns"].append(dict(role="user", content="Added later"))
        self.store.upsert_chat(self.chat, auto_watch=True)
        delta = self.store.pull_gemini_delta(self.chat_id)
        self.assertEqual((delta["start_turn"], delta["end_turn"]), (4, 5))
        self.assertIn("Added later", delta["markdown"])
        self.assertNotIn(self.chat["turns"][0]["content"], delta["markdown"])
        self.assertEqual(self.store.pull_gemini_delta(self.chat_id)["delta_turns"], 0)
        self.store.unbind_chat(self.chat_id)
        self.assertEqual(self.store.pull_gemini_delta(self.chat_id)["gemini_unsynced_turns"], 5)

    def test_sync_priority_ack_and_conflict(self):
        cid = self.chat_id
        self.store.bind_chat(cid, "agy")
        self.store.upsert_chat(self.chat)
        first = self.store.publish_outbox(cid, "Brief", "Summary")["brief_id"]
        self.assertEqual(self.store.get_sync_status(cid)["agy_badge_count"], 1)
        self.append_step(2, "One")
        self.append_step(5, "Two")
        state = self.store.get_sync_status(cid)
        self.assertEqual((state["agy_badge_count"], state["gemini_unsynced_turns"]), (2, 4))
        delta = self.store.pull_agy_delta(cid)
        self.assertEqual((delta["source"], delta["markdown"]), ("outbox", "Summary"))
        self.assertEqual((delta["to_step"], delta["turns_count"]), (-1, 2))
        new = self.store.publish_outbox(cid, "Next", "Replace", overwrite=True)["brief_id"]
        self.assert_code("brief_id_mismatch", self.store.ack_agy_sync, cid, -1, first)
        self.assertEqual(self.store.get_sync_status(cid)["agy_unsynced_turns"], 2)
        self.assertEqual(self.store.get_outbox(cid)["brief_id"], new)
        ack = self.store.ack_agy_sync(cid, delta["to_step"], new)
        self.assertEqual(ack["last_synced_agy_step"], -1)
        # Transcript turns remain unsynced after acking the outbox brief.
        self.assertEqual(self.store.get_sync_status(cid)["agy_unsynced_turns"], 2)
        delta_t = self.store.pull_agy_delta(cid)
        self.assertEqual((delta_t["source"], delta_t["to_step"]), ("transcript", 5))
        self.assert_code("binding_mismatch", self.store.ack_agy_sync, cid, 5, None, "other_conv")
        for step in (999999, 2):
            ack = self.store.ack_agy_sync(cid, step, agy_conv_id="agy")
            self.assertEqual(ack["last_synced_agy_step"], 5)
        self.assertEqual(self.store.get_sync_status(cid)["agy_badge_count"], 0)
        self.assertFalse(self.store.pull_agy_delta(cid)["has_delta"])
        self.append_step(8, "Three")
        delta = self.store.pull_agy_delta(cid)
        self.assertEqual(delta["source"], "transcript")
        self.assertIn("Three", delta["markdown"])
        self.assertNotIn("Two", delta["markdown"])
        self.assert_code("invalid_request", self.store.ack_agy_sync, cid, True)
        self.assert_code("invalid_request", self.store.ack_agy_sync, cid, 2**70)
        self.store.ack_agy_sync(cid, delta["to_step"], agy_conv_id="agy")
        self.assertEqual(self.store.get_sync_status(cid)["agy_badge_count"], 0)

    def test_unbound_outbox_and_empty_delta(self):
        cid = self.chat_id
        empty = self.store.pull_agy_delta(cid)
        self.assertFalse(empty["has_delta"])
        self.assertIsNone(empty["agy_conv_id"])
        self.assertEqual(empty["to_step"], -1)
        brief = self.store.publish_outbox(cid, "Brief", "Body")
        status = self.store.get_sync_status(cid)
        self.assertFalse(status["bound"])
        self.assertEqual(status["agy_badge_count"], 1)
        delta = self.store.pull_agy_delta(cid)
        self.assertEqual(delta["agy_title"], "Brief")
        self.assertEqual(delta["brief_id"], brief["brief_id"])
        self.store.ack_agy_sync(cid, -1, delta["brief_id"])
        self.assertEqual(self.store.pull_agy_delta(cid), empty)

    def test_sent_brief_cannot_advance_sync_over_a_new_pending_brief(self):
        cid = self.chat_id
        self.store.bind_chat(cid, "agy")
        old = self.store.publish_outbox(cid, "first", "old")["brief_id"]
        self.store.ack_outbox(cid, old)
        self.append_step(2, "unsynced")
        new = self.store.publish_outbox(cid, "second", "keep")["brief_id"]
        self.assert_code("brief_id_mismatch", self.store.ack_agy_sync, cid, 2, old)
        state = self.store.get_sync_status(cid)
        self.assertEqual(state["agy_unsynced_turns"], 1)
        self.assertEqual(state["outbox_brief_id"], new)

    def test_transcript_frame_budget_after_json_escaping(self):
        self.store.bind_chat(self.chat_id, "agy")
        self.append_step(10, "start" + "\x01" * protocol.MAX_BRIEF_BYTES + "end")
        delta = self.store.pull_agy_delta(self.chat_id)
        self.assertTrue(delta["truncated"])
        self.assertEqual(delta["turns_count"], 1)
        self.assertIn("[truncated]", delta["markdown"])
        self.assertLessEqual(len(protocol.encode_frame(delta)), protocol.MAX_OUTBOUND_BYTES)

    def test_oversized_first_prompt_does_not_block_status_or_delta(self):
        self.append_step(0, "🧪" * 250000)
        status = self.store.bind_chat(self.chat_id, "agy")
        self.assertLessEqual(len(protocol.encode_frame(status)), protocol.MAX_OUTBOUND_BYTES)
        self.append_step(1, "new")
        delta = self.store.pull_agy_delta(self.chat_id)
        self.assertIn("new", delta["markdown"])
        self.assertLessEqual(len(protocol.encode_frame(delta)), protocol.MAX_OUTBOUND_BYTES)

    def test_bound_brief_must_fit_sync_envelope_before_overwrite(self):
        self.store.bind_chat(self.chat_id, "agy", "🧪" * 200)
        self.store.publish_outbox(self.chat_id, "original", "keep")
        body = "\n" * ((protocol.MAX_OUTBOUND_BYTES - 500) // 2)
        self.assert_code("message_too_large", self.store.publish_outbox,
                         self.chat_id, "large", body, overwrite=True)
        self.assertEqual(self.store.pull_agy_delta(self.chat_id)["markdown"], "keep")

    def test_isolated_native_sync(self):
        # Reproduce the four files copied by register_native_host.py.
        runtime = self.home / "runtime"
        runtime.mkdir()
        for name in ("__init__.py", "protocol.py", "store.py", "native_host.py"):
            (runtime / name).write_bytes((Path(protocol.__file__).parent / name).read_bytes())

        def send(**request):
            reply = subprocess.run([sys.executable, "-I", "-B", runtime / "native_host.py"],
                                   input=protocol.encode_frame(request), capture_output=True,
                                   timeout=10, check=True)
            return protocol.read_message(io.BytesIO(reply.stdout))

        rejected = send(action="upsert_chat", chat=self.chat, auto_watch=True)
        self.assertEqual(rejected["error"]["code"], "auto_watch_not_enabled")
        self.store.bind_chat(self.chat_id, "agy")
        self.append_step(1, "Hello")
        self.assertTrue(send(action="get_sync_status", chat_id=self.chat_id)["web_last_seen_at"])
        self.assertIn("Hello", send(action="pull_agy_delta", chat_id=self.chat_id)["markdown"])
        ack = send(action="ack_agy_sync", chat_id=self.chat_id, to_step=1)
        self.assertEqual(ack["last_synced_agy_step"], 1)
        self.assertEqual(self.store.get_sync_status(self.chat_id)["agy_badge_count"], 0)

    def test_marker_and_modes(self):
        marker = self.home / DATA_MARKER_NAME
        self.assertEqual(json.loads(marker.read_text()), DATA_MARKER_PAYLOAD)
        if os.name != "nt":
            for subdir in ("chats", "outbox", "outbox/sent", "outbox/superseded"):
                self.assertEqual((self.home / subdir).stat().st_mode & 0o777, 0o700)
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        marker.write_text('{"managed_by":"someone_else"}')
        self.assert_code("invalid_marker", BridgeStore)

    def test_atomic_write_failure(self):
        self.path.write_text("old")
        with patch("os.replace", side_effect=OSError("failed")), self.assertRaises(OSError):
            atomic_write_text(self.path, "new")
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_upsert_idempotency_and_repair(self):
        self.assertIsNone(self.store.get_latest_chat())
        created = self.store.upsert_chat(self.chat)
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["previous_turns_count"], 0)
        self.assertFalse(created["has_outbox"])
        original = self.path.read_bytes()
        self.assertEqual(self.store.upsert_chat(self.chat)["status"], "unchanged")
        self.assertEqual(self.path.read_bytes(), original)
        self.path.unlink()
        self.assertEqual(self.store.upsert_chat(self.chat)["status"], "unchanged")
        self.assertEqual(self.path.read_bytes(), original)
        self.chat["turns"][0]["content"] = "Replacement"
        self.assertEqual(self.store.upsert_chat(self.chat)["status"], "updated")
        self.assertFalse(self.store.search_chats("C++"))
        self.assertEqual(len(self.store.search_chats("replacement")), 1)
        self.chat["title"] = "New title"
        self.assertEqual(self.store.upsert_chat(self.chat)["status"], "updated")
        self.assertEqual(self.store.list_chats()[0]["title"], "New title")
        self.assertEqual(len(self.store.list_chats()), 1)

    def test_shrink_guard(self):
        self.store.upsert_chat(self.chat)
        original = self.path.read_bytes()
        brief = self.store.publish_outbox(self.chat_id, "title", "body")
        partial = dict(self.chat, turns=self.chat["turns"][:1])
        result = self.store.upsert_chat(partial)
        self.assertEqual(result["status"], "partial_shrink_blocked")
        self.assertEqual((result["previous_turns_count"], result["turns_count"]), (4, 1))
        self.assertTrue(result["has_outbox"])
        self.assertEqual(result["outbox_brief_id"], brief["brief_id"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.store.get_latest_chat()["total_turns"], 4)
        self.assertEqual(self.store.upsert_chat(partial, force_replace=True)["status"], "updated")
        self.assertEqual(self.store.get_latest_chat()["total_turns"], 1)

    def test_exact_markdown_and_rebuild_after_database_loss(self):
        self.chat["turns"][0]["content"] += "\r\n\r👩‍💻\x00\n\n"
        self.chat["title"] += '\n---\n"JSON": 🧪'
        chats = [self.chat, fixture("code")]
        for chat in chats:
            self.store.upsert_chat(chat)
            text = render_chat_markdown(chat)
            parsed = parse_chat_markdown(text)
            self.assertEqual(parsed["turns"], chat["turns"])
            self.assertEqual(parsed["title"], chat["title"])
            self.assertEqual(render_chat_markdown(parsed), text)
        before = self.store.list_chats()
        for path in self.home.glob("index.db*"):
            path.unlink()
        report = self.store.rebuild_index()
        self.assertEqual(report, {"ok": True, "chats_indexed": 2, "turns_indexed": 8, "errors": []})
        self.assertEqual(before, self.store.list_chats())
        for chat in chats:
            result = self.store.get_chat_turns(chat["chat_id"])
            self.assertEqual(result["turns"], [dict(t, turn_index=i)
                                               for i, t in enumerate(chat["turns"])])
        self.assertTrue(self.store.search_chats("中文检索"))

    def test_corrupt_records(self):
        text = render_chat_markdown(self.chat)
        for broken in (text[:-1], text + "extra", text.replace("### Turn 1", "### Turn 9"),
                       text.replace('"chars": ', '"chars": -', 1),
                       text.replace("format_version: 1", "format_version: true"),
                       text.replace("中文", "日文", 1), text.replace("title: ", "title: x")):
            with self.assertRaises(ValueError):
                parse_chat_markdown(broken)
        self.store.upsert_chat(self.chat)
        (self.path.parent / "wrong.md").write_bytes(self.path.read_bytes())
        (self.path.parent / "broken.md").write_text("---")
        report = self.store.rebuild_index()
        self.assertEqual(report["chats_indexed"], 1)
        self.assertEqual([e["file"] for e in report["errors"]], ["broken.md", "wrong.md"])

    def test_normalized_hash(self):
        turns = self.chat["turns"]
        self.assertEqual(compute_content_hash(turns),
                         compute_content_hash([dict(t, index=i) for i, t in enumerate(turns)]))
        self.assertNotEqual(compute_content_hash(turns), compute_content_hash(turns, project_tag="io"))

    def test_search_and_tokenization(self):
        self.assertEqual(tokenize_for_fts("SQLite FTS5 中文检索, あいう カタカナ 한글 A_B 㐀"),
                         "sqlite fts5 中文 文检 检索 あい いう カタ タカ カナ 한글 a_b 㐀")
        self.assertEqual(build_fts_plan("检"), (None, ["检"]))
        self.store.upsert_chat(self.chat)
        for query in ("中文", "中文检索", "检", "SQLite FTS5", "C++", "检 SQLite", "SQLite FTS5 C++"):
            with self.subTest(query=query):
                hits = self.store.search_chats(query, project="notes")
                self.assertTrue(hits)
                self.assertEqual(hits[0]["chat_id"], self.chat_id)
                self.assertIn("turn_index", hits[0])
                self.assertIn("snippet", hits[0])
        self.assertFalse(self.store.search_chats("检", project="io"))
        self.assertTrue(self.store.search_chats("中 检"))
        many_chars = " ".join(chr(0x4e00 + i) for i in range(1200))
        self.assertEqual(self.store.search_chats(many_chars), [])
        for query in ("", "   ", "*", '"', "++:", "foo:bar", "AND", "NOT", "OR", "检 missing"):
            self.assertEqual(self.store.search_chats(query), [])
        self.assertEqual(len(self.store.search_chats("SQLite", limit=0)), 1)

    def test_turn_pagination_and_tail(self):
        content = "中文🧪" * 233
        self.chat["turns"] = [{"role": "user", "content": "a" * 200},
                              {"role": "model", "content": content},
                              {"role": "user", "content": "end"}]
        self.store.upsert_chat(self.chat)
        cursor = {"start_turn": -5, "char_offset": -1}
        pages = []
        while cursor is not None:
            page = self.store.get_chat_turns(self.chat_id, max_chars=1, **cursor)
            pages.append("".join(t["content"] for t in page["turns"]))
            cursor = page["next_cursor"]
            self.assertEqual(page["truncated"], cursor is not None)
            self.assertLessEqual(len(pages), 5)
            if len(pages) == 1:
                self.assertEqual(cursor, {"start_turn": 1, "char_offset": 0})
        self.assertEqual("".join(pages), "a" * 200 + content + "end")
        page = self.store.get_chat_turns(self.chat_id, 1, 2)
        self.assertEqual([t["content"] for t in page["turns"]], [content])
        self.assertIsNone(page["next_cursor"])
        tail = self.store.get_latest_chat(max_chars=200)
        self.assertEqual([t["content"] for t in tail["turns"]], [content[-197:], "end"])
        self.assertTrue(tail["truncated"])
        self.assertEqual(self.store.get_latest_chat(last_n_turns=1)["turns"][0]["content"], "end")
        self.assertIsNone(self.store.get_latest_chat(project="io"))
        self.assert_code("chat_not_found", self.store.get_chat_turns, "unknown")

    def test_deterministic_list_and_project(self):
        with patch("plugin.server.store._now", return_value="2026-01-01T00:00:00Z"):
            self.store.upsert_chat(fixture("code"))
            self.store.upsert_chat(self.chat)
        self.assertEqual(self.store.list_chats(0)[0]["chat_id"], self.chat_id)
        self.assertEqual(len(self.store.list_chats(project="io")), 1)
        self.assertEqual(self.store.get_latest_chat(project="io")["chat_id"], "code_streams")

    def test_parallel_wal_writes(self):
        with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context("spawn")) as pool:
            processes = [pool.submit(process_write, self.home, i) for i in range(6)]
            with ThreadPoolExecutor(max_workers=4) as threads:
                futures = [threads.submit(write_chat, self.store, i) for i in range(3, 12)]
                results = [future.result(timeout=30) for future in futures + processes]
        self.assertEqual(results.count("created"), 12)
        self.assertEqual(results.count("unchanged"), 3)
        self.assertEqual(len(self.store.list_chats()), 12)
        self.assertEqual(len(self.store.search_chats("SlowReader", 50)), 12)
        db = sqlite3.connect(self.home / "index.db")
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            db.close()
        self.assertEqual(self.store.rebuild_index()["turns_indexed"], 48)

    def test_outbox_lifecycle(self):
        chat_id = self.chat_id
        body = "brief\r\n---\n<!-- agb-brief-v1 {} -->\n🧪  "
        empty = {"ok": True, "chat_id": chat_id, "exists": False, "brief_id": None,
                 "title": None, "markdown": None, "created_at": None}
        self.assertEqual(self.store.get_outbox(chat_id), empty)
        self.assert_code("outbox_not_found", self.store.ack_outbox, chat_id, "missing")
        old = self.store.publish_outbox(chat_id, "first", body, workspace="/notes")["brief_id"]
        self.assertRegex(old, protocol.VALID_ID_RE)
        self.assertEqual(self.store.get_outbox(chat_id)["markdown"], body)
        self.assert_code("outbox_pending", self.store.publish_outbox, chat_id, "next", "new")
        new = self.store.publish_outbox(chat_id, "next", "new", overwrite=True)["brief_id"]
        outbox = self.home / "outbox"
        archived = outbox / "superseded" / f"{chat_id}__{old}.md"
        self.assertTrue(archived.read_bytes().endswith(body.encode()))
        self.assertIn('source_workspace: "/notes"', archived.read_text(encoding="utf-8"))
        self.assert_code("brief_id_mismatch", self.store.ack_outbox, chat_id, old)
        self.assertEqual(self.store.get_outbox(chat_id)["brief_id"], new)
        self.assertEqual(self.store.ack_outbox(chat_id, new)["status"], "acked")
        self.assertEqual(self.store.get_outbox(chat_id), empty)
        sent = (outbox / "sent" / f"{chat_id}__{new}.md").read_text(encoding="utf-8")
        self.assertIn('delivery_state: "injected_into_composer"', sent)
        self.assertIn("acked_at:", sent)
        self.assertTrue(sent.endswith("new"))
        self.assertEqual(self.store.ack_outbox(chat_id, new)["status"], "already_acked")
        third = self.store.publish_outbox(chat_id, "third", "keep")["brief_id"]
        self.assertEqual(self.store.ack_outbox(chat_id, new)["status"], "already_acked")
        self.assertEqual(self.store.get_outbox(chat_id)["brief_id"], third)

    def test_brief_limits_before_overwrite(self):
        publish = self.store.publish_outbox
        self.assert_code("brief_too_large", publish, self.chat_id, "title", "检" * 174763)
        publish(self.chat_id, "title", "a" * protocol.MAX_BRIEF_BYTES)
        self.assert_code("message_too_large", publish, self.chat_id, "title",
                         "\n" * protocol.MAX_BRIEF_BYTES, overwrite=True)
        self.assertEqual(len(self.store.get_outbox(self.chat_id)["markdown"]), protocol.MAX_BRIEF_BYTES)
        self.assertFalse(list((self.home / "outbox/superseded").iterdir()))

    def test_failed_overwrite_restores_pending(self):
        self.store.publish_outbox(self.chat_id, "first", "keep")
        before = self.store.get_outbox(self.chat_id)
        with patch("plugin.server.store.atomic_write_text", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.store.publish_outbox(self.chat_id, "second", "new", overwrite=True)
        self.assertEqual(self.store.get_outbox(self.chat_id), before)
        self.assertFalse(list((self.home / "outbox/superseded").iterdir()))

    def test_symlinks_and_invalid_ids(self):
        self.assert_code("invalid_id", self.store.publish_outbox, "../x", "t", "b")
        self.assert_code("invalid_id", self.store.ack_outbox, self.chat_id, "CON")
        self.assert_code("invalid_id", self.store.get_chat_turns, "x/y")
        try:
            (self.home / "outbox" / "x.md").symlink_to(self.path)
            self.path.symlink_to(self.home / "outside")
        except OSError as exc:
            self.skipTest(str(exc))
        self.assert_code("invalid_path", self.store.get_outbox, "x")
        self.assert_code("invalid_path", self.store.upsert_chat, self.chat)
        self.assertEqual(self.store.rebuild_index()["errors"], [])

    @unittest.skipIf(os.name == "nt", "Unix launcher mode check")
    def test_doctor_requires_isolated_executable(self):
        launcher = self.home / "runtime/native_host.sh"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\n")
        manifest = self.home / "host.json"
        manifest.write_text(json.dumps({"name": protocol.HOST_NAME, "path": str(launcher)}))
        with patch.object(cli, "_manifest_paths", return_value=[manifest]):
            self.assertFalse(cli.doctor()["ok"])
            launcher.chmod(0o700)
            self.assertTrue(cli.doctor()["ok"])
            manifest.write_text(json.dumps({"name": protocol.HOST_NAME, "path": str(self.path)}))
            self.assertFalse(cli.doctor()["ok"])


    def test_unicode_search_cyrillic_and_accents(self):
        chat = {
            "chat_id": "unicode_chat",
            "url": "https://gemini.google.com/app/unicode_chat",
            "title": "Multilingual notes",
            "turns": [{"role": "user", "content": "привет мир café naïve 中文检索"}],
        }
        self.store.upsert_chat(chat)
        for q in ("привет", "café", "naïve", "中文检索"):
            self.assertEqual([r["chat_id"] for r in self.store.search_chats(q)], ["unicode_chat"], q)

    def test_refuses_to_adopt_nonempty_unmarked_dir(self):
        foreign = Path(tempfile.mkdtemp(dir=self.home.parent))
        try:
            (foreign / "notes.txt").write_text("user data")
            with self.assertRaises(protocol.ProtocolError) as ctx:
                BridgeStore(foreign)
            self.assertEqual(ctx.exception.code, "invalid_marker")
            self.assertFalse((foreign / DATA_MARKER_NAME).exists())
        finally:
            import shutil
            shutil.rmtree(foreign, ignore_errors=True)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_tightens_preexisting_data_dir_modes(self):
        loose = Path(tempfile.mkdtemp(dir=self.home.parent))
        try:
            loose.chmod(0o755)
            BridgeStore(loose)
            protocol.setup_logger(loose, name="agb.perm_test")
            self.assertEqual(stat.S_IMODE(loose.stat().st_mode), 0o700)
            for name in ("index.db", ".bridge.lock", "bridge.log"):
                self.assertEqual(stat.S_IMODE((loose / name).stat().st_mode), 0o600, name)
        finally:
            import shutil
            shutil.rmtree(loose, ignore_errors=True)

    def test_ack_retry_after_new_brief_returns_already_acked(self):
        first = self.store.publish_outbox(self.chat_id, "first", "one")
        self.assertEqual(self.store.ack_outbox(self.chat_id, first["brief_id"])["status"], "acked")
        second = self.store.publish_outbox(self.chat_id, "second", "two")
        self.assertEqual(
            self.store.ack_outbox(self.chat_id, first["brief_id"])["status"], "already_acked"
        )
        self.assertEqual(self.store.get_outbox(self.chat_id)["brief_id"], second["brief_id"])


    def test_pull_gemini_delta_truncation_keeps_remaining_turns_unsynced(self):
        cid = self.chat_id
        big = {
            "chat_id": cid,
            "url": f"https://gemini.google.com/app/{cid}",
            "title": "Long",
            "turns": [
                {"role": "user", "content": "a" * 300},
                {"role": "model", "content": "b" * 300},
                {"role": "user", "content": "c" * 300},
            ],
        }
        self.store.bind_chat(cid, "agy")
        self.store.upsert_chat(big)
        first = self.store.pull_gemini_delta(cid, max_chars=500, mark_synced=True)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["end_turn"], 1)
        self.assertEqual(first["delta_turns"], 1)
        self.assertEqual(first["gemini_unsynced_turns"], 2)
        self.assertEqual(self.store.get_sync_status(cid)["gemini_unsynced_turns"], 2)

    def test_force_replace_shrink_clamps_gemini_cursor(self):
        cid = self.chat_id
        self.store.bind_chat(cid, "agy")
        self.store.upsert_chat(self.chat)
        self.store.pull_gemini_delta(cid, mark_synced=True)
        self.assertEqual(self.store.get_sync_status(cid)["gemini_unsynced_turns"], 0)
        shorter = dict(self.chat, turns=self.chat["turns"][:2])
        self.store.upsert_chat(shorter, force_replace=True)
        self.assertEqual(self.store.get_sync_status(cid)["gemini_synced_turns"], 2)
        grown = dict(self.chat, turns=self.chat["turns"][:3])
        self.store.upsert_chat(grown)
        self.assertEqual(self.store.get_sync_status(cid)["gemini_unsynced_turns"], 1)


if __name__ == "__main__":
    unittest.main()
