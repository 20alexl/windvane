# windvane for Codex CLI

Use the local plugin to keep project rules and checkpoints across chats, hand work between Codex and Claude Code, and search previous sessions. This setup targets **Codex CLI 0.179.0** and Python 3.10 or later. The Python engine uses the standard library. The local server speaks MCP over standard input and output.

## Install

Check `codex --version` and `python --version` in PowerShell or `python3 --version` in Bash. The same Python command must be on the path of the app that runs Codex. Use a clean checkout that stays in place. Choose one installation route. Remove an older manual or `windvane-local` registration before enabling a second copy.

```bash
git clone https://github.com/20alexl/windvane.git windvane
codex plugin marketplace add ./windvane
codex plugin add windvane@windvane
```

Once the marketplace is available on the public branch, the no-clone form is `codex plugin marketplace add 20alexl/windvane` followed by `codex plugin add windvane@windvane`.

### Trust and verify

1. Run `codex plugin list --marketplace windvane --json`. Look for `windvane@windvane` and check that it is enabled.
2. Start Codex in a project. Open `/hooks` in the CLI. Review the commands, Python executable and plugin paths before trusting them. Review changed commands again after an update.
3. Start a **new chat** so the trusted start hook can bind the thread. Ask "Which windvane rules did you receive at startup? Then call windvane memory with operation list_rules." An empty project can have no custom rules.
4. Ask "Save a windvane checkpoint with the handoff summary ‘Continue the parser review' and tell me its task ID." This writes to the shared history. After a successful save, type `/compact` yourself. Ask which checkpoint returned and compare its task ID. To fetch that exact entry, ask for `checkpoint` with operation `restore` and the saved `task_id`.

The six tools are `checkpoint`, `compact_now`, `memory`, `log`, `mine` and `deps`. As in Claude Code, they run without an approval prompt (`default_tools_approval_mode = "approve"`), so `codex exec` and other runs that cannot ask can use them. They read and write only windvane's local store. If the tools appear but the start banner is missing, check hook trust and start another chat before saving. The registered server needs an absolute `project_path` until the hooks bind the project to the thread.

### Update

For a local checkout, run `git -C ./windvane pull --ff-only` from its parent directory. For the Git marketplace registered by owner and repository, use `codex plugin marketplace upgrade windvane` instead. Run `codex plugin add windvane@windvane` again to install the new version. Check the installed version, review the hooks and start a new chat.

## Alternative local snapshot

Use this route to keep the installation independent of changes in a development checkout. Start in the root of that checkout. Check `codex plugin marketplace list` for an existing `windvane-local` before adding one.

### PowerShell on Windows

```powershell
$market = Join-Path $HOME 'windvane-local'
python -m windvane.codex.package "$market"
codex plugin marketplace add "$market"
codex plugin add windvane@windvane-local
```

### Bash on macOS or Linux

```bash
market="$HOME/windvane-local"
python3 -m windvane.codex.package "$market"
codex plugin marketplace add "$market"
codex plugin add windvane@windvane-local
```

Stop on any error. The first command after setting `market` builds a new local directory. It refuses to overwrite an existing directory. If a build fails, delete its partial directory before you try again. The package contains the Python engine, license, Codex manifest, hooks and MCP settings. Installing copies the plugin into Codex's plugin cache, and the plugin commands still read this directory, so keep it. It is a snapshot, so editing the checkout will not update it. To use a new checkout, remove the old registration and build into a new directory.

Follow the trust and verification steps above, using `codex plugin list --marketplace windvane-local --json` and looking for `windvane@windvane-local`.

## Manual setup

Use this route if a local marketplace is unavailable. Keep the checkout at a stable path. From its root, print the registration for your system.

```powershell
python -m windvane.codex.package --manual
```

```bash
python3 -m windvane.codex.package --manual
```

The command prints a block between `# BEGIN windvane` and `# END windvane`. It writes no configuration. Review it, back up your existing configuration and append the block once to the end of `$CODEX_HOME/config.toml`. The default is `~/.codex/config.toml` (`$HOME\.codex\config.toml` in PowerShell). Keep your existing entries. If `[mcp_servers.windvane]` already exists, reconcile that entry first. Avoid duplicating a windvane hook already registered in `hooks.json` or in a different configuration layer.

The block starts the server with `python -m windvane.codex.mcp` on Windows or `python3 -m windvane.codex.mcp` on Unix, with the checkout as its working directory. Its hook commands use an absolute path to `codex/run_hook.py`. Copying the plugin's JSON hooks alone would leave them without `PLUGIN_ROOT`. Run `codex mcp list --json` to check the manual server, then follow the trust and new-chat steps above.

