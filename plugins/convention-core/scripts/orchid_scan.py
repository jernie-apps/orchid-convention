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
validation error, 2 when the repository cannot be read, 3 when begin or seal
cannot save to the state folder (see ORCHID_STATE_DIR).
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
KEEP_SECONDS = 30 * 24 * 3600  # Session files and baselines not used for this long are removed.


def valid_mark(mark, digest: str) -> bool:
    if not isinstance(mark, dict) or mark.get("hash") != digest:
        return False
    started = mark.get("time")
    return type(started) in (int, float) and 0 <= started <= time.time()


def in_progress(mark, digest: str) -> bool:
    return valid_mark(mark, digest) and time.time() - mark["time"] < IN_PROGRESS_SECONDS


def begin_scan(repo, digest):
    def begin(marks):
        key = f"{repo.session}:{digest}"
        # An expired mark stays put until the gate blocks on it.
        if not valid_mark(marks.get(key), digest):
            marks[key] = {"hash": digest, "session": repo.session, "time": int(time.time())}
            oc._prune(marks)
        return True
    need_state(repo.state, "cannot begin")
    if repo.state.update("scanning.json", begin) is not True:
        raise StateError(repo.state, "begin could not mark the scan")


class ScanError(Exception):
    pass


class StateError(ScanError):
    """begin or seal could not save what the gate reads."""

    def __init__(self, state, what):
        super().__init__(f"{what}: {state.dir or state.blocked} can't be written, so the gate can't see it. If a "
                         "sandbox keeps it read-only, set ORCHID_STATE_DIR to a folder it can write, for the hooks "
                         "and these commands")


def need_state(state, what):
    if not state.available:
        raise StateError(state, what) if state.blocked else ScanError(f"no state directory; {what}")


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
    """The git object id of the file as it is on disk. keep stores the object, so it can be read back later.

    A linked file or folder can lie outside the repository. What is there is
    not ours to store, and its id is marked so that it is never read back.
    """
    full = os.path.join(root, rel)
    if os.path.realpath(full) != full:
        return "link:" + git(root, "hash-object", "--no-filters", "--", rel).strip()
    return git(root, "hash-object", "--no-filters", *(["-w"] if keep else []), "--", rel).strip()


def blobs(root: str, rels, keep: bool = False) -> dict:
    """blob() for many files, in one git call for each kind."""
    plain, links, odd = [], [], []
    for rel in rels:
        full = os.path.join(root, rel)
        # --stdin-paths reads one name a line, and unquotes one that starts with a quote.
        (odd if "\n" in rel or rel.startswith('"') else links if os.path.realpath(full) != full else plain).append(rel)
    out = {rel: blob(root, rel, keep) for rel in odd}
    for group, write, mark in ((plain, keep, ""), (links, False, "link:")):
        if not group:
            continue
        proc = subprocess.run(["git", "-C", root, "hash-object", "--no-filters"] + (["-w"] if write else [])
                              + ["--stdin-paths"], input="".join(rel + "\n" for rel in group),
                              capture_output=True, text=True, timeout=60)
        ids = proc.stdout.split()
        if proc.returncode != 0 or len(ids) != len(group):
            raise ScanError(f"git hash-object: {proc.stderr.strip()}")
        out.update((rel, mark + i) for rel, i in zip(group, ids))
    return out


def names(root: str, *args) -> list:
    return [x for x in git(root, *args, "-z").split("\0") if x]


def still_there(root: str, paths) -> set:
    """Those of the paths that are still files of this repository, tracked or not.

    git calls a file deleted as soon as it stops tracking it, and the disk also
    finds files that are not there under that name: a.swift after its rename to
    A.swift, when the file system ignores capitals, and files inside a submodule.
    """
    listed = {}
    for name in names(root, "ls-files") + names(root, "ls-files", "--others", "--exclude-standard") if paths else []:
        listed.setdefault(name.casefold(), []).append(name)

    def ours(rel):
        full = os.path.join(root, rel)
        folders = rel.split("/")[:-1]
        return (os.path.isfile(full)
                and not any(os.path.lexists(os.path.join(root, *folders[:n + 1], ".git")) for n in range(len(folders)))
                and not any(name != rel and os.path.exists(os.path.join(root, name))
                            and os.path.samefile(os.path.join(root, name), full)
                            for name in listed.get(rel.casefold(), [])))

    return {rel for rel in paths if ours(rel)}


