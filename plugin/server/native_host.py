#!/usr/bin/env python3
"""Process one Chrome Native Messaging request per invocation."""

import sys
from pathlib import Path

if __package__:
    from . import __version__, protocol
    from .store import BridgeStore
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import __version__
    import protocol
    from store import BridgeStore


def dispatch(req, data_dir):
    action = req["action"]
    if action == "ping":
        return {"ok": True, "protocol_version": protocol.PROTOCOL_VERSION,
                "version": __version__, "data_dir": str(data_dir)}
    store = BridgeStore(data_dir)
    if action == "upsert_chat":
        result = store.upsert_chat(req["chat"], force_replace=req.get("force_replace", False),
                                   auto_watch=req.get("auto_watch", False))
        fields = ("status", "chat_id", "turns_count", "previous_turns_count",
                  "has_outbox", "outbox_brief_id")
        return {"ok": True, **{key: result[key] for key in fields}}
    if action == "get_outbox":
        return store.get_outbox(req["chat_id"])
    if action == "get_sync_status":
        return store.get_sync_status(req["chat_id"], touch_web_seen=True)
    if action == "pull_agy_delta":
        return store.pull_agy_delta(req["chat_id"])
    if action == "ack_agy_sync":
        return store.ack_agy_sync(req["chat_id"], req["to_step"], req.get("brief_id"),
                                  req.get("agy_conv_id"))
    return store.ack_outbox(req["chat_id"], req["brief_id"])


def main():
    protocol.configure_binary_stdio()
    data_dir = protocol.get_data_dir()
    logger = protocol.setup_logger(data_dir, name="agb.host")
    try:
        message = protocol.read_message()
        if message is None:
            return
        req = protocol.validate_request(message)
        protocol.write_message(dispatch(req, data_dir))
        logger.info("Completed %s", req["action"])
    except protocol.ProtocolError as exc:
        logger.warning("Request failed (%s)", exc.code)
        protocol.write_message(protocol.make_error_response(exc.code, exc.message))
    except Exception:
        logger.exception("Native host failure")
        protocol.write_message(protocol.make_error_response("internal_error", "Native host failed"))


if __name__ == "__main__":
    sys.exit(main())
