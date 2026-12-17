"""Hardened multi-agent CLI & ACP adapters with native permission enforcement."""

from __future__ import annotations

import errno
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, TextIO

from .constants import (
    AUTH_ERROR_RE,
    CMD_SPECIAL_RE,
    MAX_CLI_PROMPT_BYTES,
    VERSION,
)
from .errors import TeamError, say
from .fs_utils import build_child_env, heartbeat_seconds, strip_ansi, timeout_minutes
from .schema_utils import extract_json_object

# ACP tool kinds/titles that mutate files, execute arbitrary code, or alter external state.
ACP_MUTATING_KINDS = frozenset({"edit", "write", "delete", "move", "execute", "terminal", "bash", "shell", "mutation"})
ACP_MUTATING_TITLE_RE = re.compile(
    r"\b(write|edit|patch|delete|remove|rm|mv|chmod|git\s+(commit|push|reset|checkout|rebase|merge)|"
    r"drop\s+table|alter\s+table|migrate|deploy|publish|curl\s+-X\s*(POST|PUT|DELETE|PATCH))\b",
    re.I,
)
ACP_READONLY_KINDS = frozenset({"read", "search", "grep", "list", "glob", "view", "fetch", "think"})


def format_cmd(parts: list[str]) -> str:
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


def normalize_launch_cmd(args: list[str]) -> list[str]:
    """Adapt Windows script wrappers (.cjs/.js via node, .ps1 via sibling .cmd or PowerShell)."""
    if os.name != "nt" or not args:
        return args
    prog = args[0]
    resolved = shutil.which(prog) if not os.path.isfile(prog) else prog
    target = resolved or prog
    low = target.lower()
    if low.endswith((".cjs", ".mjs", ".js")):
        return [shutil.which("node") or "node", target, *args[1:]]
    if low.endswith(".ps1"):
        cmd_sibling = target[:-4] + ".cmd"
        if os.path.isfile(cmd_sibling):
            return [cmd_sibling, *args[1:]]
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", target, *args[1:]]
    return [target, *args[1:]]


def terminate_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(3)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass


def _log_slice(log: TextIO, start: int, max_chars: int | None = None) -> str:
    try:
        log.flush()
    except OSError:
        pass
    name = getattr(log, "name", None)
    if isinstance(name, str) and os.path.exists(name):
        with open(name, encoding="utf-8", errors="replace") as f:
            f.seek(start)
            return f.read(max_chars) if max_chars is not None else f.read()
    try:
        pos = log.tell()
        log.seek(start)
        data = log.read(max_chars) if max_chars is not None else log.read()
        log.seek(pos)
        return data
    except OSError:
        return ""


def _log_tail(log: TextIO, start: int, limit: int = 400) -> str:
    return strip_ansi(_log_slice(log, start)).strip()[-limit:]


def _run_subprocess(
    args: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_data: str | None,
    stderr: TextIO,
    timeout: float,
) -> tuple[int, str]:
    launch = normalize_launch_cmd(args)
    try:
        proc = subprocess.Popen(
            launch,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=(os.name == "posix"),
        )
    except OSError as err:
        if err.errno == errno.E2BIG or getattr(err, "winerror", None) == 206:
            raise TeamError("任务内容超过系统单条命令的长度上限，请精简任务或使用文件引用", 1)
        raise
    try:
        stdout, _ = proc.communicate(stdin_data, timeout=timeout)
        return proc.returncode, stdout or ""
    except BaseException:
        terminate_process(proc)
        raise