def dirty_paths(root: str, base: str) -> dict:
    """Files that differ from the base, sorted: path to whether the file is there now.

    A file that git calls deleted can still be there, when it is only no longer tracked.
    """
    if base:
        diff = names(root, "diff", "--no-renames", "--name-status", base)
        out = {rel: status != "D" for status, rel in zip(diff[::2], diff[1::2])}
        out.update(dict.fromkeys(still_there(root, [rel for rel in out if not out[rel]]), True))
    else:
        out = dict.fromkeys(names(root, "ls-files"), True)
    out.update(dict.fromkeys(names(root, "ls-files", "--others", "--exclude-standard"), True))
    return {rel: out[rel] and os.path.isfile(os.path.join(root, rel)) for rel in sorted(out)}


def baseline_path(state, session):
    return state.dir / "baselines" / f"{_safe(session)}.json"


def read_baseline(state, session):
    """The session's baseline in this checkout, or None when it is missing or not one."""
    if not state.available or not session:
        return None
    try:
        data = json.loads(baseline_path(state, session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = (isinstance(data, dict) and isinstance(data.get("head"), str) and isinstance(data.get("dirty"), dict)
          and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})?", data["head"])
          and all(isinstance(v, str) for v in data["dirty"].values()))
    return data if ok else None


_TOUCHED = set()


def touch(path):
    """Mark a file of an active session as used, at most once per hook run, so it isn't removed as old."""
    if path is not None and path not in _TOUCHED:
        _TOUCHED.add(path)
        try:
            os.utime(path)
        except OSError:
            pass


def remove_old(folder: Path):
    """Remove the files that no hook has used for KEEP_SECONDS, with the lock of each JSON file."""
    cutoff = time.time() - KEEP_SECONDS
    used = {}
    try:
        files = [p for p in folder.iterdir() if p.suffix in (".json", ".lock", ".tmp")]
    except OSError:
        return
    for p in files:
        try:
            used[p] = p.stat().st_mtime
        except OSError:
            pass
    for p in used:
        if used.get(p.with_suffix(".json") if p.suffix == ".lock" else p, used[p]) < cutoff:
            try:
                p.unlink()
            except OSError:
                pass


