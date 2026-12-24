# Changelog

## 1.0.39 (2026-12-24)

- **Each command hook starts fewer processes.** The fallback to `python3` added in 1.0.38 kept the shell waiting beside Python, which on Windows with Git Bash cost one more process on every tool call. The shell now hands over to Python: four processes a call there, where 1.0.38 started five. The hooks, their checks and the order in which they look for Python are the same, and a machine without `python` no longer gets a "python: not found" line from each hook.

Tests: the Python tests pass on Linux and the mod tests on Windows. Every Claude Code hook command was run in Git Bash and PowerShell on Windows and on Ubuntu 24.04 with only `python3`, and headless Claude Code sessions on Windows ran the hooks in each of the two shells. The processes were counted on Windows. macOS was not tested. Sessions already running need `/reload-plugins`.

## 1.0.38 (2026-12-23)

- **Works where Python is called `python3`.** Ubuntu and many Macs have no `python` command, and every Claude Code command hook failed there, even with the `python` row set. The hooks and the mod now try `python` first and then the interpreter you named, or `python3`. Nothing changes where `python` already worked.
- **A session start no longer stops the daemon.** The hook commands start Python without the installed packages. With the semantic tier on, a session start that came through a command hook could not see the encoder, took the running daemon for one with the wrong settings and stopped it, so the model was loaded again each time and hooks and history searches waited. Such a process no longer judges the daemon.
- **The delete reminder is about what a command runs.** The shipped detectors no longer match the words of a search, a commit message, or a document written from a quoted heredoc, nor `git branch -d`, `git restore --staged` and `git rm --cached` in any argument order. `git restore <file>`, which discards edits, is now caught. A rule still holding the earlier shipped pattern gets this without being changed; a pattern you wrote or edited matches the whole command as before.
- **Shorter reminders.** The full rule is shown once after each compaction and one line after that. A delete that stays in the temp folder, a tool cache or files the session created is recorded with no reminder. Autonomy mode still refuses every real one.
- **Only mistakes that teach something are shown.** A mistake written by a hook or the miner appears at session start and before edits only when its fix is about its error. The miner no longer stores the others. Mistakes you or the model logged always appear.
- **Fewer search hints.** The nearest-symbols line appears only when a search of the code for one snake_case or camelCase name finds nothing and a symbol is close to it.

Tests: the Python tests pass on Linux and the mod tests on Windows. Every Claude Code hook command was run as a new user on Ubuntu 24.04 with only `python3`, and in PowerShell and Git Bash on Windows. A session start that stopped the daemon before the fix now leaves it running. macOS was not tested. Sessions already running need `/reload-plugins`.

## 1.0.37 (2026-12-20)

- **Codex runs windvane's tools without asking, as Claude Code does.** Codex asked before every windvane tool call, and runs that cannot ask, such as `codex exec` and app jobs with approvals off, refused them all. The plugin's MCP settings now approve windvane's own tools, which read and write only windvane's local store. All three install routes carry it. Other tools and their approvals are unchanged.

Tests: the Python tests pass, and with codex-cli 0.179.0 and approvals off, an installed copy ran `memory list_rules` where 1.0.36 refused the call. Update the Codex side with `codex plugin marketplace upgrade windvane`, then `codex plugin add windvane@windvane`.

## 1.0.36 (2026-12-20)

- **A daemon left over from an older install makes way.** The daemon serves the code it started with and only watched its own copy of the package for changes. After an upgrade, or with Claude Code and Codex on different installs, a daemon from the older copy kept answering every session, newer ones included, until its idle timeout. Every client now sends its version. A daemon that answers a client newer than itself stops taking requests and exits once the hook in hand is done, and the next hook starts one from the newer code. Older clients are still served, so two installs at different versions never take turns stopping each other's daemon. A daemon from 1.0.35 or earlier has no such check: it goes at its idle timeout, or stop it once.

Tests: the Python and mod tests pass, and a real daemon was checked to exit after a newer client and keep running after one of its own version. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.35 (2026-12-20)

