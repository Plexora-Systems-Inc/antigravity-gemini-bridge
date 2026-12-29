"""Audit the extension and plugin before packaging a release."""

import argparse
import ast
import base64
import hashlib
import json
from pathlib import Path
import re
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
SIZES = (16, 48, 128)
REQUIRED = (
    "plugin/plugin.json", "plugin/mcp_config.json", "plugin/server/panel.html",
    "extension/manifest.json",
    "extension/background/service_worker.js",
    *(f"plugin/server/{name}.py" for name in
      ("__init__", "protocol", "store", "agy_reader", "native_host", "mcp_server", "cli")),
    *(f"plugin/skills/{name}-gemini/SKILL.md" for name in ("pull", "push")),
    *(f"extension/icons/icon-{size}.png" for size in SIZES),
    *(f"extension/content/{name}.js" for name in ("selectors", "md_converter", "extractor", "ui_overlay")),
    *(f"scripts/{name}" for name in ("install.sh", "install.ps1", "register_native_host.py",
                                     "patch_mcp_config.py", "check_release.py")),
)


def der_field(data, tag):
    """Split one definite-length DER field from the remaining bytes."""
    if len(data) < 2 or data[0] != tag:
        raise ValueError("Invalid DER public key")
    size, offset = data[1], 2
    if size >= 128:
        count = size - 128
        if not 1 <= count <= 4 or len(data) < 2 + count:
            raise ValueError("Invalid DER length")
        offset += count
        size = int.from_bytes(data[2:offset], "big")
    if not size or offset + size > len(data):
        raise ValueError("Empty or truncated DER field")
    return data[offset:offset + size], data[offset + size:]


def extension_id(key):
    if not isinstance(key, str) or not key:
        raise ValueError("Missing manifest public key. Provide --ext-id")
    der = base64.b64decode(key, validate=True)
    # SubjectPublicKeyInfo contains an algorithm identifier and a BIT STRING.
    sequence, trailing = der_field(der, 0x30)
    algorithm, rest = der_field(sequence, 0x30)
    bits, extra = der_field(rest, 0x03)
    if trailing or extra or algorithm[0] != 0x06 or len(bits) < 2 or bits[0] != 0:
        raise ValueError("Expected a DER public key")
    digest = hashlib.sha256(der).digest()[:16]
    return "".join(chr(97 + int(n, 16)) for n in digest.hex())


def validate_manifest(manifest):
    origin = ["https://gemini.google.com/*"]
    if type(manifest.get("manifest_version")) is not int or manifest["manifest_version"] != 3:
        raise ValueError("Manifest V3 required")
    permissions = manifest.get("permissions", [])
    if not isinstance(permissions, list) or any(
            item not in ("nativeMessaging",) for item in permissions):
        raise ValueError("Unexpected extension permissions")
    if manifest.get("host_permissions") != origin:
        raise ValueError("Unexpected host_permissions")
    scripts = manifest.get("content_scripts")
    if not isinstance(scripts, list) or not scripts or any(
            not isinstance(item, dict) or item.get("matches") != origin for item in scripts):
        raise ValueError("Every content script must match Gemini exclusively")
    for field in ("optional_permissions", "optional_host_permissions", "externally_connectable"):
        if field in manifest:
            raise ValueError(f"Forbidden manifest field: {field}")
    csp = manifest.get("content_security_policy", {})
    if not isinstance(csp, dict) or set(csp) - {"extension_pages", "sandbox"}:
        raise ValueError("Invalid content_security_policy")
    for policy in csp.values():
        if not isinstance(policy, str):
            raise ValueError("Invalid CSP")
        for directive in policy.split(";"):
            tokens = directive.split()
            if tokens and (len(tokens) != 2 or tokens[1] not in ("'self'", "'none'")
                           or tokens[0] not in ("default-src", "script-src", "object-src",
                                                "style-src", "img-src", "connect-src", "base-uri")):
                raise ValueError(f"Unsafe or unsupported CSP directive: {directive}")
    if not re.fullmatch("[a-p]{32}", extension_id(manifest.get("key"))):
        raise ValueError("Invalid Chromium extension ID")