class Session:
    """The checkouts one session started in or wrote to, in a file of its own.

    The agent can change its cwd, so this is not kept in one of them, but in
    <shared state>/sessions/<sha256 of the id>.json, a folder only the user can
    read. Sessions never share a file or a lock. A session without an id has no
    file, and only the checkout it stops in is checked.
    """

    def __init__(self, session: str):
        self.path = None
        self.writable = False  # What an earlier hook wrote can still be read when it isn't.
        if not oc.has_id(session):
            return
        shared = oc.State("", shared=True)
        folder = (shared.dir or shared.blocked) / "sessions"
        try:
            if shared.available:
                oc.private_folder(folder)
                self.writable = os.access(folder, os.W_OK | os.X_OK)
            elif not oc.is_own_folder(folder):
                return
        except OSError:
            return
        self.path = folder / (hashlib.sha256(session.encode("utf-8", "surrogateescape")).hexdigest() + ".json")

    def read(self):
        """(data, readable). A file that is missing is empty; one that can't be read is lost."""
        if self.path is None:
            return {}, True
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, True
        except (OSError, ValueError):
            return {}, False
        if (not isinstance(data, dict) or not isinstance(data.get("roots", []), list)
                or not isinstance(data.get("notes", []), list)):
            return {}, False
        return data, not data.get("lost")

    def roots(self):
        """(roots, readable): readable is False when earlier roots may have been lost."""
        data, readable = self.read()
        return {r for r in data.get("roots", []) if isinstance(r, str) and os.path.isabs(r) and "\0" not in r}, readable

    def update(self, fn) -> bool:
        """Change the file under this session's own lock. False when it can't be saved."""
        if not self.writable:
            return False
        try:
            with oc.Locked(self.path.with_suffix(".lock")):
                new = not self.path.exists()
                data, readable = self.read()
                if not readable:
                    data["lost"] = True  # Said once by the gate, which then can't name what was lost.
                fn(data)
                data["t"] = int(time.time())
                oc.write_private(self.path, json.dumps(data, sort_keys=True))
                _TOUCHED.add(self.path)
        except OSError:
            return False
        if new:
            remove_old(self.path.parent)  # A lock goes with its session file, which every hook run keeps.
        return True

    def once(self, key: str):
        """True the first time this session says key, None when that can't be kept here."""
        seen = []

        def fn(data):
            notes = data.setdefault("notes", [])
            seen.append(key in notes)
            if key not in notes:
                notes.append(key)
        return (not seen[0]) if self.update(fn) else None

    def touch(self):
        if self.writable and self.path.exists():
            touch(self.path)


def say_once(session, key, states=()) -> bool:
    """Whether to say this now: once per session where a note can be kept anywhere, else every time."""
    for seen in [Session(session).once(key)] + [st.once(session, key, unknown=None) for st in states]:
        if seen is not None:
            return seen
    return True


