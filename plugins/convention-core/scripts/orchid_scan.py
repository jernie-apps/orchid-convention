#!/usr/bin/env python3
"""Change set, deterministic sweep and seal for the scan gate. Python 3.9+ stdlib only.

The gate (orchid_gate.py) and the scanner agent both call this one module, so
they cannot disagree about which files are in the scan or what its hash is.

Usage (run from anywhere inside the repository):
  orchid_scan.py [--session ID] list      changed files the installed packs cover
  orchid_scan.py [--session ID] hash      16-hex content hash of that change set
  orchid_scan.py [--session ID] rules     per changed file, the rules the scanner must judge
  orchid_scan.py [--session ID] before FILE
                                          the file as it was at the session baseline
  orchid_scan.py [--session ID] sweep [--all]
                                          every regex rule over the change set, plus
                                          full-repo rules over every tracked file
  orchid_scan.py [--session ID] begin     mark a scan of the current hash as in progress;
                                          seal accepts only findings for that hash
  orchid_scan.py [--session ID] seal --findings FILE
                                          merge the scanner's findings with the sweep,
                                          derive the verdict, and seal the current hash
  orchid_scan.py [--session ID] status    JSON: hash, files, seal, baseline

The change set is every file that differs from the session baseline's commit
(committed, staged, unstaged or untracked), minus files that were already dirty
at session start and have not changed since, narrowed to paths some installed
pack covers. Without a baseline, HEAD is the base and the result says so.

With a '## legacy' block in .orchid/conventions/<stack>.md, a violation that was
already there at the session baseline is standing, also after its line moved.
The sweep works that out itself. For a judged finding the scanner says so with
"old": true, and seal refuses it on a line that the change added.
Non-overridable rules ignore the setting.

The scanner never chooses the verdict. seal derives it: any violation (from
the scanner or the sweep) gives 'violations'; otherwise any standing finding
gives 'standing'; otherwise 'clean'. Exit 0 on success, 1 on a usage or
validation error, 2 when the repository cannot be read.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orchid_common as oc  # noqa: E402
import validate_rules as vr  # noqa: E402

BUCKETS = ("violation", "standing", "advisory", "unknown-pattern", "inconsistent")
IN_PROGRESS_SECONDS = 20 * 60


class ScanError(Exception):
    pass


def git(root: str, *args, check=True) -> str:
    proc = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True, timeout=30)
    if check and proc.returncode != 0:
        raise ScanError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def head(root: str) -> str:
    out = subprocess.run(["git", "-C", root, "rev-parse", "--verify", "-q", "HEAD"],
                         capture_output=True, text=True, timeout=10)
    return out.stdout.strip() if out.returncode == 0 else ""


def blob(root: str, rel: str, keep: bool = False) -> str:
    """The file's git object id. keep stores the object, so the content can be read back later."""
    return git(root, "hash-object", *(["-w"] if keep else []), "--", rel).strip()