def _prepare_cli_prompt(prompt: str, cmd: list[str] | None = None, runtime_dir: str | None = None) -> tuple[str, str | None]:
    """Avoid Windows .cmd/.bat truncation and OS command-line length limits."""
    needs_file = len(prompt.encode("utf-8")) > MAX_CLI_PROMPT_BYTES
    if not needs_file and os.name == "nt" and cmd:
        target = normalize_launch_cmd(cmd)[0].lower()
        if target.endswith((".cmd", ".bat")) and CMD_SPECIAL_RE.search(prompt):
            needs_file = True
    if not needs_file:
        return prompt, None
    parent = runtime_dir or tempfile.gettempdir()
    os.makedirs(parent, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="team-prompt-", suffix=".txt", dir=parent)
    os.close(fd)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(prompt)
    return (
        f"完整任务内容已写入文件 {path}。请先完整读取该文件，并严格按其中的全部要求与输出格式执行。",
        path,
    )


def evaluate_acp_permission(tool_call: dict[str, Any], write_allowed: bool, exec_allowed: bool) -> bool:
    """Enforce least-privilege ACP permission policy instead of blindly allowing all tool calls."""
    kind = str(tool_call.get("kind") or "").strip().lower()
    title = str(tool_call.get("title") or "").strip()

    # Never allow git commit/push/deploy/drop table automatically via ACP
    if re.search(r"\b(git\s+(commit|push|reset\s+--hard|force)|drop\s+table|deploy|publish)\b", title, re.I):
        return False

    if write_allowed:
        return True

    # Read-only mode: deny any file mutation or unapproved execution
    if kind in ACP_MUTATING_KINDS:
        if kind in ("execute", "terminal", "bash", "shell") and exec_allowed and not ACP_MUTATING_TITLE_RE.search(title):
            return True
        return False
    if ACP_MUTATING_TITLE_RE.search(title):
        return False
    if kind in ACP_READONLY_KINDS or not kind:
        return True
    return False


def call_codex(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
) -> dict[str, Any]:
    """Invoke Codex CLI with native read-only / workspace-write sandbox, JSONL events, and output schema."""
    sandbox = "workspace-write" if write else "read-only"
    fd, out = tempfile.mkstemp(prefix="team-codex-out.", suffix=".txt")
    os.close(fd)
    try:
        args = list(member["cmd"]) + ["exec"]
        if resume:
            args += ["resume"]
        args += ["--skip-git-repo-check"]
        if resume:
            args += ["-c", f"sandbox_mode={json.dumps(sandbox)}"]
        else:
            args += ["-C", folder, "-s", sandbox]
        if model:
            args += ["-m", model]
        if effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        if schema_path:
            args += ["--output-schema", schema_path]
        for img in images or []:
            args += ["-i", img]
        args += ["--json", "-o", out]
        if resume:
            args += [resume]
        args += ["-"]

        env = build_child_env(member.get("env_file", ""))
        # Standalone npm shims do not have the desktop host's registered package identity.
        if os.path.basename(args[0]).lower() in ("codex.cmd", "codex.ps1"):
            env.pop("CODEX_WINDOWS_REGISTERED_CORE", None)
        start = log.tell()
        returncode, stdout = _run_subprocess(
            args,
            cwd=folder,
            env=env,
            stdin_data=prompt or "",
            stderr=log,
            timeout=max(1.0, deadline - time.time()),
        )

        thread_id = resume or ""
        last_agent_msg = ""
        reported_model = ""
        event_errors: list[str] = []
        for line in stdout.splitlines():
            line_s = line.strip()
            if not line_s.startswith("{"):
                continue
            try:
                ev = json.loads(line_s)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "thread.started" and ev.get("thread_id"):
                thread_id = str(ev["thread_id"])
            if not reported_model and isinstance(ev.get("model"), str) and ev["model"].strip():
                reported_model = ev["model"].strip()
            if etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    last_agent_msg = str(item["text"])
            elif etype in ("error", "turn.failed"):
                msg = str(ev.get("message") or (ev.get("error") or {}).get("message") or ev)
                event_errors.append(msg[:300])

        if not reported_model:
            stderr_hdr = strip_ansi(_log_slice(log, start, 16384))
            m_hdr = re.search(r"^model:\s*(\S+)", stderr_hdr, re.M)
            if m_hdr:
                reported_model = m_hdr.group(1)

        file_answer = ""
        if os.path.exists(out):
            with open(out, encoding="utf-8", errors="replace") as f:
                file_answer = f.read()
        answer = file_answer if file_answer.strip() else last_agent_msg
    finally:
        if os.path.exists(out):
            try:
                os.remove(out)
            except OSError:
                pass

    if returncode != 0 or not answer.strip():
        tail = "；".join(event_errors) or _log_tail(log, start) or strip_ansi(stdout).strip()[-400:]
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        prefix = "Codex 尚未登录，请先在终端执行 `codex login`：" if needs_login else f"Codex 运行失败（退出码 {returncode}）："
        raise TeamError(prefix + (tail or "请查看执行日志"))

    problems: list[str] = []
    if event_errors:
        problems.append("Codex 运行期间报告错误：" + "；".join(event_errors))
    if model and reported_model and reported_model != model:
        problems.append(f"实际模型与请求不一致：请求 {model}，实际报告 {reported_model}")

    return {
        "answer": answer,
        "session": thread_id,
        "requested_model": model or "default",
        "reported_model": reported_model,
        "model_verified": bool(reported_model),
        "actual_model": reported_model or f"{model or 'default'} (unverified)",
        "sandbox": sandbox,
        "problems": problems,
    }


