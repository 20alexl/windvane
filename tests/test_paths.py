"""Project resolution: which project a file belongs to."""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_the_engine_package_carries_no_project_marker():
    """A module named like a marker (the install check was ``setup.py`` once)
    makes the resolver take the package for a project of its own, and every
    edit inside it is filed under ``<repo>/windvane``."""
    from windvane.paths import _PROJECT_MARKERS

    present = sorted(m for m in _PROJECT_MARKERS if (REPO / "windvane" / m).exists())
    assert present == []


def test_a_file_inside_the_engine_package_resolves_to_the_repository():
    from windvane.paths import _normalize_path, resolve_project_for_file

    resolved = resolve_project_for_file(str(REPO / "windvane" / "tools.py"), str(REPO))
    assert resolved == _normalize_path(str(REPO))


def test_a_file_outside_the_working_directory_resolves_to_its_own_project(tmp_path, monkeypatch):
    """With no workspace root the resolver used to answer the working
    directory for any file outside it, so the session-start banner listed
    another project's files under the current project's name."""
    from windvane.paths import _normalize_path, resolve_project_for_file

    here = tmp_path / "here"
    other = tmp_path / "other" / "game"
    (here).mkdir()
    (other / "src").mkdir(parents=True)
    (other / "package.json").write_bytes(b"{}")
    (other / "src" / "Fx.luau").write_bytes(b"")
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "a.txt").write_bytes(b"")
    monkeypatch.chdir(here)
    assert resolve_project_for_file(str(other / "src" / "Fx.luau")) == _normalize_path(str(other))
    assert resolve_project_for_file(str(loose / "a.txt")) != _normalize_path(str(here))
