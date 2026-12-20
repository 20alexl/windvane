"""
Cross-session search — find conversations, decisions, and context across sessions.

Builds an embedding index over conversation chunks:
  - User messages (questions, directives)
  - Assistant text blocks (explanations, decisions)
  - Tool content: bash commands + output, edit summaries, error tracebacks, file reads
  - Subagent conversations (Explore, Plan, code-reviewer, etc.)

Stored as monthly .npy shards under session_embeddings/ plus one
session_embeddings_index.json (v2). Flat v1 stores (single ever-growing
.npy) migrate automatically on the next miner run.

Search modes:
  - semantic: embedding cosine similarity (typo-tolerant)
  - keyword: substring match on chunk previews (fast, exact)
  - hybrid: both, weighted combination
"""

import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from windvane.config import store_dir
from windvane.privacy import clean, redact
from windvane.mining.jsonl_reader import (
    resolve_jsonl_dir,
    iter_messages,
    extract_user_text,
    is_persons_words,
    extract_assistant_text,
    extract_tool_uses,
    extract_file_edits,
    extract_bash_commands,
    get_timestamp,
    get_session_id,
)


# Hit classification: tag a search result by what it IS, so a next-step or a
# decision isn't ranked indistinguishably from mid-task narration. Order
# matters — most distinctive first.
_KIND_PATTERNS = [
    (
        "error",
        re.compile(
            r"\b(error|exception|traceback|failed|attributeerror|typeerror|"
            r"valueerror|keyerror|importerror|assertion|stack ?trace)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "decision",
        re.compile(
            r"\b(decid\w+|let'?s (?:use|go with)|switch(?:ing)? to|"
            r"we'?ll (?:use|go with)|going with|went with|chose|choosing|"
            r"opt(?:ed|ing)? for|the call is|i'?d (?:use|go with|rather))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "next-step",
        re.compile(
            r"(\bi'?ll |\bnext step|\bnext is|\bnext up|\bto-?do\b|\bremaining\b|"
            r"\bstill (?:need|have) to|\bfollow-?up|\blet me )",
            re.IGNORECASE,
        ),
    ),
]


def classify_chunk(text: str) -> str:
    """Classify a search hit as error / decision / next-step / narration."""
    for kind, pat in _KIND_PATTERNS:
        if pat.search(text or ""):
            return kind
    return "narration"


@dataclass
class SearchResult:
    """A search result from session mining."""

    chunk_text: str  # The matched text (preview)
    score: float  # Relevance score (0-1)
    session_id: str = ""
    timestamp: str = ""
    msg_type: str = ""  # "user" | "relayed" (a prompt the person did not write) | "assistant" | "subagent" | "tool" | "subagent_tool"
    surrounding: list[str] = field(default_factory=list)  # Context messages
    related_files: list[str] = field(default_factory=list)


@dataclass
class ChunkIndex:
    """Lightweight index entry for a searchable conversation chunk."""

    session_id: str
    jsonl_file: str
    msg_offset: int  # Message index in the JSONL
    timestamp: str
    msg_type: str  # "user" | "assistant"
    preview: str  # First 200 chars of text
    related_files: list[str] = field(default_factory=list)


_PENDING_USES_KEEP = 512


def _note_tool_uses(msg: dict, pending: dict) -> None:
    """Remember an assistant record's calls by id until their results come.
    Bounded: a call never answered must not grow this with the transcript."""
    for use in extract_tool_uses(msg):
        if use.get("id"):
            pending[use["id"]] = use
    while len(pending) > _PENDING_USES_KEEP:
        pending.pop(next(iter(pending)))


def _result_blocks(msg: dict) -> list[dict]:
    """The tool_result blocks of a user record. extract_tool_results returns
    the record's toolUseResult instead when it has one, which names no call."""
    content = msg.get("message", {}).get("content", "") if msg.get("type") == "user" else ""
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _as_text(value, depth: int = 0) -> str:
    """The first text in a result's content: a string, or blocks holding one,
    to any depth. A part's content can itself be a list of blocks, and that
    list reached the redaction raw and failed the whole index (2026-11-12)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and depth < 4:
        for part in value:
            if isinstance(part, dict):
                text = _as_text(part.get("content"), depth + 1) or _as_text(part.get("text"), depth + 1)
            else:
                text = _as_text(part, depth + 1)
            if text:
                return text
    return ""


def _result_text(block: dict) -> tuple[str, bool]:
    """A result block's text, always a string, and whether it reported an error."""
    is_error = bool(block.get("is_error"))
    content = block.get("content", "")
    if isinstance(content, list):
        is_error = is_error or any(isinstance(p, dict) and p.get("is_error") for p in content)
    return _as_text(content), is_error


def _extract_tool_chunks(
    prev_msg: dict,
    curr_msg: dict,
    session_id: str,
    jsonl_file: str,
    msg_offset: int,
    ts: str,
    pending: Optional[dict] = None,
) -> list[tuple["ChunkIndex", str]]:
    """
    Extract searchable chunks from tool_use (prev_msg) + tool_result (curr_msg) pairs.

    A result names its call by id, so each call gets its own result: parallel
    calls all took the one text the loop ended on. ``pending`` holds the calls
    still unanswered in this transcript (_note_tool_uses); a result finds its
    call there when other records came between them. A result with no id is
    joined only when there is one call it can belong to.

    Returns list of (ChunkIndex, embed_text) tuples.
    """
    chunks = []

    blocks = _result_blocks(curr_msg)
    named = {b["tool_use_id"]: b for b in blocks if b.get("tool_use_id")}

    # Get tool uses from the assistant message
    if named and pending is not None:
        tool_uses = [pending.pop(i) for i in named if i in pending]
    else:
        tool_uses = extract_tool_uses(prev_msg) if prev_msg else []
        if named:
            tool_uses = [t for t in tool_uses if t.get("id") in named]
    if not tool_uses:
        return chunks

    for tool in tool_uses:
        name = tool["name"]
        inp = clean(tool.get("input", {}))
        block = named.get(tool.get("id"))
        if block is None and not named and len(tool_uses) == 1 and len(blocks) <= 1:
            block = blocks[0] if blocks else {}
        block = block or {}
        result_text, is_error = _result_text(block)
        # toolUseResult (a shell result's stdout and stderr) sits on the record
        # beside its one result block.
        if len(blocks) <= 1 and (len(tool_uses) == 1 or block):
            tur = curr_msg.get("toolUseResult", {})
            if isinstance(tur, dict):
                stdout = _as_text(tur.get("stdout", ""))
                stderr = _as_text(tur.get("stderr", ""))
                if stderr:
                    result_text = stderr
                    is_error = True
                elif stdout and not result_text:
                    result_text = stdout
        result_text = redact(result_text)

        if name == "Bash":
            cmd = inp.get("command", "")
            if not cmd or len(cmd) < 5:
                continue
            # Truncate command to first meaningful line
            cmd_short = cmd.split("\n")[0][:150]

            if is_error and result_text:
                # Error output — high value, index the error
                error_lines = result_text.strip().split("\n")
                # Take first + last few lines (traceback pattern)
                if len(error_lines) > 8:
                    summary = "\n".join(error_lines[:3] + ["..."] + error_lines[-3:])
                else:
                    summary = "\n".join(error_lines[:8])
                preview = f"[bash error] {cmd_short}\n{summary}"
            elif result_text:
                # Normal output — take first and last lines
                out_lines = result_text.strip().split("\n")
                if len(out_lines) > 6:
                    summary = "\n".join(out_lines[:3] + ["..."] + out_lines[-2:])
                else:
                    summary = "\n".join(out_lines[:5])
                preview = f"[bash] {cmd_short}\n{summary}"
            else:
                preview = f"[bash] {cmd_short}"

            if len(preview) < 20:
                continue

            chunks.append(
                (
                    ChunkIndex(
                        session_id=session_id,
                        jsonl_file=jsonl_file,
                        msg_offset=msg_offset,
                        timestamp=ts,
                        msg_type="tool",
                        preview=preview[:300],
                    ),
                    preview[:500],
                )
            )

        elif name in ("Edit", "Write"):
            fp = inp.get("file_path", "")
            if not fp:
                continue
            fname = Path(fp).name
            old = inp.get("old_string", "")
            new = inp.get("new_string", "")
            content = inp.get("content", "")

            if old and new:
                # Edit — summarize what changed
                preview = f"[edit] {fname}: replaced {old[:80]} → {new[:80]}"
            elif content:
                # Write — first meaningful line
                first_lines = content.strip().split("\n")[:3]
                preview = f"[write] {fname}: {' '.join(first_lines)[:120]}"
            else:
                preview = f"[edit] {fname}"

            if is_error and result_text:
                preview += f"\n  ERROR: {result_text[:100]}"

            chunks.append(
                (
                    ChunkIndex(
                        session_id=session_id,
                        jsonl_file=jsonl_file,
                        msg_offset=msg_offset,
                        timestamp=ts,
                        msg_type="tool",
                        preview=preview[:300],
                        related_files=[fname],
                    ),
                    preview[:500],
                )
            )

        # Read tools skipped — "[read] filename" has near-zero search value
        # and bloats the index. File paths are captured in related_files on edits.

    return chunks


def _tool_chunks_or_none(prev_msg: dict, curr_msg: dict, *args) -> list:
    """``_extract_tool_chunks``, with a record of a shape it does not know
    costing that record only. One such record failed the embedding phase of
    every later run, and the index of every session stopped growing."""
    try:
        return _extract_tool_chunks(prev_msg, curr_msg, *args)
    except Exception:
        return []


def _month_of(ts: str) -> str:
    """Shard key (YYYY-MM) for an ISO timestamp; 'undated' when absent."""
    return ts[:7] if ts and len(ts) >= 7 else "undated"


@dataclass
class LoadedIndex:
    """A session embeddings index as the search reads it: every chunk in
    file order (sorted shard keys, rows in order; v1 flat stores as one
    span), its location for the vector gather, its lowercased preview, and
    an inverted index of preview words to chunk positions. Built once per
    file and kept while the file is unchanged: parsing the index JSON and
    tokenizing 200k previews cost two of the three seconds of a search on
    a daemon that serves many (measured 2026-10-05)."""

    model: str
    sharded: bool
    chunks: list
    locs: list
    lower: list
    spans: list  # (shard_key, start, end) in file order; one ("", 0, n) for v1
    postings: dict  # word -> array of chunk positions, ascending
    codex: dict  # per-session metadata for source validation and context expansion
    codex_directory: Optional[Path] = None

    def current_results(self, results: list[SearchResult]) -> list[SearchResult]:
        """A rollout can be replaced before the next index update. Check
        only files with matches, once each, without parsing them again."""
        if not self.codex:
            return results
        from windvane.mining.sources import current

        candidates = {r.session_id for r in results if r.session_id in self.codex}
        stale = {sid for sid in candidates if not current(self.codex[sid])}
        return [r for r in results if r.session_id not in stale] if stale else results


_INDEX_CACHE: dict = {}
_INDEX_CACHE_MAX = 2


def _project_search_index(project_path: str, storage: Path) -> Optional[tuple[str, Path, LoadedIndex]]:
    """Look up vector and transcript indexes independently. A child project
    can have its own rollouts while still using the parent's Claude vectors."""
    manifest_path = storage / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    vectors = _resolve_project_with_inheritance(
        project_path, manifest, storage, require_file="session_embeddings_index.json"
    )
    sessions = _resolve_project_with_inheritance(
        project_path, manifest, storage, require_file="session_index.json"
    )
    if not vectors and not sessions:
        return None
    owner, directory = vectors or sessions
    session_path = sessions[1] / "session_index.json" if sessions else None
    loaded = _load_index(directory / "session_embeddings_index.json", session_path, project_path)
    if not vectors and not loaded.codex:
        return None
    return owner, directory, loaded


def _stamp(path: Optional[Path]):
    if not path or not path.exists():
        return None
    st = path.stat()
    return path, st.st_ino, st.st_mtime_ns, st.st_size


def _load_index(idx_path: Path, session_path: Optional[Path], project_path: str) -> LoadedIndex:
    """Reuse postings while the vectors and Codex preview sources agree.
    A session metadata save alone changes neither searchable input."""
    from array import array
    from windvane.checkpoints import session_host
    from windvane.mining.session_index import SessionIndex

    stamp = _stamp(idx_path), _stamp(session_path)
    key = idx_path, _normalize_path(project_path), os.environ.get("CODEX_HOME")
    hit = _INDEX_CACHE.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    # The metadata file is small beside the vector index. Only a change to
    # the ordered Codex inputs requires rebuilding postings for both hosts.
    sessions = SessionIndex(session_path).sessions if session_path else {}
    sources = {sid: meta for sid, meta in sessions.items()
               if meta.get("source") == "codex" and meta.get("session_id") == sid}
    revisions = tuple((session_path, sid, meta.get("jsonl_file"), meta.get("revision"))
                      for sid, meta in sources.items())
    if hit and hit[0][0] == stamp[0] and hit[2] == revisions:
        _INDEX_CACHE[key] = (stamp, hit[1], revisions)
        return hit[1]
    idx_data = json.loads(idx_path.read_text(encoding="utf-8")) if stamp[0] else {}
    chunks: list = []
    locs: list = []
    spans: list = []
    shards = idx_data.get("shards", {"": idx_data})
    for shard_key in sorted(shards):
        start = len(chunks)
        for row, c in enumerate(shards[shard_key].get("chunks", [])):
            # A vector row cannot prove the rollout's project or revision.
            # Keep original row numbers when skipping it.
            if session_host(c.get("session_id")) == "codex":
                continue
            chunks.append(c)
            locs.append((shard_key, row))
        spans.append((shard_key, start, len(chunks)))
    # Codex previews come last. Their replaceable vectors use a separate
    # file per rollout and never contribute locations to a Claude shard.
    codex = {}
    if session_path:
        start = len(chunks)
        for sid, meta in sources.items():
            rows = _codex_previews(session_path.parent, meta, project_path)
            if rows:
                codex[sid] = meta
                chunks.extend(rows)
        spans.append(("", start, len(chunks)))
    lower = [str(c.get("preview", "")).lower() for c in chunks]
    postings: dict = {}
    for pos, text in enumerate(lower):
        for w in set(re.findall(r"[a-z0-9_]+", text)):
            lst = postings.get(w)
            if lst is None:
                lst = postings[w] = array("I")
            lst.append(pos)
    loaded = LoadedIndex(
        model=str(idx_data.get("model", "")),
        sharded="shards" in idx_data,
        chunks=chunks,
        locs=locs,
        lower=lower,
        spans=spans,
        postings=postings,
        codex=codex,
        codex_directory=session_path.parent if session_path else None,
    )
    if not hit and len(_INDEX_CACHE) >= _INDEX_CACHE_MAX:
        _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)))
    _INDEX_CACHE[key] = (stamp, loaded, revisions)
    return loaded


