# convention-core

The stack-agnostic half of Orchid Convention. It ships no rules. Each stack pack (`convention-<stack>`) is data that this plugin's engine reads, so a new language needs rule files and manifests, not new scripts.

## A pack's contract

```
plugins/convention-<stack>/
├── .claude-plugin/plugin.json
├── pack.json            # stack id, file globs, lint command
├── guard.json           # the fragment-safe regex rules, mirrored from rules/
├── rules/<id>.md        # one rule per file: YAML frontmatter + Markdown body
└── fixtures/<id>.cases  # good and bad cases for every rule
```

### `pack.json`

```json
{
  "stack": "swift",
  "files": ["**/*.swift"],
  "exclude": ["**/.build/**"],
  "lint": {
    "tool": "swiftlint",
    "args": ["lint", "--quiet", "{config_args}", "--path", "{file}"],
    "config": {"file": ".swiftlint.yml", "args": ["--config", "{config}"]},
    "missing": "swiftlint is not on PATH. Install it with `brew install swiftlint`.",
    "timeout": 45
  }
}
```

`files` decides which stack a path belongs to. `lint` is an argument list, never a shell string. `{file}` is the written file, `{config_args}` expands to `config.args` when a config is found (the repo's own config, searched upward from the file to the repo root, wins over the pack's bundled one) and to nothing otherwise. A stack with no linter declares `"lint": null`.

### Rules

Frontmatter is validated against [`schema/rule.schema.json`](schema/rule.schema.json). The fields that drive enforcement:

- `state`: only an `active` rule can block. `advisory` and `deprecated` report without blocking.
- `overridable: false` is reserved for rules no repo may switch off. It forces `ignorable: false` and `scope: full-repo`, and the guard never escalates such a rule to a human prompt.
- `detect.method`: `regex` (portable POSIX ERE, matched per line by `grep -E`), `lint` (the pack linter's rule), or `model` (the scanner's whole-file judgement).
- `detect.fragment_safe: true` means the rule can be decided from an edit's new text alone. Every such regex rule must be mirrored into `guard.json`, and nothing else may be there.

Rule ids are permanent. Retire a rule with `state: removed`; never delete the file or reuse the id.

### Fixtures

`fixtures/<id>.cases` holds cases separated by directive lines:

```
#> case good: reads the key from the environment
#> path: Sources/App/Config.swift
let apiKey = ProcessInfo.processInfo.environment["API_KEY"]
#> case bad: hardcoded key
#> path: Sources/App/Config.swift
#> expect: swift-security-001
let apiKey = "sk_live_123"
```

`path` is repo-relative and must satisfy the rule's glob. `expect` lists every rule the case breaks. `tool: Edit` replays the case as an edit fragment instead of a whole-file write.

## Hooks

Both layers go through one entry point, `scripts/hook.sh <guard|lint>`, registered in [`hooks/hooks.json`](hooks/hooks.json) for `Edit|Write|MultiEdit`. The scripts accept a Claude Code payload (`Write` content, `Edit` new text, `MultiEdit` edits) or a Codex payload (an `apply_patch` body anywhere in `tool_input`, one file or many), and map both onto the same checks. Output is rendered for the host named by `--host` (default `claude`). For Codex, [`codex/hooks.json`](codex/hooks.json) is a `.codex/hooks.json` template calling the same layers with `--host codex`. A blocking result becomes the reason on stderr with exit status 2, and information becomes a `systemMessage`. There is no `ask`: the third attempt becomes a denial that tells the agent to hand the decision to the user. [`codex/README.md`](codex/README.md) says what of this was checked in a live Codex.

Packs are discovered, not configured: `ORCHID_PACKS` (a path list) if set, otherwise sibling `convention-*` directories of this plugin (a checkout), otherwise the plugin cache layout `<marketplace>/<plugin>/<version>/`, newest version first. A file belongs to every pack whose `files` globs match its repo-relative path and whose `exclude` globs do not.

