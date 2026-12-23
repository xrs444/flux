#!/usr/bin/env python3
"""Sort 3D print files from a Syncthing inbox into the Printventory library.

Design: HomeProd docs/3dprint-autosort-plan.md. Stdlib only. Downloads are untrusted input:
archives are unpacked with path, size and count limits and nothing is ever executed.
"""
import hashlib, json, os, re, shutil, sys, tempfile, time, zipfile
from pathlib import Path

PRINT = {".stl", ".3mf", ".obj", ".amf", ".gcode"}
CAD = {".step", ".stp", ".f3d", ".scad", ".fcstd", ".sldprt", ".ipt", ".skp", ".123dx", ".dxf"}
MAX_BYTES, MAX_FILES = 4 * 1024**3, 5000
SIDECAR = ".source-url"

# First match wins. Only categories from ORGANIZATION.md; anything else goes to _Unsorted.
RULES = [
    (r"gridfinity.*(baseplate|base plate)", "Gridfinity/Baseplates"),
    (r"gridfinity.*(holder|rack)", "Gridfinity/Tool Holders"),
    (r"gridfinity.*\bbins?\b", "Gridfinity/Bins"),
    (r"gridfinity", "Gridfinity"),
    (r"open ?grid|underware", "OpenGrid"),
    (r"key ?cap", "Keycaps"),
    (r"harbor ?freight", "Storage & Organization/Harbor Freight"),
    (r"\bdin\b|din ?rail", "Mounts & Brackets/DIN Rail"),
    (r"open ?rack|\b10 ?inch rack|\brack mount", "Mounts & Brackets/Rack & OpenRack"),
    (r"\bvesa|wall ?mount", "Mounts & Brackets/VESA & Wall"),
    (r"raspberry|\brpi\b|\bpi ?[345]\b", "Electronics/SBC & Pi"),
    (r"\brj ?45\b|keystone|ethernet|patch panel", "Electronics/Networking"),
    (r"enclosure", "Electronics/Enclosures"),
    (r"\blego\b", "Toys & Games/Lego"),
    (r"\bnerf\b", "Toys & Games/Nerf"),
    (r"stream ?deck|pro ?streamer", "Pro Streamer"),
    (r"dust (extract|collect)|shop ?vac", "Tools & Workshop/Dust Extraction"),
]
# Leading words too common to group on: "wall mount x" and "wall mount y" are unrelated.
GENERIC = {"gridfinity", "opengrid", "wall", "mount", "cable", "din", "rail", "desk", "the", "a",
           "for", "holder", "box", "case", "stand", "clip", "lego", "keycap", "harbor", "freight"}


def words(name):
    return [w for w in re.split(r"[^0-9a-z]+", name.lower()) if w]


def clean(name):
    """A download name as a folder name: undo '+' spaces and ' (1)' copy markers."""
    name = re.sub(r"\s*\(\d+\)$", "", name.replace("+", " "))
    name = re.sub(r"[\x00-\x1f/\\:]", "", name).strip(" .")
    return name[:120] or "unnamed"


def group_key(name):
    w = words(clean(name))
    if len(w) < 3 or w[0] in GENERIC or w[1] in GENERIC:
        return None
    return (w[0], w[1])


def classify(text):
    text = " ".join(words(text))
    return next((cat for pat, cat in RULES if re.search(pat, text)), "_Unsorted")