def _chunk_to_dict(c: ChunkIndex) -> dict:
    return {
        "session_id": c.session_id,
        "jsonl_file": c.jsonl_file,
        "msg_offset": c.msg_offset,
        "timestamp": c.timestamp,
        "msg_type": c.msg_type,
        "preview": c.preview,
        "related_files": c.related_files,
    }


def codex_preview_path(project_dir: Path, session_id: str) -> Optional[Path]:
    """Neither a stored session key nor a link can redirect preview reads or writes."""
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}-codex", session_id):
        return None
    path = project_dir / "codex_previews" / f"{session_id}.json"
    try:
        expected = project_dir.parent.resolve() / project_dir.name / "codex_previews" / path.name
        return path if path.resolve() == expected else None
    except (OSError, RuntimeError, ValueError):
        return None


def write_codex_previews(project_dir: Path, meta: dict, messages: list[dict]) -> None:
    """Save only searchable previews. Each mining tool can run in a fresh
    process, so an in-memory cache alone would replay every rollout per query."""
    from windvane.atomic import write_json

    sid = meta["session_id"]
    path = codex_preview_path(project_dir, sid)
    if path is None:
        return
    chunks, _, _ = _scan_session_chunks(None, sid, meta, {}, messages=messages)
    rows = [dict(msg_offset=c.msg_offset, timestamp=c.timestamp, msg_type=c.msg_type,
                 preview=c.preview, related_files=c.related_files) for c in chunks]
    write_json(path, {"revision": meta["revision"], "chunks": clean(rows)})


