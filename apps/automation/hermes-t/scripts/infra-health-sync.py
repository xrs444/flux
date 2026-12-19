#!/opt/hermes/.venv/bin/python3
"""infra-health-sync — deterministic ops-board cards for the homeprod:*:state rollups.

Replaces the LLM-driven `infra-health-rollup` cron, which asked the model to
build idempotency keys itself and produced ~420 duplicate cards (titles like
`host: state=2` with no subject) and never closed any of them.

Every run (--no-agent cron, every 15 min):
  1. Query mcp-prometheus for `homeprod:<metric>:state < 2` per metric
     (encoding: 2 = GOOD, 1 = CAUTION, 0 = WARNING/down — see
     prometheusrule-status-state.yaml; the old cron queried `>= 1` and so
     carded every HEALTHY series).
  2. For each firing series, `kanban create --triage --idempotency-key
     infra-health:<metric>:<k=v,...>` (idempotent: an existing non-archived
     card is returned, not duplicated). Title names the subject.
  3. Archive every open card carrying an `infra-health-key:` body marker whose
     key is no longer firing.

Fail closed: if ANY metric query fails, nothing is archived this run.
Only cards whose body carries the `infra-health-key:` marker are touched.
`--dry-run` prints the plan and changes nothing.
"""
import json
import subprocess
import sys
import urllib.request

MCP_PROM = "http://mcp-prometheus.mcp-tools.svc.cluster.local:8080/mcp"
METRICS = ["host", "talos_node", "net", "endpoint", "storage", "infra", "app"]
HERMES = "/opt/hermes/.venv/bin/hermes"
MARKER = "infra-health-key: "
DRY = "--dry-run" in sys.argv


def mcp_query(query: str) -> list[dict]:
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def post(payload, sid=None):
        hh = dict(h)
        if sid:
            hh["Mcp-Session-Id"] = sid
        req = urllib.request.Request(MCP_PROM, json.dumps(payload).encode(), hh)
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.headers.get("Mcp-Session-Id"), r.read().decode()

    sid, _ = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "infra-health-sync", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    _, raw = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "execute_query", "arguments": {"query": query}}}, sid)
    res = json.loads(raw.split("data: ", 1)[1])["result"]
    if res.get("isError"):
        raise RuntimeError(res["content"][0]["text"])
    return json.loads(res["content"][0]["text"])["result"]


def kanban(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([HERMES, "kanban", "--board", "ops", *args],
                          capture_output=True, text=True, timeout=30)


def main() -> int:
    firing: dict[str, tuple[str, str, str]] = {}  # key -> (title, body, value)
    for m in METRICS:
        try:
            series = mcp_query(f"homeprod:{m}:state < 2")
        except Exception as exc:  # noqa: BLE001
            print(f"FAILED querying {m}: {exc} — not archiving anything", file=sys.stderr)
            return 1
        for s in series:
            labels = {k: v for k, v in s["metric"].items() if k != "__name__"}
            parts = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
            key = f"infra-health:{m}:{parts}"
            subject = labels.get("instance") or labels.get("name") or parts or "(no labels)"
            val = s["value"][1]
            firing[key] = (
                f"infra-health: {m} state={val} on {subject}",
                f"source: cron\n{MARKER}{key}\nhomeprod:{m}:state = {val} ({parts})",
                val,
            )

    listed = []
    for status in ("triage", "blocked"):
        r = kanban("list", "--status", status, "--json")
        if r.returncode != 0:
            print(f"FAILED to list {status}: {r.stderr}", file=sys.stderr)
            return 1
        listed += json.loads(r.stdout or "[]")

    open_keys: dict[str, list[str]] = {}
    for t in listed:
        for line in (t.get("body") or "").splitlines():
            if line.startswith(MARKER):
                open_keys.setdefault(line[len(MARKER):].strip(), []).append(t["id"])

    created = archived = 0
    for key, (title, body, _) in firing.items():
        if key in open_keys:
            continue
        print(f"CREATE {key} :: {title}")
        if not DRY:
            r = kanban("create", title, "--body", body, "--triage",
                       "--idempotency-key", key, "--created-by", "infra-health-sync", "--json")
            if r.returncode != 0:
                print(f"create failed for {key}: {r.stderr}", file=sys.stderr)
                continue
        created += 1

    for key, ids in open_keys.items():
        if key in firing:
            continue
        for tid in ids:
            print(f"ARCHIVE {tid} ({key} cleared)")
            if not DRY:
                kanban("comment", tid, "Condition cleared in Prometheus (infra-health-sync)")
                if kanban("archive", tid).returncode != 0:
                    print(f"archive failed for {tid}", file=sys.stderr)
                    continue
            archived += 1

    print(f"{'DRY RUN: ' if DRY else ''}firing={len(firing)} created={created} archived={archived}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
