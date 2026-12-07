from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import importlib.util
import json
import os
import re
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx

from app import af_cli, config


class AfConflictError(Exception):
    """Raised when an operation conflicts with current UTC date, lock/PID, or config ETag (HTTP 409)."""


class AfReadOnlyConfigError(Exception):
    """Raised when attempting to edit deployed atomic symlink config directly."""


def _detect_default_factory_root() -> Path:
    """自动探测 Auto-Factory 根目录：优先环境变量 -> hub 同级父目录 -> ~/auto-factory。"""
    env_val = os.environ.get("AUTO_FACTORY_ROOT", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    sibling_root = config.BASE_DIR.parent
    if (sibling_root / "scheduler.py").is_file() or (sibling_root / "projects.yaml").is_file():
        return sibling_root.resolve()
    return (Path.home() / "auto-factory").resolve()


AUTO_FACTORY_ROOT = _detect_default_factory_root()
MONITOR_BASE_URL = os.environ.get("AUTO_FACTORY_MONITOR_URL", "http://127.0.0.1:8766").rstrip("/")


def _load_max_concurrent_tasks(default: int = 10) -> int:
    try:
        from factory_lib.runtime_resolver import MAX_CONCURRENT_TASKS as lib_max

        return int(lib_max)
    except Exception:
        for resolver_py in (
            AUTO_FACTORY_ROOT / "current" / "factory_lib" / "runtime_resolver.py",
            AUTO_FACTORY_ROOT / "factory_lib" / "runtime_resolver.py",
            config.BASE_DIR.parent / "factory_lib" / "runtime_resolver.py",
        ):
            if resolver_py.is_file():
                try:
                    spec = importlib.util.spec_from_file_location("_af_runtime_resolver", str(resolver_py))
                    if spec and spec.loader:
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        return int(getattr(mod, "MAX_CONCURRENT_TASKS", default))
                except Exception:
                    pass
    return default


MAX_CONCURRENT_TASKS = _load_max_concurrent_tasks(10)

AUTH_HINT_RE = re.compile(
    r"(\[AUTH_EXPIRED\]|登录已过期|登录过期|登录失效|重新登录|cookie.{0,12}(失效|过期|invalid|expired)|"
    r"token.{0,12}(失效|过期|invalid|expired)|session.{0,12}(expired|invalid)|"
    r"\b401\b.{0,24}(unauthoriz|token|auth|login|session)|unauthorized|not logged in|please login)",
    re.IGNORECASE,
)

# 进程级并发锁与短期幂等去重表，保证点击即执行不竞态重复启动
_LAUNCH_LOCK = threading.Lock()
_YAML_LOCK = threading.Lock()
_PENDING_LAUNCHES: dict[str, dict[str, Any]] = {}
_RECENT_OPS: dict[str, tuple[float, dict[str, Any]]] = {}
_SCHED_CACHE: dict[str, tuple[float, str, str]] = {}

_POOL_LOCK = threading.Lock()
_POOL_STATE: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_error": "",
    "stale": False,
}
_INSTANCE_WRITE_ALLOWED: dict[str, bool] = {}


def _current_dir(root: Path = AUTO_FACTORY_ROOT) -> Path:
    cur = root / "current"
    if cur.exists():
        return cur.resolve()
    return root.resolve()


def _shared_dir(root: Path = AUTO_FACTORY_ROOT) -> Path:
    shared = root / "shared"
    return shared.resolve() if shared.is_dir() else (root / "logs").resolve()


def _logs_dir(root: Path = AUTO_FACTORY_ROOT) -> Path:
    shared = root / "shared"
    if shared.is_dir():
        return (shared / "logs").resolve()
    return (root / "logs").resolve()


def _state_file_path(root: Path = AUTO_FACTORY_ROOT) -> Path:
    shared = root / "shared"
    if shared.is_dir():
        return (shared / "scheduler" / "scheduler_daily_state.json").resolve()
    return (root / "logs" / "scheduler_daily_state.json").resolve()


def _projects_yaml_path(root: Path = AUTO_FACTORY_ROOT) -> Path:
    cur = root / "current" / "projects.yaml"
    if cur.is_file():
        return cur
    return root / "projects.yaml"


def _compute_yaml_etag(yaml_path: Path) -> str:
    try:
        raw = yaml_path.read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_config_writable(root: Path = AUTO_FACTORY_ROOT) -> bool:
    if (root / "current").is_symlink():
        ro_flag = os.environ.get("AUTO_FACTORY_READONLY_ATOMIC_CONFIG", "false").strip().lower()
        return ro_flag not in {"1", "true", "yes", "on"}
    return True


