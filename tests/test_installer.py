import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

from plugin.server import protocol, store


ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "scripts/register_native_host.py"
HOST = ROOT / "plugin/server/native_host.py"
EXT_ID = "aohghamfgdknnnlcmlbhjkmcbnbnobmc"
HOST_NAME = "com.local.antigravity_gemini_bridge"


class Sandbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "user's home"
        self.data = self.home / ".gemini/gemini-web-context"
        self.runtime = self.data / "runtime"
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        LOCALAPPDATA=str(self.home / "local"), XDG_CONFIG_HOME=str(self.home / "xdg"),
                        AGY_GEMINI_BRIDGE_HOME=str(self.data))

    def run_cmd(self, *cmd, success=True, stdin=b"", **kwargs):
        result = subprocess.run(cmd, input=stdin, capture_output=True, env=self.env,
                                timeout=30, **kwargs)
        self.assertEqual(result.returncode == 0, success, (cmd, result.stdout, result.stderr))
        return result.stdout

    def host(self, request, command=(sys.executable, HOST)):
        frame = request if isinstance(request, bytes) else protocol.encode_frame(request)
        raw = self.run_cmd(*command, stdin=frame)
        self.assertEqual(struct.unpack("=I", raw[:4])[0], len(raw) - 4)
        return json.loads(raw[4:])


class NativeHostTests(Sandbox):
    def test_framed_round_trip(self):
        ping = protocol.encode_frame({"action": "ping"})
        self.assertEqual(self.host(ping + ping), {"ok": True, "protocol_version": 1,
                                                 "version": "0.2.0", "data_dir": str(self.data)})
        chat = {"chat_id": "abc", "url": "https://gemini.google.com/app/abc", "title": "Test",
                "turns": [{"role": "user", "content": "秘密 chat body"}]}
        self.assertEqual(self.host({"action": "upsert_chat", "chat": chat}),
                         {"ok": True, "status": "created", "chat_id": "abc", "turns_count": 1,
                          "previous_turns_count": 0, "has_outbox": False, "outbox_brief_id": None})
        brief = store.BridgeStore(self.data).publish_outbox("abc", "Title", "private brief")
        get = {"action": "get_outbox", "chat_id": "abc"}
        self.assertEqual(self.host(get)["markdown"], "private brief")
        ack = dict(get, action="ack_outbox", brief_id=brief["brief_id"])
        self.assertEqual(self.host(ack)["status"], "acked")
        self.assertEqual(self.host(ack)["status"], "already_acked")
        self.assertFalse(self.host(get)["exists"])
        log = (self.data / "bridge.log").read_text(encoding="utf-8")
        self.assertNotIn("private brief", log)
        self.assertNotIn("秘密 chat body", log)

    def test_eof_and_errors(self):
        self.assertEqual(self.run_cmd(sys.executable, HOST), b"")
        for msg, code in ((b"\x03", "truncated_frame"), ({"action": "unknown"}, "invalid_action"),
                          ({"action": "ack_outbox", "chat_id": ".."}, "invalid_id")):
            response = self.host(msg)
            self.assertFalse(response["ok"])
            self.assertEqual(response["error"]["code"], code)
        db = store.BridgeStore(self.data)
        path = db.outbox_dir / "abc.md"
        path.write_text("sensitive malformed brief")
        response = self.host({"action": "get_outbox", "chat_id": "abc"})
        self.assertEqual(response["error"]["code"], "internal_error")
        self.assertNotIn("Traceback", str(response))
        self.assertIn("Traceback", (self.data / "bridge.log").read_text())

    def test_oversize_outbox_returns_one_error_frame(self):
        db = store.BridgeStore(self.data)
        db.publish_outbox("abc", "title", "a")
        path = db.outbox_dir / "abc.md"
        size = protocol.MAX_OUTBOUND_BYTES
        text = path.read_text(encoding="utf-8")
        text = text[:-1].replace('"chars": 1', f'"chars": {size}') + "a" * size
        path.write_text(text, encoding="utf-8", newline="")
        response = self.host({"action": "get_outbox", "chat_id": "abc"})
        self.assertEqual(response["error"]["code"], "message_too_large")