## What runs

The plugin explicitly selects `./codex/hooks.json`. The manual block registers the same eleven events. Keep just one windvane command per event. Other hook providers can run alongside it.

| Event | What windvane does |
|---|---|
| `SessionStart` | Binds the project and shows rules, an available checkpoint and verified recent activity. |
| `UserPromptSubmit` | Records distinct prompts and steers, and supplies relevant reminders. |
| `PreToolUse` | Checks rules and edit targets and offers context for identifiable reads. A matching rule can deny an unattended call. |
| `PermissionRequest` | In explicit autonomy mode, records a passive approval reminder and uses the configured alert command if present. Only the person can answer the request. |
| `PostModelRequest` | Records the latest completed main-thread sample for context reminders. |
| `PostToolUse` | Records supported tool outcomes, including shell commands, patches and MCP calls. |
| `Stop` | Records the latest reply, counts the turn once and keeps the project for the next turn. |
| `SessionEnd` | Ends the session binding. |
| `PreCompact` | Banks a draft when there is enough evidence. |
| `PostCompact` | Resets context pressure tracking. |
| `SubagentStart` | Supplies the child with a brief from the parent. |

If you keep project instructions in `AGENTS.md`, you can add a sentence such as "At a step boundary, save a windvane checkpoint with the next step." This is optional. Setup does not replace project instructions.

## Recent work and file guidance

The start banner can show files from the last session, activity counts, recurring errors, files that repeatedly needed fixes and the last targeted test that passed. It uses cached history and checks the source before showing it. At a workspace root, guidance waits until an edit identifies one project. A missing, changed or archived rollout can leave a gap until the next refresh.

Windvane requests a background refresh at startup and at turn boundaries. The shared `live_mine` interval defaults to 900 seconds, with a minimum of 60 seconds when enabled. A changed rollout can trigger an earlier pass before compaction or at session end. Set `WINDVANE_LIVE_MINE=0` to disable automatic Codex refreshes. Each pass processes up to 12 changed rollouts totalling at most 128 MiB. For a larger file or backlog, ask for `mine` with operation `reindex`.

For a Python patch, the local code index can identify callers and flag imports that appear to be missing. The import check requires a parseable addition or an update with a unique match for each hunk. A move, repeated target or ambiguous change can still receive rule checks. The first explicit read of a local file can show symbols and relevant memories. Windvane also recognizes simple single-file `cat` and `Get-Content` commands. It skips pipelines, wildcards and shell expressions.

When a child starts, it gets the parent's rules and checkpoint. If the parent's session file uniquely links the child to a spawn call, the brief can include past mistakes for files named in that request. Otherwise it stays general.

## Goals and failures

In both clients, a run report can show the last goal update recorded in the current session file. Clearing a goal can leave the previous update in that file. A revert can replace the file. Even an "active" entry describes a past observation. It never enables autonomy, starts a turn counter or causes a halt.

Reports count confirmed failures among the last 100 tool calls. A model request can fail and retry. Even a failed turn can leave a completion record. Windvane cannot reliably identify final model failures from these hooks. Approval reminders carry no command text and never answer the approval prompt. Without a request ID, windvane sends at most one reminder per turn.

## Status and reports

In the desktop app or terminal, ask "Show windvane status for this thread." The `mine` tool's `run_status` operation shows the estimated context fill, checkpoint age, recent reminders and observed response tokens. Use `run_report` to write the Markdown and JSON reports. The separate `status` operation describes the miner.

The context reading measures the current window. Usage adds the input and output tokens reported for distinct responses on the retained branch. Cached input and reasoning are already included. The table numbers observed turns in order. Compaction sizes use the preceding response size and the host's first post-compaction estimate when available. A question mark means the corresponding size was unavailable. Estimates do not count as new responses.

The session sample covers the last 4 MiB of the session file. The project sample adds current Codex peers from the 100 most recent entries in that project's index, skipping the active session, archived files and changed revisions. Reindex to include older entries that have no measured counts. Missing response IDs, incomplete forks and child work can leave gaps. These samples cannot establish the provider's billable total or a dollar price.

## Text actions and optional search

The plugin bundles `$windvane:reference`. Try "Remember that we use the staging dataset", "List the rules", "Enable strict rules here", "Show status", "Export this project", "Preview the legacy import" or "Check semantic setup". The reference uses the six tools and existing commands. Manual installations can use [the same instructions](../codex/skills/reference/SKILL.md). Import reads a legacy store. It does not round-trip the Markdown export.

