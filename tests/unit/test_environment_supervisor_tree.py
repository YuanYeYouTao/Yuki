import pytest

pytest.importorskip("termios")

from yuki.sandbox.environment_supervisor import children


def test_process_tree_keeps_parent_and_all_descendants_from_one_proc_view(monkeypatch, tmp_path):
    entries = [(10, 1), (11, 10), (12, 10), (13, 11)]
    entries.extend((i, i - 1) for i in range(100, 2100))
    for pid, parent in entries:
        directory = tmp_path / "proc" / str(pid)
        directory.mkdir(parents=True)
        (directory / "stat").write_text(f"{pid} (process with spaces) S {parent} 0 0")

    # Redirect only the supervisor's /proc root and exercise the real directory scan.
    monkeypatch.setattr(
        "yuki.sandbox.environment_supervisor.Path", lambda path: tmp_path / path.removeprefix("/")
    )
    assert children(10) == {10, 11, 12, 13}
    assert children(99) == set(range(99, 2100))
    assert children(4040) == {4040}
