"""Local SDK substitute copied into a temporary import path by bridge tests."""

import base64
import json
import os
import queue
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent


def mode():
    return (ROOT / "mode").read_text()


def record(value):
    with (ROOT / "calls").open("a", encoding="utf-8") as output:
        output.write(json.dumps(value) + "\n")


class Wcf:
    def __init__(self, *, host, port, block):
        assert (host, port, block) == ("127.0.0.1", 10086, False)
        self.index = 0
        if mode() == "connect_exit":
            os._exit(23)

    def is_login(self):
        return mode() != "logged_out"

    def get_self_wxid(self):
        return "wxid_other" if mode() == "wrong_account" else "wxid_bot"

    def enable_receiving_msg(self):
        return mode() != "receive_disabled"

    def get_msg(self, block=True):
        rows = json.loads((ROOT / "messages").read_text())
        if self.index >= len(rows):
            raise queue.Empty
        row = rows[self.index]
        self.index += 1
        return SimpleNamespace(
            id=row["id"],
            ts=time.time() - row.get("age", 0),
            sender="wxid_user",
            roomid=row.get("room", ""),
            content=row["content"],
            from_self=lambda: row.get("own", False),
            from_group=lambda: bool(row.get("room")),
            is_text=lambda: row.get("text", True),
        )

    def send_text(self, text, recipient):
        self.fail_send()
        record({"text": text, "recipient": recipient})
        return 0

    def fail_send(self):
        if mode() == "send_exit":
            raise SystemExit("SDK private error")
        if mode() == "send_hard_exit":
            os._exit(24)
        if mode() == "send_hang":
            time.sleep(60)

    def send_image(self, filename, recipient):
        record(
            {
                "image": base64.b64encode(Path(filename).read_bytes()).decode(),
                "filename": filename,
                "recipient": recipient,
            }
        )
        self.fail_send()
        return 0

    def cleanup(self):
        record({"cleanup": True})
        if mode() == "cleanup_exit":
            raise SystemExit("SDK cleanup private error")