def remember(session, states) -> list:
    """Before the first write in each checkout, take its baseline there, then remember it for this session.

    Each checkout takes its first baseline under a lock of its own, so a slow
    one never makes another wait, and of two writes at once only the first
    takes it. Returns what went wrong, (key, text) for each.
    """
    if not oc.has_id(session):
        return []
    session_file = Session(session)
    known, _ = session_file.roots()
    session_file.touch()
    problems, new = [], []
    for root in sorted(set(states) - {""}):
        state = states[root]
        try:
            if not state.available:
                raise ScanError("no writable state folder")
            if read_baseline(state, session) is None:
                with oc.Locked(state.dir / "baseline.lock"):
                    if read_baseline(state, session) is None:
                        if root in known or baseline_path(state, session).exists():
                            problems.append((f"baseline-retaken:{root}",
                                             f"the baseline in {root} was gone or unreadable and was taken again; "
                                             "changes made there before now may be unscanned"))
                        Repo(root, session).record_baseline()
            touch(baseline_path(state, session))
        except (OSError, ValueError, ScanError, subprocess.SubprocessError) as e:
            problems.append((f"no-baseline:{root}", f"could not record the baseline in {root} ({e}); "
                                                    "the gate may miss changes there"))
            continue
        if root not in known:
            new.append(root)
    if new and not session_file.update(lambda data: data.update(roots=sorted(
            {r for r in data.get("roots", []) if isinstance(r, str)} | set(new)))):
        problems.append(("not-remembered", "could not remember " + ", ".join(new) + " for this session, so the "
                                           "gate may miss changes there unless the session stops in it"))
    return problems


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
        self._now = None

    def _latest_session(self) -> str:
        if not self.state.available:
            return ""
        files = sorted((self.state.dir / "baselines").glob("*.json"), key=lambda p: p.stat().st_mtime)
        return files[-1].stem if files else ""

    def _read_baseline(self):
        return read_baseline(self.state, self.session)

    def record_baseline(self) -> dict:
        """HEAD and the covered files already changed. The content of those is kept, to compare with later."""
        base = head(self.root)
        there = {rel: on_disk for rel, on_disk in dirty_paths(self.root, base).items() if self.covered(rel)}
        ids = blobs(self.root, [rel for rel, on_disk in there.items() if on_disk], keep=True)
        dirty = {rel: ids.get(rel, "") for rel in there}
        data = {"head": base, "dirty": dirty, "time": int(time.time())}
        if self.state.available:
            d = self.state.dir / "baselines"
            d.mkdir(exist_ok=True)
            remove_old(d)
            oc.write_private(baseline_path(self.state, self.session), json.dumps(data))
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
        entries = [(rel, b) for rel, (b, differs) in self.now().items() if b and differs and dirty.get(rel) != b]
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
                h.update(json.dumps([self.base(), self.dirty(), self.now()], sort_keys=True).encode())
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

    def now(self) -> dict:
        """Covered files that differ from the base, or did at session start, as they are now.

        Path to (object id, differs from the base). The id is '' when the file is gone.
        """
        if self._now is None:
            there = dirty_paths(self.root, self.base())
            rest = still_there(self.root, [rel for rel in self.dirty() if rel not in there and self.covered(rel)])
            rels = [rel for rel in sorted(set(there).union(self.dirty())) if self.covered(rel)]
            ids = blobs(self.root, [rel for rel in rels if there.get(rel, rel in rest)])
            self._now = {rel: (ids.get(rel, ""), rel in there) for rel in rels}
        return self._now

    def legacy(self, rel: str, rule: dict) -> bool:
        """Whether old violations of this rule in this file are standing, not blocking."""
        return rule["overridable"] and any(oc.repo_legacy(self.root, p.stack) for p in self.covered(rel)
                                           if p.stack == rule["stack"])

    def base_text(self, rel: str) -> str:
        """The file at the session baseline, or '' when it was not there."""
        if rel not in self._before:
            if rel in self.dirty():
                spec = self.dirty()[rel]
            else:  # Mode 100 is a regular file. A link's object holds the name it points to, which is not code.
                entry = git(self.root, "ls-tree", self.base(), "--", rel) if self.base() else ""
                found = re.match(r"100\d+ blob (\w+)\t", entry)
                spec = found.group(1) if found else ""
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

        def hits(rel, lines):
            shown = "\n".join(lines).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            for rule in self.applicable(rel) if shown else []:
                if rule["id"] in rules:
                    yield from ((rule["id"], lines[n - 1].strip()) for n in vr.regex_hits(rule["detect"], shown))

        for rel, (b, differs) in self.now().items():
            if b == self.dirty().get(rel):
                continue  # still has its old violations, so they can't have moved elsewhere
            old = Counter(hits(rel, self.base_text(rel).split("\n")))
            if b and not differs:  # not in the change set, so what it still has has to be left out here
                old -= Counter(hits(rel, self.lines(rel)))
            out.update(old)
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
        pool = sorted(changed.union(names(self.root, "ls-files")))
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

    def seal_path(self, digest: str) -> Path:
        return self.state.dir / "seals" / f"{digest}.json"

    def read_seal(self, digest: str):
        """The seal of this change set, or None when it is missing or not a whole one."""
        if not self.state.available:
            return None
        try:
            seal = json.loads(self.seal_path(digest).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        ok = (isinstance(seal, dict) and seal.get("hash") == digest and isinstance(seal.get("findings"), list)
              and all(isinstance(f, dict) and f.get("bucket") in BUCKETS for f in seal["findings"])
              and seal.get("verdict") == verdict_of(seal["findings"]))
        return seal if ok else None


def _text(data: bytes) -> str:
    """The file's text, with bytes that are not UTF-8 kept apart, so that different lines never compare equal."""
    return data.decode("utf-8", errors="surrogateescape").replace("\r\n", "\n").replace("\r", "\n")


def _safe(s: str) -> str:
    """The session id as a file name. Two ids never share one."""
    plain = "".join(c if c.isalnum() or c in "-_." else "_" for c in s)[:120] or "no-session"
    return plain if plain == s else f"{plain[:80]}-{hashlib.sha256(s.encode('utf-8', 'surrogateescape')).hexdigest()[:16]}"


def validate_findings(repo, digest, data, entries) -> list:
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ScanError('findings file must be {"hash": "...", "findings": [...]}')
    if data.get("hash") != digest:
        raise ScanError(f"the findings are for hash {data.get('hash')}, and this change set is {digest}. "
                        "Put the hash that begin printed in the file; if the code changed since, scan again")
    changed = {rel for rel, _ in entries}
    known = {rel for rel, (b, _) in repo.now().items() if b}
    known.update(rel for rel in names(repo.root, "ls-files")
                 if rel not in repo.now() and os.path.isfile(os.path.join(repo.root, rel)))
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
        if f["file"] in known and "line" in f:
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


def end_scan(repo, session: str, digest) -> None:
    """End only the scan this seal was for, even if the findings were refused.

    Only a mark still in progress ends. One that ran out stays until the gate
    has counted a block on it, so a refused seal can't open a new window.
    Looks the repository up again only when that is what failed. Otherwise a
    session that started in the meantime could be taken for this one.
    """
    try:
        if repo is None or not repo.state.available:
            repo = Repo(os.getcwd(), session)
        def remove(marks):
            # Without a hash, git failed first. Don't guess between concurrent scans.
            ours = [k for k, m in marks.items() if isinstance(m, dict) and m.get("session") == repo.session
                    and (k == f"{repo.session}:{digest}" if digest else True) and in_progress(m, m.get("hash"))]
            if len(ours) == 1:
                del marks[ours[0]]
        repo.state.update("scanning.json", remove)
    except (ScanError, OSError, ValueError, subprocess.SubprocessError):
        pass  # The mark runs out by itself, after IN_PROGRESS_SECONDS.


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
    repo = digest = submitted = None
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
            if args[0] != os.path.normpath(args[0]) or os.path.isabs(args[0]):
                raise ScanError(f"{args[0]}: use the plain path from the repository root, as list prints it")
            sys.stdout.buffer.write(repo.base_text(args[0]).encode("utf-8", "surrogateescape"))
        elif cmd == "sweep":
            print(json.dumps({"hash": digest, "findings": repo.sweep(entries, "--all" in args)}, indent=2))
        elif cmd == "begin":
            begin_scan(repo, digest)
            print(digest)
        elif cmd == "seal":
            if args[:1] != ["--findings"] or len(args) < 2:
                raise ScanError("seal needs --findings FILE")
            need_state(repo.state, "cannot seal")
            data = json.loads(Path(args[1]).read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("hash"), str):
                submitted = data["hash"]
            scanner = validate_findings(repo, digest, data, entries)
            mark_scanner_legacy(repo, scanner)
            findings = scanner + repo.sweep(entries)
            verdict = verdict_of(findings)
            seal = {"hash": digest, "verdict": verdict, "time": int(time.time()), "session": repo.session,
                    "files": [rel for rel, _ in entries], "findings": findings}
            try:
                repo.seal_path(digest).parent.mkdir(exist_ok=True)
                oc.write_private(repo.seal_path(digest), json.dumps(seal, indent=2))
            except OSError as e:
                raise StateError(repo.state, f"seal could not save the seal ({e.strerror})")
            end_scan(repo, session, digest)
            print(json.dumps({"hash": digest, "verdict": verdict,
                              "counts": {b: sum(1 for f in findings if f["bucket"] == b) for b in BUCKETS}}))
        elif cmd == "status":
            print(json.dumps({"hash": digest, "files": [r for r, _ in entries], "seal": repo.read_seal(digest),
                              "baseline": repo.baseline is not None, "session": repo.session}, indent=2))
        else:
            raise ScanError(f"unknown command '{cmd}'")
    except (ScanError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"orchid_scan: {e}", file=sys.stderr)
        if cmd == "seal":
            end_scan(repo, session, submitted or digest)
        if isinstance(e, StateError):
            return 3
        return 2 if isinstance(e, (ScanError, subprocess.SubprocessError)) and "git" in str(e) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
