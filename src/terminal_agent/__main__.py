import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import load_settings


def main():
    parser = argparse.ArgumentParser(description="Windows Terminal AI Agent manager")
    parser.add_argument("command", choices=["serve", "diagnose"], nargs="?", default="serve")
    parser.add_argument(
        "--config", type=Path, help="TOML settings; credentials come from environment"
    )
    args = parser.parse_args()
    settings = load_settings(args.config)
    if args.command == "diagnose":
        from .detector import Detector
        from .windows import WindowsBackend

        backend = WindowsBackend(settings.uia_timeout_seconds, settings.paste_settle_seconds)
        detector = Detector(settings.detector_rules)
        results = []
        for window in backend.enumerate():
            screen = backend.capture(window)
            observation = detector.detect(screen)
            results.append(
                {
                    "hwnd": window.hwnd,
                    "pid": window.pid,
                    "process_name": window.process_name,
                    "visible": window.visible,
                    "window_lifetime_tagged": window.window_token > 0,
                    "readable": screen.readable,
                    "terminal_focused": screen.focused,
                    "overlay_blocked": screen.blocked,
                    "tabs": screen.tabs,
                    "panes": screen.panes,
                    "text_length": len(screen.text),
                    "agent": observation.agent,
                    "state": observation.state,
                    "confidence": observation.confidence,
                    "reason": observation.reason,
                }
            )
        print(json.dumps(results, ensure_ascii=True, indent=2))
        return
    if len(settings.api_token) < 32:
        parser.error("Set TERMINAL_AGENT_API_TOKEN to a random token of at least 32 characters")
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(
                "logs/terminal-agent.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
            ),
        ],
    )
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, workers=1)


if __name__ == "__main__":
    main()
