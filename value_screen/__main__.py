"""Run a reproducible financial screen from local JSON."""

import argparse
import json
from pathlib import Path

from .inputs import timestamp
from .screen import run_screen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="normalized JSON input")
    parser.add_argument("--as-of", required=True, help="ISO 8601 cutoff with UTC offset")
    parser.add_argument("--min-peers", type=int, default=15)
    parser.add_argument("--max-quote-age", type=int, default=7, help="calendar days")
    parser.add_argument("--max-trailing-age", type=int, default=185, help="calendar days")
    parser.add_argument("--routes", type=Path, help="optional JSON weights and minimums")
    args = parser.parse_args()
    try:
        dataset = json.loads(args.snapshot.read_text(encoding="utf-8"))
        routes = json.loads(args.routes.read_text(encoding="utf-8")) if args.routes else None
        report = run_screen(
            dataset,
            timestamp(args.as_of),
            min_peers=args.min_peers,
            max_quote_age=args.max_quote_age,
            max_trailing_age=args.max_trailing_age,
            routes=routes,
        )
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"screen: {error}\n")


if __name__ == "__main__":
    main()
