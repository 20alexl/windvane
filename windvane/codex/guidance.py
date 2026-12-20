"""Local file evidence for pre-tool reminders. No shell evaluation or writes."""

import ast
from pathlib import Path
import re

from windvane.codex.patches import _HEADER, patch_targets

_LIMIT = 256 * 1024
_READ = re.compile(
    r"""(?:cat(?:[ \t]+--)?|(?i:Get-Content)(?:[ \t]+(?i:-LiteralPath|-Path))?)"""
    r"""[ \t]+(?:'([^']+)'|"([^"]+)"|([^\s'"]+))"""
)


def _local(root: Path, name: str) -> Path | None:
    if not name or name.startswith(("//", "\\\\")) or "\0" in name:
        return None
    path = root / name
    if not path.is_relative_to(root) or ".." in path.parts:
        return None
    return path if path.resolve() == path else None


def read_path(name: str, args: dict, cwd: str) -> str:
    """Only explicit paths and single literal reads, within the hook cwd."""
    try:
        root = Path(cwd).resolve()
        if name in ("Read", "read_file"):
            path = args.get("file_path") or args.get("path")
        elif name == "Bash":
            hit = _READ.fullmatch(args.get("command", "").strip())
            if not hit:
                return ""
            path = next(p for p in hit.groups() if p)
            if path.startswith("-") or re.search(r"""[$*?{}\[\]~|;&<>()\x60'"\r\n]""", path):
                return ""
            base = args.get("workdir") or args.get("cwd")
            if base:
                root = _local(root, base)
                if not root or not root.is_dir():
                    return ""
        else:
            return ""
        target = _local(root, path)
        return str(target) if target and target.is_file() else ""
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return ""


def _proposed(file: Path, kind: str, body: list[str]):
    """Reconstruct only literal, unique, ordered matches. Preserve the line
    numbers of additions so an existing import cannot cause a new warning."""
    if kind == "Add File":
        if file.exists() or not all(line.startswith("+") for line in body):
            return None
        return [line[1:] for line in body], set(range(1, len(body) + 1))
    if kind != "Update File" or not file.is_file() or file.stat().st_size > _LIMIT:
        return None
    with file.open(encoding="utf-8-sig") as stream:
        text = stream.read(_LIMIT + 1)
    if len(text) > _LIMIT:
        return None
    original = text.splitlines()
    searchable = "\n" + "\n".join(original) + "\n"
    result, changed, offset = [], set(), 0
    boundaries = [i for i, line in enumerate(body) if line == "@@" or line.startswith("@@ ")]
    if not boundaries or boundaries[0] or len(boundaries) > 32:
        return None
    for start, end in zip(boundaries, boundaries[1:] + [len(body)]):
        hunk = body[start + 1:end]
        if not all(line.startswith(("+", "-", " ")) for line in hunk):
            return None
        before = [line[1:] for line in hunk if not line.startswith("+")]
        if not before:
            return None
        needle = "\n" + "\n".join(before) + "\n"
        start_char = searchable.find(needle)
        if start_char == -1 or searchable.find(needle, start_char + 1) >= 0:
            return None
        at = searchable.count("\n", 0, start_char)
        if at < offset:
            return None
        result.extend(original[offset:at])
        for line in hunk:
            if line.startswith("+"):
                changed.add(len(result) + 1)
            if not line.startswith("-"):
                result.append(line[1:])
        offset = at + len(before)
    return result + original[offset:], changed


def proposed_imports(command: str, cwd: str) -> dict[str, str]:
    """Only import declarations cross the adapter boundary, never patch bodies."""
    if len(command) > _LIMIT or "import" not in command:
        return {}
    lines = command.splitlines()
    if lines[:1] != ["*** Begin Patch"] or lines[-1:] != ["*** End Patch"]:
        return {}
    root = Path(cwd).resolve()
    headers = [(i, match) for i, line in enumerate(lines) if (match := _HEADER.fullmatch(line))]
    if not headers or headers[0][0] != 1 or len(headers) > 32:
        return {}
    result, seen = {}, {}
    for n, (start, match) in enumerate(headers):
        try:
            path = next(iter(patch_targets(lines[start], cwd)))
            file = _local(root, path)
            if not file or file.suffix != ".py":
                continue
            if file in seen:
                result.pop(seen[file], None)
                continue
            seen[file] = path
            end = headers[n + 1][0] if n + 1 < len(headers) else len(lines) - 1
            proposed = _proposed(file, match[1], lines[start + 1:end])
            if not proposed:
                continue
            content, changed = proposed
            tree = ast.parse("\n".join(content))
            imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                       and any(i in changed for i in range(node.lineno, node.end_lineno + 1))]
            if imports:
                result[path] = "\n".join(ast.unparse(node) for node in sorted(imports, key=lambda n: n.lineno))
        except (OSError, ValueError, RuntimeError, SyntaxError, StopIteration):
            continue
    return result
