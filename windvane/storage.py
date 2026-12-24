"""
Per-project memory loading and small read-side extractors.

Kept apart from the hook modules. Loads per-project memory.json with
workspace inheritance and provides pure helpers over a loaded memory dict.
Depends only on paths.py for location resolution -- no session state, no
import cycle.
"""

import json
import re
from pathlib import Path

from windvane.paths import (
    _get_manifest,
    _normalize_path,
    get_memory_file,
    get_windvane_storage_dir,
)


# Not a word inside a flag: --no-verify and no-op say nothing about the instruction.
_NEGATION = re.compile(r"(?<![-\w])(?:never|not|no|don'?t|dont|cannot|can'?t|won'?t|mustn'?t|shouldn'?t|avoid)(?![-\w])")
# Why a rule exists is no part of what it asks.
_REASON_TAIL = re.compile(r"\s*\((?:reason|promoted to rule):.*\)\s*$", re.I | re.S)
_CLAUSE_BREAK = re.compile(r"[.;:!?]+(?:\s+|$)|,\s+|\n")
# The words that carry a clause's polarity, so they are not what it is about.
# Apostrophes split in _significant_words, which leaves the stems.
_POLARITY_WORDS = {"always", "avoid", "can", "cannot", "don", "dont", "mustn", "never", "not", "shouldn", "won"}


def says_not(text: str) -> bool:
    """Does an instruction forbid rather than ask? The word overlap every
    duplicate check uses cannot see this: "never use rm here" and "always use
    rm here" share all but one word. A heuristic, enough to keep two opposite
    instructions apart; a double negative reads as a negative."""
    return bool(_NEGATION.search(_REASON_TAIL.sub("", str(text)).lower().replace("’", "'")))


def _significant_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9_>-]+", text.lower()) if len(w) > 2}


def _clauses(text: str) -> list:
    """(what it is about, whether it says not) per clause: polarity read over a
    whole rule set "Be direct. No filler." against a line that says "Be direct."."""
    out = []
    for part in _CLAUSE_BREAK.split(text):
        words = _significant_words(part) - _POLARITY_WORDS
        if words:
            out.append((words, says_not(part)))
    return out


_IMPORT = re.compile(r"(?<![\w`@])@((?:~/|/|\.{1,2}/)?[\w.\-/\\~]+)")
_FENCE = re.compile(r"^\s*(```|~~~)")
_CODE_SPAN = re.compile(r"`[^`]*`")


def _md_with_imports(md: Path, depth: int, seen: set) -> list:
    """The text of one memory file and of the files it imports with `@path`,
    as Claude Code reads them: relative to the importing file (or `~/`, or
    absolute), up to five hops, never from inside a code span or fence, each
    file once."""
    try:
        key = md.resolve()
        if key in seen or not md.is_file() or md.stat().st_size >= 200_000:
            return []
        seen.add(key)
        text = md.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []
    out = [text]
    if depth >= 5:
        return out
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in _IMPORT.finditer(_CODE_SPAN.sub(" ", line)):
            target = m.group(1).rstrip(".,;:)")
            path = Path(target).expanduser() if target.startswith("~/") else Path(target)
            if not path.is_absolute():
                path = md.parent / path
            out.extend(_md_with_imports(path, depth + 1, seen))
    return out


def _claude_md_text(project_dir: str) -> str:
    """The CLAUDE.md files Claude Code loads for the project, joined: its own
    and its ancestors' up the tree (a hub's CLAUDE.md binds a spoke, and the
    rules a spoke inherits repeat it), with the files each imports. Empty when
    there is none."""
    texts: list = []
    seen: set = set()
    try:
        here = Path(project_dir)
        for _ in range(8):
            md = here / "CLAUDE.md"
            if md.exists():
                texts.extend(_md_with_imports(md, 0, seen))
            if here.parent == here:
                break
            here = here.parent
    except Exception:
        pass
    return "\n".join(texts)


def _opposed_by_a_line(clauses: list, md_clauses: list) -> bool:
    """True when the file's closest clause to some clause of the rule says the
    opposite. The closest decides, and agreement wins a tie: a file that states
    the rule and elsewhere mentions the same words the other way still covers
    it. In a rule of several clauses a one-word clause is no evidence: "not
    os.path" in "Use pathlib, not os.path" names the thing to avoid."""
    least = 1 if len(clauses) == 1 else 2
    for words, negative in clauses:
        if len(words) < least:
            continue
        best = 0.0
        opposed = False
        for line_words, line_negative in md_clauses:
            share = len(words & line_words) / len(words)
            if share < 0.6 or share < best:
                continue
            agrees = line_negative == negative
            if share > best:
                opposed = not agrees
            elif agrees:
                opposed = False
            best = share
        if opposed:
            return True
    return False


