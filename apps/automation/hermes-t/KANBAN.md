# Hermes-T Kanban — HomeProd workflow hub

hermes-agent ships a full Kanban subsystem, enabled here via `config-managed.yaml`
(`toolsets: [kanban]`, merged onto the PVC config by the `seed-config` initContainer —
see `deployment-hermes-t.yaml`). This doc records the conventions the rest of the
pipeline (Windmill, the triage cron job, OpenWolf hooks) assumes.

- UI: <https://hermes-t.xrs444.net/kanban>
- API: `/api/plugins/kanban/*` behind the Kanidm OIDC dashboard gate
- CLI: `kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes kanban <cmd>`
  — **always the full `/opt/hermes/.venv/bin/hermes` path, never bare `hermes`.**
  `kubectl exec` (no shell) resolves PATH to `/opt/hermes/bin/hermes` first, a
  "docker exec privilege-drop shim" that switches to the `hermes` user, whose
  home dir (`/opt/data`) gets clamped to mode 700 (no group bits) sometime
  after pod boot — breaking the shim's own `.env` read. Reproducible, not
  fully diagnosed. Verified live 2026-09-16 — this exact bug failed every
  card in the first live security-backlog migration run.
- Statuses: `triage → todo → scheduled → ready → running → blocked → review → done → archived`
- **Safety property the pipeline leans on**: the dispatcher only claims a card
  when it is BOTH `status: ready` AND has an `assignee` set
  (`WHERE status = 'ready' AND assignee IS NOT NULL`, `kanban_db.py`) — `ready`
  alone is not sufficient. `hermes kanban create` without `--triage` lands
  directly in `ready` (verified live 2026-09-16, correcting an earlier wrong
  assumption in this doc that it landed in `todo`) — that's fine and inert as
  long as nothing sets an assignee, which nothing in this pipeline does.
  `--triage` parks a card in `triage` instead.
- **`triage` is NOT inert by default — `kanban.auto_decompose` must be
  `false` (bug-975, 2026-09-16).** hermes-agent's own `kanban.auto_decompose`
  defaults to **`true`**: a gateway dispatcher tick (interval 60s, up to
  `auto_decompose_per_tick: 3` per tick) that automatically flesh-outs,
  **assigns**, and **promotes to `ready`** any triage card, with zero human
  gate. hermes-agent's own source (`gateway/kanban_watchers.py`) has a
  comment acknowledging this exact failure mode: *"auto-decompose created
  and launched destructive tasks while the user [...]"*. Confirmed live: a
  migrated security-backlog card manually dragged into `triage` had its body
  auto-rewritten into a destructive action plan (`sudo loginctl
  terminate-user root` on a live host + a git push meant to trigger a
  fleet-wide CI/CD deploy) and a real worker was spawned within one
  dispatcher tick — killed within minutes; see `.wolf/buglog.json` bug-975.
  All three instances now set `kanban.auto_decompose: false` in
  `config-managed.yaml`. **`--triage` alone never provided the "inert"
  guarantee this doc previously claimed — disabling auto_decompose is what
  actually makes it true.** If you ever need auto-decompose's fan-out
  behavior for a deliberately-supervised workflow, re-enable it narrowly
  and watch the board closely; do not flip it back on globally.
- **`auto_decompose:false` closes ONE path, not the only one — the dashboard
  itself is a second, ungated path (bug-975 follow-up, 2026-09-19).**
  Dropping a card into the triage lane in the browser calls
  `POST /tasks/{id}/specify` directly from the frontend, independent of
  `auto_decompose` entirely — there's no server config that gates it, it's
  a hardcoded UX choice. Confirmed live: `auto_decompose:false` correctly
  stopped the background dispatcher tick (no second
  `kanban auto-decompose [...]` log line ever appeared), but a card
  manually dragged into triage still got auto-rewritten and auto-promoted
  a few minutes later via this separate path. Whether it also sets an
  assignee is an LLM judgment call each time — observed both ways across
  two cards — so "it usually doesn't assign" is not a safety boundary.
  **Given at least two independent paths can hand a card an assignee
  without a human choosing one, don't chase every path to `ready`+assigned
  — assume one will eventually succeed, and make sure nothing dangerous
  happens when it does.** See the `kanban-safe` profile below.
