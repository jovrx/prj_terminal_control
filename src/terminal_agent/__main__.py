import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import load_settings


def configure_logging(*, console=True):
    Path("logs").mkdir(exist_ok=True)
    filename = "terminal-agent.log" if console else "terminal-agent-tray.log"
    handlers = [
        RotatingFileHandler(
            Path("logs") / filename, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
    ]
    if console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
    )


def main():
    parser = argparse.ArgumentParser(description="Windows Terminal AI Agent manager")
    parser.add_argument(
        "command", choices=["serve", "diagnose", "tray"], nargs="?", default="serve"
    )
    parser.add_argument(
        "--config", type=Path, help="TOML settings; credentials come from environment"
    )
    args = parser.parse_args()
    if args.command == "tray":
        from .tray import run_tray

        run_tray(args.config)
        return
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
    configure_logging()
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, workers=1)


if __name__ == "__main__":
    main()
