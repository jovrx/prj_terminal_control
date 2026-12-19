"""Provide a terminal prompt for DeepSeek Harness's single-turn headless CLI."""

import argparse
import json
import re
import subprocess
from uuid import uuid4

from .text_normalizer import clean_result_text, decode_bytes

PROMPT = "DeepSeek Harness > "
RUNNING = "DeepSeek Harness | running"
TURN = re.compile(r"DeepSeek Harness \| (completed|failed) ([0-9a-f]{12})")
INPUT_PREFIX = ":termlooper:"
SESSION_ID = re.compile(r"session-[A-Za-z0-9_-]{1,100}")


def terminal_input(text):
    return INPUT_PREFIX + json.dumps(text, ensure_ascii=False)


def run_turn(launcher, instruction, session_id):
    args = [
        launcher,
        "headless",
        "--json",
        "--permission-mode",
        "workspace-write",
        "--approval-policy",
        "never",
    ]
    if session_id:
        args.extend(("--session-id", session_id))
    if launcher.lower().endswith(".ps1"):
        args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", *args]
    result = subprocess.run(
        [*args, "-"], input=instruction.encode("utf-8"), capture_output=True, check=False
    )
    final = None
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict) and event.get("type") == "final":
            final = event
    reason = final.get("reason") if final else None
    failed = isinstance(reason, dict) and reason.get("kind") == "error"
    if result.returncode or final is None or failed:
        diagnostic = clean_result_text(decode_bytes(result.stderr).text).strip()
        return session_id, diagnostic or "DeepSeek Harness did not return a final response.", False
    new_id = final.get("sessionId")
    if not isinstance(new_id, str) or not SESSION_ID.fullmatch(new_id):
        return session_id, "DeepSeek Harness returned an invalid session ID.", False
    return new_id, clean_result_text(str(final.get("text") or "")), True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("launcher")
    parser.add_argument("context", nargs="?", default="")
    args = parser.parse_args()
    session_id = None
    while True:
        try:
            instruction = input(PROMPT)
            if instruction.startswith(INPUT_PREFIX):
                instruction = json.loads(instruction.removeprefix(INPUT_PREFIX))
                if not isinstance(instruction, str):
                    raise ValueError("expected text")
        except EOFError:
            return
        except KeyboardInterrupt:
            print()
            continue
        except ValueError:
            print("│ Unable to decode terminal input.", flush=True)
            continue
        if instruction.strip() == "/exit":
            return
        if instruction.strip() in {"/clear", "/new"}:
            session_id = None
            print("DeepSeek Harness session cleared.", flush=True)
            continue
        if not instruction.strip():
            continue
        if session_id is None and args.context:
            instruction = f"{args.context}\n\n当前用户需求：\n{instruction}"
        print(RUNNING, flush=True)
        try:
            session_id, output, success = run_turn(args.launcher, instruction, session_id)
        except OSError as exc:
            output, success = str(exc), False
        except KeyboardInterrupt:
            output, success = "DeepSeek Harness task interrupted.", False
        for line in output.splitlines():
            clean = "".join(char for char in line if char == "\t" or char.isprintable())
            print(f"│ {clean}")
        status = "completed" if success else "failed"
        print(f"DeepSeek Harness | {status} {uuid4().hex[:12]}", flush=True)


if __name__ == "__main__":
    main()
