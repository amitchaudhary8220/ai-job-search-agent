"""Command line for the scheduled jobs (no web server needed):

  uv run outreach-cli night [--range auto|24h|week]   collect from LinkedIn, write emails, draft follow-ups
  uv run outreach-cli collect [--range ...]      only the LinkedIn part (also writes the emails)
  uv run outreach-cli import FILE     leads from a JSON list (or any text with one JSON list in it)
  uv run outreach-cli draft           write emails for new leads
  uv run outreach-cli followups       check replies, then draft follow-ups that are due
  uv run outreach-cli send            send approved emails (daily limit applies)
  uv run outreach-cli status          counts per view
"""

import argparse
import json
import sys
from pathlib import Path

from . import collector, db, pipeline


def read_leads(path: Path) -> list[dict]:
    return collector.leads_from_text(path.read_text())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="outreach-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("file", type=Path)
    imp.add_argument("--source", default="linkedin")
    for name in ("collect", "night"):
        sp = sub.add_parser(name)
        sp.add_argument("--range", default="auto", choices=["auto", *collector.RANGES])
    for name in ("draft", "followups", "send", "status"):
        sub.add_parser(name)
    args = parser.parse_args(argv)

    db.init()
    if args.cmd == "import":
        leads = read_leads(args.file)
        result = pipeline.add_leads(leads, args.source)
        print(f"{len(leads)} posts: {len(result['added'])} added, {len(result['duplicates'])} duplicates, "
              f"{len(result['rejected'])} rejected")
    elif args.cmd == "collect":
        result = collector.collect(args.range)
    elif args.cmd == "night":
        result = {"collect": collector.collect(args.range), "followups": pipeline.draft_followups()}
    elif args.cmd == "draft":
        result = pipeline.draft_all_new()
    elif args.cmd == "followups":
        result = pipeline.draft_followups()
    elif args.cmd == "send":
        result = pipeline.send_approved()
    else:
        result = pipeline.state()["counts"]
    json.dump(result, sys.stdout, indent=2, default=str)
    print()


if __name__ == "__main__":
    main()
