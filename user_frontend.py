import argparse
from typing import List, Optional

from agent.user_frontend import serve_user_frontend


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Atlas User Chat Frontend")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind")
    parser.add_argument("--port", type=int, default=8766, help="HTTP port")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args(argv)
    serve_user_frontend(host=args.host, port=args.port, open_browser=not args.no_open)


if __name__ == "__main__":
    main()
