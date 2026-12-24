"""Shared plumbing for the convention-core hooks. Python 3.9+ standard library only.

Hosts send different hook payloads. normalize() turns a Claude Code
(Write/Edit/MultiEdit) or Codex (apply_patch) payload into the same Event, so
the guard and lint layers never look at host-specific fields.

Packs are found, never configured: ORCHID_PACKS first, then sibling
convention-* directories of this plugin (a checkout), then the plugin cache
layout <marketplace>/<plugin>/<version>/. A pack is any directory holding a
pack.json; its stack id decides which files it governs.
"""
from __future__ import annotations

import errno
import fcntl
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CORE_ROOT = Path(__file__).resolve().parents[1]
ID_RE = re.compile(r"^[a-z][a-z0-9]*-[a-z]+-[0-9]{3}$")
PATCH_RE = re.compile(r"\*\*\* Begin Patch\n.*?(?:\n\*\*\* End Patch|\Z)", re.S)


class Write:
    """One file the tool call creates or changes.

    text is what the guard judges: the whole new content for a write, or only
    the inserted lines for an edit or patch hunk. whole is True when text is
    the entire file. starts holds the 1-based lines of text that do not follow
    the line before them in the file, because another edit or an unchanged line
    lies between the two. source is the file as it is now, which a patch can move
    to path. edits are its (old text, new text, every) replacements, or for a
    patch its (section line, old lines, new lines, at the end) hunks, where a
    new line is a text, or the index of the old line that stays.
    """

    def __init__(self, path: str, text: str, whole: bool, starts=(), edits=(), source: str = ""):
        self.path = path
        self.text = text
        self.whole = whole
        self.starts = set(starts)
        self.edits = list(edits)
        self.source = source or path
        self.previous = None
        self.deleted = False

    @functools.lru_cache(maxsize=32)
    def rewritten(self):
        """The whole file before and after this write, or None when that can't be told."""
        before = ""
        if self.previous is not None:
            # A delete or move left the source path empty.
            if not self.previous.deleted and self.previous.path == self.source:
                prior = self.previous.rewritten()
                if prior is None:
                    return None
                before = prior[1]
        elif os.path.isfile(self.source):
            try:
                before = Path(self.source).read_bytes().decode("utf-8", "surrogateescape")
            except OSError:
                return None
        elif os.path.lexists(self.source):
            return None  # A pipe, for example. Reading it could wait forever.
        if self.whole:
            return before, self.text
        after = _patched(before, self.edits) if self.edits and len(self.edits[0]) == 4 else _edited(before, self.edits)
        return None if after is None else (before, after)


def _edited(text: str, edits):
    for old, new, every in edits:
        if not isinstance(old, str) or not isinstance(new, str) or (old not in text if old else text):
            return None
        text = text.replace(old, new, -1 if every else 1) if old else new
    return text if edits else None


def _patched(text: str, hunks):
    """The text after a patch, with each hunk where Codex puts it. A line the
    patch keeps keeps its own line end, and every other line gets the end of the
    file's first line, as Codex does."""
    first = re.search(r"\r\n|\r|\n", text)
    newline = first.group(0) if first else "\n"
    rows = text.split("\n")
    last = rows.pop()
    rows = [row[:-1] + "\r\n" if row.endswith("\r") else row + "\n" for row in rows]
    lines = [row[:-2] if row.endswith("\r\n") else row[:-1] for row in rows]
    if last:
        rows.append(last + newline)
        lines.append(last)
    views, at, changes = {}, 0, []
    for section, old, new, end in hunks:
        if section:
            at = _seek(lines, views, [section], at)
            if at is None:
                return None
            at += 1
        if not old:
            changes.append((len(lines), 0, new))
            continue
        found = _seek(lines, views, old, at, end)
        if found is None and old[-1] == "":
            # An empty line at the end of a hunk can stand for the end of the file.
            old, new = old[:-1], ["" if line == len(old) - 1 else line for line in new]
            new = new[:-1] if new and new[-1] == "" else new
            found = _seek(lines, views, old, at, end)
        if found is None:
            return None
        at, added = found, []
        for line in new:
            if isinstance(line, int):
                changes.append((at, found + line - at, added))
                at, added = found + line + 1, []
            else:
                added.append(line)
        changes.append((at, found + len(old) - at, added))
        at = found + len(old)
    out, kept = [], 0
    for found, count, new in sorted(changes, key=lambda change: change[0]):
        out.extend(rows[kept:found])
        out.extend(line + newline for line in new)
        kept = max(kept, found + count)
    return "".join(out + rows[kept:])


