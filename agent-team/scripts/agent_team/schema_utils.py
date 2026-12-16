"""Pure-stdlib JSON Schema validator and robust JSON extractor for structured outputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

from .constants import SCHEMAS_DIR
from .errors import TeamError
from .fs_utils import read_json


def load_schema(schema_name: str) -> tuple[str, dict[str, Any]]:
    """Load a built-in schema by name ('review', 'verify', 'acceptance') or explicit path."""
    if os.path.isfile(schema_name):
        path = os.path.realpath(schema_name)
    else:
        fname = schema_name if schema_name.endswith(".json") else f"{schema_name}.json"
        path = os.path.join(SCHEMAS_DIR, fname)
    if not os.path.isfile(path):
        raise TeamError(f"找不到 Schema 文件：{path}", 1)
    data = read_json(path)
    if not isinstance(data, dict):
        raise TeamError(f"Schema 根节点必须是对象：{path}", 1)
    return path, data


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw text, fenced ```json``` blocks, or trailing JSON."""
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass

    # Look for fenced ```json ... ``` blocks from last to first.
    fenced = re.findall(r"```(?:json)?\s*\r?\n(.*?)\r?\n```", cleaned, flags=re.S | re.I)
    for block in reversed(fenced):
        try:
            parsed = json.loads(block.strip())
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue

    # Fallback: scan backwards for valid JSON object.
    decoder = json.JSONDecoder()
    pos = len(cleaned)
    while True:
        idx = cleaned.rfind("{", 0, pos)
        if idx == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        pos = idx


def validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate JSON-decoded value against a subset of Draft 2020-12 JSON Schema."""
    errors: list[str] = []
    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(value, dict):
            return [f"{path}: 期望 object，实际为 {type(value).__name__}"]
        required = schema.get("required") or []
        for req in required:
            if req not in value:
                errors.append(f"{path}: 缺少必填字段 {req!r}")
        props = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            unknown = sorted(set(value) - set(props))
            if unknown:
                errors.append(f"{path}: 存在未定义字段 {', '.join(unknown)}")
        for k, v in value.items():
            if k in props:
                errors.extend(validate_against_schema(v, props[k], f"{path}.{k}"))
    elif expected_type == "array":
        if not isinstance(value, list):
            return [f"{path}: 期望 array，实际为 {type(value).__name__}"]
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                errors.extend(validate_against_schema(item, item_schema, f"{path}[{idx}]"))
    elif expected_type == "string":
        if not isinstance(value, str):
            return [f"{path}: 期望 string，实际为 {type(value).__name__}"]
    elif expected_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return [f"{path}: 期望 integer，实际为 {type(value).__name__}"]
    elif expected_type == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return [f"{path}: 期望 number，实际为 {type(value).__name__}"]
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            return [f"{path}: 期望 boolean，实际为 {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: 值 {value!r} 不在允许枚举 {schema['enum']} 内")
    return errors


def parse_and_validate_structured_output(text: str, schema_name: str) -> tuple[dict[str, Any], list[str]]:
    """Parse JSON from model response and validate against schema."""
    _, schema = load_schema(schema_name)
    obj = extract_json_object(text)
    if obj is None:
        return {}, [f"未能从返回结果中解析出有效 JSON（期望 schema={schema_name}）"]
    errors = validate_against_schema(obj, schema)
    return obj, errors


def compute_issue_fingerprint(issue: dict[str, Any]) -> str:
    """Compute a normalized candidate fingerprint for duplicate issue detection."""
    file_norm = str(issue.get("file") or "").replace("\\", "/").strip().lower()
    symbol = str(issue.get("symbol") or "").strip().lower()
    category = str(issue.get("category") or "").strip().lower()
    ac_id = str(issue.get("ac_id") or "").strip().upper()
    root_cause = re.sub(r"\s+", " ", str(issue.get("root_cause") or issue.get("title") or "").strip().lower())
    # Tokenize root cause core terms to tolerate slight phrasing variations
    tokens = sorted(set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", root_cause)))[:8]
    raw = "|".join([file_norm, symbol, category, ac_id, ",".join(tokens)])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