def _valid_preview(row: dict) -> bool:
    return (isinstance(row, dict)
            and isinstance(row.get("msg_offset"), int) and row["msg_offset"] > 0
            and isinstance(row.get("timestamp"), str)
            and row.get("msg_type") in ("user", "assistant", "tool", "relayed")
            and isinstance(row.get("preview"), str)
            and isinstance(row.get("related_files"), list)
            and all(isinstance(name, str) for name in row["related_files"]))


def _codex_previews(project_dir: Path, meta: dict, project_path: str) -> list[dict]:
    """Only a current, project-bound rollout can supply hits or their origin."""
    from windvane.mining.sources import belongs

    if not belongs(meta, project_path):
        return []
    sid = meta["session_id"]
    path = codex_preview_path(project_dir, sid)
    if path:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            rows = cached["chunks"]
            if (cached["revision"] == meta["revision"] and isinstance(rows, list)
                    and all(_valid_preview(row) for row in rows)):
                return [dict(row, session_id=sid, jsonl_file=meta["jsonl_file"]) for row in rows]
        except (OSError, KeyError, TypeError, ValueError):
            pass  # A missing or damaged preview cache is recoverable from the rollout.
    chunks, _, _ = _scan_session_chunks(None, sid, meta, {}, project_path=project_path)
    return [_chunk_to_dict(c) for c in chunks]


def _subs_changed(jsonl_dir: Path, session_meta: dict, progress: dict) -> bool:
    """Cheap (stat-only) check: did any subagent JSONL appear or grow since
    the watermarks in `progress` were written?"""
    jfile = session_meta.get("jsonl_file", "")
    subagents_dir = jsonl_dir / jfile.replace(".jsonl", "") / "subagents"
    if not subagents_dir.exists():
        return False
    known = progress.get("subs", {})
    for sub_jsonl in subagents_dir.glob("*.jsonl"):
        rec = known.get(sub_jsonl.name)
        try:
            size = sub_jsonl.stat().st_size
        except OSError:
            continue
        if rec is None or int(rec[1]) != size:
            return True
    return False


def _scan_session_chunks(
    jsonl_dir: Optional[Path],
    session_id: str,
    session_meta: dict,
    progress: dict,
    *,
    project_path: str = "",
    messages: Optional[list[dict]] = None,
) -> tuple[list[ChunkIndex], list[str], dict]:
    """
    Collect searchable chunks for one session, emitting only messages PAST
    the stored watermarks (a per-file index over user/assistant messages).
    A session that grew after indexing — PreCompact then SessionEnd, or a
    long-lived conversation resumed across days — contributes exactly its
    new tail instead of being skipped wholesale (the pre-v2 behavior).

    Returns (chunks, texts, new_progress); new_progress carries updated
    watermarks plus subagent file sizes so an unchanged session costs a few
    stat() calls on the next run.
    """
    from windvane.mining.sources import iter_session_messages

    jfile = session_meta.get("jsonl_file", "")
    codex = session_meta.get("source") == "codex"
    main_mark = int(progress.get("main", 0))

    chunks: list[ChunkIndex] = []
    texts: list[str] = []

    msg_idx = 0
    prev_msg = None
    pending_uses: dict = {}
    if codex or (jsonl_dir and (jsonl_dir / jfile).exists()):
        types = {"user", "assistant"}
        if messages is None:
            records = iter_session_messages(session_meta, project_path, jsonl_dir, types=types)
        else:
            records = enumerate(msg for msg in messages if msg.get("type") in types)
        for _, msg in records:
            msg_idx += 1
            ts = get_timestamp(msg)
            _note_tool_uses(msg, pending_uses)

            if msg_idx > main_mark:
                # User messages (questions, directives)
                user_text = redact(extract_user_text(msg) or "")
                if user_text and (codex or 15 < len(user_text) < 1000):
                    chunks.append(
                        ChunkIndex(
                            session_id=session_id,
                            jsonl_file=jfile,
                            msg_offset=msg_idx,
                            timestamp=ts,
                            msg_type="user" if is_persons_words(msg) else "relayed",
                            preview=user_text[:200],
                        )
                    )
                    texts.append(user_text[:500])

                # Assistant text blocks (substantive content only)
                for text in extract_assistant_text(msg):
                    text = redact(text)
                    if not codex and len(text) < 50:
                        continue
                    if text.startswith("```") or text.startswith("{"):
                        continue
                    files = extract_file_edits(msg)
                    chunks.append(
                        ChunkIndex(
                            session_id=session_id,
                            jsonl_file=jfile,
                            msg_offset=msg_idx,
                            timestamp=ts,
                            msg_type="assistant",
                            preview=text[:200],
                            related_files=[Path(f).name for f in files[:5]],
                        )
                    )
                    texts.append(text[:500])

                # Tool chunks: pair previous assistant (tool_use) with current
                # user (tool_result). prev_msg is tracked through skipped
                # messages too, so a result that lands just past the watermark
                # still finds its tool_use.
                if prev_msg and msg.get("type") == "user":
                    for tool_chunk, tool_text in _tool_chunks_or_none(
                        prev_msg, msg, session_id, jfile, msg_idx, ts, pending_uses
                    ):
                        chunks.append(tool_chunk)
                        texts.append(tool_text)
            else:
                # Below the watermark: already indexed, so its call is done.
                for block in _result_blocks(msg):
                    pending_uses.pop(block.get("tool_use_id"), None)

            prev_msg = msg

    if codex or not jsonl_dir:
        return chunks, texts, {"main": msg_idx, "subs": {}}

    # Subagent conversations: per-file watermarks. Size unchanged -> not
    # even parsed; new or grown files contribute their tail.
    old_subs = progress.get("subs", {})
    new_subs: dict = {}
    subagents_dir = jsonl_dir / jfile.replace(".jsonl", "") / "subagents"
    if subagents_dir.exists():
        for sub_jsonl in subagents_dir.glob("*.jsonl"):
            try:
                size = sub_jsonl.stat().st_size
            except OSError:
                continue
            rec = old_subs.get(sub_jsonl.name) or [0, -1]
            sub_mark, prev_size = int(rec[0]), int(rec[1])
            if size == prev_size:
                new_subs[sub_jsonl.name] = [sub_mark, size]
                continue

            sub_idx = 0
            sub_prev_msg = None
            sub_pending: dict = {}
            for _, msg in iter_messages(sub_jsonl, types={"user", "assistant"}):
                sub_idx += 1
                ts = get_timestamp(msg)
                _note_tool_uses(msg, sub_pending)

                if sub_idx > sub_mark:
                    for text in extract_assistant_text(msg):
                        text = redact(text)
                        if (
                            len(text) < 50
                            or text.startswith("```")
                            or text.startswith("{")
                        ):
                            continue
                        files = extract_file_edits(msg)
                        chunks.append(
                            ChunkIndex(
                                session_id=session_id,
                                jsonl_file=sub_jsonl.name,
                                msg_offset=sub_idx,
                                timestamp=ts,
                                msg_type="subagent",
                                preview=text[:200],
                                related_files=[Path(f).name for f in files[:5]],
                            )
                        )
                        texts.append(text[:500])

                    if sub_prev_msg and msg.get("type") == "user":
                        for tool_chunk, tool_text in _tool_chunks_or_none(
                            sub_prev_msg, msg, session_id, sub_jsonl.name, sub_idx, ts, sub_pending
                        ):
                            tool_chunk.msg_type = "subagent_tool"
                            chunks.append(tool_chunk)
                            texts.append(tool_text)
                else:
                    for block in _result_blocks(msg):
                        sub_pending.pop(block.get("tool_use_id"), None)

                sub_prev_msg = msg

            new_subs[sub_jsonl.name] = [max(sub_mark, sub_idx), size]

    new_progress = dict(progress)
    new_progress["main"] = max(main_mark, msg_idx)
    new_progress["subs"] = new_subs
    return chunks, texts, new_progress


