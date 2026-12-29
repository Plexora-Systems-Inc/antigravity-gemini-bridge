import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from plugin.server import protocol as p


class Fragmented(io.BytesIO):
    def read(self, n=-1):
        return super().read(min(2, n))


class ProtocolTests(unittest.TestCase):
    def assert_code(self, code, func, *args):
        with self.assertRaises(p.ProtocolError) as caught:
            func(*args)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(caught.exception.message)

    def test_native_endian_and_fragmented_frames(self):
        raw = '{"title":"测试🧪"}'.encode()
        frame = len(raw).to_bytes(4, sys.byteorder) + raw
        payload = {"title": "测试🧪"}
        self.assertEqual(p.encode_frame(payload), frame)
        stream = Fragmented(frame * 2)
        self.assertEqual(p.read_message(stream), payload)
        self.assertEqual(p.read_message(stream), payload)
        self.assertIsNone(p.read_message(stream))

    def test_write_flushes(self):
        stream = io.BytesIO()
        with patch.object(stream, "flush", wraps=stream.flush) as flush:
            p.write_message({"ok": True}, stream)
            flush.assert_called_once_with()
        self.assertEqual(stream.getvalue(), p.encode_frame({"ok": True}))

    def test_eof(self):
        self.assertIsNone(p.read_message(io.BytesIO()))
        self.assertEqual(p.read_exact(io.BytesIO(), 8), b"")
        frame = p.encode_frame({"ok": True})
        for end in range(1, len(frame)):
            with self.subTest(end=end):
                self.assert_code("truncated_frame", p.read_message, Fragmented(frame[:end]))

    def test_invalid_length_never_reads_body(self):
        for length, code in ((0, "invalid_length"), (p.MAX_INBOUND_BYTES + 1, "message_too_large"),
                             (2**32 - 1, "message_too_large")):
            stream = io.BytesIO(struct.pack("=I", length) + b"unread")
            self.assert_code(code, p.read_message, stream)
            self.assertEqual(stream.tell(), 4)

    def test_invalid_json_or_top_level(self):
        for raw in (b'{"x":', b'{"x":"\xff"}', b'{"x":NaN}', b'false', b'[]', b'null', b'"ok"'):
            with self.subTest(raw=raw), self.assertRaises(p.ProtocolError):
                p.read_message(io.BytesIO(struct.pack("=I", len(raw)) + raw))

    def test_outbound_multibyte_limit(self):
        size = 950 * 1024
        n, pad = divmod(size - len(b'{"x":""}'), 3)
        value = "检" * n + "!" * pad
        frame = p.encode_frame({"x": value})
        self.assertEqual(len(frame), size + 4)
        self.assertEqual(p.read_message(io.BytesIO(frame)), {"x": value})
        self.assert_code("message_too_large", p.encode_frame, {"x": value + "!"})

    def test_identifiers(self):
        for value in ("0", "a_-Z", "a" * 128, "COM10", "null"):
            self.assertEqual(p.validate_identifier(value), value)
        for value in ("a" * 129, None, 42, "", "中", "a\n", "a.b", "../b", "a/b",
                      "a\\b", "_a", "-a", "con", "nUL.txt", "prn", "AUX", "lpt9", "COM1"):
            self.assert_code("invalid_id", p.validate_identifier, value)

    def test_safe_child_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(p.safe_child_path(base, "ok.md"), base / "ok.md")
            for name in ("../a", "a..b", "a/b", "a\\b", "C:x", ".", "", "\0"):
                self.assert_code("invalid_path", p.safe_child_path, base, name)

    def test_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            try:
                (base / "file").symlink_to(base / "missing")
                (base / "dir").symlink_to(base, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
            self.assert_code("invalid_path", p.safe_child_path, base, "file")
            self.assert_code("invalid_path", p.safe_child_path, base / "dir", "ok")

    def test_url_origin(self):
        url = "https://gemini.google.com/app/abc?x=1#frag"
        self.assertEqual(p.validate_url(url), url)
        for value in (None, "http://gemini.google.com/", "https://gemini.google.com.evil/",
                      "https://gemini.google.com@evil.test", "https://a@gemini.google.com",
                      "https://[bad", url + "\x7f", url + "\n", url + "\0"):
            self.assert_code("invalid_url", p.validate_url, value)

    def test_request_validation(self):
        chat = {"chat_id": "chat1", "url": "https://gemini.google.com/app/chat1",
                "title": "标题", "turns": [{"role": "user", "content": "hello"}]}
        req = {"action": "upsert_chat", "chat": chat}
        self.assertFalse(p.validate_request(req)["force_replace"])
        self.assertFalse(p.validate_request(req)["auto_watch"])
        self.assertTrue(p.validate_request(dict(req, auto_watch=True))["auto_watch"])
        for value in (None, 1, "true"):
            self.assert_code("invalid_request", p.validate_request, dict(req, auto_watch=value))
        self.assertEqual(p.validate_request({"action": "ping"})["protocol_version"], 1)
        bad = [None, {}, {"action": []}, {"action": "delete"},
               {"action": "get_outbox"}, {"action": "ack_outbox", "chat_id": "x"},
               {"action": "ack_outbox", "chat_id": "x", "brief_id": "../"},
               {"action": "upsert_chat"}, dict(req, force_replace="true")]
        bad.extend(dict(req, protocol_version=v) for v in (True, "1", 1.0, 2, None))
        for field, value in (("chat_id", "CON"), ("title", 12), ("url", "data:hi"),
                             ("project_tag", []), ("turns", []), ("turns", {}),
                             ("turns", ["oops"]), ("turns", [{"role": [], "content": "x"}]),
                             ("turns", [{"role": "system", "content": "x"}]),
                             ("turns", [{"role": "model", "content": 1}])):
            bad.append(dict(req, chat={**chat, field: value}))
        for msg in bad:
            with self.subTest(msg=msg), self.assertRaises(p.ProtocolError):
                p.validate_request(msg)

    def test_sync_requests(self):
        for action in ("get_sync_status", "pull_agy_delta", "ack_agy_sync"):
            req = dict(action=action, chat_id="abc", to_step=-1)
            self.assertEqual(p.validate_request(req)["chat_id"], "abc")
            self.assert_code("invalid_id", p.validate_request, dict(req, chat_id="../x"))
        ack = {"action": "ack_agy_sync", "chat_id": "abc"}
        self.assert_code("invalid_request", p.validate_request, ack)
        for step in (True, None, -2, 0.0, "2"):
            self.assert_code("invalid_request", p.validate_request, dict(ack, to_step=step))
        for brief in (None, "brief_1"):
            validated = p.validate_request(dict(ack, to_step=0, brief_id=brief))
            self.assertEqual(validated["to_step"], 0)
            self.assertEqual(validated.get("brief_id"), brief)
        self.assert_code("invalid_id", p.validate_request, dict(ack, to_step=0, brief_id=""))

    def test_logging_and_home(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGY_GEMINI_BRIDGE_HOME=tmp):
            self.assertEqual(p.get_data_dir(), Path(tmp))
            logger = p.setup_logger(name="test.agb")
            try:
                self.assertFalse(logger.propagate)
                handler, = logger.handlers
                self.assertIsInstance(handler, RotatingFileHandler)
                self.assertEqual((handler.maxBytes, handler.backupCount), (2097152, 2))
                logger.info("ready")
                path = Path(tmp) / "bridge.log"
                self.assertIn("ready", path.read_text(encoding="utf-8"))
                p.setup_logger(path, name="test.agb")
                self.assertIsInstance(logger.handlers[0], logging.NullHandler)
            finally:
                for handler in logger.handlers[:]:
                    logger.removeHandler(handler)
                    handler.close()


if __name__ == "__main__":
    unittest.main()
