"""Behaviour tests for the generic guard engine (hook.sh guard).

Every test drives the real entry point with a host-shaped payload against a
throwaway pack and a throwaway git repo, so input normalization, pack
discovery, glob matching, repo overrides, the strike counter and the output
contract are all exercised together. These are simulated payloads: they prove
the engine's contract, not live Claude Code or Codex behaviour.
"""
from __future__ import annotations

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
BASH = os.environ.get("ORCHID_TEST_BASH", "bash")

GUARD = {"stack": "demo", "rules": [
    {"id": "demo-naming-001", "pattern": "(^|[^A-Za-z0-9_])Foo([^A-Za-z0-9_]|$)", "file_glob": "**/*.demo",
     "exclude_previous_pattern": "allow-next: naming",
     "severity": "block", "overridable": True, "message": "Do not name things Foo."},
    {"id": "demo-security-001", "pattern": "secret[[:space:]]*=[[:space:]]*\"", "flags": "i",
     "file_glob": "**/*.demo", "exclude_glob": "**/Mock/**", "exclude_pattern": "^[[:space:]]*//",
     "severity": "block", "overridable": False, "message": "No hardcoded secrets."},
    {"id": "demo-layering-001", "pattern": "^import UI", "file_glob": "**/Domain/**/*.demo",
     "severity": "block", "overridable": True, "message": "Domain must not import UI."},
    {"id": "demo-concurrency-001", "pattern": "unchecked", "exclude_pattern": "SAFETY:", "file_glob": "**/*.demo",
     "severity": "block", "overridable": True, "message": "Say why this is safe."},
    {"id": "demo-style-001", "pattern": "TODO", "file_glob": "**/*.demo",
     "severity": "warn", "overridable": True, "message": "Track TODOs in the issue tracker."},
]}
PACK = {"stack": "demo", "files": ["**/*.demo"], "exclude": ["**/generated/**"], "lint": None}


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd)] + list(args), check=True, capture_output=True)


class GuardHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orchid-guard-"))
        self.pack = self.tmp / "packs" / "convention-demo"
        self.pack.mkdir(parents=True)
        (self.pack / "pack.json").write_text(json.dumps(PACK))
        (self.pack / "guard.json").write_text(json.dumps(GUARD))
        self.repo = (self.tmp / "repo")
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        self.repo = Path(os.path.realpath(self.repo))
        self.env = dict(os.environ, ORCHID_PACKS=str(self.tmp / "packs"), ORCHID_PYTHON=sys.executable)
        self.env.pop("ORCHID_STATE_DIR", None)
        self.env["XDG_STATE_HOME"] = str(self.tmp / "user-state")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_hook(self, payload, env=None, timeout=60):
        proc = subprocess.run([BASH, str(HOOK), "guard"], input=json.dumps(payload), capture_output=True,
                              text=True, env=env or self.env, timeout=timeout)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def write(self, path, content, session="s1", tool="Write"):
        ti = {"file_path": str(self.repo / path)}
        if tool == "Write":
            ti["content"] = content
        elif tool == "Edit":
            ti.update(old_string="x", new_string=content)
        else:
            ti["edits"] = [{"old_string": "a", "new_string": c} for c in content]
        return self.run_hook({"session_id": session, "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                              "tool_name": tool, "tool_input": ti})

    @staticmethod
    def decision(out):
        return out.get("hookSpecificOutput", {}).get("permissionDecision")

    @staticmethod
    def reason(out):
        h = out.get("hookSpecificOutput", {})
        return h.get("permissionDecisionReason") or h.get("additionalContext") or ""


class GuardTest(GuardHarness):
    def test_a_marker_on_the_line_above_excludes_one_line(self):
        self.assertEqual(self.write("a.demo", "// allow-next: naming\nlet Foo = 1\n"), {})
        out = self.write("a.demo", "// allow-next: naming\nlet Foo = 1\nlet Foo = 2\n")
        self.assertIn("(line 3)", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_marker_does_not_reach_into_a_separate_edit(self):
        out = self.write("a.demo", ["// allow-next: naming", "let Foo = 1"], tool="MultiEdit")
        self.assertEqual(self.decision(out), "deny")
        self.assertIn("(inserted line 2)", self.reason(out))

    def test_a_marker_does_not_reach_across_a_patch_context_line(self):
        def patch(*between):
            body = "\n".join(["+// allow-next: naming", *between, "+let Foo = 1"])
            text = f"*** Begin Patch\n*** Update File: a.demo\n@@\n old\n{body}\n*** End Patch"
            return self.run_hook({"session_id": f"s-{between}", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                                  "tool_name": "apply_patch", "tool_input": {"input": text}})
        for between in ([" unchanged"], [""], ["@@"], ["@@ func b"]):
            self.assertEqual(self.decision(patch(*between)), "deny", between)
        self.assertEqual(patch(), {})
        self.assertEqual(patch("-removed"), {})

    def test_clean_write_is_silent(self):
        self.assertEqual(self.write("src/a.demo", "let bar = 1\n"), {})

    def test_uncovered_file_is_silent(self):
        self.assertEqual(self.write("src/a.txt", "let Foo = 1\n"), {})
        self.assertEqual(self.write("src/generated/a.demo", "let Foo = 1\n"), {})

    def test_reports_every_rule_nonoverridable_first(self):
        out = self.write("src/Domain/a.demo", "import UIKit\nlet Foo = 1\nlet secret = \"x\"\n// TODO\n")
        self.assertEqual(self.decision(out), "deny")
        r = self.reason(out)
        for rid in ("demo-naming-001", "demo-security-001", "demo-layering-001", "demo-style-001"):
            self.assertIn(rid, r)
        self.assertLess(r.index("demo-security-001"), r.index("demo-layering-001"))
        self.assertLess(r.index("demo-security-001"), r.index("demo-naming-001"))
        self.assertIn("NON-OVERRIDABLE demo-security-001 (line 3)", r)
        self.assertIn("Also, non-blocking", r)

    def test_two_strikes_then_ask_then_clean_resets(self):
        decisions = [self.decision(self.write("src/a.demo", "let Foo = 1\n")) for _ in range(4)]
        self.assertEqual(decisions, ["deny", "deny", "ask", "ask"])
        self.assertEqual(self.write("src/a.demo", "let bar = 1\n"), {})
        self.assertEqual(self.decision(self.write("src/a.demo", "let Foo = 1\n")), "deny")

    def test_strikes_are_per_file_and_session(self):
        for _ in range(2):
            self.write("src/a.demo", "let Foo = 1\n")
        self.assertEqual(self.decision(self.write("src/b.demo", "let Foo = 1\n")), "deny")
        self.assertEqual(self.decision(self.write("src/a.demo", "let Foo = 1\n", session="s2")), "deny")
        self.assertEqual(self.decision(self.write("src/a.demo", "let Foo = 1\n")), "ask")

    def test_malformed_strikes_and_notices_count_as_empty(self):
        state = self.repo / ".git" / "orchid-convention"
        state.mkdir(parents=True, exist_ok=True)
        for strikes in ({"s1": None}, {"s1": {"files": None}}, {"s1": {"files": {"src/a.demo": None}}},
                        {"s1": {"files": {"src/a.demo": {"demo-naming-001": "two"}}}}):
            with self.subTest(strikes=strikes):
                (state / "guard-strikes.json").write_text(json.dumps(strikes))
                (state / "notices.json").write_text('{"s1": null}')
                out = self.write("src/a.demo", "let Foo = 1\n")
                self.assertEqual(self.decision(out), "deny")
                self.assertNotIn("failed", out.get("systemMessage", ""))
                self.assertEqual(self.write("src/a.demo", "let bar = 1\n"), {})

    def test_nonoverridable_never_escalates(self):
        for _ in range(6):
            out = self.write("src/a.demo", "let Foo = 1\nlet secret = \"x\"\n")
            self.assertEqual(self.decision(out), "deny")

    def test_state_lives_in_git_dir_not_work_tree(self):
        self.write("src/a.demo", "let Foo = 1\n")
        self.assertTrue((self.repo / ".git" / "orchid-convention" / "guard-strikes.json").exists())
        status = subprocess.run(["git", "-C", str(self.repo), "status", "--porcelain"],
                                capture_output=True, text=True).stdout
        self.assertEqual(status, "")

    def test_warn_only_gives_context_without_decision(self):
        out = self.write("src/a.demo", "// TODO later\n")
        self.assertIsNone(self.decision(out))
        self.assertIn("demo-style-001", out["hookSpecificOutput"]["additionalContext"])

    def test_exclusions(self):
        self.assertEqual(self.write("src/a.demo", "// let secret = \"x\"\n"), {})
        self.assertEqual(self.write("src/Mock/a.demo", "let secret = \"x\"\n"), {})
        self.assertEqual(self.decision(self.write("src/a.demo", "// secret = \"x\"\nsecret = \"y\"\n")), "deny")

    def test_edit_and_multiedit_fragments(self):
        out = self.write("src/a.demo", "let Foo = 1\n", tool="Edit")
        self.assertIn("inserted line 1", self.reason(out))
        out = self.write("src/b.demo", ["let ok = 1", "let Foo = 2"], tool="MultiEdit")
        self.assertEqual(self.decision(out), "deny")

    def test_repo_override_skips_overridable_and_refuses_nonoverridable(self):
        conv = self.repo / ".orchid" / "conventions"
        conv.mkdir(parents=True)
        (conv / "demo.md").write_text(
            "# Overrides\n\n## demo-naming-001\noverride: global\nreason: legacy API names\n\n"
            "### `demo-security-001`\noverride: global\nreason: please\n\n"
            "## demo-layering-001\noverride: global\n")
        self.assertEqual(self.write("src/a.demo", "let Foo = 1\n"), {})
        out = self.write("src/Domain/a.demo", "import UIKit\nlet secret = \"x\"\n")
        r = self.reason(out)
        self.assertEqual(self.decision(out), "deny")
        self.assertIn("demo-layering-001", r, "an override without a reason must not be honoured")
        self.assertIn("is not honoured", r)

    def test_codex_apply_patch_multi_file(self):
        patch = ("*** Begin Patch\n*** Add File: src/b.demo\n+let Foo = 2\n"
                 "*** Update File: src/c.demo\n@@\n-old\n+let secret = \"y\"\n"
                 "*** Delete File: src/d.demo\n*** End Patch")
        out = self.run_hook({"session_id": "c1", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                             "tool_name": "apply_patch", "tool_input": {"command": ["apply_patch", patch]}})
        r = self.reason(out)
        self.assertEqual(self.decision(out), "deny")
        self.assertIn("src/b.demo breaks 1", r)
        self.assertIn("src/c.demo breaks 1", r)
        self.assertIn("NON-OVERRIDABLE demo-security-001 (inserted line 1)", r)

    def test_broken_pattern_is_reported_not_passed(self):
        guard = json.loads(json.dumps(GUARD))
        guard["rules"][0]["pattern"] = "Foo("
        (self.pack / "guard.json").write_text(json.dumps(guard))
        out = self.write("src/a.demo", "let Foo = 1\n")
        self.assertIn("demo-naming-001: pattern could not be evaluated", out.get("systemMessage", ""))

    def test_missing_overridable_field_is_reported(self):
        guard = json.loads(json.dumps(GUARD))
        del guard["rules"][1]["overridable"]
        (self.pack / "guard.json").write_text(json.dumps(guard))
        out = self.write("src/a.demo", "let secret = \"x\"\n")
        self.assertIn("demo-security-001: guard.json entry lacks 'overridable'", out.get("systemMessage", ""))

    def test_no_state_means_no_escalation_and_says_so(self):
        plain = Path(tempfile.mkdtemp(prefix="orchid-nogit-", dir=self.tmp))
        payload = {"session_id": "s1", "cwd": str(plain), "tool_name": "Write",
                   "tool_input": {"file_path": str(plain / "a.demo"), "content": "let Foo = 1\n"}}
        for _ in range(4):
            out = self.run_hook(payload)
            self.assertEqual(self.decision(out), "deny")
        self.assertIn("strike counter unavailable", out.get("systemMessage", ""))

    def test_no_packs_is_said_once(self):
        env = dict(self.env, ORCHID_PACKS=str(self.tmp / "empty"))
        out = self.run_hook({"session_id": "s1", "cwd": str(self.repo), "tool_name": "Write",
                             "tool_input": {"file_path": str(self.repo / "a.demo"), "content": "x"}}, env)
        self.assertIn("found no stack pack", out.get("systemMessage", ""))
        again = self.run_hook({"session_id": "s1", "cwd": str(self.repo), "tool_name": "Write",
                               "tool_input": {"file_path": str(self.repo / "a.demo"), "content": "x"}}, env)
        self.assertEqual(again, {})

    def test_garbage_input_is_reported(self):
        proc = subprocess.run([BASH, str(HOOK), "guard"], input="not json", capture_output=True, text=True,
                              env=self.env)
        self.assertIn("was NOT checked", json.loads(proc.stdout)["systemMessage"])

    def test_missing_python_is_reported(self):
        env = dict(self.env, ORCHID_PYTHON="no-such-python3")
        proc = subprocess.run([BASH, str(HOOK), "guard"], input="{}", capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("did not run", json.loads(proc.stdout)["systemMessage"])

    def test_fixture_runner_on_demo_pack(self):
        fx = self.pack / "fixtures"
        fx.mkdir()
        (fx / "demo-security-001.cases").write_text(
            "#> case good: env\n#> path: src/a.demo\nlet secret = env()\n"
            "#> case bad: literal plus Foo\n#> path: src/Domain/a.demo\n"
            "#> expect: demo-security-001 demo-naming-001 demo-layering-001 demo-model-001\n"
            "import UI\nlet Foo = 1\nlet secret = \"x\"\n"
            "#> case bad: as an edit\n#> path: src/a.demo\n#> tool: Edit\n#> expect: demo-style-001\n// TODO\n")
        run = subprocess.run([sys.executable, str(SCRIPTS / "run_fixtures.py"), str(self.pack)],
                             capture_output=True, text=True, env=self.env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("lint or scanner layer, not asserted here: demo-model-001", run.stdout)
        self.assertIn("[codex]", run.stdout)
        self.assertIn("lint none", run.stdout)
        # A fixture that claims a rule the guard does not report must fail the run.
        (fx / "demo-security-001.cases").write_text(
            "#> case bad: wrong claim\n#> path: src/a.demo\n#> expect: demo-naming-001\nlet bar = 1\n")
        run = subprocess.run([sys.executable, str(SCRIPTS / "run_fixtures.py"), str(self.pack)],
                             capture_output=True, text=True, env=self.env)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("missing ['demo-naming-001']", run.stdout)


class LegacyTest(GuardHarness):
    """Edits of old code, in a repo that reports old violations as standing."""

    def setUp(self):
        super().setUp()
        conv = self.repo / ".orchid" / "conventions"
        conv.mkdir(parents=True)
        (conv / "demo.md").write_text("## legacy\nreport: standing\nreason: moving to stores\n")
        (self.repo / "src").mkdir()
        self.old = "let a = 1\nlet x = Foo()\nlet b = 2\n"
        (self.repo / "src" / "a.demo").write_text(self.old)

    def edit(self, old, new, session_id="s1", **extra):
        return self.run_hook({"session_id": session_id, "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                              "tool_name": "Edit", "tool_input": dict(
                                  {"file_path": str(self.repo / "src/a.demo"), "old_string": old, "new_string": new},
                                  **extra)})

    def patch(self, body, session="s1"):
        return self.send_patch(f"*** Update File: src/a.demo\n@@\n{body}", session)

    def send_patch(self, body, session="s1", timeout=60):
        text = f"*** Begin Patch\n{body}*** End Patch"
        return self.run_hook({"session_id": session, "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                              "tool_name": "apply_patch", "tool_input": {"command": text}}, timeout=timeout)

    def test_an_edit_around_an_old_violation_passes(self):
        self.assertEqual(self.edit("let a = 1\nlet x = Foo()\n", "let a = 9\n\tlet x = Foo()\n"), {})
        self.assertEqual(self.write("src/a.demo", self.old.replace("b = 2", "b = 3")), {})
        self.assertEqual(self.patch("-let x = Foo()\n+let a = 9\n+let x = Foo()\n"), {})
        out = self.run_hook({"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
                             "tool_name": "MultiEdit", "tool_input": {
                                 "file_path": str(self.repo / "src/a.demo"),
                                 "edits": [{"old_string": "let a = 1", "new_string": "let a = 2"},
                                           {"old_string": "let x = Foo()", "new_string": "let x = Foo()\nlet c = 3"}]}})
        self.assertEqual(out, {})

    def test_a_new_violation_is_denied(self):
        self.assertEqual(self.decision(self.edit("let b = 2\n", "let b = Foo()\n")), "deny")
        self.assertEqual(self.decision(self.write("src/a.demo", self.old + "let y = Foo()\n")), "deny")
        # The third attempt in a session asks the human instead.
        self.assertEqual(self.decision(self.patch("+let y = Foo()\n")), "ask")
        self.assertEqual(self.decision(self.write("src/new.demo", "let x = Foo()\n")), "deny")

    def test_a_copy_of_an_old_violation_is_denied(self):
        self.assertEqual(self.decision(self.edit("let x = Foo()\n", "let x = Foo()\nlet x = Foo()\n")), "deny")

    def test_replace_all_counts_each_place(self):
        old = "let x = Foo()\n"
        (self.repo / "src" / "a.demo").write_text(old * 2)
        self.assertEqual(self.edit(old, "// note\n" + old, replace_all=True), {})

    def put(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_a_line_that_was_allowed_before_is_not_an_old_violation(self):
        old = "class A: unchecked {}"
        self.put("src/a.demo", old + " // SAFETY: a lock guards it\n")
        out = self.edit(old, old + "\n")
        self.assertEqual(self.decision(out), "deny")
        self.assertIn("demo-concurrency-001 (line 1)", self.reason(out))
        marker = "// allow-next: naming\n"
        self.put("src/a.demo", marker + "let x = Foo()\n")
        self.assertEqual(self.decision(self.edit(marker + "let x = Foo()", "let x = Foo()")), "deny")
        self.assertEqual(self.decision(self.edit(marker, "", session_id="s2")), "deny")
        self.assertEqual(self.decision(self.patch(f"-{marker} let x = Foo()\n", session="s3")), "deny")

    def test_a_line_that_breaks_a_rule_only_in_its_new_folder_is_denied(self):
        self.put("UI/v.demo", "import UIKit\nlet x = Foo()\n")
        body = "@@\n-import UIKit\n+import UIKit\n let x = Foo()\n"
        text = f"*** Begin Patch\n*** Update File: UI/v.demo\n*** Move to: %s/v.demo\n{body}*** End Patch"
        send = lambda folder: self.run_hook({
            "session_id": "s1", "cwd": str(self.repo), "hook_event_name": "PreToolUse", "tool_name": "apply_patch",
            "tool_input": {"command": text % folder}})
        self.assertEqual(send("Other"), {})
        out = send("Domain")
        self.assertEqual(self.decision(out), "deny")
        self.assertNotIn("demo-naming-001", self.reason(out))

    def swift(self):
        self.env["ORCHID_PACKS"] = str(REPO / "plugins" / "convention-swift")
        self.put(".orchid/conventions/swift.md", "## legacy\nreport: standing\nreason: migration\n")

    def test_patch_updates_see_the_previous_update(self):
        self.swift()
        marker = "// swiftlint:disable:next no_shared_singleton"
        self.put("a.swift", marker + "\nlet x = 0\n")
        out = self.send_patch(f"*** Update File: a.swift\n@@\n-{marker}\n let x = 0\n"
                              "*** Update File: ./a.swift\n@@\n-let x = 0\n+let x = Foo.shared\n")
        self.assertEqual(self.decision(out), "deny")

    def test_patch_updates_see_adds_moves_and_deletes(self):
        update = "*** Update File: b.demo\n@@\n-x\n+Foo()\n"
        self.assertEqual(self.send_patch("*** Add File: b.demo\n+// allow-next: naming\n+x\n" + update), {})
        self.put("a.demo", "// allow-next: naming\nx\n")
        self.assertEqual(self.send_patch("*** Update File: a.demo\n*** Move to: b.demo\n@@\n x\n" + update), {})
        self.put("b.demo", "Foo()\n")
        out = self.send_patch("*** Delete File: b.demo\n*** Add File: b.demo\n+Foo()\n")
        self.assertEqual(self.decision(out), "deny")

    def test_patch_from_an_excluded_folder_has_no_old_hits(self):
        self.swift()
        self.put("Pods/a.swift", "print(1)\n")
        out = self.send_patch("*** Update File: Pods/a.swift\n*** Move to: a.swift\n@@\n print(1)\n+// moved\n")
        self.assertEqual(self.decision(out), "deny")

    def test_patch_keeps_leading_pluses(self):
        out = self.send_patch("*** Add File: a.demo\n+++i // Foo()\n")
        self.assertEqual(self.decision(out), "deny")

    def test_patch_large_addition_fits_the_hook_timeout(self):
        self.swift()
        body = "*** Update File: a.swift\n@@\n" + ("+// " + "x" * 70 + "\n") * 80000 + "+print(123)\n"
        self.put("a.swift", "// existing\n")
        self.assertEqual(self.decision(self.send_patch(body, timeout=10)), "deny")

    def test_patch_invalid_bytes_are_distinct_from_the_replacement_character(self):
        (self.repo / "src/a.demo").write_bytes(b"Foo() // \xff\n")
        self.assertEqual(self.decision(self.write("src/a.demo", "Foo() // \ufffd\n")), "deny")
        self.assertEqual(self.patch("+// new comment\n"), {})

    def test_crlf_patch_cannot_bypass_the_guard(self):
        patch = "*** Begin Patch\r\n*** Add File: a.demo\r\n+Foo()\r\n*** End Patch\r\n"
        out = self.run_hook({"cwd": str(self.repo), "session_id": "s1", "tool_name": "apply_patch",
                             "tool_input": {"input": patch}})
        self.assertEqual(self.decision(out), "deny")

    def test_a_patch_inside_the_text_of_a_write_is_only_text(self):
        for newline in ("\n", "\r\n"):
            example = newline.join(["let x = Foo()", 'let doc = """', "*** Begin Patch", "*** Add File: doc.txt", "+x",
                                    "*** End Patch", '"""', ""])
            with self.subTest(newline=newline):
                self.assertEqual(self.decision(self.write("a.demo", example)), "deny")
                self.assertEqual(self.decision(self.write("a.demo", example, tool="Edit")), "deny")
                self.assertEqual(self.decision(self.write("a.demo", [example], tool="MultiEdit")), "deny")

    def test_a_secret_that_moves_to_where_the_rule_applies_is_denied(self):
        move = "*** Update File: src/Mock/a.demo\n*** Move to: src/a.demo\n@@\n secret = \"x\"\n+// moved\n"
        self.put("src/Mock/a.demo", 'secret = "x"\n')
        for settings in ("", "## legacy\nreport: standing\nreason: migration\n"):
            with self.subTest(settings=settings):
                self.put(".orchid/conventions/demo.md", settings)
                out = self.send_patch(move)
                self.assertEqual(self.decision(out), "deny")
                self.assertIn("demo-security-001 (line 1)", self.reason(out))
        self.assertEqual(self.send_patch(move.replace("to: src/a", "to: src/Mock/b"), session="s2"), {})

    def test_many_small_hunks_fit_the_hook_timeout(self):
        # About 540 KB: 60,000 one-line replacements, the last of which adds a violation.
        self.put("src/a.demo", "a\n" * 60000)
        body = "*** Update File: src/a.demo\n" + "@@\n-a\n+b\n" * 59999 + "@@\n-a\n+let x = Foo()\n"
        started = time.monotonic()
        self.assertEqual(self.decision(self.send_patch(body, timeout=20)), "deny")
        self.assertLess(time.monotonic() - started, 5)

    def test_patch_line_endings_match_codex(self):
        sys.path.insert(0, str(SCRIPTS))
        import orchid_common as oc
        sys.path.pop(0)
        # Each result is what `codex --codex-run-as-apply-patch` wrote: a line the patch keeps keeps its
        # own line end, and every other line gets the end of the file's first line.
        swap = "@@\n-a\n+b\n"
        for before, body, after in (
                (b"a", swap, "b\n"), (b"a\r\n", swap, "b\r\n"), (b"a\r\nc", swap, "b\r\nc\r\n"),
                (b"a\r\nc\nd\n", swap, "b\r\nc\nd\n"), (b"a\nc\r\nd\r\n", swap, "b\nc\r\nd\r\n"),
                (b"a\r\nc\nd\n", "@@\n-a\n+b\n+x\n c\n+y\n", "b\r\nx\r\nc\ny\r\nd\n"),
                (b"a\nc\r\nd\r\n", "@@\n c\n-d\n+e\n+f\n", "a\nc\r\ne\nf\n"),
                (b"a\r\nc\nd", "@@\n d\n+z\n", "a\r\nc\nd\r\nz\r\n"),
                (b"a\nc\r\nd\n", "@@\n-c\n+q\n", "a\nq\nd\n"),
                (b"a\r\nc\nd\n", "@@\n+top\n a\n", "top\r\na\r\nc\nd\n"),
                (b"a\rb\nc\n", "@@\n c\n+y\n", "a\rb\nc\ny\r")):
            with self.subTest(before=before, body=body):
                (self.repo / "a.demo").write_bytes(before)
                patch = "*** Begin Patch\n*** Update File: a.demo\n" + body + "*** End Patch"
                w = oc.normalize({"cwd": str(self.repo), "tool_input": patch}).writes[0]
                self.assertEqual(w.rewritten(), (before.decode(), after))

    def test_a_patch_is_judged_where_codex_puts_it(self):
        allowed = "func a() {\n// allow-next: naming\n  mark\n}\n"
        self.put("src/a.demo", allowed + "func b() {\n  mark\n}\n")
        section = "*** Update File: src/a.demo\n@@ func b() {\n+  let y = Foo()\n   mark\n"
        self.assertEqual(self.decision(self.send_patch(section)), "deny")
        self.assertEqual(self.send_patch(section.replace("b()", "a()")), {})
        self.put("src/a.demo", allowed + "  mark\n")
        end = "*** Update File: src/a.demo\n@@\n+  let y = Foo()\n   mark\n*** End of File\n"
        self.assertEqual(self.decision(self.send_patch(end, session="s2")), "deny")
        self.put("src/a.demo", "// allow-next: naming\n")
        self.assertEqual(self.send_patch("*** Update File: src/a.demo\n@@\n+let y = Foo()\n", session="s3"), {})

    def test_a_patch_with_other_spaces_or_quotes_still_finds_its_place(self):
        for old, context in (("let a = 1  ", "let a = 1"), ("\tlet a = 1", "    let a = 1"),
                             ("let a = \u201cb\u201d", 'let a = "b"')):
            with self.subTest(old):
                self.put("src/a.demo", f"{old}\nlet x = Foo()\n")
                self.assertEqual(self.patch(f" {context}\n-let x = Foo()\n+    let x = Foo()\n"), {})

    def test_an_edit_that_does_not_match_the_file_gets_the_strict_check(self):
        self.assertEqual(self.decision(self.edit("not there\nlet x = Foo()\n", "let x = Foo()\n")), "deny")
        self.assertEqual(self.decision(self.patch(" not there\n-let x = Foo()\n+let x = Foo()\n", session="s2")), "deny")
        self.assertEqual(self.decision(self.edit(None, "let x = Foo()\n", session_id="s3")), "deny")

    def test_a_write_to_something_that_is_not_a_file_does_not_wait_for_it(self):
        os.mkfifo(self.repo / "src" / "p.demo")
        self.assertEqual(self.decision(self.write("src/p.demo", "let x = Foo()\n")), "deny")

    def test_security_ignores_the_setting(self):
        line = 'secret = "abc"\n'
        (self.repo / "src" / "a.demo").write_text(line)
        self.assertEqual(self.decision(self.edit(line, "// note\n" + line)), "deny")

    def test_without_the_setting_an_old_violation_in_the_edit_is_denied(self):
        (self.repo / ".orchid" / "conventions" / "demo.md").unlink()
        self.assertEqual(self.decision(self.edit("let a = 1\nlet x = Foo()\n", "let a = 9\nlet x = Foo()\n")), "deny")


if __name__ == "__main__":
    unittest.main()
