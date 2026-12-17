"""Repository-owned data paths, shared by normal and live worktrees."""

import subprocess
from pathlib import Path

_CHECKOUT = Path(__file__).resolve().parents[2]


def _shared_root() -> Path:
    """The main checkout of a git worktree; without git (a ZIP download, no git installed) the
    checkout this file lives in."""
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=_CHECKOUT, text=True, encoding="utf-8", stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return _CHECKOUT
    return Path(common).parent


ROOT = _shared_root()
LIVE_ROOT = ROOT.with_name(ROOT.name + "-live")
FORGE_ROOT = ROOT.with_name(ROOT.name + "-forge")
WASI_ROOT = ROOT / ".forge" / "runtime" / "python-wasi"
