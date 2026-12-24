"""What a shell command runs, as opposed to the text it only carries.

The shipped rule detectors are regexes over the whole command, so a search
for the word "taskkill" or a commit message about "rm" matched like the
command itself. ``executed`` drops the text that cannot run: the arguments
of a search, a quoted commit message, and a quoted heredoc that is written
to a file or used as a commit message. ``without_throwaway_deletes`` takes
out the deletes that stay in throwaway places.

Both answer on the careful side: a command they cannot read (an open quote,
a substitution, a heredoc whose file a shell may then run) is kept whole or
is not called throwaway.
"""

from __future__ import annotations

import re
import tempfile
from typing import Iterable

SEARCH_EXES = frozenset({"grep", "egrep", "fgrep", "rg", "select-string", "sls", "findstr"})

# Text that can itself run something: $( ), backticks, <( ) and >( ).
_SUBSTITUTES = re.compile(r"\$\(|`|[<>]\(")
# Options of a search that start another program.
_SEARCH_RUNS = re.compile(r"\s--pre\b|\s-O|\s--open-files-in-pager\b")
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"])(\w+)\1([^\n]*)\n(.*?)^[ \t]*\2[ \t]*(?=$|\))", re.DOTALL | re.MULTILINE)
_HEREDOC_TEXT_CMD = re.compile(r"(?:^|[;&|(\n])\s*(?:cat|tee|git\s+(?:-C\s+\S+\s+)?(?:commit|tag|notes))\b[^;&|\n]*$")
_DOCUMENT = re.compile(r"\.(?:md|markdown|txt|rst|log|csv|json|ya?ml|toml|html?)(?=[\"'\s]|$)", re.IGNORECASE)
# Anything that could run a file the same command just wrote.
_RUNNER = re.compile(
    r"(?:^|[\s;&|(/\\])(?:ba|z|da|k)?sh\b|\b(?:source|eval|exec|pwsh|powershell|cmd|ssh|sudo|xargs|python[\d.]*|py|node|perl|ruby|psql|sqlite3|mysql)\b"
    r"|(?:^|[;&|(\s])\.{1,2}[\\/]|(?:^|[;&|]\s*)\.\s|\bchmod\b",
    re.IGNORECASE | re.MULTILINE,
)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'", re.DOTALL)
_GIT_MESSAGE = re.compile(r"\s*git\s+(?:-C\s+\S+\s+)?(?:commit|tag|notes)\b")


def segments(command: str, powershell: bool = False) -> "list[tuple[str, str]] | None":
    """The command cut at the shell's separators outside quotes, as
    (separator before it, text). None when a quote never closes."""
    out: list[tuple[str, str]] = []
    escape = "`" if powershell else "\\"
    sep, start, i, quote, n = "", 0, 0, "", len(command)
    while i < n:
        ch = command[i]
        if quote:
            if ch == escape and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == escape:
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        # The & of 2>&1 and &> is a redirect, not a separator.
        redirect = ch == "&" and (command[i - 1 : i] in (">", "<") or command[i + 1 : i + 2] == ">")
        if ch in ";\n|&" and not redirect:
            two = command[i : i + 2]
            width = 2 if two in ("&&", "||", "|&") else 1
            out.append((sep, command[start:i]))
            sep = command[i : i + width]
            i += width
            start = i
            continue
        i += 1
    if quote:
        return None
    out.append((sep, command[start:]))
    return out


def exe_of(segment: str) -> str:
    """The program a segment starts, lower case, without folder or .exe."""
    words = segment.split(None, 1)
    if not words:
        return ""
    exe = words[0].strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return exe[:-4] if exe.endswith(".exe") else exe


def is_search(segment: str) -> bool:
    return exe_of(segment) in SEARCH_EXES or bool(re.match(r"\s*git\s+(?:-C\s+\S+\s+)?grep\b", segment))


def _without_heredoc_text(command: str) -> str:
    """Drop quoted heredoc bodies that are only text."""
    kept, last = [], 0
    for m in _HEREDOC.finditer(command):
        head = command[: m.start()]
        rest = m.group(3)
        reader = _HEREDOC_TEXT_CMD.search(head)
        if not reader or "|" in rest or _RUNNER.search(head + rest + command[m.end() :]):
            continue
        # A script written now can run later, where nothing sees its text:
        # only a document or a commit message is certain to stay text.
        if "git" not in reader.group(0).split() and not _DOCUMENT.search(reader.group(0) + rest):
            continue
        kept.append(command[last : m.start(4)])
        last = m.end(4)
    kept.append(command[last:])
    return "".join(kept)


def executed(command: str, powershell: bool = False) -> str:
    """The command without the text that cannot run."""
    text = command if powershell else _without_heredoc_text(command)
    parts = segments(text, powershell)
    if parts is None:
        return text
    out = []
    for sep, seg in parts:
        if _SUBSTITUTES.search(seg):
            pass
        elif is_search(seg) and not _SEARCH_RUNS.search(seg):
            seg = " search "
        elif _GIT_MESSAGE.match(seg):
            seg = _QUOTED.sub('""', seg)
        out.append(sep + seg)
    return "".join(out)


_DELETE_EXES = frozenset({"rm", "remove-item", "ri", "del", "erase", "rmdir", "rd"})
_CACHE_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").lower()


def _temp_roots() -> "list[str]":
    root = _norm(tempfile.gettempdir())
    roots = ["/tmp", "/var/tmp", root]
    drive = re.match(r"([a-z]):/(.*)", root)
    if drive:  # Git Bash spells the same folder /c/...
        roots.append(f"/{drive.group(1)}/{drive.group(2)}")
    return roots


def _throwaway(path: str, created: "set[str]", roots: "list[str]") -> bool:
    p = _norm(path)
    if not p or ".." in p.split("/") or re.search(r"[$`~{]", p):
        return False
    if any(p.startswith(r + "/") and p[len(r) :].strip("/*?") for r in roots):
        return True
    if re.search(r"[*?\[]", p):
        return False
    return p.rsplit("/", 1)[-1] in _CACHE_NAMES or p in created


def without_throwaway_deletes(command: str, created: Iterable[str] = (), powershell: bool = False) -> "str | None":
    """The command without its deletes, when every target of each is in the
    temp folder, a tool cache, or a path this session created (named by the
    same full path). None when a delete has another target or cannot be
    read, or when there is none. The caller looks at what is left."""
    parts = segments(executed(command, powershell), powershell)
    if parts is None:
        return None
    made = {_norm(str(c)) for c in created}
    roots = _temp_roots()
    rest, found = [], False
    for sep, seg in parts:
        if exe_of(seg) not in _DELETE_EXES:
            rest.append(sep + seg)
            continue
        targets = []
        for a, b, c in re.findall(r"\"([^\"]*)\"|'([^']*)'|(\S+)", seg)[1:]:
            word = a or b or c
            if c and (c.startswith("-") or re.match(r"\d?>|&>", c) or c.lower() in ("silentlycontinue", "stop")):
                continue
            targets.append(word)
        if not targets or not all(_throwaway(t, made, roots) for t in targets):
            return None
        rest.append(sep)
        found = True
    return "".join(rest) if found else None
