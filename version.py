"""
Single source of truth for the Hammer app version.
Bump this before tagging / publishing a GitHub Release.
"""

import functools
import os
import sys

__version__ = "1.0.52"

BUILD_COMMIT_FILE = "_build_commit.txt"


@functools.lru_cache(maxsize=1)
def build_commit() -> str:
    """
    Git commit this code was built from: the file the exe build writes
    (HammerCandleBacktestDashboard.spec), else `git` on a source checkout
    ("-dirty" when tracked files differ from that commit), else "unknown".
    Never raises — a frozen exe has no git.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in (getattr(sys, "_MEIPASS", None), here):
        if not folder:
            continue
        try:
            with open(os.path.join(folder, BUILD_COMMIT_FILE), encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                return text
        except OSError:
            pass
    if getattr(sys, "frozen", False) or not os.path.isdir(os.path.join(here, ".git")):
        return "unknown"
    try:
        import subprocess

        no_window = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        run = functools.partial(
            subprocess.run, cwd=here, capture_output=True, text=True, timeout=5,
            creationflags=no_window,
        )
        head = run(["git", "rev-parse", "HEAD"])
        if head.returncode != 0 or not head.stdout.strip():
            return "unknown"
        dirty = run(["git", "diff", "--quiet", "HEAD", "--"]).returncode == 1
        return head.stdout.strip() + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


def build_line() -> str:
    return f"[BUILD] Hammer v{__version__} | commit {build_commit()}"
