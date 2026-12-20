<p align="center"><img src="docs/assets/logo.png" width="80" alt=""></p>

# windvane

**The babysitter for long Claude Code sessions.** windvane watches the context window, steers the session through compaction and keeps the model on task, so a long run carries on without a hand on it.

Without it, keeping a long session on track is a watch: the context fill, the moment to ask for a checkpoint, the moment to compact, whether the work was picked back up, whether the model is still doing what you asked. windvane keeps that watch.

- **It watches the context.** The fill is read on a timer. The model hears about it at an early mark, a heads-up and a last call, so it saves and compacts at the end of a step instead of mid-edit.
- **It compacts at the right point and resumes the work.** A recorder drafts the checkpoint from what the session already did. `compact_now` banks it and compacts at the turn boundary. The rules and the checkpoint ride inside the compacted conversation, and if Claude Code does not pick the work back up by itself, one prompt of windvane's resumes it.
- **It keeps the model on task.** The project rules arrive at every session start and with every subagent. A rule with a detector is checked before a matching command runs. Past mistakes for a file show before it is edited. In an unattended run, turns that make no progress earn strikes, and enough strikes halt the run instead of letting it spin.
- **It guards the door.** Long tool results are trimmed and recognised secrets are redacted before they reach the context.
- **It shows where the session stands.** A status segment, a band, the `/windvane` pane and a token ledger.

The principle: never ask the model to write what the machine can record.

![Claude Code saving a checkpoint and resuming after compaction](demo/windvane.gif)

windvane also runs in **Codex**. Both apps share the same local store, so a new session in either one can pick up the other's checkpoint, and each session gets its own back after a compaction.

## Install

You need Git, Python 3.10 or later and a client with plugin support. Clone once, then run the commands for the clients you use.

```bash
git clone https://github.com/20alexl/windvane.git windvane
```

<table>
<tr><th>Claude Code</th><th>Codex</th></tr>
<tr><td valign="top">

```bash
claude plugin marketplace add ./windvane
claude plugin install windvane@windvane
claude plugin install windvane-keeper@windvane
```

The last command installs an optional helper that reloads windvane if Claude Code unloads it. [Setup and verification](docs/install.md)

</td><td valign="top">

```bash
codex plugin marketplace add ./windvane
codex plugin add windvane@windvane
```

Review windvane's commands in `/hooks`, trust the ones you accept and start a new chat. [Setup and verification](docs/codex.md)

</td></tr>
</table>

**Try a handoff.** After a few edits, ask "Save a checkpoint and tell me its task ID." Open a new chat in the same project, in either client, and ask "Restore that checkpoint by ID. What did we verify, and what's next?"

## What happens automatically

- **At startup**, windvane brings in project rules and the latest relevant checkpoint. A new session can pick up the other client's work. After compaction, the current session's own checkpoint takes priority.
- **Before an edit**, it surfaces mistakes and fixes associated with the file. A matching project rule can warn before a tool runs.
- **As you work**, it updates the checkpoint draft and tracks test results. If a command's outcome is unknown, windvane leaves it unknown.
- **As context fills**, it reminds the assistant to save at a step boundary. The two clients handle compaction differently.

| Claude Code | Codex |
|---|---|
| In an interactive session, `compact_now` saves the draft and requests compaction at turn end. windvane can resume the work if Claude Code doesn't. | `compact_now` saves the draft. Codex compacts at its configured limit. For an immediate native summary, type `/compact` after the save. |

## Things to ask

| You want to… | Try saying… |
|---|---|
| Keep a project convention | "Remember that the fixtures use UTC." |
| Recover a decision | "Search past sessions for why we changed the parser." |
| Review progress | "Show the latest checkpoint and the last test result." |
| Check a risky change | "What depends on this file?" |

In Claude Code, open `/windvane` for the project pane or `/windvane-cost` for usage. In Codex, ask for windvane status or use `$windvane:reference`.

## Your data

Checkpoints, memory and session indexes live in `~/.windvane` by default. The core engine uses the Python standard library. Semantic search is optional and can download a model. Rules and recalled material become part of the context your coding client sends to its model. [Storage, privacy and controls](docs/reference.md#data-and-privacy)

## Guides

- [Tools, commands and unattended runs](docs/reference.md)
- [Claude Code settings and rule packs](docs/configuration.md) · [Codex features and limits](docs/codex.md)
- [How checkpointing works](docs/how-it-works.md) · [Architecture diagram](docs/assets/architecture.svg)
- [Troubleshooting](docs/troubleshooting.md) · [Import an older store](docs/install.md#import-an-existing-store)