- **[windvane for Codex CLI](docs/codex.md).** A local plugin brings the six tools and session hooks to Codex. Start a new chat in either app to see the latest project checkpoint and which app saved it. Both apps use the same limited history. In Codex, context warnings are estimates and you run `/compact` yourself after a save.
- **Search local Codex sessions.** Reindex to include prompts, final replies and tool results in keyword and hybrid searches. The miner checks project ownership and redacts text before saving previews. A Codex indexing failure leaves Claude Code's updates intact.
- **`mine struggles` finds recurring trouble in the selected store.** It now looks for recorded mistakes in the same windvane store as the session index. Previously it looked in the daemon’s working directory and could report no patterns even when several sessions had errors in the same file.
- **`mine decisions` shows the right conversation and redacts nearby secrets.** When the same text appears twice in a session, each result now shows the messages around that occurrence. The surrounding messages go through the same secret filter as the search results.
- **Install the Codex side the same way as the Claude side.** From a clone, `codex plugin marketplace add ./windvane` and `codex plugin add windvane@windvane`, with no build step. The tool server starts through a small launcher that picks `python` on Windows and `python3` elsewhere. The packaged and manual setups remain in [the Codex guide](docs/codex.md).
- **A shorter README.** Setup for both clients side by side; the tools, commands, data locations and unattended runs moved to [the reference](docs/reference.md).
- **The pane says what windvane last put into the context.** A line under the summary names the kinds the newest hook output carried (rules, checkpoint, history, a file's reminders, a context or budget note) and how long ago, for example `Last shown rules, checkpoint · 3m ago`. The engine keeps it per session; what the model sees is unchanged.
- **Hook timings.** The daemon records how long each hook waited and ran, and by which path it came: the plugin's bridge or a command hook's process. `python -m windvane.perf` prints the table, and `--probe` times the interpreter start a command hook pays. See [How long hooks take](docs/troubleshooting.md#how-long-hooks-take).

## 1.0.34 (2026-12-20)

- **The resume prompt follows a compaction when you typed while the turn ran.** In the desktop app, a message typed while Claude is working is queued and reaches plugins without the id of the running turn. windvane read such a message as you continuing after the compaction and skipped its resume prompt, so the session sat idle after `compact_now`. windvane now tracks whether a turn is running and counts only a message sent while none is. A message typed during the compaction itself still cancels the resume prompt, as before.

Tests: the mod's tests pass, with a regression test for this case. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.33 (2026-12-20)

- **`compact_now` compacts in the Claude desktop app.** The desktop app runs Claude Code as an SDK session, where a plugin cannot compact directly ("compaction here runs inside a turn"). windvane asked at every turn end, was refused each time, and logged the refusal only to the debug log, so the conversation never compacted and nothing said why. Now, when the direct call is refused, windvane runs `/compact` as a command half a second after the turn ends, the same as if you had typed it. The brief still rides in the compaction and the resume prompt still follows when Claude Code does not carry on by itself. If `/compact` cannot run either, a line in the transcript says so and the compaction is asked for again at the next turn end. A host that raises no turn end has the compaction started from the Stop instead.

Tests: the mod's tests pass, and the fix was checked live in the desktop app. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.32 (2026-12-14)

- **windvane takes far less of the machine.** On a busy workspace the daemon had used 4.7 CPU-hours in 17 hours and held 1.1 GB: a live mining pass every five minutes, each spending about 13 s in the semantic encoder on every core it could get. Now:
  - the encoder uses two threads (`WINDVANE_ENCODER_THREADS`), and its thread and the session miner run below normal priority, so a pass never takes cores from foreground work;
  - the daemon drops the encoder after 20 minutes with no embedding or scoring request (`WINDVANE_MODEL_IDLE`), freeing its memory; the next request loads it again;
  - a live mining pass runs every 15 minutes instead of 5 (`live_mine` default 900). The session-end run still mines everything.

## 1.0.31 (2026-12-07)

- **The agent brief arrives as context, and nothing changes the Agent call.** 1.0.30 moved the brief into the subagent's prompt as it started; that still changed the agent being started. The brief (the project's rules and the past mistakes for the files the prompt names) now reaches the subagent as context with its start (`SubagentStart`), and the `Agent` call only has its prompt read. What a permission check or auto mode reviewed is what runs, untouched. The start names only the subagent's type, so the brief follows the oldest launched call of that type not yet started.

Tests: the mod's tests pass. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.30 (2026-11-30)

- **Agents launch first time on auto mode.** windvane put its brief (the project's rules and the past mistakes for the files a prompt names) at the head of a subagent's prompt by rewriting the `Agent` call. Auto mode reviews that call before hooks change it, so it refused every first launch ("a hook changed this call's input after auto mode reviewed it"), and the model had to send the call again with the brief copied in. The brief is now written as the subagent starts, after the call's permission check, and the call runs as the model wrote it.

Tests: the mod's tests pass. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.29 (2026-11-29)

- **CLAUDE.md imports count.** windvane leaves out of the banner, the prompt notes and the agent briefs any rule your CLAUDE.md already states, since that file is in the model's context anyway. It read only the CLAUDE.md files themselves, so a CLAUDE.md that imports its text with `@AGENTS.md` (or any `@path`) covered nothing and every rule was repeated. The imported files now count, read as Claude Code reads them: relative to the importing file, up to five hops, each file once, and never from inside code or an email address.

## 1.0.28 (2026-11-29)

- **The resume prompt is a fallback.** After a compaction windvane started, Claude Code sometimes resumes the work by itself, with a turn that has no prompt, and windvane's resume prompt then ran as a second turn that only restated the state: about a quarter of such compactions on Claude Code 2.1.332. The prompt now waits five seconds and is sent only when no such turn has started and you have not typed. A check that was meant to drop a stale resume prompt as it was submitted could never run (a plugin's own prompt does not pass its own hooks) and is gone; the check before sending covers it.

Tests: the mod's tests pass. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.27 (2026-11-29)

- **What happened to a shown memory.** The shown-memory log gains outcome lines beside the showings: `file_touched` when a file the memory names is edited later in a session that was shown it (once per session), `recurred` when the same mistake is written again, and `dismissed` when the memory is acknowledged, deleted or archived through the memory tool. A recall and a detector match were already there as showings. Each showing now carries its place in what was shown (`rank`). Ids and times only, as before.
- **Memories name the session that wrote them.** A new memory records its session's id; the session miner files what it finds under the session it came from.
- **A memory written again is no longer counted as read.** Writing a duplicate raised the memory's read count, and the cleanup's merge added two memories' read counts together, so a memory the miner kept finding looked often used. Writes and merges now go to a separate `merge_count`; the read count keeps the larger of the two on a merge. Counts written before this release stay as they were.
- **Only the person's own prompts count as their words.** Claude Code marks prompts it injected or relayed: another session's message, a plugin's prompt, a task notice. The miner took them as the person's words, so a relayed report could become a stored preference, and session search ranked them with the conversation. They are now left out of the miner's corrections and the prompt count, and indexed for search as `relayed`.
- **The banner's struggles name the right project.** A file outside the working folder was filed under the working folder's project, so the session-start banner listed another project's files under the current project's name. Such a file now belongs to the nearest project above it.
- **An empty session's marker names its session.** The file that keeps an empty transcript from being read again held only counts; it now carries the session id, the time and `"empty": true`.

Tests: the suite passes on Windows and Linux. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.26 (2026-11-29)

- **The shown-memory log.** Each time windvane puts a stored memory in front of the model, it writes one line to `shown/<month>.jsonl` in the store. It records where the memory was shown: the session-start banner, a subagent's brief, the pre-edit check, a rule's detector, or a memory tool's answer. Each line holds the memory's id, the session and the time, whether the memory came from a rule, the miner or a capture, and the project; a subagent's brief also carries the Agent call's id, which names the subagent's transcript. It never holds the memory's text. Whether a memory was used is not judged here: the session and the time find the moment in the transcript, so the outcome can be read later and redefined without collecting again. `shown/started` holds the time of the first line. The folder is kept under 64 MB by dropping the oldest month.

Tests: the suite passes on Windows and Linux. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.25 (2026-11-28)

windvane's own upkeep, each defect measured on a long-lived store first.

- **A moved project's memory can follow it.** The store files memory under the folder's path, so a project moved to another folder started empty while its rules, mistakes and decisions stayed under a path nothing read again. `python <plugin folder>/windvane/move.py OLD NEW` brings the memories the new project lacks and the archived rows, points file references at the new folder, and forgets the old project only once both are written. The session-start banner names the command when a project of the folder's name is filed under a folder that is gone and still holds memories.
- **Store hygiene reaches every project.** It cleaned only the project whose session was mined, and only when a session ended, which a standing session rarely does. Once a day, from a live tick too, every other project whose folder exists has its broken entries removed and doubles merged. Those projects are never aged: decay judges an entry by when it was last read, and in a project nobody opened for months it would remove entries that are still true. A project whose folder is gone is forgotten when it holds no memory and no archived rows, its store folder has been quiet for 30 days, and a folder above it still exists, so a drive that is away is not taken for a deleted project.
- **The sessions folder is pruned whole.** The weekly prune took only the state files, so the mod's markers, half-written temporary files and damaged copies moved aside stayed for good.
- **Session search keeps half its page for the conversation.** Tool output outnumbers the conversation about five to one and quotes paths, which the project-name boost lifts: a query for a ruling the person typed came back as ten tool chunks. Up to half of the results are now the best conversation chunks that cleared the bar, and tool chunks fill the rest by score.
- **Session vectors are kept at half precision.** New vectors are written as float16 and older shards are narrowed once by the miner, which halves the vector store on disk. A search widens a block of rows at a time and never copies a whole shard.

Tests: the suite passes on Windows and Linux. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.24 (2026-11-28)

Checked against Claude Code 2.1.332 and its changelog since 2.1.289.

- **The window variable takes its suffixes.** Since Claude Code 2.1.304, `CLAUDE_CODE_AUTO_COMPACT_WINDOW` may be written as `200k` or `1M`. windvane read such a value as unset, so its marks stood at the setting or the model default instead. A bare number is still a token count.
- **A locked semantic row is not offered.** When managed settings or an organization's policy own the `semantic` row, a change to it is refused. The first-run offer installed the extra, several hundred MB, for a row it could not turn on, and asked again a week later. It is not offered while the row is locked, and comes once the lock is lifted.
- **The 2.1.332 plugin API.** The mod type-checks clean against it and against 2.1.289, and its tests use the newer shapes (the band's collapsed state, a request body that may be base64, a config row's owner and lock).

Tests: the suite passes on Windows and Linux. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.23 (2026-11-22)

Three defects seen across several sessions that share one folder, each measured on real transcripts first.

- **A session is shown its own checkpoint.** The lookup for a session's own record read only the newest twenty records of every project under the folder. Where several sessions share a folder those were other sessions', so a resumed session found nothing of its own and was handed the newest record of any project, in full. It now reads every record (76 projects and 600 records in 76 ms). A record another session saved, which a session with nothing banked still falls back to, is shown as a labelled pointer with its task id, never in full and never with a word to carry it on.
- **Session search keeps indexing.** A tool result whose content held a list of blocks inside a list failed the embedding phase of every mining run, so the session index stopped growing for every project and nothing said after that day could be found. Result text is always read as text now, and a record of a shape the indexer does not know costs that record only.
- **A compaction that is waiting says so.** A message queued during the turn that called `compact_now` starts the next turn first, and the compaction runs one turn late (in a week of transcripts: 400 on time, 90 one turn late, 13 later, none lost). The model on that turn saw no compaction and often called `compact_now` again. A prompt that arrives while the compaction waits now carries a note: it runs when this turn ends.

Tests: the suite passes on Windows and Linux. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.22 (2026-11-09)

What an outside patch against 1.0.21 claimed, reproduced first and fixed by hand with small changes, then two reviews of those fixes. The patch itself was not applied. A store written by 1.0.21 opens here, and 1.0.21 reads back what this version writes, so there is no migration.

- **A save that missed its restore index says so.** A save or `compact_now` whose project checkpoint files stayed locked or could not be read answered success, and a restore would have resumed an older record. It now answers with an error and a task id, the record can be read by that id, and no compaction is requested. Deliberate writes wait 3 s and never write past a held lock. The automatic bank before a compaction still writes, since that compaction comes anyway, but one that failed is no longer counted as banked.
- **A refresh cannot roll the checkpoint pointer back.** It read the pointer outside the lock and could write an older task over a newer save. A refresh a held ring refused stays owed and is tried again.
- **Two sessions keep each other's memory changes.** An edit landing while another session saved was lost, and a deleted memory could come back. Changes to different memories now merge, and a project's key files, clusters and recent searches merge per key. When two sessions change the same memory at the same moment, or one deletes what the other changed, the second is refused with `Not saved` and reads the file again at its next call. Each project keeps a small fingerprint per entry for this, about 2.6 ms on 500 entries.
- **Nothing answers success and then drops the change.** Promote, set_detector, archive, cleanup and global priorities report a refusal. A memory added after a refused edit lands on the file as it stands, and a rule with the same text as another session's new memory is refused, not lost.
- **Moves into the archive.** A move wrote the archive first and the memory file after, with nothing holding the two together, so a stale copy could replace a newer archived row and only the old text survived. The archive row is now written inside the project's save, under its lock and after its merge, so a refused move writes nothing.
- **A damaged file costs nothing held in memory.** A memory or priorities file that does not parse is moved aside as before, and the copy held here starts the new file instead of being read as everything deleted. A merge that fails leaves the file alone and says so.
- **Global priorities.** One session's save wiped out what another had added. They are now written only when changed, and merged.
- **A project forgotten elsewhere.** A memory saved after another session forgot the project was stored where nothing would find it. The project is registered again.
- **Goals follow the live branch.** A goal, verdict or `/goal clear` on a branch that was rewound away, or in a subagent's records, no longer sets, ends or clears the run. A running goal whose records lie past the 2 MB tail is looked for in the last 32 MB before it is ended, about 0.14 s when it comes to that.
- **Smaller.** A pruned task file takes its lock file with it. A row with a missing number loads with the default.

Left out of the patch, on purpose: a merge engine that deep-copied every project at each load, refusing the automatic bank before a compaction, reserved id files, and parsing the transcript tail when it holds no goal. Its claim that a stale manifest restores a forgotten project did not reproduce.

Tests: the suite passes on Windows and on Linux, including two real processes racing on one memory file. Not tested: macOS, and a live Claude Code session under this load. Sessions already running need `/reload-plugins` to pick this up.

## 1.0.21 (2026-11-08)

What 1.0.20 left open, and what testing the untested parts turned up.

- **A hook that may have run is not replayed.** A bridged hook whose handler raised, or whose connection closed after it opened, ran a second time through its command hook. It now takes proof that no handler ran. A reply that is not the daemon's, from something else on a reused port, hands over to the command hooks and the port is read again.
- **One process per tool call.** Edit, Write, Read, Bash and PowerShell each started two client processes, one for the halt and one for the tool's own check. One hook now does both, under a new event name, so a new client facing a daemon older than this release runs the check itself and loses no deny. Tested against a real 1.0.20 daemon.
- **Half an emoji no longer loses the memory.** Text clipped through a surrogate pair failed to store as a memory or a rule. The half is replaced on the way in.
- **Two sessions saving in one second.** They could take one checkpoint id and one task file, and the second replaced the first. The id takes six random digits.
- **A small compaction point.** A point small against the window, such as 100K on a 1M window, put the marks at or near zero, and the last call stood from the first call. Each computed mark now stops at half the mark over it. A mark set low by a setting stays where it was set.
- **A hook near the size limit.** The daemon read a long request slowly enough that a hook of about 14 MB outran the client's wait and ran nowhere. It reads faster, and stops at 16 MB or after 30 s, before it checks who is asking. The client runs a longer hook itself.
- **An alert ending in a backslash.** On Windows the backslash was lost and a quote came in. New tests send hostile messages through the machine's real shell, cmd.exe or sh, and nothing in them ran.
- **The save's reply names what it saved.** It carries the task and the current step, so a wrong draft is seen when it is cheap to amend.
- **Smaller.** A memory that fails to store reports an error. The doctor counts a daemon as answering only on the ping's own reply.

Tests: the suite passes on Windows and, new here, on Linux. A real daemon under 20 clients at once served all 240 calls, slowest 729 ms, with every deny returned. Not tested: macOS, and a live Claude Code session under that load. Sessions already running need `/reload-plugins` to pick up the new hook.

## 1.0.20 (2026-11-08)

Defects two outside reviews found in 1.0.19 and in these fixes, each reproduced or confirmed in the code, fixed by hand with small changes. The first review's larger proposals were left out.

- **Writers on one store lose nothing.** Four processes making 160 appends on 1.0.19: 94 raised on a shared temp file and only 2 of the 66 acknowledged were left on disk. Now each writer has its own temp file, a replace Windows refuses while a reader has the file open is retried, and memory, the manifest, the archive and the checkpoint rings read, change and write under a lock with a bounded wait. Three processes making 36 writes kept all 36 over 40 rounds. Two races in the store closed as well: a new project's first save skipped the merge, and a load stamped the file after reading it.
- **A write that cannot get the lock says so.** One second is the limit, since a hook held up long enough gets the plugin unloaded. Past it a write to memory, the manifest or the archive does not run: the store keeps the change and writes it at its next save, the memory tool answers that it was not saved, and a hook's own entry is dropped. Only a checkpoint goes ahead without the lock, because the resume state must land.
- **A corrupt file is kept.** A file that does not parse is moved aside as `<name>.corrupt-<ms>` and a new one started; the hook and the store used to read it as empty and write over it. A session start says when a project's memory file was moved this way. A file that only cannot be read at the moment is no longer taken for an empty one: memory, the session state and a checkpoint ring are left as they are and read again next time. On 1.0.19 a failed read of a ring of five records left two.
- **An archive failure keeps the memory.** The entry left the active list before the archive was written, and a failed write was ignored: the only copy was gone and the tool reported success. The archive is written first now, and a restore writes the active list first and leaves the entry archived if that fails. A restore also puts right an entry left in both by a crash.
- **A secret in new writes.** Memories, rules, checkpoints, `HANDOFF.md`, alerts and session search chunks go through the door's redaction when written, where a key was stored verbatim. The patterns also take a JSON key's closing quote, the whole of a dotted value, and a JSON web token by its shape. Text already in the store is not rewritten.
- **One tool result, one budget.** The text blocks inside a tool result each took the whole budget, so ten blocks kept ten budgets. They share it now; a block under its fair share keeps every character.
- **A call that may have run is not repeated.** A plugin tool call went to the subprocess on any failure, so a mutation whose reply was lost ran twice. It falls back only on proof no handler ran: the connection never opened, or the daemon refused the request first. The thin hook client likewise does not run a recording hook again once its request is sent. The checks that can deny a tool call still run again, since no answer lets the call through: they wait 1.5 s and leave the rest of their three seconds to run. Other hooks wait 2.5 s, and the prompt hook 9 s of its 10.
- **Slow work leaves the hook path.** `mine` and `deps` run in a process of their own instead of under the daemon's one lock, and an alert command runs after the hook returns; either could hold every session's hooks. The run report joins each queued alert to how its delivery went. A mirror tick that outlasts its interval is no longer overlapped by the next one, and one that never finishes stops holding the mirror up after six intervals.
- **A tool result joins its own call.** Parallel calls took each other's output in the session search index, and a result in a later record was never indexed.
- **An opposite rule is kept.** "Never use rm here" was dropped as a duplicate of "always use rm here", in the rule store and against a CLAUDE.md line. Polarity is read per clause, leaving out a rule's reason and the "no" in a flag such as `--no-verify`.
- **A forgotten project stays forgotten.** A store that had read the manifest or the archive before another writer changed them merged its forgotten row back in, with success reported.
- **The keeper's settings row no longer hides windvane's.** With windvane-keeper installed, its row sorted first and every plugin setting of windvane read as unset.
- **A relocated config folder.** The transcript lookups honour `CLAUDE_CONFIG_DIR`.
- **Approval is not claimed.** A call in default mode was reported as `prompted`, but an allow rule runs a call with no prompt. It reads `approval_unknown`. On Windows a quote in an alert message could end its argument and run the rest as a command; quotes and percent signs are left out of it there.

## 1.0.19 (2026-10-18)

- **Mining a grown session again is cheap.** The session-end run re-mined every grown session from scratch: it read every subagent transcript again (on a long session with 483 of them, 6.1 GB, holding every message at once) and embedded every candidate sentence again, the decision pass twice. Each subagent transcript is now extracted on its own and kept, with its size, in the session's extraction file; one whose size has not changed is not read again. A sentence's scores are kept there too, so only new text is embedded, and a text is embedded once per run however many template sets score it. On that session a re-mine after new turns went from 72 s, 3,042 texts embedded and a 904 MB peak to 5 s, 2 texts and 203 MB. The first mine of a session is a little slower (313 s against 286 s there, most of it storing the entries), and its extraction file is about twice the size.
- **Large scoring batches use the GPU.** A scoring batch of 512 texts or more goes to the short-lived GPU worker the memory index already uses, and to the daemon when there is no GPU.
- **Struggles are counted per agent.** A file edited three times with an error in between was counted across the main thread and every subagent together, so edits by different agents made one "struggle". Each subagent transcript is now read separately.

## 1.0.18 (2026-10-12)

- **windvane-keeper: windvane comes back by itself.** Claude Code runs every plugin's hooks module in one worker, and when that worker misses its five-second heartbeat it unloads the plugin whose hook was running, tools and all, until someone types `/reload-plugins`. windvane hooks nearly every event, so on a busy machine it is the one caught; a session with ten agents ran on to 85% of its compaction point with no `compact_now`. The new optional plugin `windvane-keeper` (install it from the same marketplace) watches the marker windvane's mod rewrites every ten seconds and, when it goes quiet while windvane is enabled, changes windvane's hidden `revision` option, which reloads it. Tested against a plugin deliberately unloaded this way: the option change brought it and its tools back. At most three reloads in ten minutes.
- **A `compact_now` survives a reload.** The request to compact at the turn's end was kept in a module variable, so a reload before the turn ended forgot it. It is kept in the session's state now.
- **Without the keeper, the session is told.** When the mod has been silent for five minutes while the hooks still run, the next note tells the model to ask for `/reload-plugins`, once per drop.

## 1.0.17 (2026-10-11)

- **Run reports live in the store.** A session's run report and a goal's manifest went into `<project>/.windvane/runs/`, so every repository a session touched grew an untracked `.windvane` folder. They now go to `projects/<hash>/runs/` in the store, beside the project's checkpoints; `mine(run_report)` and `/windvane-export` read them there. The `run_reports_in_project` setting writes them into the project as before, for anyone who commits them. Reports already in a project stay where they are; move them into the store's `runs/` folder by hand if you want them together.

## 1.0.16 (2026-10-11)

- **The live miner's work is bounded.** Under a session with ten subagents, eleven active sessions counted as grown at every live tick, 7.7 GB of transcripts, and each tick re-read and re-scored them all: seven minutes and a gigabyte every five minutes. The interval ran from a tick's start, so a tick longer than the interval was followed at once by the next and the miner ran without pause. A mined session is now re-read only once it has grown by a tenth of what was mined as well as the ten messages, the interval runs from the end of a tick, and the session-end run still takes any growth. `mining_status.json` records the seconds each phase took beside its peak memory.
- **Troubleshooting: the tools vanishing mid-session.** Claude Code unloads the plugin whose hook was in flight when its shared hooks worker misses a heartbeat on a starved machine; the troubleshooting page says what happened, that the store is intact, and that `/reload-plugins` brings the plugin back.

## 1.0.15 (2026-10-09)

- **The miner's memory follows the messages, not the file.** A session log keeps every tool result in full, and the live miner read a grown session whole, as dicts: a 513 MB transcript became several gigabytes, and the live tick re-read it every five minutes for a turn or two of growth, so the background miner peaked at 5.4 GB on a box already short of memory. Each record is now slimmed as it is read, to what the extractors use (the chain fields, cut text, a tool call's path or command, a tool result's error flag and the edges of its text, a shell result's stderr); on a 188 MB transcript the read went from 441 MB to 81 MB with the same extractions. A live tick re-reads a mined session only once it has grown by ten messages; the session-end run takes any growth.
- **The miner waits for the model.** Its template embeddings and its scorer probe went through the single-text client, the hook path that since 1.0.12 answers nothing while the model loads, so a run during a daemon reload lost every semantic score and extracted no corrections. They go through the bulk client, which waits.

