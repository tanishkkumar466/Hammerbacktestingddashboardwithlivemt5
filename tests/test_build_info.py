import sys

import version


def _fresh():
    version.build_commit.cache_clear()


def test_frozen_exe_reads_the_commit_written_at_build_time(tmp_path, monkeypatch):
    (tmp_path / version.BUILD_COMMIT_FILE).write_text("abc123\n", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _fresh()
    try:
        assert version.build_commit() == "abc123"
        assert version.build_line() == f"[BUILD] Hammer v{version.__version__} | commit abc123"
    finally:
        _fresh()


def test_frozen_exe_without_the_file_says_unknown_instead_of_calling_git(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("git called")))
    _fresh()
    try:
        assert version.build_commit() == "unknown"
    finally:
        _fresh()