def filter_rules_in_claude_md(rules: list, project_dir: str) -> list:
    """Drop rules whose content already lives in the project's CLAUDE.md.

    That file is in the model's context on every turn — re-injecting the
    same sentences from the rule store is pure token waste (the triple
    CLAUDE.md / windvane-rules / MEMORY.md redundancy). A rule is considered
    covered when >=70% of its significant words appear in CLAUDE.md; the
    "(Reason: ...)" tail is not compared, CLAUDE.md states rules without
    one. Rules are still enforced and listable; only banner display is
    deduped. A rule the closest CLAUDE.md clause contradicts is not covered:
    hiding it would leave the model only the opposite.
    """
    text = _claude_md_text(project_dir)
    md_words = _significant_words(text)
    if not md_words:
        return rules
    md_clauses = None
    kept = []
    for r in rules:
        content = _REASON_TAIL.sub("", (r.get("content", "") if isinstance(r, dict) else str(r))).lower()
        words = _significant_words(content)
        if words and len(words & md_words) / len(words) >= 0.7:
            if md_clauses is None:
                md_clauses = _clauses(text)
            if not _opposed_by_a_line(_clauses(content), md_clauses):
                continue
        kept.append(r)
    return kept


def _load_project_entries_from_dir(project_hash_dir: Path) -> list[dict]:
    """Load entries from a per-project memory.json file."""
    mem_file = project_hash_dir / "memory.json"
    if mem_file.exists():
        try:
            data = json.loads(mem_file.read_text())
            return data.get("entries", [])
        except Exception:
            pass
    return []


def _load_project_data_from_dir(project_hash_dir: Path) -> dict:
    """Load full project data from a per-project memory.json file."""
    mem_file = project_hash_dir / "memory.json"
    if mem_file.exists():
        try:
            return json.loads(mem_file.read_text())
        except Exception:
            pass
    return {}


def load_project_memory(project_dir: str) -> dict:
    """
    Load memories for a project, including inherited workspace-level memories.

    v5: Uses per-project files via manifest. Falls back to legacy memory.json.
    """
    storage = get_windvane_storage_dir()
    manifest = _get_manifest()
    normalized = _normalize_path(project_dir)

    # v5 path: manifest exists with per-project files
    if manifest.get("projects"):
        manifest_projects = manifest["projects"]

        # Load primary project
        primary = None
        if normalized in manifest_projects:
            hash_id = manifest_projects[normalized]["hash"]
            pdir = storage / "projects" / hash_id
            primary = _load_project_data_from_dir(pdir)

        # Collect entries from ancestor paths
        ancestor_entries = []
        check_path = str(Path(normalized).parent)
        while check_path:
            norm_check = check_path.replace("\\", "/")
            if len(norm_check) >= 2 and norm_check[1] == ":":
                norm_check = norm_check[0].lower() + norm_check[1:]
            if norm_check in manifest_projects:
                hash_id = manifest_projects[norm_check]["hash"]
                pdir = storage / "projects" / hash_id
                for _e in _load_project_entries_from_dir(pdir):
                    # In-memory mark only (never written back): the banner
                    # and the pre-edit context rank a project's own entries
                    # above what the workspace store pools from every
                    # sibling session.
                    _e["_inherited"] = True
                    ancestor_entries.append(_e)
            parent = str(Path(check_path).parent)
            if parent == check_path:
                break
            check_path = parent

        if primary:
            result = dict(primary)
            if ancestor_entries:
                existing_ids = {e.get("id") for e in result.get("entries", [])}
                for entry in ancestor_entries:
                    if entry.get("id") not in existing_ids:
                        result.setdefault("entries", []).append(entry)
            return result

        # No fallback by directory name: a project registered elsewhere
        # under the same name is another project. The ancestors, when any,
        # are what a path with no store of its own inherits.
        if ancestor_entries:
            return {"entries": ancestor_entries, "project_name": Path(project_dir).name}

        return {}

    # Legacy fallback: single memory.json
    memory_file = get_memory_file()
    if not memory_file.exists():
        return {}

    try:
        data = json.loads(memory_file.read_text())
        projects = data.get("projects", {})

        primary = projects.get(normalized)
        if not primary:
            for path, proj in projects.items():
                if _normalize_path(path) == normalized:
                    primary = proj
                    break

        ancestor_entries = []
        check_path = str(Path(normalized).parent)
        while check_path:
            norm_check = check_path.replace("\\", "/")
            if len(norm_check) >= 2 and norm_check[1] == ":":
                norm_check = norm_check[0].lower() + norm_check[1:]
            if norm_check in projects:
                ancestor_entries.extend(projects[norm_check].get("entries", []))
            parent = str(Path(check_path).parent)
            if parent == check_path:
                break
            check_path = parent

        if primary:
            result = dict(primary)
            if ancestor_entries:
                existing_ids = {e.get("id") for e in result.get("entries", [])}
                for entry in ancestor_entries:
                    if entry.get("id") not in existing_ids:
                        result.setdefault("entries", []).append(entry)
            return result

        project_name = Path(project_dir).name
        for path, proj in projects.items():
            if Path(path).name == project_name:
                return proj

        if ancestor_entries:
            return {"entries": ancestor_entries, "project_name": Path(project_dir).name}

        return {}
    except Exception:
        return {}


