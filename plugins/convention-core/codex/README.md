# Codex adapter

`hooks.json` here is a template for a repository's `.codex/hooks.json`. It runs the same `scripts/hook.sh` layers as Claude Code with `--host codex`. Replace `__ORCHID_CORE__` with the absolute path of an installed `convention-core`; `/convention-setup` does this.

## What is verified

- Input: the layers accept a Codex payload whose `tool_input` carries an `apply_patch` body anywhere (a `command` array, an `input` string, or similar), including multi-file patches with add, update, move and delete. `tests/test_codex.py` and `run_fixtures.py` exercise it with simulated payloads.
- Output: `--host codex` is translated by `orchid_common.respond()`, and the tests pin that translation.
- Live: on 2026-12-24, Codex CLI 0.166 ran a repository's `.codex/hooks.json` with these layers. The model's answers came from a local script, with the tools and settings that Codex uses for `gpt-6.3-astra`; everything else was the real program. This confirmed that:
  1. the config shape, the events `SessionStart`, `PreToolUse`, `PostToolUse` and `Stop`, and the matcher `apply_patch|Edit|Write` work, also when the model calls `apply_patch` from inside its `exec` tool;
  2. the payload carries `session_id`, `cwd` and the patch;
  3. exit status 2 with the reason on stderr denies a tool call (`PreToolUse`), returns the text to the model as an error (`PostToolUse`), and starts another turn with the reason as a message (`Stop`).

## Trust

Codex skips a hook that the user has not trusted, and `codex exec` does not mention it. Trust it once with `/hooks`; a changed command needs it again. Hooks of a linked worktree are read from the main checkout's `.codex/hooks.json`, so one review covers every worktree. The command itself runs in the worktree, where an older branch may not have the script yet.

## Sandbox

Codex's `workspace-write` sandbox keeps `.git` read-only, also for the commands the agent runs. Then the scan's `begin` and `seal` can't save anything in `.git/orchid-convention/`: they exit with status 3 and say so, and the gate lets the turn end unscanned with a note. To scan under that sandbox, start Codex with `ORCHID_STATE_DIR` set to a folder the sandbox may write, such as one in `$TMPDIR`. The hooks then keep their state there, and every command the gate prints starts with that `ORCHID_STATE_DIR='…'`, so the agent's own commands use the same folder.

## What is assumed

1. If the payload has no `session_id`, the layers fall back to `conversation_id`, `thread_id`, then a fixed id; strikes and once-per-session notices then pool across sessions, and the gate checks only the folder the session stops in.
2. A `systemMessage` JSON object on stdout with exit status 0 is shown, not acted on.
3. There is no "ask the human" outcome. Where Claude Code would get `ask` after two denials, Codex gets a denial telling the agent to stop retrying and hand the decision to the user. Non-overridable rules deny either way.

If any assumption is wrong, the fix belongs in `respond()` (one function) and this template, not in the layers.
