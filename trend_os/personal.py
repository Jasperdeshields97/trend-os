"""Command line for the personal layer: feed, watch, board, mcp."""
from __future__ import annotations

import argparse
import json

from . import boards, feed, mcp_server, watchlist

COMMANDS = frozenset({"feed", "watch", "board", "mcp"})


def register(sub: argparse._SubParsersAction) -> None:
    f = sub.add_parser("feed", help="posts ranked by how far they beat their creator's median")
    f.add_argument("--text", default="")
    f.add_argument("--platform", action="append", default=[])
    f.add_argument("--min-ratio", type=float, default=0.0)
    f.add_argument("--tier", default="")
    f.add_argument("--lens", default="")
    f.add_argument("--list", dest="list_name", default="")
    f.add_argument("--creator", default="")
    f.add_argument("--since-days", type=float, default=0.0)
    f.add_argument("--sort", default="outlier")
    f.add_argument("--limit", type=int, default=20)
    w = sub.add_parser("watch")
    w.add_argument("action", choices=("add", "remove", "show"))
    w.add_argument("list_name", nargs="?", default="")
    w.add_argument("platform", nargs="?", default="")
    w.add_argument("handle", nargs="?", default="")
    b = sub.add_parser("board")
    b.add_argument("action", choices=("create", "list", "show", "save", "hooks"))
    b.add_argument("name", nargs="?", default="")
    b.add_argument("url", nargs="?", default="")
    b.add_argument("--section", default="")
    b.add_argument("--note", default="")
    sub.add_parser("mcp", help="serve the MCP tools on stdio")


def _print(data: object) -> int:
    print(json.dumps(data, ensure_ascii=False, indent=1))
    return 0


def _feed(args: argparse.Namespace) -> int:
    query = feed.Query(text=args.text, platforms=tuple(args.platform), min_ratio=args.min_ratio, tier=args.tier, lens=args.lens,
                       list_name=args.list_name, creator=args.creator, since_days=args.since_days, sort=args.sort, limit=args.limit)
    return _print(feed.search(args.root, query))


def _watch(args: argparse.Namespace) -> int:
    if args.action == "show":
        return _print(watchlist.load(args.root))
    action = watchlist.add if args.action == "add" else watchlist.remove
    return _print(action(args.root, args.list_name, args.platform, args.handle))


def _board(args: argparse.Namespace) -> int:
    root, name = args.root, args.name
    actions = {"create": lambda: boards.create(root, name), "list": lambda: boards.list_boards(root),
               "show": lambda: boards.show(root, name, args.section),
               "save": lambda: boards.save(root, name, args.url, args.section, args.note),
               "hooks": lambda: boards.hook_bank(root, name, args.section)}
    return _print(actions[args.action]())


def dispatch(args: argparse.Namespace) -> int:
    if args.cmd == "mcp":
        return mcp_server.serve(args.root)
    return {"feed": _feed, "watch": _watch, "board": _board}[args.cmd](args)