def call_claude(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
) -> dict[str, Any]:
    """Invoke Claude Code CLI with strict read-only tool restrictions when write=False."""
    args = list(member["cmd"]) + ["-p", "--output-format", "json"]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    if resume:
        args += ["--resume", resume]
    if schema_path:
        with open(schema_path, encoding="utf-8") as f:
            args += ["--json-schema", f.read()]

    if not write:
        disallowed = ["Edit", "Write", "NotebookEdit"]
        if not exec_allowed:
            disallowed.append("Bash")
        args += ["--disallowedTools", ",".join(disallowed)]
        args += ["--permission-mode", "plan"]
    else:
        if os.name == "nt":
            args += ["--permission-mode", "acceptEdits"]
        else:
            box = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True}}
            args += ["--permission-mode", "acceptEdits", "--settings", json.dumps(box)]

    start = log.tell()
    rc, stdout = _run_subprocess(
        args,
        cwd=folder,
        env=build_child_env(member.get("env_file", "")),
        stdin_data=prompt or "",
        stderr=log,
        timeout=max(1.0, deadline - time.time()),
    )
    data = extract_json_object(stdout)
    if rc != 0:
        tail = (
            str((data or {}).get("result") or "")[:300]
            or strip_ansi(stdout).strip()[-400:]
            or _log_tail(log, start)
        )
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        raise TeamError(
            ("Claude Code 尚未登录：" if needs_login else f"Claude Code 非零退出（code={rc}）：") + (tail or "查看日志")
        )
    if not data:
        tail = strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        raise TeamError(("Claude Code 尚未登录：" if needs_login else "Claude Code 未返回有效结果：") + (tail or "查看日志"))
    if data.get("is_error"):
        text = str(data.get("result") or data)[:400]
        raise TeamError(("Claude Code 尚未登录：" if AUTH_ERROR_RE.search(text) else "Claude Code 报错：") + text)
    reported = str(data.get("model") or "")
    if not reported and isinstance(data.get("modelUsage"), dict) and data["modelUsage"]:
        reported = next(iter(data["modelUsage"].keys()))
    return {
        "answer": str(data.get("result", "")),
        "session": str(data.get("session_id", resume or "")),
        "requested_model": model or "default",
        "reported_model": reported,
        "model_verified": bool(reported),
        "actual_model": reported or f"{model or 'default'} (unverified)",
        "sandbox": "read-only-tools" if not write else "acceptEdits",
        "problems": [],
    }


