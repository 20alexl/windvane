"""
``python -m windvane.brief``: the banner's pieces, rendered on demand.

The plugin's hooks module hands windvane's context to places no command
hook reaches: a subagent's prompt and the conversation a compaction
becomes. It asks this CLI for the text, so what it injects is exactly what
the hooks render:

- the rules block of the SessionStart banner (``_rules_block``);
- per file the prompt names, the pre-edit hook's past-mistakes lines
  (``_file_mistakes`` + ``_file_mistake_lines``, labelled with the file);
- with ``--checkpoint``, the checkpoint the SessionStart(compact) banner
  restores, rendered whole (``_banner_checkpoint`` + ``_format_restored_full``).

Read-only: it never writes the session state or the store.

    python -m windvane.brief --project <dir> [--session <id>]
        [--files a.py b.py ...] [--checkpoint] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def build(project: str, session: str = "", files: "list[str] | None" = None, checkpoint: bool = False,
          call: str = "", *, child: bool = False) -> dict:
    """{"rules": [lines], "files": {path: [lines]}, "checkpoint": [lines]}.
    Paths in ``files`` relative to ``project`` are resolved against it.
    The memories it carries go to the shown-memory log, under ``call`` (the
    Agent call's tool_use id) for a subagent's brief."""
    from windvane.events import common

    get_project_dir = common.get_project_dir
    load_project_memory = common.load_project_memory
    if session:
        common._session_id = session  # the session's own state file, read only
    if project and os.path.isdir(project):
        os.chdir(project)  # get_project_dir() reads the cwd, as a hook's does
    project_dir = get_project_dir()

    transcript = ""
    if checkpoint:
        try:
            run = common.load_state().get("run")
            transcript = str((run if isinstance(run, dict) else {}).get("transcript_path") or "")
        except Exception:
            transcript = ""
    source = "compact" if checkpoint else "startup"
    work_project, resume_files = common._banner_work_project(project_dir, source, transcript)
    if not checkpoint and session:
        # A brief for a subagent mid-session: the session's own edits name
        # its project, as they do for the compaction banner.
        try:
            work_project = common.session_project(project_dir)
        except Exception:
            work_project = project_dir

    restored: dict = {}
    skipped: list = []
    if checkpoint:
        # Read before the rules, as the banner does: the session's own record
        # names its project when its edits did not.
        restored, skipped = common._banner_checkpoint(project_dir, work_project, source, bool(resume_files), transcript)
        work_project = common._banner_project_from_checkpoint(project_dir, work_project, session, restored)

    shown: list = []
    out: dict = {"rules": common._rules_block(work_project, shown=shown), "files": {}, "checkpoint": []}
    ids = lambda es: [{"id": e.get("id"), "category": e.get("category"), "source": e.get("source")} for e in es if e.get("id")]  # noqa: E731
    shown_ids: dict = {"rules": ids(shown), "files": {}}

    seen: set = set()
    for f in files or []:
        p = Path(f)
        if not p.is_absolute():
            p = Path(project or ".") / p
        full = str(p).replace("\\", "/")
        if full in seen:
            continue
        seen.add(full)
        try:
            owner = common.resolve_project_for_file(full, project) if child else get_project_dir(full)
            memory = load_project_memory(owner)
            file_shown: list = []
            mistakes = common._file_mistakes(memory, full, owner, shown=file_shown)
        except Exception:
            mistakes, file_shown = [], []
        if mistakes:
            out["files"][f] = common._file_mistake_lines(mistakes, f)
            shown.extend(file_shown)
            shown_ids["files"][f] = ids(file_shown)

    if restored:
        out["checkpoint"] = common._format_restored_full(restored, skipped)
    from windvane import shown as _shown

    # A compaction brief is the banner again; a subagent's is its own channel.
    _shown.log("banner" if checkpoint and not child else "brief", shown, project=work_project, session=session, call=call)
    # The ids it carries, per block, so a caller that reuses a block logs them again.
    out["shown"] = shown_ids
    out["project"] = work_project
    return out


def render(brief: dict) -> str:
    """The plain text: rules, then each file's mistakes, then the checkpoint,
    one blank line between blocks; '' when there is nothing to say."""
    blocks = [brief.get("rules") or []]
    blocks.extend((brief.get("files") or {}).values())
    blocks.append(brief.get("checkpoint") or [])
    return "\n\n".join("\n".join(b) for b in blocks if b)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m windvane.brief", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--project", required=True, help="the session's working directory")
    ap.add_argument("--session", default="", help="the Claude Code session id (its state names the work project)")
    ap.add_argument("--files", nargs="*", default=[], help="files whose past mistakes to include")
    ap.add_argument("--checkpoint", action="store_true", help="add the checkpoint the compaction banner restores")
    ap.add_argument("--json", action="store_true", help="print the blocks as JSON lists of lines")
    ap.add_argument("--call", default="", help="the Agent call's tool_use id, for the shown-memory log")
    args = ap.parse_args(argv)
    try:
        brief = build(args.project, args.session, args.files, args.checkpoint, args.call)
    except Exception as e:  # never a traceback into a subagent's prompt
        print(f"brief failed: {e}", file=sys.stderr)
        return 1
    text = json.dumps(brief) if args.json else render(brief)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    if text:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
