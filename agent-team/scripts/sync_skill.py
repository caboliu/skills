"""Preview or install the two local copies. Never mirror user directories or secrets."""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ("SKILL.md", "README.md", "LICENSE", "agents.json", "agents/openai.yaml",
         "scripts/team.py", "scripts/team.cmd", "scripts/team.ps1")
PATTERNS = ("references/*.md", "scenes/*.md", "schemas/*.json", "scripts/agent_team/*.py",
            "docs/*.md", "docs/Agent-Team操作手册.pdf")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def linked(p: Path) -> bool:
    return p.is_symlink() or (p.exists() and bool(getattr(p.lstat(), "st_file_attributes", 0) & 0x400))


def checked(root: Path, rel: Path) -> Path:
    path = root / rel
    if not path.resolve().is_relative_to(root) or any(linked(p) for p in [path, *path.parents] if p.is_relative_to(root)):
        raise ValueError(f"拒绝链接或越界目标 {path}")
    return path


def install(source: Path, target: Path, expected: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        tmp = Path(temp.name)
    try:
        shutil.copy2(source, tmp)
        if digest(tmp) != expected:
            raise OSError(f"源文件变化或复制失败 {source}")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def sync(targets: list[Path], backup: Path, apply: bool) -> int:
    files = {Path(name) for name in FILES}
    for pattern in PATTERNS:
        group = list(ROOT.glob(pattern))
        if not group:
            raise ValueError(f"缺少源文件 {pattern}")
        files.update(p.relative_to(ROOT) for p in group)
    hashes = {rel: digest(checked(ROOT, rel)) for rel in sorted(files)}
    changes = []
    roots = []
    for raw in targets:
        root = raw.expanduser().resolve()
        if (linked(raw.expanduser()) or root.name != "agent-team" or root.is_relative_to(ROOT)
                or ROOT.is_relative_to(root) or root in roots or backup.resolve().is_relative_to(root)):
            raise ValueError(f"安装目录无效或重复 {raw}")
        if root.exists() and any(root.iterdir()):
            marker = checked(root, Path("SKILL.md"))
            if not marker.is_file() or "name: agent-team" not in marker.read_text(encoding="utf-8-sig").splitlines():
                raise ValueError(f"目标并非已有 agent-team 安装 {root}")
        roots.append(root)
        for rel, sha in hashes.items():
            dst = checked(root, rel)
            old = digest(dst) if dst.exists() else None
            if old != sha:
                changes.append((root, rel, old, backup / str(len(roots)) / rel))
                print("更新" if old else "新增", dst)
    print(f"{len(roots)} 个目标，每端 {len(files)} 个受管文件，差异 {len(changes)}")
    if not apply or not changes:
        return len(changes)
    if backup.resolve().is_relative_to(ROOT):
        raise ValueError("备份必须在源目录外")
    backup.mkdir(parents=True, exist_ok=False)
    print("备份", backup)
    (backup / "targets.txt").write_text("\n".join(map(str, roots)), encoding="utf-8")
    for root, rel, old, saved in changes:
        if old:
            install(checked(root, rel), saved, old)
    applied = []
    new_dirs = set()
    try:
        for root, rel, old, saved in changes:
            dst = checked(root, rel)
            if (digest(dst) if dst.exists() else None) != old:
                raise OSError(f"目标被并发修改 {dst}")
            new_dirs.update(p for p in dst.parents if p.is_relative_to(root) and not p.exists())
            install(ROOT / rel, dst, hashes[rel])
            applied.append((root, rel, old, saved))
        for rel, sha in hashes.items():
            if digest(ROOT / rel) != sha or any(digest(checked(root, rel)) != sha for root in roots):
                raise OSError(f"校验失败 {rel}")
    except BaseException:
        failures = []
        for root, rel, old, saved in reversed(applied):
            try:
                dst = checked(root, rel)
                if digest(dst) != hashes[rel]:
                    raise OSError(f"保留外部修改 {dst}")
                if old:
                    install(saved, dst, old)
                else:
                    dst.unlink()
            except (ValueError, OSError) as err:
                failures.append(str(err))
        for folder in sorted(new_dirs, key=lambda d: len(d.parts), reverse=True):
            try:
                if folder.exists() and not linked(folder):
                    folder.rmdir()  # Empty directories created by this attempt only.
            except OSError:
                pass
        if failures:
            raise RuntimeError(f"部分回滚失败，备份位于 {backup}，详情 {failures}")
        raise
    print("SHA-256 校验通过")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, action="append", required=True)
    parser.add_argument("--backup", type=Path, default=Path.home() / ".local/share/agent-team/backups" /
                        datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    parser.add_argument("--apply", action="store_true", help="Without this option, only list differences")
    args = parser.parse_args()
    sync(args.target, args.backup.expanduser(), args.apply)