def dirty_paths(root: str, base: str):
    names = set()
    if base:
        names.update(x for x in git(root, "diff", "--no-renames", "--name-only", "-z", base).split("\0") if x)
    else:
        names.update(x for x in git(root, "ls-files", "-z").split("\0") if x)
    names.update(x for x in git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0") if x)
    return sorted(names)


class Repo:
    def __init__(self, cwd: str, session: str = ""):
        self.root = oc.repo_root(os.path.realpath(cwd))
        if not self.root:
            raise ScanError("not inside a git repository")
        self.state = oc.State(self.root)
        self.packs, self.problems = oc.discover_packs()
        self.session = session or self._latest_session()
        self.baseline = self._read_baseline()
        self._before = {}

    def _latest_session(self) -> str:
        if not self.state.available:
            return ""
        files = sorted((self.state.dir / "baselines").glob("*.json"), key=lambda p: p.stat().st_mtime)
        return files[-1].stem if files else ""

    def _read_baseline(self):
        if not self.state.available or not self.session:
            return None
        try:
            return json.loads((self.state.dir / "baselines" / f"{_safe(self.session)}.json").read_text())
        except (OSError, ValueError):
            return None

    def record_baseline(self) -> dict:
        base = head(self.root)
        dirty = {}
        for rel in dirty_paths(self.root, base):
            if os.path.isfile(os.path.join(self.root, rel)):
                # A link can point outside the repository; what is there is not ours to store.
                link = os.path.islink(os.path.join(self.root, rel))
                dirty[rel] = blob(self.root, rel, keep=bool(self.covered(rel)) and not link)
            else:
                dirty[rel] = ""
        data = {"head": base, "dirty": dirty, "time": int(time.time())}
        if self.state.available:
            d = self.state.dir / "baselines"
            d.mkdir(exist_ok=True)
            (d / f"{_safe(self.session)}.json").write_text(json.dumps(data))
            old = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime)[:-32]
            for p in old:
                p.unlink()
        return data

    def covered(self, rel: str) -> list:
        return [p for p in self.packs if p.covers(rel)]

    def changed(self):
        """Return (entries, warnings); entries are (rel, blob) sorted by path."""
        warnings = []
        if self.baseline is None:
            warnings.append("no session baseline (the SessionStart hook did not run for this session); "
                            "the change set is measured against HEAD, so changes already committed this "
                            "session are not included")
        dirty = self.dirty()
        entries = []
        for rel in dirty_paths(self.root, self.base()):
            full = os.path.join(self.root, rel)
            if not os.path.isfile(full) or not self.covered(rel):
                continue
            b = blob(self.root, rel)
            if dirty.get(rel) == b:
                continue
            entries.append((rel, b))
        return entries, warnings

    def digest(self, entries) -> str:
        """Hash of everything the verdict depends on: the files, and the repo's own settings when it has any."""
        h = hashlib.sha256()
        for rel, b in entries:
            h.update(f"{rel}\0{b}\n".encode())
        for stack in sorted({p.stack for rel, _ in entries for p in self.covered(rel)}):
            overrides, legacy = oc.repo_overrides(self.root, stack), oc.repo_legacy(self.root, stack)
            if overrides or legacy:
                h.update(json.dumps([stack, sorted(overrides), bool(legacy)]).encode())
            if legacy:
                gone = [rel for rel in self.touched() if not os.path.isfile(os.path.join(self.root, rel))]
                h.update(json.dumps([self.base(), self.dirty(), gone], sort_keys=True).encode())
        return h.hexdigest()[:16]

    def rules(self, pack):
        out = []
        for path in sorted((pack.dir / "rules").glob("*.md")):
            try:
                fm, _ = vr.read_frontmatter(path)
            except (vr.YamlError, OSError, UnicodeDecodeError) as e:
                raise ScanError(f"{path}: {e}")
            if fm.get("state") in ("proposed", "removed"):
                continue
            fm["_path"] = str(path)
            out.append(fm)
        return out

    def base(self) -> str:
        return head(self.root) if self.baseline is None else self.baseline.get("head", "")

    def dirty(self) -> dict:
        """Files that already differed from the base at session start: path to object id, '' when deleted."""
        return {} if self.baseline is None else self.baseline.get("dirty", {})

    def touched(self) -> list:
        """Files that differ from the base, and files that were there at session start only and are gone."""
        gone = {rel for rel, b in self.dirty().items() if b and not os.path.isfile(os.path.join(self.root, rel))}
        return sorted(gone.union(dirty_paths(self.root, self.base())))

    def legacy(self, rel: str, rule: dict) -> bool:
        """Whether old violations of this rule in this file are standing, not blocking."""
        return rule["overridable"] and any(oc.repo_legacy(self.root, p.stack) for p in self.covered(rel)
                                           if p.stack == rule["stack"])

    def base_text(self, rel: str) -> str:
        """The file at the session baseline, or '' when it was not there."""
        if rel not in self._before:
            base = self.base()
            spec = self.dirty().get(rel, f"{base}:{rel}" if base else "")
            self._before[rel] = _text(subprocess.run(["git", "-C", self.root, "cat-file", "blob", spec],
                                                     capture_output=True, timeout=30).stdout) if spec else ""
        return self._before[rel]

    def lines(self, rel: str) -> list:
        """The file's lines now."""
        text = _text(Path(self.root, rel).read_bytes())
        return (text[:-1] if text.endswith("\n") else text).split("\n") if text else []

    def added_lines(self, rel: str):
        """Line numbers this change set added to a file, or None when all of it is new.

        Compares the text itself. 'git diff' shows no lines for a file it takes
        for binary, which would read as nothing added.
        """
        if not self.base_text(rel):
            return None
        old, new = self.base_text(rel).split("\n"), self.lines(rel)
        start = 0
        while start < min(len(old), len(new)) and old[start] == new[start]:
            start += 1
        out = set(range(start + 1, len(new) + 1))
        for m in difflib.SequenceMatcher(None, old[start:], new[start:], autojunk=False).get_matching_blocks():
            out.difference_update(range(start + m.b + 1, start + m.b + m.size + 1))
        return out

    def old_hits(self, rules) -> Counter:
        """How often each line of code broke each rule at the baseline, in the files changed since."""
        out = Counter()
        for rel in self.touched():
            if os.path.isfile(os.path.join(self.root, rel)) and self.dirty().get(rel) == blob(self.root, rel):
                continue  # still has its old violations, so they can't have moved elsewhere
            here = [r for r in self.applicable(rel) if r["id"] in rules]
            text = self.base_text(rel) if here else ""
            lines = text.split("\n")
            shown = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            for rule in here if text else []:
                out.update((rule["id"], lines[n - 1].strip()) for n in vr.regex_hits(rule["detect"], shown))
        return out

    def mark_legacy(self, findings):
        """Turn sweep violations that were there at the baseline into standing findings.

        Compares broken lines, not changed lines: a line that was fine in its old
        file, or under a comment that has since gone, is a new violation. Lines
        that stayed in place are matched first, so a copy is the new one.
        """
        by_id = {r["id"]: r for p in self.packs for r in self.rules(p)}
        open_ = [f for f in findings if f["bucket"] == "violation" and self.legacy(f["file"], by_id[f["rule"]])]
        if not open_:
            return
        old = self.old_hits({f["rule"] for f in open_})
        added = {rel: self.added_lines(rel) for rel in {f["file"] for f in open_}}
        text = {rel: self.lines(rel) for rel in added}

        def moved(f):
            return added[f["file"]] is None or f["line"] in added[f["file"]]

        for f in sorted(open_, key=moved):
            key = (f["rule"], text[f["file"]][f["line"] - 1].strip())
            if old[key] > 0:
                old[key] -= 1
                f["bucket"] = "standing"

    def applicable(self, rel: str):
        out = []
        for pack in self.covered(rel):
            overrides = oc.repo_overrides(self.root, pack.stack)
            for rule in self.rules(pack):
                det = rule["detect"]
                if not oc.glob_match(det["file_glob"], rel):
                    continue
                if det.get("exclude_glob") and oc.glob_match(det["exclude_glob"], rel):
                    continue
                if rule["overridable"] and rule["id"] in overrides:
                    continue
                out.append(rule)
        return out

    def sweep(self, entries, everything: bool = False):
        changed = {rel for rel, _ in entries}
        tracked = [x for x in git(self.root, "ls-files", "-z").split("\0") if x]
        pool = sorted(set(tracked) | changed)
        findings = []
        for rel in pool:
            if not self.covered(rel) or not os.path.isfile(os.path.join(self.root, rel)):
                continue
            in_change = rel in changed
            for rule in self.applicable(rel):
                det = rule["detect"]
                if det["method"] != "regex":
                    continue
                if not in_change and not everything and rule["scope"] != "full-repo":
                    continue
                text = Path(self.root, rel).read_text(encoding="utf-8", errors="replace")
                try:
                    hits = vr.regex_hits(det, text)
                except RuntimeError as e:
                    raise ScanError(f"{rule['id']}: pattern could not be evaluated: {e}")
                for line in sorted(hits):
                    if rule["state"] != "active" or rule["severity"] != "block":
                        bucket = "advisory"
                    elif in_change:
                        bucket = "violation"
                    else:
                        bucket = "standing"
                    findings.append({"rule": rule["id"], "file": rel, "line": line, "bucket": bucket,
                                     "source": "sweep"})
        self.mark_legacy(findings)
        return findings

    def begin(self, digest: str):
        def fn(data):
            data[self.session] = {"hash": digest, "t": int(time.time())}
            oc._prune(data)
        return fn

    def check_begun(self, digest: str) -> None:
        """Refuse findings that were made for other code or other settings than the ones being sealed."""
        begun = self.state.update("begun.json", lambda d: d.get(self.session))
        if not begun:
            raise ScanError("run begin first, then judge the files, then seal")
        if begun.get("hash") != digest:
            raise ScanError(f"the files or the settings changed since begin ({begun.get('hash')}, now {digest}); "
                            "scan again from begin")

    def seal_path(self, digest: str) -> Path:
        return self.state.dir / "seals" / f"{digest}.json"

    def read_seal(self, digest: str):
        if not self.state.available:
            return None
        try:
            return json.loads(self.seal_path(digest).read_text())
        except (OSError, ValueError):
            return None