## 1.0.14 (2026-10-09)

- **The demo, re-recorded on 1.0.13.** The live take runs on Sonnet: the edit, the checkpoint save and `compact_now` in the same turn on the last call, the compaction at the turn end, and the resume prompt with nothing typed. The fixture places the heads-up with `headsup_percent` (with a 1M window and a 100K point the computed mark falls below zero), and the gif keeps 128 colours so the accents hold.
- The `compact_now` reply's file count agrees in number ("1 file", not "1 files").

## 1.0.13 (2026-10-09)

- **The last call leads with the instruction.** Two live takes on Sonnet read the `CHECKPOINT NOW` note through: the model made its edits, wrote its summary and ended the turn with no save and no `compact_now`, and the session would have ridden into Claude Code's own compaction. The note opened with the paragraph about the drafted checkpoint and closed with "left alone, the auto-compaction banks the draft as it stands", which reads as leave to skip. It now opens with the fill and the instruction (this turn must end with the save and the compaction: finish the step, call the checkpoint tool and `compact_now`, end the turn), says what skipping it costs (a compaction cut in the middle of the next step, with only the recorder's draft), and puts the draft paragraph last, shorter. Unverified on Sonnet so far; the next live take says.
- **The status segment and the band stand on the engine's marks.** The mod computed the heads-up and the last call from the fixed defaults alone, so with `last_call_percent` or `headsup_percent` set, the segment's `checkpoint now` and the band's mark disagreed with the engine's notes. The engine now writes the marks its assessment stood on beside the mirror (`sessions/<id>.marks.json`, with the window and the point), and the mod reads them while they were computed against its own point; the computed defaults stand until the engine's first assessment of the session.
- The checkpoint tool's restore test carried a session id only when another test file's run had left one in the hook module; it sets its own now.

