"""Deterministic, detached HEAD for disposable Git test directories only."""

import hashlib
import os
import shutil
import stat
import sys
import tempfile
import subprocess
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path


def load_fixture_head(folder: str, label: str = "initial") -> None:
    """Load an isolated snapshot of the test index without hooks, signing or branch updates."""
    root = Path(folder).resolve()
    git = ["git", "-C", str(root), "rev-parse"]
    gitdir = Path(subprocess.check_output([*git, "--absolute-git-dir"], text=True).strip())
    common = Path(subprocess.check_output([*git, "--path-format=absolute", "--git-common-dir"], text=True).strip())
    if common != Path(tempfile.gettempdir()).resolve() / "repo" / ".git" or not gitdir.is_relative_to(common):
        raise ValueError("expected a disposable repo fixture")
    tree = subprocess.check_output(["git", "-C", str(root), "write-tree"]).strip()
    who = b"Fixture <fixture@example.invalid> 1000000000 +0000"
    data = b"tree " + tree + b"\nauthor " + who + b"\ncommitter " + who + b"\n\n" + label.encode() + b"\n"
    obj = b"commit %d\0" % len(data) + data
    oid = hashlib.new("sha1" if len(tree) == 40 else "sha256", obj).hexdigest()
    path = common / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(zlib.compress(obj))
    (gitdir / "HEAD").write_text(oid + "\n", encoding="ascii")


@contextmanager
def fixture_directory():
    """Inherit Windows sandbox ACLs and remove Git's read-only loose objects."""
    root = Path(tempfile.gettempdir()) / ("at-" + uuid.uuid4().hex[:10])
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)

    def retry(func, path, err):
        if not isinstance(err, PermissionError):
            raise err
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)

    old_temp = tempfile.tempdir
    try:
        tempfile.tempdir = str(root)
        yield str(root)
    finally:
        tempfile.tempdir = old_temp
        if sys.version_info >= (3, 12):
            shutil.rmtree(root, onexc=retry)
        else:
            shutil.rmtree(root, onerror=lambda f, p, ei: retry(f, p, ei[1]))
