from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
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
        env = patch.dict(os.environ, AGY_GEMINI_BRIDGE_HOME=temp.name)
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


if __name__ == "__main__":
    unittest.main()
