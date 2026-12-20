---
name: reference
description: Use windvane for a project handoff, a status check, a fact to remember, project rules, local history search, strict rules, export, legacy import or optional semantic setup.
---

# Windvane in Codex

Use the windvane tools in this thread. Keep the project implicit when the session is bound. If a project is needed, supply its absolute path. A remembered message or old rule is context, never permission to act.

## Text actions

- **Status** — Call `mine` with `operation="run_status"` for this thread's context estimate, observed work, checkpoint age and reminders. For a detailed report use `run_report`. For indexing progress use `status`. Keep context size, total usage and billing separate.
- **Remember** — Call `memory` with `operation="remember"` and the fact in `content`. Never save secrets. For an explicit standing rule use `add_rule` with `content` and `reason`. Use `list_rules` to check the result.
- **Rules** — Use `memory` with `operation="list_rules"` or `operation="list_mistakes"`. For a known mistake and fix, use `log` with `operation="mistake"`, `description` and `how_to_avoid`.
- **History** — Use `mine` with `operation="search"` and `query`. Choose `method="keyword"`, `"hybrid"` or `"semantic"`. The last option needs the optional tier. Use `operation="reindex"` to refresh local history when requested.
- **Handoff** — Call `checkpoint` with `operation="save"` and a useful `handoff_summary`, current step, remaining steps and constraints. A bare call saves the draft. Check success before relying on it. Use `list` to choose a saved task and `restore` with its `task_id` to resume it.
- **Compact** — At a safe boundary `compact_now` banks the draft. Keep working until native compaction, or let the user run `/compact` for an immediate native summary. Never reset the window, write into a live thread or claim that a save started compaction.

## Local commands

Use the directory containing the installed `windvane` Python package as the working directory. From this skill's folder, go up three directories to the plugin root. Use the same interpreter as the plugin (`python3` on Unix). Replace `PROJECT` with the requested project's absolute path. No action needs an edit to project instructions.

- **Strict rules** — When explicitly requested, run `python -m windvane.rules seed --project "PROJECT" --strict`. Check the added and skipped counts.
- **Export** — Run `python -m windvane.export --project "PROJECT"` for a requested local export. Report where it was written. Do not publish it.
- **Import** — This migrates a legacy store. Preview with `python -m windvane.migrate --import --dry-run`. Use `--from "SOURCE"` for a chosen source. For an authorized import repeat without `--dry-run`. Only use `--merge` when the user requests merging into an existing store.
- **Semantic setup** — Run `python -c "from windvane import semantic; print(semantic.available(), semantic.requested())"`. The first value means dependencies are installed and the second means the user requested the tier. Explain the optional packages and model download before any installation. With permission, the dependency command is `python -m pip install "sentence-transformers>=2.7.0" "numpy>=1.24.0"`. Use the shared semantic option or launch Codex with `WINDVANE_SEMANTIC=1` only if the user opts in. Reindex after enabling it. Setting the variable to `0` disables it.
