#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Mac 24h UTC 自动化总控调度器与每日项目管理中心 (scheduler.py)
============================================================
功能：
1. 严格锁定标准 UTC 时间（不依赖系统本地时区），按 `projects.yaml` 中的 `utc_time` 每日定时触发；
2. 同时支持 Python (`python3 main.py --auto`) 与 Node.js (`node index.js --once`) 项目；
3. 动态热加载：修改 `projects.yaml`（新增项目、将 enabled 改为 false 削减项目、调整时间）无需重启调度器，自动生效；
4. 自动解析子项目输出的 `[AUTO_SUMMARY]` 行，实时更新 `logs/今日运行看板_YYYY-MM-DD.md` 并在设定时间推送每日汇总日报；
5. 支持超时强杀 (`timeout_minutes`) 与失败自动重试 (`retry`)，防止单项目卡死拖垮整机。

常用命令：
  python scheduler.py --status              # 查看当前所有登记项目的排期与今日运行状态
  python scheduler.py --run-now <项目ID>    # 立即在当前机器试跑指定项目的 --auto 模式
  python scheduler.py --run-all             # 立即按顺序跑一遍所有 enabled=true 的项目
  python scheduler.py                       # 启动 24 小时 UTC 常驻守护循环（在 Mac 上运行）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import httpx

FACTORY_DIR = Path(__file__).resolve().parent
PROJECTS_YAML = FACTORY_DIR / "projects.yaml"

_SHARED_ENV = os.environ.get("AUTO_FACTORY_SHARED_DIR", "").strip()
if _SHARED_ENV:
    SHARED_DIR = Path(_SHARED_ENV).resolve()
    LOGS_DIR = SHARED_DIR / "logs"
    STATE_FILE = SHARED_DIR / "scheduler" / "scheduler_daily_state.json"
else:
    SHARED_DIR = FACTORY_DIR / "logs"
    LOGS_DIR = FACTORY_DIR / "logs"
    STATE_FILE = FACTORY_DIR / "logs" / "scheduler_daily_state.json"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from factory_lib.daily_metrics import (  # noqa: E402
    AUTH_HINT_RE,
    count_launches_from_logs,
    read_sanitized_daily_accounts,
    record_task_duration,
    summarize_project_csv,
)
from factory_lib.projects_config import is_valid_hh_mm, load_projects_config, validate_projects_config  # noqa: E402
from factory_lib.runtime_resolver import (  # noqa: E402
    MAX_CONCURRENT_TASKS,
    active_task,
    list_active_tasks,
    resolve_task_command,
)

SUMMARY_RE = re.compile(r"\[AUTO_SUMMARY\]\s*(\{.*\})")


def resolve_live_factory_dir() -> Path:
    """在 Mac 不可变发布架构下动态定位最新激活的 `current/` 目录，使常驻守护进程免重启即可感知热发版。"""
    if _SHARED_ENV:
        cand = SHARED_DIR.parent / "current"
        if (cand / "projects.yaml").is_file():
            return cand
    return FACTORY_DIR


def resolve_live_release_id(live_dir: Path) -> str:
    """读取当前 `current` 软链指向的真实 release_id。"""
    try:
        if live_dir.is_symlink():
            return Path(os.readlink(live_dir)).name
    except OSError:
        pass
    return os.environ.get("AUTO_FACTORY_RELEASE_ID", "local")