_PLAIN = str.maketrans({**dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
                        **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
                        **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
                        **dict.fromkeys("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " ")})
_LOOSER = (str, str.rstrip, str.strip, lambda line: line.strip().translate(_PLAIN))


def _seek(lines, views, wanted, at, last=False):
    """Where the wanted lines start, from line at on. Codex takes an exact match
    first, then one with other spaces at the end, then at both ends, then with
    other quotes and dashes. views keeps each loosened copy of lines, because a
    patch can hold thousands of hunks."""
    if not wanted:
        return at
    if last:
        at = max(at, len(lines) - len(wanted))
    for same in _LOOSER:
        if same not in views:
            views[same] = [same(line) for line in lines]
        have, want = views[same], [same(line) for line in wanted]
        i, stop = at, len(have) - len(want) + 1
        while i < stop:
            try:
                i = have.index(want[0], i, stop)
            except ValueError:
                break
            if have[i:i + len(want)] == want:
                return i
            i += 1
    return None


class Event:
    def __init__(self, host, name, session, cwd, tool, writes, paths):
        self.host = host
        self.name = name
        self.session = session
        self.cwd = cwd
        self.tool = tool
        self.writes = writes
        self.paths = paths  # Includes the source of a move and files a patch deletes.


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def parse_apply_patch(patch: str):
    """Keep deletes too, so later writes see an empty path."""
    out, w, added, gap = [], None, [], False
    for line in patch.split("\n"):
        if w and line.startswith("+"):
            if gap:
                w.starts.add(len(added) + 1)
            gap = False
            added.append(line[1:])
            if not w.whole:
                if not w.edits:
                    w.edits.append(["", [], [], False])
                w.edits[-1][2].append(added[-1])
            continue
        m = re.match(r"^\*\*\* (Add|Update|Delete) File: (.+)$", line)
        if m:
            kind, target = m.group(1), m.group(2).strip()
            if added:
                w.text = "\n".join(added) + "\n"
            w, added, gap = Write(target, "", kind == "Add"), [], False
            w.deleted = kind == "Delete"
            out.append(w)
            continue
        if w is None:
            continue
        m = re.match(r"^\*\*\* Move to: (.+)$", line)
        if m:
            w.path = m.group(1).strip()
            continue
        if line.startswith("@@") or not w.edits:
            w.edits.append([line[3:].rstrip() if line.startswith("@@ ") else "", [], [], False])
        if line == "*** End of File":
            w.edits[-1][3] = True
        _, old, new, _ = w.edits[-1]
        if line.startswith("-"):
            old.append(line[1:])
        elif not line.startswith(("@@", "***")):
            new.append(len(old))
            old.append(line[1:])
            gap = True
        else:
            gap = True
    if added:
        w.text = "\n".join(added) + "\n"
    return out


NO_SESSION = "no-session"


def session_id(payload):
    return str(payload.get("session_id") or payload.get("conversation_id")
               or payload.get("thread_id") or NO_SESSION)


def has_id(session: str) -> bool:
    """Whether the host named the session. One without a name is not remembered across checkouts."""
    return bool(session) and session != NO_SESSION


def normalize(payload: dict) -> Event:
    tool = str(payload.get("tool_name") or "")
    ti = payload.get("tool_input") or {}
    if not isinstance(ti, dict):
        ti = {"input": ti}
    cwd = str(payload.get("cwd") or os.getcwd())
    session = session_id(payload)
    name = str(payload.get("hook_event_name") or "")
    writes = []
    fp = ti.get("file_path") or ti.get("path")
    # A write that names its file is that write, also when its text has a patch in it.
    names_file = isinstance(fp, str) and fp and not {"content", "new_string", "edits"}.isdisjoint(ti)
    patches = [] if names_file else [
        m.group(0) for s in _strings(ti) for m in PATCH_RE.finditer(s.replace("\r\n", "\n"))]
    if patches:
        host = "codex"
        for p in patches:
            writes.extend(parse_apply_patch(p))
    else:
        host = "claude"
        if isinstance(fp, str) and fp:
            if isinstance(ti.get("content"), str):
                writes.append(Write(fp, ti["content"], True))
            elif isinstance(ti.get("new_string"), str):
                writes.append(Write(fp, ti["new_string"], False,
                                    edits=[(ti.get("old_string"), ti["new_string"], ti.get("replace_all") is True)]))
            elif isinstance(ti.get("edits"), list):
                parts = [e.get("new_string", "") for e in ti["edits"] if isinstance(e, dict)]
                parts = [p for p in parts if isinstance(p, str)]
                starts, line = [], 1
                for p in parts:
                    starts.append(line)
                    line += p.count("\n") + 1
                edits = [(e.get("old_string"), e.get("new_string"), e.get("replace_all") is True)
                         for e in ti["edits"] if isinstance(e, dict)]
                writes.append(Write(fp, "\n".join(parts), False, starts, edits))
            else:
                writes.append(Write(fp, "", False))
    previous = {}
    for w in writes:
        w.path, w.source = (os.path.realpath(p if os.path.isabs(p) else os.path.join(cwd, p))
                            for p in (w.path, w.source))
        w.previous = previous.get(w.source)
        previous[w.source] = previous[w.path] = w
    return Event(host, name, session, cwd, tool, [w for w in writes if not w.deleted], list(previous))


def repo_root(path: str) -> str:
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    try:
        out = subprocess.run(["git", "-C", d or "/", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return os.path.realpath(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def rel_to(path: str, root: str) -> str:
    if root and (path == root or path.startswith(root.rstrip("/") + "/")):
        return os.path.relpath(path, root)
    return path.lstrip("/")


def glob_regex(glob: str) -> re.Pattern:
    """'**/' is zero or more directories, '**' anything, '*' and '?' stay inside one segment.

    '{a,*b}' is any of its parts; a part may hold '*' but nothing else special.
    """
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        elif glob[i] == "{" and "}" in glob[i:]:
            j = glob.index("}", i)
            out.append("(?:" + "|".join(re.escape(x).replace(r"\*", "[^/]*") for x in glob[i + 1:j].split(",")) + ")")
            i = j + 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(glob: str, rel: str) -> bool:
    return bool(glob_regex(glob).match(rel))


# ------------------------------------------------------------------ packs

class Pack:
    def __init__(self, directory: Path, manifest: dict):
        self.dir = directory
        self.stack = manifest["stack"]
        self.files = list(manifest.get("files") or [])
        self.exclude = list(manifest.get("exclude") or [])
        self.lint = manifest.get("lint")
        self._guard = None

    def covers(self, rel: str) -> bool:
        return (any(glob_match(g, rel) for g in self.files)
                and not any(glob_match(g, rel) for g in self.exclude))

    def guard_rules(self):
        """The pack's guard.json rules. Raises ValueError when it cannot be read."""
        if self._guard is None:
            path = self.dir / "guard.json"
            if not path.exists():
                self._guard = []
            else:
                data = json.loads(path.read_text(encoding="utf-8"))
                rules = data.get("rules") if isinstance(data, dict) else None
                if not isinstance(rules, list):
                    raise ValueError(f"{path}: no rules list")
                self._guard = rules
        return self._guard


def _version_key(name: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-+]", name)]


def _candidates():
    env = os.environ.get("ORCHID_PACKS")
    if env:
        for entry in env.split(os.pathsep):
            p = Path(entry)
            if (p / "pack.json").is_file():
                yield p
            else:
                yield from sorted(q.parent for q in p.glob("convention-*/pack.json"))
        return
    yield from sorted(q.parent for q in CORE_ROOT.parent.glob("convention-*/pack.json"))
    # Plugin cache: <marketplace>/<plugin>/<version>/; prefer the highest version.
    for plugin in sorted(CORE_ROOT.parent.parent.glob("convention-*")):
        versions = [q.parent for q in plugin.glob("*/pack.json")]
        if versions:
            yield max(versions, key=lambda v: _version_key(v.name))


def discover_packs():
    """Return (packs, problems). The first pack found for a stack wins."""
    packs, problems, seen = [], [], set()
    for d in _candidates():
        try:
            manifest = json.loads((d / "pack.json").read_text(encoding="utf-8"))
            stack = manifest["stack"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            problems.append(f"pack at {d} is unreadable ({e}); its rules were not applied")
            continue
        if stack in seen:
            continue
        seen.add(stack)
        packs.append(Pack(d, manifest))
    return packs, problems


# ------------------------------------------------------------- repo tier

def _repo_blocks(root: str, stack: str):
    """Yield (heading, fields) for every heading in .orchid/conventions/<stack>.md, at any depth."""
    path = Path(root or ".") / ".orchid" / "conventions" / f"{stack}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    current, fields = None, {}
    indent = fence = ""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if fence:
            if re.fullmatch(indent + fence[0] + "{%d,}" % len(fence) + r"\s*", line):
                fence = ""
            continue
        m = re.match(r"^ {0,3}((?:(?:[-*+]|\d{1,9}[.)])\s+)*)(`{3,}|~{3,})", line)
        if m:
            # In a list item the example is indented as far as the item's text, so its end is too.
            indent, fence = r"\s*" if m.group(1) else " {0,3}", m.group(2)
            continue
        m = re.match(r"^ {0,3}#+(?:\s+(.*))?$", line)
        setext = (i + 1 < len(lines) and re.fullmatch(r" {0,3}(?:-+|=+)[ \t]*", lines[i + 1])
                  and re.match(r" {0,3}\S", line))
        if m or setext:
            if current:
                yield current, fields
            # An indented heading ends the block before it, but is no setting: it can be an example in a list item.
            current, fields = "" if line[0] == " " else ((m.group(1) or "") if m else line).strip().strip("`"), {}
            continue
        m = re.match(r"^\s*(override|report|run|reason):\s*(.*?)\s*$", line)
        if m and current:
            fields[m.group(1)] = m.group(2)
    if current:
        yield current, fields


def repo_overrides(root: str, stack: str) -> dict:
    """Rule ids the repo switched off in .orchid/conventions/<stack>.md, with reasons.

    A block counts only with both 'override: global' and a non-empty 'reason:'.
    """
    return {heading: f["reason"] for heading, f in _repo_blocks(root, stack)
            if ID_RE.match(heading) and f.get("override") == "global" and f.get("reason")}


def repo_legacy(root: str, stack: str) -> str:
    """The reason the repo gave for reporting old violations as standing, or ''.

    Set by a '## legacy' block with both 'report: standing' and a non-empty 'reason:'.
    """
    return next((f["reason"] for heading, f in _repo_blocks(root, stack)
                 if heading == "legacy" and f.get("report") == "standing" and f.get("reason")), "")


def repo_lint(root: str, stack: str) -> str:
    """The reason the repo gave for linting written files with its own hook, or ''.

    Set by a '## lint' block with both 'run: repo' and a non-empty 'reason:'.
    """
    return next((f["reason"] for heading, f in _repo_blocks(root, stack)
                 if heading == "lint" and f.get("run") == "repo" and f.get("reason")), "")


# ------------------------------------------------------------------ state

class State:
    """Per-repo hook state, kept outside the work tree.

    Lives in the repository's git dir (never committed, never in git status),
    or ORCHID_STATE_DIR when set. Outside git there is no safe place, so state
    is unavailable and callers must say so rather than pretend. The shared state
    belongs to the user, for what a session does in more than one repository.
    """

    def __init__(self, root: str, shared=False):
        self.dir = None
        env = os.environ.get("ORCHID_STATE_DIR")
        if env:
            self.dir = Path(env)
            if root:
                self.dir /= hashlib.sha256(os.fsencode(root)).hexdigest()
        elif shared:
            self.dir = Path(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")) / "orchid-convention"
        elif root:
            try:
                out = subprocess.run(["git", "-C", root, "rev-parse", "--absolute-git-dir"],
                                     capture_output=True, text=True, timeout=5)
                if out.returncode == 0 and out.stdout.strip():
                    self.dir = Path(out.stdout.strip()) / "orchid-convention"
            except (OSError, subprocess.SubprocessError):
                self.dir = None
        self.blocked = None  # The folder, when it is known but can't be written: a sandbox, or mode 0555.
        if self.dir is not None:
            try:
                if env and root:
                    self.dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    private_folder(self.dir)
                else:
                    self.dir.mkdir(mode=0o700 if env or shared else 0o777, parents=True, exist_ok=True)
            except OSError:
                self.blocked, self.dir = self.dir, None
        if self.dir is not None and not os.access(self.dir, os.W_OK | os.X_OK):
            self.blocked, self.dir = self.dir, None

    @property
    def available(self) -> bool:
        return self.dir is not None

    def read(self, name: str) -> dict:
        if self.dir is not None:
            try:
                data = json.loads((self.dir / name).read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {}

    def update(self, name: str, fn):
        """Read-modify-write one JSON file under an exclusive lock; returns fn's result."""
        if self.dir is None:
            return None
        path = self.dir / name
        try:
            with open(self.dir / (name + ".lock"), "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                data = self.read(name)
                result = fn(data)
                write_private(path, json.dumps(data, sort_keys=True))
                return result
        except OSError:
            return None

    def once(self, session: str, key: str, unknown=True):
        """True the first time key is seen this session, and unknown when state is unavailable."""
        def fn(data):
            seen = data.get(session)
            if not isinstance(seen, dict) or not isinstance(seen.get("keys"), list):
                seen = data[session] = {"t": 0, "keys": []}
            seen["t"] = int(time.time())
            if key in seen["keys"]:
                return False
            seen["keys"].append(key)
            _prune(data)
            return True
        result = self.update("notices.json", fn)
        return unknown if result is None else result

    def note(self, name: str, text):
        """Write (or with None, remove) a degraded-capability note for the gate to surface."""
        if self.dir is None:
            return
        d = self.dir / "degraded"
        try:
            if text is None:
                (d / name).unlink()
            else:
                d.mkdir(exist_ok=True)
                (d / name).write_text(text, encoding="utf-8")
        except OSError:
            pass


def is_own_folder(path: Path) -> bool:
    """Whether this is a folder of this user, and no link to one."""
    found = os.lstat(path)
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.geteuid()


def private_folder(path: Path):
    """Make a folder that only its owner can use, in one that others may reach, such as /tmp.

    Raises OSError for a link and for somebody else's folder.
    """
    path.mkdir(mode=0o700, exist_ok=True)
    if not is_own_folder(path):
        raise PermissionError(errno.EPERM, "not a folder of this user", str(path))
    if path.stat().st_mode & 0o077:
        os.chmod(path, 0o700)


def write_private(path: Path, text: str):
    """Replace a file in one step, readable by its owner only, also while it is being written."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Locked:
    """An exclusive lock on one file, for as long as the with block runs."""

    def __init__(self, path: Path):
        self.path = path
        self.fd = None

    def __enter__(self):
        self.fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def _prune(data: dict, keep: int = 32):
    if len(data) > keep:
        def timestamp(key):
            entry = data[key]
            t = entry.get("t", entry.get("time")) if isinstance(entry, dict) else None
            return t if isinstance(t, (int, float)) else 0
        for s in sorted(data, key=timestamp)[:-keep]:
            del data[s]


def emit(obj: dict):
    if obj:
        print(json.dumps(obj))


# ----------------------------------------------------------------- output

HOSTS = ("claude", "codex")

CODEX_ASK = ("The convention guard would ask a human here (repeated attempts at the same rule), but this "
             "Codex hook cannot prompt, so the write is denied. Stop retrying: tell the user which rule "
             "blocks this and why, and let them decide. They can switch an overridable rule off for this repo "
             "in .orchid/conventions/<stack>.md with 'override: global' and a 'reason:'.\n\n")


def respond(host: str, event: str, out: dict) -> int:
    """Write a layer's result for the host and return the process exit status.

    Every layer builds its result in Claude Code's hook output shape. For Claude
    that object is printed as is. For Codex it is translated under the
    contract in codex/README.md: a blocking result is the reason on
    stderr with exit status 2, and anything informational is a systemMessage
    on stdout with exit status 0. There is no prompt: 'ask' becomes a denial
    that tells the agent to hand the decision to the user.
    """
    if host == "claude":
        emit(out)
        return 0
    if host != "codex":
        emit({"systemMessage": f"Orchid convention has no output adapter for host '{host}'; "
                               f"the {event} layer did NOT run."})
        return 0
    hso = out.get("hookSpecificOutput", {})
    info = [x for x in (out.get("systemMessage"), hso.get("additionalContext")) if x]
    decision = hso.get("permissionDecision")
    reason = hso.get("permissionDecisionReason") or ""
    if decision == "ask":
        reason = CODEX_ASK + reason
    if out.get("decision") == "block":
        decision, reason = "block", out.get("reason", "")
    if decision in ("deny", "ask", "block"):
        sys.stderr.write("\n\n".join([reason] + info) + "\n")
        return 2
    if info:
        emit({"systemMessage": "\n\n".join(dict.fromkeys(info))})
    return 0


def host_arg(argv) -> str:
    for i, a in enumerate(argv):
        if a == "--host" and i + 1 < len(argv):
            return argv[i + 1]
    return "claude"