def _text(data: bytes) -> str:
    """The file's text, with bytes that are not UTF-8 kept apart, so that different lines never compare equal."""
    return data.decode("utf-8", errors="surrogateescape").replace("\r\n", "\n").replace("\r", "\n")


def _safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)[:120] or "no-session"


def validate_findings(repo, data, entries) -> list:
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ScanError('findings file must be {"findings": [...]}')
    changed = {rel for rel, _ in entries}
    known = changed | {x for x in git(repo.root, "ls-files", "-z").split("\0") if x} | set(repo.touched())
    out = []
    for i, f in enumerate(data["findings"]):
        where = f"findings[{i}]"
        if not isinstance(f, dict):
            raise ScanError(f"{where}: must be an object")
        if f.get("bucket") not in BUCKETS:
            raise ScanError(f"{where}: bucket must be one of {list(BUCKETS)}")
        if f["bucket"] in ("violation", "standing", "advisory"):
            if not isinstance(f.get("rule"), str) or not vr.ID_RE.match(f["rule"]):
                raise ScanError(f"{where}: a {f['bucket']} finding needs a rule id")
        if not isinstance(f.get("file"), str) or not f["file"]:
            raise ScanError(f"{where}: needs a repo-relative file")
        if f["bucket"] == "violation" and f["file"] not in changed:
            raise ScanError(f"{where}: {f['file']} is not in this change set; report it as standing")
        if f["bucket"] == "standing" and f["file"] in changed:
            raise ScanError(f"{where}: {f['file']} is in this change set; report a violation, with \"old\": true "
                            "when it was already broken before this change")
        if f["bucket"] == "standing" and f["file"] not in known:
            raise ScanError(f"{where}: {f['file']} is not a file in this repository; use the plain path from its root")
        if f["file"] in known and "line" in f and os.path.isfile(os.path.join(repo.root, f["file"])):
            last = len(repo.lines(f["file"]))
            if type(f["line"]) is not int or not 1 <= f["line"] <= last:
                raise ScanError(f"{where}: line must be a number from 1 to {last}, the length of {f['file']}")
        if not isinstance(f.get("evidence", ""), str):
            raise ScanError(f"{where}: evidence must be a string")
        out.append(dict(f, source="scanner"))
    return out