def build_child_scheduler_env(
    live_dir: Path,
    base_env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """构造守护进程拉起 `--run-now` 子进程的环境变量：仅在双机 shared 模式下透传 AUTO_FACTORY_SHARED_DIR，防止单机平铺模式路径嵌套。"""
    env = dict(base_env if base_env is not None else os.environ)
    if _SHARED_ENV:
        env["AUTO_FACTORY_SHARED_DIR"] = str(SHARED_DIR)
    else:
        env.pop("AUTO_FACTORY_SHARED_DIR", None)
    env["AUTO_FACTORY_RELEASE_ID"] = resolve_live_release_id(live_dir)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_today() -> str:
    return utc_now().strftime("%Y-%m-%d")


def utc_hm() -> str:
    return utc_now().strftime("%H:%M")


def load_scheduler_config(path: Path = PROJECTS_YAML, factory_dir: Optional[Path] = None) -> dict[str, Any]:
    """加载并严格校验调度配置，校验失败时直接抛出 ValueError。"""
    target_path = Path(path)
    root_dir = Path(factory_dir) if factory_dir is not None else FACTORY_DIR
    cfg = load_projects_config(target_path)
    errors = validate_projects_config(cfg, root_dir)
    if errors:
        raise ValueError("projects.yaml 配置校验失败: " + "; ".join(errors))
    return cfg


def task_due(task: Mapping[str, Any], state: Mapping[str, Any], now_hm: str) -> bool:
    """判定某任务在当前 UTC 时分是否到达执行窗口（当天已记录运行则绝不重复触发）。"""
    if not bool(task.get("enabled", True)) or bool(task.get("archived", False)):
        return False
    tid = str(task.get("id", "")).strip()
    if not tid or tid in state.get("runs", {}):
        return False
    sched_hm = str(task.get("utc_time", "02:00")).strip()
    return now_hm >= sched_hm


def load_daily_state() -> dict[str, Any]:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    today = utc_today()
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if data.get("utc_date") == today:
                return data
        except Exception:
            pass
    return {"utc_date": today, "runs": {}, "report_sent": False}


def save_daily_state(state: dict[str, Any]) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.parent / f".{STATE_FILE.name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _pid_is_alive(pid: int) -> bool:
    """跨平台检测进程 PID 是否仍在运行（Windows 绝不调用 os.kill(pid, 0)，避免发送 CTRL_C_EVENT）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetLastError.restype = wintypes.DWORD

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return kernel32.GetLastError() == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False
    return True


def list_active_task_locks(shared_dir: Path) -> list[dict[str, Any]]:
    """列出当前所有仍在存活的并发活跃任务（兼容 active_tasks/*.json 与旧 active_task.json）。"""
    return list_active_tasks(Path(shared_dir))


def check_active_task_lock(shared_dir: Path) -> Optional[dict[str, Any]]:
    """检测是否存在仍在存活的活跃任务锁，若不存在或进程已退出则视为残留锁返回 None。"""
    active_list = list_active_task_locks(shared_dir)
    return active_list[0] if active_list else None


def _resolve_ssl_cert_file(cmd_python: str = "") -> str:
    """为子进程解析可用的 CA 根证书文件，避免 macOS 官方 Python 缺省 openssl cert.pem 导致 SSL 失败。"""
    env_cert = os.environ.get("SSL_CERT_FILE", "").strip()
    if env_cert and Path(env_cert).is_file():
        return env_cert

    try:
        import certifi

        ca_path = Path(certifi.where())
        if ca_path.is_file():
            return str(ca_path)
    except Exception:
        pass

    if os.name != "nt":
        if cmd_python:
            try:
                py_path = Path(cmd_python)
                for base_py in (py_path, py_path.resolve()):
                    lib_dir = base_py.parent.parent / "lib"
                    if lib_dir.is_dir():
                        for cand in sorted(lib_dir.glob("python*/site-packages/certifi/cacert.pem"), reverse=True):
                            if cand.is_file():
                                return str(cand)
            except Exception:
                pass

        user_py_root = Path.home() / "Library/Python"
        if user_py_root.is_dir():
            try:
                for cand in sorted(user_py_root.glob("*/lib/python/site-packages/certifi/cacert.pem"), reverse=True):
                    if cand.is_file():
                        return str(cand)
            except Exception:
                pass

        sys_pem = Path("/etc/ssl/cert.pem")
        if sys_pem.is_file():
            return str(sys_pem)

    return ""


def _mark_task_running(cfg: dict[str, Any], state: dict[str, Any], task: Mapping[str, Any], trigger: str = "scheduled") -> None:
    """在启动子任务前登记 RUNNING 状态、累计当日启动次数并刷新今日运行看板。"""
    tid = str(task.get("id", "")).strip()
    if not tid:
        return
    prev_run = state.get("runs", {}).get(tid)
    prev_dict = prev_run if isinstance(prev_run, dict) else {}
    log_prev = count_launches_from_logs(LOGS_DIR, tid, utc_today())
    prev_count = int(prev_dict.get("launch_count") or max(log_prev, 1 if prev_dict else 0))
    history = list(prev_dict.get("launch_history") or [])
    now_str = utc_now().strftime("%H:%M:%S UTC")
    history.append({"utc_time": now_str, "trigger": trigger, "status": "RUNNING"})
    state.setdefault("runs", {})[tid] = {
        "id": tid,
        "name": task.get("name", tid),
        "status": "RUNNING",
        "utc_time": now_str,
        "summary": {},
        "launch_count": prev_count + 1,
        "launch_history": history[-20:],
    }
    save_daily_state(state)
    generate_daily_markdown_report(cfg, state)


def _finalize_task_run(cfg: dict[str, Any], state: dict[str, Any], tid: str, res: dict[str, Any]) -> None:
    """将执行结果与当天累计启动次数、运行历史合并落盘，独立记录耗时趋势并刷新看板。"""
    prev_run = state.get("runs", {}).get(tid)
    prev_dict = prev_run if isinstance(prev_run, dict) else {}
    launch_count = int(prev_dict.get("launch_count") or 1)
    history = list(prev_dict.get("launch_history") or [])
    if history:
        history[-1] = {
            **history[-1],
            "status": res.get("status", "UNKNOWN"),
            "elapsed_sec": res.get("elapsed_sec"),
            "finished_utc": utc_now().strftime("%H:%M:%S UTC"),
        }
    res["launch_count"] = launch_count
    res["launch_history"] = history[-20:]
    state.setdefault("runs", {})[tid] = res
    save_daily_state(state)
    elapsed_val = res.get("elapsed_sec")
    if isinstance(elapsed_val, (int, float)) and float(elapsed_val) > 0:
        record_task_duration(
            SHARED_DIR,
            tid,
            float(elapsed_val),
            str(res.get("status") or "UNKNOWN"),
            utc_date=str(state.get("utc_date") or utc_today()),
            utc_time_str=str(res.get("utc_time") or ""),
        )
    generate_daily_markdown_report(cfg, state)


def _task_supports_range_flag(entry_path: Path) -> bool:
    """静态检查项目入口或 `.autofactory_actions.json` 是否支持 `--range` 参数。"""
    actions_meta = entry_path.parent / ".autofactory_actions.json"
    if actions_meta.is_file():
        try:
            meta = json.loads(actions_meta.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and "supports_range" in meta:
                return bool(meta.get("supports_range"))
        except Exception:
            pass
    if entry_path.is_file():
        try:
            return "--range" in entry_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return False
    return False


def _replace_or_set_range_arg(cmd: list[str], failed_range: str) -> list[str]:
    """将命令参数中的 `--range` 替换为失败序号压缩区间（如 `2,17-19`），缺失则追加。"""
    out: list[str] = []
    replaced = False
    i = 0
    while i < len(cmd):
        tok = str(cmd[i])
        if tok == "--range":
            out.extend(["--range", failed_range])
            replaced = True
            i += 2 if (i + 1 < len(cmd)) else 1
            continue
        if tok.startswith("--range="):
            out.extend(["--range", failed_range])
            replaced = True
            i += 1
            continue
        out.append(tok)
        i += 1
    if not replaced:
        out.extend(["--range", failed_range])
    return out


def send_webhook_alert_once(
    cfg: Mapping[str, Any],
    state: dict[str, Any],
    alert_key: str,
    text: str,
) -> bool:
    """对同日同键值的异常（如逾期未启动、鉴权失效）最多推送 1 次 Webhook 告警，杜绝重复刷屏。"""
    webhook = str(cfg.get("webhook_url") or "").strip()
    if not webhook or not alert_key:
        return False
    sent_list = state.setdefault("alerts_sent", [])
    if not isinstance(sent_list, list):
        sent_list = []
        state["alerts_sent"] = sent_list
    if alert_key in sent_list:
        return False
    try:
        with httpx.Client(timeout=10.0, trust_env=False) as client:
            resp = client.post(webhook, json={"msg_type": "text", "content": {"text": text}})
            if resp.status_code >= 400:
                return False
        # 落盘前重读最新 state 再合并 alerts_sent，绝不覆盖并发子进程刚写入的 runs[tid]
        latest = load_daily_state()
        latest_sent = latest.setdefault("alerts_sent", [])
        if not isinstance(latest_sent, list):
            latest_sent = []
            latest["alerts_sent"] = latest_sent
        if alert_key not in latest_sent:
            latest_sent.append(alert_key)
        if len(latest_sent) > 200:
            del latest_sent[:-200]
        save_daily_state(latest)
        if alert_key not in sent_list:
            sent_list.append(alert_key)
        if len(sent_list) > 200:
            del sent_list[:-200]
        return True
    except Exception:
        return False


def find_overdue_tasks(
    cfg: Mapping[str, Any],
    state: Mapping[str, Any],
    active_ids: set[str],
    *,
    now_dt: Optional[datetime] = None,
    logs_dir: Path = LOGS_DIR,
) -> list[dict[str, Any]]:
    """检测已过排期 + 宽限期仍未启动的启用项目（满并发正常排队时不误报）。"""
    if len(active_ids) >= MAX_CONCURRENT_TASKS:
        return []
    cur_dt = now_dt.astimezone(timezone.utc) if isinstance(now_dt, datetime) else utc_now()
    day_str = cur_dt.strftime("%Y-%m-%d")
    now_min = cur_dt.hour * 60 + cur_dt.minute
    runs = state.get("runs", {}) if isinstance(state.get("runs"), Mapping) else {}

    overdue: list[dict[str, Any]] = []
    for t in cfg.get("tasks", []):
        if not isinstance(t, Mapping):
            continue
        if not bool(t.get("enabled", True)) or bool(t.get("archived", False)):
            continue
        tid = str(t.get("id") or "").strip()
        if not tid or tid in active_ids or tid in runs:
            continue
        utime = str(t.get("utc_time") or "").strip()
        if not is_valid_hh_mm(utime):
            continue
        h_s, m_s = utime.split(":", 1)
        sched_min = int(h_s) * 60 + int(m_s)
        try:
            grace = max(5, min(int(t.get("grace_minutes", 30) or 30), 720))
        except (TypeError, ValueError):
            grace = 30
        if now_min < sched_min + grace:
            continue
        if count_launches_from_logs(logs_dir, tid, day_str) > 0:
            continue
        overdue.append({
            "id": tid,
            "name": str(t.get("name") or tid),
            "utc_time": utime,
            "overdue_minutes": now_min - sched_min,
        })
    return overdue


def execute_task(
    task: dict[str, Any],
    *,
    is_manual_override: bool = False,
    retry_failed_delay_sec: float = 15.0,
    max_auto_retry_accounts: int = 20,
    factory_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """执行单个自动化项目（按项目分目录实时日志、独立运行时解析、活跃任务锁、超时强杀与失败单号自动收尾补跑）。"""
    base_factory = Path(factory_dir).resolve() if factory_dir is not None else FACTORY_DIR
    task_id = task["id"]
    task_name = task.get("name", task_id)
    entry_rel = task.get("entry", f"projects/{task_id}/main.py")
    entry_path = (base_factory / entry_rel).resolve()
    proj_dir = entry_path.parent
    timeout_sec = max(60, int(task.get("timeout_minutes", 60)) * 60)
    max_retries = max(0, int(task.get("retry", 1)))
    auto_retry_rounds = max(0, min(5, int(task.get("auto_retry_failed", 1) or 0)))
    release_id = os.environ.get("AUTO_FACTORY_RELEASE_ID", "local")
    task_log_dir = LOGS_DIR / "projects" / task_id
    task_log_dir.mkdir(parents=True, exist_ok=True)
    task_log_path = task_log_dir / f"{utc_today()}.log"

    if not entry_path.exists():
        return {
            "id": task_id,
            "name": task_name,
            "status": "ERROR",
            "error": f"找不到入口文件: {entry_rel}",
            "utc_time": utc_now().strftime("%H:%M:%S UTC"),
            "log_file": str(task_log_path),
        }

    cmd = resolve_task_command(base_factory, task)
    overall_t0 = time.time()
    res: dict[str, Any] = {"id": task_id, "name": task_name, "status": "FAILED", "log_file": str(task_log_path)}
    last_out_text = ""

    def _build_subproc_env() -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["AUTO_RUN"] = "1"
        if os.name != "nt":
            extra_path = "/opt/homebrew/bin:/Library/Frameworks/Python.framework/Versions/3.13/bin:/usr/local/bin"
            old_path = env.get("PATH", "")
            env["PATH"] = f"{extra_path}:{old_path}" if old_path else extra_path
        cur_ssl = str(env.get("SSL_CERT_FILE", "")).strip()
        if not cur_ssl or not Path(cur_ssl).is_file():
            cert_path = _resolve_ssl_cert_file(str(cmd[0]) if cmd else "")
            if cert_path:
                env["SSL_CERT_FILE"] = cert_path
                env.setdefault("REQUESTS_CA_BUNDLE", cert_path)
        return env

    with active_task(SHARED_DIR, release_id, task_id):
        for attempt in range(1, max_retries + 2):
            print(f"\n🚀 [{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}] 启动项目: {task_name} (第 {attempt} 次尝试)", flush=True)
            t0 = time.time()
            try:
                env = _build_subproc_env()
                task_log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(task_log_path, "a+b") as log_fp:
                    log_fp.seek(0, os.SEEK_END)
                    start_offset = log_fp.tell()
                    header = (
                        f"\n===== [{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}] "
                        f"启动任务 {task_id} (第 {attempt} 次尝试) | 命令: {' '.join(str(x) for x in cmd)} =====\n"
                    )
                    log_fp.write(header.encode("utf-8", errors="replace"))
                    log_fp.flush()

                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(proj_dir),
                        env=env,
                        stdout=log_fp,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        proc.wait(timeout=timeout_sec)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                        timeout_msg = f"\n⏰ [TIMEOUT] 任务运行超时 (>{task.get('timeout_minutes', 60)} 分钟)，已自动强杀保护！\n"
                        log_fp.write(timeout_msg.encode("utf-8", errors="replace"))
                        log_fp.flush()
                        print(f"⏰ [{task_name}] 运行超时 (>{task.get('timeout_minutes', 60)}m)，已自动强杀保护！", flush=True)
                        return {
                            "id": task_id,
                            "name": task_name,
                            "status": "TIMEOUT",
                            "elapsed_sec": round(time.time() - overall_t0, 2),
                            "utc_time": utc_now().strftime("%H:%M:%S UTC"),
                            "error": f"超时强杀 (>{task.get('timeout_minutes', 60)} 分钟)",
                            "log_file": str(task_log_path),
                        }

                    log_fp.flush()
                    log_fp.seek(0, os.SEEK_END)
                    end_offset = log_fp.tell()
                    max_tail_bytes = 512 * 1024
                    if end_offset > start_offset:
                        read_from = max(start_offset, end_offset - max_tail_bytes)
                        log_fp.seek(read_from)
                        out_text = log_fp.read(end_offset - read_from).decode("utf-8", errors="replace")
                    else:
                        out_text = ""
                    last_out_text = out_text

                elapsed = round(time.time() - t0, 2)
                summary_data = None
                for line in reversed(out_text.splitlines()):
                    m = SUMMARY_RE.search(line)
                    if m:
                        try:
                            summary_data = json.loads(m.group(1))
                            break
                        except Exception:
                            pass

                if proc.returncode == 0:
                    res = {
                        "id": task_id,
                        "name": task_name,
                        "status": "SUCCESS",
                        "elapsed_sec": elapsed,
                        "utc_time": utc_now().strftime("%H:%M:%S UTC"),
                        "summary": summary_data or {},
                        "log_file": str(task_log_path),
                    }
                    print(f"✅ [{task_name}] 运行完成 (耗时 {elapsed}s): {summary_data or 'OK'}", flush=True)
                    break
                else:
                    err_tail = "\n".join(out_text.strip().splitlines()[-5:])
                    print(f"⚠️ [{task_name}] 退出码 {proc.returncode}: {err_tail}", flush=True)
                    if attempt <= max_retries:
                        time.sleep(5.0)
                        continue
                    res = {
                        "id": task_id,
                        "name": task_name,
                        "status": "FAILED",
                        "elapsed_sec": elapsed,
                        "utc_time": utc_now().strftime("%H:%M:%S UTC"),
                        "summary": summary_data or {},
                        "error": err_tail[:300],
                        "log_file": str(task_log_path),
                    }
                    break
            except Exception as e:
                print(f"❌ [{task_name}] 启动异常: {e}", flush=True)
                return {
                    "id": task_id,
                    "name": task_name,
                    "status": "FAILED",
                    "utc_time": utc_now().strftime("%H:%M:%S UTC"),
                    "error": str(e)[:200],
                    "log_file": str(task_log_path),
                }

        # 主轮结束后：检查是否存在鉴权失效或少量偶发失败单号可自动收尾补跑
        data_root = SHARED_DIR.parent if SHARED_DIR.name == "shared" else base_factory
        try:
            acct_snap = read_sanitized_daily_accounts(data_root, task_id, utc_today(), is_today=True)
        except Exception:
            acct_snap = {"available": False, "source": "none", "failed_indices": [], "failed_range": "", "summary": {"total": 0, "failed": 0}}

        failed_indices = list(acct_snap.get("failed_indices") or [])

        def _is_auth_expired_for_run(snap: Mapping[str, Any], log_tail: str, proc_failed: bool) -> bool:
            if snap.get("source") == "daily_csv":
                failed_rows = [
                    r for r in (snap.get("rows") or [])
                    if isinstance(r, Mapping) and r.get("status") == "failed"
                ]
                if failed_rows:
                    if any(AUTH_HINT_RE.search(str(r.get("reason") or "")) for r in failed_rows):
                        return True
                    # 若失败行均有非鉴权失败原因（如网络超时），绝不因早期已自愈账号日志中的 401 误杀整项目
                    if any(str(r.get("reason") or "").strip() for r in failed_rows):
                        return False
                    return bool(proc_failed and AUTH_HINT_RE.search(log_tail))
                return False
            return bool(proc_failed and AUTH_HINT_RE.search(log_tail))

        def _sync_res_summary_from_snap(snap: Mapping[str, Any]) -> None:
            sm_new = snap.get("summary") if isinstance(snap.get("summary"), Mapping) else {}
            if snap.get("source") == "daily_csv" and int(sm_new.get("total") or 0) > 0:
                cur_sm = res.get("summary") if isinstance(res.get("summary"), dict) else {}
                res["summary"] = {
                    **cur_sm,
                    "total": int(sm_new.get("total") or 0),
                    "success": int(sm_new.get("completed") or 0),
                    "skipped": int(sm_new.get("skipped_done") or 0) + int(sm_new.get("skipped_other") or 0),
                    "failed": int(sm_new.get("failed") or 0),
                }

        proc_failed = res.get("status") != "SUCCESS"
        if _is_auth_expired_for_run(acct_snap, last_out_text, proc_failed):
            res["auth_expired"] = True
        elif (
            not is_manual_override
            and auto_retry_rounds > 0
            and acct_snap.get("source") == "daily_csv"
            and 0 < len(failed_indices) <= max_auto_retry_accounts
            and acct_snap.get("failed_range")
            and _task_supports_range_flag(entry_path)
        ):
            for r_idx in range(1, auto_retry_rounds + 1):
                cur_failed = list(acct_snap.get("failed_indices") or [])
                cur_range = str(acct_snap.get("failed_range") or "").strip()
                if not cur_range or not (0 < len(cur_failed) <= max_auto_retry_accounts):
                    break
                if retry_failed_delay_sec > 0:
                    time.sleep(float(retry_failed_delay_sec))
                retry_cmd = _replace_or_set_range_arg(cmd, cur_range)
                print(
                    f"🔁 [{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}] `{task_id}` 自动收尾补跑 "
                    f"(第 {r_idx}/{auto_retry_rounds} 轮 | 失败单号 {len(cur_failed)} 个: --range {cur_range})",
                    flush=True,
                )
                r_out = ""
                r_rc = 0
                try:
                    env = _build_subproc_env()
                    with open(task_log_path, "a+b") as log_fp:
                        log_fp.seek(0, os.SEEK_END)
                        r_start = log_fp.tell()
                        r_header = (
                            f"\n===== [{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}] "
                            f"自动收尾补跑 {task_id} (第 {r_idx}/{auto_retry_rounds} 轮 | 失败单号 {len(cur_failed)} 个: --range {cur_range}) =====\n"
                        )
                        log_fp.write(r_header.encode("utf-8", errors="replace"))
                        log_fp.flush()
                        r_proc = subprocess.Popen(
                            retry_cmd,
                            cwd=str(proj_dir),
                            env=env,
                            stdout=log_fp,
                            stderr=subprocess.STDOUT,
                        )
                        try:
                            r_proc.wait(timeout=timeout_sec)
                            r_rc = int(r_proc.returncode or 0)
                        except subprocess.TimeoutExpired:
                            r_proc.kill()
                            r_proc.wait()
                            log_fp.write(b"\n[TIMEOUT] \xe8\x87\xaa\xe5\x8a\xa8\xe6\x94\xb6\xe5\xb0\xbe\xe8\xa1\xa5\xe8\xb7\x91\xe8\xb6\x85\xe6\x97\xb6\xef\xbc\x8c\xe5\xb7\xb2\xe4\xb8\xad\xe6\xad\xa2\xe8\xa1\xa5\xe8\xb7\x91\xe3\x80\x82\n")
                            log_fp.flush()
                            break
                        log_fp.flush()
                        log_fp.seek(0, os.SEEK_END)
                        r_end = log_fp.tell()
                        if r_end > r_start:
                            r_from = max(r_start, r_end - 256 * 1024)
                            log_fp.seek(r_from)
                            r_out = log_fp.read(r_end - r_from).decode("utf-8", errors="replace")
                except Exception:
                    break

                res["auto_retried_rounds"] = r_idx
                res["auto_retried_range"] = cur_range
                res["elapsed_sec"] = round(time.time() - overall_t0, 2)
                res["utc_time"] = utc_now().strftime("%H:%M:%S UTC")
                try:
                    acct_snap = read_sanitized_daily_accounts(data_root, task_id, utc_today(), is_today=True)
                except Exception:
                    break
                _sync_res_summary_from_snap(acct_snap)
                rem_failed = list(acct_snap.get("failed_indices") or [])
                if _is_auth_expired_for_run(acct_snap, r_out, r_rc != 0):
                    res["auth_expired"] = True
                    break
                if acct_snap.get("source") == "daily_csv" and len(rem_failed) == 0 and int(acct_snap["summary"].get("total") or 0) > 0:
                    res["status"] = "SUCCESS"
                    res.pop("error", None)
                    print(f"✅ [{task_name}] 自动收尾补跑已将失败单号全部修复！", flush=True)
                    break

    return res


def generate_daily_markdown_report(cfg: dict[str, Any], state: dict[str, Any]) -> Path:
    """生成每日项目状态与运行汇总看板 Markdown（直观展示哪些在跑、哪些已停用、今日战果）。"""
    today = state["utc_date"]
    report_path = LOGS_DIR / f"今日运行看板_{today}.md"
    tasks = cfg.get("tasks", [])
    runs = state.get("runs", {})

    lines = [
        f"# 📊 Auto-Factory 每日自动化项目运行看板 ({today} UTC)",
        "",
        f"- **最后刷新时间**：`{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}`",
        f"- **登记项目总数**：{len(tasks)} 个（启用中：{sum(1 for t in tasks if t.get('enabled', True))} 个，已暂停：{sum(1 for t in tasks if not t.get('enabled', True))} 个）",
        "",
        "| 序号 | 项目 ID | 项目名称 | 语言 | 每日 UTC 排期 | 开关状态 | 今日执行结果 | 完成度 / 成功率 | 启动次数 | 耗时 |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :--- | :---: | :---: |",
    ]

    for idx, t in enumerate(tasks, start=1):
        tid = t.get("id", "")
        tname = t.get("name", tid)
        ttype = t.get("type", "python")
        utime = t.get("utc_time", "02:00")
        archived = bool(t.get("archived", False))
        enabled = bool(t.get("enabled", True)) and not archived
        if archived:
            en_str = "📦 已归档"
        elif enabled:
            en_str = "🟢 启用"
        else:
            en_str = "⚪ 已暂停"

        run_info = runs.get(tid)
        csv_stats = summarize_project_csv(SHARED_DIR / "projects" / tid / "data" / f"daily_tasks_{today}.csv")
        launches = int((run_info or {}).get("launch_count") or count_launches_from_logs(LOGS_DIR, tid, today) or (1 if run_info else 0))

        if not run_info and csv_stats is None:
            st_str = "⏳ 待执行" if enabled else "➖ 不执行"
            acct_str = "-"
            el_str = "-"
        else:
            st = (run_info or {}).get("status", "UNKNOWN")
            if st == "SUCCESS":
                st_icon = "✅ 成功"
            elif st == "RUNNING":
                st_icon = "🏃 运行中"
            elif st == "TIMEOUT":
                st_icon = "⏰ 超时"
            else:
                st_icon = "❌ 失败" if run_info else "🏃 进行中"
            st_str = f"{st_icon} ({(run_info or {}).get('utc_time', '')})".strip()
            if csv_stats is not None:
                tot = csv_stats["total"]
                suc = csv_stats["success"]
                fai = csv_stats["failed"]
                attempted = suc + fai
                rate_str = f"成功率 {round(suc / attempted * 100, 1)}%" if attempted > 0 else "-"
                acct_str = f"`{suc}/{tot}` ({rate_str}, 失败 {fai})"
            else:
                sm = (run_info or {}).get("summary") or {}
                if sm:
                    tot = int(sm.get("total", 0))
                    suc = int(sm.get("success", 0))
                    fai = int(sm.get("failed", 0))
                    attempted = suc + fai
                    rate_str = f"成功率 {round(suc / attempted * 100, 1)}%" if attempted > 0 else "-"
                    acct_str = f"`{suc}/{tot}` ({rate_str}, 失败 {fai})"
                else:
                    acct_str = ((run_info or {}).get("error") or "-")[:40]
            el_str = "-" if st == "RUNNING" else f"{(run_info or {}).get('elapsed_sec', 0)}s"

        lines.append(
            f"| {idx} | `{tid}` | {tname} | `{ttype}` | `{utime} UTC` | {en_str} | {st_str} | {acct_str} | {launches} 次 | {el_str} |"
        )

    report_content = "\n".join(lines) + "\n"
    report_path.write_text(report_content, encoding="utf-8")

    # 如有配置 Webhook，推送消息
    webhook = str(cfg.get("webhook_url", "")).strip()
    if webhook and not state.get("report_sent") and utc_hm() >= str(cfg.get("daily_report_utc", "12:00")):
        try:
            with httpx.Client(timeout=10.0, trust_env=False) as client:
                client.post(webhook, json={"msg_type": "text", "content": {"text": report_content}})
            state["report_sent"] = True
        except Exception:
            pass

    return report_path


def print_status_table() -> None:
    cfg = load_scheduler_config(PROJECTS_YAML)
    state = load_daily_state()
    report_file = generate_daily_markdown_report(cfg, state)
    print(report_file.read_text(encoding="utf-8"))
    print(f"📄 看板文件已生成至: {report_file}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-Factory Mac 24h UTC 调度器")
    parser.add_argument("--status", action="store_true", help="查看所有项目排期与今日运行看板")
    parser.add_argument("--run-now", type=str, metavar="PROJECT_ID", help="立即执行指定的项目 ID")
    parser.add_argument(
        "--override-args",
        type=str,
        default="",
        help="配合 --run-now 使用：临时覆盖本次运行参数（如 '--auto --action onetime --workers 3'），不改 projects.yaml",
    )
    parser.add_argument("--run-all", action="store_true", help="立即按顺序运行所有 enabled=true 的项目")
    args = parser.parse_args()

    cfg = load_scheduler_config(PROJECTS_YAML)
    state = load_daily_state()

    if args.status:
        print_status_table()
        return

    if args.run_now:
        target_id = args.run_now.strip()
        active_list = list_active_task_locks(SHARED_DIR)
        for item in active_list:
            if str(item.get("task_id", "")).strip() == target_id:
                print(
                    f"⚠️ 项目 `{target_id}` 已在运行中 (pid={item.get('pid')})，已阻止同一项目重复启动！",
                    flush=True,
                )
                sys.exit(3)
        if len(active_list) >= MAX_CONCURRENT_TASKS:
            running_ids = ", ".join(str(x.get("task_id", "?")) for x in active_list)
            print(
                f"⚠️ 当前并发运行任务已达上限 ({len(active_list)}/{MAX_CONCURRENT_TASKS}: {running_ids})，"
                f"请等待任一任务结束或手动停止后再启动！",
                flush=True,
            )
            sys.exit(3)
        tasks = [t for t in cfg.get("tasks", []) if t.get("id") == target_id]
        if not tasks:
            # 若未在 yaml 中找到，尝试直接按目录名构造
            tasks = [{"id": target_id, "name": target_id, "type": "python", "entry": f"projects/{target_id}/main.py"}]
        run_task = dict(tasks[0])
        override_args = str(args.override_args or "").strip()
        if override_args:
            run_task["args"] = override_args
        _mark_task_running(cfg, state, run_task, trigger="manual")
        res = execute_task(run_task, is_manual_override=bool(override_args))
        # 多任务并发时重新读取最新 state 再合并写回，防止互相覆盖其他项目的当日状态
        latest_state = load_daily_state()
        _finalize_task_run(cfg, latest_state, target_id, res)
        if res.get("auth_expired"):
            send_webhook_alert_once(
                cfg,
                latest_state,
                f"auth:{target_id}",
                f"🔑 [Auto-Factory 鉴权失效告警] 项目 `{target_id}` ({run_task.get('name', target_id)}) "
                "检测到登录凭证/Cookie/Token 过期，已自动跳过无效重跑，请及时更新凭证。",
            )
        return

    if args.run_all:
        for t in cfg.get("tasks", []):
            if t.get("enabled", True) and not t.get("archived", False):
                _mark_task_running(cfg, state, t, trigger="manual")
                res = execute_task(t)
                latest_state = load_daily_state()
                _finalize_task_run(cfg, latest_state, t["id"], res)
                if res.get("auth_expired"):
                    send_webhook_alert_once(
                        cfg,
                        latest_state,
                        f"auth:{t['id']}",
                        f"🔑 [Auto-Factory 鉴权失效告警] 项目 `{t['id']}` ({t.get('name', t['id'])}) "
                        "检测到登录凭证/Cookie/Token 过期，已自动跳过无效重跑，请及时更新凭证。",
                    )
                state = latest_state
        report = generate_daily_markdown_report(cfg, state)
        print(f"\n📊 全部启用项目已执行完毕！今日看板: {report}")
        return

    # 24 小时常驻守护循环 (Mac 端运行，支持最多 MAX_CONCURRENT_TASKS=5 个不同项目并发运行，自动跟随最新 current 软链)
    print("=" * 68, flush=True)
    print(f" 🤖 Auto-Factory 24h UTC 守护调度器已启动 | 当前 UTC: {utc_now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print(f" 📌 配置文件: {PROJECTS_YAML} (支持免停机热激活 current 软链跟随 | 最大并发: {MAX_CONCURRENT_TASKS})", flush=True)
    print(f" 📌 已加载任务数: {len(cfg.get('tasks', []))} 个 (启用: {sum(1 for t in cfg.get('tasks', []) if t.get('enabled', True) and not t.get('archived', False))} 个)", flush=True)
    print("=" * 68, flush=True)

    bg_procs: dict[str, subprocess.Popen] = {}
    while True:
        try:
            # 清理已结束的异步调度子进程句柄
            for finished_tid in [tid for tid, p in bg_procs.items() if p.poll() is not None]:
                bg_procs.pop(finished_tid, None)

            live_dir = resolve_live_factory_dir()
            live_yaml = live_dir / "projects.yaml"
            cfg = load_scheduler_config(live_yaml if live_yaml.is_file() else PROJECTS_YAML, factory_dir=live_dir)
            state = load_daily_state()
            now_hm = utc_hm()

            cur_active_list = list_active_task_locks(SHARED_DIR)
            cur_active_ids = {str(x.get("task_id", "")).strip() for x in cur_active_list} | set(bg_procs.keys())

            # 检测是否出现逾期超宽限期仍未启动的漏跑项目（如主机曾休眠、锁异常等），每日每项仅告警 1 次
            for ov_item in find_overdue_tasks(cfg, state, cur_active_ids):
                send_webhook_alert_once(
                    cfg,
                    state,
                    f"overdue:{ov_item['id']}",
                    f"⚠️ [Auto-Factory 逾期未启动提醒] 项目 `{ov_item['id']}` ({ov_item['name']}) "
                    f"原定 {ov_item['utc_time']} UTC 执行，已逾期 {ov_item['overdue_minutes']} 分钟尚未启动，正在尝试补拉或请检查主机状态。",
                )

            for t in cfg.get("tasks", []):
                tid = str(t.get("id", "")).strip()
                if not tid or not task_due(t, state, now_hm):
                    continue
                active_list = list_active_task_locks(SHARED_DIR)
                active_ids = {str(x.get("task_id", "")).strip() for x in active_list} | set(bg_procs.keys())
                if tid in active_ids:
                    continue
                if len(active_ids) >= MAX_CONCURRENT_TASKS:
                    continue
                # 以独立子进程从最新激活的 current 版本拉起，实现免停机热发版后新任务立即跑新版代码
                live_sched = live_dir / "scheduler.py"
                sched_script = str(live_sched) if live_sched.is_file() else str(Path(__file__).resolve())
                live_venv_py = live_dir / ".scheduler-venv" / "bin" / "python"
                py_exec = str(live_venv_py) if (os.name != "nt" and live_venv_py.is_file()) else sys.executable

                env = build_child_scheduler_env(live_dir)
                proc = subprocess.Popen(
                    [py_exec, sched_script, "--run-now", tid],
                    cwd=str(live_dir),
                    env=env,
                )
                bg_procs[tid] = proc
                print(
                    f"🚀 [{utc_now().strftime('%Y-%m-%d %H:%M:%S UTC')}] 定时并发拉起 `{tid}` "
                    f"(PID {proc.pid}，版本 {env['AUTO_FACTORY_RELEASE_ID']}，当前并发 {len(active_ids) + 1}/{MAX_CONCURRENT_TASKS})",
                    flush=True,
                )

            generate_daily_markdown_report(cfg, state)
        except KeyboardInterrupt:
            print("\n⏹️ 调度器已停止。", flush=True)
            break
        except Exception as e:
            print(f"[调度器异常] {e}", flush=True)

        time.sleep(20.0)


if __name__ == "__main__":
    main()