def title_3mf(path):
    try:
        with zipfile.ZipFile(path) as z, z.open("3D/3dmodel.model") as f:
            head = f.read(65536).decode("utf-8", "replace")
        m = re.search(r'<metadata name="Title">([^<]{1,200})</metadata>', head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def sha1(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha1").hexdigest()


def junk(rel):
    parts = Path(rel).parts
    return any(p == "__MACOSX" or p.startswith(".") and p != ".." for p in parts) or parts[-1] == "Thumbs.db"


def extract(archive, dest, depth=0, budget=None):
    """Unpack into dest. Raises ValueError on anything suspicious."""
    budget = budget if budget is not None else [MAX_BYTES, MAX_FILES]
    root = os.path.realpath(dest)
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            if info.is_dir() or junk(info.filename):
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("symlink in archive")
            out = os.path.realpath(os.path.join(root, info.filename))
            if not out.startswith(root + os.sep):
                raise ValueError("path escapes archive")
            budget[1] -= 1
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(info) as src, open(out, "wb") as dst:
                while chunk := src.read(1 << 20):
                    budget[0] -= len(chunk)
                    if budget[0] < 0 or budget[1] < 0:
                        raise ValueError("archive too large")
                    dst.write(chunk)
            if depth == 0 and out.lower().endswith(".zip"):
                extract(out, out[:-4], 1, budget)
                os.remove(out)


class Sorter:
    def __init__(self, inbox, library):
        self.inbox, self.library = Path(inbox), Path(library)
        self.state = self.library / ".sorter"
        self.hashes = {}  # sha1 -> path relative to library
        self.cache = {}  # (path, size, mtime) -> sha1, so the library is read only once

    def log(self, **entry):
        entry["time"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.state.mkdir(exist_ok=True)
        with open(self.state / "moves.jsonl", "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(json.dumps(entry, ensure_ascii=False), flush=True)

    def index(self):
        self.hashes = {}
        for top in ("Prints", "CAD"):
            for p in (self.library / top).rglob("*"):
                if p.is_file() and not p.name.startswith("."):
                    st = p.stat()
                    key = (str(p), st.st_size, st.st_mtime_ns)
                    if key not in self.cache:
                        self.cache[key] = sha1(p)
                    self.hashes[self.cache[key]] = str(p.relative_to(self.library))

    def existing_group(self, key):
        """A folder this sorter created earlier for the same leading words."""
        journal = self.state / "moves.jsonl"
        if not key or not journal.exists():
            return None
        for line in journal.read_text().splitlines():
            folder = json.loads(line).get("folder")
            if folder and group_key(Path(folder).name) == key and (self.library / "Prints" / folder).is_dir():
                return folder

    def place(self, src, top, rel, origin):
        digest = sha1(src)
        have = self.hashes.get(digest)
        if have and (self.library / have).is_file() and sha1(self.library / have) == digest:
            self.log(action="duplicate", file=origin, existing=have)
            return
        dest = self.library / top / rel
        n = 2
        while dest.exists():
            dest = (self.library / top / rel).with_name(f"{Path(rel).stem} ({n}){Path(rel).suffix}")
            n += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name("." + dest.name + ".part")
        shutil.copyfile(src, part)
        if sha1(part) != digest:
            part.unlink()
            raise OSError(f"copy verification failed: {origin}")
        os.rename(part, dest)
        self.hashes[digest] = str(dest.relative_to(self.library))
        self.log(action="filed", file=origin, to=self.hashes[digest])

    def file_item(self, name, files, origin, url):
        """files: [(path, relative name)] belonging to one model."""
        printable = [f for f in files if f[0].suffix.lower() in PRINT]
        cad = [f for f in files if f[0].suffix.lower() in CAD]
        other = [f for f in files if f not in printable and f not in cad]
        if not printable and not cad:
            raise ValueError("no print or CAD files inside")  # never delete such an input
        titles = " ".join(title_3mf(p) for p, _ in printable if p.suffix.lower() == ".3mf")
        folder = self.existing_group(group_key(name))
        if not folder:
            category = classify(" ".join([name, titles] + [r for _, r in files[:20]]))
            folder = f"{category}/{clean(name)}"
        # Extras (PDFs, pictures) only travel with something printable or editable.
        for p, rel in printable + (other if printable else []):
            self.place(p, "Prints", Path(folder) / rel, f"{origin}:{rel}")
        for p, rel in cad + ([] if printable else other):
            base = Path(folder) if printable else Path("_Unsorted") / clean(name)
            self.place(p, "CAD", base / rel, f"{origin}:{rel}")
        self.log(action="item", file=origin, folder=folder if printable else None, source=url)

    def ready(self, path, settle):
        if path.name.startswith(".") or path.name.startswith("~") or path.name.endswith((SIDECAR, ".tmp")):
            return False
        return path.is_file() and not path.is_symlink() and time.time() - path.stat().st_mtime >= settle

    def late_sidecars(self, age=600):
        """A source URL can sync after its file was filed: record it, then drop the sidecar."""
        for side in self.inbox.glob("*" + SIDECAR):
            if not side.with_name(side.name[: -len(SIDECAR)]).exists() and time.time() - side.stat().st_mtime >= age:
                self.log(action="source", file=side.name[: -len(SIDECAR)],
                         source=side.read_text(errors="replace")[:500].strip())
                side.unlink()

    def run_once(self, settle=20):
        self.late_sidecars()
        items = [p for p in sorted(self.inbox.iterdir()) if self.ready(p, settle)]
        items = [p for p in items if p.suffix.lower() in PRINT | CAD | {".zip"}]
        if not items:
            return
        self.index()
        groups = {}
        for p in items:
            key = None if p.suffix.lower() == ".zip" else group_key(p.stem)
            groups.setdefault(key or p.name, []).append(p)
        for members in groups.values():
            try:
                self.process(members)
            except (ValueError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
                failed = self.inbox / "_Failed"
                failed.mkdir(exist_ok=True)
                for p in members:
                    if p.exists():
                        os.rename(p, failed / p.name)
                    self.log(action="rejected", file=p.name, reason=str(e))

    def process(self, members):
        urls = []
        for p in members:
            side = p.with_name(p.name + SIDECAR)
            if side.is_file():
                urls.append(side.read_text(errors="replace")[:500].strip())
        if members[0].suffix.lower() == ".zip":
            with tempfile.TemporaryDirectory() as tmp:
                extract(members[0], tmp)
                files = [(p, str(p.relative_to(tmp))) for p in sorted(Path(tmp).rglob("*")) if p.is_file()]
                name = re.sub(r"[-_ ]?(model|print)_files$", "", members[0].stem)
                tops = {Path(rel).parts[0] for _, rel in files}
                if len(tops) == 1 and all(len(Path(rel).parts) > 1 for _, rel in files):
                    files = [(p, str(Path(*Path(rel).parts[1:]))) for p, rel in files]  # no x/x/
                self.file_item(name, files, members[0].name, urls[:1])
        else:
            stems = [clean(p.stem) for p in members]
            name = stems[0]
            if len(members) > 1:
                name = os.path.commonprefix(stems).rstrip(" -_+.") or stems[0]
            self.file_item(name, [(p, p.name) for p in members], name, urls[:1])
        # Only reached when every file was filed or proven to be a duplicate.
        for p in members:
            p.with_name(p.name + SIDECAR).unlink(missing_ok=True)
            p.unlink()


def main():
    sorter = Sorter(os.environ.get("INBOX", "/inbox"), os.environ.get("LIBRARY", "/library"))
    while True:
        try:
            sorter.run_once()
        except Exception as e:  # keep running; the file stays in the inbox for the next pass
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        time.sleep(int(os.environ.get("INTERVAL", "30")))


if __name__ == "__main__":
    main()