## 1.0.12 (2026-10-08)

- **A hook never waits on a loading model.** The daemon reloads after its idle timeout and after an engine edit, and the semantic model takes about twenty seconds to load. In that window a scoring or embedding request waited on the model for up to twenty seconds, so the prompt hook's own decision capture waited out its one-second budget, the store's embedding its two, and with the client's fallback repeating the work the hook ran past its five seconds and Claude Code dropped its output, nudges included. The two hook-path clients (a score, a single embedding) now ask the daemon not to wait: a model still loading is answered at once and the regex tier scores. The bulk clients, the miner and search, still wait out the load. The prompt hook's budget is ten seconds, as session start's is.

## 1.0.11 (2026-10-08)

- **A bare `checkpoint` call is the save.** Two sessions called the checkpoint tool with an empty input, no operation at all, and were refused with "Unknown checkpoint operation ''". The notes say "the checkpoint tool with operation save and no other argument accepts the draft", and a model that drops the arguments drops the operation with them; a missing operation now means save, for this tool alone, and the tool's schema no longer marks it required. The other tools still need theirs.

## 1.0.10 (2026-10-07)

- **The save's question is followed through.** Under 1.0.9 one session saved at closed steps seven times between 58% and 77% of the point and never once addressed the question in the save's reply: each reply after it was a status report to the person, and the session rode on to the heads-up. A question at the tail of a tool result reads as status; a note at the top of a turn is read. Two changes. The save's reply past the early mark now has the compaction as its default (call `compact_now` now and end the turn) and names the one reason to carry on instead (the next step needs something only the context holds, such as an edit half made or a result not yet written down); the earlier "call `compact_now` if the next step does not need the context, otherwise carry on" read as carry on by default. And when the save's turn ends without a `compact_now`, the next turn opens with the same question once, the way a closed step with no save behind it is asked for; a compaction or a `compact_now` banked in between answers it silently, and a pressure note due in the same slot takes its place.

