# Windvane reference

## Tools

Claude Code exposes these tools in interactive sessions. Codex connects to the same engine over MCP. Each tool accepts an optional `project_path`. Tools normally use the project bound to the current session.

| Tool | Operations | When to use it |
|---|---|---|
| `checkpoint` | `save`, `list`, `restore` | Save the recorder's draft, correct individual fields or choose a handoff. |
| `compact_now` | No operation argument | Save at a step boundary. The client determines what happens next. |
| `memory` | `remember`, `recall`, `recent`, `search`, `forget`, `modify`, `delete`, `promote`, `archive`, `archive_search`, `restore` | Manage project knowledge. Use an entry ID to change a single fact. `forget` clears project memory. |
| `memory` | `add_rule`, `list_rules`, `set_detector`, `list_mistakes`, `acknowledge_mistake` | Review the rules, attach a check or acknowledge a known issue. |
| `log` | `mistake`, `decision` | Record a missed error and its fix, or a choice and its rationale. |
| `mine` | `search`, `decisions`, `errors`, `struggles`, `replay`, `timeline` | Find a conversation, a recurring problem or a discussion about a file. |
| `mine` | `run_status`, `run_report`, `status`, `reindex` | Inspect the run, write a report, check indexing or rebuild history. |
| `deps` | `map`, `impact` | Locate symbols and check the effect of a proposed change. |

### Choosing a checkpoint

Each project retains its last 20 deliberate saves across both clients. Automatic drafts can update the latest handoff without displacing a deliberate save from that history. A fresh chat can start from another client's handoff. After compaction, windvane first looks for the current session's own record. It skips known discarded work. A fallback from a different session is labelled.

Ask for `checkpoint` with `operation="list"` to see the choices. Restore by `task_id` for an exact handoff. Zero or an omitted index prefers the current session. Positive indexes select entries in the list. If a deliberate save reports that the index was unavailable, keep any returned task ID and save again before compacting. See [checkpoint recovery](troubleshooting.md#a-checkpoint-did-not-reach-its-restore-index).

The [recorder](how-it-works.md#the-recorder) uses the task list, edits, commits, test results, previous checkpoint and conversation when available. A save with no fields accepts its draft. Supply fields such as `handoff_summary` and `pending_steps` when the next person needs details the recorder could miss.

### Compaction and continuation

In interactive Claude Code, the status display samples context every ten seconds. A successful `compact_now` asks Claude Code to compact at turn end. A plain save leaves the timing alone. Windvane places the rules and checkpoint after the summary. If the user has not typed and Claude Code has not resumed within five seconds, windvane can send one prompt to continue from the saved step. Disable that prompt with `continue_after_compact`.

In Codex, `compact_now` saves the checkpoint and explains how to run `/compact`. Codex controls the native summarizer. The hooks also handle a compaction that starts during a turn. Windvane sends no follow-up prompt to an idle Codex thread. See [Codex reminders](codex.md#context-reminders) and [Claude Code pressure bands](how-it-works.md#pressure-bands-and-the-compaction-point).

## Commands and text actions

| Task | Interactive Claude Code | Codex |
|---|---|---|
| Check progress | `/windvane` opens the checkpoint, rules and recent mistakes, and names what windvane last put into the context and when | Ask for windvane status |
| Inspect usage | `/windvane-cost` shows the project ledger | Ask for a run report or enable the [terminal meter](codex.md) |
| Keep a decision | Select transcript text and run `/remember` | Ask to remember a specific fact or log a decision |
| Add strict rules | `/windvane-strict` | Ask for strict rules through `$windvane:reference` |
| Export locally | `/windvane-export` | Ask for a project export |
| Import an older store | `/windvane-import` | Ask for a legacy import preview |

The [Codex reference skill](../codex/skills/reference/SKILL.md) includes the Python commands. The export is Markdown for reading. Import migrates a claude-engram store, the predecessor to windvane. The [migration guide](install.md#import-an-existing-store) explains source selection, preview and merge behavior.

## Project rules and unattended runs

Rules, mistakes, decisions and discoveries belong to a project. Rules at a workspace root apply beneath it. A manual change that conflicts with another session's update can return `Not saved`. Read the latest entry before retrying.

The default pack seeds once per eligible project. It includes checks for destructive commands, outbound actions and killing a process by name. The strict tier adds style and workflow rules. Set `default_rules` to false to skip automatic seeding. A detector can match tool names, commands, file paths or input. A rule without one is guidance. See [rule pack commands and detector fields](configuration.md#rule-pack-commands).

With explicit autonomy enabled, a detector marked for unattended denial can block a matching call. Repeated turns with no recorded effect can produce strikes and eventually halt ordinary tools. The default is three such turns per strike, five productive turns to remove a strike and three strikes to halt. A person can release a run from the checkout with `python -m windvane.stall release SESSION_ID`.

An active Claude Code goal can also enable unattended behavior. A goal update found in Codex history cannot do that. If you set `alert_command`, the command receives a short notice when the host supplies the relevant event. It receives a quoted argument in place of `{message}` or a line on standard input. An empty setting sends nothing.

A headless `claude -p` run uses the [classic command hooks](how-it-works.md#what-runs-headless). The interactive tools and displays require the Claude Code hooks module. A status line script can supply context readings with `python -m windvane.pressure statusline`. Otherwise the checkpoint reminder falls back to the turn count.

## Data and privacy

Windvane reads the session records, project files and Git state needed to draft checkpoints, check rules, search history and describe changes. Claude Code's bridge also reads hook configuration and installed plugin metadata to decide when another hook needs to run. Codex reads local session files under `$CODEX_HOME/sessions`.

The default store is `~/.windvane`. Set `WINDVANE_DIR` to select another one.

| Location in the store | Contents |
|---|---|
| `manifest.json` | Project paths and the directory assigned to each project |
| `projects/<hash>/` | Memory, checkpoints, history, search indexes and run reports |
| `checkpoints/` | Global history and checkpoint files by task ID |
| `sessions/` | Session state, usage readings and restore markers |
| `shown/` | Which memory IDs were shown and what happened afterward |
| `config.json` | User defaults |

Project settings belong in `.windvane/config.json`. A requested export writes to `.windvane/export/` by default. Set `run_reports_in_project` to write reports under `.windvane/runs/`. Claude Code's optional `structure` setting can create missing project instructions and working notes. The Codex adapter skips that scaffold.

### Processes and network access

- Hooks run Python from the plugin. They use a local daemon for repeated requests and a background miner to update indexes. The daemon accepts authenticated requests over loopback. The engine can also run directly. See [the bridge](how-it-works.md#the-bridge-and-the-census) and [daemon](how-it-works.md#the-daemon).
- Rules, recalled memories and checkpoints become part of the client's conversation. The client can send them to its model provider. Review the material you save, especially when sharing a store across projects.
- Interactive Claude Code can trim tool results and redact recognized secrets before storage. Codex limits windvane's own replies. Neither approach guarantees that every secret is caught. Original Codex transcripts remain under Codex's control.
- Optional semantic search uses a local encoder. Installing packages and fetching model weights can access the network. A configured alert command can also forward a message to another service. Review the command before enabling it.

For hook timing and the complete event list see [Claude Code internals](how-it-works.md#the-hook-events) and [Codex events](codex.md#what-runs). See [configuration](configuration.md) for settings, defaults and environment overrides.