- **`kanban.default_assignee: kanban-safe` — the actual containment (bug-975
  follow-up, 2026-09-19).** `gateway/kanban_watchers.py`'s dispatcher reads
  this same config key to sweep up and dispatch any *existing* unassigned
  `ready` card, not just future ones — so before setting it, park anything
  currently `ready`+unassigned (`hermes kanban block <id> "..."`) or it gets
  swept immediately. `kanban-safe` is a dedicated profile (PVC-only state,
  see the bootstrap script below) whose `agent.disabled_toolsets` strips
  every dangerous built-in toolset (`terminal`, `code_execution`,
  `computer_use`, `delegation`, `cronjob`, `browser`, …), leaving only
  `kanban`, `memory`, and the three read-only observability MCPs
  (`mcp-loki`/`mcp-prometheus`/`mcp-kubernetes`). Verified against the
  *exact* function the dispatcher calls to build a worker's `--toolsets`
  pin (`hermes_cli.tools_config._get_platform_tools`) — **not** the
  `hermes tools list` display command, which does not reflect real
  restrictions and will show everything as enabled regardless. Two dead
  ends hit first: the top-level `toolsets:` key (used above for `kanban`)
  is purely *additive* — it adds a toolset on top of an always-on default
  set, confirmed live it restricts nothing — and `tools.allowed/denied` is
  already known dead (hermes-k's ConfigMap, verified 2026-07-21).
  `agent.disabled_toolsets` is the only key that actually works; it runs
  last and overrides everything else. Now that a card assigned this way
  can't do damage, an unblocked card auto-routes to `kanban-safe` and gets
  a (probably not very useful, since it can't touch infrastructure)
  read-only pass — real fixes still go through Claude Code, per the
  handoff section below.

## Boards

| Slug | Purpose | Bootstrapped by |
| --- | --- | --- |
| `ops` | Alerts, CI failures, incidents. Fast-moving, machine-created. | `bootstrap-boards.sh` |
| `projects` | User-entered work, upgrades, migrated security backlog. Held until actioned. | `bootstrap-boards.sh` |

Boards (and profiles) live on the PVC only, not in git — `bootstrap-boards.sh` is the
recovery path if the PVC is ever lost. Periodically run `hermes kanban boards export`
as part of the existing backup story.

**Board name resolution has no fuzzy/case-insensitive matching and fails by silently
creating a duplicate (bug-1005, 2026-09-22).** Asked to target "the HomeProd Projects
board" (display name of the real `projects` board), the model guessed a kebab-cased
slug and ran `hermes kanban boards create` instead of finding the existing board —
producing a duplicate (`homeprod-projects`, display name "Homeprod Projects") whose
cards then had to be reconciled by hand. Root cause, confirmed against hermes-agent's
own docs: the `kanban_create` agent tool has **no `board` parameter at all** and there
is **no `kanban_boards_list` (or any board-discovery) agent tool** — a model asked to
target a board by name has no way to resolve the real slug except shelling out via the
`terminal`/`code_execution` toolset (both enabled on the `default` profile, confirmed
live via `hermes tools list`) and guessing. `hermes kanban boards create` always
succeeds even when a matching board already exists under a different slug — no
case-insensitive match, no refuse-and-ask. hermes-agent is a prebuilt image here (no
`flux/apps/automation/hermes-t/custom-image/` — confirmed no vendored source), so this
isn't fixable in this repo's build, only mitigated by instruction: `/opt/data/
MEMORY.md` (the same always-active-memory pin mechanism already used for the CalDAV
collection-URL note below) now tells the model to always run `hermes kanban boards
list` (full `/opt/hermes/.venv/bin/hermes` path, via terminal) and resolve to the
exact existing **slug** before any board-create or board-targeted command — never a
typed/remembered display name. That pin is PVC-only and unversioned like the boards
themselves; re-add it from this note if the PVC is ever lost (see `/opt/data/
MEMORY.md`'s live content for the exact wording).

Separately investigated during the same incident: whether the CLI's "current board"
state (`~/.hermes/kanban/current`, selected via `hermes kanban boards switch <slug>`)
persists reliably across separate `kubectl exec` invocations, since one apparent
revert was observed live. Could not reproduce — repeated switch → list → new exec →
list cycles via the full hermes path all showed the switched board correctly. Left
unexplained rather than assigned a cause; worth another look only if it recurs.

## Card conventions

**`ops` cards** (alert/incident pipeline — see `flux/windmill-workspace/f/sre/alert-ingest__flow/`):

- Idempotency key (as of 2026-09-24, bug-1031): `alert:<alertname>:<k=v,k=v,...>`,
  derived from Alertmanager's `groupLabels` — the exact set named in `group_by`
  below, sorted, `instance` dropped when `job == "kube-state-metrics"` (that label
  is the KSM exporter's own pod IP there, not the alert's subject, and changes on
  every KSM restart). One card per distinct alert **group**, not per
  alertname+instance — the old key collapsed unrelated alerts sharing no
  `instance` label onto one card (9 distinct `TargetDown` jobs → one
  `TargetDown — unknown`) and re-split KSM alerts on every pod restart. See
  `kanban_card_upsert.ts`'s header comment for the full derivation.
- Created with `--triage` — always lands in `triage`, never dispatchable on arrival.
- `status: resolved` from Alertmanager **archives** the matching card (not
  `complete` — `kanban_db.complete_task()` only accepts a task already in
  `running/ready/blocked/review`; `triage` isn't in that set, so `hermes kanban
  complete` on an alert card fails every time with "unknown id or terminal
  state". This was the actual pipeline bug from 2026-09-16 (when the pipeline
  went live) to 2026-09-24 (found via a manual board triage pass, 63 cards stuck
  with zero ever closed) — invisible because the module runs with
  `continue_on_error: true`, so the parent flow job reported `success: true` on
  every run regardless. `archive_task()` has no source-status guard, so it works
  from `triage`; it also frees the idempotency key so the next firing of the same
  alert group gets a fresh lookup instead of silently matching a dead card. See
  bug-1031 in `.wolf/buglog.json`.)
- Note: Alertmanager's `group_by: [alertname, namespace, job, instance]`
  (`repeat_interval: 4h`) is what `groupLabels` reflects. If grouping is ever
  widened or narrowed again, the key derivation in `kanban_card_upsert.ts` must
  change with it.
- `Watchdog` and `InfoInhibitor` are never carded (they're dead-man's-switch /
  grouping-helper alerts, not faults) — filtered in `kanban_card_upsert.ts`
  before the create call.
- Since 2026-11-25 the same cron also archives `source: flux` cards (titles
  `Flux <Kind>/<name> — <reason>`) once a live `resources_get` through
  `mcp-kubernetes` shows that Flux resource Ready=True; the Flux path never
  sends a resolve, so these piled up. Lookup errors leave the card untouched.
  Script changes must be re-installed with `kubectl cp` (see below).
- A belt-and-suspenders `ops-board-reconcile` `--no-agent` cron (hourly) archives
  any `triage` card whose alert has stopped firing in Alertmanager, independent
  of whether a `resolved` webhook ever arrived — added because Alertmanager
  losing its in-memory state (a pod restart) means it never sends one, which is
  exactly what happened 2026-09-21 and orphaned everything fired before it. See
  "Scheduled pulls" below.

- **Infra-health cards (`infra-health-sync`, replaces the `infra-health-rollup`
  agent cron, 2026-12-18).** `--no-agent` cron every 15 min
  (`scripts/infra-health-sync.py`, installed to `/opt/data/scripts/` with `kubectl cp`).
  Queries mcp-prometheus for `homeprod:<metric>:state < 2` — encoding is
  **2 = GOOD, 1 = CAUTION, 0 = WARNING/down** (`prometheusrule-status-state.yaml`).
  The old agent cron queried `>= 1`, i.e. it carded every *healthy* series, and let
  the LLM build the idempotency key, producing ~420 duplicate cards that were
  never closed. The script creates one `--triage` card per series with key
  `infra-health:<metric>:<k=v,...>` (body marker `infra-health-key: <key>`) and
  archives any marked card whose series is back to 2. Fails closed: if any metric
  query fails, nothing is archived. `--dry-run` prints the plan.

**`projects` cards**:

- Created in `ready`, unassigned (not `triage` — no triage/enrichment sweep
  runs against this board).
- **This is NOT inert (bug-1006, 2026-09-22) — this doc's earlier claim that "the
  dispatcher requires an assignee too, and nothing sets one" is stale and wrong.**
  `kanban.default_assignee: kanban-safe` (set since bug-975's 2026-09-19 follow-up,
  see "Assignee" below) is board-agnostic: `gateway/kanban_watchers.py`'s dispatcher
  sweeps up *any* `ready`+unassigned card on *any* board, including `projects`, and
  dispatches it to `kanban-safe` within one tick (~60s). Confirmed live: 10 `projects`
  cards created the plain documented way (`hermes kanban create`, no `--assignee`) had
  8 swept to `running` before this was noticed. Confirmed via `hermes config get
  kanban` that the config schema is flat — `default_assignee` has no per-board
  override, so scoping the sweep to exclude `projects` isn't possible today. There is
  currently **no way to create a `projects` card that lands `ready`+unassigned and
  stays that way** — pick one:
  - `--triage` instead of the default (parks in `triage`, no sweep reads that status
    for `projects`-board cards — but see the `auto_decompose`/dashboard-drag warnings
    above if you ever touch it after creation), or
  - block immediately after creating: `hermes kanban block <id> --kind needs_input`
    (the workaround used live for today's 10 cards — safe since `kanban-safe` can't
    touch infrastructure, but still an unintended dispatch worth avoiding at the
    source).
- Moved to `scheduled` when parked on a future date, per `hermes kanban schedule`.

**All cards** — tag the source in the first line of the body:

```text
source: alertmanager | github | claude-code | user | cron
```

Used for provenance and to filter in the dashboard; not machine-enforced.

**`--board <slug>` is a top-level `kanban` flag and must come BEFORE the
subcommand** (`hermes kanban --board ops comment <id> ...`), not after it.
Every command below was fixed to this order 2026-09-24 (bug-1031) — the
previous form (`hermes kanban comment <id> --board ops`) fails outright with
`unrecognized arguments: --board ops`.

**`hermes kanban comment` takes the comment body as a positional arg, not
`-m`** (fixed in this doc 2026-09-28) — `comment <task_id> "<text>"`, not
`comment <task_id> -m "<text>"`. The latter fails with `unrecognized
arguments: -m`. Every `-m`-form command in this doc (the sweep install and
the Claude Code handoff completion command) was corrected.

## Triage / enrichment sweep (read-only)

A `hermes cron` job sweeps `ops` board `triage` cards every 10 minutes. It's a
normal agent-mode cron job (not `--no-agent`), using only the four kanban
agent tools confirmed safe for this — `kanban_list`, `kanban_show`,
`kanban_comment`, `kanban_complete` — plus the read-only observability MCPs
already wired into hermes-t's config (`mcp-loki`, `mcp-prometheus`,
`mcp-kubernetes`, all `--read-only`/RBAC get-list-watch). It must never touch
`mcpjungle`'s read-write upstreams.

**Scoped down from the original plan, twice now:**

1. There is no `kanban_promote` (or any status-transition) agent tool —
   `promote`, like `notify-subscribe`, is CLI-only. A cron job's agent turn
   can't shell out to the CLI without a `terminal`/`code_exec` toolset that
   isn't confirmed enabled for cron profiles, so this sweep does **not** move
   cards `triage → todo`.
2. **`kanban_complete` cannot act on a `triage` card either** (bug-1031,
   2026-09-24) — `complete_task()`'s status guard only accepts
   `running/ready/blocked/review`, and there is no `kanban_archive` agent
   tool. The sweep's prompt originally told it to call `kanban_complete` on
   self-resolving/transient cards; that call was failing every time,
   silently, for the same reason the alert-ingest resolve path was (see
   "Card conventions" above). **As of 2026-09-24 the sweep is
   enrichment-comment only — it never attempts to close a card.** Closing
   happens via the alert-ingest resolve path (archives on `resolved`), the
   `ops-board-reconcile` cron (archives orphans hourly), or a human/Claude
   Code session acting on the sweep's own `claude` prompt block.

So: every triage card gets an enrichment comment (logs/metrics/blast-radius
correlated via the read-only MCPs, and whether it looks self-resolving) and,
if a fix looks needed, a `Claude Code` prompt block (see below). A bare
`triage` card = not yet swept; a `triage` card with a comment = enriched and
waiting on you (or on one of the two closing mechanisms above).

Installed live 2026-09-24 (job id `980ea8699475`):

```sh
kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes cron create \
  --name ops-triage-sweep \
  "*/10 * * * *" \
  "Sweep the ops board's triage column. For each triage card: read it \
(kanban_show), then use mcp-loki/mcp-prometheus/mcp-kubernetes (read-only \
only — never mcpjungle's write-capable upstreams) to correlate logs, \
metrics, and recent cluster events for the affected host/namespace/service. \
Post an enrichment comment (kanban_comment) covering: what fired, \
correlated evidence, blast radius, and whether this looks self-resolving or \
already resolved. Do NOT attempt to change status, complete, or close any \
card — kanban_complete cannot act on a triage card (the underlying status \
guard only allows running/ready/blocked/review), and there is no archive \
tool available to you. Closing triage cards is handled by the alert-ingest \
resolve path and the ops-board-reconcile cron, not this sweep. If a \
code/config fix looks needed, append a \`\`\`claude fenced block to your \
comment with a ready-to-run prompt (card id, symptom, evidence already \
gathered, affected files/hosts, and an on-completion command run from the \
Mac: kubectl -n hermes-t exec deploy/hermes-t -- \
/opt/hermes/.venv/bin/hermes kanban --board ops comment <id> \
'<summary>' && kubectl -n hermes-t exec deploy/hermes-t -- \
/opt/hermes/.venv/bin/hermes kanban --board ops archive <id>). Never use \
kanban_list's or kanban_show's output to justify creating new cards, \
blocking, or any mutation beyond kanban_comment. Keep tool output small: \
query one host/namespace/service at a time, use short time ranges (<=1h) \
and cap results (~50 lines/series). If a tool result is saved to a \
spillover file, read it exactly ONCE and work from what you read; never \
re-read the same file (a guardrail halts the run if you do)."
```

Live changes 2026-11-25 (bug-1116 follow-up, edited via `hermes cron edit`):
schedule `*/10` → `*/30` (each run re-prefills a ~56K-token context on
xcog1's llama-server and takes 20-45 min; `*/10` runs just skipped each
other), plus the "Keep tool output small" tail above (without it the agent
re-read a spilled tool-output file until hermes' loop guardrail aborted the
run). The create command above shows the original `*/10`; use `*/30`.

Further live edits to the sweep prompt, same day: pass `board: 'ops'` on every
`kanban_*` call (hermes' current board is `projects`, so the default sees the
wrong board and the sweep answers `[SILENT]`); one call per `tool_call`, never
batched; never call full-listing tools (`get_targets` = 445K chars); and Loki
tools need `datasourceUid '000000002'` (the Grafana datasource named Loki; the
agent had been passing the server name `mcp-loki`, which fails with "datasource
not found"). Cron platform also has `web`, `terminal`, `code_execution`,
`memory`, `browser` etc. disabled (`hermes tools disable --platform cron ...`).

Later the same day: the sweep prompt also requires an explicit `task_id` on
`kanban_show`/`kanban_comment` and tells the sweep to skip GitHub Actions cards
(`source: cron`, handled by `gh-actions-reconcile`) so its slow turns (~one
card per 5-40 min on xcog1) go to alertmanager/flux cards. `gh-actions-reconcile`
(`03ae9c8fcb90`) now runs `*/15` instead of hourly: it is LLM-free and failing
workflows (Secret Scanning, version-drift) otherwise accumulate dozens of
superseded cards between passes.

**2026-12-15, after the v1.0.3 upgrade (qwen4-35b-a3b):** the sweep's PVC-only prompt
(`hermes cron edit 980ea8699475 --prompt ...`, job state in `/opt/data/cron/jobs.json`)
gained a retry hint: on `unknown task` from `kanban_show`/`kanban_comment`, repeat with
`board: "ops"` and never conclude the card is missing. Cause: hermes-t's *current* board is
`projects` (`hermes kanban boards list`), and qwen4 omits `board` on roughly half its
comment calls (75 errors vs 53 successes in 5 h; ~7 per 3 h after the hint). The tools
accept `board`; nothing is wrong with the cards. The prompt before the hint is saved at
`/opt/data/cron/ops-triage-sweep.prompt.bak`. If the PVC is ever rebuilt, re-add the
sentence from this note: *If kanban_show or kanban_comment returns "unknown task", you
omitted the board: repeat the same call with board: "ops" (the default board is projects,
so ids from the ops board are unknown there); never conclude a card does not exist from
that error.*

**Hermes v1.0.x gotchas (2026-12-15).** (1) The image has no PyYAML, only `ruamel.yaml`;
the `seed-config` init containers use `ruamel` (bug: crash-loop on the first v1.0.3 roll).
(2) The gateway runs as uid 10000 with no capabilities, so anything a `kubectl exec`
(root) creates under `/opt/data` must be `chown`ed to 10000 or the gateway cannot open
it: that is why the `kanban-safe` profile was "not served" (`state.db ... PermissionError
/proc/self/fd/N`); `bootstrap-kanban-safe-profile.sh` now chowns it. (3) Commands that
go through gateway discovery (`hermes chat`, `cron run`, `webapp --status`) fail from an
exec'd root shell with `unsafe_control_path`; `kanban` and `cron list` are fine, and
scheduled runs are unaffected. (4) The dashboard is deprecated: the gateway now serves
the Webapp on the same port 9119 (`webapp:` in `config-managed.yaml`,
`HERMES_DASHBOARD=1` removed), with the same Kanidm OIDC. (5) Kanidm OIDC client
secrets must not contain `+`, `/` or `=`: hermes percent-encodes the secret for HTTP
Basic and Kanidm does not decode it, so the token call returns 401 (hermes-k's
base64 secret; rotate with `openssl rand -hex 32`). See `docs/hermes-webapp-migration.md`.

## Claude Code handoff (prompt-only)

Cards needing a code/config change carry a fenced, copy-pasteable block in
their enrichment comment:

````text
```claude
cd ~/Repositories/HomeProd && claude
```
Prompt:
Card ops/<task_id> — <title>
Symptom: …
Evidence: <loki/prom queries already run, with results>
Affected: <hosts, files, namespaces>
Scope: <what to change; what not to touch>
On completion (run from the Mac, not bare hermes) — archive, not complete;
see "Card conventions" above for why:
  kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes \
    kanban --board ops comment <task_id> "<summary>" && \
  kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes \
    kanban --board ops archive <task_id>
````

The card waits in `triage` until you act — nothing here starts a Claude Code
session automatically. You read the board at
<https://hermes-t.xrs444.net/kanban>, paste the prompt into a session
started in the repo, and the session posts its own comment + completion when
done (see "Feedback from Claude Code" below).

A Mac-side auto-launcher (a launchd agent on xlt1-t polling
`/api/plugins/kanban/board` and running `claude -p` for explicitly flagged
cards) fits here later without reworking anything — the card format is the
interface. The hermes-t pod itself is not a candidate: it has `node`/`npm`/
`git` but no `claude`, no repo checkout, no kubectl, and no Anthropic
credentials.

## Feedback from Claude Code

`.wolf/hooks/kanban-sync.js` (`SessionEnd`) and the `/card` skill close the
loop — see `.claude/skills/card.md` in this repo. A session started from a
card's prompt block runs `/card start <id>`, and on session end the hook
posts a wrap-up comment via `kubectl exec` — it deliberately never completes
or archives the card itself (a session that crashes or hits a context limit
shouldn't get its card marked done just because the session ended); only an
explicit `/card done` does that. `/card done` archives `ops`-board cards
(they live in `triage`, which `complete` can't act on — see Card conventions
above) and completes `projects`-board cards (created in `ready`, where
`complete` works normally). Neither path touches `.wolf/buglog.json` — that
file stays the post-fix forensic archive it always was, unrelated to board
state.

## Migrating the security backlog

`migrate-security-backlog.py` is a one-time script, not a Flux resource —
same category as `bootstrap-boards.sh`. It parses `.wolf/security-backlog.md`
(reusing the exact classification heuristic from
`.claude/skills/security-backlog-triage.md`: title contains
RESOLVED/DONE → skip, DEFERRED → open-but-lower-urgency, no suffix → open;
the "DONE (reference)" and "LOW / INFO / REPORT-ONLY" sections are excluded
entirely per their own headings) and creates one `projects` card per open
item, preserving the file's `C*`/`H*`/`M*`/`BUG-*`/`V*`/`F*`/`N*`/`T*` id
prefixes in the title and copying the item's full body verbatim.

**Dry-run by default** — verified against the live file (2026-09-15): 24
total items, 16 open. Review the dry-run output before applying; this
writes real, hard-to-cleanly-bulk-delete cards onto a board nobody has used
yet.

```sh
python3 flux/apps/automation/hermes-t/migrate-security-backlog.py            # dry run
python3 flux/apps/automation/hermes-t/migrate-security-backlog.py --apply    # create cards
```

Safe to re-run: every card carries `--idempotency-key security-backlog:<ID>`,
so a second run after a partial failure creates nothing twice. After
migrating, treat `security-backlog.md` as a historical document — the board
is the tracker going forward.

## Scheduled pulls

**All jobs below were documented but never actually installed until
2026-09-24 (bug-1031) — `hermes cron list` returned "No scheduled jobs" the
entire time, which is why every card on the board was bare with no
enrichment comment.** Now live: `ops-triage-sweep` (`980ea8699475`),
`gh-actions-watch` (`c2f05c4061d0`), `infra-health-rollup` (`8b53689bed00`),
`ops-board-reconcile` (`4db328b0dffa`), `gh-actions-reconcile` (added
2026-11-11, see below). `hermes cron list` reflects current state; job ids
here are a point-in-time reference, not load-bearing.

**GitHub Actions failures** (`flux/`'s workflows notify nobody today, unlike
`nix/`'s Apprise-wired ones — see `scripts/gh-actions-watch.py`).

**Replaced 2026-10-14 (agent-mode → deterministic `--no-agent`)**: the
original version paired `--monitor-script` with an English prompt asking
the agent to "create on the ops-board" with a stable idempotency key.
`kanban_create` has no `board` parameter — it relies on ambient
board-selection state that KANBAN.md already documented as occasionally
drifting — and the model free-texted a slightly different title each run
instead of a code-derived one. Over several weeks this produced 36
near-duplicate cards across 3 different title conventions, most of them
misrouted onto `projects` instead of `ops`, invisible because nothing
errored. It also hard-depended this watch on the xcog1 LLM backend, which
silently dropped ticks during its own outage (bug-991). The new version is
the same no-agent pattern as `ops-board-reconcile.py`: no LLM involved,
explicit `--board ops` on every call, and a stable code-derived
idempotency key/title — `kanban create`'s own `--idempotency-key` already
dedupes server-side, so the script just calls `create` for every currently
failing run on every tick; already-existing cards are a no-op.

One-time install onto the PVC (cron jobs and their scripts live there, same
as boards/profiles — not Flux-managed):

```sh
kubectl -n hermes-t cp flux/apps/automation/hermes-t/scripts/gh-actions-watch.py \
  hermes-t/$(kubectl -n hermes-t get pod -l app=hermes-t -o jsonpath='{.items[0].metadata.name}'):/opt/data/scripts/gh-actions-watch.py

kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes cron create \
  --name gh-actions-watch \
  --no-agent --script gh-actions-watch.py \
  "*/30 * * * *"
```

If either repo is private, unauthenticated GitHub API calls will 401 — set
`GITHUB_TOKEN` at the top of the script on the PVC (no per-job env var
option in `hermes cron create`). Unauthenticated calls are fine for public
repos at this poll interval (4 calls/30min, well under the 60/hr limit).

**Daily infra-health rollup**: uses the `homeprod:*:state` recording rules in
`flux/apps/observability/monitoring/prometheusrule-status-state.yaml`
(`homeprod:host:state`, `homeprod:talos_node:state`, `homeprod:net:state`,
`homeprod:endpoint:state`, `homeprod:storage:state`, `homeprod:infra:state`,
`homeprod:app:state`; 0=GOOD/1=CAUTION/2=WARNING) via the already-wired
`mcp-prometheus` read-only MCP. Agent-mode cron (not `--no-agent` — judging
"is this worth a card" needs the LLM), using the native `kanban_create`
tool directly (no kubectl-exec needed here, unlike the Windmill flows —
this runs as an agent turn inside hermes-t itself).

**`kanban_create`'s JSON schema requires `assignee`** (`required: ["title",
"assignee"]` in `KANBAN_CREATE_SCHEMA`, `tools/kanban_tools.py`) — unlike
the CLI, where `--assignee` is optional. This is harmless for a `triage`
card (assignee doesn't affect dispatch; only `status: ready` does), but the
prompt below must always pass one (`default`, the only profile that
exists) or every creation call fails validation.

```sh
kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes cron create \
  --name infra-health-rollup \
  "0 8 * * *" \
  "Query mcp-prometheus for homeprod:host:state, homeprod:talos_node:state, \
homeprod:net:state, homeprod:endpoint:state, homeprod:storage:state, \
homeprod:infra:state, homeprod:app:state. For each series with value >= 1 \
(CAUTION or WARNING), use kanban_create (title, assignee: 'default', \
triage: true, idempotency_key: infra-health:<metric>:<labels>, board: ops) \
to create or upsert a card summarizing which host/node/service and at what \
severity. If everything is 0 (GOOD), create nothing — do not post a daily \
all-clear card. Use ONLY the mcp-prometheus query tools and kanban_create, \
called directly. Never use execute_code or any code-execution tool: it is \
blocked in unattended sessions and aborts the run. Filter server-side: run \
one PromQL instant query per metric of the form <metric> >= 1 so only \
non-GOOD series come back; never list or fetch all series, and never \
request range data."
```

**Ops-board reconciler** (`ops-board-reconcile`, added 2026-09-24, bug-1031
follow-up): a `--no-agent` cron, hourly, at
`flux/apps/automation/hermes-t/scripts/ops-board-reconcile.py` — installed
onto the PVC the same way as `gh-actions-watch.sh` above (`kubectl cp` to
`/opt/data/scripts/`). It exists because the resolve path (archiving on a
`resolved` webhook) only works if Alertmanager actually sends one — and it
won't if Alertmanager loses its in-memory state (a pod restart, e.g. the one
on 2026-09-21T20:17Z that orphaned every card fired before it). The script
queries Alertmanager's `/api/v2/alerts/groups` directly (not via
mcp-prometheus — this is `--no-agent`, no agent tool access), rebuilds each
`triage` card's idempotency key from its title using the identical derivation
`kanban_card_upsert.ts` uses to create it, and archives any card whose key
matches no currently-active group.

Requires a `CiliumNetworkPolicy` egress rule from `hermes-t` to
`monitoring`/`alertmanager:9093` — added to
`ciliumnetworkpolicy-hermes-t.yaml` in the same change (`monitoring` isn't
itself T1-onboarded yet, so only hermes-t's own egress needed the allow).
**This cron will fail every run until that CNP change is deployed
(commit+push, Flux reconciles it)** — check `hermes cron runs
ops-board-reconcile` for a connection-refused/timeout error as the signal
it's not live yet.

**GitHub Actions reconciler** (`gh-actions-reconcile`, added 2026-11-11):
`gh-actions-watch.py` above has no equivalent closing mechanism of its own —
it only ever creates/upserts a card per workflow whose latest run on main failed, so every
failing run it has ever seen stays on the board forever. Confirmed live
2026-11-11: 25 of 27 CI cards on the `ops` board were stale this way, some
over a month old (manually archived that backlog the same day). This script
is the drift-catcher, same `--no-agent` pattern and hourly cadence as
`ops-board-reconcile.py`, at
`flux/apps/automation/hermes-t/scripts/gh-actions-reconcile.py` — installed
onto the PVC the same way (`kubectl cp` to `/opt/data/scripts/`). It
reconstructs `(repo, workflow, run_number)` from each `source: cron`
triage card's title (the exact format `gh-actions-watch.py` writes), and
archives the card if a newer run of that same workflow now exists —
regardless of whether that newer run succeeded (this specific failure is
resolved) or failed again (`gh-actions-watch.py` has already created, or
will create on its own next tick, a fresh card for it). Only touches
`source: cron` cards, never alert-sourced ones (`ops-board-reconcile.py`'s
territory).

**Grouping uses `workflow_id`, not the title's workflow name** (same-day
follow-up, 2026-11-11): the first version resolved a card's workflow purely
by matching the title's display name against `GET
/repos/{repo}/actions/workflows`. That works for a normally-named workflow
(Build and Deploy, version-drift) but not for GitHub's own Dependabot
Updates check, which emits a unique dynamic `name`/`display_title` per run
("uv in `<path>` for `<packages>` - Update #`<id>`") that never matches
itself across runs — confirmed live: 3 such cards survived the first
version untouched, weeks old, because no "latest run of that exact title"
could ever be found. `gh-actions-watch.py` now also writes `workflow_id:
<id>` (stable across runs, already present on every run object it fetches)
into the body; the reconciler reads that first and only falls back to the
by-name `/actions/workflows` lookup for cards created before this fix.

**`/actions/workflows/{id}/runs` is not reliably sorted by `run_number`**
(same-day follow-up, 2026-11-11): a single Dependabot Updates invocation
that touches multiple ecosystems produces several runs sharing an
identical `created_at` down to the second, and GitHub's own ordering for
that endpoint is by `created_at`/internal id, not `run_number` — confirmed
live, `per_page=1` returned run 36 ahead of the actually-newer run 37,
which left both cards alive (36 passed `run >= latest` too) instead of
archiving 36. Fixed by fetching `per_page=5` and taking `max(run_number)`
across the page rather than trusting index 0.

```sh
kubectl -n hermes-t cp flux/apps/automation/hermes-t/scripts/gh-actions-reconcile.py \
  hermes-t/$(kubectl -n hermes-t get pod -l app=hermes-t -o jsonpath='{.items[0].metadata.name}'):/opt/data/scripts/gh-actions-reconcile.py

kubectl -n hermes-t exec deploy/hermes-t -- /opt/hermes/.venv/bin/hermes cron create \
  --name gh-actions-reconcile \
  --no-agent --script gh-actions-reconcile.py \
  "15 * * * *"
```

Same `GITHUB_TOKEN` note as `gh-actions-watch.py` if either repo goes
private. Scheduled at minute 15 (not 0 or */30) to avoid ticking in lockstep
with `ops-board-reconcile` (`0 * * * *`) and `gh-actions-watch` (`*/30 * * * *`).

**Alert-ingest pipeline self-check** (`f/sre/alert-ingest-health`, added
2026-09-24, bug-1031 follow-up): a Windmill schedule, hourly, NOT a `hermes
cron` — lives in `flux/windmill-workspace/f/sre/`, deployed via `wmill sync
push` like the rest of that workspace. Exists for the same reason the bug
above went undetected for 8 days: `kanban_card_upsert`'s `continue_on_error:
true` means the parent flow job reports `success: true` even when that step
throws on every single run. There is no Prometheus metric to alert on this
(confirmed live — zero `windmill_*` series scraped; `up{job="windmill"}` only
covers worker liveness, not per-script outcomes), so this queries Windmill's
own job-history API directly for recent `kanban_card_upsert` failures on
either `f/sre/alert-ingest` or `f/sre/flux-alert-ingest`, and pings ntfy's
`alerts-warning` topic if it finds any. A last-resort watchdog for the thing
that watches everything else — nothing else watches it.

**Vulnix CVE feed** (`f/sre/vulnix-kanban`): the nix repo's weekly Vulnix CVE
Scan workflow posts packages with a CVE >= 9 to this Windmill script
(a Windmill webhook token scoped to `jobs:run:scripts:f/sre/vulnix-kanban`,
held in the nix repo's sops as `windmill_vulnix_token` and read by the runner
from `/run/secrets`; the token's owner must be a member of the Windmill
workspace, otherwise it gets a bare 401). One `ops` triage card per package
(`vulnix:<pname>`, `feed: vulnix` in the body); cards for packages a complete
scan no longer reports are archived. Dismiss false positives in
`nix/.github/vulnix-whitelist.toml`, or the next scan re-creates the card.

## Assignee

Deliberate, human-driven work (the triage sweep's comments, Claude Code sessions)
routes through the `default` profile, same as before. As of bug-975 (2026-09-19),
a second profile — `kanban-safe` — exists specifically as `kanban.default_assignee`:
the fallback anything auto-assigned via a path a human didn't choose lands on. See
the safety-property notes above for why, and `bootstrap-kanban-safe-profile.sh` (same
disaster-recovery category as `bootstrap-boards.sh` — profile state is PVC-only and
unversioned) to recreate it if the PVC is ever lost.