class RegistrationTests(Sandbox):
    def register(self, *args, **kwargs):
        return self.run_cmd(sys.executable, REGISTER, *args, **kwargs)

    def test_id_and_dry_run(self):
        self.assertEqual(self.register("derive-id", "--manifest", ROOT / "extension/manifest.json")
                         .decode().strip(), EXT_ID)
        for value in ("", "z" * 32, "A" * 32, EXT_ID + "\n"):
            self.register("install", "--ext-id", value, success=False)
        manifest = self.root / "missing-key.json"
        manifest.write_text("{}")
        self.register("install", "--manifest", manifest, success=False)
        self.register("install", "--dry-run", "--browser", "all")
        self.register("uninstall", "--dry-run")
        self.assertFalse(self.home.exists())

    def test_browser_paths(self):
        from scripts.register_native_host import manifest_path, registry_key
        for browser, linux, mac, win in (
                ("chrome", "google-chrome", "Google/Chrome", r"Google\Chrome"),
                ("chromium", "chromium", "Chromium", "Chromium"),
                ("brave", "BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser",
                 r"BraveSoftware\Brave-Browser"),
                ("edge", "microsoft-edge", "Microsoft Edge", r"Microsoft\Edge")):
            tail = Path("NativeMessagingHosts") / (HOST_NAME + ".json")
            self.assertEqual(manifest_path(browser, "linux", self.home, {}), self.home / ".config" / linux / tail)
            self.assertEqual(manifest_path(browser, "linux", self.home, self.env), self.home / "xdg" / linux / tail)
            self.assertEqual(manifest_path(browser, "darwin", self.home, {}),
                             self.home / "Library/Application Support" / mac / tail)
            self.assertEqual(registry_key(browser), rf"Software\{win}\NativeMessagingHosts\{HOST_NAME}")
            self.assertEqual(manifest_path(browser, "win32", self.home, self.env),
                             self.home / "local/antigravity-gemini-bridge/manifests" / browser / tail.name)

    def test_windows_launcher_and_installed_config(self):
        from scripts.register_native_host import launcher_text
        for path in ('C:/%TEMP%/file', 'C:/bad"path', 'bad\ncommand'):
            with self.assertRaises(ValueError):
                launcher_text(path, "host.py", "C:/data", True)
        launcher = launcher_text("C:/Program Files/python.exe", "C:/user dir/host.py", "C:/张三/data", True)
        self.assertIn("@chcp 65001 >nul", launcher)
        self.assertIn('if not defined AGY_GEMINI_BRIDGE_HOME set "AGY_GEMINI_BRIDGE_HOME=C:/张三/data"', launcher)
        self.assertIn('"C:/Program Files/python.exe" -I -B "C:/user dir/host.py" %*', launcher)
        unix_launcher = launcher_text("/usr/bin/python3", "/tmp/rt/native_host.py", "/tmp/custom data", False)
        self.assertIn("AGY_GEMINI_BRIDGE_HOME", unix_launcher)
        self.assertIn("-I -B", unix_launcher)
        self.assertIn("'/tmp/custom data'", unix_launcher)
        config = self.root / "mcp_config.json"
        config.write_text('{"mcpServers":{"web":{"command":"python3","args":["app.py"]}}}')
        self.register("patch-plugin-mcp", "--config", config)
        self.assertEqual(json.loads(config.read_bytes())["mcpServers"]["web"],
                         {"command": str(Path(sys.executable).resolve()), "args": ["app.py"]})

    def test_reject_workspace_runtime(self):
        self.register("install", "--owner", self.home, success=False)
        self.assertFalse(self.runtime.exists())

    @unittest.skipIf(os.name == "nt", "Unix symlinks")
    def test_linked_runtime_and_purge_entries(self):
        db = store.BridgeStore(self.data)
        destination = self.root / "external"
        destination.mkdir()
        self.runtime.symlink_to(destination, target_is_directory=True)
        self.register("install", success=False)
        self.assertEqual(list(destination.iterdir()), [])
        self.runtime.unlink()
        (self.data / "bridge.log").symlink_to(destination)
        self.register("purge-data", "--confirm-purge", success=False)
        self.assertTrue(db.chats_dir.exists())
        self.assertTrue(destination.exists())

    @unittest.skipIf(os.name == "nt", "Real HKCU lifecycle runs only on disposable Windows CI")
    def test_owners(self):
        owners = ["global", str(self.root / "ws1"), str(self.root / "ws2")]
        for owner, browser in zip(owners, ("chrome", "all", "edge")):
            self.register("install", "--owner", owner, "--browser", browser)
        ledger = self.runtime / "owners.json"
        self.assertEqual(json.loads(ledger.read_bytes()),
                         {"owners": sorted(owners), "browsers": ["brave", "chrome", "chromium", "edge"]})
        self.assertEqual(stat.S_IMODE(self.runtime.stat().st_mode), 0o700)
        manifests = list(self.home.rglob(HOST_NAME + ".json"))
        self.assertEqual(len(manifests), 4)
        for owner in owners[1:]:
            self.register("uninstall", "--owner", owner)
            self.assertTrue(all(p.exists() for p in manifests))
            self.assertIn("global", json.loads(ledger.read_bytes())["owners"])
        self.register("uninstall", "--dry-run")
        self.assertTrue(ledger.exists())
        self.register("uninstall")
        self.assertFalse(self.runtime.exists())
        self.assertFalse(any(p.exists() for p in manifests))
        self.assertTrue((self.data / "index.db").exists())

    def test_purge_guards_and_allowlist(self):
        purge = ("purge-data", "--confirm-purge")
        self.data.mkdir(parents=True)
        sentinel = self.data / "unrelated"
        sentinel.touch()
        self.register(*purge, success=False)
        marker = self.data / store.DATA_MARKER_NAME
        marker.write_text('{"managed_by":"antigravity-gemini-bridge","schema_version":true}')
        self.register(*purge, success=False)
        marker.write_text(json.dumps(store.DATA_MARKER_PAYLOAD))
        self.register("purge-data", success=False)
        for unsafe in (self.home, Path(self.home.anchor)):
            self.env["AGY_GEMINI_BRIDGE_HOME"] = str(unsafe)
            if unsafe == self.home:
                (unsafe / marker.name).write_bytes(marker.read_bytes())
            self.register(*purge, success=False)
        if os.name != "nt":
            link = self.root / "link"
            link.symlink_to(self.data, target_is_directory=True)
            self.env["AGY_GEMINI_BRIDGE_HOME"] = str(link)
            self.register(*purge, success=False)
        self.env["AGY_GEMINI_BRIDGE_HOME"] = str(self.data)
        self.runtime.mkdir()
        ledger = self.runtime / "owners.json"
        ledger.write_text('{"owners":["global"],"browsers":["chrome"]}')
        self.register(*purge, success=False)
        ledger.write_text('{"owners":["global"],"owners":[],"browsers":[]}')
        self.register(*purge, success=False)
        ledger.write_text('{"owners":[],"browsers":[]}')
        for name in ("index.db", "index.db-shm", "index.db-wal", "bridge.log", "bridge.log.1",
                     "bridge.log.2", ".bridge.lock"):
            (self.data / name).touch()
        for name in ("chats", "outbox"):
            (self.data / name).mkdir()
            (self.data / name / "data.md").touch()
        stray = self.data / "chats/user-notes.txt"
        stray.touch()
        self.register(*purge, success=False)
        self.assertTrue(stray.exists())
        stray.unlink()
        before = set(self.data.rglob("*"))
        self.register(*purge, "--dry-run")
        self.assertEqual(before, set(self.data.rglob("*")))
        self.register(*purge)
        self.assertEqual(list(self.data.iterdir()), [sentinel])


