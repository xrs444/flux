#!/opt/hermes/.venv/bin/python3
"""prune-request-dumps — delete failed-request dumps older than 7 days.

Hermes writes a sessions/request_dump_*.json for each failed model request and
never removes them; hermes-t-data filled up partly this way (2026-12). Runs as
a daily `hermes cron --no-agent` job on hermes-t, -k and -s (same file on all
three; copy to /opt/data/scripts/, it is not deployed by Flux).
"""

import pathlib
import time

MAX_AGE = 7 * 86400


def main() -> int:
    cutoff = time.time() - MAX_AGE
    removed = 0
    for dump in pathlib.Path("/opt/data/sessions").glob("request_dump_*.json"):
        if dump.stat().st_mtime < cutoff:
            dump.unlink(missing_ok=True)
            removed += 1
    print(f"Removed {removed} request dump(s) older than 7 days.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
