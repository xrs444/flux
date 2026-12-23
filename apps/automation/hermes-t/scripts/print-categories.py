#!/opt/hermes/.venv/bin/python3
"""Approve or reject new 3D print categories proposed by the Printventory sorter.

  print-categories.py            notify: print only proposals not yet announced (cron, --no-agent)
  print-categories.py list       all open proposals
  print-categories.py yes NAME   create the category and file the models into it
  print-categories.py no NAME    reject; the models stay in _Unsorted
  print-categories.py rename NAME NEW
"""
import json, os, re, sys
from pathlib import Path

STATE = Path(os.environ.get("PRINT_SORTER_STATE", "/opt/print-sorter"))


def read(name, default):
    try:
        return json.loads((STATE / name).read_text())
    except (OSError, ValueError):
        return default


def write(name, value):
    tmp = STATE / (name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1))
    os.replace(tmp, STATE / name)


def safe(text):
    """Folder names come from downloaded files: keep them short and plain."""
    return re.sub(r"[^\w &()+.,/-]", "", text)[:60]


def describe(name, folders):
    more = f" (+{len(folders) - 3} more)" if len(folders) > 3 else ""
    return f"- {safe(name)}: {', '.join(safe(f) for f in folders[:3])}{more}"


def main(argv):
    proposals = read("proposals.json", {})
    command = argv[0] if argv else "notify"
    if command == "notify":
        seen = read("announced.json", [])
        new = [n for n in proposals if n not in seen]
        if new:
            print("New 3D print categories proposed. In Hermes-t say yes, no or rename:")
            print("\n".join(describe(n, proposals[n]) for n in new))
            write("announced.json", seen + new)
    elif command == "list":
        print("\n".join(describe(n, f) for n, f in proposals.items()) or "No open proposals.")
    elif command in ("yes", "no", "rename") and len(argv) == (3 if command == "rename" else 2):
        name = argv[1]
        if name not in proposals:
            sys.exit(f"No open proposal named {name!r}. Run: print-categories.py list")
        decisions = read("decisions.json", {})
        decisions[name] = argv[2] if command == "rename" else command
        write("decisions.json", decisions)
        print(f"Recorded {command} for {name}. The sorter applies it within a minute.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