def _wipe_embedding_store(hash_dir: Path):
    """Remove the session-embedding store entirely (index, shards, legacy
    flat files). Used on model change or corruption — the next miner run
    rebuilds from scratch in the current vector space."""
    (hash_dir / "session_embeddings_index.json").unlink(missing_ok=True)
    (hash_dir / "session_embeddings.npy").unlink(missing_ok=True)
    (hash_dir / "session_embeddings.json").unlink(missing_ok=True)
    shard_dir = hash_dir / "session_embeddings"
    if shard_dir.exists():
        for f in shard_dir.glob("*.npy"):
            f.unlink(missing_ok=True)


def _migrate_v1_store(hash_dir: Path, idx_data: dict, np) -> Optional[dict]:
    """
    Split a v1 flat store (one ever-growing .npy + a chunks list) into
    monthly shards. Row order == chunk order is the v1 invariant; on any
    mismatch the store is wiped and rebuilt by the next run.

    Returns the new v2 index dict, or None if the store was wiped.
    """
    from windvane.semantic.config import LEGACY_SIGNATURE

    emb_path = hash_dir / "session_embeddings.npy"
    chunks = idx_data.get("chunks", [])
    if not emb_path.exists() or not chunks:
        _wipe_embedding_store(hash_dir)
        return None
    try:
        matrix = np.load(str(emb_path))
    except Exception:
        _wipe_embedding_store(hash_dir)
        return None
    if len(matrix.shape) != 2 or matrix.shape[0] != len(chunks):
        _wipe_embedding_store(hash_dir)
        return None

    # One shard per session (keyed by its first chunk's month) so a
    # session's rows never straddle shards.
    session_shard: dict[str, str] = {}
    for c in chunks:
        sid = c.get("session_id", "")
        if sid not in session_shard:
            session_shard[sid] = _month_of(c.get("timestamp", ""))

    shard_rows: dict[str, list[int]] = {}
    shard_chunks: dict[str, list[dict]] = {}
    for i, c in enumerate(chunks):
        key = session_shard.get(c.get("session_id", ""), "undated")
        shard_rows.setdefault(key, []).append(i)
        shard_chunks.setdefault(key, []).append(c)

    shard_dir = hash_dir / "session_embeddings"
    shard_dir.mkdir(exist_ok=True)
    for key, rows in shard_rows.items():
        sub = matrix[rows]
        tmp_stem = shard_dir / f"{key}_tmp"
        np.save(str(tmp_stem), sub)
        (shard_dir / f"{key}_tmp.npy").replace(shard_dir / f"{key}.npy")

    # Watermarks from what was actually embedded. max(msg_offset) can
    # undercount (trailing chunk-less messages), which is safe: re-scanning
    # those messages emits nothing new. meta_count=-1 forces one
    # reconciliation scan per session, after which v2 bookkeeping is exact.
    progress: dict[str, dict] = {}
    for c in chunks:
        sid = c.get("session_id", "")
        if not sid:
            continue
        p = progress.setdefault(
            sid,
            {"shard": session_shard.get(sid, "undated"), "main": 0, "subs": {},
             "meta_count": -1},
        )
        if c.get("msg_type") in ("user", "assistant"):
            p["main"] = max(p["main"], int(c.get("msg_offset", 0)))
        else:
            sub_file = c.get("jsonl_file", "")
            if sub_file and c.get("msg_type", "").startswith("subagent"):
                rec = p["subs"].get(sub_file) or [0, -1]
                rec[0] = max(int(rec[0]), int(c.get("msg_offset", 0)))
                p["subs"][sub_file] = rec

    emb_path.unlink(missing_ok=True)
    return {
        "version": 2,
        "model": idx_data.get("model", LEGACY_SIGNATURE),
        "shards": {k: {"chunks": v} for k, v in shard_chunks.items()},
        "session_progress": progress,
    }


def _prune_old_shards(shards: dict, session_progress: dict, shard_dir: Path) -> bool:
    """Apply WINDVANE_SESSION_RETENTION_DAYS: drop whole months older
    than the cutoff (default 0 = keep everything). Returns True if anything
    was pruned."""
    try:
        retention_days = int(
            os.environ.get("WINDVANE_SESSION_RETENTION_DAYS", "0") or 0
        )
    except ValueError:
        retention_days = 0
    if retention_days <= 0:
        return False
    cutoff_month = time.strftime(
        "%Y-%m", time.localtime(time.time() - retention_days * 86400)
    )
    doomed = [k for k in shards if k != "undated" and k < cutoff_month]
    for key in doomed:
        (shard_dir / f"{key}.npy").unlink(missing_ok=True)
        del shards[key]
    if doomed:
        gone = set(doomed)
        for sid in [s for s, p in session_progress.items() if p.get("shard") in gone]:
            del session_progress[sid]
    return bool(doomed)


def build_session_embeddings(
    project_path: str,
    index,  # SessionIndex
    windvane_storage_dir: Optional[str] = None,
) -> int:
    extra = 0
    if any(meta.get("source") == "codex" for meta in index.sessions.values()):
        from windvane.codex import vectors

        extra = vectors.build(index._path.parent, project_path, index)
        if all(meta.get("source") == "codex" for meta in index.sessions.values()):
            return extra
    return extra + _build_claude_embeddings(project_path, index, windvane_storage_dir)


