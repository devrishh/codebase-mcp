"""codebase-mcp --root /path/to/repo      (speaks MCP over stdin/stdout)"""
import argparse
import logging
import os
import sys

from .server import serve


def main() -> None:
    ap = argparse.ArgumentParser(prog="codebase-mcp", description="Read-only MCP server for one code repository")
    ap.add_argument("--root", default=os.environ.get("CODEBASE_ROOT", "."), help="repository to serve (default: cwd)")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()
    if not os.path.isdir(args.root):
        sys.exit(f"codebase-mcp: {args.root!r} is not a directory")
    # stdout is the protocol channel: logs must go to stderr
    logging.basicConfig(stream=sys.stderr, level=args.log_level, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    serve(args.root)


if __name__ == "__main__":
    main()