def call_agy(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
    run_id: str = "",
) -> dict[str, Any]:
    """Invoke Antigravity standalone CLI (`agy`) for reverse calls (e.g., Codex -> Gemini)."""
    runtime_dir = os.path.join(folder, ".agent-team-runtime", run_id or "agy-tmp")
    cli_prompt, temp_prompt = _prepare_cli_prompt(prompt or "", member["cmd"], runtime_dir=runtime_dir)
    try:
        timeout_min = max(1, int((deadline - time.time()) / 60))
        args = list(member["cmd"]) + [
            "-p",
            cli_prompt,
            "--output-format",
            "json",
            "--print-timeout",
            f"{timeout_min}m",
        ]
        if not write:
            args += ["--sandbox"]
        if schema_path:
            args += ["--json-schema", schema_path]
        if model:
            args += ["--model", model]
        if effort and not re.search(r"-(low|medium|high|xhigh|max)$", model):
            args += ["--effort", effort]
        if resume:
            args += ["--conversation", resume]

        start = log.tell()
        rc, stdout = _run_subprocess(
            args,
            cwd=folder,
            env=build_child_env(member.get("env_file", "")),
            stdin_data=None,
            stderr=log,
            timeout=max(1.0, deadline - time.time()) + 60,
        )
    finally:
        if temp_prompt and os.path.exists(temp_prompt):
            try:
                os.remove(temp_prompt)
            except OSError:
                pass
    data = extract_json_object(stdout)
    if rc != 0:
        err_text = str((data or {}).get("error") or "")
        tail = err_text[:400] or strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        raise TeamError(
            ("Antigravity CLI 尚未登录：" if needs_login else f"Antigravity CLI 非零退出（code={rc}）：") + (tail or "查看日志")
        )
    if not data:
        tail = strip_ansi(stdout).strip()[-400:] or _log_tail(log, start)
        needs_login = bool(AUTH_ERROR_RE.search(tail))
        raise TeamError(("Antigravity CLI 尚未登录：" if needs_login else "Antigravity CLI 未返回结果：") + (tail or "查看日志"))
    error = str(data.get("error") or "")
    if "violation of Terms" in error or "PERMISSION_DENIED" in error:
        raise TeamError(f"Antigravity 账号权限拒绝：{error[:300]}。请勿自动重试并告知用户。")
    if not str(data.get("response") or "").strip():
        tail = error[:400] or _log_tail(log, start)
        raise TeamError(f"Antigravity CLI 未返回回答（{data.get('status')}）：{tail}")
    reported = str(data.get("model") or "")
    return {
        "answer": str(data["response"]),
        "session": str(data.get("conversation_id") or resume or ""),
        "requested_model": model or "default",
        "reported_model": reported,
        "model_verified": bool(reported),
        "actual_model": reported or f"{model or 'default'} (unverified)",
        "sandbox": "agy-sandbox" if not write else "agy-default",
        "problems": [],
    }


def call_zcode(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
) -> dict[str, Any]:
    if model:
        raise TeamError("ZCode 的模型需在其自身配置中选择，不能通过命令行覆盖。", 1)
    env = build_child_env(member.get("env_file", ""))
    builtin = os.path.join(
        os.path.dirname(os.path.realpath(member["cmd"][0])), "..", "config", "provider", "zcode-builtin.json"
    )
    if "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE" not in env and os.path.isfile(builtin):
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = os.path.realpath(builtin)
    cli_prompt, temp_prompt = _prepare_cli_prompt(prompt or "", member["cmd"])
    try:
        args = list(member["cmd"]) + ["-p", cli_prompt, "--cwd", folder, "--json"] + (["--resume", resume] if resume else [])
        start = log.tell()
        rc, stdout = _run_subprocess(
            args, cwd=folder, env=env, stdin_data=None, stderr=log, timeout=max(1.0, deadline - time.time())
        )
    finally:
        if temp_prompt and os.path.exists(temp_prompt):
            try:
                os.remove(temp_prompt)
            except OSError:
                pass
    data = extract_json_object(stdout)
    if rc != 0:
        tail = (strip_ansi(stdout) or _log_tail(log, start)).strip()[-400:]
        raise TeamError(f"ZCode 非零退出（code={rc}）：" + (tail or "查看日志"))
    if not data or not str(data.get("response") or "").strip():
        tail = (strip_ansi(stdout) or _log_tail(log, start)).strip()[-400:]
        raise TeamError("ZCode 未返回回答：" + (tail or "查看日志"))
    reported = str(data.get("model") or "")
    return {
        "answer": str(data["response"]),
        "session": str(data.get("sessionId") or resume or ""),
        "requested_model": model or "default",
        "reported_model": reported,
        "model_verified": bool(reported),
        "actual_model": reported or "zcode-default (unverified)",
        "sandbox": "snapshot-guarded",
        "problems": [] if write else ["ZCode 不提供原生只读沙箱，已使用事后目录快照护栏检查"],
    }