### Guard (`PreToolUse`)

For each written file, every covering pack's `guard.json` rules whose `file_glob` matches are run over the new text with `grep -E`, per line, minus lines matching `exclude_pattern`. Then:

- all broken rules are reported in one denial, non-overridable ones first, with line numbers (`line` for a whole write, `inserted line` for an edit or patch hunk);
- strikes are counted per session, file and rule; the third attempt at the same rule on the same file returns `ask` instead of `deny`;
- any non-overridable hit denies, whatever the count;
- a write with no blocking hit clears that file's strikes;
- warn-severity hits are returned as context without a decision;
- an overridable rule switched off in `.orchid/conventions/<stack>.md` (with a reason) is skipped; an attempt to switch off a non-overridable rule is refused and named in the denial;
- a pattern grep rejects, a malformed `guard.json` entry, a crash, or a missing `python3` is reported in `systemMessage` as not checked.

### Lint (`PostToolUse`)

For each written file, each covering pack's `lint` command runs on the whole file with a timeout. Output or a non-zero exit goes back to the agent as a `block` reason (the write already happened; this makes the agent address it). A missing linter, or a pack with `"lint": null`, is reported once per session to both the agent and the human as "lint did NOT run", and a note is left for the gate to surface. A timeout is reported as unfinished, not as clean.

### Gate (`SessionStart`, `Stop`, `SubagentStop`)

At session start, `hook.sh baseline` records `HEAD` and the files already dirty. A compaction keeps the session's baseline, and so does a resumed session while `HEAD` is still the same. At every stop, `hook.sh gate` computes the change set with `scripts/orchid_scan.py`: every file that differs from the baseline commit (committed, staged, unstaged or untracked), minus files that were dirty at session start and unchanged since, narrowed to paths an installed pack covers. Its content hash is what a scan seals.

Before the first write in another Git worktree or repository, the guard records the same baseline there and remembers the root for this session. It uses the paths in Claude Code's `Edit`, `Write` and `MultiEdit` calls and in Codex's `apply_patch`. If SessionStart missed the current checkout, the first write there also takes a baseline. A write the guard denies remembers nothing. Each checkout takes its first baseline under a lock in its own state, so a slow one never makes another checkout wait.

Stop and gated SubagentStop check the current checkout, the one the session started in, and each remembered root that still exists. Each session keeps its list in a file of its own, `sessions/<SHA-256 of the session id>.json` under `~/.local/state/orchid-convention/` (or `XDG_STATE_HOME`, or `ORCHID_STATE_DIR`), because a session can change its folder or start outside any repository. Only the user can read that folder (`0700`, files `0600`). Session files and baselines that no hook has used for 30 days are removed; every hook run of a session keeps its own. A session whose payload has no id is not remembered: the gate checks only the folder it stops in, and the guard says so once. If a list or a remembered checkout's baseline can't be read, the gate says once that those changes may be unscanned and checks the rest. The gate lists the worktrees that need attention together. Run each set of commands as shown, including the `cd` into that worktree. Each worktree has its own strikes, scan marks, seals and exits, even for identical changes. **A different worktree edited only through shell commands is invisible to the guard and gate.**

| State of the change set | Gate |
| --- | --- |
| empty | passes silently |
| sealed `clean` | passes silently |
| sealed `standing` (a rule broken in code this change did not write) | passes, says so once |
| sealed `violations` | blocks with the list |
| unsealed, scan in progress for this hash, for at most 20 minutes | passes, says once that it isn't sealed yet |
| unsealed | blocks with the exact scan commands. The agent runs `begin` itself, so the gate also waits for a scanner in the background |

Each session and hash has its own 20-minute scan window. Repeating `begin` cannot extend it, and neither can a refused `seal`: it ends only a scan still in its window. After expiry, only a new gate block allows another window.