## 1.0.9 (2026-10-07)

- **The save's reply carries the fill and the choice.** Under 1.0.8 a session saved "phase done and committed" at 46% and "new phase starting" at 59% of the point and kept everything until the heads-up at 87%, where it compacted within seconds: the model compacts when a note reads as now, and the early note, said once per cycle, cannot reach the step end where the decision is made. The checkpoint tool's save reply now ends with the fill as a percent of the compaction point and the marks; past the early mark it adds the one question the save raises (call `compact_now` now if the next step does not need what is in the context, otherwise carry on), and at the heads-up or the last call it says compact unless the step in hand is mid-flight. Nothing is said right after a compaction, while the reading still predates it. The early note no longer says "save a checkpoint", since two sessions saved within seconds of it as a reflex; it says each save from here answers with the fill.

## 1.0.8 (2026-10-06)

- **Compaction is the model's call.** A checkpoint save inside the band used to compact at the next turn boundary, so the model could not save at a step without ending the cycle, and the decision to compact was never made out loud. Now only `compact_now` compacts before Claude Code's own trigger; a save is a save, inside the band or out of it. The model saves at every step end and compacts when the phase has closed. The resume prompt after a `compact_now` is unchanged, and Claude Code's trigger stays the floor, with the draft banked before it.
- **Three marks, each said once, in percent of the point.** The `early_compaction` row used to open the checkpoint band and silence the heads-up and the last call for the cycle; it is now the first of three notes with a latch of its own, and the heads-up and the last call follow as the fill rises. Every note, the status segment, the pane, the compaction toast and the post-compaction rhythm line give the fill and the marks as a percentage of the compaction point, the figure `/context` shows, never a token count. The early note opens with COMPACT AT A STEP END and says there is no hurry; the heads-up asks for the compaction at the step's end; the last call keeps CHECKPOINT NOW and asks for the save and the `compact_now` in that turn.
- **The two computed marks are settings, as percentages.** `headsup_percent` and `last_call_percent` replace `checkpoint_margin` and `headsup_fraction`. Both are percentages of the compaction point, computed when unset (about 87 and 93 on a 750K point), and a mark set above the one over it is pulled under it, so the order always holds.

