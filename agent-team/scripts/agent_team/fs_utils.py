"""Cross-platform UTF-8 file I/O, atomic JSON writes, locking, and redaction."""

from __future__ import annotations

import contextlib
import datetime
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Callable, Iterator

from .constants import (
    ANSI_RE,
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_RETRY_COOLDOWN_SECONDS,
    DEFAULT_TIMEOUT_MINUTES,
    ENV_HEARTBEAT,
    ENV_RETRY_COOLDOWN,
    ENV_TIMEOUT,
    HOST_SESSION_VARS,
    RECURSION_MARK,
    SECRET_VALUE_PATTERNS,
    SENSITIVE_ENV_PATTERNS,
    SENSITIVE_FILE_GLOBS,
)
from .errors import TeamError

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def redact_secrets(text: str) -> str:
    """Scrub likely API keys, bearer tokens, private keys, and password assignments."""
    result = text
    for pattern, repl in SECRET_VALUE_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def is_sensitive_path(rel_path: str) -> bool:
    """Return True if a relative path matches known secret/credential file patterns."""
    norm = rel_path.replace("\\", "/")
    base = os.path.basename(norm)
    if base.lower() in (".env.example", ".env.sample", ".env.template"):
        return False
    for pat in SENSITIVE_FILE_GLOBS:
        if fnmatch.fnmatch(base.lower(), pat.lower()) or fnmatch.fnmatch(norm.lower(), pat.lower()):
            return True
    return False


def is_sensitive_env_name(name: str) -> bool:
    return any(pat.match(name) for pat in SENSITIVE_ENV_PATTERNS)


def build_child_env(env_file: str = "", extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct minimal-risk subprocess env while keeping essential OS & CLI runtime variables."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in HOST_SESSION_VARS:
            continue
        if is_sensitive_env_name(k):
            continue
        env[k] = v
    env[RECURSION_MARK] = "1"
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_file:
        path = os.path.expanduser(env_file)
        if not os.path.isfile(path):
            raise TeamError(f"找不到环境变量文件：{path}", 1)
        with open(path, encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                key, eq, val = stripped.removeprefix("export ").partition("=")
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if eq and key and not key.startswith("#"):
                    env[key] = val
    if extra_env:
        env.update(extra_env)
    return env


@contextlib.contextmanager
def file_lock(lock_file_path: str, timeout: float = 30.0) -> Iterator[None]:
    os.makedirs(os.path.dirname(lock_file_path) or ".", exist_ok=True)
    with open(lock_file_path, "a+b") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b" ")
                lock_file.flush()
            lock_file.seek(0)
            deadline = time.time() + timeout
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise TeamError(f"等待文件锁超时：{lock_file_path}", 2)
                    time.sleep(0.05)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def read_text_utf8(path: str) -> str:
    """Read UTF-8 text gracefully stripping optional BOM (common on Windows PowerShell)."""
    with open(path, encoding="utf-8-sig") as f:
        return f.read()


def is_junction(path: str) -> bool:
    """Cross-version Windows junction / reparse-point check (Python 3.10–3.13 safe)."""
    if hasattr(os.path, "isjunction"):
        return bool(os.path.isjunction(path))
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        return bool(getattr(st, "st_file_attributes", 0) & reparse_flag) and not os.path.islink(path)
    except OSError:
        return False


def rmtree_safe(root: str, on_error: Callable[[Callable[..., Any], str, BaseException], None] | None = None) -> None:
    """Cross-version shutil.rmtree wrapper supporting both Python 3.12+ (onexc) and 3.10–3.11 (onerror)."""
    def _default_retry(func: Callable[..., Any], path: str, err: BaseException) -> None:
        if os.name != "nt" or not isinstance(err, PermissionError) or not os.path.isfile(path):
            raise err
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)

    handler = on_error or _default_retry
    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=handler)
    else:
        def _legacy_onerror(func: Callable[..., Any], path: str, exc_info: tuple[Any, BaseException, Any]) -> None:
            handler(func, path, exc_info[1])

        shutil.rmtree(root, onerror=_legacy_onerror)


def is_within_dir(path: str, root: str) -> bool:
    """Cross-platform safe containment check (handles Windows different drive letters cleanly)."""
    try:
        real_p = os.path.realpath(path)
        real_r = os.path.realpath(root)
        return os.path.commonpath([real_p, real_r]) == real_r
    except ValueError:
        return False


def copy_file_atomic(src: str, dst: str, *, before_replace: Callable[[str], None] | None = None) -> None:
    """Copy a file to dst atomically via a sibling temporary file + os.replace, preserving file mode."""
    folder = os.path.dirname(dst) or "."
    os.makedirs(folder, exist_ok=True)
    tmp_path = ""
    with open(src, "rb") as rf:
        src_mode = os.fstat(rf.fileno()).st_mode & 0o7777
        fd, tmp_path = tempfile.mkstemp(prefix=".team-copy-", suffix=".tmp", dir=folder)
        fd_owned = True
        try:
            with os.fdopen(fd, "wb") as wf:
                fd_owned = False
                while True:
                    chunk = rf.read(65536)
                    if not chunk:
                        break
                    wf.write(chunk)
                wf.flush()
                os.fsync(wf.fileno())
            os.chmod(tmp_path, src_mode)
            for attempt in range(8):
                if before_replace:
                    before_replace(tmp_path)
                try:
                    os.replace(tmp_path, dst)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 7:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    if os.name == "nt":
                        with contextlib.suppress(OSError):
                            os.chmod(tmp_path, 0o600)
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise


def write_text_atomic(path: str, content: str) -> None:
    """Write UTF-8 (no BOM) text atomically with Windows replace retries."""
    write_bytes_atomic(path, content.encode("utf-8"))


def write_bytes_atomic(path: str, payload: bytes) -> None:
    """Write raw bytes atomically with fsync and Windows replace retries."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".team-tmp-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(8):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def read_json(path: str, default: Any = None) -> Any:
    if not os.path.exists(path):
        return default
    try:
        return json.loads(read_text_utf8(path))
    except (OSError, ValueError) as err:
        raise TeamError(f"JSON 读取失败（{path}）：{err}", 1)


def write_json_atomic(path: str, data: Any) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def project_id_for(folder: str) -> str:
    real = os.path.realpath(folder)
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", os.path.basename(real.rstrip("\\/")) or "workspace").strip("-").lower()
    digest = hashlib.sha1(real.lower().encode("utf-8")).hexdigest()[:8]
    return f"{slug or 'project'}-{digest}"


def timeout_minutes(override: float | None = None) -> float:
    raw: Any = override if override is not None else os.environ.get(ENV_TIMEOUT, DEFAULT_TIMEOUT_MINUTES)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        raise TeamError(f"超时分钟数非法：{raw!r}", 1)
    if not math.isfinite(minutes) or minutes <= 0 or minutes * 60.0 > 1e9:
        raise TeamError(f"超时分钟数超出合理范围：{raw!r}", 1)
    return minutes


def retry_cooldown_seconds() -> float:
    raw = os.environ.get(ENV_RETRY_COOLDOWN)
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_RETRY_COOLDOWN_SECONDS


def heartbeat_seconds() -> float:
    raw = os.environ.get(ENV_HEARTBEAT)
    if raw is not None:
        try:
            return max(5.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_HEARTBEAT_SECONDS