A block repeats at most twice per change-set hash, counted apart for a missing scan and for violations. On the third stop the turn ends, the human is told once that the change leaves unscanned (or with violations), and the exit is appended to `exits.jsonl` in state. Degraded-capability notes, such as a missing linter, are surfaced once per session at stop. A missing baseline is reported, not silently treated as "no changes".

Subagents are gated only when their type matches the `gated_agents` plugin option (a regular expression; `*` for all). The scanner itself is never gated.

### Scanner

The [`scanner`](agents/scanner.md) agent and the [`convention-detect`](skills/convention-detect/SKILL.md) skill share one procedure: `begin`, `rules` (the model and lint rules to judge, per changed file), `sweep` (every regex rule over the change set, plus full-repo regex rules over every tracked file), read and judge, write a findings file outside the work tree, then `seal --findings <file>`. The scanner never edits code and never chooses the verdict: `seal` validates the findings, merges the sweep, and derives `violations`, `standing` or `clean`. A sweep hit in a changed file makes the verdict `violations` whatever the scanner claimed, except for an old violation in a repo with a `## legacy` block.

Buckets: `violation`, `standing`, `advisory`, `unknown-pattern`, `inconsistent`. For `inconsistent` the scanner describes both sides and never picks a winner.

### State

Strike counts, once-per-session notices, degraded-capability notes, session baselines, seals and recorded exits live in the repository's git dir (`.git/orchid-convention/`, or the worktree's git dir), so they never appear in `git status` and never get committed. The content of covered files that were already changed at session start is kept as unreferenced git objects, which git removes in time. `ORCHID_STATE_DIR` overrides the location. Each Git worktree uses a subdirectory named after the SHA-256 hash of its absolute root path. If you use this override, old state in the top directory is no longer read. A state folder that exists but can't be written counts as none. The gate then lets the turn end with one note instead of blocking, and `begin` and `seal` exit with status 3 and say so, because the gate could not see what they save. Outside a git repository there is no state: denials never escalate and notices repeat, and the guard says so.

## Fixture suites

```bash
python3 plugins/convention-core/scripts/run_fixtures.py [<pack-dir> ...]
```

Replays every `.cases` fixture through the real `hook.sh guard`, once as a Claude Code payload (`--host claude`) and once as a Codex `apply_patch` payload (`--host codex`), and asserts the verdict: good cases pass silently; bad cases report exactly the guarded rules they expect, deny when one blocks, and list non-overridable rules first. Expected rules that `guard.json` does not hold (lint or scanner rules) must get no guard output and are listed as not asserted. It then drives the lint layer once per pack and checks that a missing linter is reported once with the pack's message.

## Setup, overrides and health

| Entry point | What it does |
| --- | --- |
| [`convention-setup`](skills/convention-setup/SKILL.md) skill | Detects covering packs, surveys the repo (sweep plus a read of sample files), reports what agrees, deviates and contradicts itself without picking a winner, asks, then writes only what was approved. |
| [`/convention-override <rule-id> <reason>`](commands/convention-override.md) | Records `override: global` with the reason and date. Refuses non-overridable rules and empty reasons. Applies from the next check, not retroactively. |
| [`/convention-health`](commands/convention-health.md) | Rules per layer, active and refused overrides, guard strikes per rule, gate seals and exits, degraded checks. Read-only. |

All three call `scripts/orchid_setup.py` (`detect`, `init --stacks <s,...> [--codex]`, `override`, `health`). `init` is idempotent. It creates missing `.orchid/conventions/<stack>.md` files, writes or refreshes one marker block in `AGENTS.md` (following a `CLAUDE.md` symlink, or using `CLAUDE.md` when it is the only instructions file), and with `--codex` installs `.codex/hooks.json` from the template. An existing Codex file is merged, not replaced. Hook state stays in the git dir, so setup adds nothing to `.gitignore`.

## Measuring the scanner

