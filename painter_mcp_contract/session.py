import os
import subprocess
from pathlib import Path


def session_dir():
    root = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(root) / "SubstancePainterMCPNext" / "sessions"


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        account = os.environ["USERDOMAIN"] + "\\" + os.environ["USERNAME"]
        completed = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", account + ":(OI)(CI)F"],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
        if completed.returncode:
            raise OSError("Cannot protect bridge discovery directory with Windows ACL.")
    else:
        path.chmod(0o700)
