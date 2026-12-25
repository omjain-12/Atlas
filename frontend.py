import argparse
from typing import List, Optional

from agent.live_frontend import serve_live_frontend
from agent.user_frontend import serve_user_frontend


def run_cli() -> None:
    from desktop_agent import DesktopAgent

    agent = DesktopAgent()
    print("DesktopAgent CLI Frontend - Type a command and press Enter (or 'exit' to quit)")
    while True:
        try:
            prompt = input("> ")
            if prompt.lower() == "exit":
                break
            output = agent.execute_task(prompt)
            print(output)
        except KeyboardInterrupt:
            break
    print("Goodbye!")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Atlas Frontend Launcher")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind")
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default: 8765 tester, 8766 user)")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    parser.add_argument("--user", action="store_true", help="Launch the clean end-user chat frontend")
    parser.add_argument("--cli", action="store_true", help="Run legacy DesktopAgent CLI")
    args = parser.parse_args(argv)

    if args.cli:
        run_cli()
        return
    if args.user:
        serve_user_frontend(
            host=args.host,
            port=8766 if args.port is None else args.port,
            open_browser=not args.no_open,
        )
        return
    serve_live_frontend(
        host=args.host,
        port=8765 if args.port is None else args.port,
        open_browser=not args.no_open,
    )


if __name__ == "__main__":
    main()