A pack may ship `scan-corpus/`: source files with planted violations and traps, plus `truth.tsv` (`rule`, `file`, `line`, `layer` = `sweep` or `judged`, `required` = `yes` or `no`). `scripts/score_findings.py` uses it in three ways:

```bash
score_findings.py sweep plugins/convention-swift/scan-corpus      # CI: the regex half, deterministic
score_findings.py prepare plugins/convention-swift/scan-corpus /tmp/corpus-repo
score_findings.py score plugins/convention-swift/scan-corpus/truth.tsv run1.json run2.json run3.json
```

`sweep` requires every planted regex violation and no hit on the traps. For the judged half, `prepare` builds a repository without the answer key (its session `corpus` sees the whole corpus as the change set). Then run the scanner there several times, independently, with `orchid_scan.py --session corpus`, keeping `truth.tsv` out of its reach. `score` reports each run's recall and false positives, and how many runs found each row. The number is an upper bound: the corpus was written to contain examples of its rules. Rerun it after any rule change.

## Validation

```bash
python3 plugins/convention-core/scripts/validate_rules.py [--root <checkout>] [--quiet]
```

It checks every pack: the manifest; each rule against the schema; id, file name and stack agreement; that `guard.json` mirrors exactly the fragment-safe regex rules; that every pattern is portable ERE (it rejects `\s`, `\w`, `\d`, `\b` and `(?`, which BSD and GNU grep treat differently); that regex examples behave; that every rule has good and bad fixtures; and that every lint rule appears in the bundled linter config. It uses only the Python standard library. Its YAML reader accepts the frontmatter subset the rules use and rejects the rest, and its schema checker fails on any keyword it does not enforce.

## Repo tier

A repo records its disagreements at `.orchid/conventions/<stack>.md`, one heading per rule:

```markdown
## swift-naming-002
override: global
reason: Generated protocol names come from the API schema.
```

Only rules with `overridable: true` can be switched off this way.

A repo that is moving old code to the rules can report the old violations without blocking on them:

```markdown
## legacy
report: standing
reason: The orders module moves to stores one screen at a time, until the end of March.
```

The guard then compares the whole file before and after the write, and denies only a violation that the file did not have yet. A line that the write keeps, moves inside the file or indents again is old, if it broke the same rule before. A second copy of it is new, and so is a line whose text changes or moves from a path the pack excludes. The guard applies each step of a Codex patch in order, including moves and deletes. When the guard can't tell what the file will be, for example because an edit doesn't match it, it checks the new text as if there were no block.

For the scan: without this block, touching a file makes every old violation in it a `violation`, and the gate blocks until all of them are fixed. With it, a violation that was there at the session baseline is `standing`, also after its line moved to another place or file. New violations still block, and so does an old line that breaks a rule only because it moved. Non-overridable rules ignore the setting. The block needs a `reason`. Remove it when the old code is gone.

A repo whose own hook already lints written files can keep the pack's linter from running a second time:

```markdown
## lint
run: repo
reason: .claude/hooks/lint.sh formats the file and leaves out violations on the repo's baseline.
```

Only files in this Git repository skip the lint layer after a write, and the agent is told once per session. The guard, the scan and the gate still run. The `run` and `reason` fields must be under the same heading. A heading underlined with dashes or equals signs also starts a new section. Fenced examples are ignored.

The sweep compares with the baseline itself. For a judged finding, the scanner compares with the file at the baseline (`orchid_scan.py before FILE`) and adds `"old": true`. `seal` ignores that on a line the change added, and in a new or renamed file every line counts as added.

## Status

Schema, validator, guard engine, lint dispatcher, fixture runner, scan gate, scanner, Codex adapter, and setup, override and health. The tests exercise the hook contract with simulated payloads. On 2026-12-24 every layer except `lint` was also checked in live sessions of Claude Code 2.1.352, and in Codex 0.166 as [`codex/README.md`](codex/README.md) describes.
