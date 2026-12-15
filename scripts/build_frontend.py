"""Build the shared Vue frontend and copy its output into a staged backend."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _frontend_dist(root: Path) -> Path:
    dist = Path(root) / "admin/ui/dist"
    missing = [name for name in ("index.html", "login.html", "join.html")
               if not (dist / name).is_file()]
    if not (dist / "assets").is_dir():
        missing.append("assets/")
    if missing:
        raise RuntimeError("Incomplete frontend output in admin/ui/dist: " + ", ".join(missing))
    return dist


def build_frontend(root: Path) -> Path:
    """Build admin/ui with npm; a failed command must stop packaging."""
    ui = Path(root) / "admin/ui"
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise RuntimeError("Building admin/ui requires npm and Node.js 20.19+")
    if not (ui / "node_modules").is_dir():
        subprocess.run([npm, "ci"], cwd=ui, check=True)
    subprocess.run([npm, "run", "build"], cwd=ui, check=True)
    return _frontend_dist(root)


def stage_frontend(destination: Path, root: Path) -> Path:
    """Copy only the built frontend into a new backend staging directory."""
    source = _frontend_dist(root)
    target = Path(destination) / "admin/ui/dist"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    return target