For history, use `mine` with `operation="search"`. Choose `method="keyword"`, `"hybrid"` (the default) or `"semantic"`. Semantic matching requires the optional dependencies and an explicit opt-in through the shared semantic setting or `WINDVANE_SEMANTIC=1`. It may download model weights when first enabled. Ask for `reindex` after enabling the tier. Windvane generates local vectors from redacted Codex previews and checks the model, file revision and project before using them. A rollback or archive invalidates older matches. With the tier off, hybrid search still uses words. Set `WINDVANE_SEMANTIC=0` to disable it.

## Context reminders

Windvane compares tokens from the latest completed response with the window reported for that model and turn. A cached input token counts once. The session's cumulative billable total never sets a mark. If the counts conflict, the window is missing or the response is over five minutes old, windvane waits for another measurement.

Reminders reach the model after a tool call or at the next prompt. Each mark fires once per cycle. A jump straight to the last call skips earlier reminders. A checkpoint saved for that reading already answers it.

- Codex shares the `early_compaction` percentage from windvane's Claude Code plugin settings. For example, 45% of a 450,000-token limit is 202,500. The environment variable `WINDVANE_EARLY_COMPACTION` takes priority, followed by project settings, plugin settings and user settings. Leave it unset in all four places to skip the mark. The dollar setting needs a per-turn cost that Codex does not supply here.
- The early percentage, heads-up and last call use the estimated native compaction limit as their reference point. The meter still shows tokens used divided by the whole reported window. Windvane respects `headsup_percent`, `last_call_percent` and `output_reserve`. For example, with a 475,000-token window and a 450,000-token limit, the default heads-up is at 374,250 and the last call at 398,000. An optional 40% early mark falls at 180,000.

Windvane reads `model_auto_compact_token_limit` from `$CODEX_HOME/config.toml` (normally `~/.codex/config.toml`) and trusted project layers. It never changes those settings. Python 3.10 can read a simple top-level integer before any tables. Use Python 3.11 or newer for full TOML and project trust settings.

For the usual total-token policy, Codex caps this setting at 90% of the raw window. Windvane estimates that cap from the reported window, assuming the usual 95% usable fraction. Without a configured limit it uses the estimated cap. Model-specific metadata, a different accounting policy, managed settings, CLI profiles and launch overrides can change the actual trigger. One fixed limit can cause early compaction on larger models.

## Checkpoint and budget reminders

Codex and Claude Code share the checkpoint cadence, usage thresholds and stall settings (`stall_turns`, `stall_decay` and `strike_cap`). For each setting, windvane checks the environment first, then the project configuration, the Claude Code plugin options and finally the user configuration.

When a plan step changes from open to complete, windvane waits for the turn to finish before suggesting a save. A closing statement needs supporting work such as an edit or commit. A deliberate save answers the reminder. The fallback runs after `checkpoint_cadence` turns without a save or a finished step, even if Codex supplied no context reading.

When a fresh local usage record reports the percentage, duration and future reset time, windvane can warn once per window and reset. It recognizes five-hour and weekly budgets by duration in either slot. The settings are `budget_five_hour_pct`, `budget_seven_day_pct` and `budget_pct` for other durations. Missing or conflicting data supplies no estimate. A budget warning never starts or schedules another turn.

With autonomy enabled, a run that repeatedly makes no progress gets a warning and then a reminder of its checkpoint and rules. At the configured strike cap, windvane blocks ordinary tool calls. Save a checkpoint, explain the blocker and stop. A person can release the run from the checkout with `python -m windvane.stall release SESSION_ID`, using the windvane session ID in the halt message. Attended runs receive no strike reminders. Prompt wording alone never grants permission.

## Restoring after a rollback

When the local session file identifies a removed turn, automatic restore skips that turn's saves and drafts. Earlier saves can also be identified from a completed windvane checkpoint receipt. A missing event, an unknown fork history or a rollback beyond the available tail cannot prove which save was removed. Windvane leaves the records in history. You can still select a specific task ID or positive history index. Context and budget reminders wait for fresh evidence after a rollback.

Distinct messages can arrive in one turn. Codex does not always supply a separate delivery ID. Windvane treats identical recent messages of the same kind in the same turn as retries. A revised final answer updates the recorded reply without counting a second turn.

## Optional terminal meter

The six windvane tools work without the meter. To use it in the Codex terminal, add this separate provider to your user configuration. Replace the example directory with the absolute path to the checkout that contains the `windvane` Python package. Use `python3` on Unix. If you already have a `[tui]` section, add only the provider setting there.

