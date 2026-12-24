#!/usr/bin/env python3
"""Stop / SubagentStop gate, and the SessionStart baseline. Python 3.9+ stdlib only.

Usage: orchid_gate.py baseline   (SessionStart: record what the repo looked like)
       orchid_gate.py gate       (Stop or SubagentStop)

The gate passes when the current change set (orchid_scan.py) is empty or has
a seal. Otherwise it blocks the end of the turn with the exact commands that
scan and seal it. Outcomes for a sealed change set:

  clean       pass silently
  standing    pass; code this change did not write breaks a rule, said once
  violations  block until fixed and rescanned

Loop discipline: while a scan of this exact hash is in progress the gate
passes, and says once that the change isn't sealed yet. That ends 20 minutes
after the scan began, also when it is begun again. A change set that stays
unsealed or unfixed is blocked twice; on the third stop the gate lets the
turn end, says once that the change is leaving unscanned (or with
violations), and records the exit in state. Repeating the same block forever
is a loop, not a gate.

Degraded-capability notes (for example a missing linter) are surfaced here
once per session, because the end of the turn is where a person is looking.
A subagent is gated only when its agent type matches the gated_agents option;
the scanner itself is never gated.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orchid_common as oc  # noqa: E402
import orchid_scan as scan  # noqa: E402

ESCALATE_AFTER = 2
SCAN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orchid_scan.py")
SKILL = os.path.join(os.path.dirname(os.path.dirname(SCAN_SCRIPT)), "skills", "convention-detect", "SKILL.md")


def subagent_gated(payload) -> bool:
    agent = str(payload.get("agent_type") or payload.get("subagent_type") or "")
    if "scanner" in agent:
        return False
    pattern = os.environ.get("CLAUDE_PLUGIN_OPTION_GATED_AGENTS", os.environ.get("ORCHID_GATED_AGENTS", ""))
    if not pattern.strip():
        return False
    if pattern.strip() == "*":
        return True
    try:
        return bool(agent) and re.fullmatch(pattern, agent) is not None
    except re.error:
        return False


def degraded_notes(repo, session):
    out = []
    if not repo.state.available:
        return out
    d = repo.state.dir / "degraded"
    for p in sorted(d.glob("*")) if d.is_dir() else []:
        try:
            text = p.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text and repo.state.once(session, f"degraded:{p.name}:{hashlib.sha256(text.encode()).hexdigest()[:12]}"):
            out.append(text)
    return out


def strikes(repo, session, digest, why) -> int:
    def fn(data):
        key = f"{session}:{digest}:{why}"
        data[key] = {"n": data.get(key, {}).get("n", 0) + 1, "t": int(time.time())}
        oc._prune(data, 64)
        return data[key]["n"]
    n = repo.state.update("gate-strikes.json", fn)
    return n if n is not None else 1


def record_exit(repo, session, digest, why, files):
    if not repo.state.available:
        return
    line = json.dumps({"time": int(time.time()), "session": session, "hash": digest, "why": why, "files": files})
    try:
        with open(repo.state.dir / "exits.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def instructions(root, session, digest, files) -> str:
    cmd = f"cd {shlex.quote(root)} && python3 {shlex.quote(SCAN_SCRIPT)} --session {shlex.quote(session)}"
    shown = "\n".join("  " + f for f in files[:20]) + ("\n  ..." if len(files) > 20 else "")
    return (f"The convention scan has not sealed this change set (hash {digest}, {len(files)} file(s)):\n{shown}\n\n"
            f"First run this yourself, from the repository. It makes the gate wait for the scan:\n  {cmd} begin\n\n"
            "Then spawn the convention-core scanner agent with these commands. Do the scan yourself only if you "
            "can't start one:\n"
            f"  {cmd} rules\n  {cmd} sweep\n  {cmd} before <file>\n"
            f"  {cmd} seal --findings <findings.json>\n"
            f"The steps and the findings format are in {SKILL}\n"
            "The scanner reports and never edits code. Then stop again.")


def same_work(repo, source) -> bool:
    """Whether this SessionStart goes on with work that already has a baseline.

    A compaction happens in the middle of a turn. A new baseline there would
    take everything written so far for code that was there before.
    """
    if repo.baseline is None:
        return False
    return source == "compact" or (source == "resume" and repo.baseline.get("head") == scan.head(repo.root))


def gate(payload) -> dict:
    session = oc.session_id(payload)
    if payload.get("hook_event_name") == "SubagentStop" and not subagent_gated(payload):
        return {}
    shared = oc.State("", shared=True)
    here, reasons, notes = None, [], []
    others = scan.written_roots(session)
    try:
        here = scan.Repo(str(payload.get("cwd") or os.getcwd()), session)
        others.discard(here.root)
        if not here.state.available and shared.once(session, "gate-no-state"):
            notes.append("Orchid convention gate did not run: no writable state in the git dir, "
                         "so scans cannot be sealed. This turn ends unscanned.")
    except scan.ScanError as e:
        if not others and shared.once(session, "gate-no-repo"):
            notes.append(f"Orchid convention gate did not run: {e}. Nothing was scanned.")
    for root in ([here.root] if here and here.state.available else []) + sorted(others):
        try:
            repo = here if here and root == here.root else scan.Repo(root, session) if os.path.isdir(root) else None
            # A checkout can be gone, or be part of another one now.
            if repo is None or repo.root != root or (repo is not here and repo.baseline is None):
                continue
            result = check_repo(repo, session)
        except (OSError, ValueError, TypeError, AttributeError, scan.ScanError, subprocess.SubprocessError):
            if shared.once(session, f"gate-unreadable:{root}"):
                notes.append(f"Orchid convention gate could not check {root}. Its changes may be unscanned.")
            continue
        if result.get("decision") == "block":
            reasons.append(f"Worktree {root}\n" + result["reason"])
        if result.get("systemMessage"):
            notes.append((f"{root}: " if others else "") + result["systemMessage"])
    out = {}
    if reasons:
        out.update(decision="block", reason="\n\n".join(reasons))
    if notes:
        out["systemMessage"] = "\n".join(notes)
    return out


def check_repo(repo, session):
    messages = list(repo.problems) + degraded_notes(repo, session)
    try:
        entries, warnings = repo.changed()
    except scan.ScanError as e:
        return {"systemMessage": f"Orchid convention gate could not read the change set ({e}); "
                                 "this turn ends unscanned."}
    if warnings and repo.state.once(session, "gate-no-baseline"):
        messages.extend(warnings)
    out = {}
    if entries:
        digest = repo.digest(entries)
        files = [rel for rel, _ in entries]
        seal = repo.read_seal(digest)
        if seal is None:
            key = f"{session}:{digest}"
            current = repo.state.read("scanning.json").get(key)
            if scan.in_progress(current, digest):
                if repo.state.once(session, f"scanning:{digest}"):
                    messages.append(f"A scan of this change set ({digest}, {len(files)} file(s)) has started and isn't "
                                    "sealed yet. If the session ends before it is, the change is not scanned.")
            else:
                n = strikes(repo, session, digest, "unscanned")
                if n > ESCALATE_AFTER and repo.state.available:
                    if repo.state.once(session, f"unscanned:{digest}"):
                        messages.append(f"This change set ({digest}, {len(files)} file(s)) is leaving the session "
                                        "UNSCANNED after repeated gate blocks. The exit is recorded; convention "
                                        "results for it are not tested, not passed.")
                        record_exit(repo, session, digest, "unscanned", files)
                else:
                    if scan.valid_mark(current, digest):
                        # Release this expired mark only after counting the block.
                        repo.state.update("scanning.json", lambda d: d.pop(key) if d.get(key) == current else None)
                    out = {"decision": "block", "reason": instructions(repo.root, session, digest, files)}
        elif seal.get("verdict") == "violations":
            bad = [f for f in seal.get("findings", []) if f.get("bucket") == "violation"]
            listing = "\n".join(f"- {f.get('rule')} {f.get('file')}:{f.get('line', '?')} {f.get('evidence', '')}".rstrip()
                                for f in bad[:30])
            n = strikes(repo, session, digest, "violations")
            if n > ESCALATE_AFTER and repo.state.available:
                if repo.state.once(session, f"violations:{digest}"):
                    messages.append(f"This change set leaves the session with {len(bad)} sealed convention "
                                    "violation(s) after repeated gate blocks. The exit is recorded.")
                    record_exit(repo, session, digest, "violations", files)
            else:
                out = {"decision": "block",
                       "reason": f"The sealed scan of this change set found {len(bad)} violation(s):\n{listing}\n\n"
                                 "Fix them, then rescan and seal (the hash changes when you edit), and stop again."}
        elif seal.get("verdict") == "standing":
            if repo.state.once(session, f"standing:{digest}"):
                n = sum(1 for f in seal.get("findings", []) if f.get("bucket") == "standing")
                messages.append(f"Convention scan: clean for this change; {n} standing finding(s) in code it "
                                "did not write. Reported, not blocking.")
    if messages:
        out["systemMessage"] = "Orchid convention gate:\n" + "\n".join("- " + m for m in messages)
    return out


def main(argv) -> int:
    layer = argv[0] if argv else "gate"
    host = oc.host_arg(argv)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        if layer == "baseline":
            session = oc.session_id(payload)
            try:
                repo = scan.Repo(str(payload.get("cwd") or os.getcwd()), session)
                if not same_work(repo, payload.get("source")):
                    repo.record_baseline()
                scan.remember(session, {repo.root: repo.state})
            except scan.ScanError:
                pass
            return 0
        result = gate(payload)
    except Exception as e:  # noqa: BLE001 - a crash must be reported, never read as a pass
        return oc.respond(host, "gate", {"systemMessage": f"Orchid convention gate failed "
                                         f"({type(e).__name__}: {e}); this turn ends unscanned."})
    return oc.respond(host, "gate", result)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