def call_openclaw(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
) -> dict[str, Any]:
    if resume:
        raise TeamError("OpenClaw 不支持原生会话续聊，请新建会话并在任务说明中携带上下文。", 1)
    args = list(member["cmd"]) + ["agent", "exec", "--message-file", "-", "--cwd", folder, "--json"]
    if model:
        args += ["--model", model]
    if effort and member.get("firm"):
        args += ["--thinking", effort]
    start = log.tell()
    rc, stdout = _run_subprocess(
        args,
        cwd=folder,
        env=build_child_env(member.get("env_file", "")),
        stdin_data=prompt or "",
        stderr=log,
        timeout=max(1.0, deadline - time.time()),
    )
    data = extract_json_object(stdout)
    err_field = (data or {}).get("error")
    err_msg = err_field.get("message") if isinstance(err_field, dict) else (str(err_field) if err_field else "")
    if rc != 0:
        why = str(err_msg or strip_ansi(stdout) or _log_tail(log, start))[:400]
        raise TeamError(f"OpenClaw 非零退出（code={rc}）：" + (why or "查看日志"))
    if not data or not str(data.get("final") or "").strip():
        why = str(err_msg or strip_ansi(stdout) or _log_tail(log, start))[:400]
        raise TeamError("OpenClaw 未返回回答：" + (why or "查看日志"))
    reported = str(data.get("model") or "")
    return {
        "answer": str(data["final"]),
        "session": "",
        "requested_model": model or "default",
        "reported_model": reported,
        "model_verified": bool(reported),
        "actual_model": reported or f"{model or 'default'} (unverified)",
        "sandbox": "snapshot-guarded",
        "problems": [] if write else ["OpenClaw 不提供原生只读沙箱，已使用事后目录快照护栏检查"],
    }