```toml
[mcp_servers.windvane-status]
command = "python"
args = ["-m", "windvane.codex.statusline"]
cwd = "/absolute/path/to/checkout"
env_vars = ["WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "WINDVANE_EARLY_COMPACTION", "WINDVANE_HEADSUP_PERCENT", "WINDVANE_LAST_CALL_PERCENT", "WINDVANE_OUTPUT_RESERVE"]

[tui]
status_line_provider = { server = "windvane-status", tool = "meter" }
```

Restart the terminal and check `/statusline`. The meter displays the host's latest snapshot. For example, 40,000 of 95,000 tokens displays as 42.1%. The built-in percentage can differ because it discounts a baseline. Immediately after compaction the snapshot can be an estimate. A missing or invalid reading shows `context unknown`. When the thread and project match, the meter can also show checkpoint age and the kinds of reminders windvane last returned. The desktop app can receive the same context reminders. This footer is for the terminal.

To remove the meter, restore your previous provider selection or remove the setting, remove the `windvane-status` server section and restart the terminal.

## Read-only server check

From the checkout, run `python -m windvane.codex.ownership THREAD_ID` with the thread ID from `/status`. By default it checks the existing local Codex proxy. Use `--sock PATH` to choose a specific local control socket. It never resumes a thread or sends a prompt.

`active` and `idle` describe a loaded thread at the instant of the check. `notLoaded` means this server does not list it. A desktop chat can be open on a separate private server. `unknown` means the check could not establish a state. No result reserves a turn or makes it safe to interrupt one.

## Sharing and limits

Use absolute paths for `CODEX_HOME` and `WINDVANE_DIR` if you set them. The hooks run from the working project and the MCP server starts in the installed plugin directory.

- **Store.** Both apps use `~/.windvane` by default. They share project memory, rules, mistakes, indexed history and checkpoints. Each thread has separate recording state. To isolate Codex, set `$env:WINDVANE_DIR = Join-Path $HOME '.windvane-codex'` in PowerShell or `export WINDVANE_DIR="$HOME/.windvane-codex"` in Bash before launching Codex. Start the app from that environment so its hooks and server see the same setting. A separate store starts with its own history. To return to the default, unset the variable in the launching environment and restart.
- **Checkpoints.** Both apps use the same **20 slots** in each project history and in the global history. Each new entry can displace an older one from either app. A fresh Codex chat shows the latest applicable project checkpoint as a labelled handoff. After compaction the session prefers its own save or draft. If neither is available, another session's entry is identified as such. To pick a handoff, ask for `checkpoint` with operation `list` and restore by task ID or a positive list index. Index zero prefers the current session.
- **Compaction.** `compact_now` saves the drafted checkpoint. On success it explains Codex's automatic compaction and, when a recent measurement is available, estimates the remaining tokens. Codex decides when to compact as work continues. For immediate compaction, type `/compact`. Windvane never schedules compaction or sends a continuation prompt in Codex.
- **Recorder.** A shell result without a matching exit code is unknown. Windvane can recover a late completion by call ID and record nested calls exposed at a turn boundary. A missing, conflicting or out-of-range record can leave the draft incomplete. Review the checkpoint before relying on it.
- **History.** Ask for `mine` with operation `reindex`, then `status` and `search` with a distinctive phrase. Mining reads local rollouts under `$CODEX_HOME/sessions`, skips archived and review sessions and checks project ownership. Missing history and incomplete forks limit coverage.
- **Host limits.** Both clients control compaction and how much context a hook can deliver. Sending a manual compact request from a second client can interrupt work or lose input. An experimental fresh context can drop earlier dialogue without producing a summary. Windvane uses neither shortcut. A native compaction can continue a running turn. Once the turn ends, restoration waits for the next turn. The desktop app's private server may be unreachable from a separate client.
- **Tool output.** Windvane redacts and bounds its own replies. It cannot replace other tools' raw output before Codex records it. Neither client supplies the Claude Code plugin's interactive pane or selection capture.
- **Privacy.** Windvane redacts recognized secrets before storing Codex search previews. Its patterns cannot recognize every secret. Original transcripts remain under Codex's control. Archiving does not erase old preview files or memories already saved to the windvane store.

## Remove

For the checkout or Git installation, remove the plugin first. Remove the marketplace only if it is the dedicated one you added for this setup.

```text
codex plugin remove windvane@windvane
codex plugin marketplace remove windvane
```

For the alternative local snapshot, use its marketplace name.

```text
codex plugin remove windvane@windvane-local
codex plugin marketplace remove windvane-local
```

For manual setup, remove only the marked block you added, keeping unrelated settings and hooks. Start a new chat and check `/hooks` and the relevant listing command again. Leave the shared windvane store in place so Claude Code and other projects keep their data.
