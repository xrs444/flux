// Hermes-T Kanban `ops` board feed for the weekly vulnix CVE scan. Called by
// the "Feed Hermes-T kanban" step in the nix repo's .github/workflows/vulnix.yml
// with findings built by .github/scripts/vulnix-cards.jq (one per package).
//
// - One card per package: idempotency key `vulnix:<pname>`, title
//   `vulnix: <pname>`. A re-scan returns the existing card (its body is not
//   rewritten; the run URL in it points at the scan that first raised it).
// - Cards land in `triage`, like every other machine-created ops card.
// - When the scan covered every host (`complete`), triage cards for packages
//   no longer reported are archived. Dismissing a false positive means adding it
//   to .github/vulnix-whitelist.toml, otherwise next week's scan re-creates it.
// - Only names, versions, scores, CVE ids and hosts reach the card; no CVE
//   description text, since an LLM sweep reads these cards.
//
// Transport and the explicit kubectl flags are the same as
// alert-ingest__flow/kanban_card_upsert.ts; see the comments there.

const K8S_SERVER = "https://kubernetes.default.svc:443";
const K8S_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token";
const K8S_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt";

const TITLE_PREFIX = "vulnix: ";
const FEED_MARKER = "feed: vulnix";
const SAFE_TOKEN = /^[A-Za-z0-9._+-]{1,80}$/;

interface Finding {
  pname: string;
  max_score: number;
  versions: string[];
  hosts: string[];
  cves: string[];
}

async function hermesKanban(args: string[]): Promise<string> {
  const token = (await Bun.file(K8S_TOKEN_PATH).text()).trim();
  const proc = Bun.spawn(
    [
      "kubectl",
      "--server", K8S_SERVER,
      "--token", token,
      "--certificate-authority", K8S_CA_PATH,
      "-n", "hermes-t",
      "exec", "deploy/hermes-t", "--",
      "/opt/hermes/.venv/bin/hermes", "kanban", "--board", "ops",
      ...args,
    ],
    { stdout: "pipe", stderr: "pipe" }
  );
  const [stdout, stderr] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
  ]);
  const code = await proc.exited;
  if (code !== 0) {
    throw new Error(`hermes kanban ${args[0]} failed (exit ${code}): ${stderr}`);
  }
  return stdout;
}

const clean = (values: string[]) => values.filter((v) => SAFE_TOKEN.test(v));

function cardBody(f: Finding, runUrl: string): string {
  const cves = clean(f.cves);
  const shown = cves.slice(0, 15).join(", ");
  const more = cves.length > 15 ? ` (+${cves.length - 15} more)` : "";
  return [
    "source: github",
    FEED_MARKER,
    `max CVSS: ${Number(f.max_score)}`,
    `versions: ${clean(f.versions).join(", ")}`,
    `hosts: ${clean(f.hosts).join(", ")}`,
    `CVEs: ${shown}${more}`,
    `scan: ${runUrl}`,
    "",
    "vulnix matches on name and version, so check whether nixpkgs already patched",
    "these. False positives go in nix/.github/vulnix-whitelist.toml.",
  ].join("\n");
}

export async function main(
  findings: Finding[],
  run_url: string,
  complete: boolean = false,
  dry_run: boolean = false
) {
  if (!run_url.startsWith("https://github.com/xrs444/")) {
    throw new Error("unexpected run_url");
  }
  const wanted = findings.filter((f) => SAFE_TOKEN.test(f.pname));

  if (dry_run) {
    return {
      dry_run: true,
      would_upsert: wanted.map((f) => ({
        title: TITLE_PREFIX + f.pname,
        body: cardBody(f, run_url),
      })),
    };
  }

  for (const f of wanted) {
    await hermesKanban([
      "create", TITLE_PREFIX + f.pname,
      "--body", cardBody(f, run_url),
      "--triage",
      "--idempotency-key", `vulnix:${f.pname}`,
      "--created-by", "vulnix",
      "--json",
    ]);
  }

  const archived: string[] = [];
  if (complete) {
    const live = new Set(wanted.map((f) => TITLE_PREFIX + f.pname));
    const cards: { id: string; title: string; body?: string }[] = JSON.parse(
      await hermesKanban(["list", "--status", "triage", "--json"])
    );
    for (const card of cards) {
      if (!card.title.startsWith(TITLE_PREFIX) || !card.body?.includes(FEED_MARKER)) continue;
      if (live.has(card.title)) continue;
      await hermesKanban(["comment", card.id, `No longer reported by scan ${run_url}`]);
      await hermesKanban(["archive", card.id]);
      archived.push(card.title);
    }
  }

  return { upserted: wanted.length, archived };
}