def call_acp(
    member: dict[str, Any],
    *,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    deadline: float,
) -> dict[str, Any]:
    """Hardened ACP JSON-RPC client with scene-aware permission policy."""
    start = log.tell()
    proc = subprocess.Popen(
        normalize_launch_cmd(list(member["cmd"])),
        cwd=folder,
        env=build_child_env(member.get("env_file", "")),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name == "posix"),
    )
    assert proc.stdin is not None and proc.stdout is not None
    inbox: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            inbox.put(line)
        inbox.put(None)

    threading.Thread(target=pump, daemon=True).start()
    state: dict[str, Any] = {"id": 0, "parts": [""], "mute": False, "denied": []}

    def exited_error() -> TeamError:
        tail = _log_tail(log, start)
        if tail and AUTH_ERROR_RE.search(tail):
            return TeamError("ACP 成员尚未登录：" + tail)
        return TeamError("ACP 成员中途退出：" + (tail or "查看日志"))

    def send(message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            raise exited_error()

    def incoming(message: dict[str, Any]) -> None:
        method, params = message.get("method"), message.get("params") or {}
        if method == "session/update" and not state["mute"]:
            update = params.get("update") or {}
            if update.get("sessionUpdate") == "agent_message_chunk" and (update.get("content") or {}).get("type") == "text":
                state["parts"][-1] += update["content"].get("text", "")
            elif update.get("sessionUpdate") == "tool_call":
                log.write(f"[工具] {update.get('kind', '')} {update.get('title', '')}\n")
                log.flush()
                state["parts"].append("")
        elif method == "session/request_permission":
            asked = params.get("toolCall") or {}
            opts = params.get("options") or []
            allowed = evaluate_acp_permission(asked, write_allowed=write, exec_allowed=exec_allowed)
            if allowed:
                option = next((o for k in ("allow_once", "allow_always") for o in opts if o.get("kind") == k), None)
                log.write(f"[允许] {asked.get('kind', '')} {asked.get('title', '')}\n")
                outcome = {"outcome": "selected", "optionId": option["optionId"]} if option else {"outcome": "cancelled"}
            else:
                reject_opt = next((o for k in ("reject_once", "reject_always") for o in opts if o.get("kind") == k), None)
                desc = f"{asked.get('kind', '')} {asked.get('title', '')}".strip()
                state["denied"].append(desc)
                log.write(f"[拒绝-权限策略] {desc}\n")
                outcome = (
                    {"outcome": "selected", "optionId": reject_opt["optionId"]}
                    if reject_opt
                    else {"outcome": "cancelled"}
                )
            log.flush()
            send({"id": message["id"], "result": {"outcome": outcome}})
        elif method and "id" in message:
            send({"id": message["id"], "error": {"code": -32601, "message": "not offered by this client"}})

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        state["id"] += 1
        send({"id": state["id"], "method": method, "params": params})
        while True:
            if time.time() > deadline:
                raise TeamError("超过时限未完成，已停止")
            try:
                line = inbox.get(timeout=5)
            except queue.Empty:
                continue
            if line is None:
                raise exited_error()
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == state["id"] and "method" not in message:
                if "error" in message:
                    err = message["error"]
                    err_text = str(err.get("message") if isinstance(err, dict) else err)
                    raise TeamError(f"ACP {method} 失败：{err_text[:400]}")
                return message.get("result") or {}
            incoming(message)

    try:
        hello = request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "agent-team", "version": VERSION},
            },
        )
        where = {"cwd": folder, "mcpServers": []}
        if resume:
            can = hello.get("agentCapabilities") or {}
            if isinstance((can.get("sessionCapabilities") or {}).get("resume"), dict):
                opened = request("session/resume", {**where, "sessionId": resume})
            elif can.get("loadSession"):
                state["mute"] = True
                opened = request("session/load", {**where, "sessionId": resume})
                state.update(mute=False, parts=[""])
            else:
                raise TeamError("该 ACP 工具不支持原生会话恢复，请新建会话并携带任务记录恢复上下文。", 1)
            session = resume
        else:
            opened = request("session/new", where)
            session = str(opened.get("sessionId") or "")

        opts = opened.get("configOptions") or []
        keys = {"mode": ("mode",), "model": ("model",), "effort": ("thought_level", "effort", "reasoning_effort")}
        older = {
            "mode": ("session/set_mode", "modeId", [m.get("id") for m in (opened.get("modes") or {}).get("availableModes") or []]),
            "model": ("session/set_model", "modelId", [m.get("modelId") for m in (opened.get("models") or {}).get("availableModels") or []]),
            "effort": ("", "", []),
        }

        def offered(what: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            option = next((o for o in opts if o.get("category") in keys[what] or o.get("id") in keys[what]), None)
            if not option:
                return None, [{"value": v} for v in older[what][2]]
            flat: list[dict[str, Any]] = []
            for item in option.get("options") or []:
                flat += item.get("options") or [item]
            return option, flat

        info = {what: [c.get("value") for c in offered(what)[1]] for what in keys}
        if prompt is None:
            return {"answer": "", "session": session, "actual_model": model, "sandbox": "acp-policy", "problems": [], "info": info}

        def pick(what: str, label: str, val: str) -> None:
            option, have = offered(what)
            low = val.lower()
            hit = (
                [c for c in have if val in (c.get("value"), c.get("name"))]
                or [c for c in have if low in (str(c.get("value", "")).lower(), str(c.get("name", "")).lower())]
                or [c for c in have if low in str(c.get("value", "")).lower()]
            )
            if len(hit) != 1:
                raise TeamError(f"ACP {label} {val!r} 不匹配，可选：{', '.join(str(c.get('value')) for c in have)}", 1)
            if option:
                request("session/set_config_option", {"sessionId": session, "configId": option["id"], "value": hit[0]["value"]})
            else:
                request(older[what][0], {"sessionId": session, older[what][1]: hit[0]["value"]})

        if model and info["model"]:
            pick("model", "模型", model)
        if effort and info["effort"] and (member.get("firm") or effort in info["effort"]):
            pick("effort", "推理深度", effort)

        finished = request("session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": prompt}]})
        problems: list[str] = []
        if finished.get("stopReason") not in (None, "end_turn"):
            problems.append(f"ACP 未正常结束（{finished.get('stopReason')}）")
        if state["denied"]:
            problems.append("已拦截超权限请求：" + "、".join(state["denied"][:10]))
        said = [p.strip() for p in state["parts"]]
        answer = said[-1] or next((p for p in reversed(said) if p), "")
        return {
            "answer": answer,
            "session": session,
            "requested_model": model or "default",
            "reported_model": "",
            "model_verified": False,
            "actual_model": f"{model or 'default'} (unverified)",
            "sandbox": "acp-read-only-policy" if not write else "acp-write-policy",
            "problems": problems,
            "info": info,
        }
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        terminate_process(proc)


