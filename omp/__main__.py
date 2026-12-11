"""The `omp` command line: `omp mcp ./memory` serves a memory folder to MCP clients."""

import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(prog="omp", description="Open Memory Protocol tools.")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser(
        "mcp",
        help="serve a memory folder to MCP clients",
        description="Serve a memory folder's remember and recall tools to MCP clients, over "
        "stdio by default or over Streamable HTTP with --port.",
    )
    mcp.add_argument("folder", help="the memory folder (created if missing)")
    mcp.add_argument("--port", type=int, help="serve HTTP at http://127.0.0.1:PORT/mcp")
    mcp.add_argument("--by", help="the contributor of every write, e.g. agent:claude-code")
    args = parser.parse_args(argv)

    from . import mcp as omp_mcp
    from .folder import open as open_folder

    store = open_folder(args.folder)
    if args.port is None:
        try:
            omp_mcp.serve_stdio(store, by=args.by)
        except KeyboardInterrupt:
            pass
        return 0
    server = omp_mcp.MCPServer(store, port=args.port, by=args.by)
    print(f"serving {args.folder} at {server.url}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
