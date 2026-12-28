"""Opt in to one global MCP entry while preserving other server configurations."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def invalid_number(value):
    raise ValueError(f"Invalid JSON number: {value}")


def owned(entry, script):
    if not isinstance(entry, dict):
        return False
    command, args = entry.get("command"), entry.get("args")
    if not (isinstance(command, str) and re.fullmatch(
            r"python(?:3(?:\.\d+)?)?(?:\.exe)?", Path(command).name, re.I)
            and isinstance(args, list) and len(args) == 1 and isinstance(args[0], str)):
        return False
    path = Path(args[0]).expanduser().absolute()
    return path == script


def backup(path, data, mode):
    number = 0
    while True:
        suffix = ".bak" if not number else f".bak.{number}"
        try:
            fd = os.open(str(path) + suffix, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            break
        except FileExistsError:
            number += 1
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def patch(args):
    path = args.config.expanduser()
    if path.is_symlink():
        raise ValueError("Refusing to replace a config symlink")
    original = path.read_bytes() if path.exists() else None
    config = {} if original is None else json.loads(
        original.decode("utf-8-sig"), object_pairs_hook=unique_object, parse_constant=invalid_number)
    if not isinstance(config, dict) or not isinstance(config.setdefault("mcpServers", {}), dict):
        raise ValueError("Expected a config object with an mcpServers object")
    servers = config["mcpServers"]
    script = args.server_script.expanduser().absolute()
    if args.key in servers and not args.force and not owned(servers[args.key], script):
        raise ValueError(f"Unowned server {args.key!r}. Use --force to replace or remove it")
    if args.action == "remove":
        if args.key not in servers:
            return
        del servers[args.key]
    else:
        entry = {"command": args.python, "args": [str(script)]}
        if servers.get(args.key) == entry:
            return
        servers[args.key] = entry
    data = (json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    if args.dry_run:
        print(f"Would {args.action} {args.key} in {path}")
        return
    mode = 0o600
    if original is not None:
        mode = stat.S_IMODE(path.stat().st_mode)
        backup(path, original, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("add", "remove"), default="add")
    parser.add_argument("--config", type=Path, default=Path.home() / ".gemini/config/mcp_config.json")
    parser.add_argument("--key", default="gemini_web_bridge")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--server-script", type=Path,
                        default=Path(__file__).resolve().parents[1] / "plugin/server/mcp_server.py")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        patch(args)
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