class Checkout(Sandbox):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "source"
        for name in ("plugin", "extension", "scripts"):
            shutil.copytree(ROOT / name, self.repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        # Keep the integration fixture runnable in the installer-only worktree.
        self.files = {
            "plugin/plugin.json": '{"name":"gemini-bridge","version":"0.2.0"}',
            "plugin/mcp_config.json": '{"mcpServers":{"web":{"command":"python3","args":["server/mcp_server.py"]}}}',
            "plugin/server/mcp_server.py": 'TOOLS = [{"name":"list_gemini_chats"}, {"name":"publish_to_gemini"}]',
            "plugin/skills/pull-gemini/SKILL.md": "Pull",
            "plugin/skills/push-gemini/SKILL.md": "Push",
        }
        for name, contents in self.files.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(contents, encoding="utf-8")


@unittest.skipUnless(os.name != "nt" and shutil.which("bash"), "Requires Unix Bash")
class InstallerTests(Checkout):
    def test_dry_and_piped(self):
        installer = self.repo / "scripts/install.sh"
        self.run_cmd(installer, "--dry-run", "--workspace", self.root / "workspace")
        self.run_cmd(installer, "--purge-data", success=False)
        self.run_cmd(installer, "--dry-run", "--repo", "bad repo", success=False)
        self.run_cmd(installer, "--dry-run", "--version", "0.2.0", success=False)
        self.run_cmd(installer, "--dry-run", "--ext-id", "not-valid", success=False)
        out = self.run_cmd("bash", "-s", "--", "--dry-run", "--repo", "example/bridge",
                           "--version", "v0.2.0", stdin=installer.read_bytes(), cwd="/tmp").decode("utf-8")
        self.assertIn("Mode: remote bootstrap", out)
        self.assertIn("antigravity-gemini-bridge-v0.2.0.zip", out)
        self.assertIn("Extension target:", out)
        self.assertFalse(self.home.exists())

    def test_remote_helpers_sha256_and_zip_safety(self):
        import hashlib, zipfile
        installer = self.repo / "scripts/install.sh"
        script = installer.read_text(encoding="utf-8")
        # Extract the Python body embedded in verify_sha256 and safe_extract_bundle?
        # Validate directly via calling bash helper functions sourced safely? No, just check
        # invalid bundle & traversal patterns with a temp zip against the exact helper code.
        extract_code = script.split("safe_extract_bundle() {")[1].split("<<'PY'\n")[1].split("\nPY")[0]
        sha_code = script.split("verify_sha256() {")[1].split("<<'PY'\n")[1].split("\nPY")[0]
        good_zip = self.root / "antigravity-gemini-bridge-v0.2.0.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("antigravity-gemini-bridge/plugin/plugin.json", '{"name":"gemini-bridge"}')
            zf.writestr("antigravity-gemini-bridge/scripts/register_native_host.py", "# stub")
            zf.writestr("antigravity-gemini-bridge/extension/manifest.json", '{"name":"Antigravity Gemini Bridge"}')
        sums = self.root / "SHA256SUMS.txt"
        digest = hashlib.sha256(good_zip.read_bytes()).hexdigest()
        sums.write_text(f"{digest}  {good_zip.name}\n", encoding="utf-8")
        self.run_cmd(sys.executable, "-c", sha_code, sums, good_zip)
        sums.write_text(f"{'0' * 64}  {good_zip.name}\n", encoding="utf-8")
        self.run_cmd(sys.executable, "-c", sha_code, sums, good_zip, success=False)
        out_dir = self.root / "ext_good"
        out_dir.mkdir()
        extracted = self.run_cmd(sys.executable, "-c", extract_code, good_zip, out_dir).decode("utf-8").strip()
        self.assertEqual(Path(extracted), (out_dir / "antigravity-gemini-bridge").resolve())
        bad_zip = self.root / "bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "nope")
        bad_out = self.root / "ext_bad"
        bad_out.mkdir()
        self.run_cmd(sys.executable, "-c", extract_code, bad_zip, bad_out, success=False)

    def test_upgrade_ping_doctor_and_uninstall(self):
        workspace = self.root / "a workspace"
        command = (self.repo / "scripts/install.sh", "--workspace", workspace)
        target = workspace / ".agents/plugins/gemini-bridge"
        self.run_cmd(*command)
        self.assertTrue(os.access(target / "server/native_host.py", os.X_OK))
        self.assertFalse((self.home / ".gemini/config/mcp_config.json").exists())
        manifest, = self.home.rglob(HOST_NAME + ".json")
        info = json.loads(manifest.read_bytes())
        launcher = self.runtime / "native_host.sh"
        self.assertEqual(info["path"], str(launcher))
        self.assertFalse(launcher.is_relative_to(workspace))
        self.assertEqual(info["allowed_origins"], [f"chrome-extension://{EXT_ID}/"])
        # Verify launcher persists AGY_GEMINI_BRIDGE_HOME and isolates PYTHONPATH via -I.
        clean_env = {k: v for k, v in self.env.items() if k != "AGY_GEMINI_BRIDGE_HOME"}
        poison = self.root / "poison"
        poison.mkdir()
        (poison / "protocol.py").write_text("raise RuntimeError('poisoned')\n")
        clean_env["PYTHONPATH"] = str(poison)
        ping_raw = subprocess.run(
            [launcher],
            input=protocol.encode_frame({"action": "ping"}),
            env=clean_env,
            capture_output=True,
            check=True,
        ).stdout
        ping_resp = protocol.read_message(__import__("io").BytesIO(ping_raw))
        self.assertTrue(ping_resp["ok"])
        self.assertEqual(ping_resp["data_dir"], str(self.data.resolve()))
        self.assertTrue((self.runtime / "agy_reader.py").is_file())
        status_raw = subprocess.run(
            [launcher],
            input=protocol.encode_frame({"action": "get_sync_status", "chat_id": "abc123"}),
            env=clean_env,
            capture_output=True,
            check=True,
        ).stdout
        status_resp = protocol.read_message(__import__("io").BytesIO(status_raw))
        self.assertTrue(status_resp["ok"])
        self.assertFalse(status_resp["bound"])
        self.assertTrue(json.loads(self.run_cmd(sys.executable, target / "server/cli.py",
                                                "doctor", "--json"))["ok"])
        ext_dir = self.data / "extension"
        self.assertTrue((ext_dir / "manifest.json").is_file())
        # --patch-global-mcp must be rejected with --workspace.
        self.run_cmd(*command, "--patch-global-mcp", success=False)
        self.run_cmd(*command, "--no-check")
        self.assertFalse(list(target.rglob("*.pyc")))
        self.assertTrue((ext_dir / "manifest.json").is_file())
        self.run_cmd(*command, "--uninstall")
        self.assertFalse(target.exists())
        self.assertFalse(manifest.exists())
        self.assertFalse(ext_dir.exists())
        self.assertTrue((self.data / "index.db").exists())
        sentinel = self.data / "leave-me"
        sentinel.touch()
        self.run_cmd(*command, "--uninstall", "--purge-data")
        self.assertEqual(list(self.data.iterdir()), [sentinel])

    def test_global_compatibility(self):
        installer = self.repo / "scripts/install.sh"
        config = self.home / ".gemini/config/mcp_config.json"
        self.run_cmd(installer, "--patch-global-mcp")
        self.assertEqual(json.loads(config.read_bytes())["mcpServers"]["gemini_web_bridge"]["args"],
                         [str(config.parent / "plugins/gemini-bridge/server/mcp_server.py")])
        self.run_cmd(installer, "--uninstall", "--patch-global-mcp", "--purge-data")
        self.assertEqual(json.loads(config.read_bytes())["mcpServers"], {})
        self.assertFalse(self.data.exists())


class ReleaseTests(Checkout):
    def test_repository(self):
        missing = [name for name in self.files if not (ROOT / name).is_file()]
        if missing:
            self.skipTest("Partial worktree missing " + ", ".join(missing))
        self.run_cmd(sys.executable, ROOT / "scripts/check_release.py", "--tag", "v0.2.0")

    def test_complete_checkout_and_bad_tags(self):
        from scripts.check_release import check_release
        self.run_cmd(sys.executable, self.repo / "scripts/check_release.py", "--tag", "v0.2.0")
        check_release(self.repo)
        check_release(self.repo, "v0.2.0")
        for tag in ("0.2.0", "v0.2.1", "v0.2.0-rc1", "v0.2.0\n"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                check_release(self.repo, tag)

    def test_manifest_restrictions(self):
        from scripts.check_release import check_release
        path = self.repo / "extension/manifest.json"
        manifest = json.loads(path.read_bytes())
        for key, value in (
                ("permissions", ["cookies"]), ("host_permissions", ["<all_urls>"]),
                ("key", "MAA="),
                ("optional_host_permissions", []), ("optional_permissions", ["tabs"]),
                ("externally_connectable", {}), ("key", "not a key"), ("manifest_version", 2),
                ("content_scripts", []), ("content_scripts", manifest["content_scripts"] +
                                         [{"matches": ["https://example.com/*"]}]),
                ("content_security_policy", {"extension_pages": "script-src 'unsafe-eval'"}),
                ("version", "0.1.1")):
            path.write_text(json.dumps({**manifest, key: value}))
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_release(self.repo)

    def test_assets_tools_and_missing_files(self):
        from scripts.check_release import check_release
        png = self.repo / "extension/icons/icon-16.png"
        tools = self.repo / "plugin/server/mcp_server.py"
        for path, bad in ((png, b"not png"), (png, (png.parent / "icon-48.png").read_bytes()),
                          (tools, b'TOOLS = {"' + b"x" * 43 + b'": None}'),
                          (tools, b'raise RuntimeError("must never import server")'),
                          (self.repo / "plugin/server/__init__.py", b'__version__ = "1.0"')):
            before = path.read_bytes()
            path.write_bytes(bad)
            with self.subTest(path=path), self.assertRaises(ValueError):
                check_release(self.repo)
            path.write_bytes(before)
        secret = self.repo / "extension/private.pem"
        secret.touch()
        with self.assertRaises(ValueError):
            check_release(self.repo)
        secret.unlink()
        png.unlink()
        with self.assertRaises(ValueError):
            check_release(self.repo)

    def test_descriptor_and_registry_limits(self):
        from scripts.check_release import check_release
        tools = self.repo / "plugin/server/mcp_server.py"
        for width in (42, 43):
            name = "x" * width
            tools.write_text(f'TOOLS = [tool("{name}", "desc", {{}})]')
            if width == 42:
                check_release(self.repo)
            else:
                with self.assertRaises(ValueError):
                    check_release(self.repo)