## 1.0.7 (2026-10-06)

- **The early band asks for the checkpoint at the end of the step, not now.** With `early_compaction` set, the band opens far below the auto-compaction trigger, and the engine's nudge there said CHECKPOINT NOW before it said "finish the step in hand". Read over a night's sessions, the model obeyed the first word about half the time: it saved within seconds, mid-build, and the turn boundary compacted with the step half done, the record saying so. The early band's note now opens with CHECKPOINT AT THE END OF THIS STEP, says the trigger is far and there is no hurry, asks for the save when the step is done, and says what a save made before that does. The engine's own margin band, where the trigger is near, keeps CHECKPOINT NOW. The band above the prompt shows "checkpoint at step end" for the early note, and the quick reference and the docs say the same.

## 1.0.6 (2026-10-05)

- **A prompt typed over the running turn is not the person continuing after the compaction.** The resume prompt after a compaction windvane started is skipped when the person typed during the compaction, since that prompt runs first. The check counted any prompt typed since the compacting turn began, and a line typed while that turn was still working, which Claude Code delivered into the turn and the model answered before the compaction, was read as the person continuing: the transcript said so, no resume prompt came, and the session sat idle. Only a prompt typed while no turn runs, which the compaction window is, now counts. A prompt typed over the turn that the engine kept for the next turn runs before the resume prompt, whose text already tells the model to stop in one line in that case.