def _mistake_scope(entry: dict, project_dir: str) -> int:
    """0 = the project's own entry, or an inherited one that names a file
    under the project; 1 = inherited and names no file; 2 = inherited and
    names a file elsewhere (another project's mistake pooled in the
    workspace store)."""
    if not entry.get("_inherited"):
        return 0
    files = entry.get("related_files") or []
    if isinstance(files, str):
        files = [files]
    if not files or not project_dir:
        return 1
    root = str(project_dir).replace("\\", "/").rstrip("/").lower() + "/"
    for f in files:
        p = str(f).replace("\\", "/").lower()
        if p.startswith(root):
            return 0
    return 2


def get_past_mistakes(project_memory: dict, project_dir: str = "") -> list[dict]:
    """Extract past mistakes from project memory, newest first within scope.

    With ``project_dir``, mistakes that name a file under the project come
    first, then ones that name no file, then ones that name a file elsewhere
    (a workspace-root store pools every sub-project's mining; a session in
    one project used to see another's traceback at the top of its banner,
    2026-09-10). Returns list of dicts with 'id', 'content' and 'scope'."""
    from windvane.lesson import teaches

    mistakes = []
    entries = project_memory.get("entries", [])

    # Sort by created_at descending (newest first)
    sorted_entries = sorted(entries, key=lambda x: x.get("created_at", 0), reverse=True)

    for entry in sorted_entries:
        if entry.get("archived_at"):
            continue  # acknowledged/hygiene-archived mistakes stay out of banners
        if entry.get("category") == "mistake" and not teaches(entry):
            continue  # a bare error the machine wrote down
        content = entry.get("content", "")
        category = entry.get("category", "")
        entry_id = entry.get("id", "")
        scope = _mistake_scope(entry, project_dir)

        # Check both MISTAKE: prefix and category="mistake"
        if content.upper().startswith("MISTAKE:"):
            mistake_text = (
                content[9:] if content.startswith("MISTAKE: ") else content[8:]
            )
            mistakes.append({"id": entry_id, "content": mistake_text, "scope": scope, "source": entry.get("source"), "related_files": entry.get("related_files") or []})
        elif category == "mistake":
            mistakes.append({"id": entry_id, "content": content, "scope": scope, "source": entry.get("source"), "related_files": entry.get("related_files") or []})
    if project_dir:
        mistakes.sort(key=lambda m: m["scope"])  # stable: newest first within a scope

    return mistakes


def get_project_rules(project_memory: dict) -> list[dict]:
    """Extract rules from project memory (always show these).
    Returns list of dicts with 'id' and 'content' keys."""
    rules = []
    entries = project_memory.get("entries", [])

    # Sort by relevance descending (most important first)
    sorted_entries = sorted(entries, key=lambda x: x.get("relevance", 5), reverse=True)

    for entry in sorted_entries:
        category = entry.get("category", "")
        if category == "rule":
            rules.append(
                {"id": entry.get("id", ""), "content": entry.get("content", ""),
                 "detector": entry.get("detector") or None}
            )

    return rules


def get_memory_counts(project_memory: dict) -> dict:
    """Get memory counts by category for summary display."""
    entries = project_memory.get("entries", [])
    counts = {}
    for entry in entries:
        cat = entry.get("category", "unknown")
        counts[cat] = counts.get(cat, 0) + 1
    counts["total"] = len(entries)
    return counts
