"""Behaviour tests for the scan gate (hook.sh gate / baseline) and orchid_scan.py.

Each test uses a throwaway git repository and a throwaway pack with rule
files. The scanner's model judgement is simulated by writing a findings file
by hand: these tests prove the change set, sweep, seal and gate contract, not
the quality of any model scan.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "plugins" / "convention-core" / "scripts"
HOOK = SCRIPTS / "hook.sh"
SCAN = SCRIPTS / "orchid_scan.py"
BASH = os.environ.get("ORCHID_TEST_BASH", "bash")

RULE = """---
id: {id}
stack: demo
category: {cat}
title: {title}
statement: {title}.
rationale: Test rule.
state: active
overridable: {ov}
ignorable: {ov}
scope: {scope}
severity: block
introduced: 2026-10-25
detect:
  method: {method}
{pattern}  file_glob: "**/*.demo"
  fragment_safe: false
examples:
  good:
    - "ok"
  bad:
    - "Foo"
---
"""


def rule(rid, cat, title, ov, scope, method, pattern=None):
    pat = f'  pattern: "{pattern}"\n' if pattern else ""
    return RULE.format(id=rid, cat=cat, title=title, ov=str(ov).lower(), scope=scope, method=method, pattern=pat)


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="orchid-gate-")))
        pack = self.tmp / "packs" / "convention-demo"
        (pack / "rules").mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"stack": "demo", "files": ["**/*.demo"], "lint": None}))
        (pack / "rules" / "demo-naming-001.md").write_text(
            rule("demo-naming-001", "naming", "No Foo", True, "changed-files", "regex", "Foo"))
        (pack / "rules" / "demo-security-001.md").write_text(
            rule("demo-security-001", "security", "No secrets", False, "full-repo", "regex", "SECRET="))
        (pack / "rules" / "demo-structure-001.md").write_text(
            rule("demo-structure-001", "structure", "One type per file", True, "changed-files", "model"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.put("src/old.demo", "fine\n")
        self.put("README.md", "x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.env = dict(os.environ, ORCHID_PACKS=str(self.tmp / "packs"), ORCHID_PYTHON=sys.executable,
                        XDG_STATE_HOME=str(self.tmp / "user-state"))
        for k in ("ORCHID_STATE_DIR", "CLAUDE_PLUGIN_OPTION_GATED_AGENTS", "ORCHID_GATED_AGENTS"):
            self.env.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo)] + list(args), check=True, capture_output=True)

    def put(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def hook(self, layer, event="Stop", session="s1", env=None, hook=HOOK, **extra):
        payload = dict({"session_id": session, "cwd": str(self.repo), "hook_event_name": event}, **extra)
        proc = subprocess.run([BASH, str(hook), layer], input=json.dumps(payload), capture_output=True,
                              text=True, env=env or self.env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def scan(self, *args, session="s1", check=True):
        proc = subprocess.run([sys.executable, str(SCAN), "--session", session] + list(args), cwd=self.repo,
                              capture_output=True, text=True, env=self.env, timeout=60)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def seal(self, findings, session="s1", check=True):
        f = self.tmp / "findings.json"
        digest = self.scan("begin", session=session).stdout.strip()
        f.write_text(json.dumps({"hash": digest, "findings": findings}))
        return self.scan("seal", "--findings", str(f), session=session, check=check)

    def linked(self, name="other worktree"):
        root = self.tmp / name
        self.git("worktree", "add", "--quiet", "--detach", str(root))
        return root

    def guard(self, path, tool="Write", **extra):
        fields = {"Write": {"content": "new\n"}, "Edit": {"old_string": "fine", "new_string": "new"},
                  "MultiEdit": {"edits": [{"old_string": "fine", "new_string": "new"}]}}
        return self.hook("guard", event="PreToolUse", tool_name=tool,
                         tool_input=dict(fields[tool], file_path=str(path)), **extra)

    def test_worktree_prewrite_baseline_and_commands_with_spaces(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked("a friend's worktree")
        (other / "dirty.demo").write_text("already here\n")
        path = other / "src/old.demo"
        self.assertEqual(self.guard(path, "Edit"), {})
        path.write_text("new\n")
        self.assertEqual(self.guard(other / "second.demo"), {})
        (other / "second.demo").write_text("new\n")
        subprocess.run(["git", "-C", str(other), "commit", "-qam", "work"], check=True)
        out = self.hook("gate")
        self.assertEqual(out.get("decision"), "block")
        reason = out["reason"]
        self.assertIn(str(other), reason)
        self.assertIn("src/old.demo", reason)
        self.assertIn("second.demo", reason)
        self.assertNotIn("dirty.demo", reason)
        cmd = next(line for line in reason.splitlines() if line.endswith(" begin"))
        digest = subprocess.check_output([BASH, "-c", cmd], cwd=self.repo, env=self.env, text=True).strip()
        self.assertIn(digest, reason)
        self.assertIn("isn't sealed yet", self.hook("gate")["systemMessage"])

    def test_worktrees_only_the_unsealed_one_blocks_even_for_the_same_hash(self):
        self.hook("baseline", event="SessionStart")
        first, second = self.linked("one"), self.linked("two")
        for root in (first, second):
            self.assertEqual(self.guard(root / "a.demo"), {})
            (root / "a.demo").write_text("same\n")
        both = self.hook("gate")
        self.assertEqual(both.get("decision"), "block")
        for root in (first, second):
            self.assertIn(str(root), both["reason"])
        home, self.repo = self.repo, first
        self.seal([])
        self.repo = home
        reason = self.hook("gate")["reason"]
        self.assertNotIn(str(first), reason)
        self.assertIn(str(second), reason)
        self.assertIn("UNSCANNED", self.hook("gate")["systemMessage"])

    def test_worktree_in_another_repo_at_subagent_stop(self):
        self.hook("baseline", event="SessionStart")
        other = self.tmp / "extra"
        self.git("init", "-q", str(other))
        path = other / "file.demo"
        path.write_text("fine\n")
        self.assertEqual(self.guard(path, "MultiEdit"), {})
        path.write_text("new\n")
        env = dict(self.env, ORCHID_GATED_AGENTS="builder")
        self.assertEqual(self.hook("gate", event="SubagentStop", env=env, agent_type="scanner"), {})
        out = self.hook("gate", event="SubagentStop", env=env, agent_type="builder")
        self.assertEqual(out.get("decision"), "block")
        self.assertIn(str(other), out["reason"])
        self.assertNotIn("systemMessage", out)

    def test_worktree_gone_or_no_longer_a_repo_does_not_hide_the_cwd(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        (other / "a.demo").write_text("new\n")
        self.assertEqual(self.hook("gate").get("decision"), "block")
        self.git("worktree", "remove", "--force", str(other))
        self.assertNotIn("decision", self.hook("gate"))
        other.mkdir()
        self.put("local.demo", "local\n")
        out = self.hook("gate")
        self.assertIn("local.demo", out["reason"])
        self.assertNotIn(str(other), out["reason"])

    def test_worktree_is_checked_when_the_cwd_moves_or_is_in_no_repo(self):
        self.hook("baseline", event="SessionStart")
        other, plain = self.linked(), self.tmp / "plain"
        plain.mkdir()
        self.put("local.demo", "local\n")
        out = self.hook("gate", cwd=str(other))
        self.assertIn("local.demo", out["reason"])
        self.assertEqual(self.guard(other / "a.demo", cwd=str(plain)), {})
        (other / "a.demo").write_text("new\n")
        out = self.hook("gate", cwd=str(plain))
        self.assertIn("local.demo", out["reason"])
        self.assertIn("a.demo", out["reason"])
        self.assertNotIn("systemMessage", out)

    def test_worktree_that_cannot_be_remembered_is_said_and_the_cwd_still_checked(self):
        self.env["XDG_STATE_HOME"] = str(self.repo / "README.md")
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertIn("the gate may miss changes", self.guard(other / "a.demo")["systemMessage"])
        self.put("local.demo", "local\n")
        self.assertIn("local.demo", self.hook("gate")["reason"])

    def test_worktree_cwd_only_keeps_the_session_start_baseline(self):
        self.put("existing.demo", "dirty\n")
        self.hook("baseline", event="SessionStart")
        self.put("local.demo", "before the tool\n")
        self.assertEqual(self.guard(self.repo / "new.demo"), {})
        self.put("new.demo", "new\n")
        reason = self.hook("gate")["reason"]
        self.assertIn("local.demo", reason)
        self.assertIn("new.demo", reason)
        self.assertNotIn("existing.demo", reason)
        self.seal([])
        self.assertEqual(self.hook("gate"), {})

    def test_worktree_without_session_start_records_a_baseline_before_the_first_write(self):
        self.put("existing.demo", "dirty\n")
        self.assertEqual(self.guard(self.repo / "new.demo"), {})
        self.put("new.demo", "new\n")
        self.assertEqual(self.scan("list").stdout, "new.demo\n")

    def session_file(self, session="s1"):
        name = hashlib.sha256(session.encode()).hexdigest() + ".json"
        return self.tmp / "user-state" / "orchid-convention" / "sessions" / name

    def roots(self, session="s1"):
        path = self.session_file(session)
        return json.loads(path.read_text())["roots"] if path.exists() else []

    @staticmethod
    def state_dir(root):
        gitdir = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--absolute-git-dir"], text=True)
        return Path(gitdir.strip()) / "orchid-convention"

    def baseline_file(self, root, session="s1"):
        return self.state_dir(root) / "baselines" / f"{session}.json"

    def test_worktree_bad_registry_does_not_hide_local_changes(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        (other / "a.demo").write_text("new\n")
        self.assertEqual(self.roots(), sorted([str(self.repo), str(other)]))
        self.session_file().write_text('{"roots": [null, 7, "relative", "/bad\\u0000path"]}')
        self.put("local.demo", "new\n")
        out = self.hook("gate")
        self.assertIn("local.demo", out["reason"])
        self.assertNotIn("systemMessage", out)
        for corrupt in ("{not json", '{"roots": "everything"}', "null"):
            with self.subTest(corrupt=corrupt):
                self.put("local.demo", corrupt + "\n")  # A new change set, with blocks of its own.
                self.session_file().write_text(corrupt)
                first, second = self.hook("gate", session="s1"), self.hook("gate", session="s1")
                self.assertIn("local.demo", first["reason"])
                self.assertIn("may be unscanned", first["systemMessage"])
                self.assertNotIn("systemMessage", second)
                self.assertIn("local.demo", second["reason"])

    def test_one_sessions_corrupt_file_does_not_affect_another(self):
        self.hook("baseline", event="SessionStart")
        self.hook("baseline", event="SessionStart", session="s2")
        other = self.linked()
        for session in ("s1", "s2"):
            self.assertEqual(self.guard(other / "a.demo", session=session), {})
        (other / "a.demo").write_text("new\n")
        self.session_file("s1").write_text("{not json")
        out = self.hook("gate", session="s2")
        self.assertIn(str(other), out["reason"])
        self.assertNotIn("systemMessage", out)

    def test_missing_or_corrupt_baseline_of_a_remembered_worktree_is_said_once(self):
        first, second = self.linked("one"), self.linked("two")
        for session, damage in (("s1", lambda p: p.write_text('{"head": 7}')), ("s2", lambda p: p.unlink())):
            self.hook("baseline", event="SessionStart", session=session)
            for root in (first, second):
                self.assertEqual(self.guard(root / "a.demo", session=session), {})
                (root / "a.demo").write_text(session + "\n")
            damage(self.baseline_file(first, session))
            out = self.hook("gate", session=session)
            self.assertIn(f"no readable baseline for {first}", out["systemMessage"])
            self.assertIn(str(second), out["reason"])
            self.assertNotIn(str(first), out["reason"])
            self.assertNotIn(str(first), self.hook("gate", session=session).get("systemMessage", ""))
            self.guard(first / "b.demo", session=session)  # The guard takes a readable baseline again.
            self.assertIsNotNone(json.loads(self.baseline_file(first, session).read_text()).get("head"))

    def test_a_retaken_baseline_is_said(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        self.baseline_file(other).write_text("{broken")
        self.assertIn("taken again", self.guard(other / "a.demo")["systemMessage"])

    def test_session_without_an_id_is_not_remembered_and_says_so_once(self):
        payload = {"cwd": str(self.repo), "hook_event_name": "SessionStart"}
        self.raw("baseline", payload)
        other = self.linked()
        write = dict(payload, hook_event_name="PreToolUse", tool_name="Write",
                     tool_input={"file_path": str(other / "a.demo"), "content": "new\n"})
        self.assertIn("no session id", self.raw("guard", write)["systemMessage"])
        self.assertEqual(self.raw("guard", write), {})
        (other / "a.demo").write_text("new\n")
        self.assertFalse((self.tmp / "user-state" / "orchid-convention" / "sessions").exists()
                         and any((self.tmp / "user-state" / "orchid-convention" / "sessions").iterdir()))
        self.assertFalse(self.baseline_file(other, "no-session").exists())
        self.put("local.demo", "new\n")
        out = self.raw("gate", dict(payload, hook_event_name="Stop"))
        self.assertIn("local.demo", out["reason"])
        self.assertNotIn(str(other), out["reason"])

    def raw(self, layer, payload, *args, env=None):
        proc = subprocess.run([BASH, str(HOOK), layer, *args], input=json.dumps(payload), capture_output=True,
                              text=True, env=env or self.env, timeout=60)
        self.assertIn(proc.returncode, (0, 2), proc.stderr)
        if proc.returncode == 2:
            return {"exit": 2, "stderr": proc.stderr}
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def test_a_denied_write_never_registers_a_checkout(self):
        (self.tmp / "packs" / "convention-demo" / "guard.json").write_text(json.dumps({"stack": "demo", "rules": [
            {"id": "demo-naming-001", "pattern": "Foo", "file_glob": "**/*.demo", "severity": "block",
             "overridable": True, "message": "No Foo."}]}))
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        patch = f"*** Begin Patch\n*** Add File: {other}/a.demo\n+Foo\n*** End Patch"
        codex = {"session_id": "c1", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                 "tool_name": "apply_patch", "tool_input": {"command": patch}}
        claude = dict(codex, session_id="s1", tool_name="Write",
                      tool_input={"file_path": str(other / "a.demo"), "content": "Foo\n"})
        for _ in range(3):
            self.assertEqual(self.raw("guard", codex, "--host", "codex")["exit"], 2)
            # A Claude-shaped payload sent to the Codex hook is still a denial there.
            self.assertEqual(self.raw("guard", dict(claude, session_id="c2"), "--host", "codex")["exit"], 2)
        for session in ("c1", "c2"):
            self.assertEqual(self.roots(session), [])
            self.assertFalse(self.baseline_file(other, session).exists())
        for attempt in range(3):
            decision = self.raw("guard", claude)["hookSpecificOutput"]["permissionDecision"]
            self.assertEqual(decision, "ask" if attempt == 2 else "deny")
        self.assertIn(str(other), self.roots())

    def test_concurrent_first_writes_take_one_baseline_and_keep_both_checkouts(self):
        self.hook("baseline", event="SessionStart")
        first, second = self.linked("one"), self.linked("two")
        for i in range(200):
            (first / f"dirty{i}.demo").write_text("dirty\n")
        payloads = [{"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                     "tool_name": "Write", "tool_input": {"file_path": str(root / name), "content": "x\n"}}
                    for root, name in ((first, "a.demo"), (first, "b.demo"), (second, "c.demo"))]
        procs = [subprocess.Popen([BASH, str(HOOK), "guard"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=self.env) for _ in payloads]
        for proc, payload in zip(procs, payloads):
            proc.stdin.write(json.dumps(payload))
            proc.stdin.close()
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0, proc.stderr.read())
            self.assertEqual(proc.stdout.read(), "")
        self.assertEqual(self.roots(), sorted(map(str, (self.repo, first, second))))
        taken = json.loads(self.baseline_file(first).read_text())
        (first / "a.demo").write_text("x\n")
        self.guard(first / "d.demo")
        self.assertEqual(json.loads(self.baseline_file(first).read_text()), taken)
        self.assertEqual(len(taken["dirty"]), 200)

    def test_a_slow_baseline_does_not_delay_another_checkout(self):
        self.hook("baseline", event="SessionStart")
        slow, quick = self.linked("slow"), self.linked("quick")
        (slow / "dirty.demo").write_text("dirty\n")
        started = self.tmp / "hashing"
        real = shutil.which("git")
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "git").write_text(f"""#!/bin/sh
case "$*" in *"{slow}"*hash-object*) : > "{started}"; sleep 8 ;; esac
exec "{real}" "$@"
""")
        (fake / "git").chmod(0o755)
        env = dict(self.env, PATH=f"{fake}{os.pathsep}{self.env['PATH']}")
        payload = {"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "Write",
                   "tool_input": {"file_path": str(slow / "a.demo"), "content": "x\n"}}
        first = subprocess.Popen([BASH, str(HOOK), "guard"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                 env=env)
        first.stdin.write(json.dumps(payload))
        first.stdin.close()
        try:
            deadline = time.monotonic() + 20
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists())
            begun = time.monotonic()
            self.assertEqual(self.hook("guard", event="PreToolUse", env=env, tool_name="Write",
                                       tool_input={"file_path": str(quick / "a.demo"), "content": "x\n"}), {})
            self.assertLess(time.monotonic() - begun, 5)
            self.assertIn(str(quick), self.roots())
        finally:
            self.assertEqual(first.wait(timeout=60), 0)
        self.assertEqual(sorted(self.roots()), sorted(map(str, (self.repo, slow, quick))))

    def test_worktree_that_became_part_of_another_repository_is_not_checked(self):
        self.hook("baseline", event="SessionStart")
        inner = self.repo / "vendor" / "lib"
        inner.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        self.assertEqual(self.guard(inner / "a.demo"), {})
        (inner / "a.demo").write_text("new\n")
        self.assertIn(str(inner), self.hook("gate", session="s1")["reason"])
        shutil.rmtree(inner / ".git")
        plain = self.tmp / "plain"
        plain.mkdir()
        out = self.hook("gate", cwd=str(plain))
        self.assertNotIn(f"Worktree {inner}", out.get("reason", ""))
        self.assertIn("vendor/lib/a.demo", out["reason"])
        self.assertNotIn("systemMessage", out)

    def test_session_files_are_private(self):
        self.hook("baseline", event="SessionStart")
        self.assertEqual(self.guard(self.linked() / "a.demo"), {})
        folder = self.session_file().parent
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        for p in folder.iterdir():
            self.assertEqual(p.stat().st_mode & 0o777, 0o600, p.name)
        self.assertEqual(self.baseline_file(self.repo).stat().st_mode & 0o777, 0o600)
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); os.umask(0)\n"
                "import orchid_common as oc, threading; from pathlib import Path\n"
                "seen = []; p = Path(sys.argv[2])\n"
                "real = os.replace\n"
                "def spy(a, b):\n"
                "    seen.append(os.stat(a).st_mode & 0o777); real(a, b)\n"
                "os.replace = spy; oc.write_private(p, 'x'); print(seen[0], os.stat(p).st_mode & 0o777)")
        out = subprocess.check_output([sys.executable, "-c", code, str(SCRIPTS), str(self.tmp / "f.json")], text=True)
        self.assertEqual(out.split(), [str(0o600), str(0o600)])

    def test_old_session_files_and_baselines_go_and_active_ones_stay(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        old = time.time() - 31 * 24 * 3600
        for p in (self.session_file(), self.baseline_file(other), self.baseline_file(self.repo)):
            os.utime(p, (old, old))
        self.guard(other / "b.demo")
        self.hook("gate")
        for p in (self.session_file(), self.baseline_file(other), self.baseline_file(self.repo)):
            self.assertGreater(p.stat().st_mtime, old + 3600, p)
        for i in range(40):
            self.hook("baseline", event="SessionStart", session=f"new{i}")
            self.guard(other / "c.demo", session=f"new{i}")
        self.assertTrue(self.baseline_file(other).is_file())
        self.assertIn(str(other), self.roots())
        stale = [self.session_file("new0"), self.session_file("new0").with_suffix(".lock"),
                 self.baseline_file(other, "new0"), self.baseline_file(self.repo, "new0")]
        for p in stale + [self.session_file().with_suffix(".lock")]:
            os.utime(p, (old, old))
        self.hook("baseline", event="SessionStart", session="later")
        self.guard(other / "c.demo", session="later")
        for p in stale:
            self.assertFalse(p.exists(), p)
        self.assertTrue(self.baseline_file(other).is_file())
        self.assertTrue(self.session_file().with_suffix(".lock").is_file())

    @unittest.skipIf(os.geteuid() == 0, "root writes to read-only folders")
    def test_read_only_state_fails_open_with_one_note(self):
        self.hook("baseline", event="SessionStart")
        self.put("local.demo", "new\n")
        state = self.repo / ".git" / "orchid-convention"
        shared = self.tmp / "user-state" / "orchid-convention"
        shared.mkdir(parents=True, exist_ok=True)
        try:
            for folder in (state, shared):
                folder.chmod(0o555)
            self.assertIn("ends unscanned", self.hook("gate")["systemMessage"])
            self.assertNotIn("decision", self.hook("gate"))
            for cmd in (["begin"], ["seal", "--findings", str(self.tmp / "none.json")]):
                out = self.scan(*cmd, check=False)
                self.assertEqual(out.returncode, 3, out.stderr)
                self.assertIn("ORCHID_STATE_DIR", out.stderr)
                self.assertEqual(out.stdout, "")
            # With nowhere to keep a note, the guard says it on each write, and never fails.
            self.assertNotIn("failed", self.guard(self.repo / "x.demo")["systemMessage"])
            shared.chmod(0o755)
            self.assertIn("baseline", self.guard(self.repo / "y.demo")["systemMessage"])
            self.assertEqual(self.guard(self.repo / "z.demo"), {})
        finally:
            for folder in (state, shared):
                folder.chmod(0o755)

    def test_sessions_folder_that_is_a_link_is_not_used(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        (other / "a.demo").write_text("new\n")
        folder, elsewhere = self.session_file().parent, self.tmp / "elsewhere"
        folder.rename(elsewhere)
        folder.symlink_to(elsewhere)
        elsewhere.chmod(0o755)
        before = sorted(p.name for p in elsewhere.iterdir())
        self.assertEqual(self.hook("gate"), {})
        self.assertIn("could not remember", self.guard(other / "b.demo")["systemMessage"])
        folder.parent.chmod(0o555)
        try:
            self.assertEqual(self.hook("gate"), {})
        finally:
            folder.parent.chmod(0o755)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), before)
        self.assertEqual(elsewhere.stat().st_mode & 0o777, 0o755)

    def test_state_folder_that_others_could_read_is_closed(self):
        self.env["ORCHID_STATE_DIR"] = str(self.tmp / "given")
        folder = self.tmp / "given" / hashlib.sha256(str(self.repo).encode()).hexdigest()
        folder.mkdir(parents=True)
        folder.chmod(0o755)
        self.hook("baseline", event="SessionStart")
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertTrue((folder / "baselines" / "s1.json").is_file())

    @unittest.skipIf(os.geteuid() == 0, "root writes to read-only folders")
    def test_gate_reads_the_worktrees_from_a_folder_it_can_not_write(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        (other / "a.demo").write_text("new\n")
        folder = self.session_file().parent.parent
        folder.chmod(0o555)
        try:
            self.assertIn(str(other), self.hook("gate").get("reason", ""))
        finally:
            folder.chmod(0o755)

    def test_a_baseline_that_is_gone_is_said(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        self.assertEqual(self.guard(other / "a.demo"), {})
        self.baseline_file(other).unlink()
        self.assertIn("may be unscanned", self.guard(other / "b.demo")["systemMessage"])
        self.assertEqual(self.guard(other / "c.demo"), {})

    def test_a_seal_that_is_not_whole_does_not_let_the_stop_through(self):
        self.hook("baseline", event="SessionStart")
        self.put("local.demo", "new\n")
        self.seal([])
        self.assertEqual(self.hook("gate"), {})
        path = next((self.state_dir(self.repo) / "seals").glob("*.json"))
        whole = json.loads(path.read_text())
        broken = [{}, [], dict(whole, hash="0" * 64), dict(whole, findings=None), dict(whole, findings=[{}]),
                  dict(whole, verdict="violations"), {"verdict": whole["verdict"]}]
        for seal in broken:
            with self.subTest(seal=seal):
                path.write_text(json.dumps(seal))
                self.assertIsNone(json.loads(self.scan("status").stdout)["seal"])
        self.assertEqual(self.hook("gate").get("decision"), "block")
        path.write_text(json.dumps(whole))
        self.assertEqual(self.hook("gate"), {})

    def test_two_session_ids_never_share_a_baseline(self):
        self.hook("baseline", event="SessionStart", session="test_a")
        self.put("local.demo", "new\n")
        self.hook("baseline", event="SessionStart", session="test/a")
        self.assertEqual(self.scan("list", session="test_a").stdout, "local.demo\n")
        self.assertEqual(self.scan("list", session="test/a").stdout, "")

    def test_clean_up_leaves_files_of_others_alone(self):
        self.env["ORCHID_STATE_DIR"] = str(self.tmp / "given")
        folder = self.tmp / "given" / "sessions"
        folder.mkdir(parents=True)
        old = time.time() - 31 * 24 * 3600
        for name in ("notes.md", "s0.json"):
            (folder / name).write_text("x")
            os.utime(folder / name, (old, old))
        self.hook("baseline", event="SessionStart")
        self.assertTrue((folder / "notes.md").is_file())
        self.assertFalse((folder / "s0.json").exists())

    @unittest.skipIf(os.geteuid() == 0, "root writes to read-only folders")
    def test_guard_says_once_what_it_could_not_record(self):
        self.hook("baseline", event="SessionStart")
        other = self.linked()
        gitdir = self.state_dir(other).parent
        gitdir.chmod(0o555)
        try:
            first = self.guard(other / "a.demo")
            self.assertIn("could not record the baseline", first["systemMessage"])
            self.assertEqual(self.guard(other / "b.demo"), {})
        finally:
            gitdir.chmod(0o755)

    def test_malformed_nested_state_is_empty(self):
        self.hook("baseline", event="SessionStart")
        state = self.repo / ".git" / "orchid-convention"
        (state / "notices.json").write_text('{"s1": null}')
        (state / "gate-strikes.json").write_text("{}")
        self.put("local.demo", "new\n")
        digest = self.scan("hash").stdout.strip()
        (state / "gate-strikes.json").write_text(json.dumps({f"s1:{digest}:unscanned": None}))
        out = self.hook("gate")
        self.assertEqual(out.get("decision"), "block")
        self.assertNotIn("failed", out.get("systemMessage", ""))

    def test_printed_commands_carry_the_state_folder_of_the_hook(self):
        self.env["ORCHID_STATE_DIR"] = str(self.tmp / "sandbox's state")
        self.hook("baseline", event="SessionStart")
        self.put("local.demo", "new\n")
        reason = self.hook("gate")["reason"]
        cmd = next(line for line in reason.splitlines() if line.endswith(" begin"))
        self.assertIn("ORCHID_STATE_DIR=", cmd)
        env = dict(self.env)
        env.pop("ORCHID_STATE_DIR")
        gitdir = self.repo / ".git"
        if os.geteuid() != 0:
            gitdir.chmod(0o555)
        try:
            digest = subprocess.check_output([BASH, "-c", cmd], cwd=self.tmp, env=env, text=True).strip()
        finally:
            gitdir.chmod(0o755)
        self.assertIn(digest, reason)
        self.assertIn("isn't sealed yet", self.hook("gate")["systemMessage"])

    def test_baseline_and_gate_with_thousands_of_files_are_quick(self):
        for i in range(4000):
            self.put(f"untracked/f{i}.txt", f"{i}\n")
        started = time.monotonic()
        self.hook("baseline", event="SessionStart")
        self.assertLess(time.monotonic() - started, 5)
        for i in range(7000):
            self.put(f"covered/f{i}.demo", f"{i}\n")
        started = time.monotonic()
        self.assertEqual(self.hook("gate").get("decision"), "block")
        self.assertLess(time.monotonic() - started, 15)

    def test_change_set_respects_baseline_and_coverage(self):
        self.put("src/dirty.demo", "pre-existing\n")
        self.hook("baseline", event="SessionStart")
        self.assertEqual(self.scan("list").stdout, "")
        self.put("src/new.demo", "x\n")
        self.put("notes.txt", "not covered\n")
        self.put("src/old.demo", "changed\n")
        self.assertEqual(self.scan("list").stdout.split(), ["src/new.demo", "src/old.demo"])
        self.put("src/dirty.demo", "changed later\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "work")
        self.assertEqual(self.scan("list").stdout.split(), ["src/dirty.demo", "src/new.demo", "src/old.demo"])

    def test_hash_changes_with_content(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "one\n")
        h1 = self.scan("hash").stdout.strip()
        self.assertEqual(h1, self.scan("hash").stdout.strip())
        self.put("src/a.demo", "two\n")
        self.assertNotEqual(h1, self.scan("hash").stdout.strip())

    def test_no_change_passes_silently(self):
        self.hook("baseline", event="SessionStart")
        self.put("notes.txt", "uncovered\n")
        self.assertEqual(self.hook("gate"), {})

    def test_unsealed_blocks_twice_then_records_exit(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        first = self.hook("gate")
        self.assertEqual(first["decision"], "block")
        self.assertIn("--session s1 seal --findings", first["reason"])
        self.assertIn("src/a.demo", first["reason"])
        self.assertEqual(self.hook("gate")["decision"], "block")
        third = self.hook("gate")
        self.assertNotIn("decision", third)
        self.assertIn("UNSCANNED", third["systemMessage"])
        exits = (self.repo / ".git" / "orchid-convention" / "exits.jsonl").read_text()
        self.assertIn('"why": "unscanned"', exits)
        self.assertEqual(self.hook("gate"), {})

    def test_blocks_for_a_missing_scan_do_not_use_up_those_for_violations(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "let Foo = 1\n")
        self.hook("gate")
        self.hook("gate")
        self.seal([])
        self.assertEqual(self.hook("gate")["decision"], "block")
        self.assertEqual(self.hook("gate")["decision"], "block")
        self.assertIn("1 sealed convention violation", self.hook("gate")["systemMessage"])

    def test_the_gate_asks_to_begin_before_a_scanner_that_runs_in_the_background(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        plugin = self.tmp / "plugin with spaces"
        shutil.copytree(SCRIPTS.parent, plugin)
        reason = self.hook("gate", hook=plugin / "scripts" / HOOK.name)["reason"]
        self.assertLess(reason.index(" begin\n"), reason.index("scanner agent"))
        skill = plugin / "skills" / "convention-detect" / "SKILL.md"
        self.assertIn(str(skill), reason)
        self.assertTrue(skill.is_file())

    def test_a_scan_in_progress_does_not_block_and_is_said_once(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.scan("begin")
        out = self.hook("gate")
        self.assertNotIn("decision", out)
        self.assertIn("isn't sealed yet", out["systemMessage"])
        self.assertEqual(self.hook("gate"), {})

    def set_mark(self, key, mark):
        path = self.repo / ".git" / "orchid-convention" / "scanning.json"
        marks = json.loads(path.read_text())
        marks[key] = mark
        path.write_text(json.dumps(marks))

    def test_begin_after_expiry_needs_a_new_gate_block(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        for expected in ("block", "block", None):
            key = "s1:" + self.scan("begin").stdout.strip()
            self.assertNotIn("decision", self.hook("gate"))
            self.set_mark(key, dict(self.scanning()[key], time=int(time.time()) - 1201))
            self.scan("begin")
            out = self.hook("gate")
            self.assertEqual(out.get("decision"), expected)
        self.assertIn("UNSCANNED", out["systemMessage"])
        self.assertTrue((self.repo / ".git" / "orchid-convention" / "exits.jsonl").is_file())

    def reject(self, digest):
        """A seal of this hash that validation refuses."""
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({"hash": digest, "findings": [{"bucket": "nonsense"}]}))
        out = self.scan("seal", "--findings", str(bad), check=False)
        self.assertIn("bucket must be one of", out.stderr)

    def test_a_rejected_seal_after_expiry_does_not_open_a_new_window(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        for expected in ("block", "block", None):
            digest = self.scan("begin").stdout.strip()
            key = "s1:" + digest
            self.assertNotIn("decision", self.hook("gate"))
            self.set_mark(key, dict(self.scanning()[key], time=int(time.time()) - 1201))
            self.reject(digest)
            self.assertIn(key, self.scanning())
            self.scan("begin")
            out = self.hook("gate")
            self.assertEqual(out.get("decision"), expected)
        self.assertIn("UNSCANNED", out["systemMessage"])

    def test_a_rejected_seal_ends_a_scan_in_progress(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.reject(self.scan("begin").stdout.strip())
        self.assertEqual(self.scanning(), {})

    def test_scans_survive_other_sessions_starting_and_sealing(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/one.demo", "one\n")
        self.hook("baseline", event="SessionStart", session="s2")
        self.put("src/two.demo", "two\n")
        first = self.scan("begin").stdout
        second = self.scan("begin", session="s2").stdout
        self.assertNotEqual(first, second)
        self.assertNotIn("decision", self.hook("gate"))
        self.seal([], session="s2")
        self.assertEqual(self.hook("gate"), {})

    def test_scans_survive_other_hashes_in_one_session(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "one\n")
        self.scan("begin")
        self.put("src/a.demo", "two\n")
        self.seal([])
        self.put("src/a.demo", "one\n")
        self.assertNotIn("decision", self.hook("gate"))

    def test_invalid_scan_marks_do_not_delay_the_gate_or_prevent_a_new_scan(self):
        self.hook("baseline", event="SessionStart")
        for i, value in enumerate((int(time.time()) + 3600, None, "today", [], False)):
            with self.subTest(value=value):
                self.put("src/a.demo", f"change {i}\n")
                key = "s1:" + self.scan("begin").stdout.strip()
                self.set_mark(key, dict(self.scanning()[key], time=value) if value is not False else [])
                self.assertEqual(self.hook("gate").get("decision"), "block")
                self.scan("begin")
                self.assertIn("isn't sealed yet", self.hook("gate")["systemMessage"])

    def test_beginning_again_does_not_keep_the_gate_waiting(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        for stop in ("block", "block", None):
            key = "s1:" + self.scan("begin").stdout.strip()
            for minutes in (19, 21):
                self.set_mark(key, dict(self.scanning()[key], time=int(time.time()) - minutes * 60))
                if minutes == 19:
                    self.scan("begin")
                    self.assertNotIn("decision", self.hook("gate"))
                    self.assertLess(self.scanning()[key]["time"], time.time() - 18 * 60)
            out = self.hook("gate")
            self.assertEqual(out.get("decision"), stop)
        self.assertIn("UNSCANNED", out["systemMessage"])

    def test_clean_seal_passes(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "fine\n")
        out = json.loads(self.seal([]).stdout)
        self.assertEqual(out["verdict"], "clean")
        self.assertEqual(self.hook("gate"), {})
        self.put("src/a.demo", "edited after the seal\n")
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_sweep_overrules_a_clean_claim(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "let Foo = 1\n")
        out = json.loads(self.seal([]).stdout)
        self.assertEqual(out["verdict"], "violations")
        blocked = self.hook("gate")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("demo-naming-001 src/a.demo:1", blocked["reason"])

    def test_scanner_violation_blocks(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "two types\n")
        self.seal([{"bucket": "violation", "rule": "demo-structure-001", "file": "src/a.demo", "line": 1,
                    "evidence": "two top-level types"}])
        self.assertIn("demo-structure-001", self.hook("gate")["reason"])

    def test_findings_are_validated(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        bad = self.seal([{"bucket": "violation", "rule": "demo-structure-001", "file": "src/old.demo",
                          "evidence": "e"}], check=False)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("not in this change set", bad.stderr)
        bad = self.seal([{"bucket": "fixed", "file": "src/a.demo", "evidence": "e"}], check=False)
        self.assertIn("bucket must be one of", bad.stderr)

    def test_standing_full_repo_hit_passes_with_one_notice(self):
        self.put("src/legacy.demo", "SECRET=abc\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "legacy")
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "fine\n")
        self.assertEqual(json.loads(self.seal([]).stdout)["verdict"], "standing")
        out = self.hook("gate")
        self.assertNotIn("decision", out)
        self.assertIn("1 standing finding", out["systemMessage"])
        self.assertEqual(self.hook("gate"), {})

    def test_overrides_in_sweep(self):
        conv = self.repo / ".orchid" / "conventions"
        conv.mkdir(parents=True)
        (conv / "demo.md").write_text("## demo-naming-001\noverride: global\nreason: legacy\n\n"
                                      "## demo-security-001\noverride: global\nreason: no\n")
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "Foo\nSECRET=1\n")
        findings = json.loads(self.scan("sweep").stdout)["findings"]
        self.assertEqual([f["rule"] for f in findings], ["demo-security-001"])

    def legacy(self, text="## legacy\nreport: standing\nreason: old code is being migrated\n"):
        conv = self.repo / ".orchid" / "conventions"
        conv.mkdir(parents=True, exist_ok=True)
        (conv / "demo.md").write_text(text)

    def commit_then_start(self, **files):
        for name, text in files.items():
            self.put(f"src/{name}.demo", text)
        self.git("add", "-A")
        self.git("commit", "-qm", "old code")
        self.hook("baseline", event="SessionStart")

    def buckets(self):
        findings = json.loads(self.scan("sweep").stdout)["findings"]
        return [(f["rule"], f["file"], f["line"], f["bucket"]) for f in findings]

    def test_old_violations_block_without_the_legacy_setting(self):
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nfine\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation")])

    def test_legacy_reports_old_violations_in_a_touched_file_as_standing(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "added above\nlet Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 2, "standing")])
        self.assertEqual(json.loads(self.seal([]).stdout)["verdict"], "standing")
        out = self.hook("gate")
        self.assertNotIn("decision", out)
        self.assertIn("1 standing finding", out["systemMessage"])

    def test_legacy_still_blocks_new_violations(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nlet Foo = 2\n")
        self.put("src/b.demo", "let Foo = 3\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "standing"),
                                          ("demo-naming-001", "src/a.demo", 2, "violation"),
                                          ("demo-naming-001", "src/b.demo", 1, "violation")])

    def test_legacy_a_copy_of_an_old_violation_is_new(self):
        self.legacy()
        self.commit_then_start(a="fine\nlet Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nfine\nlet Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation"),
                                          ("demo-naming-001", "src/a.demo", 3, "standing")])

    def test_legacy_follows_code_that_moves_to_another_file(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\nfine\n")
        (self.repo / "src/a.demo").unlink()
        self.put("src/moved.demo", "\tlet Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/moved.demo", 1, "standing")])

    def test_legacy_does_not_cover_a_line_that_was_fine_where_it_was(self):
        path = self.tmp / "packs" / "convention-demo" / "rules" / "demo-naming-001.md"
        path.write_text(path.read_text().replace('file_glob: "**/*.demo"',
                                                 'file_glob: "**/*.demo"\n  exclude_glob: "**/ok/**"'))
        self.legacy()
        self.put("src/ok/a.demo", "let Foo = 1\n")
        self.commit_then_start()
        (self.repo / "src/ok/a.demo").unlink()
        self.put("src/a.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation")])

    def test_legacy_never_covers_a_non_overridable_rule(self):
        self.legacy()
        self.commit_then_start(a="SECRET=abc\n")
        self.put("src/a.demo", "SECRET=abc\nfine\n")
        self.assertEqual(self.buckets(), [("demo-security-001", "src/a.demo", 1, "violation")])

    judged = {"bucket": "violation", "rule": "demo-structure-001", "file": "src/a.demo", "evidence": "two types"}

    def test_legacy_judged_findings_on_old_lines_are_standing_when_the_scanner_says_old(self):
        self.legacy()
        self.commit_then_start(a="old type\n")
        self.put("src/a.demo", "old type\nnew type\n")
        for extra, verdict in (({"line": 1, "old": True}, "standing"),
                               # The line is old, but something else in the change may have made it wrong.
                               ({"line": 1}, "violations"), ({"line": 1, "old": False}, "violations"),
                               ({"line": 2, "old": True}, "violations"), ({"old": True}, "violations"),
                               ({"line": 1, "old": True, "rule": "demo-security-001"}, "violations")):
            out = json.loads(self.seal([dict(self.judged, **extra)]).stdout)
            self.assertEqual(out["verdict"], verdict, extra)

    def test_old_means_nothing_without_the_legacy_setting(self):
        self.commit_then_start(a="old type\n")
        self.put("src/a.demo", "old type\nnew type\n")
        out = json.loads(self.seal([dict(self.judged, line=1, old=True)]).stdout)
        self.assertEqual(out["verdict"], "violations")

    def test_seal_rejects_a_line_outside_the_file(self):
        self.commit_then_start(a="one\n")
        self.put("src/a.demo", "one\ntwo\n")
        for line in (0, 3, 999, "2", True):
            out = self.seal([dict(self.judged, line=line)], check=False)
            self.assertEqual(out.returncode, 1, line)
            self.assertIn("line", out.stderr)

    def test_seal_rejects_standing_for_a_file_in_the_change_set(self):
        self.commit_then_start(a="one\n")
        self.put("src/a.demo", "one\ntwo\n")
        out = self.seal([dict(self.judged, bucket="standing", line=1)], check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("in this change set", out.stderr)

    def test_legacy_finds_added_lines_when_git_shows_no_text_diff(self):
        self.legacy()
        (self.repo / ".gitattributes").write_text("*.demo -diff\n")
        self.commit_then_start(a="old type\n", b="old\0type\n")
        self.put("src/a.demo", "old type\nnew type\n")
        self.put("src/b.demo", "old\0type\nnew type\n")
        for name in ("a", "b"):
            found = dict(self.judged, file=f"src/{name}.demo", line=2, old=True)
            self.assertEqual(json.loads(self.seal([found]).stdout)["verdict"], "violations", name)

    def test_legacy_reads_files_that_are_not_utf_8(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        (self.repo / "src/a.demo").write_bytes(b"let Foo = 1\nlet x = \"\xff\"\n")
        self.assertEqual(json.loads(self.seal([]).stdout)["verdict"], "standing")

    def test_legacy_a_copy_from_a_file_that_was_already_dirty_is_new(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "old code")
        self.put("src/a.demo", "let Foo = 1\nunrelated\n")
        self.hook("baseline", event="SessionStart")
        self.put("src/b.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "violation")])

    def test_legacy_compares_with_the_session_start_not_the_last_commit(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.put("src/gone.demo", "let Foo = 3\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "old code")
        self.put("src/a.demo", "let Foo = 2\n")
        (self.repo / "src/gone.demo").unlink()
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "let Foo = 2\nlet Foo = 1\nlet Foo = 3\n")
        self.assertEqual([b[2:] for b in self.buckets()], [(1, "standing"), (2, "violation"), (3, "violation")])
        self.assertEqual(self.scan("before", "src/a.demo").stdout, "let Foo = 2\n")

    def test_legacy_follows_a_staged_rename(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.git("mv", "src/a.demo", "src/b.demo")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "standing")])

    def test_removing_the_legacy_setting_ends_a_standing_seal(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nfine\n")
        self.seal([])
        self.assertNotIn("decision", self.hook("gate"))
        self.legacy("")
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_a_moved_violation_blocks_once_the_old_file_is_back(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        (self.repo / "src/a.demo").unlink()
        self.put("src/b.demo", "let Foo = 1\n")
        self.assertEqual(json.loads(self.seal([]).stdout)["verdict"], "standing")
        self.assertNotIn("decision", self.hook("gate"))
        self.put("src/a.demo", "let Foo = 1\n")
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_legacy_tells_apart_lines_that_differ_in_one_invalid_byte(self):
        self.legacy()
        (self.repo / "src/a.demo").write_bytes(b'Foo("caf\xe9")\n')
        self.commit_then_start()
        (self.repo / "src/a.demo").write_bytes(b'Foo("caf\xe8")\n')
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation")])
        out = json.loads(self.seal([dict(self.judged, line=1, old=True)]).stdout)
        self.assertEqual(out["counts"]["standing"], 0)
        raw = subprocess.run([sys.executable, str(SCAN), "--session", "s1", "before", "src/a.demo"], cwd=self.repo,
                             capture_output=True, env=self.env, timeout=60)
        self.assertEqual(raw.stdout, b'Foo("caf\xe9")\n')

    def test_seal_rejects_standing_for_a_path_git_does_not_print(self):
        self.commit_then_start(a="one\n")
        self.put("src/a.demo", "one\ntwo\n")
        for path in ("./src/a.demo", "src/../src/a.demo", "src/A.demo", str(self.repo / "src/a.demo"), "src/none.demo"):
            out = self.seal([dict(self.judged, bucket="standing", file=path, line=1)], check=False)
            self.assertEqual(out.returncode, 1, path)
        self.assertEqual(self.seal([dict(self.judged, bucket="standing", file="src/old.demo", line=1)]).returncode, 0)

    def test_seal_rejects_a_line_outside_an_empty_or_unchanged_file(self):
        self.legacy()
        self.commit_then_start(a="one\n")
        self.put("src/a.demo", "")
        for found in (dict(self.judged, line=1, old=True),
                      dict(self.judged, bucket="standing", file="src/old.demo", line=999)):
            self.assertEqual(self.seal([found], check=False).returncode, 1, found)

    def test_baseline_does_not_store_what_a_link_points_to(self):
        outside = self.tmp / "outside.demo"
        outside.write_text("private\n")
        (self.repo / "src/link.demo").symlink_to(outside)
        self.hook("baseline", event="SessionStart")
        self.assertEqual(self.scan("before", "src/link.demo").stdout, "")

    def test_baseline_does_not_store_what_is_behind_a_linked_folder(self):
        self.put("src/sub/a.demo", "ours\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "folder")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "a.demo").write_text("private\n")
        shutil.rmtree(self.repo / "src/sub")
        (self.repo / "src/sub").symlink_to(outside)
        self.hook("baseline", event="SessionStart")
        self.assertEqual(self.scan("before", "src/sub/a.demo").stdout, "")

    def test_legacy_follows_a_renamed_file_that_was_never_committed(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.hook("baseline", event="SessionStart")
        (self.repo / "src/a.demo").rename(self.repo / "src/b.demo")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "standing")])
        self.seal([])
        self.assertNotIn("decision", self.hook("gate"))
        self.put("src/a.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "violation")])
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_seal_takes_only_findings_made_for_this_code(self):
        self.hook("baseline", event="SessionStart")
        f = self.tmp / "scan.json"

        def seal(data):
            f.write_text(json.dumps(data))
            return self.scan("seal", "--findings", str(f), check=False)

        self.put("src/a.demo", "one\n")
        first = self.scan("begin").stdout.strip()
        self.put("src/a.demo", "one\ntwo\n")
        second = self.scan("begin").stdout.strip()
        # Two scans overlap in one session. The older one must not seal the newer code.
        for data in ({"findings": []}, {"hash": first, "findings": []}):
            out = seal(data)
            self.assertEqual(out.returncode, 1, data)
            self.assertIn("hash", out.stderr)
        found = dict(self.judged, line=2)
        self.assertEqual(json.loads(seal({"hash": second, "findings": [found]}).stdout)["verdict"], "violations")

    def test_a_standing_seal_does_not_outlive_the_fix(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nfine\n")
        self.seal([])
        self.put("src/a.demo", "fine\n")
        self.git("commit", "-qam", "fixed")
        self.hook("baseline", event="SessionStart", session="s2")
        self.put("src/a.demo", "let Foo = 1\nfine\n")
        self.assertEqual(self.hook("gate", session="s2")["decision"], "block")

    def test_removing_an_override_ends_a_clean_seal(self):
        self.legacy("## demo-naming-001\noverride: global\nreason: test\n")
        self.commit_then_start()
        self.put("src/a.demo", "let Foo = 1\n")
        self.seal([])
        self.assertNotIn("decision", self.hook("gate"))
        self.legacy("")
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_a_compaction_does_not_make_new_code_old(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nlet Foo = 2\n")
        self.hook("baseline", event="SessionStart", source="compact")
        self.assertEqual(self.hook("gate")["decision"], "block")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "standing"),
                                          ("demo-naming-001", "src/a.demo", 2, "violation")])
        self.git("commit", "-qam", "work")
        self.hook("baseline", event="SessionStart", source="compact")
        self.assertEqual(self.buckets()[1][3], "violation")

    def test_a_resumed_session_starts_again_only_when_the_commit_moved(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "let Foo = 1\n")
        self.hook("baseline", event="SessionStart", source="resume")
        self.assertEqual(self.scan("list").stdout.split(), ["src/a.demo"])
        self.git("add", "-A")
        self.git("commit", "-qm", "work")
        self.hook("baseline", event="SessionStart", source="resume")
        self.assertEqual(self.scan("list").stdout, "")

    def test_a_compaction_without_a_baseline_records_one(self):
        self.hook("baseline", event="SessionStart", source="compact")
        self.put("src/a.demo", "x\n")
        self.assertNotIn("systemMessage", self.hook("gate"))

    def test_baseline_does_not_store_what_is_in_a_submodule(self):
        self.put("src/module/a.demo", "ours\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "folder")
        self.git("rm", "-rq", "src/module")
        child = self.repo / "src" / "module"
        self.put("src/module/a.demo", "of the submodule\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "child"]):
            subprocess.run(["git", "-C", str(child)] + args, check=True, capture_output=True)
        self.git("add", "src/module")
        self.hook("baseline", event="SessionStart")
        self.assertEqual(self.scan("before", "src/module/a.demo").stdout, "")

    def test_a_rename_that_only_changes_capitals_is_one_file(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.git("mv", "src/a.demo", "src/A.demo")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/A.demo", 1, "standing")])
        self.assertEqual(self.scan("list").stdout.split(), ["src/A.demo"])

    def test_a_rename_that_only_changes_capitals_of_an_untracked_file(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.hook("baseline", event="SessionStart")
        (self.repo / "src/a.demo").rename(self.repo / "src/A.demo")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/A.demo", 1, "standing")])

    def test_sweep_reads_lines_with_control_characters(self):
        self.legacy()
        self.commit_then_start(a="x\0y\nlet Foo = 1\n")
        self.put("src/a.demo", "xy\nlet Foo = 1\n")
        self.put("src/b.demo", "x\0y\nlet Foo = \"\f12\"\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 2, "standing"),
                                          ("demo-naming-001", "src/b.demo", 2, "violation")])

    def test_hash_covers_the_file_as_it_is_on_disk(self):
        (self.repo / ".gitattributes").write_text("*.demo ident\n")
        self.commit_then_start(a="x\n")
        self.put("src/a.demo", "$Id: one $\n")
        first = self.scan("hash").stdout
        self.put("src/a.demo", "$Id: two $\n")
        self.assertNotEqual(self.scan("hash").stdout, first)
        self.hook("baseline", event="SessionStart", session="s2")
        self.assertEqual(self.scan("before", "src/a.demo", session="s2").stdout, "$Id: two $\n")

    def test_a_refused_seal_does_not_keep_the_gate_quiet(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.scan("begin")
        self.assertNotIn("decision", self.hook("gate"))
        f = self.tmp / "old.json"
        for text in ('{"findings": []}', "not json"):
            self.scan("begin")
            f.write_text(text)
            self.assertEqual(self.scan("seal", "--findings", str(f), check=False).returncode, 1)
            self.assertEqual(self.hook("gate")["decision"], "block", text)

    def test_legacy_follows_code_out_of_a_file_that_is_then_restored(self):
        self.legacy()
        self.commit_then_start(a="fine\n", c="let Foo = 2\n")
        self.put("src/a.demo", "fine\nlet Foo = 1\n")
        self.put("src/c.demo", "let Foo = 2\nmore\n")
        self.hook("baseline", event="SessionStart")
        self.git("checkout", "--", "src/a.demo", "src/c.demo")
        self.put("src/b.demo", "let Foo = 1\nlet Foo = 2\n")
        # Foo = 1 moved here. Foo = 2 is still in c, so this one is a copy.
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "standing"),
                                          ("demo-naming-001", "src/b.demo", 2, "violation")])
        self.seal([])
        self.put("src/a.demo", "fine\nlet Foo = 1\n")
        self.assertEqual(json.loads(self.scan("status").stdout)["seal"], None)

    def test_the_name_a_link_points_to_is_not_old_code(self):
        self.legacy()
        (self.repo / "src/a.demo").symlink_to("let Foo = 1")
        self.commit_then_start()
        (self.repo / "src/a.demo").unlink()
        self.put("src/a.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation")])

    def test_before_takes_only_the_path_git_prints(self):
        self.commit_then_start(a="one\n")
        self.assertEqual(self.scan("before", "src/a.demo").stdout, "one\n")
        self.assertEqual(self.scan("before", "./src/a.demo", check=False).returncode, 1)

    def test_seal_rejects_standing_for_a_deleted_file(self):
        self.commit_then_start(a="one\n", b="two\n")
        (self.repo / "src/b.demo").unlink()
        self.put("src/a.demo", "")
        found = dict(self.judged, bucket="standing", file="src/b.demo", line=999)
        self.assertEqual(self.seal([found], check=False).returncode, 1)

    def test_the_gate_prints_the_command_that_shows_old_code(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.assertIn("--session s1 before <file>", self.hook("gate")["reason"])

    def test_a_file_that_git_now_ignores_is_still_there(self):
        self.legacy()
        self.commit_then_start(**{"a": "let Foo = 1\n", "caf\u00e9": "x\n"})
        self.put(".gitignore", "a.demo\ncaf*\n")
        self.git("rm", "-q", "--cached", "src/a.demo", "src/caf\u00e9.demo")
        self.put("src/b.demo", "let Foo = 1\n")
        self.put("src/caf\u00e9.demo", "SECRET=1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "standing"),
                                          ("demo-naming-001", "src/b.demo", 1, "violation"),
                                          ("demo-security-001", "src/caf\u00e9.demo", 1, "violation")])

    def test_a_file_ignored_since_the_session_started_is_still_there(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.hook("baseline", event="SessionStart")
        self.put(".gitignore", "a.demo\n")
        self.put("src/b.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "violation")])

    def test_a_refused_seal_asks_again_also_when_the_code_goes_back(self):
        self.hook("baseline", event="SessionStart")
        f = self.tmp / "old.json"
        self.put("src/a.demo", "one\n")
        f.write_text(json.dumps({"hash": self.scan("begin").stdout.strip(), "findings": []}))
        self.put("src/a.demo", "two\n")
        self.assertEqual(self.scan("seal", "--findings", str(f), check=False).returncode, 1)
        self.put("src/a.demo", "one\n")
        self.assertEqual(self.hook("gate")["decision"], "block")
        self.scan("begin")
        self.assertEqual(self.scan("seal", check=False).returncode, 1)
        self.assertEqual(self.hook("gate")["decision"], "block")

    def test_a_refused_seal_leaves_the_scan_of_another_session_alone(self):
        for session in ("s1", "s2"):
            self.hook("baseline", event="SessionStart", session=session)
        self.put("src/a.demo", "one\n")
        self.scan("begin", session="s2")
        f = self.tmp / "bad.json"
        f.write_text("not json")
        self.assertEqual(self.scan("seal", "--findings", str(f), check=False).returncode, 1)
        self.assertNotIn("decision", self.hook("gate", session="s2"))

    def test_seal_rejects_standing_under_the_old_capitals(self):
        self.commit_then_start(a="one\n")
        self.git("mv", "src/a.demo", "src/A.demo")
        found = dict(self.judged, bucket="standing", line=1)
        self.assertEqual(self.seal([found], check=False).returncode, 1)

    def test_legacy_restoring_one_file_leaves_the_others_old(self):
        self.legacy()
        self.put("src/a.demo", "let Foo = 1\n")
        self.put("src/b.demo", "let Foo = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "old code")
        self.put("src/a.demo", "fine\n")
        self.hook("baseline", event="SessionStart")
        self.put("src/b.demo", "let Foo = 1\nfine\n")
        self.git("checkout", "--", "src/a.demo")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/b.demo", 1, "standing")])

    def folder_in_other_capitals(self):
        """Leave the folder as Src on disk while git goes on calling it src."""
        if not (self.repo / "SRC").exists():
            self.skipTest("this file system tells capitals apart")
        (self.repo / "src").rename(self.repo / "moving")
        (self.repo / "moving").rename(self.repo / "Src")

    def test_a_copy_is_new_when_the_folder_has_other_capitals_on_disk(self):
        self.legacy()
        self.commit_then_start(a="let Foo = 1\n")
        self.folder_in_other_capitals()
        self.put("Src/a.demo", "let Foo = 1\nmore\n")
        self.hook("baseline", event="SessionStart")
        self.git("checkout", "--", "src/a.demo")
        self.put("other/b.demo", "let Foo = 1\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "other/b.demo", 1, "violation")])

    def test_an_ignored_file_is_still_there_when_the_folder_has_other_capitals_on_disk(self):
        self.commit_then_start(a="x\n")
        self.folder_in_other_capitals()
        self.put(".gitignore", "a.demo\n")
        self.git("rm", "-q", "--cached", "src/a.demo")
        self.put("Src/a.demo", "SECRET=1\n")
        self.assertEqual(self.buckets(), [("demo-security-001", "src/a.demo", 1, "violation")])

    def slow_seal(self, call, *session, meanwhile="pass"):
        """seal, with the first git command that has call in it running out of time."""
        code = ("import os, subprocess, sys; sys.path.insert(0, sys.argv[1]); import orchid_scan as s\n"
                "run, slow = subprocess.run, [sys.argv[2]]\n"
                "def once(cmd, *a, **k):\n"
                "    if slow and slow[0] in cmd:\n"
                "        slow.clear()\n"
                f"        {meanwhile}\n"
                "        raise subprocess.TimeoutExpired(cmd, 5)\n"
                "    return run(cmd, *a, **k)\n"
                "subprocess.run = once; code = s.main(sys.argv[3:] + ['seal', '--findings', 'none'])\n"
                "assert not slow; sys.exit(code)")
        return subprocess.run([sys.executable, "-c", code, str(SCAN.parent), call, *session], cwd=self.repo,
                              env=self.env, capture_output=True, text=True, timeout=60)

    def scanning(self):
        return json.loads((self.repo / ".git" / "orchid-convention" / "scanning.json").read_text())

    def test_a_seal_that_runs_out_of_time_does_not_keep_the_gate_quiet(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        for call, code in (("--show-toplevel", 2), ("--absolute-git-dir", 1), ("diff", 2)):
            self.scan("begin")
            out = self.slow_seal(call, "--session", "s1")
            self.assertEqual(out.returncode, code, out.stderr)
            self.assertNotIn("Traceback", out.stderr, call)
            self.assertEqual(self.scanning(), {}, call)

    def test_a_failed_seal_without_a_session_ends_the_scan_it_was_for(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.scan("begin")
        baselines = self.repo / ".git" / "orchid-convention" / "baselines"
        newer = f"open({str(baselines / 's2.json')!r}, 'w').write('{{}}'); os.utime({str(baselines / 's1.json')!r}, (1, 1))"
        self.assertEqual(self.slow_seal("diff", meanwhile=newer).returncode, 2)
        self.assertEqual(self.scanning(), {})

    def test_a_failed_seal_before_any_session_ends_the_scan_it_was_for(self):
        self.put("src/a.demo", "x\n")
        subprocess.run([sys.executable, str(SCAN), "begin"], cwd=self.repo, env=self.env, check=True, capture_output=True)
        self.assertEqual([m["session"] for m in self.scanning().values()], [""])
        folder = str(self.repo / ".git" / "orchid-convention" / "baselines")
        newer = f"os.makedirs({folder!r}, exist_ok=True); open({folder + '/s2.json'!r}, 'w').write('{{}}')"
        self.assertEqual(self.slow_seal("diff", meanwhile=newer).returncode, 2)
        self.assertEqual(self.scanning(), {})

    def test_legacy_needs_a_reason(self):
        self.legacy("## legacy\nreport: standing\n")
        self.commit_then_start(a="let Foo = 1\n")
        self.put("src/a.demo", "let Foo = 1\nfine\n")
        self.assertEqual(self.buckets(), [("demo-naming-001", "src/a.demo", 1, "violation")])

    def test_rules_lists_only_judgement_rules(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        plan = json.loads(self.scan("rules").stdout)
        self.assertEqual([r["id"] for r in plan["files"]["src/a.demo"]], ["demo-structure-001"])

    def test_missing_baseline_is_said(self):
        self.put("src/a.demo", "x\n")
        out = self.hook("gate", session="nobase")
        self.assertEqual(out["decision"], "block")
        self.assertIn("no session baseline", out["systemMessage"])

    def test_degraded_note_surfaced_once(self):
        self.hook("baseline", event="SessionStart")
        d = self.repo / ".git" / "orchid-convention" / "degraded"
        d.mkdir(parents=True, exist_ok=True)
        (d / "demo.lint-missing").write_text("demo: lint did NOT run\n")
        self.assertIn("lint did NOT run", self.hook("gate")["systemMessage"])
        self.assertEqual(self.hook("gate"), {})

    def test_subagents(self):
        self.hook("baseline", event="SessionStart")
        self.put("src/a.demo", "x\n")
        self.assertEqual(self.hook("gate", event="SubagentStop", agent_type="backend-dev"), {})
        env = dict(self.env, CLAUDE_PLUGIN_OPTION_GATED_AGENTS="backend-dev|ios-dev")
        self.assertEqual(self.hook("gate", event="SubagentStop", env=env, agent_type="backend-dev")["decision"],
                         "block")
        env = dict(self.env, CLAUDE_PLUGIN_OPTION_GATED_AGENTS="*")
        self.assertEqual(self.hook("gate", event="SubagentStop", env=env,
                                   agent_type="convention-core:scanner"), {})

    def test_not_a_repo_is_said_once(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        env = dict(self.env, ORCHID_STATE_DIR=str(self.tmp / "st"))
        payload = {"session_id": "s1", "cwd": str(plain), "hook_event_name": "Stop"}
        out = subprocess.run([BASH, str(HOOK), "gate"], input=json.dumps(payload), capture_output=True,
                             text=True, env=env).stdout
        self.assertIn("did not run", json.loads(out)["systemMessage"])


if __name__ == "__main__":
    unittest.main()