## 1.0.5 (2026-10-05)

One defect in the checkout record 1.0.4 added, seen on its first live compaction.

- **A repository around the project is not its checkout.** When the project is a repository nested in a larger one (a hub of spoke repositories) and the session runs at the hub, the record's git figures came from the hub: the engine's process had the project's folder as its working directory, an empty path resolved there, and the comparison that recognises a worktree matched the project to the hub. The brief then said "HEAD on master" about a project whose HEAD was on main. An empty path now stays empty and the worktree test runs only when there is a worktree; a nested project's record reads its own checkout again.

## 1.0.4 (2026-10-05)

Four defects from the first days in use, two of them around the moment of compaction.

- **The compaction runs inside the turn-end hook.** It used to be scheduled on a short timer after the turn ended, and a prompt queued for the next turn could start that turn first; the engine then refused with "a turn is running", the transcript showed a failure line, and the band was dropped for the cycle. The hook now compacts in place, where the engine says it belongs, and a compaction the engine refuses anyway is asked for again at the next turn end, with nothing said in the transcript.
- **Nothing is asked right after a compaction.** Claude Code reports the pre-compaction context size until the next request records the rewritten conversation's, so the mod's first mirror after a compaction carried the old fill under a fresh timestamp and the engine said CHECKPOINT NOW on the continue prompt, with the restored checkpoint seconds old. The mod now treats a reading equal to the one taken at the compaction as unknown (no fill in the mirror, no band, `?` in the segment) until it changes or a turn completes, and the engine's pressure nudges wait for the first turn of the new cycle to end.
- **The banner knows the session's project without an edit of its own.** On a resume or a compaction at a workspace root, a session that had worked through subagents alone, with no edit of its own in the transcript, was taken for the root: the banner showed the newest session of any project under it and the root's rules. The session's own checkpoint now names the project it was filed under, the last-session block is scoped to it, and when the project is still unknown at a hub root no last-session block is shown.
- **A checkpoint records the checkout it was saved from.** The repo's movement since the record was read in the project's own checkout even when the session worked in a worktree under it, so the restore said "no commits" while the worktree's branch had several. A record saved from a worktree names it (`repo_path`) and the branch, the restore reads git there while the worktree exists and in the project's checkout otherwise, the tree line names the branch HEAD is on, and a record saved on another branch than the current one says so.

## 1.0.3 (2026-10-05)

Four more risks the Agent Memory Atlas review of claude-engram named, read against the code and fixed.

- **The daemon answers its owner alone.** The loopback listener took a request from any account on the machine, and the handlers write the store. The daemon now mints a secret at start and writes it to `daemon_token` in the store, readable by the owner alone; a JSON line carries it as `token`, an HTTP request as `X-Windvane-Token`, and a request without it is refused before any handler runs. The thin client, the mod and the doctor read it beside the port, and without it they work in their own process as they do when no daemon runs. On a single-user machine nothing changes; on a shared host the daemon is now as private as the store files.
- **An acknowledged mistake stays acknowledged.** The duplicate check on a new mistake read the hot entries only, so a mistake acknowledged into the archive came back as a fresh entry, and into the pre-edit banners, the next time a hook or the miner logged it. A new mistake is now matched against the project's archived mistakes too, and a match stays in the archive.
- **Forgetting a project forgets its archive.** `memory(forget)` removed the project's directory and its manifest row and left its archived entries in the archive file. They go too.
- **A short rule is a rule.** The post-session cleanup called any memory under 20 characters broken and deleted it, rules and mistakes included, so a rule such as "Use pathlib." did not survive the next session. The broken-memory pass now skips rules and mistakes, as the decay pass always did.

## 1.0.2 (2026-10-05)

- **No memory by directory name.** A project with no store on its path or above it used to be lent the memory of any registered project that happened to share its directory name, and in one reader that lookup came before the ancestors, so two unrelated repositories both called `api` could show each other's mistakes. Both readers now take the path and its ancestors only. The Agent Memory Atlas review of claude-engram named this risk.

## 1.0.1 (2026-10-05)

The plugin directory's static reader and the first day in public.

- **The continue prompt is skipped only when you typed.** After a compaction windvane started, its resume prompt was dropped when any prompt had arrived during the compaction, a subagent's or another session's included, and the session then sat waiting. Only a prompt you typed, at the keyboard or over Remote Control, counts as you continuing.
- **A denied edit still names its file.** The pane's "last file" is noted as the call is made, before the permission check, so the mistakes for the file show even when the edit was refused.
- **The hooks module as the directory reads it.** Every hook is registered in one file and the pieces take a host object of closures; the mod's tests moved to `tests/mod/`. No change in what the hooks do.
- **The bridge leaves `PreToolUse` to the command hooks.** The mod hooks each classic event by name instead of `classic.*`, and has no hook on the pre-tool event: a permission check's hook may only deny, ask or pass the event on, and a bridged check whose handlers gave context and no decision would have had to pass it on and run them twice. The pre-edit, pre-read and shell checks and the halt now run through their command hooks in every session, one client process per call, as before the bridge. Every other classic event is bridged as before.
- **For the plugin directory.** The README section "What it runs, reads, writes and sends" lists every program, file, request and prompt of the plugin's, and a paragraph at the top says what the plugin replaces: the watch on the context fill. The demo gif is under the directory's 5 MiB file limit, and the plugin carries an icon.

## 1.0.0 (2026-10-05)

The first release. windvane supersedes claude-engram: the same engine, rewritten as a Claude Code plugin with a hooks module and no dependencies, in place of settings hooks and an MCP server.

New relative to its predecessor:

