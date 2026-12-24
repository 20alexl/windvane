"""The notes windvane puts in front of a session: a rule on what a command
runs and not on its text, a mistake only when it teaches something, and a
daemon that a command hook leaves alone."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from windvane import compliance as c
from windvane import lesson, rules, shelltext
from windvane.events.post_tool import _search_query, _searched_name

ROOT = Path(__file__).resolve().parents[1]
TMP = tempfile.gettempdir().replace("\\", "/")


def _hit(command, tool="Bash", detector=None):
    compiled, err = c.compile_detector(detector or rules.DESTRUCTIVE_DETECTOR)
    assert not err
    return c.call_matches(compiled, tool, {"command": command})


@pytest.mark.parametrize("command", [
    'rg -n "PID_FILE|taskkill|unhealthy" src | head -40',
    "grep -n 'x; rm -rf y' notes.txt",
    'git grep -n "DROP TABLE" -- docs',
    'git commit -m "stop; rm the old path, no more pkill"',
    "git commit -q -F - <<'E'\nTests: a killall fixture\n; rm -rf is gone\nE\n",
    "cat >> notes.md <<'E'\n- used (rm -rf build) and taskkill\nE\ngit status",
    "git branch -d merged/topic",
    "git rm -q --cached old.h",
    "git restore --staged a.py",
    "git restore -S a.py",
])
def test_text_and_safe_forms_are_not_destructive(command):
    assert _hit(command) is None


@pytest.mark.parametrize("command", [
    "rg -l old src | xargs rm -f",
    'rg -n "$(rm -rf build)" src',
    "rg --pre 'rm -rf x' foo; rm -rf x",
    "grep foo a.txt && rm -rf build",
    'git commit -m "x" && git push --force',
    'git commit -m "$(rm -rf build)"',
    "cat > x.sh <<'E'\nrm -rf build\nE\nbash x.sh",
    "cat > run.sh <<'E'\nrm -rf build\nE\n",  # a script can run in a later call
    "cat > $S <<'E'\nrm -rf build\nE\necho ok",
    "cat <<'E' | sh\nrm -rf build\nE\n",
    "ssh box <<'E'\nrm -rf /srv/data\nE\n",
    "cat <<E > out\n; rm -rf x\nE\n",  # unquoted: it can hold $( )
    "bash -c 'cd x; rm -rf build'",
    'echo "open quote; rm -rf build',
    "git branch -D topic",
    "git branch --delete --force topic",
    "git restore a.py",
    "git restore --staged --worktree a.py",
    "git rm old.txt",
])
def test_what_a_command_runs_is_still_caught(command):
    assert _hit(command) is not None


def test_a_powershell_path_ending_in_a_backslash_hides_nothing():
    assert _hit('sls foo "C:\\x\\"; Remove-Item -Recurse "C:\\y"', "PowerShell") is not None


def test_a_persons_own_pattern_sees_the_whole_command():
    own = {"tools": ["Bash"], "command": r"\bgrep\s+-r\b|taskkill"}
    assert _hit("grep -r foo .", detector=own) and _hit("rg taskkill", detector=own)


def test_a_rule_seeded_with_the_earlier_pattern_reads_as_the_current_one():
    [earlier] = rules._EARLIER_PATTERNS
    stored = {**rules.DESTRUCTIVE_DETECTOR, "command": earlier}
    assert re.search(earlier, "git branch -d x", re.IGNORECASE)
    assert _hit("git branch -d x", detector=stored) is None
    assert _hit("rm -rf build", detector=stored) is not None
    compiled, _ = c.compile_detector(stored)
    assert compiled["unattended"] == "deny" and stored["command"] == earlier  # the stored rule is not rewritten


def _hits(command, tool="Bash"):
    compiled, _ = c.compile_detector(rules.DESTRUCTIVE_DETECTOR)
    rule = {"id": "r1", "content": "No destructive commands without asking.", "compiled": compiled}
    return c.match_call([rule], tool, {"command": command})


@pytest.mark.parametrize("command", [
    "rm -rf /tmp/probe", f"rm -f {TMP}/a/b.txt && ls", "ls; rm -r tools/__pycache__ 2>/dev/null", "rm /work/made.txt",
    f'Remove-Item -Recurse -Force "{TMP}/x" -ErrorAction SilentlyContinue',
])
def test_a_throwaway_delete_gets_no_note(command):
    tool = "PowerShell" if command.startswith("Remove") else "Bash"
    hits = _hits(command, tool)
    assert hits and c.needs_no_note(hits, tool, {"command": command}, ["/work/made.txt"])


@pytest.mark.parametrize("command", [
    "rm -rf build", "rm -rf /tmp", "rm -rf /tmp/", "rm -rf /tmp/*", "rm -rf /tmp/../home/x", "rm -rf /tmp/$X", "rm -rf $T/x",
    "rm -rf /tmp/a build", "rm -rf /tmp/a; rm -rf build", "rm -rf /tmp/a && git reset --hard", "rm other/made.txt",
    "find . | xargs rm -f; rm /tmp/a/b", "rm -rf .scratch/wt",
])
def test_every_other_delete_keeps_its_note(command):
    hits = _hits(command)
    assert hits and not c.needs_no_note(hits, "Bash", {"command": command}, ["/work/made.txt"])


def test_a_throwaway_delete_is_still_refused_when_nobody_is_there():
    hits = _hits("rm -rf /tmp/probe")
    assert c.should_deny(hits, "bypassPermissions", {"stall": {"autonomy": True}}) == hits or hits[0]["unattended"] == "deny"


def test_the_whole_rule_once_a_compaction_then_one_line():
    state: dict = {}
    hits = _hits("rm -rf build")
    first = c.rule_note(state, hits, "bypassPermissions")
    again = c.rule_note(state, hits, "bypassPermissions", "Every target is a path this session created.")
    assert first == c.rule_text(hits, "bypassPermissions")
    assert "[r1] No destructive commands without asking. -- command ~" in again
    assert "Every target is a path" in again and len(again) < len(first) / 2
    json.dumps(state)
    state["pressure"] = {"cycle": 1}
    assert c.rule_note(state, hits, "bypassPermissions") == first


@pytest.mark.parametrize("content, source, worth", [
    ("MISTAKE: KeyError: 'symbol'", "session_mining", False),
    ("MISTAKE: KeyError: 'symbol' — Fix: Eight orders and eight fills, which is what I expected.", "session_mining", False),
    ("MISTAKE: TypeError: wasi.getImportObject is not a function — Fix: this WASI has no `getImportObject`; pass `wasiImport`.", "session_mining", True),
    ("MISTAKE: Type error: f() got multiple values for 'kind' - Fix: Check argument types and return values", "auto-detected", False),
    ("MISTAKE: Import error: Module 'numpy' not found - Fix: Install missing module: pip install numpy", "auto-detected", False),
    ("MISTAKE: dropped the index", "", True),
    ("MISTAKE: dropped the index", "log", True),
])
def test_a_machine_written_mistake_needs_a_fix_about_its_error(content, source, worth):
    entry = {"id": "m", "category": "mistake", "content": content, "source": source, "related_files": ["src/app.py"],
             "created_at": time.time(), "relevance": 9}
    assert lesson.teaches(entry) is worth
    from windvane.hot_reader import score_loaded_entries
    from windvane.storage import get_past_mistakes

    assert bool(get_past_mistakes({"entries": [entry]})) is worth
    assert bool(score_loaded_entries([entry], {"file_path": "src/app.py"})) is worth


def test_the_search_hint_is_for_one_code_name():
    assert _searched_name(_search_query("rg -n resolve_alais src")) == "resolve_alais"
    assert _searched_name(_search_query(r'grep -rn "\bAliasRegistery\b" src')) == "AliasRegistery"
    assert _searched_name(_search_query('rg "def load_modle" src')) == "load_modle"
    for command in ("cat run.log | rg load_modle", 'rg "test result" out.txt', "rg ERROR src", 'rg "waiting:" x', 'rg "a_b|c_d" src'):
        assert _searched_name(_search_query(command)) == "", command


def test_a_process_that_cannot_see_the_extras_never_judges_the_daemon(tmp_path):
    """The hook commands run python -S. With the search tier asked for, that
    process sees no packages, called the running daemon mismatched and
    stopped it at every session start that came through a command hook."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from windvane import daemon as d;"
            "d.MODEL_FILE.parent.mkdir(parents=True, exist_ok=True); d.MODEL_FILE.write_bytes(b'some/encoder@native');"
            "print(d._server_model_matches())")

    def judge(tier):
        env = {**os.environ, "WINDVANE_DIR": str(tmp_path / "store"), "WINDVANE_SEMANTIC": tier}
        return subprocess.run([sys.executable, "-S", "-c", code, str(ROOT)], env=env, capture_output=True, text=True, timeout=30).stdout.strip()

    assert judge("1") == "True"
    assert judge("0") == "False"  # the tier was switched off: that much it can see


def test_segments_follow_quotes_and_redirects():
    cut = [s.strip() for _sep, s in shelltext.segments("a 'x;y' 2>&1 | b && c \"d|e\"; f &> g") or []]
    assert cut == ["a 'x;y' 2>&1", "b", 'c "d|e"', "f &> g"]
    assert shelltext.segments("echo 'open") is None
