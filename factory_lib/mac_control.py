# -*- coding: utf-8 -*-
"""
Windows 主控台对 Mac 的统一安全 SSH 控制接口 (mac_control.py)
============================================================
提供以下可测试的高阶远程操作（全部基于参数列表 SSH，绝不拼接 shell 注入）：
1. fetch_mac_overview: 一次 SSH 拉取 Mac 架构、版本、守护状态、分项目日志、统计日报与磁盘健康；
2. fetch_mac_log_tail: 严格校验安全路径后读取并过滤 `shared/logs/`（含 `projects/<id>/`）末尾指定行数；
3. stop_active_mac_task: 读取 `active_task.json` 并沿进程树终止当前运行任务（绝不误杀守护进程）。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from factory_lib.daily_metrics import SAFE_DATE_RE, filter_log_content, validate_log_rel_path
from factory_lib.mac_connection import MacConnection, ssh_base_args

SAFE_LOG_NAME_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+\.(?:log|md)$")

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def default_text_runner(cmd: list[str], *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    """默认子进程执行器（参数数组执行，UTF-8 解码，Windows 无控制台时不弹黑窗）。"""
    extra: dict[str, Any] = {}
    if os.name == "nt":
        extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **extra,
    )


def validate_log_filename(name: str) -> str:
    """严格校验根目录日志文件名，禁止斜杠与路径穿越。"""
    cleaned = str(name or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError(f"非法日志文件名: {name!r}")
    if not SAFE_LOG_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"非法日志文件名（仅允许 .log / .md）: {name!r}")
    return cleaned


def _remote_py_cmd(root_dir: str, py_script: str, *extra_args: str) -> str:
    """生成先展开 ~ 根目录再探测可用 python3 并执行内联脚本的远程命令。"""
    args_str = " ".join(shlex.quote(a) for a in extra_args)
    suffix = f" {args_str}" if args_str else ""
    return (
        f"ROOT={shlex.quote(root_dir)}; "
        'case "$ROOT" in "~") ROOT="$HOME" ;; "~/"*) ROOT="$HOME/${ROOT#??}" ;; esac; '
        'PY_BIN="/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"; '
        '[ -x "$PY_BIN" ] || PY_BIN="/opt/homebrew/bin/python3"; '
        '[ -x "$PY_BIN" ] || PY_BIN="/usr/local/bin/python3"; '
        '[ -x "$PY_BIN" ] || PY_BIN="$(command -v python3 2>/dev/null || true)"; '
        f'"$PY_BIN" -c {shlex.quote(py_script)} "$ROOT"{suffix}'
    )


def fetch_mac_overview(
    conn: MacConnection,
    *,
    report_date: Optional[str] = None,
    timeout: int = 15,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """通过一次 SSH 获取 Mac 全量运行概览、分项目日志清单、每日统计日报与健康状态。"""
    clean_date = str(report_date or "").strip()
    if clean_date and not SAFE_DATE_RE.fullmatch(clean_date):
        raise ValueError(f"非法日期格式: {report_date!r}，必须为 YYYY-MM-DD")

    py_script = "\n".join([
        "import json, os, platform, re, shutil, subprocess, sys",
        "from datetime import datetime, timezone",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "req_date = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None",
        "for mod_root in (root / 'current', root / 'bin'):",
        "    if (mod_root / 'mac_monitor.py').is_file() and (mod_root / 'factory_lib' / 'daily_metrics.py').is_file():",
        "        sys.path.insert(0, str(mod_root))",
        "        try:",
        "            from mac_monitor import collect_local_overview",
        "            ov = collect_local_overview(root, report_date=req_date)",
        "            cur_yaml = root / 'current' / 'projects.yaml'",
        "            ov['remote_yaml'] = cur_yaml.read_text(encoding='utf-8') if cur_yaml.is_file() else None",
        "            if 'active_tasks' not in ov:",
        "                sh_d = (root / 'shared') if (root / 'current').exists() else (root / 'logs')",
        "                sc_d = sh_d / 'scheduler'",
        "                c_list = list(sorted((sc_d / 'active_tasks').glob('*.json'))) if (sc_d / 'active_tasks').is_dir() else []",
        "                if (sc_d / 'active_task.json').is_file(): c_list.append(sc_d / 'active_task.json')",
        "                a_map = {}",
        "                for fp in c_list:",
        "                    try:",
        "                        dd = json.loads(fp.read_text(encoding='utf-8'))",
        "                        pp = int(dd.get('pid', 0))",
        "                        if pp > 0:",
        "                            try: os.kill(pp, 0)",
        "                            except PermissionError: pass",
        "                            except OSError: continue",
        "                            kk = str(dd.get('task_id') or '').strip() or f'pid:{pp}'",
        "                            if kk not in a_map: a_map[kk] = dd",
        "                    except Exception: continue",
        "                ov['active_tasks'] = list(a_map.values())",
        "                if not ov.get('active_task') and ov['active_tasks']: ov['active_task'] = ov['active_tasks'][0]",
        "                ov['max_concurrent_tasks'] = 5",
        "            print(json.dumps(ov, ensure_ascii=False))",
        "            raise SystemExit(0)",
        "        except SystemExit:",
        "            raise",
        "        except Exception:",
        "            pass",
        "safe_re = re.compile(r'^[A-Za-z0-9._\\-\\u4e00-\\u9fff]+\\.(?:log|md)$')",
        "def run_out(cmd):",
        "    try:",
        "        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)",
        "        return (r.stdout or '').strip()",
        "    except Exception:",
        "        return ''",
        "macos_ver = run_out(['sw_vers', '-productVersion']) or 'unknown'",
        "launch_raw = run_out(['launchctl', 'list'])",
        "def find_launch(label):",
        "    for line in launch_raw.splitlines():",
        "        if line.strip().endswith(label):",
        "            return line.strip()",
        "    return 'not-loaded'",
        "cur_link = root / 'current'",
        "prev_link = root / 'previous'",
        "cur_rel = os.readlink(cur_link) if cur_link.is_symlink() else None",
        "prev_rel = os.readlink(prev_link) if prev_link.is_symlink() else None",
        "rel_dir = root / 'releases'",
        "releases = sorted(p.name for p in rel_dir.iterdir() if p.is_dir()) if rel_dir.is_dir() else []",
        "shared = root / 'shared' if cur_link.exists() else root / 'logs'",
        "sched_d = shared / 'scheduler'",
        "c_locks = list(sorted((sched_d / 'active_tasks').glob('*.json'))) if (sched_d / 'active_tasks').is_dir() else []",
        "if (sched_d / 'active_task.json').is_file():",
        "    c_locks.append(sched_d / 'active_task.json')",
        "active_map = {}",
        "for fp in c_locks:",
        "    try:",
        "        data = json.loads(fp.read_text(encoding='utf-8'))",
        "        pid = int(data.get('pid', 0))",
        "        if pid > 0:",
        "            try:",
        "                os.kill(pid, 0)",
        "            except PermissionError:",
        "                pass",
        "            except OSError:",
        "                continue",
        "            kk = str(data.get('task_id') or '').strip() or f'pid:{pid}'",
        "            if kk not in active_map:",
        "                active_map[kk] = data",
        "    except Exception:",
        "        continue",
        "active_tasks = list(active_map.values())",
        "active_task = active_tasks[0] if active_tasks else None",
        "utc_today = datetime.now(timezone.utc).strftime('%Y-%m-%d')",
        "state_file = shared / 'scheduler' / 'scheduler_daily_state.json'",
        "daily_state = {'utc_date': utc_today, 'runs': {}, 'report_sent': False}",
        "if state_file.is_file():",
        "    try:",
        "        st = json.loads(state_file.read_text(encoding='utf-8'))",
        "        if isinstance(st, dict) and st.get('utc_date') == utc_today:",
        "            daily_state = st",
        "    except Exception:",
        "        pass",
        "cur_yaml = cur_link / 'projects.yaml'",
        "remote_yaml = cur_yaml.read_text(encoding='utf-8') if cur_yaml.is_file() else None",
        "logs_dir = shared / 'logs'",
        "log_files = []",
        "if logs_dir.is_dir():",
        "    cands = [p for p in logs_dir.iterdir() if p.is_file() and safe_re.fullmatch(p.name)]",
        "    cands.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)",
        "    log_files = [p.name for p in cands[:25]]",
        "usage = shutil.disk_usage(root)",
        "print(json.dumps({",
        "    'online': True,",
        "    'architecture': platform.machine(),",
        "    'macos': macos_ver,",
        "    'root_dir': str(root),",
        "    'utc_now': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),",
        "    'current_release': cur_rel,",
        "    'previous_release': prev_rel,",
        "    'releases': releases,",
        "    'launchd_scheduler': find_launch('com.autofactory.scheduler'),",
        "    'launchd_monitor': find_launch('com.autofactory.monitor'),",
        "    'active_task': active_task,",
        "    'active_tasks': active_tasks,",
        "    'max_concurrent_tasks': 5,",
        "    'daily_state': daily_state,",
        "    'remote_yaml': remote_yaml,",
        "    'log_files': log_files,",
        "    'system_health': {'disk_free_gb': round(usage.free/(1024**3), 1), 'disk_total_gb': round(usage.total/(1024**3), 1), 'disk_used_pct': round(usage.used/usage.total*100, 1) if usage.total else 0.0, 'daemon_err_bytes': (logs_dir/'mac_daemon.err.log').stat().st_size if (logs_dir/'mac_daemon.err.log').is_file() else 0, 'monitor_err_bytes': (logs_dir/'mac_monitor.err.log').stat().st_size if (logs_dir/'mac_monitor.err.log').is_file() else 0},",
        "}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script, clean_date)]
    try:
        res = runner(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"online": False, "error": f"连接 Mac ({conn.host}) 超时"}
    except Exception as exc:
        return {"online": False, "error": f"连接 Mac 异常: {exc}"}

    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        return {"online": False, "error": err[:300]}
    try:
        data = json.loads((res.stdout or "").strip() or "{}")
    except json.JSONDecodeError as exc:
        return {"online": False, "error": f"解析 Mac 状态返回失败: {exc}"}
    return data


def fetch_mac_log_tail(
    conn: MacConnection,
    log_path: str,
    *,
    lines: int = 120,
    level: str = "all",
    query: str = "",
    since_offset: int = 0,
    timeout: int = 15,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """安全读取 Mac `shared/logs/`（含 `projects/<id>/`）末尾指定行数，支持增量字节流(`since_offset`)及报错/关键字过滤。"""
    rel_clean = validate_log_rel_path(log_path)
    line_limit = max(1, min(int(lines), 500))
    raw_lv = str(level or "all").strip().lower()
    level_clean = raw_lv if raw_lv in ("all", "error", "errors", "warn", "warning", "auth") else "all"
    query_clean = str(query or "").strip()
    try:
        offset_clean = max(0, int(since_offset or 0))
    except (TypeError, ValueError):
        offset_clean = 0
    inc_flag = "1" if (offset_clean > 0 and level_clean == "all" and not query_clean) else "0"

    py_script = "\n".join([
        "import json, sys",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "rel_path = sys.argv[2]",
        "limit = max(1, min(int(sys.argv[3]), 500))",
        "offset_clean = max(0, int(sys.argv[4])) if len(sys.argv) > 4 else 0",
        "inc_flag = int(sys.argv[5]) if len(sys.argv) > 5 else 0",
        "logs_dir = ((root / 'shared' / 'logs') if (root / 'current').exists() else (root / 'logs')).resolve()",
        "target = (logs_dir / rel_path).resolve()",
        "try:",
        "    target.relative_to(logs_dir)",
        "except ValueError:",
        "    raise SystemExit(2)",
        "if not target.is_file():",
        "    print(json.dumps({'ok': True, 'file': Path(rel_path).name, 'rel_path': rel_path, 'exists': False, 'size_bytes': 0, 'next_offset': 0, 'unchanged': False, 'append': False, 'lines': limit, 'content': ''}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "size = target.stat().st_size",
        "if inc_flag == 1:",
        "    if size == offset_clean:",
        "        print(json.dumps({'ok': True, 'file': Path(rel_path).name, 'rel_path': rel_path, 'exists': True, 'size_bytes': size, 'next_offset': size, 'unchanged': True, 'append': False, 'lines': limit, 'content': ''}, ensure_ascii=False))",
        "        raise SystemExit(0)",
        "    if offset_clean < size <= offset_clean + 262144:",
        "        with open(target, 'rb') as f:",
        "            f.seek(offset_clean)",
        "            raw = f.read(size - offset_clean)",
        "        text = raw.decode('utf-8', errors='replace')",
        "        print(json.dumps({'ok': True, 'file': Path(rel_path).name, 'rel_path': rel_path, 'exists': True, 'size_bytes': size, 'next_offset': size, 'unchanged': False, 'append': True, 'lines': limit, 'content': text}, ensure_ascii=False))",
        "        raise SystemExit(0)",
        "max_bytes = 512 * 1024",
        "with open(target, 'rb') as f:",
        "    if size > max_bytes:",
        "        f.seek(size - max_bytes)",
        "    raw = f.read()",
        "text = raw.decode('utf-8', errors='replace')",
        "print(json.dumps({'ok': True, 'file': Path(rel_path).name, 'rel_path': rel_path, 'exists': True, 'size_bytes': size, 'next_offset': size, 'unchanged': False, 'append': False, 'lines': limit, 'content': text}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [
        _remote_py_cmd(conn.root_dir, py_script, rel_clean, str(line_limit), str(offset_clean), inc_flag)
    ]
    res = runner(cmd, timeout=timeout)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        raise RuntimeError(f"读取 Mac 日志失败: {err[:300]}")
    payload = json.loads((res.stdout or "").strip() or "{}")
    payload.setdefault("rel_path", rel_clean)
    if payload.get("unchanged"):
        payload["content"] = ""
        payload["level"] = level_clean
        payload["query"] = query_clean
        payload.setdefault("next_offset", int(payload.get("size_bytes") or 0))
        payload["append"] = False
        return payload

    raw_content = str(payload.get("content") or "")
    if payload.get("append"):
        payload["append"] = True
        payload["unchanged"] = False
        payload["next_offset"] = int(
            payload["next_offset"] if payload.get("next_offset") is not None else (payload.get("size_bytes") or 0)
        )
        payload["content"] = "\n".join(raw_content.splitlines()[-line_limit:])
        payload["level"] = level_clean
        payload["query"] = query_clean
        return payload

    payload["content"] = filter_log_content(raw_content, level=level_clean, query=query_clean, limit=line_limit)
    payload["level"] = level_clean
    payload["query"] = query_clean
    payload.setdefault("next_offset", int(payload.get("size_bytes") or 0))
    payload.setdefault("unchanged", False)
    payload.setdefault("append", False)
    return payload


def stop_active_mac_task(
    conn: MacConnection,
    *,
    task_id: str = "",
    timeout: int = 20,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """
    安全终止 Mac 上正在运行的任务整棵子进程树并释放对应活跃锁：
    - 指定 `task_id` 时：仅精准终止该项目，不影响其他正在并行运行的项目；
    - 未指定 `task_id` 时：终止当前全部正在运行的任务。
    绝不终止 `com.autofactory.scheduler` 与 `com.autofactory.monitor` 常驻守护进程。
    """
    target_tid = str(task_id or "").strip()
    py_script = "\n".join([
        "import json, os, signal, subprocess, sys, time",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "target_tid = (sys.argv[2] if len(sys.argv) > 2 else '').strip()",
        "shared = (root / 'shared') if (root / 'current').exists() else (root / 'logs')",
        "sched = shared / 'scheduler'",
        "tasks_dir = sched / 'active_tasks'",
        "legacy_lock = sched / 'active_task.json'",
        "def is_alive(p):",
        "    if p <= 0: return False",
        "    try:",
        "        os.kill(p, 0)",
        "        return True",
        "    except PermissionError:",
        "        return True",
        "    except OSError:",
        "        return False",
        "entries = []",
        "cands = list(sorted(tasks_dir.glob('*.json'))) if tasks_dir.is_dir() else []",
        "if legacy_lock.is_file():",
        "    cands.append(legacy_lock)",
        "for fp in cands:",
        "    try:",
        "        data = json.loads(fp.read_text(encoding='utf-8'))",
        "        rpid = int(data.get('pid', 0))",
        "        tid = str(data.get('task_id', '')).strip()",
        "    except Exception:",
        "        fp.unlink(missing_ok=True)",
        "        continue",
        "    if target_tid and tid != target_tid:",
        "        continue",
        "    entries.append((fp, tid, rpid))",
        "if not entries:",
        "    msg = f'项目 `{target_tid}` 当前未在运行。' if target_tid else '当前没有正在运行的任务。'",
        "    print(json.dumps({'ok': True, 'stopped': False, 'message': msg, 'killed_pids': [], 'stopped_tasks': []}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "protected = {os.getpid()}",
        "try:",
        "    lr = subprocess.run(['launchctl', 'list'], capture_output=True, text=True, timeout=3)",
        "    for line in (lr.stdout or '').splitlines():",
        "        parts = line.split()",
        "        if len(parts) >= 3 and parts[2] in ('com.autofactory.scheduler', 'com.autofactory.monitor'):",
        "            if parts[0].isdigit():",
        "                protected.add(int(parts[0]))",
        "except Exception:",
        "    pass",
        "children_map = {}",
        "try:",
        "    pr = subprocess.run(['ps', '-Ao', 'pid=,ppid='], capture_output=True, text=True, timeout=3)",
        "    for line in (pr.stdout or '').splitlines():",
        "        cols = line.split()",
        "        if len(cols) == 2 and cols[0].isdigit() and cols[1].isdigit():",
        "            children_map.setdefault(int(cols[1]), []).append(int(cols[0]))",
        "except Exception:",
        "    pass",
        "all_tree = []",
        "seen = set()",
        "stopped_tasks = []",
        "for fp, tid, rpid in entries:",
        "    if not is_alive(rpid):",
        "        fp.unlink(missing_ok=True)",
        "        continue",
        "    if tid and tid not in stopped_tasks:",
        "        stopped_tasks.append(tid)",
        "    stack = [rpid]",
        "    while stack:",
        "        cur = stack.pop()",
        "        if cur in seen or cur in protected:",
        "            continue",
        "        seen.add(cur)",
        "        all_tree.append(cur)",
        "        for ch in children_map.get(cur, []):",
        "            stack.append(ch)",
        "if not all_tree:",
        "    msg = f'任务 `{target_tid}` 已提前结束，已清理残留锁。' if target_tid else '运行中任务已提前结束，已清理残留锁。'",
        "    print(json.dumps({'ok': True, 'stopped': False, 'message': msg, 'killed_pids': [], 'stopped_tasks': []}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "killed = []",
        "for p in reversed(all_tree):",
        "    try:",
        "        os.kill(p, signal.SIGTERM)",
        "        killed.append(p)",
        "    except OSError:",
        "        pass",
        "deadline = time.time() + 2.5",
        "while time.time() < deadline:",
        "    if not any(is_alive(p) for p in all_tree):",
        "        break",
        "    time.sleep(0.2)",
        "for p in reversed(all_tree):",
        "    if is_alive(p):",
        "        try:",
        "            os.kill(p, signal.SIGKILL)",
        "        except OSError:",
        "            pass",
        "for fp, tid, rpid in entries:",
        "    fp.unlink(missing_ok=True)",
        "# 若还有其他正在并行运行的任务，刷新旧版兼容锁 active_task.json 指向其中一个",
        "remaining = []",
        "if tasks_dir.is_dir():",
        "    for fp in sorted(tasks_dir.glob('*.json')):",
        "        try:",
        "            dd = json.loads(fp.read_text(encoding='utf-8'))",
        "            if is_alive(int(dd.get('pid', 0))):",
        "                remaining.append(dd)",
        "        except Exception:",
        "            continue",
        "if remaining:",
        "    tmp_l = sched / f'.active_task.{os.getpid()}.tmp'",
        "    tmp_l.write_text(json.dumps(remaining[0], ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')",
        "    os.replace(tmp_l, legacy_lock)",
        "else:",
        "    legacy_lock.unlink(missing_ok=True)",
        "label = ', '.join(stopped_tasks) or target_tid or '全部任务'",
        "print(json.dumps({",
        "    'ok': True,",
        "    'stopped': True,",
        "    'task_id': stopped_tasks[0] if stopped_tasks else target_tid,",
        "    'stopped_tasks': stopped_tasks,",
        "    'killed_pids': killed,",
        "    'message': f'已安全停止退出 `{label}` (终止进程 {killed}) 并释放运行锁。',",
        "}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script, target_tid)]
    res = runner(cmd, timeout=timeout)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        raise RuntimeError(f"停止 Mac 任务失败: {err[:300]}")
    return json.loads((res.stdout or "").strip() or "{}")


def sync_projects_yaml_to_mac(
    conn: MacConnection,
    yaml_text: str,
    *,
    timeout: int = 12,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """
    轻量级秒级热同步：仅将本地验证通过的 projects.yaml 原子覆盖写入 Mac 的 current/projects.yaml，
    绝不重启守护进程、绝不中断正在运行的任务（Mac scheduler.py 每 20 秒会自动热加载）。
    """
    import base64

    b64_payload = base64.b64encode(yaml_text.replace("\r\n", "\n").encode("utf-8")).decode("ascii")
    py_script = "\n".join([
        "import base64, json, os, sys",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "raw = base64.b64decode(sys.argv[2].encode('ascii')).decode('utf-8')",
        "target_dir = (root / 'current').resolve() if (root / 'current').exists() else root.resolve()",
        "if not target_dir.is_dir():",
        "    print(json.dumps({'ok': False, 'synced': False, 'message': 'Mac 尚未初始化发布目录'}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "target = target_dir / 'projects.yaml'",
        "tmp = target_dir / f'.projects.yaml.{os.getpid()}.tmp'",
        "tmp.write_text(raw, encoding='utf-8')",
        "os.replace(tmp, target)",
        "print(json.dumps({'ok': True, 'synced': True, 'target': str(target), 'message': '已自动热同步排期配置到 Mac (20秒内生效，不打断运行中任务)'}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script, b64_payload)]
    try:
        res = runner(cmd, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "synced": False, "message": f"热同步连接异常: {exc}"}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        return {"ok": False, "synced": False, "message": f"热同步失败: {err[:200]}"}
    try:
        return json.loads((res.stdout or "").strip() or "{}")
    except Exception as exc:
        return {"ok": False, "synced": False, "message": f"解析热同步响应失败: {exc}"}


VALID_PROXY_MODES = ("local_pool", "dynamic", "direct")
_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def sync_project_proxy_mode_to_mac(
    conn: MacConnection,
    project_id: str,
    proxy_mode: str,
    *,
    timeout: int = 12,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """
    秒级热同步单个项目的代理模式 (`mode`) 到 Mac `shared/projects/<id>/config/proxy.json`：
    - 仅传递 `project_id` 与白名单 `proxy_mode` (`local_pool` / `dynamic` / `direct`)，零账密传输；
    - 仅原子修改 JSON 顶层 `"mode"` 字段，完整保留 Mac 端已有的 `dynamic` 账密与 `local_pool` 全部配置；
    - 不重启调度器、不中断运行中任务，下次启动该项目立即生效。
    """
    pid = str(project_id or "").strip()
    mode = str(proxy_mode or "").strip().lower()
    if not pid or not _SAFE_PROJECT_ID_RE.fullmatch(pid) or pid in (".", ".."):
        raise ValueError(f"非法的项目 ID: {project_id!r}")
    if mode not in VALID_PROXY_MODES:
        raise ValueError(f"不支持的代理模式: {proxy_mode!r}（仅支持 {', '.join(VALID_PROXY_MODES)}）")

    py_script = "\n".join([
        "import json, os, sys",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "pid = sys.argv[2]",
        "mode = sys.argv[3]",
        "shared = (root / 'shared' / 'projects' / pid) if (root / 'shared').is_dir() else (root / 'projects' / pid)",
        "cfg_dir = shared / 'config'",
        "cands = [cfg_dir / 'proxy.json', shared / '代理.json', shared / 'proxy.json']",
        "target = next((p for p in cands if p.is_file()), None)",
        "if target is None:",
        "    cfg_dir.mkdir(parents=True, exist_ok=True)",
        "    target = cfg_dir / 'proxy.json'",
        "    data = {",
        "        'mode': mode,",
        "        'daily_timezone': 'UTC',",
        "        'rotate_tries': 5,",
        "        'breaker_threshold': 5,",
        "        'local_pool': {",
        "            'host': '127.0.0.1',",
        "            'ports': '7000-7195',",
        "            'assignment': 'account',",
        "            'check_ports': True,",
        "            'connect_timeout': 0.5,",
        "            'probe_egress': True,",
        "            'probe_url': 'http://www.gstatic.com/generate_204',",
        "            'probe_timeout': 5.0,",
        "            'probe_concurrency': 32,",
        "            'rotate_on_429': True,",
        "            'rotate_on_connect_error': True,",
        "            'node_cooldown_seconds': 120,",
        "        },",
        "    }",
        "else:",
        "    try:",
        "        data = json.loads(target.read_text(encoding='utf-8-sig'))",
        "        if not isinstance(data, dict):",
        "            data = {}",
        "    except Exception:",
        "        data = {}",
        "    data['mode'] = mode",
        "tmp = target.parent / f'.{target.name}.{os.getpid()}.tmp'",
        "tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\\n', encoding='utf-8')",
        "os.replace(tmp, target)",
        "print(json.dumps({'ok': True, 'synced': True, 'mode': mode, 'target': str(target), 'message': f'已热同步 Mac 代理模式为 {mode}'}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script, pid, mode)]
    try:
        res = runner(cmd, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "synced": False, "mode": mode, "message": f"代理热同步连接异常: {exc}"}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        return {"ok": False, "synced": False, "mode": mode, "message": f"代理热同步失败: {err[:200]}"}
    try:
        return json.loads((res.stdout or "").strip() or "{}")
    except Exception as exc:
        return {"ok": False, "synced": False, "mode": mode, "message": f"解析代理热同步响应失败: {exc}"}


def fetch_mac_code_fingerprints(
    conn: MacConnection,
    *,
    timeout: int = 20,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """
    通过单次 SSH 扫描 Mac `current/` 下的纯源码文件（严格跳过一切软链与敏感/运行态目录），
    返回 `{ok, release_id, files: {rel_posix: sha256}}`，用于与 Windows 本地做逐项目精准代码差异对比。
    """
    from factory_lib.release_builder import (
        CONTROL_FILES,
        EXCLUDE_DIR_NAMES,
        EXCLUDE_SECRET_FILES,
        EXCLUDE_SUFFIXES,
        STAGE_DIRS,
    )

    spec_json = json.dumps(
        {
            "control_files": list(CONTROL_FILES),
            "stage_dirs": list(STAGE_DIRS),
            "exclude_dirs": sorted(EXCLUDE_DIR_NAMES),
            "exclude_secrets": sorted(EXCLUDE_SECRET_FILES),
            "exclude_suffixes": list(EXCLUDE_SUFFIXES),
        },
        ensure_ascii=False,
    )
    py_script = "\n".join([
        "import hashlib, json, os, sys",
        "from pathlib import Path, PurePosixPath",
        "root = Path(sys.argv[1]).expanduser()",
        "spec = json.loads(sys.argv[2])",
        "cur = root / 'current'",
        "if not cur.exists():",
        "    print(json.dumps({'ok': False, 'release_id': None, 'files': None, 'error': 'Mac 尚未激活任何发布版本'}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "cur_rel = os.readlink(cur) if cur.is_symlink() else cur.name",
        "cur_real = cur.resolve()",
        "ex_dirs = set(spec['exclude_dirs'])",
        "ex_dirs_lower = {x.lower() for x in ex_dirs}",
        "ex_secrets = set(spec['exclude_secrets'])",
        "ex_sufs = tuple(spec['exclude_suffixes'])",
        "def is_excluded(rel_posix):",
        "    parts = PurePosixPath(rel_posix).parts",
        "    if any(p in ex_dirs or p.lower() in ex_dirs_lower for p in parts[:-1]): return True",
        "    nl = parts[-1].lower()",
        "    if nl in ex_secrets: return True",
        "    if any(nl.endswith(s) for s in ex_sufs): return True",
        "    if '.bak-' in nl or nl.startswith('~$'): return True",
        "    if nl.endswith('.csv') and not any(k in nl for k in ('.示例.csv', '.example.csv', '_template.csv', '答案库.csv')): return True",
        "    low_parents = [p.lower() for p in parts[:-1]]",
        "    if 'config' in low_parents and not any(k in nl for k in ('example', '示例', '_template')): return True",
        "    if 'data' in low_parents and ('example' not in nl and '示例' not in nl): return True",
        "    return False",
        "def sha256_of(fp):",
        "    h = hashlib.sha256()",
        "    with open(fp, 'rb') as f:",
        "        while True:",
        "            b = f.read(65536)",
        "            if not b: break",
        "            h.update(b)",
        "    return h.hexdigest()",
        "out = {}",
        "for fname in spec['control_files']:",
        "    p = cur_real / fname",
        "    if p.is_file() and not p.is_symlink():",
        "        out[fname] = sha256_of(p)",
        "for dname in spec['stage_dirs']:",
        "    bdir = cur_real / dname",
        "    if not bdir.is_dir() or bdir.is_symlink(): continue",
        "    for cur_r, dirs, files in os.walk(bdir, followlinks=False):",
        "        cp = Path(cur_r)",
        "        dirs[:] = [d for d in sorted(dirs) if d not in ex_dirs and d.lower() not in ex_dirs_lower and not (cp / d).is_symlink()]",
        "        for fn in sorted(files):",
        "            fp = cp / fn",
        "            if fp.is_symlink() or not fp.is_file(): continue",
        "            rel = fp.relative_to(cur_real).as_posix()",
        "            if is_excluded(rel): continue",
        "            out[rel] = sha256_of(fp)",
        "print(json.dumps({'ok': True, 'release_id': cur_rel, 'files': out}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script, spec_json)]
    try:
        res = runner(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "release_id": None, "files": None, "error": f"读取 Mac 代码指纹超时 ({conn.host})"}
    except Exception as exc:
        return {"ok": False, "release_id": None, "files": None, "error": f"读取 Mac 代码指纹异常: {exc}"}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        return {"ok": False, "release_id": None, "files": None, "error": err[:300]}
    try:
        return json.loads((res.stdout or "").strip() or "{}")
    except Exception as exc:
        return {"ok": False, "release_id": None, "files": None, "error": f"解析 Mac 代码指纹失败: {exc}"}


def _classify_network_gas_type(network: str) -> str:
    """按网络名区分主网真 Gas / 测试网 / 链下免 Gas，与 Mac 计费账本保持一致。"""
    up = str(network or "").strip().upper()
    if not up or up == "OFFCHAIN":
        return "offchain"
    for kw in ("TESTNET", "SEPOLIA", "HOLESKY", "AMOY", "FUJI", "DEVNET", "GOERLI", "MUMBAI"):
        if kw in up:
            return "testnet"
    return "mainnet"


def _fmt_decimal_trim(val: Decimal) -> str:
    txt = format(val, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def _to_dec(raw: Any) -> Decimal:
    try:
        d = Decimal(str(raw if raw is not None else "0").strip() or "0")
        return d if d.is_finite() else Decimal("0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def summarize_billing_gas_sqlite(db_path: Path) -> dict[str, Any]:
    """只读聚合 Mac 权威计费 SQLite（hub.db）中各项目的累计花费 Gas（严格同口径、零写操作）。"""
    empty_totals = {
        "gas_by_asset": {},
        "unpriced_gas_by_asset": {},
        "testnet_gas_by_asset": {},
        "gas_usd": 0.0,
        "gas_cny": 0.0,
        "unpriced_count": 0,
    }
    p = Path(db_path).expanduser()
    if not p.is_file():
        return {"ok": True, "available": False, "projects": {}, "totals": empty_totals}

    conn = sqlite3.connect(str(p), timeout=5)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('billing_projects','billing_entries')"
            ).fetchall()
        }
        if not {"billing_projects", "billing_entries"}.issubset(tables):
            return {"ok": True, "available": False, "projects": {}, "totals": empty_totals}

        zero = Decimal("0")
        pid_to_key: dict[int, str] = {}
        proj_acc: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            "SELECT id, source_key, network, gas_symbol FROM billing_projects WHERE source_kind = 'af'"
        ).fetchall():
            sk = str(r["source_key"] or "").strip()
            if not sk:
                continue
            pid_to_key[int(r["id"])] = sk
            net = str(r["network"] or "").strip()
            proj_acc[sk] = {
                "network": net,
                "gas_symbol": str(r["gas_symbol"] or "").strip(),
                "gas_type": _classify_network_gas_type(net),
                "gas_by_asset": {},
                "unpriced_gas_by_asset": {},
                "testnet_gas_by_asset": {},
                "gas_usd": zero,
                "gas_cny": zero,
                "unpriced_count": 0,
                "testnet_count": 0,
                "entry_count": 0,
            }

        tot_gas_asset: dict[str, Decimal] = {}
        tot_unp_asset: dict[str, Decimal] = {}
        tot_test_asset: dict[str, Decimal] = {}
        tot_usd = zero
        tot_cny = zero
        tot_unp_cnt = 0

        for e in conn.execute(
            "SELECT project_id, status, asset_key, amount_raw, amount_usd, amount_cny, is_reversed, reverses_id "
            "FROM billing_entries WHERE kind = 'gas'"
        ).fetchall():
            sk = pid_to_key.get(int(e["project_id"]))
            if not sk or sk not in proj_acc:
                continue
            st = proj_acc[sk]
            st["entry_count"] += 1
            status = str(e["status"] or "").strip().lower()
            sym = str(e["asset_key"] or st["gas_symbol"] or "").strip().upper()
            raw_qty = _to_dec(e["amount_raw"])
            usd = _to_dec(e["amount_usd"])
            cny = _to_dec(e["amount_cny"])
            is_active_row = int(e["is_reversed"] or 0) == 0 and e["reverses_id"] is None

            if status == "confirmed":
                st["gas_usd"] += usd
                st["gas_cny"] += cny
                tot_usd += usd
                tot_cny += cny
                if sym:
                    st["gas_by_asset"][sym] = st["gas_by_asset"].get(sym, zero) + raw_qty
                    tot_gas_asset[sym] = tot_gas_asset.get(sym, zero) + raw_qty
            elif status == "unpriced":
                if sym:
                    st["unpriced_gas_by_asset"][sym] = st["unpriced_gas_by_asset"].get(sym, zero) + raw_qty
                    tot_unp_asset[sym] = tot_unp_asset.get(sym, zero) + raw_qty
                if is_active_row:
                    st["unpriced_count"] += 1
                    tot_unp_cnt += 1
            elif status == "testnet":
                if sym:
                    st["testnet_gas_by_asset"][sym] = st["testnet_gas_by_asset"].get(sym, zero) + raw_qty
                    tot_test_asset[sym] = tot_test_asset.get(sym, zero) + raw_qty
                if is_active_row:
                    st["testnet_count"] += 1

        def _fmt_map(m: dict[str, Decimal]) -> dict[str, str]:
            return {k: _fmt_decimal_trim(v) for k, v in sorted(m.items()) if v > zero}

        projects_out: dict[str, dict[str, Any]] = {}
        for sk, st in proj_acc.items():
            projects_out[sk] = {
                "network": st["network"],
                "gas_symbol": st["gas_symbol"],
                "gas_type": st["gas_type"],
                "gas_by_asset": _fmt_map(st["gas_by_asset"]),
                "unpriced_gas_by_asset": _fmt_map(st["unpriced_gas_by_asset"]),
                "testnet_gas_by_asset": _fmt_map(st["testnet_gas_by_asset"]),
                "gas_usd": round(float(st["gas_usd"]), 4),
                "gas_cny": round(float(st["gas_cny"]), 4),
                "unpriced_count": st["unpriced_count"],
                "testnet_count": st["testnet_count"],
                "entry_count": st["entry_count"],
            }

        return {
            "ok": True,
            "available": True,
            "projects": projects_out,
            "totals": {
                "gas_by_asset": _fmt_map(tot_gas_asset),
                "unpriced_gas_by_asset": _fmt_map(tot_unp_asset),
                "testnet_gas_by_asset": _fmt_map(tot_test_asset),
                "gas_usd": round(float(tot_usd), 4),
                "gas_cny": round(float(tot_cny), 4),
                "unpriced_count": tot_unp_cnt,
            },
        }
    finally:
        conn.close()


def fetch_mac_gas_summary(
    conn: MacConnection,
    *,
    timeout: int = 15,
    runner: CommandRunner = default_text_runner,
) -> dict[str, Any]:
    """经免密 SSH 只读拉取 Mac 唯一权威计费库（hub.db）累计 Gas，并顺手从 Mac SSD 极速统计历史签到次数与抽样 TxHash。"""
    py_script = "\n".join([
        "import csv, json, os, re, sqlite3, sys",
        "from decimal import Decimal, InvalidOperation",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).expanduser()",
        "shared_proj = (root / 'shared' / 'projects') if (root / 'shared' / 'projects').is_dir() else (root / 'projects')",
        "empty = {'gas_by_asset': {}, 'unpriced_gas_by_asset': {}, 'testnet_gas_by_asset': {}, 'gas_usd': 0.0, 'gas_cny': 0.0, 'unpriced_count': 0}",
        "cands = []",
        "env_p = os.environ.get('MAC_HUB_DB_PATH', '').strip()",
        "if env_p: cands.append(Path(env_p).expanduser())",
        "cands.extend([",
        "    root / 'hub' / 'data' / 'hub.db',",
        "    root / 'current' / 'hub' / 'data' / 'hub.db',",
        "    root / 'shared' / 'hub' / 'hub.db',",
        "    Path.home() / 'auto-factory' / 'hub' / 'data' / 'hub.db',",
        "])",
        "db = next((p for p in cands if p.is_file()), None)",
        "if db is None:",
        "    print(json.dumps({'ok': True, 'available': False, 'projects': {}, 'totals': empty}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "def ctype(net):",
        "    u = str(net or '').strip().upper()",
        "    if not u or u == 'OFFCHAIN': return 'offchain'",
        "    for kw in ('TESTNET','SEPOLIA','HOLESKY','AMOY','FUJI','DEVNET','GOERLI','MUMBAI'):",
        "        if kw in u: return 'testnet'",
        "    return 'mainnet'",
        "def dec(v):",
        "    try:",
        "        d = Decimal(str(v if v is not None else '0').strip() or '0')",
        "        return d if d.is_finite() else Decimal('0')",
        "    except (InvalidOperation, ValueError):",
        "        return Decimal('0')",
        "def fmt(d):",
        "    t = format(d, 'f')",
        "    return (t.rstrip('0').rstrip('.') if '.' in t else t) or '0'",
        "c = sqlite3.connect(str(db), timeout=5)",
        "c.execute('PRAGMA query_only = ON')",
        "c.row_factory = sqlite3.Row",
        "tabs = {r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND name IN ('billing_projects','billing_entries','billing_quotes')\").fetchall()}",
        "if not {'billing_projects', 'billing_entries'}.issubset(tabs):",
        "    print(json.dumps({'ok': True, 'available': False, 'projects': {}, 'totals': empty}, ensure_ascii=False))",
        "    raise SystemExit(0)",
        "Z = Decimal('0')",
        "p2k, acc = {}, {}",
        "for r in c.execute(\"SELECT id, source_key, network, gas_symbol FROM billing_projects WHERE source_kind='af'\").fetchall():",
        "    sk = str(r['source_key'] or '').strip()",
        "    if not sk: continue",
        "    p2k[int(r['id'])] = sk",
        "    net = str(r['network'] or '').strip()",
        "    acc[sk] = {'network': net, 'gas_symbol': str(r['gas_symbol'] or '').strip(), 'gas_type': ctype(net), 'gas_by_asset': {}, 'unpriced_gas_by_asset': {}, 'testnet_gas_by_asset': {}, 'gas_usd': Z, 'gas_cny': Z, 'unpriced_count': 0, 'testnet_count': 0, 'entry_count': 0}",
        "tg, tu, tt = {}, {}, {}",
        "tusd, tcny, tuc = Z, Z, 0",
        "for e in c.execute(\"SELECT project_id, status, asset_key, amount_raw, amount_usd, amount_cny, is_reversed, reverses_id FROM billing_entries WHERE kind='gas'\").fetchall():",
        "    sk = p2k.get(int(e['project_id']))",
        "    if not sk or sk not in acc: continue",
        "    st = acc[sk]",
        "    st['entry_count'] += 1",
        "    status = str(e['status'] or '').strip().lower()",
        "    sym = str(e['asset_key'] or st['gas_symbol'] or '').strip().upper()",
        "    q, u, cn = dec(e['amount_raw']), dec(e['amount_usd']), dec(e['amount_cny'])",
        "    act = int(e['is_reversed'] or 0) == 0 and e['reverses_id'] is None",
        "    if status == 'confirmed':",
        "        st['gas_usd'] += u; st['gas_cny'] += cn; tusd += u; tcny += cn",
        "        if sym: st['gas_by_asset'][sym] = st['gas_by_asset'].get(sym, Z) + q; tg[sym] = tg.get(sym, Z) + q",
        "    elif status == 'unpriced':",
        "        if sym: st['unpriced_gas_by_asset'][sym] = st['unpriced_gas_by_asset'].get(sym, Z) + q; tu[sym] = tu.get(sym, Z) + q",
        "        if act: st['unpriced_count'] += 1; tuc += 1",
        "    elif status == 'testnet':",
        "        if sym: st['testnet_gas_by_asset'][sym] = st['testnet_gas_by_asset'].get(sym, Z) + q; tt[sym] = tt.get(sym, Z) + q",
        "        if act: st['testnet_count'] += 1",
        "quotes_usd = {}",
        "if 'billing_quotes' in tabs:",
        "    for qr in c.execute(\"SELECT base_asset, rate FROM billing_quotes WHERE quote_currency='USD' ORDER BY quoted_at DESC, id DESC\").fetchall():",
        "        ba = str(qr['base_asset'] or '').strip().upper()",
        "        if ba and ba not in quotes_usd:",
        "            try:",
        "                rv = float(qr['rate'])",
        "                if rv > 0: quotes_usd[ba] = rv",
        "            except Exception: pass",
        "c.close()",
        "TX_RE = re.compile(r'^0x[0-9a-fA-F]{64}$')",
        "CN_OK = {'已完成', '完成', '已签到', '已处理', '成功', 'SUCCESS', 'DONE', 'OK', 'COMPLETED'}",
        "TX_COL_SET = {'CHECKINTXHASH', 'TXHASH', 'TRANSACTIONHASH'}",
        "SAFE_ID = re.compile(r'^[A-Za-z0-9._-]+$')",
        "def pick5(lst):",
        "    n = len(lst)",
        "    if n <= 5: return list(lst)",
        "    return [lst[int(i * (n - 1) / 4)] for i in range(5)]",
        "def scan_proj_checkins(tid, need_samples):",
        "    if not SAFE_ID.fullmatch(tid): return 0, 0, [], {}",
        "    ddir = shared_proj / tid / 'data'",
        "    if not ddir.is_dir(): return 0, 0, [], {}",
        "    dfiles = sorted((ddir / 'daily').glob('daily_tasks_*.csv')) if (ddir / 'daily').is_dir() else []",
        "    if not dfiles: dfiles = sorted(ddir.glob('daily_tasks_*.csv'))",
        "    ok_cnt = 0",
        "    all_samples = []",
        "    seen_s = set()",
        "    for df in dfiles:",
        "        dd = df.stem.replace('daily_tasks_', '')",
        "        try:",
        "            with open(df, encoding='utf-8-sig', errors='replace', newline='') as fp:",
        "                rd = csv.DictReader(fp)",
        "                tx_cols = [col for col in (rd.fieldnames or []) if col.strip().upper() in TX_COL_SET] if need_samples else []",
        "                for row in rd:",
        "                    stv = str(row.get('状态') or row.get('Status') or '').strip()",
        "                    up = stv.upper()",
        "                    if stv in CN_OK or up in CN_OK or up in (f'DONE_{dd}', f'SUCCESS_{dd}'):",
        "                        ok_cnt += 1",
        "                    if tx_cols:",
        "                        for tc in tx_cols:",
        "                            hv = str(row.get(tc) or '').strip()",
        "                            hl = hv.lower()",
        "                            if TX_RE.fullmatch(hv) and hl not in seen_s:",
        "                                seen_s.add(hl); all_samples.append(hv)",
        "        except Exception: pass",
        "    if need_samples and len(all_samples) < 5:",
        "        acct = ddir / 'accounts.csv'",
        "        if acct.is_file():",
        "            try:",
        "                with open(acct, encoding='utf-8-sig', errors='replace', newline='') as fp:",
        "                    rd = csv.DictReader(fp)",
        "                    tx_cols = [col for col in (rd.fieldnames or []) if col.strip().upper() in TX_COL_SET]",
        "                    if tx_cols:",
        "                        for row in rd:",
        "                            for tc in tx_cols:",
        "                                hv = str(row.get(tc) or '').strip()",
        "                                hl = hv.lower()",
        "                                if TX_RE.fullmatch(hv) and hl not in seen_s:",
        "                                    seen_s.add(hl); all_samples.append(hv)",
        "            except Exception: pass",
        "    extra_parts = {}",
        "    if need_samples:",
        "        inv_dir = ddir / 'invites'",
        "        if inv_dir.is_dir():",
        "            col_map = (('invite_fund', {'FUNDTXHASH'}), ('invite_checkin', {'CHECKINTXHASH'}), ('invite_sweep', {'SWEEPTXHASH'}))",
        "            part_lists = {k: [] for k, _ in col_map}",
        "            part_seen = {k: set() for k, _ in col_map}",
        "            for ivf in sorted(inv_dir.glob('*.csv')):",
        "                try:",
        "                    with open(ivf, encoding='utf-8-sig', errors='replace', newline='') as fp:",
        "                        rd = csv.DictReader(fp)",
        "                        flds = rd.fieldnames or []",
        "                        matched = [(k, [c for c in flds if c.strip().upper() in cset]) for k, cset in col_map]",
        "                        matched = [(k, cs) for k, cs in matched if cs]",
        "                        if not matched: continue",
        "                        for row in rd:",
        "                            for k, cs in matched:",
        "                                sset = part_seen[k]; slst = part_lists[k]",
        "                                for c in cs:",
        "                                    hv = str(row.get(c) or '').strip()",
        "                                    hl = hv.lower()",
        "                                    if TX_RE.fullmatch(hv) and hl not in sset:",
        "                                        sset.add(hl); slst.append(hv)",
        "                except Exception: pass",
        "            for k, slst in part_lists.items():",
        "                if slst:",
        "                    extra_parts[k] = {'count': len(slst), 'sample_txs': pick5(slst)}",
        "    return len(dfiles), ok_cnt, pick5(all_samples), extra_parts",
        "fmap = lambda m: {k: fmt(v) for k, v in sorted(m.items()) if v > Z}",
        "pout = {}",
        "for sk, s in acc.items():",
        "    days, ck_cnt, stxs, eparts = scan_proj_checkins(sk, s['gas_type'] == 'mainnet')",
        "    pout[sk] = {'network': s['network'], 'gas_symbol': s['gas_symbol'], 'gas_type': s['gas_type'], 'gas_by_asset': fmap(s['gas_by_asset']), 'unpriced_gas_by_asset': fmap(s['unpriced_gas_by_asset']), 'testnet_gas_by_asset': fmap(s['testnet_gas_by_asset']), 'gas_usd': round(float(s['gas_usd']), 4), 'gas_cny': round(float(s['gas_cny']), 4), 'unpriced_count': s['unpriced_count'], 'testnet_count': s['testnet_count'], 'entry_count': s['entry_count'], 'checkin_days': days, 'checkin_count': ck_cnt, 'sample_txs': stxs, 'extra_tx_parts': eparts}",
        "print(json.dumps({'ok': True, 'available': True, 'projects': pout, 'quotes_usd': quotes_usd, 'totals': {'gas_by_asset': fmap(tg), 'unpriced_gas_by_asset': fmap(tu), 'testnet_gas_by_asset': fmap(tt), 'gas_usd': round(float(tusd), 4), 'gas_cny': round(float(tcny), 4), 'unpriced_count': tuc}}, ensure_ascii=False))",
    ])
    cmd = ssh_base_args(conn, batch_mode=True) + [_remote_py_cmd(conn.root_dir, py_script)]
    try:
        res = runner(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": True, "available": False, "projects": {}, "error": f"读取 Mac 计费 Gas 超时 ({conn.host})"}
    except Exception as exc:
        return {"ok": True, "available": False, "projects": {}, "error": f"读取 Mac 计费 Gas 异常: {exc}"}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        return {"ok": True, "available": False, "projects": {}, "error": err[:300]}
    try:
        return json.loads((res.stdout or "").strip() or "{}")
    except Exception as exc:
        return {"ok": True, "available": False, "projects": {}, "error": f"解析 Mac 计费 Gas 失败: {exc}"}