def _build_claude_embeddings(project_path: str, index, windvane_storage_dir: Optional[str]) -> int:
    """
    Build/update conversation chunk embeddings for search.

    v2 store: monthly .npy shards under session_embeddings/ plus one index
    JSON. Appending a session rewrites only its own month's shard instead
    of the whole matrix (the v1 store was an 80MB+ full rewrite at every
    session end), and per-session watermarks make grown JSONLs contribute
    their new tail instead of being skipped as already-seen.

    Optional retention: WINDVANE_SESSION_RETENTION_DAYS prunes shards
    older than N days (default 0 = keep everything).

    Returns count of new chunks embedded.
    """
    storage = Path(windvane_storage_dir).expanduser() if windvane_storage_dir else store_dir()
    manifest_path = storage / "manifest.json"
    if not manifest_path.exists():
        return 0

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    norm_path = _normalize_path(project_path)
    proj_info = manifest.get("projects", {}).get(norm_path)
    if not proj_info:
        return 0

    hash_dir = storage / "projects" / proj_info["hash"]
    idx_path = hash_dir / "session_embeddings_index.json"

    from windvane.semantic.config import LEGACY_SIGNATURE, embed_signature

    sig = embed_signature()

    from windvane.semantic import numpy_module

    np = numpy_module()
    if np is None:
        return 0  # no semantic tier = no embedding store (keyword search still works)

    # Load the index. A store built by a different embedding model is
    # discarded wholesale: its vectors share no space with the configured
    # model's, so everything rebuilds from scratch in the new space.
    idx_data: Optional[dict] = None
    if idx_path.exists():
        try:
            loaded = json.loads(idx_path.read_text(encoding="utf-8"))
            if loaded.get("model", LEGACY_SIGNATURE) != sig:
                _wipe_embedding_store(hash_dir)
            elif "shards" in loaded:
                idx_data = loaded
            elif "chunks" in loaded:
                idx_data = _migrate_v1_store(hash_dir, loaded, np)
                if idx_data is not None:
                    # Commit immediately: the shards are on disk and the flat
                    # npy is gone, so an index still claiming v1 would make
                    # the next run wipe the store as corrupt.
                    tmp = idx_path.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(idx_data), encoding="utf-8")
                    tmp.replace(idx_path)
        except Exception:
            _wipe_embedding_store(hash_dir)

    if idx_data is None:
        idx_data = {"version": 2, "model": sig, "shards": {}, "session_progress": {}}

    shards: dict = idx_data.setdefault("shards", {})
    session_progress: dict = idx_data.setdefault("session_progress", {})

    jsonl_dir = resolve_jsonl_dir(project_path)
    if not jsonl_dir:
        return 0

    new_chunks: list[ChunkIndex] = []
    new_texts: list[str] = []
    # session_id -> (new_progress, shard_key) applied only if this run commits
    pending_progress: dict[str, tuple[dict, str]] = {}

    for session_id, session_meta in index.sessions.items():
        # Reverts can remove arbitrary Codex messages. Their vectors are separate.
        if session_meta.get("source") == "codex":
            continue
        expected_main = int(session_meta.get("user_message_count", 0)) + int(
            session_meta.get("assistant_message_count", 0)
        )
        prog = session_progress.get(session_id)
        if prog is not None:
            # Change-based trigger (not >) so index-counter drift can't cause
            # an endless rescan loop; the watermark dedups emission either way.
            if int(prog.get("meta_count", -1)) == expected_main and not _subs_changed(
                jsonl_dir, session_meta, prog
            ):
                continue
        else:
            prog = {}

        chunks, texts, new_prog = _scan_session_chunks(
            jsonl_dir, session_id, session_meta, prog
        )
        new_prog["meta_count"] = expected_main

        shard_key = prog.get("shard") or ""
        if not shard_key:
            first_ts = ""
            if chunks:
                first_ts = chunks[0].timestamp
            shard_key = _month_of(first_ts or session_meta.get("first_timestamp", ""))
        new_prog["shard"] = shard_key

        pending_progress[session_id] = (new_prog, shard_key)
        new_chunks.extend(chunks)
        new_texts.extend(texts)

    shard_dir = hash_dir / "session_embeddings"
    if shard_dir.is_dir():
        _narrow_shards(shard_dir)  # shards from before half precision, once

    if not new_texts:
        # Nothing to embed, but watermark/size bookkeeping and retention
        # still advance (e.g. growth that produced no searchable chunks).
        pruned = _prune_old_shards(shards, session_progress, shard_dir)
        if pending_progress or pruned:
            for sid, (new_prog, _key) in pending_progress.items():
                session_progress[sid] = new_prog
            tmp = idx_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(idx_data), encoding="utf-8")
            tmp.replace(idx_path)
        return 0

    # Big jobs (bootstrap, model-change rebuild, long-session backlogs) go
    # to the transient GPU worker — seconds instead of minutes, zero VRAM
    # parked afterward. Everything else slices through the cpu daemon.
    BATCH_SIZE = 200
    new_embeddings = []
    try:
        from windvane.semantic.worker import bulk_threshold, embed_texts_bulk
        from windvane.daemon import embed_batch_via_server

        bulk = (
            embed_texts_bulk(new_texts)
            if len(new_texts) >= bulk_threshold()
            else None
        )
        if bulk is not None:
            new_embeddings = bulk
        else:
            for i in range(0, len(new_texts), BATCH_SIZE):
                batch = new_texts[i : i + BATCH_SIZE]
                batch_embs = embed_batch_via_server(batch)
                new_embeddings.extend(batch_embs)
    except Exception:
        return 0

    # Filter out failed embeddings; group by shard
    shard_new_chunks: dict[str, list[ChunkIndex]] = {}
    shard_new_vecs: dict[str, list] = {}
    valid_count = 0
    for chunk, emb in zip(new_chunks, new_embeddings):
        if emb and len(emb) > 0:
            key = pending_progress[chunk.session_id][1]
            shard_new_chunks.setdefault(key, []).append(chunk)
            shard_new_vecs.setdefault(key, []).append(emb)
            valid_count += 1

    if not valid_count:
        return 0

    shard_dir.mkdir(exist_ok=True)

    for key, vecs in shard_new_vecs.items():
        new_matrix = np.array(vecs, dtype=np.float16)
        entry = shards.setdefault(key, {"chunks": []})
        shard_path = shard_dir / f"{key}.npy"

        if shard_path.exists() and entry["chunks"]:
            # Don't use mmap — we're overwriting this file, and Windows
            # throws Errno 22 if you np.save to a mmap'd file
            old = np.load(str(shard_path))
            expected_rows = len(entry["chunks"])
            if len(old.shape) != 2 or old.shape[0] < expected_rows:
                # Shard corrupt beyond the crash-tail case: wipe everything;
                # the next run rebuilds the whole store consistently.
                _wipe_embedding_store(hash_dir)
                return 0
            if old.shape[0] > expected_rows:
                # Crash between shard write and index write last run: the
                # orphan tail rows have no chunks. Drop them; their sessions
                # re-embed because progress was never committed either.
                old = old[:expected_rows]
            if old.shape[1] != new_matrix.shape[1]:
                _wipe_embedding_store(hash_dir)
                return 0
            combined = np.vstack([old, new_matrix]).astype(np.float16)
        else:
            combined = new_matrix

        tmp_stem = shard_dir / f"{key}_tmp"
        np.save(str(tmp_stem), combined)
        (shard_dir / f"{key}_tmp.npy").replace(shard_path)
        entry["chunks"].extend(_chunk_to_dict(c) for c in shard_new_chunks[key])

    # Commit watermarks now that every shard write succeeded
    for sid, (new_prog, _key) in pending_progress.items():
        session_progress[sid] = new_prog

    _prune_old_shards(shards, session_progress, shard_dir)

    tmp = idx_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(idx_data), encoding="utf-8")
    tmp.replace(idx_path)

    return valid_count


