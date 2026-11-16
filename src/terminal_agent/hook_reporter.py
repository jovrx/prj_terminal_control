"""Standalone, stdlib-only project reporter. Hook failure never blocks the CLI."""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

NATIVE = {
    "UserPromptSubmit": "started",
    "PermissionRequest": "waiting_approval",
    "PostToolUse": "resumed",
    "Stop": "completed",
    "StopFailure": "failed",
    "SessionEnd": "interrupted",
    "Interrupt": "interrupted",
}


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def prompt_digest(value):
    return digest(value.replace("\r\n", "\n").strip())


def message_text(record):
    content = record.get("message", {}).get("content", "")
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if b.get("type") == "text")


def transcript_records(path, offset, limit=4_194_304):
    with path.open("rb") as file:
        file.seek(offset)
        data = file.read(limit + 1)
    if len(data) > limit:
        return []
    records = []
    for line in data.splitlines(keepends=True):
        try:
            record = json.loads(line)
            if isinstance(record, dict):
                records.append((offset, record))
        except (ValueError, UnicodeError):
            pass
        offset += len(line)
    return records


def transcript_baseline(payload, prompt_hash):
    """Keep only local offsets/hashes, never send transcript content to the service."""
    if not payload.get("transcript_path"):
        return None
    path = Path(payload["transcript_path"]).resolve()
    try:
        size = path.stat().st_size
        with path.open("rb") as file:
            prefix = file.read(min(size, 4096))
        # UserPromptSubmit can run just before or just after the new user record is appended.
        records = transcript_records(path, max(0, size - 262144), limit=262144)
        meaningful = [
            (offset, r)
            for offset, r in records
            if (
                r.get("type") == "assistant"
                or (r.get("type") == "user" and message_text(r) and not r.get("isMeta"))
            )
        ]
        offset = size
        if meaningful:
            position, last = meaningful[-1]
            if last.get("type") == "user" and prompt_digest(message_text(last)) == prompt_hash:
                offset = position
        return {
            "path": str(path),
            "offset": offset,
            "prefix_size": len(prefix),
            "prefix_hash": hashlib.sha256(prefix).hexdigest(),
        }
    except OSError:
        return {
            "path": str(path),
            "offset": 0,
            "prefix_size": 0,
            "prefix_hash": hashlib.sha256(b"").hexdigest(),
        }


def verified_no_turn_event(context, payload, event):
    """Claude lacks turn_id: reject an old callback unless current transcript proves it."""
    baseline = context.get("transcript")
    if not baseline or not payload.get("transcript_path"):
        return False
    path = Path(payload["transcript_path"]).resolve()
    if str(path) != baseline["path"]:
        return False
    try:
        with path.open("rb") as file:
            prefix = file.read(baseline["prefix_size"])
        if hashlib.sha256(prefix).hexdigest() != baseline["prefix_hash"]:
            return False
        records = [r for _, r in transcript_records(path, baseline["offset"])]
    except (OSError, ValueError):
        return False
    users = [
        i
        for i, r in enumerate(records)
        if r.get("type") == "user" and message_text(r) and not r.get("isMeta")
    ]
    if len(users) != 1 or prompt_digest(message_text(records[users[0]])) != context["prompt_hash"]:
        return False
    assistants = [r for r in records[users[0] + 1 :] if r.get("type") == "assistant"]
    if event == "completed":
        if not assistants or not payload.get("last_assistant_message"):
            return False
        final = assistants[-1]
        return (
            final.get("message", {}).get("stop_reason") == "end_turn"
            and message_text(final).strip() == payload["last_assistant_message"].strip()
        )
    if event in {"waiting_approval", "resumed"} and payload.get("tool_use_id"):
        return any(
            block.get("type") == "tool_use" and block.get("id") == payload["tool_use_id"]
            for record in assistants
            for block in record.get("message", {}).get("content", [])
            if isinstance(block, dict)
        )
    # Error/exit events without a native turn or unique transcript evidence use UIA fallback.
    return False


