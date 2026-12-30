"""Command line for the scheduled jobs (no web server needed):

  uv run outreach-cli night [--range auto|24h|week]   collect from LinkedIn, write emails, draft follow-ups
  uv run outreach-cli collect [--range ...] [--sites linkedin,x,reddit]   only reading the sites in Brave (also writes the emails)
  uv run outreach-cli import FILE     leads from a .csv (company, designation, email...) or a JSON list
  uv run outreach-cli export [FILE]   all leads as CSV (default data/leads.csv)
  uv run outreach-cli draft           write emails for new leads
  uv run outreach-cli followups       check replies, then draft follow-ups that are due
  uv run outreach-cli send            send approved emails (daily limit applies)
  uv run outreach-cli sync            copy leads, emails and the resume list to MongoDB Atlas
  uv run outreach-cli status          counts per view
"""

import argparse
import json
import sys
from pathlib import Path

from . import collector, db, mongo_sync, pipeline
from .config import settings


def read_leads(path: Path) -> list[dict]:
    if path.suffix.lower() == ".csv":
        return pipeline.leads_from_csv(path)
    return collector.leads_from_text(path.read_text())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="outreach-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("file", type=Path)
    imp.add_argument("--source", default=None, help="default: csv for .csv files, else linkedin")
    exp = sub.add_parser("export")
    exp.add_argument("file", type=Path, nargs="?")
    for name in ("collect", "night"):
        sp = sub.add_parser(name)
        sp.add_argument("--range", default="auto", choices=["auto", *collector.RANGES])
    sub.choices["night"].add_argument("--force", action="store_true", help="run even outside the night window")
    sub.choices["collect"].add_argument("--force", action="store_true",
                                        help="read even if the site was read within COLLECT_MIN_GAP_HOURS")
    sub.choices["collect"].add_argument("--sites", default="", help="comma-separated, default BROWSER_SITES: linkedin,x,reddit")
    for name in ("draft", "followups", "send", "sync", "status", "boards"):
        sub.add_parser(name)
    sub.choices["boards"].add_argument("--force", action="store_true",
                                       help="read even if the boards were read within COLLECT_MIN_GAP_HOURS")
    sub.add_parser("learning", help="learning log batch: read ChatGPT/Udemy if on, then write the entry").add_argument(
        "--slot", default="day", choices=["day", "night"])
    args = parser.parse_args(argv)

    db.init()
    if args.cmd == "import":
        leads = read_leads(args.file)
        source = args.source or ("csv" if args.file.suffix.lower() == ".csv" else "linkedin")
        result = pipeline.add_leads(leads, source)
        print(f"{len(leads)} posts: {len(result['added'])} added, {len(result['duplicates'])} duplicates, "
              f"{len(result['rejected'])} rejected")
    elif args.cmd == "collect":
        result = collector.collect(args.range, sites=[x.strip() for x in args.sites.split(",") if x.strip()] or None,
                                   force=args.force, gap_hours=settings.collect_manual_gap_hours)
    elif args.cmd == "night":
        result = collector.night(args.range, force=args.force)
    elif args.cmd == "export":
        result = {"csv": str(pipeline.export_csv(args.file))}
    elif args.cmd == "draft":
        result = pipeline.draft_all_new()
    elif args.cmd == "followups":
        result = pipeline.draft_followups()
    elif args.cmd == "sync":
        result = mongo_sync.sync()
    elif args.cmd == "boards":
        result = pipeline.collect_boards(force=args.force)
    elif args.cmd == "send":
        result = pipeline.send_approved()
    elif args.cmd == "learning":
        from . import learning
        result = learning.batch(args.slot)
    else:
        result = pipeline.state()["counts"]
    json.dump(result, sys.stdout, indent=2, default=str)
    print()


if __name__ == "__main__":
    main()