# Tool output outnumbers the conversation about five to one, and it quotes
# paths, which the project-name boost lifts: a query for a ruling the person
# typed came back as ten tool chunks, the ruling itself 15th. Up to half of
# the results are kept for the conversation's own words (the people and the
# model) that cleared the bar; tool chunks fill the rest by score.
CONVERSATION_KINDS = ("user", "assistant", "subagent")


def _mixed(results: list, limit: int) -> list:
    """The top ``limit`` by score, with up to half of them conversation."""
    if limit < 2:
        return results[:limit]
    talk = [r for r in results if r.msg_type in CONVERSATION_KINDS][: limit // 2]
    kept = {id(r) for r in talk}
    rest = [r for r in results if id(r) not in kept][: limit - len(talk)]
    return sorted(talk + rest, key=lambda r: -r.score)

# Rows a search widens to float32 at a time: the vectors are kept at half
# precision, and a dot product over a whole float16 shard would first copy
# it to float32 whole.
DOT_BLOCK = 65536


def _dot_rows(matrix, query):
    """``matrix @ query`` for a float16 or float32 matrix, a block at a time."""
    import numpy as np

    if matrix.dtype == np.float32:
        return np.dot(matrix, query)
    out = np.empty(matrix.shape[0], dtype=np.float32)
    for start in range(0, matrix.shape[0], DOT_BLOCK):
        block = np.asarray(matrix[start : start + DOT_BLOCK], dtype=np.float32)
        out[start : start + DOT_BLOCK] = block @ query
    return out


def _narrow_shards(shard_dir: Path) -> int:
    """Rewrite each float32 shard at half precision; the count rewritten.
    Shards written before vectors were kept narrow are converted once."""
    import numpy as np

    done = 0
    for shard in sorted(Path(shard_dir).glob("*.npy")):
        if shard.stem.endswith("_tmp"):
            continue
        try:
            m = np.load(str(shard), mmap_mode="r")
            wide = m.dtype == np.float32 and len(m.shape) == 2
            narrow = np.asarray(m, dtype=np.float16) if wide else None
            del m  # Windows refuses to replace a file still mapped
            if narrow is None:
                continue
            tmp_stem = shard.with_name(f"{shard.stem}_tmp")
            np.save(str(tmp_stem), narrow)
            tmp_stem.with_suffix(".npy").replace(shard)
            done += 1
        except Exception:
            continue  # left as it is: a search reads float32 as well
    return done


def search_sessions(
    project_path: str,
    query: str,
    limit: int = 10,
    method: str = "hybrid",
    since: str = "",
    until: str = "",
    windvane_storage_dir: Optional[str] = None,
    *,
    _with_context: bool = False,
) -> list[SearchResult]:
    """
    Search across session conversations.

    Args:
        query: Search query (typo-tolerant with semantic method)
        limit: Max results
        method: "semantic" | "keyword" | "hybrid"
        since: ISO date string to filter results after (e.g. "2026-04-01")
        until: ISO date string to filter results before

    Returns list of SearchResult sorted by relevance.
    """
    storage = Path(windvane_storage_dir).expanduser() if windvane_storage_dir else store_dir()
    resolved = _project_search_index(project_path, storage)
    if not resolved:
        return []
    owner_path, hash_dir, loaded = resolved
    # An inherited index pools every sub-project's sessions. A hit that names
    # this project ranks above one that does not (2026-10-04: a windvane
    # query answered from the hub's index read workspace-wide).
    needle = Path(project_path).name.lower() if _normalize_path(project_path) != owner_path else ""
    if len(needle) < 4:
        needle = ""

    # The chunks searched, as positions into the loaded index. v2 keeps
    # chunks in monthly shards (location = shard key + row); a
    # not-yet-migrated v1 store is one flat list backed by a single .npy
    # (location = row). A whole shard is skipped when its month lies
    # outside since/until (the chunk-level filter still runs for boundary
    # months).
    positions: list[int] = []
    for shard_key, start, end in loaded.spans:
        if since and shard_key and shard_key != "undated" and shard_key < since[:7]:
            continue
        if until and shard_key and shard_key != "undated" and shard_key > until[:7]:
            continue
        positions.extend(range(start, end))
    if since or until:
        kept = []
        for p in positions:
            ts = str(loaded.chunks[p].get("timestamp", ""))[:10]  # YYYY-MM-DD
            if since and ts < since:
                continue
            if until and ts > until:
                continue
            kept.append(p)
        positions = kept
    if not positions:
        return []
    chunks = [loaded.chunks[p] for p in positions]
    chunk_locs = [loaded.locs[p] for p in positions if p < len(loaded.locs)]
    whole = len(positions) == len(loaded.chunks)

    # Keyword scoring
    keyword_scores = [0.0] * len(chunks)
    if method in ("keyword", "hybrid"):
        # Whole words weighted by rarity, stopwords dropped. The substring
        # scorer counted "the" and "store" inside "restore": on a 200k-chunk
        # index a median of 267 chunks outscored the right one. Plain whole
        # words cut that to 48 but tied nine chunks at the top and lost
        # identifiers inside prefixed names (compact_now in
        # mcp__windvane__compact_now), so a rare word now outweighs a common
        # one and an identifier-like query word matches as a substring
        # (measured 2026-10-04).
        # The query is split by the same regex as the previews, so "don't"
        # and "made-up" match the way they are stored; the whitespace token
        # that held them is kept as a substring match on top.
        lowered = query.lower()
        tokens = [w for w in re.findall(r"[a-z0-9_]+", lowered) if len(w) > 1]
        query_words = [w for w in tokens if w not in _STOPWORDS] or tokens
        ident = [("_" in w or len(w) >= 10) for w in query_words]
        for raw in lowered.split():
            raw = raw.strip(".,;:!?()[]{}\"'`")
            if raw and raw not in query_words and any(c in raw for c in ".-/'"):
                query_words.append(raw)
                ident.append(True)
        if query_words:
            # The inverted index answers a whole word in one lookup; an
            # identifier-like word is also scanned as a substring of the
            # lowercased previews. Positions are the loaded index's; a
            # searched subset maps through ``positions``.
            searched = None if whole else set(positions)
            masks: dict = {}
            df = [0] * len(query_words)
            for j, w in enumerate(query_words):
                hits: set = set(loaded.postings.get(w, ()))
                if ident[j]:
                    hits.update(p for p in positions if w in loaded.lower[p])
                if searched is not None:
                    hits &= searched
                df[j] = len(hits)
                bit = 1 << j
                for p in hits:
                    masks[p] = masks.get(p, 0) | bit
            n = len(chunks)
            idf = [math.log(1.0 + n / (1.0 + d)) for d in df]
            total = sum(idf) or 1.0
            for i, p in enumerate(positions):
                m = masks.get(p, 0)
                if m:
                    keyword_scores[i] = sum(idf[j] for j in range(len(query_words)) if m >> j & 1) / total

    # Semantic scoring. Skipped when the stored vectors were built by a
    # different embedding model than the configured one (the query embeds in
    # the current space; dotting it against another model's vectors is
    # garbage even when the dims happen to agree). Keyword scoring still
    # works; the miner rebuilds the store on its next run.
    semantic_scores = [0.0] * len(chunks)
    from windvane.semantic.config import LEGACY_SIGNATURE, embed_signature

    _index_model = loaded.model or LEGACY_SIGNATURE
    query_emb = []
    if chunk_locs and method in ("semantic", "hybrid") and _index_model == embed_signature():
        try:
            from windvane.daemon import embed_via_server
            from windvane.semantic import numpy_module

            np = numpy_module()
            query_emb = embed_via_server(query) if np is not None else []
            if query_emb:
                query_arr = np.array(query_emb, dtype=np.float32)
                if loaded.sharded:
                    # Gather each surviving chunk's vector from its shard
                    shard_dir = hash_dir / "session_embeddings"
                    by_shard: dict[str, list[tuple[int, int]]] = {}
                    for pos, (key, row) in enumerate(chunk_locs):
                        by_shard.setdefault(key, []).append((pos, row))
                    for key, items in by_shard.items():
                        shard_path = shard_dir / f"{key}.npy"
                        if not shard_path.exists():
                            continue
                        try:
                            m = np.load(str(shard_path), mmap_mode="r")
                        except Exception:
                            continue
                        rows = [r for _, r in items]
                        if len(m.shape) != 2 or max(rows) >= m.shape[0]:
                            continue  # shard out of sync — keyword only
                        # A whole shard is read in place: gathering every
                        # row first copied the matrix on each call, most of
                        # a warm hybrid search's time (measured 2026-10-05).
                        whole_shard = len(rows) == m.shape[0] and rows == list(range(m.shape[0]))
                        sims = _dot_rows(m if whole_shard else np.asarray(m[rows]), query_arr)
                        for (pos, _), val in zip(items, sims.tolist()):
                            semantic_scores[pos] = float(val)
                else:
                    emb_path = hash_dir / "session_embeddings.npy"
                    if emb_path.exists():
                        matrix = np.load(str(emb_path), mmap_mode="r")
                        rows = [r for _, r in chunk_locs]
                        if len(rows) != matrix.shape[0] or max(rows) >= matrix.shape[0]:
                            sims = _dot_rows(np.asarray(matrix[rows]), query_arr)
                        else:
                            sims = _dot_rows(matrix, query_arr)
                        semantic_scores[:len(rows)] = sims.tolist()
        except Exception:
            pass

    if loaded.codex and method in ("semantic", "hybrid"):
        from windvane.codex import vectors

        vectors.score(loaded, chunks, project_path, query, semantic_scores, query_emb)

    # Combine scores
    results = []
    origins = {}
    for i, chunk in enumerate(chunks):
        if method == "hybrid":
            score = 0.6 * semantic_scores[i] + 0.4 * keyword_scores[i]
        elif method == "semantic":
            score = semantic_scores[i]
        else:
            score = keyword_scores[i]
        if needle and needle in (
            chunk.get("preview", "") + " " + " ".join(chunk.get("related_files") or [])
        ).lower():
            score *= 1.5

        if score > 0.2:
            results.append(
                SearchResult(
                    chunk_text=chunk.get("preview", ""),
                    score=score,
                    session_id=chunk.get("session_id", ""),
                    timestamp=chunk.get("timestamp", ""),
                    msg_type=chunk.get("msg_type", ""),
                    related_files=chunk.get("related_files", []),
                )
            )
            if _with_context:
                origins[id(results[-1])] = chunk

    results.sort(key=lambda r: -r.score)
    hits = _mixed(loaded.current_results(results), limit)
    if _with_context:
        _expand_context(hits, origins, loaded.codex, project_path, owner_path)
    return hits


def find_decision(
    project_path: str,
    query: str,
    windvane_storage_dir: Optional[str] = None,
) -> list[SearchResult]:
    """
    Find when/why a specific decision was made.

    Searches across sessions with context expansion — returns the decision
    plus surrounding conversation for full reasoning.
    """
    # Hybrid, not semantic-only: with the scorer down or the store built
    # by another model the semantic half is zero and keyword still answers.
    results = search_sessions(
        project_path,
        query,
        limit=5,
        method="hybrid",
        windvane_storage_dir=windvane_storage_dir,
        _with_context=True,
    )
    # The repository's own history is the other record: the commit that
    # introduced a constant carries the reason more often than a transcript.
    try:
        results.extend(git_pickaxe(project_path, query, limit=5))
    except Exception:
        pass

    return results


def find_file_discussions(
    project_path: str,
    file_path: str,
    limit: int = 10,
    windvane_storage_dir: Optional[str] = None,
) -> list[SearchResult]:
    """
    Find conversations where a specific file was discussed or edited.

    Useful for "why was this implemented this way?" questions.
    """
    storage = Path(windvane_storage_dir).expanduser() if windvane_storage_dir else store_dir()
    resolved = _project_search_index(project_path, storage)
    if not resolved:
        return []
    _, _, loaded = resolved
    target = Path(file_path)
    target_name, target_stem = target.name.lower(), target.stem.lower()

    results = []
    for chunk in loaded.chunks:
        # Check related_files
        files = [f.lower() for f in chunk.get("related_files", [])]
        preview = chunk.get("preview", "").lower()

        score = 0.0
        if target_name in files:
            score = 1.0
        elif target_name in preview:
            score = 0.7
        elif target_stem in preview:
            score = 0.5

        if score > 0:
            results.append(
                SearchResult(
                    chunk_text=chunk.get("preview", ""),
                    score=score,
                    session_id=chunk.get("session_id", ""),
                    timestamp=chunk.get("timestamp", ""),
                    msg_type=chunk.get("msg_type", ""),
                    related_files=chunk.get("related_files", []),
                )
            )

    results.sort(key=lambda r: (-r.score, r.timestamp))
    out = loaded.current_results(results)[:limit]
    # An edit chunk says WHEN; the commit that carried it says WHY. The
    # file's own history rides along after the transcript hits.
    try:
        out.extend(git_file_history(project_path, file_path, limit=8))
    except Exception:
        pass
    return out


def _expand_context(hits: list[SearchResult], origins: dict, codex: dict,
                    project_path: str, owner_path: str) -> None:
    """Read each matching transcript once, retaining only the requested windows.
    An identical preview can occur at several offsets in a conversation."""
    from windvane.mining.sources import iter_session_messages

    windows = {}
    for hit in hits:
        row = origins[id(hit)]
        if not row.get("jsonl_file") or not isinstance(row.get("msg_offset"), int):
            continue
        targets = windows.setdefault((hit.session_id, row["jsonl_file"]), {})
        # Preserve Claude's existing context window. Codex offsets start at one.
        center = row["msg_offset"] - int(hit.session_id in codex)
        for pos in range(max(0, center - 3), center + 4):
            targets.setdefault(pos, []).append(hit)

    for (sid, filename), targets in windows.items():
        try:
            meta = codex.get(sid) or {"jsonl_file": filename}
            directory = None if sid in codex else resolve_jsonl_dir(owner_path)
            messages = iter_session_messages(meta, project_path, directory, types={"user", "assistant"})
            end = max(targets)
            for pos, (_, msg) in enumerate(messages):
                if pos > end:
                    break
                if pos not in targets:
                    continue
                user = extract_user_text(msg)
                replies = extract_assistant_text(msg)
                if user or replies:
                    role, text = ("user", user) if user else ("assistant", replies[0])
                    for hit in targets[pos]:
                        hit.surrounding.append(f"[{role}] {redact(text)[:150]}")
        except (OSError, ValueError, TypeError, AttributeError):
            continue  # A transcript can disappear while the index still holds a hit.


def _normalize_path(project_path: str) -> str:
    """Normalize project path for manifest lookup."""
    norm = str(Path(project_path).resolve()).replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":":
        norm = norm[0].lower() + norm[1:]
    return norm


def _resolve_project_with_inheritance(
    project_path: str,
    manifest: dict,
    storage: Path,
    require_file: str = "",
) -> "Optional[tuple[str, Path]]":
    """The registered project (normalized path) and its store dir that
    actually holds ``require_file``: the project itself, else the nearest
    ancestor. A sub-project with only a memory store (one whose sessions
    run from the workspace root) searches the root's index; every later
    read of that index must use THIS dir and THIS project's transcript
    folder, not the sub-project's (2026-09-11: a decisions query crashed on
    the sub-project's missing embeddings index after the search itself had
    already used the root's)."""
    norm = _normalize_path(project_path)
    projects = manifest.get("projects", {})
    current = norm
    while True:
        if current in projects:
            hash_dir = storage / "projects" / projects[current]["hash"]
            if not require_file or (hash_dir / require_file).exists():
                return current, hash_dir
        parent = str(Path(current).parent).replace("\\", "/")
        if parent == current:
            break
        current = parent
    return None


_GIT_LOG_TIMEOUT = 15.0
_STOPWORDS = frozenset(
    "the a an and or of to in on for with by from at as is are was were be this that "
    "it its we our you your they their not no yes between per when why how what which "
    "seconds second minutes minute hours hour rate limit requests request".split()
)


def _git_log(project_path: str, args: list[str], limit: int) -> list[SearchResult]:
    """Commits from the project's own history, as search results. A trial's
    answer to "why 0.15 seconds" was in the introducing commit's message,
    found by a pickaxe, not in any transcript: the repository is a record
    the miner had never read."""
    import subprocess

    cwd = project_path if os.path.isdir(project_path or "") else ""
    if not cwd:
        return []
    try:
        r = subprocess.run(
            ["git", "--no-optional-locks", "log", f"-n{limit}", "--date=short",
             "--format=%h%x1f%ad%x1f%s%x1f%b%x1e", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_LOG_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return []
    if r.returncode != 0 or not r.stdout.strip():
        return []
    out: list[SearchResult] = []
    for rec in r.stdout.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 3:
            continue
        sha, date, subject = parts[0].strip(), parts[1].strip(), parts[2].strip()
        body = " ".join(parts[3].split()) if len(parts) > 3 else ""
        if not sha:
            continue
        text = f"commit {sha} ({date}): {subject}"
        if body:
            text += f" -- {body[:400]}"
        out.append(SearchResult(chunk_text=text, score=0.9, session_id=f"git:{sha}", timestamp=date, msg_type="git"))
    return out


def _diff_excerpt(project_path: str, sha: str, needle_regex: str, paths: list, window: int = 20) -> str:
    """The added lines around the needle in one commit's diff: the reason
    for a constant is usually a comment a few lines above it, in the diff,
    not in the message (a `PACE = 0.15`: "We stay well under" sat eleven
    lines up, in the same hunk)."""
    import subprocess

    if not os.path.isdir(project_path or "") or not sha:
        return ""
    try:
        r = subprocess.run(
            ["git", "--no-optional-locks", "show", "--format=", f"--unified={window}", sha, "--", *paths],
            cwd=project_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_LOG_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return ""
    if r.returncode != 0:
        return ""
    lines = r.stdout.splitlines()
    try:
        pat = re.compile(needle_regex, re.IGNORECASE)
    except re.error:
        return ""
    hits = [i for i, ln in enumerate(lines) if ln.startswith("+") and not ln.startswith("+++") and pat.search(ln[1:])]
    if not hits:
        return ""
    i = hits[0]
    picked: list[str] = []
    # The needle line and the added comment lines above it in the hunk.
    for j in range(max(0, i - window), i + 1):
        ln = lines[j]
        if ln.startswith("@@"):
            picked = []
            continue
        if not ln.startswith("+") or ln.startswith("+++"):
            continue
        body = ln[1:].strip()
        if j == i or body.startswith(("#", "//", '"""', "'''", "*", "--")) or " # " in body:
            picked.append(body)
    return " | ".join(picked[-8:])[:600]


def git_pickaxe(project_path: str, query: str, limit: int = 5) -> list[SearchResult]:
    """Commits whose diff introduced or removed the query (or its most
    specific token), with their messages: where a number's reason usually
    lives."""
    q = (query or "").strip()
    if not q:
        return []
    tokens = [t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_.]{3,}|\d+(?:\.\d+)?", q) if t.lower() not in _STOPWORDS]
    numbers = [t for t in tokens if re.fullmatch(r"\d+(?:\.\d+)?", t)]
    idents = [t for t in tokens if t not in numbers and ("_" in t or t.isupper())]
    words = [t for t in tokens if t not in numbers and t not in idents]
    words.sort(key=lambda t: (-len(t), t))
    # A token that names a file narrows the search to that file: "why is
    # sync_feed's PACE 0.15" is answered inside sync_feed.py, and a
    # bare "0.15" over the whole history matches every diff that ever
    # carried the digits (three unrelated commits on the live repo).
    paths: list[str] = []
    for t in idents + words[:2]:
        for p in _git_ls_files(project_path, t):
            if p not in paths:
                paths.append(p)
    scope = ["--", *paths] if paths else []
    # Needles, most specific first: identifier near number as a regex,
    # then the number, then the identifiers, then the longest words.
    needles: list[list[str]] = []
    for ident in idents[:2]:
        for num in numbers[:2]:
            needles.append(["--pickaxe-regex", "-S", f"{re.escape(ident)}.{{0,60}}{re.escape(num)}"])
    for num in numbers[:2]:
        needles.append(["-S", num])
    for ident in idents[:2]:
        needles.append(["-S", ident])
    for w in words[:2]:
        needles.append(["-S", w])
    seen: set = set()
    results: list[SearchResult] = []
    # Scoped to the named files first, then the whole repository.
    for scoped in ([scope] if scope else []) + [[]]:
        for needle in needles:
            rx = needle[-1] if needle[0] == "--pickaxe-regex" else re.escape(needle[-1])
            for res in _git_log(project_path, [*needle, *scoped], limit):
                key = res.chunk_text[:20]
                if key in seen:
                    continue
                seen.add(key)
                # The added lines around the needle: where the reason is.
                sha = res.session_id.split(":", 1)[-1]
                excerpt = _diff_excerpt(project_path, sha, rx, paths)
                if excerpt:
                    res.chunk_text += f" -- diff: {excerpt}"
                results.append(res)
            if len(results) >= limit:
                return results[:limit]
    return results[:limit]


def _git_ls_files(project_path: str, token: str) -> list[str]:
    """Tracked files whose name contains the token (a few at most)."""
    import subprocess

    tok = (token or "").strip().lower()
    if len(tok) < 4 or not os.path.isdir(project_path or ""):
        return []
    try:
        r = subprocess.run(
            ["git", "--no-optional-locks", "ls-files", "--", f"*{tok}*"],
            cwd=project_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_LOG_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return []
    if r.returncode != 0:
        return []
    out = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    # The token must name the FILE, not a directory it lives in.
    out = [p for p in out if tok in p.rsplit("/", 1)[-1].lower()]
    return out[:4]


def git_file_history(project_path: str, file_path: str, limit: int = 8) -> list[SearchResult]:
    """The commits that touched a file, with their messages."""
    fp = (file_path or "").replace("\\", "/")
    root = _normalize_path(project_path).rstrip("/").lower() if project_path else ""
    if root and fp.lower().startswith(root + "/"):
        fp = fp[len(root) + 1 :]
    if not fp:
        return []
    out = _git_log(project_path, ["--follow", "--", fp], limit)
    for r in out:
        r.score = 0.8
        r.related_files = [fp]
    return out
