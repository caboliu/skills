#!/usr/bin/env python3
"""Static and structural linter for Agent Team."""

from __future__ import annotations

import json
import os
import py_compile
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_team.config import load_agents_registry
from agent_team.scenes import list_scenes

SECRET_SCAN_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{24,}|ghp_[A-Za-z0-9]{24,}|AIza[0-9A-Za-z_-]{30,}|-----BEGIN [A-Z ]+PRIVATE KEY-----)"
)
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def check_strict_schema(node: dict, path: str, errors: list[str]) -> None:
    if node.get("type") == "object":
        if node.get("additionalProperties") is not False:
            errors.append(f"{path}: object 缺少 additionalProperties: false（Codex --output-schema 严格模式要求）")
        props = node.get("properties") or {}
        req = set(node.get("required") or [])
        missing = sorted(set(props) - req)
        if missing:
            errors.append(f"{path}: 以下属性未列入 required（Codex 严格模式要求）：{', '.join(missing)}")
        for k, sub in props.items():
            if isinstance(sub, dict):
                check_strict_schema(sub, f"{path}.{k}", errors)
    elif node.get("type") == "array":
        items = node.get("items")
        if isinstance(items, dict):
            check_strict_schema(items, f"{path}[]", errors)


def main() -> None:
    errors: list[str] = []

    # 1. Python syntax check & UTF-8 no-BOM check
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", ".venv", ".agent-team-runtime")]
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, ROOT).replace("\\", "/")
            if fname.endswith((".py", ".json", ".md", ".yaml", ".yml")):
                with open(full, "rb") as f:
                    raw_bytes = f.read()
                if raw_bytes.startswith(b"\xef\xbb\xbf"):
                    errors.append(f"{rel}: 包含 UTF-8 BOM，可能导致 Windows 下 Rust/CLI 工具解析失败")
                text = raw_bytes.decode("utf-8", errors="replace")
                if not rel.startswith("tests/") and SECRET_SCAN_RE.search(text):
                    errors.append(f"{rel}: 检测到疑似明文密钥或私钥内容")
            if fname.endswith(".py"):
                try:
                    py_compile.compile(full, doraise=True)
                except py_compile.PyCompileError as err:
                    errors.append(f"{rel}: Python 语法错误：{err}")

    # 2. agents.json validation
    try:
        registry = load_agents_registry(os.path.join(ROOT, "agents.json"))
        if len(registry) < 3:
            errors.append("agents.json 成员过少")
    except Exception as err:
        errors.append(f"agents.json 校验失败：{err}")

    # 3. Strict JSON Schemas
    schemas_dir = os.path.join(ROOT, "schemas")
    for name in ("review.json", "verify.json", "acceptance.json"):
        spath = os.path.join(schemas_dir, name)
        if not os.path.isfile(spath):
            errors.append(f"缺少 schema 文件：schemas/{name}")
            continue
        try:
            with open(spath, encoding="utf-8") as f:
                data = json.load(f)
            check_strict_schema(data, f"schemas/{name}", errors)
        except Exception as err:
            errors.append(f"schemas/{name} 解析失败：{err}")

    # 4. Scenes validation
    try:
        scenes = list_scenes()
        expected = {"ask", "plan", "implement", "review", "verify", "accept"}
        found = {s["id"] for s in scenes}
        if not expected.issubset(found):
            errors.append(f"缺少核心场景：{sorted(expected - found)}")
        for sc in scenes:
            if sc["schema"]:
                spath = os.path.join(schemas_dir, f"{sc['schema']}.json")
                if not os.path.isfile(spath):
                    errors.append(f"场景 {sc['id']} 引用了不存在的 schema：{sc['schema']}")
    except Exception as err:
        errors.append(f"场景校验失败：{err}")

    # 5. Relative markdown links check
    md_files = [os.path.join(ROOT, "SKILL.md"), os.path.join(ROOT, "README.md")]
    for folder in ("references", "docs"):
        d = os.path.join(ROOT, folder)
        if os.path.isdir(d):
            for fname in os.listdir(d):
                if fname.endswith(".md"):
                    md_files.append(os.path.join(d, fname))
    for md in md_files:
        if not os.path.isfile(md):
            continue
        with open(md, encoding="utf-8") as f:
            content = f.read()
        for target in MD_LINK_RE.findall(content):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            clean = target.split("#")[0]
            if not clean:
                continue
            resolved = os.path.normpath(os.path.join(os.path.dirname(md), clean))
            if not os.path.exists(resolved):
                rel_md = os.path.relpath(md, ROOT).replace("\\", "/")
                errors.append(f"{rel_md}: 链接目标不存在 -> {target}")

    if errors:
        print("LINT FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)

    print("LINT PASSED: syntax, UTF-8 no-BOM, agents.json, strict JSON schemas, scenes, links, and secret scan all OK.")


if __name__ == "__main__":
    main()