def report(root, agent, payload):
    occurred_at = time.time()
    token = os.environ.get("TERMINAL_AGENT_HOOK_TOKEN", "")
    event = NATIVE.get(payload.get("hook_event_name"))
    session = payload.get("session_id")
    if not event or not session or payload.get("agent_id"):
        return {}
    root = Path(root)
    config = json.loads((root / ".terminal-agent/hooks.json").read_text(encoding="utf-8-sig"))
    if not config.get("enabled") or event not in config.get("events", []):
        return {}
    url = urllib.parse.urlparse(config["endpoint"])
    if (
        url.scheme != "http"
        or url.hostname not in {"127.0.0.1", "localhost", "::1"}
        or url.username
        or url.password
    ):
        return {}
    # No management token is used. Each direct CLI session registers with a
    # project-local bootstrap credential and receives its own event credential.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def register():
        secret_path = root / ".terminal-agent/registration.token"
        if not secret_path.exists():
            return ""
        secret = secret_path.read_text(encoding="utf-8").strip()
        request = urllib.request.Request(
            config["endpoint"].rsplit("/", 1)[0] + "/register",
            data=json.dumps(
                {
                    "project_id": config["project_id"],
                    "agent": agent,
                    "session_id": session,
                    "cwd": payload.get("cwd", ""),
                    "reporter_pid": os.getpid(),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + secret},
        )
        with opener.open(request, timeout=2) as response:
            result = json.load(response)
        return result.get("token", "") if result.get("status") == "active" else ""

    if not token:
        token = register()
    if not token:
        return {}
    path = root / ".terminal-agent/runs" / (digest(token + session) + ".json")
    context = {}
    native_turn = payload.get("turn_id", "")
    if event != "started":
        try:
            context = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if native_turn and native_turn != context.get("native_turn", ""):
            return {}
        if not native_turn and not verified_no_turn_event(context, payload, event):
            return {}
    else:
        # Clear previous context even when this prompt isn't a managed task.
        path.unlink(missing_ok=True)
    body = {
        "project_id": config["project_id"],
        "agent": agent,
        "session_id": session,
        "event": event,
        "event_id": uuid.uuid4().hex,
        "occurred_at": occurred_at,
        "cwd": payload.get("cwd", ""),
        "native_turn": native_turn,
        "task_id": context.get("task_id"),
        "turn_key": context.get("turn_key"),
        "prompt_hash": prompt_digest(payload.get("prompt", "")) if event == "started" else "",
    }
    request = urllib.request.Request(
        config["endpoint"],
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    # Ignore proxy environment variables: this callback must remain on loopback.
    try:
        with opener.open(request, timeout=2) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        # A manually launched CLI can inherit an obsolete controller credential.
        # Only a new prompt can establish a fresh turn; never replay an old Stop.
        if exc.code != 401 or event != "started":
            raise
        token = register()
        if not token:
            return {}
        request.add_header("Authorization", "Bearer " + token)
        path = root / ".terminal-agent/runs" / (digest(token + session) + ".json")
        with opener.open(request, timeout=2) as response:
            result = json.load(response)
    if event == "started" and "task_id" in result and result.get("turn_key"):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        prompt_hash = prompt_digest(payload.get("prompt", ""))
        temporary.write_text(
            json.dumps(
                {
                    **result,
                    "native_turn": native_turn,
                    "prompt_hash": prompt_hash,
                    "transcript": transcript_baseline(payload, prompt_hash),
                }
            ),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--agent", choices=["codex", "claude"], required=True)
    args = parser.parse_args()
    try:
        payload = json.loads(sys.stdin.buffer.read(131073).decode("utf-8-sig"))
        report(args.project, args.agent, payload)
    except Exception:
        pass  # A monitoring failure must not block Agent execution or expose payloads.


if __name__ == "__main__":
    main()