def mark_scanner_legacy(repo, findings) -> None:
    """Turn judged violations that the scanner calls old into standing ones, where the repo allows it.

    An unchanged line is not enough: moving a type can make an untouched line
    that uses it wrong. So the scanner has to say it, and a line that this
    change added is new whatever the scanner says.
    """
    for f in findings:
        if f["bucket"] != "violation" or f.get("old") is not True or "line" not in f:
            continue
        rule = next((r for r in repo.applicable(f["file"]) if r["id"] == f["rule"]), None)
        if rule and repo.legacy(f["file"], rule):
            added = repo.added_lines(f["file"])
            if added is not None and f["line"] not in added:
                f["bucket"] = "standing"


def verdict_of(findings) -> str:
    buckets = {f["bucket"] for f in findings}
    if "violation" in buckets:
        return "violations"
    if "standing" in buckets:
        return "standing"
    return "clean"


def main(argv) -> int:
    args = list(argv)
    session = ""
    if args[:1] == ["--session"] and len(args) > 1:
        session = args[1]
        args = args[2:]
    if not args:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 1
    cmd = args.pop(0)
    try:
        repo = Repo(os.getcwd(), session)
        if cmd == "baseline":
            data = repo.record_baseline()
            print(json.dumps({"session": repo.session, "head": data["head"], "dirty": len(data["dirty"])}))
            return 0
        entries, warnings = repo.changed()
        for w in warnings + repo.problems:
            print(f"warning: {w}", file=sys.stderr)
        digest = repo.digest(entries)
        if cmd == "list":
            for rel, _ in entries:
                print(rel)
        elif cmd == "hash":
            print(digest)
        elif cmd == "rules":
            plan = {rel: [{"id": r["id"], "method": r["detect"]["method"], "severity": r["severity"],
                           "state": r["state"], "overridable": r["overridable"], "file": r["_path"]}
                          for r in repo.applicable(rel) if not (r["detect"]["method"] == "regex")]
                    for rel, _ in entries}
            print(json.dumps({"hash": digest, "files": plan}, indent=2))
        elif cmd == "before":
            if not args:
                raise ScanError("before needs a FILE")
            sys.stdout.buffer.write(repo.base_text(args[0]).encode("utf-8", "surrogateescape"))
        elif cmd == "sweep":
            print(json.dumps({"hash": digest, "findings": repo.sweep(entries, "--all" in args)}, indent=2))
        elif cmd == "begin":
            repo.state.update("scanning.json", lambda d: d.update(hash=digest, time=int(time.time())))
            repo.state.update("begun.json", repo.begin(digest))
            print(digest)
        elif cmd == "seal":
            if args[:1] != ["--findings"] or len(args) < 2:
                raise ScanError("seal needs --findings FILE")
            if not repo.state.available:
                raise ScanError("no state directory; cannot seal")
            repo.check_begun(digest)
            scanner = validate_findings(repo, json.loads(Path(args[1]).read_text(encoding="utf-8")), entries)
            mark_scanner_legacy(repo, scanner)
            findings = scanner + repo.sweep(entries)
            verdict = verdict_of(findings)
            seal = {"hash": digest, "verdict": verdict, "time": int(time.time()), "session": repo.session,
                    "files": [rel for rel, _ in entries], "findings": findings}
            repo.seal_path(digest).parent.mkdir(exist_ok=True)
            repo.seal_path(digest).write_text(json.dumps(seal, indent=2))
            repo.state.update("scanning.json", lambda d: d.clear())
            repo.state.update("begun.json", lambda d: d.pop(repo.session, None))
            print(json.dumps({"hash": digest, "verdict": verdict,
                              "counts": {b: sum(1 for f in findings if f["bucket"] == b) for b in BUCKETS}}))
        elif cmd == "status":
            print(json.dumps({"hash": digest, "files": [r for r, _ in entries], "seal": repo.read_seal(digest),
                              "baseline": repo.baseline is not None, "session": repo.session}, indent=2))
        else:
            raise ScanError(f"unknown command '{cmd}'")
    except ScanError as e:
        print(f"orchid_scan: {e}", file=sys.stderr)
        return 2 if "git" in str(e) else 1
    except (OSError, ValueError) as e:
        print(f"orchid_scan: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