def validate_png(path, size):
    data = path.read_bytes()
    if (not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
            or data[16:24] != struct.pack(">II", size, size)
            or b"IDAT" not in data or not data.endswith(b"IEND\xaeB`\x82")):
        raise ValueError(f"Expected a {size}x{size} PNG: {path}")


def assignments(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value


def tool_names(path):
    """Read literal tool descriptors and named registries without running MCP code."""
    tree = ast.parse(path.read_bytes())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "name" and isinstance(value, ast.Constant):
                    names.add(value.value)
        elif isinstance(node, ast.keyword) and node.arg == "name" and isinstance(node.value, ast.Constant):
            names.add(node.value.value)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id.lower().lstrip("_") in ("tool", "toolspec", "tool_definition")
              and node.args and isinstance(node.args[0], ast.Constant)):
            names.add(node.args[0].value)
    for name, value in assignments(tree):
        if name.upper().strip("_") in ("TOOLS", "TOOL_NAMES", "TOOL_HANDLERS", "TOOL_SCHEMAS", "TOOL_MAP"):
            if isinstance(value, ast.Dict):
                keys = value.keys
            elif isinstance(value, (ast.Tuple, ast.List, ast.Set)):
                keys = value.elts
            else:
                continue
            names.update(key.value for key in keys if isinstance(key, ast.Constant))
    if not names or not all(isinstance(name, str) and name for name in names):
        raise ValueError("No valid literal MCP tool names found")
    return names


def check_release(root=ROOT, tag=None):
    root = Path(root)
    missing = [name for name in REQUIRED if not (root / name).is_file()]
    if missing:
        raise ValueError("Missing required files: " + ", ".join(missing))
    plugin = json.loads((root / "plugin/plugin.json").read_bytes())
    extension = root / "extension"
    manifest = json.loads((extension / "manifest.json").read_bytes())
    version = plugin.get("version")
    init = ast.parse((root / "plugin/server/__init__.py").read_bytes())
    versions = [ast.literal_eval(value) for name, value in assignments(init) if name == "__version__"]
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}", version)
            or manifest.get("version") != version or versions != [version]):
        raise ValueError("Invalid or inconsistent plugin, extension and server versions")
    if tag is not None and (not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag) or tag[1:] != version):
        raise ValueError(f"Expected release tag v{version}, got {tag!r}")
    validate_manifest(manifest)
    for path in extension.rglob("*"):
        if path.is_symlink() or path.suffix.lower() in (".pem", ".key", ".p12", ".pfx", ".pk8", ".der") or (
                path.is_file() and re.search(rb"-----BEGIN [^-]*PRIVATE KEY-----", path.read_bytes())):
            raise ValueError(f"Forbidden key file or symlink: {path}")
    for size in SIZES:
        validate_png(extension / f"icons/icon-{size}.png", size)

    servers = json.loads((root / "plugin/mcp_config.json").read_bytes()).get("mcpServers")
    name = plugin.get("name")
    if not isinstance(name, str) or not name or not isinstance(servers, dict) or not servers:
        raise ValueError("Missing plugin or MCP server name")
    tools = tool_names(root / "plugin/server/mcp_server.py")
    for server in servers:
        for tool in tools:
            qualified = f"mcp_{name}_{server}_{tool}"
            if len(qualified) > 64:
                raise ValueError(f"MCP tool exceeds 64 characters: {qualified}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag")
    args = parser.parse_args()
    try:
        check_release(tag=args.tag)
    except (OSError, ValueError, TypeError, AttributeError, SyntaxError) as exc:
        sys.exit(f"Release audit failed: {exc}")
    print("Release audit passed")
