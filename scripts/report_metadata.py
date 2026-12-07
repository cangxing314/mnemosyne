"""Record the source checkout used to generate an evaluation report."""

from pathlib import Path
import subprocess


def code_revision() -> dict[str, str | bool | None]:
    root = Path(__file__).resolve().parent.parent
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True, timeout=3,
        ).strip()
        changed = subprocess.check_output(
            ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
            cwd=root, stderr=subprocess.DEVNULL, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "worktree_dirty": None}
    return {"commit": commit, "worktree_dirty": bool(changed.strip())}
