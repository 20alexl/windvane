# windvane for Codex CLI

Use the local plugin to keep project rules and checkpoints across chats, hand work between Codex and Claude Code, and search previous sessions. This setup targets **Codex CLI 0.179.0** and Python 3.10 or later. The Python engine uses the standard library. The local server speaks MCP over standard input and output.

## Install the local plugin

Start in the root of a trusted windvane checkout containing this guide. Check `codex --version` and `python --version` in PowerShell or `python3 --version` in Bash. The same Python command must be on the path of the app that runs Codex.

Choose **one** setup. If you already registered windvane manually, remove that registration before enabling the plugin. Leave unrelated hooks and servers in place. Check `codex plugin marketplace list` for an existing `windvane-local` before adding one.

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

### Trust and verify

1. Run `codex plugin list --marketplace windvane-local --json`. Look for `windvane@windvane-local` among the installed plugins and check that it is enabled.
2. Start Codex in the project you want to work on. Open `/hooks` in the CLI. Review the commands from windvane, including the Python executable and the plugin path, before trusting them. An installed plugin can have untrusted hooks. Review changed commands again after an update.
3. Start a **new chat** so the trusted start hook can bind the thread to the project. Ask “Which windvane rules did you receive at startup? Then call windvane memory with operation list_rules.” A project with rules should show them. An empty project can have no custom rules.
4. Ask “Save a windvane checkpoint with the handoff summary ‘Continue the parser review’ and tell me its task ID.” This writes to the shared history. After a successful save, type `/compact` yourself. Ask which checkpoint returned and compare its task ID. To fetch that exact entry, ask for `checkpoint` with operation `restore` and the saved `task_id`.

The six tools are `checkpoint`, `compact_now`, `memory`, `log`, `mine` and `deps`. If the tools appear but the start banner is missing, check hook trust and start another chat before saving. The registered server needs an absolute `project_path` until the hooks bind the project to the thread.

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

The plugin explicitly selects `./codex/hooks.json`. The manual block registers the same nine events. Keep just one windvane command per event. Other hook providers can run alongside it.

| Event | What windvane does |
|---|---|
| `SessionStart` | Binds the project and shows rules and an available checkpoint. |
| `UserPromptSubmit` | Records the prompt and supplies relevant reminders. |
| `PreToolUse` | Checks rules and edit targets. A matching rule can deny an unattended call. |
| `PostToolUse` | Records supported tool outcomes, including shell commands, patches and MCP calls. |
| `Stop` | Records the last reply and keeps the project for the next turn. |
| `SessionEnd` | Ends the session binding. |
| `PreCompact` | Banks a draft when there is enough evidence. |
| `PostCompact` | Resets context pressure tracking. |
| `SubagentStart` | Supplies the child with a brief from the parent. |

If you keep project instructions in `AGENTS.md`, you can add a sentence such as “At a step boundary, save a windvane checkpoint with the next step.” This is optional. Setup does not replace project instructions.

## Sharing and limits

Use absolute paths for `CODEX_HOME` and `WINDVANE_DIR` if you set them. The hooks run from the working project and the MCP server starts in the installed plugin directory.

- **Store.** Both apps use `~/.windvane` by default. They share project memory, rules, mistakes, indexed history and checkpoints. Each thread has separate recording state. To isolate Codex, set `$env:WINDVANE_DIR = Join-Path $HOME '.windvane-codex'` in PowerShell or `export WINDVANE_DIR="$HOME/.windvane-codex"` in Bash before launching Codex. Start the app from that environment so its hooks and server see the same setting. A separate store starts with its own history. To return to the default, unset the variable in the launching environment and restart.
- **Checkpoints.** Both apps use the same **20 slots** in each project history and in the global history. Each new entry can displace an older one from either app. A fresh Codex chat shows the latest applicable project checkpoint as a labelled handoff. After compaction the session prefers its own save or draft. If neither is available, another session's entry is identified as such. To pick a handoff, ask for `checkpoint` with operation `list` and restore by task ID or a positive list index. Index zero prefers the current session.
- **Compaction.** `compact_now` saves the drafted checkpoint and asks you to type `/compact`. It cannot schedule a Codex compaction. The fill estimate uses a matching recent response and model window. Windvane omits advice on stale, incomplete or conflicting measurements. The actual automatic threshold is unknown. Claude Code's pane, status segment and automatic step-end compaction are specific to that client.
- **Recorder.** A shell result without a matching exit code is unknown. Missing or delayed rollout records can leave a draft incomplete. Review the checkpoint before relying on it.
- **History.** Ask for `mine` with operation `reindex`, then `status` and `search` with a distinctive phrase. Codex contributes keyword matches to keyword and hybrid search. Semantic-only queries use the existing Claude vector index. Mining reads local rollouts under `$CODEX_HOME/sessions`, skips archived and review sessions and checks project ownership. Missing history and incomplete forks limit coverage.
- **Privacy.** Windvane redacts recognized secrets before storing Codex search previews. Its patterns cannot recognize every secret. Original transcripts remain under Codex's control. Archiving does not erase old preview files or memories already saved to the windvane store.

## Remove

For the local package, remove the plugin first. Remove the marketplace only if it is the dedicated one you added for this setup.

```text
codex plugin remove windvane@windvane-local
codex plugin marketplace remove windvane-local
```

For manual setup, remove only the marked block you added, keeping unrelated settings and hooks. Start a new chat and check `/hooks` and the relevant listing command again. Leave the shared windvane store in place so Claude Code and other projects keep their data.
