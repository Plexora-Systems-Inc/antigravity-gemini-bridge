import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/patch_mcp_config.py"
KEY = "gemini_web_bridge"


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "mcp_config.json"
        self.script = self.root / "gemini-bridge/server/mcp_server.py"

    def patch(self, *args, success=True):
        result = subprocess.run([sys.executable, SCRIPT, "--config", self.path,
                                 "--server-script", self.script, "--python", sys.executable,
                                 *args], capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_round_trip_preserves_servers_and_backups(self):
        servers = {name: {"command": name, "args": ["文", True], "env": {"value": "?"}}
                   for name in ("gdrive", "github-work", "github-personal")}
        original = {"other": [None], "mcpServers": servers}
        before = json.dumps(original).encode()
        self.path.write_bytes(before)
        self.path.chmod(0o640)
        self.patch("--action", "add")
        after = self.path.read_bytes()
        added = json.loads(after)
        self.assertEqual(added["mcpServers"].pop(KEY),
                         {"command": sys.executable, "args": [str(self.script)]})
        self.assertEqual(added, original)
        self.patch("--action", "remove")
        self.assertEqual(json.loads(self.path.read_bytes()), original)
        self.assertCountEqual([p.read_bytes() for p in self.root.glob("*.bak*")], [before, after])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)

    def test_invalid_config_untouched_even_with_force(self):
        for data in (b"{", b'{"a":{"x":0,"x":1}}', b'{"mcpServers":[]}', b'{"x":NaN}'):
            self.path.write_bytes(data)
            self.patch("--force", success=False)
            self.assertEqual(self.path.read_bytes(), data)
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_ownership(self):
        for entry in ({"command": "python", "args": ["/other/server/mcp_server.py"]},
                      {"command": "other", "args": [str(self.script)]}, None):
            data = json.dumps({"mcpServers": {KEY: entry}}).encode()
            self.path.write_bytes(data)
            for action in ("add", "remove"):
                self.patch("--action", action, success=False)
                self.assertEqual(self.path.read_bytes(), data)
            self.patch("--force")
            self.path.write_bytes(data)
            self.patch("--action", "remove", "--force")
            self.assertEqual(json.loads(self.path.read_bytes())["mcpServers"], {})

    def test_private_creation_atomic_replace_and_dry_run(self):
        self.patch("--dry-run")
        self.assertFalse(list(self.root.iterdir()))
        self.patch()
        with self.path.open("rb") as old:
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                self.patch("--action", "remove")
                self.assertIn(KEY, json.load(old)["mcpServers"])
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.patch("--dry-run", "--key", "extra")
        self.assertNotIn("extra", json.loads(self.path.read_bytes())["mcpServers"])

    def test_utf8_bom_and_exact_script_ownership(self):
        other = self.root / "other-ws/.agents/plugins/gemini-bridge/server/mcp_server.py"
        bom_payload = "\ufeff" + json.dumps(
            {"mcpServers": {KEY: {"command": sys.executable, "args": [str(other)]}}}
        )
        self.path.write_bytes(bom_payload.encode("utf-8"))
        # Different workspace's gemini-bridge script must NOT be treated as owned.
        self.patch("--action", "remove", success=False)
        self.assertIn(KEY, json.loads(self.path.read_bytes().decode("utf-8-sig"))["mcpServers"])
        # Exact matching script succeeds even with UTF-8 BOM.
        self.patch("--action", "add", "--server-script", other)
        self.patch("--action", "remove", "--server-script", other)
        self.assertEqual(json.loads(self.path.read_bytes())["mcpServers"], {})