ADAPTERS: dict[str, Callable[..., dict[str, Any]]] = {
    "codex": call_codex,
    "claude": call_claude,
    "agy": call_agy,
    "zcode": call_zcode,
    "openclaw": call_openclaw,
    "acp": call_acp,
}


def dispatch_cli_member(
    member: dict[str, Any],
    *,
    name: str,
    model: str,
    effort: str,
    folder: str,
    prompt: str | None,
    write: bool,
    exec_allowed: bool,
    resume: str | None,
    schema_path: str | None,
    images: list[str] | None,
    log: TextIO,
    timeout_override: float | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Run a CLI/ACP member with heartbeat thread, timeout enforcement, and clean error reporting."""
    kind = member["kind"]
    if kind == "native":
        raise TeamError(
            f"成员 {name} 为原生 Subagent 引擎，请走 `prepare` -> 原生 Subagent 执行 -> `ingest` 两段式流程。",
            1,
        )
    if kind not in ADAPTERS:
        raise TeamError(f"不支持的适配器类型：{kind!r}", 1)

    limit_min = timeout_minutes(timeout_override)
    started, done = time.time(), threading.Event()
    hb = heartbeat_seconds()

    def heartbeat() -> None:
        while not done.wait(hb):
            say(f"仍在等待 {name}，已运行 {int(time.time() - started) // 60} 分钟（上限 {limit_min:g} 分钟），请勿重复派发")

    threading.Thread(target=heartbeat, daemon=True).start()
    log_start = log.tell()
    extra_kw: dict[str, Any] = {"run_id": run_id} if kind == "agy" else {}
    try:
        return ADAPTERS[kind](
            member,
            model=model,
            effort=effort,
            folder=folder,
            prompt=prompt,
            write=write,
            exec_allowed=exec_allowed,
            resume=resume,
            schema_path=schema_path,
            images=images,
            log=log,
            deadline=time.time() + limit_min * 60.0,
            **extra_kw,
        )
    except subprocess.TimeoutExpired:
        tail = " ".join(_log_tail(log, log_start, 240).split())
        detail = f"（最后日志：{tail}）" if tail else ""
        raise TeamError(f"成员 {name} 超过 {limit_min:g} 分钟未完成，已终止进程{detail}")
    except FileNotFoundError:
        raise TeamError(f"找不到 {name} 的可执行程序：{member['cmd'][0]}，请重新运行 setup", 1)
    finally:
        done.set()