def _monitor_url_is_local(monitor_url: str = MONITOR_BASE_URL) -> bool:
    try:
        host = (urlparse(monitor_url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1", "")


def _ensure_write_allowed(root: Path) -> None:
    key = str(Path(root).expanduser().resolve())
    allowed = _INSTANCE_WRITE_ALLOWED.get(key)
    if allowed is False:
        raise AfReadOnlyConfigError("当前监控来源与本机控制实例不一致，已禁止对本机执行写操作。")


@contextlib.contextmanager
def _state_file_lock(state_file: Path):
    """跨进程锁保护 scheduler_daily_state.json 的读-改-原子替换，避免覆盖并发调度器写入。"""
    lock_path = state_file.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        fh.seek(0)
        if fh.read(1) == b"":
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + 2.5
        acquired = False
        while time.monotonic() < deadline:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                time.sleep(0.05)
        if not acquired:
            raise AfConflictError("调度状态文件正忙，请稍后重试。")
        yield True
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _load_module_from_path(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块: {file_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_projects_config_mod(root: Path = AUTO_FACTORY_ROOT):
    for cand in (
        _current_dir(root) / "factory_lib" / "projects_config.py",
        root / "factory_lib" / "projects_config.py",
        config.BASE_DIR.parent / "factory_lib" / "projects_config.py",
    ):
        if cand.is_file():
            return _load_module_from_path("af_projects_config", cand)
    raise FileNotFoundError(f"未找到 projects_config.py (root={root})")


def _load_daily_metrics_mod(root: Path = AUTO_FACTORY_ROOT):
    for cand in (
        _current_dir(root) / "factory_lib" / "daily_metrics.py",
        root / "bin" / "factory_lib" / "daily_metrics.py",
        root / "factory_lib" / "daily_metrics.py",
        config.BASE_DIR.parent / "factory_lib" / "daily_metrics.py",
    ):
        if cand.is_file():
            return _load_module_from_path("af_daily_metrics", cand)
    raise FileNotFoundError(f"未找到 daily_metrics.py (root={root})")


def _load_mac_monitor_mod(root: Path = AUTO_FACTORY_ROOT):
    for cand in (
        root / "bin" / "mac_monitor.py",
        _current_dir(root) / "mac_monitor.py",
        root / "mac_monitor.py",
        config.BASE_DIR.parent / "mac_monitor.py",
    ):
        if cand.is_file():
            return _load_module_from_path("af_mac_monitor", cand)
    raise FileNotFoundError(f"未找到 mac_monitor.py (root={root})")


def _resolve_scheduler_python(root: Path = AUTO_FACTORY_ROOT) -> str:
    cur = _current_dir(root)
    if os.name == "nt":
        for cand in (
            cur / ".scheduler-venv" / "Scripts" / "python.exe",
            cur / ".venv" / "Scripts" / "python.exe",
        ):
            if cand.is_file():
                return str(cand)
        return sys.executable or "python"
    for cand in (
        cur / ".scheduler-venv" / "bin" / "python",
        Path("/opt/homebrew/bin/python3"),
        Path("/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"),
        Path("/usr/local/bin/python3"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return sys.executable or "python3"


def _resolve_release_id(root: Path = AUTO_FACTORY_ROOT) -> str:
    cur_link = root / "current"
    if cur_link.is_symlink():
        return Path(os.readlink(cur_link)).name
    return "local"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetLastError.restype = wintypes.DWORD
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return kernel32.GetLastError() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return int(code.value) == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_command(pid: int) -> str:
    if os.name == "nt":
        try:
            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout.strip()
            return out
        except Exception:
            return ""
    try:
        out = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
        return out
    except Exception:
        return ""


def _pid_create_time(pid: int) -> str:
    """获取进程创建时间标识用于防范 PID 复用误杀。"""
    if pid <= 0:
        return ""
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            ct, et, kt, ut = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not kernel32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                return ""
            val = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            return str(val)
        finally:
            kernel32.CloseHandle(handle)
    try:
        return subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
    except Exception:
        return ""


def _is_owned_task_command(cmd_line: str, task_id: str) -> bool:
    """精确校验命令行确实属于指定 task_id，绝不匹配调度器守护或其它项目。"""
    cmd = str(cmd_line or "").strip()
    tid = str(task_id or "").strip()
    if not cmd or not tid:
        return False
    # 拒绝未带 --run-now 的常驻调度器守护进程
    if "scheduler.py" in cmd.lower() and "--run-now" not in cmd.lower():
        return False
    flags = re.IGNORECASE if os.name == "nt" else 0
    pattern = rf"(?:--run-now(?:=|\s+)[\"']?{re.escape(tid)}[\"']?(?:\s|$)|[/\\]projects[/\\]{re.escape(tid)}[/\\])"
    return re.search(pattern, cmd, flags) is not None


def _child_pids(pid: int) -> list[int]:
    if os.name == "nt":
        return []
    try:
        out = subprocess.run(
            ["pgrep", "-P", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception:
        return []


def _list_active_locks(root: Path = AUTO_FACTORY_ROOT) -> list[dict[str, Any]]:
    sched_dir = _shared_dir(root) / "scheduler"
    cands: list[Path] = []
    if (sched_dir / "active_tasks").is_dir():
        cands.extend(sorted((sched_dir / "active_tasks").glob("*.json")))
    if (sched_dir / "active_task.json").is_file():
        cands.append(sched_dir / "active_task.json")

    active: dict[str, dict[str, Any]] = {}
    for fp in cands:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        pid = int(data.get("pid") or 0)
        tid = str(data.get("task_id") or "").strip()
        if pid > 0 and _pid_alive(pid):
            item = dict(data)
            item["_lock_file"] = str(fp)
            key = tid or f"pid:{pid}"
            if key not in active:
                active[key] = item
    return list(active.values())


def _prune_pending_locked() -> None:
    now = time.monotonic()
    stale_tids: list[str] = []
    for tid, info in _PENDING_LAUNCHES.items():
        pid = int(info.get("pid") or 0)
        if now - float(info.get("started_mono") or 0) > 15.0 or (pid > 0 and not _pid_alive(pid)):
            stale_tids.append(tid)
    for tid in stale_tids:
        _PENDING_LAUNCHES.pop(tid, None)

    stale_ops = [op for op, (ts, _) in _RECENT_OPS.items() if now - ts > 30.0]
    for op in stale_ops:
        _RECENT_OPS.pop(op, None)


def _scan_auth_warnings(root: Path, task_ids: list[str], utc_date: str) -> dict[str, dict[str, Any]]:
    """Scan last 48KB of each task's daily log for login/cookie/token expiration hints (preserved for tests)."""
    logs_dir = _logs_dir(root)
    warnings: dict[str, dict[str, Any]] = {}
    for tid in task_ids:
        log_file = logs_dir / "projects" / tid / f"{utc_date}.log"
        if not log_file.is_file():
            continue
        try:
            size = log_file.stat().st_size
            read_bytes = min(size, 48 * 1024)
            with log_file.open("rb") as fh:
                if size > read_bytes:
                    fh.seek(size - read_bytes)
                chunk = fh.read(read_bytes).decode("utf-8", errors="replace")
        except OSError:
            continue

        matched = [ln.strip() for ln in chunk.splitlines() if AUTH_HINT_RE.search(ln)]
        if matched:
            warnings[tid] = {
                "count": len(matched),
                "samples": matched[-3:],
            }
    return warnings


def _scan_latest_run_auth_hint(root: Path, proj: Mapping[str, Any], utc_date: str) -> dict[str, Any] | None:
    """
    仅在项目当前处于异常态（存在当日失败或异常终态）且末次启动边界之后存在鉴权报错时返回轻提示。
    不吐露日志原文，重跑清零后自动消警；缺可靠轮次边界的旧日志不误报。
    """
    tid = str(proj.get("id") or "").strip()
    if not tid or not af_cli.SAFE_TASK_ID_RE.fullmatch(tid):
        return None
    failed = int(proj.get("failed") or 0)
    ui_status = str(proj.get("ui_status") or "")
    raw_status = str(proj.get("raw_status") or "").upper()
    if ui_status != "error" and failed <= 0 and raw_status not in ("FAILED", "ERROR", "TIMEOUT", "STOPPED"):
        return None

    log_file = _logs_dir(root) / "projects" / tid / f"{utc_date}.log"
    if not log_file.is_file():
        return None
    try:
        size = log_file.stat().st_size
        read_bytes = min(size, 96 * 1024)
        with log_file.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            chunk = fh.read(read_bytes).decode("utf-8", errors="replace")
    except OSError:
        return None

    marker = f"启动任务 {tid}"
    last_idx = chunk.rfind(marker)
    if last_idx < 0:
        return None
    latest_slice = chunk[last_idx:]
    matched_count = sum(1 for ln in latest_slice.splitlines() if AUTH_HINT_RE.search(ln))
    if matched_count <= 0:
        return None
    return {"count": matched_count, "category": "auth"}


def _probe_scheduler_status(root: Path, raw_launchd: str) -> tuple[str, str]:
    """跨平台探测真实调度器存活状态，返回 (running|stopped|unknown, probe_source)。"""
    cache_key = str(root.resolve())
    now = time.monotonic()
    cached = _SCHED_CACHE.get(cache_key)
    if cached and (now - cached[0]) < 5.0:
        return cached[1], cached[2]

    status = "unknown"
    source = "unavailable"
    if sys.platform == "darwin":
        source = "launchctl"
        val = str(raw_launchd or "").strip()
        if not val or val in ("n/a", "not-loaded"):
            status = "stopped" if val == "not-loaded" else "unknown"
        else:
            first_tok = val.split()[0]
            if first_tok.isdigit() and int(first_tok) > 0:
                status = "running"
            elif first_tok == "-":
                status = "stopped"
            else:
                status = "unknown"
    elif os.name == "nt":
        source = "win32_process"
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%'\" | "
                    "Select-Object -ExpandProperty CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=2.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                is_sched = any(
                    "scheduler.py" in ln
                    and "--run-now" not in ln
                    and "--status" not in ln
                    and "--run-all" not in ln
                    for ln in lines
                )
                status = "running" if is_sched else "stopped"
            else:
                status = "unknown"
        except Exception:
            status = "unknown"
    else:
        source = "pgrep"
        try:
            proc = subprocess.run(["pgrep", "-af", "scheduler.py"], capture_output=True, text=True, timeout=2)
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                is_sched = any(
                    "scheduler.py" in ln
                    and "--run-now" not in ln
                    and "--status" not in ln
                    and "--run-all" not in ln
                    for ln in lines
                )
                status = "running" if is_sched else "stopped"
            elif proc.returncode == 1:
                status = "stopped"
        except Exception:
            status = "unknown"

    _SCHED_CACHE[cache_key] = (now, status, source)
    return status, source


def _collect_overview_local_sync(
    root: Path,
    date: str | None,
    remote_data: dict[str, Any] | None,
    remote_same_instance: bool,
) -> dict[str, Any]:
    if not root.is_dir():
        return {"available": False, "error": f"未找到 Auto-Factory 目录: {root}"}

    if remote_data is not None:
        data = remote_data
    else:
        mon = _load_mac_monitor_mod(root)
        data = mon.collect_local_overview(root, report_date=date)

    report = data.get("daily_report") or {}
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report_date = str(report.get("utc_date") or utc_today)
    is_today = report_date == utc_today

    cfg_tasks = (data.get("config") or {}).get("tasks") or []
    cfg_by_id = {str(t.get("id")): t for t in cfg_tasks if t.get("id")}

    # 严格日期隔离：历史视图绝不叠加今日活跃锁
    if is_today:
        active_locks = _list_active_locks(root) if remote_same_instance else (data.get("active_tasks") or [])
    else:
        active_locks = []

    with _LAUNCH_LOCK:
        _prune_pending_locked()
        pending_snapshot = dict(_PENDING_LAUNCHES) if (is_today and remote_same_instance) else {}

    active_by_id: dict[str, dict[str, Any]] = {}
    for a in active_locks:
        tid_a = str(a.get("task_id") or "").strip()
        if tid_a:
            active_by_id[tid_a] = {k: v for k, v in a.items() if k != "_lock_file"}
    for tid_p, info_p in pending_snapshot.items():
        if tid_p not in active_by_id:
            active_by_id[tid_p] = {
                "task_id": tid_p,
                "pid": info_p.get("pid"),
                "started_at": info_p.get("started_at_utc", ""),
                "pending": True,
            }

    enriched_projects: list[dict[str, Any]] = []
    auth_hint_count = 0
    for proj in report.get("projects") or []:
        tid = str(proj.get("id") or "")
        cfg_item = cfg_by_id.get(tid, {})
        item = dict(proj)
        item["type"] = cfg_item.get("type", "python")
        item["entry"] = cfg_item.get("entry", "")
        item["args"] = cfg_item.get("args", "")
        item["timeout_minutes"] = cfg_item.get("timeout_minutes", 60)
        item["retry"] = cfg_item.get("retry", 0)
        item["shanghai_time"] = cfg_item.get("shanghai_time", "")

        is_running_now = bool(is_today and (tid in active_by_id or item.get("status") == "RUNNING"))
        item["is_running"] = is_running_now
        item["active_lock"] = active_by_id.get(tid) if is_today else None
        if is_today and tid in pending_snapshot and item.get("ui_status") != "running":
            item["ui_status"] = "running"
            item["status"] = "RUNNING"
        elif not item.get("ui_status"):
            # Fallback if report came from older monitor instance
            st_up = str(item.get("status") or "").upper()
            p_tot = int(item.get("total") or 0)
            p_done = int(item.get("effective_done") or (int(item.get("success") or 0) + int(item.get("skipped") or 0)))
            p_fail = int(item.get("failed") or 0)
            p_pend = int(item.get("pending") or 0)
            if is_running_now:
                item["ui_status"] = "running"
            elif p_fail > 0 or st_up in ("FAILED", "ERROR", "TIMEOUT", "PARTIAL", "STOPPED"):
                item["ui_status"] = "error"
            elif p_tot > 0 and p_done == p_tot and p_fail == 0 and p_pend == 0:
                item["ui_status"] = "completed"
            else:
                item["ui_status"] = "pending"

        hint = _scan_latest_run_auth_hint(root, item, report_date) if remote_same_instance else None
        item["auth_hint"] = hint
        # Keep auth_warning null unless末次轮次真实命中，彻底杜绝旧版黄色大横幅粘滞
        item["auth_warning"] = None
        if hint:
            auth_hint_count += 1
        item["today_log_rel"] = f"projects/{tid}/{report_date}.log"
        enriched_projects.append(item)

    yaml_path = _projects_yaml_path(root)
    config_writable = remote_same_instance and _is_config_writable(root)
    sched_status, sched_source = _probe_scheduler_status(root, str(data.get("launchd_scheduler") or ""))

    data["available"] = True
    data["instance_host"] = socket.gethostname()
    data["readonly"] = not (remote_same_instance and is_today)
    data["control_enabled"] = bool(remote_same_instance)
    data["write_enabled"] = bool(remote_same_instance and is_today)
    data["config_writable"] = bool(config_writable)
    data["config_atomic_warning"] = bool((root / "current").is_symlink())
    data["config_etag"] = _compute_yaml_etag(yaml_path)
    data["utc_today"] = utc_today
    data["report_date"] = report_date
    data["is_today"] = is_today
    data["platform"] = sys.platform
    data["topology"] = "atomic" if (root / "current").exists() else "flat"
    data["scheduler_status"] = sched_status
    data["scheduler_probe_source"] = sched_source
    data["can_restart_scheduler"] = bool(sys.platform == "darwin" and remote_same_instance)
    data["active_tasks"] = list(active_by_id.values()) if is_today else []
    data["auth_warning_count"] = auth_hint_count
    if isinstance(data.get("daily_report"), dict):
        data["daily_report"]["projects"] = enriched_projects
    return data


async def get_overview(
    date: str | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """Fetch Auto-Factory overview (prefer live 8766 monitor with trust_env=False & instance verification)."""
    if not root.is_dir():
        return {"available": False, "error": f"未找到 Auto-Factory 目录: {root}"}

    remote_data: dict[str, Any] | None = None
    remote_same_instance = _monitor_url_is_local(MONITOR_BASE_URL) if root == AUTO_FACTORY_ROOT else True
    if root == AUTO_FACTORY_ROOT:
        try:
            params = {"date": date} if date else {}
            async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                resp = await client.get(f"{MONITOR_BASE_URL}/api/overview", params=params)
                if resp.is_success:
                    remote_data = resp.json()
                    remote_root = str(remote_data.get("root_dir") or "").strip()
                    remote_host = str(remote_data.get("hostname") or "").strip().lower()
                    local_host = socket.gethostname().strip().lower()
                    if not remote_root or not _monitor_url_is_local(MONITOR_BASE_URL):
                        remote_same_instance = False
                    else:
                        try:
                            path_match = Path(remote_root).expanduser().resolve() == root.resolve()
                            host_match = (not remote_host) or (remote_host == local_host)
                            remote_same_instance = path_match and host_match
                        except Exception:
                            remote_same_instance = False
        except Exception:
            remote_data = None
            remote_same_instance = True

    _INSTANCE_WRITE_ALLOWED[str(Path(root).expanduser().resolve())] = bool(remote_same_instance)
    return await asyncio.to_thread(_collect_overview_local_sync, root, date, remote_data, remote_same_instance)


def _read_log_tail_sync(
    rel_path: str,
    lines: int,
    level: str,
    query: str,
    root: Path,
) -> dict[str, Any]:
    mon = _load_mac_monitor_mod(root)
    lv = str(level or "all").strip().lower()
    if lv not in ("all", "error", "errors", "warn", "warning", "auth"):
        lv = "all"
    result = mon.read_local_log_tail(
        root,
        rel_path,
        lines=lines,
        level=lv,
        query=query,
    )
    logs_dir = _logs_dir(root)
    target = (logs_dir / result["rel_path"]).resolve()
    file_id = ""
    if target.is_file():
        st = target.stat()
        file_id = f"{int(getattr(st, 'st_ino', 0))}:{int(st.st_mtime_ns)}:{int(st.st_size)}"
    result["file_id"] = file_id
    return result


async def read_log_tail(
    rel_path: str,
    lines: int = 150,
    level: str = "all",
    query: str = "",
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """Strictly read logs inside shared/logs only (offloading blocking I/O to worker thread)."""
    return await asyncio.to_thread(_read_log_tail_sync, rel_path, lines, level, query, root)


def get_task_cli_sync(task_id: str, root: Path = AUTO_FACTORY_ROOT) -> dict[str, Any]:
    tid = task_id.strip()
    if not tid or not af_cli.SAFE_TASK_ID_RE.fullmatch(tid):
        raise ValueError("无效的项目 ID")
    pc = _load_projects_config_mod(root)
    cfg = pc.load_projects_config(_projects_yaml_path(root))
    task = next((t for t in cfg.get("tasks", []) if str(t.get("id")) == tid), None)
    if task is None:
        raise FileNotFoundError(f"未在 projects.yaml 中找到项目: {tid}")
    return af_cli.inspect_task_cli(root, task)


async def get_task_cli(task_id: str, root: Path = AUTO_FACTORY_ROOT) -> dict[str, Any]:
    return await asyncio.to_thread(get_task_cli_sync, task_id, root)


def get_task_accounts_sync(
    task_id: str,
    date: str | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    tid = task_id.strip()
    if not tid or not af_cli.SAFE_TASK_ID_RE.fullmatch(tid):
        raise ValueError("无效的项目 ID")
    pc = _load_projects_config_mod(root)
    cfg = pc.load_projects_config(_projects_yaml_path(root))
    if not any(str(t.get("id")) == tid for t in cfg.get("tasks", [])):
        raise FileNotFoundError(f"未在 projects.yaml 中找到项目: {tid}")

    dm = _load_daily_metrics_mod(root)
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    target_date = dm.parse_strict_date(date) if date else utc_today
    is_today = target_date == utc_today
    return dm.read_sanitized_daily_accounts(root, tid, target_date, is_today=is_today)


async def get_task_accounts(
    task_id: str,
    date: str | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    return await asyncio.to_thread(get_task_accounts_sync, task_id, date, root)


def preview_task_args_sync(
    task_id: str,
    structured: Mapping[str, Any],
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    tid = task_id.strip()
    pc = _load_projects_config_mod(root)
    cfg = pc.load_projects_config(_projects_yaml_path(root))
    task = next((t for t in cfg.get("tasks", []) if str(t.get("id")) == tid), None)
    if task is None:
        raise FileNotFoundError(f"未在 projects.yaml 中找到项目: {tid}")
    cli_spec = af_cli.inspect_task_cli(root, task)
    max_index: int | None = None
    if structured.get("account_indices") is not None or structured.get("range_spec"):
        acct = get_task_accounts_sync(tid, date=None, root=root)
        max_index = int(acct.get("max_index") or 0) or None
    built = af_cli.build_structured_args(
        cli_spec,
        str(task.get("args") or ""),
        structured,
        max_index=max_index,
    )
    return {"ok": True, "task_id": tid, **built}


async def preview_task_args(
    task_id: str,
    structured: Mapping[str, Any],
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    return await asyncio.to_thread(preview_task_args_sync, task_id, structured, root)


def run_task_now(
    task_id: str,
    override_args: str = "",
    *,
    expected_utc_date: str | None = None,
    client_op_id: str | None = None,
    structured: Mapping[str, Any] | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """Trigger `scheduler.py --run-now <task_id>` with atomic slot reservation & strict parameter/date guards."""
    _ensure_write_allowed(root)
    tid = task_id.strip()
    if not tid or not af_cli.SAFE_TASK_ID_RE.fullmatch(tid):
        raise ValueError("无效的项目 ID")

    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if expected_utc_date and expected_utc_date.strip() != utc_today:
        raise AfConflictError(f"当前页面停留在日期 {expected_utc_date}，服务端 UTC 今日为 {utc_today}，已阻止误启动。")

    cur_dir = _current_dir(root)
    sched_py = cur_dir / "scheduler.py"
    if not sched_py.is_file():
        raise FileNotFoundError(f"未找到调度器脚本: {sched_py}")

    pc = _load_projects_config_mod(root)
    cfg = pc.load_projects_config(_projects_yaml_path(root))
    task_map = {str(t.get("id")): t for t in cfg.get("tasks", [])}
    if tid not in task_map:
        raise ValueError(f"未在 projects.yaml 中找到项目: {tid}")
    task_cfg = task_map[tid]

    raw_override = (override_args or "").strip()
    effective_structured: Mapping[str, Any] | None = structured
    if effective_structured is None and raw_override:
        cli_spec = af_cli.inspect_task_cli(root, task_cfg)
        effective_structured = af_cli.parse_override_args_strict(cli_spec, raw_override)

    clean_override = ""
    if effective_structured is not None:
        cli_spec = af_cli.inspect_task_cli(root, task_cfg)
        max_index: int | None = None
        if effective_structured.get("account_indices") is not None:
            acct = get_task_accounts_sync(tid, date=utc_today, root=root)
            if not acct.get("available"):
                raise ValueError("当前无可用的今日账号台账，禁止按账号索引重跑")
            req_ver = str(effective_structured.get("snapshot_version") or "").strip()
            cur_ver = str(acct.get("snapshot_version") or "").strip()
            if acct.get("source") == "daily_csv" and cur_ver and req_ver != cur_ver:
                raise AfConflictError("账号台账快照已更新或缺少版本号，请刷新账号明细后重试")
            max_index = int(acct.get("max_index") or 0) or None
        elif effective_structured.get("range_spec"):
            acct = get_task_accounts_sync(tid, date=utc_today, root=root)
            max_index = int(acct.get("max_index") or 0) or None

        built = af_cli.build_structured_args(
            cli_spec,
            str(task_cfg.get("args") or ""),
            effective_structured,
            max_index=max_index,
        )
        clean_override = built["args_str"]

    with _LAUNCH_LOCK:
        _prune_pending_locked()
        if client_op_id:
            recent = _RECENT_OPS.get(client_op_id)
            if recent:
                return dict(recent[1])

        active = _list_active_locks(root)
        active_ids = {str(item.get("task_id") or "") for item in active}
        for item in active:
            if str(item.get("task_id")) == tid:
                raise AfConflictError(f"项目 `{tid}` 正在运行中 (PID {item.get('pid')})，已阻止重复启动。")
        if tid in _PENDING_LAUNCHES:
            raise AfConflictError(f"项目 `{tid}` 刚刚已触发启动 (PID {_PENDING_LAUNCHES[tid].get('pid')})，请勿连点。")

        total_running = len(active_ids | set(_PENDING_LAUNCHES.keys()))
        if total_running >= MAX_CONCURRENT_TASKS:
            running = ", ".join(sorted(active_ids | set(_PENDING_LAUNCHES.keys())))
            raise AfConflictError(
                f"并发任务已达上限 ({total_running}/{MAX_CONCURRENT_TASKS}: {running})，请等任一任务完成或停止后再试。"
            )

        py_bin = _resolve_scheduler_python(root)
        cmd = [py_bin, str(sched_py), "--run-now", tid]
        if clean_override:
            cmd.extend(["--override-args", clean_override])

        env = os.environ.copy()
        env["PATH"] = config.build_runtime_path()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if (root / "shared").is_dir():
            env["AUTO_FACTORY_SHARED_DIR"] = str((root / "shared").resolve())
        else:
            env.pop("AUTO_FACTORY_SHARED_DIR", None)
        env["AUTO_FACTORY_RELEASE_ID"] = _resolve_release_id(root)

        if not env.get("SSL_CERT_FILE") or not Path(env["SSL_CERT_FILE"]).is_file():
            try:
                ca_cand = subprocess.run(
                    [py_bin, "-c", "import certifi; print(certifi.where())"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                ).stdout.strip()
                if ca_cand and Path(ca_cand).is_file():
                    env["SSL_CERT_FILE"] = ca_cand
                    env.setdefault("REQUESTS_CA_BUNDLE", ca_cand)
            except Exception:
                pass

        control_log = _logs_dir(root) / "mobile_control.log"
        control_log.parent.mkdir(parents=True, exist_ok=True)
        log_fh = control_log.open("ab")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        log_fh.write(
            f"\n[{stamp}] [CONTROL_RUN] task={tid} override={clean_override!r}\n".encode("utf-8")
        )
        log_fh.flush()

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cur_dir),
            "env": env,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        log_fh.close()
        create_time = _pid_create_time(proc.pid)

        _PENDING_LAUNCHES[tid] = {
            "task_id": tid,
            "pid": proc.pid,
            "create_time": create_time,
            "started_mono": time.monotonic(),
            "started_at_utc": stamp,
            "utc_date": utc_today,
        }
        result = {
            "ok": True,
            "accepted": True,
            "task_id": tid,
            "pid": proc.pid,
            "create_time": create_time,
            "utc_date": utc_today,
            "override_args": clean_override,
            "message": f"已受理运行 `{tid}` (PID {proc.pid})"
            + (f" · 参数：{clean_override}" if clean_override else ""),
        }
        if client_op_id:
            _RECENT_OPS[client_op_id] = (time.monotonic(), dict(result))
        return result


def stop_running_task(
    task_id: str,
    force: bool = False,
    *,
    expected_utc_date: str | None = None,
    expected_pid: int | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """Safely stop a running Auto-Factory task by verifying instance, UTC date, PID, and strict ownership."""
    _ensure_write_allowed(root)
    tid = task_id.strip()
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if expected_utc_date and expected_utc_date.strip() != utc_today:
        raise AfConflictError(f"当前页面停留在日期 {expected_utc_date}，服务端 UTC 今日为 {utc_today}，已阻止误停今日任务。")

    active = _list_active_locks(root)
    target = next((a for a in active if str(a.get("task_id")) == tid), None)
    if not target:
        with _LAUNCH_LOCK:
            _prune_pending_locked()
            pend = _PENDING_LAUNCHES.get(tid)
            if pend and _pid_alive(int(pend.get("pid") or 0)):
                target = {
                    "task_id": tid,
                    "pid": pend["pid"],
                    "create_time": pend.get("create_time", ""),
                    "_lock_file": "",
                }

    if not target:
        raise AfConflictError(f"项目 `{tid}` 当前未在运行或已结束。")

    pid = int(target.get("pid") or 0)
    if expected_pid is not None and pid != int(expected_pid):
        raise AfConflictError(f"运行实例已变更 (期望 PID {expected_pid}，实际 PID {pid})，请刷新后再试。")

    target_ct = str(target.get("create_time") or "")
    actual_ct = _pid_create_time(pid)
    if target_ct and actual_ct and target_ct != actual_ct:
        raise AfConflictError(f"PID {pid} 已发生进程复用（创建时间不匹配），已拒绝终止。")

    cmd_line = _pid_command(pid)
    if not _is_owned_task_command(cmd_line, tid):
        return {
            "ok": False,
            "stopped": False,
            "message": f"安全校验拒绝终止 PID {pid}（进程命令不属于 `{tid}`）。",
        }

    killed_pids: list[int] = []
    if os.name == "nt":
        tk_cmd = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            tk_cmd.append("/F")
        subprocess.run(
            tk_cmd,
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        killed_pids.append(pid)
    else:
        sig = signal.SIGKILL if force else signal.SIGTERM
        for cpid in _child_pids(pid):
            try:
                os.kill(cpid, sig)
                killed_pids.append(cpid)
            except OSError:
                pass
        try:
            os.kill(pid, sig)
            killed_pids.append(pid)
        except OSError:
            pass

    deadline = time.monotonic() + (2.0 if force else 4.0)
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.25)

    still_alive = _pid_alive(pid)
    if not still_alive:
        with _LAUNCH_LOCK:
            pend = _PENDING_LAUNCHES.get(tid)
            if pend and int(pend.get("pid") or 0) == pid:
                _PENDING_LAUNCHES.pop(tid, None)
        lock_raw = str(target.get("_lock_file") or "").strip()
        if lock_raw:
            lock_file = Path(lock_raw)
            if lock_file.is_file():
                try:
                    cur_lock = json.loads(lock_file.read_text(encoding="utf-8"))
                    if int(cur_lock.get("pid") or 0) == pid:
                        lock_file.unlink()
                except Exception:
                    pass
        _mark_state_stopped(root, tid, force=force)

    return {
        "ok": not still_alive,
        "stopped": not still_alive,
        "still_alive": still_alive,
        "killed_pids": killed_pids,
        "message": (
            f"已{'强制终止' if force else '安全停止'}项目 `{tid}`"
            if not still_alive
            else f"已发送停止信号给 `{tid}` (PID {pid})，进程仍在收尾中；如卡死可点「强杀」。"
        ),
    }


def _mark_state_stopped(root: Path, task_id: str, force: bool = False) -> None:
    state_file = _state_file_path(root)
    if not state_file.is_file():
        return
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with _state_file_lock(state_file):
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if str(state.get("utc_date") or "") != utc_today:
                return
            runs = state.get("runs")
            if isinstance(runs, dict) and isinstance(runs.get(task_id), dict):
                now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
                runs[task_id]["status"] = "STOPPED"
                runs[task_id]["error"] = "控制台手动强杀" if force else "控制台手动停止"
                runs[task_id]["utc_time"] = now_str
                hist = runs[task_id].get("launch_history")
                if isinstance(hist, list) and hist:
                    hist[-1]["status"] = "STOPPED"
                    hist[-1]["finished_utc"] = now_str
                tmp = state_file.parent / f".{state_file.name}.{os.getpid()}.tmp"
                tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, state_file)
    except Exception:
        pass


def update_task_config(
    task_id: str,
    updates: dict[str, Any],
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """Atomically update a task inside projects.yaml (preserving webhook_url & validating topology + ETag)."""
    _ensure_write_allowed(root)
    if not _is_config_writable(root):
        raise AfReadOnlyConfigError("当前为双机发布只读目录（current 为软链接），请在 Windows 权威源修改后再同步。")

    tid = task_id.strip()
    yaml_path = _projects_yaml_path(root)
    cur_dir = _current_dir(root)
    pc = _load_projects_config_mod(root)

    with _YAML_LOCK:
        req_etag = str(updates.get("config_etag") or "").strip()
        cur_etag = _compute_yaml_etag(yaml_path)
        if req_etag and cur_etag and req_etag != cur_etag:
            raise AfConflictError("projects.yaml 已被其他操作更新，请刷新配置抽屉后重试。")

        cfg = pc.load_projects_config(yaml_path)
        found = next((t for t in cfg.get("tasks", []) if str(t.get("id")) == tid), None)
        if found is None:
            raise ValueError(f"项目不存在: {tid}")

        if bool(found.get("archived")) and updates.get("enabled") is True and updates.get("archived") is None:
            raise ValueError(f"项目 `{tid}` 当前已归档，请先执行「从归档恢复」再启用。")

        allowed = {"name", "enabled", "archived", "utc_time", "args", "timeout_minutes", "retry"}
        for k, v in updates.items():
            if k not in allowed or v is None:
                continue
            if k == "archived":
                found["archived"] = bool(v)
                if found["archived"]:
                    found["enabled"] = False
            elif k == "enabled":
                found["enabled"] = bool(v)
                if found["enabled"]:
                    found["archived"] = False
            elif k in {"timeout_minutes", "retry"}:
                found[k] = int(v)
            else:
                found[k] = str(v).strip()

        pc.save_projects_config(yaml_path, cfg, factory_dir=cur_dir)
        new_etag = _compute_yaml_etag(yaml_path)

    sanitized = dict(found)
    sanitized["shanghai_time"] = pc.utc_to_shanghai_hm(sanitized["utc_time"])
    is_atomic = (root / "current").is_symlink()
    return {
        "ok": True,
        "task": sanitized,
        "config_etag": new_etag,
        "message": (
            f"已热保存 `{tid}` 配置，调度器将在 20 秒内生效（双机发布目录提示：下次发版会被权威源覆盖，长期修改请同步至 Windows projects.yaml）。"
            if is_atomic
            else f"已保存 `{tid}` 配置，调度器将在 20 秒内热生效。"
        ),
    }


def reset_today_run_state(
    task_id: str,
    *,
    expected_utc_date: str | None = None,
    root: Path = AUTO_FACTORY_ROOT,
) -> dict[str, Any]:
    """
    仅清除今日自动触发占位标记（跨进程加锁重读核对日期与活跃锁，迁入 reset_history 保留启动历史）。
    """
    _ensure_write_allowed(root)
    tid = task_id.strip()
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if expected_utc_date and expected_utc_date.strip() != utc_today:
        raise AfConflictError(f"当前页面日期 {expected_utc_date} 与服务端 UTC 今日 {utc_today} 不一致，已阻止操作。")

    if any(str(a.get("task_id")) == tid for a in _list_active_locks(root)):
        raise AfConflictError(f"项目 `{tid}` 当前正在运行中，请先停止后再清除今日标记。")

    state_file = _state_file_path(root)
    if not state_file.is_file():
        return {"ok": True, "message": "今日尚无运行状态文件"}

    with _state_file_lock(state_file):
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if str(state.get("utc_date") or "") != utc_today:
            raise AfConflictError("状态文件日期与当前 UTC 今日不一致，已拒绝跨日修改。")
        runs = state.get("runs")
        if isinstance(runs, dict) and tid in runs:
            cur_entry = runs.get(tid)
            if isinstance(cur_entry, dict) and str(cur_entry.get("status") or "").upper() == "RUNNING":
                raise AfConflictError(f"项目 `{tid}` 状态仍为 RUNNING，请先停止或等待结束后再清除。")
            removed = runs.pop(tid)
            if isinstance(removed, dict):
                hist_bucket = state.setdefault("reset_history", {}).setdefault(tid, {"launch_history": []})
                prev_hist = list(hist_bucket.get("launch_history") or [])
                prev_hist.extend(list(removed.get("launch_history") or []))
                hist_bucket["launch_history"] = prev_hist[-20:]
            tmp = state_file.parent / f".{state_file.name}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, state_file)
            return {"ok": True, "message": f"已清除 `{tid}` 今日触发标记（启动历史已保留）"}
    return {"ok": True, "message": f"`{tid}` 今日尚未记录自动运行"}


def restart_scheduler_daemon() -> dict[str, Any]:
    """Restart macOS LaunchAgent com.autofactory.scheduler cleanly."""
    if sys.platform != "darwin":
        return {"ok": False, "message": "仅支持在 macOS 上重启 LaunchAgent"}
    uid = os.getuid()
    res = subprocess.run(
        ["launchctl", "kickstart", "-k", f"gui/{uid}/com.autofactory.scheduler"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if res.returncode != 0:
        return {"ok": False, "message": f"重启失败：{res.stderr.strip() or res.stdout.strip()}"}
    _SCHED_CACHE.clear()
    return {"ok": True, "message": "已重启 com.autofactory.scheduler 守护进程"}


def _resolve_proxy_snapshot_path(root: Path = AUTO_FACTORY_ROOT) -> Path | None:
    """独立解析 live_clash_ports.json 路径（绝不复用 _shared_dir() 避免 Windows 单机误找 logs/）。"""
    env_snap = os.environ.get("AUTO_FACTORY_PROXY_SNAPSHOT", "").strip()
    if env_snap:
        cand = Path(env_snap).expanduser()
        return cand.resolve() if cand.is_file() else None
    cands: list[Path] = []
    if (root / "shared").is_dir():
        cands.append(root / "shared" / "live_clash_ports.json")
    cands.append(root / "live_clash_ports.json")
    for cand in cands:
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_pool_sync_script() -> tuple[Path | None, Path | None]:
    env_script = os.environ.get("AUTO_FACTORY_POOL_SYNC_SCRIPT", "").strip()
    if env_script:
        cand = Path(env_script).expanduser()
        if cand.is_file():
            resolved = cand.resolve()
            if (resolved.parent / "pool_config.json").is_file():
                return resolved, _resolve_pool_python(resolved.parent)
        return None, None
    cands = [Path.home() / ".autofactory_pool" / "sync_pool.py"]
    for cand in cands:
        if cand.is_file():
            resolved = cand.resolve()
            cfg = resolved.parent / "pool_config.json"
            if cfg.is_file():
                return resolved, _resolve_pool_python(resolved.parent)
    return None, None


def _resolve_pool_python(pool_dir: Path) -> Path:
    if os.name == "nt":
        for cand in (pool_dir / ".venv" / "Scripts" / "python.exe", Path(sys.executable)):
            if cand.is_file():
                return cand
    else:
        for cand in (pool_dir / ".venv" / "bin" / "python", Path(sys.executable)):
            if cand.is_file():
                return cand
    return Path(sys.executable)


def get_proxy_pool_status_sync(root: Path = AUTO_FACTORY_ROOT) -> dict[str, Any]:
    snap_path = _resolve_proxy_snapshot_path(root)
    sync_script, _ = _resolve_pool_sync_script()
    with _POOL_LOCK:
        running = bool(_POOL_STATE["running"])
        last_error = str(_POOL_STATE["last_error"] or "")
        stale = bool(_POOL_STATE["stale"])

    if snap_path is None:
        return {
            "available": False,
            "live_count": 0,
            "total_listeners": 0,
            "updated_at": "",
            "source": "",
            "port_range": "",
            "median_latency_ms": None,
            "unique_ip_count": None,
            "subnet_24_count": None,
            "refresh_supported": sync_script is not None,
            "refresh_running": running,
            "last_refresh_error": last_error,
            "stale": stale,
        }

    try:
        raw = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "available": False,
            "live_count": 0,
            "total_listeners": 0,
            "updated_at": "",
            "source": "",
            "port_range": "",
            "median_latency_ms": None,
            "unique_ip_count": None,
            "subnet_24_count": None,
            "refresh_supported": sync_script is not None,
            "refresh_running": running,
            "last_refresh_error": f"快照解析失败: {exc}",
            "stale": True,
        }

    ports = [int(p) for p in (raw.get("ports") or []) if str(p).isdigit()]
    port_range = f"{min(ports)}–{max(ports)}" if ports else ""
    lat_map = raw.get("latency_ms") if isinstance(raw.get("latency_ms"), Mapping) else {}
    lat_vals = [float(v) for v in lat_map.values() if isinstance(v, (int, float))]
    median_ms = round(statistics.median(lat_vals), 1) if lat_vals else None

    unique_ip_count = raw.get("unique_ip_count") if isinstance(raw.get("unique_ip_count"), int) else None
    subnet_24_count = raw.get("subnet_24_count") if isinstance(raw.get("subnet_24_count"), int) else None

    return {
        "available": True,
        "live_count": int(raw.get("live_count") or len(ports)),
        "total_listeners": int(raw.get("total_listeners") or len(ports)),
        "updated_at": str(raw.get("updated_at") or ""),
        "source": str(raw.get("source") or "mihomo-pool"),
        "port_range": port_range,
        "median_latency_ms": median_ms,
        "unique_ip_count": unique_ip_count,
        "subnet_24_count": subnet_24_count,
        "refresh_supported": sync_script is not None,
        "refresh_running": running,
        "last_refresh_error": last_error,
        "stale": stale,
    }


async def get_proxy_pool_status(root: Path = AUTO_FACTORY_ROOT) -> dict[str, Any]:
    return await asyncio.to_thread(get_proxy_pool_status_sync, root)


def _run_pool_refresh_worker(script_path: Path, py_bin: Path) -> None:
    try:
        proc = subprocess.run(
            [str(py_bin), str(script_path), "--probe-only"],
            cwd=str(script_path.parent),
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        with _POOL_LOCK:
            if proc.returncode == 0:
                _POOL_STATE["last_error"] = ""
                _POOL_STATE["stale"] = False
            else:
                err_txt = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
                _POOL_STATE["last_error"] = err_txt[-200:]
                _POOL_STATE["stale"] = True
    except Exception as exc:
        with _POOL_LOCK:
            _POOL_STATE["last_error"] = str(exc)[:200]
            _POOL_STATE["stale"] = True
    finally:
        with _POOL_LOCK:
            _POOL_STATE["running"] = False
            _POOL_STATE["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")


async def trigger_proxy_pool_refresh(root: Path = AUTO_FACTORY_ROOT) -> dict[str, Any]:
    sync_script, py_bin = _resolve_pool_sync_script()
    if sync_script is None or py_bin is None:
        raise FileNotFoundError("当前主机未安装独立代理池探活脚本（仅支持只读查看快照）")

    with _POOL_LOCK:
        if _POOL_STATE["running"]:
            return {
                "ok": True,
                "accepted": True,
                "already_running": True,
                "message": "代理池探活刷新正在进行中，已复用当前任务。",
            }
        _POOL_STATE["running"] = True
        _POOL_STATE["started_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _POOL_STATE["last_error"] = ""

    asyncio.create_task(asyncio.to_thread(_run_pool_refresh_worker, sync_script, py_bin))
    return {
        "ok": True,
        "accepted": True,
        "already_running": False,
        "message": "已受理代理池探活刷新，将在后台异步更新端口快照。",
    }
