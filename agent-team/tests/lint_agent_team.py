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
from agent_team.constants import CALLER_MODE_SOURCES, MODE_RANK, MODE_SOURCES, VALID_MODE_POLICIES, VALID_MODES
from agent_team.scenes import list_scenes
from agent_team.tasks import mode_requirements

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

    # 6. Mode/policy semantic separation, monotonic requirements & core docs coverage
    if "auto" in VALID_MODES:
        errors.append("constants.py: auto 不得注册为任务实际执行模式 VALID_MODES")
    if set(VALID_MODES) != {"light", "standard", "full"}:
        errors.append(f"constants.py: VALID_MODES 异常 -> {VALID_MODES}")
    if set(VALID_MODE_POLICIES) != {"auto", *VALID_MODES}:
        errors.append(f"constants.py: VALID_MODE_POLICIES 必须精确等于 auto + VALID_MODES -> {VALID_MODE_POLICIES}")
    if tuple(MODE_RANK.get(m) for m in ("light", "standard", "full")) != (1, 2, 3):
        errors.append(f"constants.py: MODE_RANK 顺序异常 -> {MODE_RANK}")
    if set(CALLER_MODE_SOURCES) != {"explicit", "pm_auto"} or not set(CALLER_MODE_SOURCES).issubset(set(MODE_SOURCES)):
        errors.append(f"constants.py: CALLER_MODE_SOURCES/MODE_SOURCES 定义异常 -> {CALLER_MODE_SOURCES} / {MODE_SOURCES}")

    expected_req_keys = {
        "require_ac": bool,
        "require_contract": bool,
        "required_contract_roles": list,
        "require_independent_review": bool,
        "required_review_roles": list,
        "require_independent_acceptance": bool,
    }
    reqs: dict[str, dict] = {}
    for m in VALID_MODES:
        try:
            req = mode_requirements(m)
            if not isinstance(req, dict):
                errors.append(f"tasks.py: mode_requirements({m!r}) 未返回 dict")
                continue
            mode_ok = True
            for k, tp in expected_req_keys.items():
                if k not in req or not isinstance(req[k], tp) or (tp is list and not all(isinstance(x, str) for x in req[k])):
                    errors.append(f"tasks.py: mode_requirements({m!r}) 缺少字段 {k} 或类型非 {tp.__name__}")
                    mode_ok = False
            if mode_ok:
                reqs[m] = req
        except Exception as err:
            errors.append(f"tasks.py: mode_requirements({m!r}) 调用失败：{err}")

    if set(reqs) == {"light", "standard", "full"}:
        for low, high in (("light", "standard"), ("standard", "full")):
            for bkey in ("require_ac", "require_contract", "require_independent_review", "require_independent_acceptance"):
                if reqs[low][bkey] and not reqs[high][bkey]:
                    errors.append(f"tasks.py: mode_requirements 单调性破坏：{low}.{bkey}=True 但 {high}.{bkey}=False")
            for lkey in ("required_contract_roles", "required_review_roles"):
                if not set(reqs[low][lkey]).issubset(set(reqs[high][lkey])):
                    errors.append(f"tasks.py: mode_requirements 单调性破坏：{low}.{lkey} 非 {high}.{lkey} 子集")
        for m in ("standard", "full"):
            try:
                local = mode_requirements(m, contract_scope="none")
                shared = mode_requirements(m, contract_scope="shared", parties=["PM", "BE"])
                if (local["require_contract"] or local["required_contract_roles"]
                        or not shared["require_contract"] or set(shared["required_contract_roles"]) != {"PM", "BE"}
                        or not reqs[m]["require_contract"] or set(reqs[m]["required_contract_roles"]) != {"FE", "BE"}):
                    errors.append(f"{m} 未区分无接口、明确参与方与保守默认契约")
                for req in (reqs[m], local, shared):
                    if not req["require_ac"] or not req["require_independent_review"]:
                        errors.append(f"{m} 缺少验收标准或独立评审")
                    if m == "full" and (not req["require_independent_acceptance"]
                                        or set(req["required_review_roles"]) != {"PR", "TR"}):
                        errors.append("full 必须要求双评审和独立验收")
            except (KeyError, TypeError, ValueError) as err:
                errors.append(f"{m} 非法门禁结构：{err}")

    for rel_doc, required_tokens in (
        ("SKILL.md", ("auto", "upgrade-mode", "--mode-source", "--to")),
        ("references/workflow.md", ("auto", "upgrade-mode", "--to", "settings.default_mode")),
    ):
        doc_path = os.path.join(ROOT, rel_doc)
        if not os.path.isfile(doc_path):
            errors.append(f"缺少核心模式规范文档：{rel_doc}")
            continue
        with open(doc_path, encoding="utf-8") as f:
            doc_text = f.read()
        for token in required_tokens:
            if token not in doc_text:
                errors.append(f"{rel_doc}: 缺少核心命令或策略标识 {token!r}")

    if errors:
        print("LINT FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)

    print("LINT PASSED: syntax, UTF-8 no-BOM, agents.json, strict JSON schemas, scenes, links, mode policy, and secret scan all OK.")


if __name__ == "__main__":
    main()