- **Plugin tools instead of an MCP server.** The model calls six tools (checkpoint, compact_now, memory, log, mine, deps). The mod serves each call through the daemon and falls back to a subprocess when the daemon is down.
- **The drafted checkpoint.** The recorder drafts the whole record from the previous checkpoint, the transcript, the task list, the git commits and the hook state. A bare `checkpoint(save)` accepts it and a given field amends it. A turn that edited files and banked nothing deliberate banks the draft at turn end, at most once per ten minutes.
- **Compaction at the point.** The mod mirrors the pressure bands. Inside the checkpoint band, with a deliberate save landed since the band was entered, the next turn boundary compacts. `compact_now` asks for the same. After a compaction windvane started, one prompt of windvane's resumes the work from the checkpoint (`continue_after_compact`); the `compact_now` bank is a deliberate record, so the session-start brief restores what was banked.
- **The brief inside the compacted conversation.** The rules and the checkpoint are placed right after the summary, and the session-start banner leaves them out so they appear once.
- **The rules at the head of every subagent's prompt,** with the past mistakes for the files the prompt names.
- **The door.** Tool results are trimmed to a character budget, keeping head and tail, and private keys, vendor keys and literal secret values are redacted before the result is stored.
- **The ledger.** Tokens and cost are recorded per project and per day, read with `/windvane-cost`.
- **The pane, the band and the status segment.** `/windvane` opens a pane with the checkpoint, the rules and the mistakes for the last file touched. A band above the prompt says what windvane last put in front of the model. A status segment shows the context fill and the checkpoint age.
- **The daemon over HTTP.** The daemon answers hook events and tool calls on a loopback listener, guarded by a header and a host check, besides the line protocol the thin hook client uses.
- **The hook bridge.** When every command hook that would fire for an event is windvane's, the mod answers from the daemon and no hook process starts. Otherwise the command hooks run as before.
- **Pack tiers.** The default pack has 16 rules, three of them with detectors. The strict pack has 11 rules and is opt-in through the `strict_pack` row or `/windvane-strict`.
- **Scaffold off by default.** The `structure` setting that creates CLAUDE.md, `.learnings/` and `session-logs/` is off until a project turns it on.
- **Export and import commands.** `/windvane-export` writes a project's rules, mistakes, decisions, checkpoints and run reports as Markdown. `/windvane-import` copies a claude-engram store into the windvane store and never changes the source.
- **Plugin config rows** for the interpreter, the status segment, the result budget, the semantic tier, the alert command, the strict pack and autonomy mode.
- **After the first live session.** A task closed through the task list is asked about at the next prompt only when its turn ended without a save. A record keeps the previous record's completed steps. The restored checkpoint ends with the repo's movement since it, HEAD and the working tree counts. The banner's rules skip the ones an ancestor's CLAUDE.md states and show detector-backed rules first; the mistakes line counts the project's own apart from the pooled ones, and the pre-edit check shows the project's own first. A sub-project searching an ancestor's session index ranks hits that name it first. The TODO check reads code files only. `list_rules` takes a limit, the run report records the permission mode from the first prompt, and `/remember` says what to select.
- **Search measured, the keyword scorer rewritten.** On 40 paraphrased queries against a store of 200k chunks, the embedding model found the right chunk about six times as often as keyword search. The keyword scorer now matches whole words weighted by rarity, with identifier-like words matched inside prefixed names; hybrid search then edges out the embedding model alone. The daemon keeps a loaded index (the parsed file, the lowercased previews and an inverted word index) while the file is unchanged, so a search no longer parses the index JSON and tokenizes every chunk on each call. The first interactive session offers to install the semantic extra and turn the `semantic` row on; `WINDVANE_SEMANTIC=0` forces the tier off whatever the row says, and the variable set either way means the question is not asked.
- **Early compaction.** The `early_compaction` row opens the checkpoint band at a fill (`40%` of the compaction window) or once one turn has cost a figure (`$0.40`), so a session can compact a few more times instead of paying for a large context on every turn. The engine's CHECKPOINT NOW nudge fires there and names the row; the save is still required before the turn boundary compacts.
- **One denominator.** The status segment's percentage, the band's and the `early_compaction` fill are all measured against the compaction window, the figure `/context` shows, not the model's window. The mirror records that window as `compaction_point`. After a compaction windvane started, its continue prompt is skipped when the person typed a prompt while the compaction ran: that prompt runs first, and the continue would arrive a turn late.
- **The pane reads at a glance.** One summary row (fill, checkpoint age, band, how many rules and mistakes), then the checkpoint in a labelled column with one item per row and paths by their last segment, then the rules and the mistakes one row each, cut at the edge. It opens 24 rows tall inline, takes the keys so the arrows scroll it, and closes on Escape.
- **The save comes after the step.** The CHECKPOINT NOW note used to end with "then continue", so the model banked the checkpoint at the top of the turn and did the work after it, and the record a compaction restored said the work was still to come. The note now says to finish the step in hand, start nothing new, then save and end the turn, so the record describes the finished work and the turn boundary compacts; the quick reference says the same.
- **A save made during a turn is refreshed at the turn's end.** Even a save made after the edit drafted its summary from the previous reply, because the turn's own closing reply was not written yet, and the session resumed after the compaction called its own checkpoint out of date. The turn-end hook now brings a record saved during that turn, or edited past since, up to the recorder's draft in place (the before-compaction hook too, when the compaction comes first): same task id, still deliberate, the model's own words kept, the drafted and empty fields refreshed, the lists it wrote extended. The closing reply is taken from the turn-end hook's own payload, because the transcript file can still lack it when that hook runs.
- **The reply's lists are steps.** The model is asked to end a reply with what is done and what is next, and often answers as lists. The recorder reads a list headed "Done" as completed steps and one headed "Next", "Not done", "Pending" or "Remaining" as pending steps when the task list names nothing; a session that keeps no task list no longer banks a record with no steps. Lists do not count toward the handoff note's lookback, and a closing line about the save itself is not the note when another prose line stands.
- **One package at the root.** The Python engine is `windvane/` beside `hooks/`, no `engine/` folder in between, and the hook handlers are the `windvane.events` subpackage. Commands and the setup check run from the cloned folder.
