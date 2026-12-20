<p align="center"><img src="docs/assets/logo.png" width="80" alt=""></p>

# windvane

**Pick up a coding task where you left it, in Claude Code or Codex.**

windvane records the files you change, the tests you run and the steps still open. Before a long conversation gets compacted, it saves a checkpoint. When work resumes, the assistant gets the checkpoint and your project rules together.

Use either client or switch between them. Both read the same local store. Each session keeps its own place.

The principle: never ask the model to write what the machine can record.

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
- **In Claude Code, also:** each subagent starts with the project rules and the past mistakes for the files its prompt names. Long tool results are trimmed and recognised secrets redacted. A status segment, a band and the `/windvane` pane show the fill and the checkpoint.

| Claude Code | Codex |
|---|---|
| In an interactive session, `compact_now` saves the draft and requests compaction at turn end. windvane can resume the work if Claude Code doesn't. | `compact_now` saves the draft. Codex compacts at its configured limit. For an immediate native summary, type `/compact` after the save. |

![Claude Code saving a checkpoint and resuming after compaction](demo/windvane.gif)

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
