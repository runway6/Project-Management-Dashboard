#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-Factory Mac 局域网只读监控服务端 (mac_monitor.py)
============================================================
安全边界：
1. 仅支持 GET/HEAD 只读请求，任何写方法 (POST/PUT/DELETE/PATCH) 均返回 405；
2. 仅读取 current/projects.yaml（剔除 webhook_url）、active_task.json、
   scheduler_daily_state.json、分项目隔离日志与每日 CSV 台账计数汇总；
3. 绝不读取、透传或返回任何项目的 config/ 私钥、代理、钱包或地址明文。
"""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


def _load_daily_metrics():
    """加载 daily_metrics 模块（在精简 bin/ 部署目录缺少其它兄弟模块时跳过 __init__.py 直接加载文件）。"""
    try:
        from factory_lib import daily_metrics as mod  # noqa: E402

        return mod
    except ImportError:
        mod_file = _HERE / "factory_lib" / "daily_metrics.py"
        if not mod_file.is_file():
            mod_file = _HERE.parent / "current" / "factory_lib" / "daily_metrics.py"
        spec = importlib.util.spec_from_file_location("auto_factory_daily_metrics", mod_file)
        if spec is None or spec.loader is None:
            raise
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


_dm = _load_daily_metrics()
build_daily_report = _dm.build_daily_report
filter_log_content = _dm.filter_log_content
list_grouped_logs = _dm.list_grouped_logs
validate_log_rel_path = _dm.validate_log_rel_path

_HH_MM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _pid_is_alive(pid: int) -> bool:
    """跨平台检测进程 PID 是否存活（Windows 下避免调用 os.kill(pid, 0)）。"""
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
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False
    return True


def _utc_to_shanghai(hm: str) -> str:
    if not _HH_MM_RE.fullmatch(hm.strip()):
        return "?"
    h_str, m_str = hm.strip().split(":", 1)
    h, mm = int(h_str), int(m_str)
    bj_h = (h + 8) % 24
    cross = " (次日)" if h + 8 >= 24 else ""
    return f"{bj_h:02d}:{mm:02d}{cross}"


def _parse_projects_yaml_readonly(yaml_path: Path) -> dict[str, Any]:
    """轻量读取 projects.yaml（去除 webhook_url 避免向只读监控页暴露推送密钥）。"""
    cfg: dict[str, Any] = {
        "timezone": "UTC",
        "daily_report_utc": "12:00",
        "tasks": [],
    }
    if not yaml_path.is_file():
        return cfg

    text = yaml_path.read_text(encoding="utf-8", errors="replace")
    parsed: Any = None
    try:
        import yaml  # type: ignore

        parsed = yaml.safe_load(text)
    except Exception:
        parsed = None

    if isinstance(parsed, dict):
        cfg["timezone"] = str(parsed.get("timezone") or "UTC")
        cfg["daily_report_utc"] = str(parsed.get("daily_report_utc") or "12:00")
        raw_tasks = parsed.get("tasks") or []
    else:
        raw_tasks = []
        cur: Optional[dict[str, Any]] = None
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            s = line.strip()
            if s.startswith("- id:"):
                if cur is not None:
                    raw_tasks.append(cur)
                cur = {"id": s.split(":", 1)[1].strip().strip('"').strip("'")}
            elif cur is not None and line.startswith("  ") and ":" in s:
                k, v = s.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in ("enabled", "archived"):
                    cur[k] = v.lower() in ("true", "1", "yes")
                elif k in ("timeout_minutes", "retry"):
                    cur[k] = int(v) if v.lstrip("-").isdigit() else 60
                else:
                    cur[k] = v
            elif ":" in s and not s.startswith("-"):
                k, v = s.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in ("timezone", "daily_report_utc"):
                    cfg[k] = v
        if cur is not None:
            raw_tasks.append(cur)

    norm_tasks: list[dict[str, Any]] = []
    for t in raw_tasks:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        utime = str(t.get("utc_time") or "02:00").strip()
        archived = bool(t.get("archived", False))
        enabled = False if archived else bool(t.get("enabled", True))
        norm_tasks.append({
            "id": str(t["id"]),
            "name": str(t.get("name") or t["id"]),
            "enabled": enabled,
            "archived": archived,
            "type": str(t.get("type") or "python"),
            "entry": str(t.get("entry") or ""),
            "args": str(t.get("args") or ""),
            "utc_time": utime,
            "shanghai_time": _utc_to_shanghai(utime),
            "timeout_minutes": int(t.get("timeout_minutes") or 60),
            "retry": int(t.get("retry") if t.get("retry") is not None else 1),
        })
    cfg["tasks"] = norm_tasks
    return cfg


def _shared_dir(root_dir: Path) -> Path:
    if (root_dir / "shared").is_dir() or (root_dir / "current").exists():
        return root_dir / "shared"
    return root_dir


def _logs_dir(root_dir: Path) -> Path:
    shared = _shared_dir(root_dir)
    if (shared / "logs").is_dir():
        return shared / "logs"
    return root_dir / "logs"


def collect_local_overview(root_dir: Path, report_date: Optional[str] = None) -> dict[str, Any]:
    """收集 Mac 本地只读概览、分项目日志清单、每日统计日报及磁盘/守护健康度。"""
    root_dir = Path(root_dir).expanduser().resolve()
    now_utc = datetime.now(timezone.utc)
    now_bj = now_utc.astimezone(timezone(timedelta(hours=8)))
    utc_today = now_utc.strftime("%Y-%m-%d")

    macos_ver = "non-macos"
    launch_sched = "n/a"
    launch_mon = "n/a"
    if sys.platform == "darwin":
        try:
            macos_ver = subprocess.run(
                ["sw_vers", "-productVersion"], capture_output=True, text=True, timeout=2
            ).stdout.strip() or "macos"
        except Exception:
            macos_ver = "macos"
        try:
            ll = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=2).stdout
            launch_sched = next((ln.strip() for ln in ll.splitlines() if ln.strip().endswith("com.autofactory.scheduler")), "not-loaded")
            launch_mon = next((ln.strip() for ln in ll.splitlines() if ln.strip().endswith("com.autofactory.monitor")), "not-loaded")
        except Exception:
            pass

    cur_link = root_dir / "current"
    prev_link = root_dir / "previous"
    cur_rel = os.readlink(cur_link) if cur_link.is_symlink() else ("current" if cur_link.is_dir() else None)
    prev_rel = os.readlink(prev_link) if prev_link.is_symlink() else None
    rel_dir = root_dir / "releases"
    releases = sorted(p.name for p in rel_dir.iterdir() if p.is_dir()) if rel_dir.is_dir() else []

    shared = _shared_dir(root_dir)
    sched_dir = shared / "scheduler"
    cands: list[Path] = []
    if (sched_dir / "active_tasks").is_dir():
        cands.extend(sorted((sched_dir / "active_tasks").glob("*.json")))
    if (sched_dir / "active_task.json").is_file():
        cands.append(sched_dir / "active_task.json")
    active_map: dict[str, dict[str, Any]] = {}
    for fp in cands:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and _pid_is_alive(int(data.get("pid", 0))):
                tid_key = str(data.get("task_id") or "").strip() or f"pid:{data.get('pid')}"
                if tid_key not in active_map:
                    active_map[tid_key] = data
        except Exception:
            continue
    active_tasks = list(active_map.values())
    active_task = active_tasks[0] if active_tasks else None

    state_file = shared / "scheduler" / "scheduler_daily_state.json"
    if not state_file.is_file():
        state_file = root_dir / "logs" / "scheduler_daily_state.json"
    daily_state: dict[str, Any] = {"utc_date": utc_today, "runs": {}, "report_sent": False}
    if state_file.is_file():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("utc_date") == utc_today:
                daily_state = st
        except Exception:
            pass

    yaml_path = cur_link / "projects.yaml"
    if not yaml_path.is_file():
        yaml_path = root_dir / "projects.yaml"
    cfg = _parse_projects_yaml_readonly(yaml_path)

    logs_dir = _logs_dir(root_dir)
    grouped = list_grouped_logs(logs_dir, task_ids=[t["id"] for t in cfg.get("tasks", [])])
    daily_report = build_daily_report(
        root_dir,
        cfg.get("tasks", []),
        daily_state,
        utc_date=report_date,
        active_task=active_task,
        active_tasks=active_tasks,
    )

    try:
        usage = shutil.disk_usage(root_dir)
        disk_free_gb = round(usage.free / (1024 ** 3), 1)
        disk_total_gb = round(usage.total / (1024 ** 3), 1)
        disk_used_pct = round(usage.used / usage.total * 100, 1) if usage.total > 0 else 0.0
    except Exception:
        disk_free_gb, disk_total_gb, disk_used_pct = 0.0, 0.0, 0.0

    daemon_err = logs_dir / "mac_daemon.err.log"
    monitor_err = logs_dir / "mac_monitor.err.log"
    system_health = {
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "disk_used_pct": disk_used_pct,
        "daemon_err_bytes": int(daemon_err.stat().st_size) if daemon_err.is_file() else 0,
        "monitor_err_bytes": int(monitor_err.stat().st_size) if monitor_err.is_file() else 0,
    }

    return {
        "online": True,
        "readonly": True,
        "hostname": socket.gethostname(),
        "architecture": platform.machine(),
        "macos": macos_ver,
        "root_dir": str(root_dir),
        "utc_now": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "utc_hm": now_utc.strftime("%H:%M"),
        "shanghai_now": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "current_release": cur_rel,
        "previous_release": prev_rel,
        "releases": releases,
        "launchd_scheduler": launch_sched,
        "launchd_monitor": launch_mon,
        "active_task": active_task,
        "active_tasks": active_tasks,
        "max_concurrent_tasks": 5,
        "daily_state": daily_state,
        "config": cfg,
        "log_files": grouped["log_files"],
        "project_logs": grouped["project_logs"],
        "system_logs": grouped["system_logs"],
        "daily_report": daily_report,
        "system_health": system_health,
    }


def read_local_log_tail(
    root_dir: Path,
    log_path: str,
    lines: int = 120,
    level: str = "all",
    query: str = "",
    since_offset: int = 0,
) -> dict[str, Any]:
    """严格只读取 shared/logs 及其 projects/<id>/ 子目录内的合法 .log/.md 文件，支持增量字节流与报错/关键字过滤。"""
    rel_clean = validate_log_rel_path(log_path)
    limit = max(1, min(int(lines), 500))
    raw_lv = str(level or "all").strip().lower()
    level_clean = raw_lv if raw_lv in ("all", "error", "errors", "warn", "warning", "auth") else "all"
    query_clean = str(query or "").strip()
    try:
        offset_clean = max(0, int(since_offset or 0))
    except (TypeError, ValueError):
        offset_clean = 0
    use_incremental = offset_clean > 0 and level_clean == "all" and not query_clean

    logs_dir = _logs_dir(Path(root_dir).expanduser().resolve()).resolve()
    target = (logs_dir / rel_clean).resolve()
    try:
        target.relative_to(logs_dir)
    except ValueError as exc:
        raise ValueError(f"禁止越权读取目录外文件: {log_path!r}") from exc

    if not target.is_file():
        return {
            "ok": True,
            "file": Path(rel_clean).name,
            "rel_path": rel_clean,
            "exists": False,
            "size_bytes": 0,
            "next_offset": 0,
            "unchanged": False,
            "append": False,
            "lines": limit,
            "level": level_clean,
            "query": query_clean,
            "content": "",
        }

    size = target.stat().st_size
    if use_incremental:
        if size == offset_clean:
            return {
                "ok": True,
                "file": Path(rel_clean).name,
                "rel_path": rel_clean,
                "exists": True,
                "size_bytes": size,
                "next_offset": size,
                "unchanged": True,
                "append": False,
                "lines": limit,
                "level": level_clean,
                "query": query_clean,
                "content": "",
            }
        if offset_clean < size <= offset_clean + 262144:
            with open(target, "rb") as f:
                f.seek(offset_clean)
                raw = f.read(size - offset_clean)
            text = raw.decode("utf-8", errors="replace")
            trimmed = "\n".join(text.splitlines()[-limit:])
            return {
                "ok": True,
                "file": Path(rel_clean).name,
                "rel_path": rel_clean,
                "exists": True,
                "size_bytes": size,
                "next_offset": size,
                "unchanged": False,
                "append": True,
                "lines": limit,
                "level": level_clean,
                "query": query_clean,
                "content": trimmed,
            }

    max_bytes = 512 * 1024
    with open(target, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        raw = f.read()
    text = raw.decode("utf-8", errors="replace")
    filtered = filter_log_content(text, level=level_clean, query=query_clean, limit=limit)
    return {
        "ok": True,
        "file": Path(rel_clean).name,
        "rel_path": rel_clean,
        "exists": True,
        "size_bytes": size,
        "next_offset": size,
        "unchanged": False,
        "append": False,
        "lines": limit,
        "level": level_clean,
        "query": query_clean,
        "content": filtered,
    }


def _find_monitor_html(root_dir: Path) -> Path:
    here = Path(__file__).resolve().parent
    for cand in (
        here / "web" / "monitor.html",
        Path(root_dir) / "bin" / "web" / "monitor.html",
        Path(root_dir) / "current" / "web" / "monitor.html",
        Path(root_dir) / "web" / "monitor.html",
    ):
        if cand.is_file():
            return cand
    raise FileNotFoundError("未找到 web/monitor.html 前端模板文件")


def make_monitor_server(host: str, port: int, root_dir: Path) -> ThreadingHTTPServer:
    """构建严格只读的 Mac 监控 HTTP Server 实例。"""
    resolved_root = Path(root_dir).expanduser().resolve()

    class ReadonlyMonitorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html_bytes: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)

        def _reject_write(self) -> None:
            self._send_json(405, {"ok": False, "error": "只读监控页禁止修改操作 (405 Method Not Allowed)"})

        def do_POST(self) -> None:  # noqa: N802
            self._reject_write()

        def do_PUT(self) -> None:  # noqa: N802
            self._reject_write()

        def do_DELETE(self) -> None:  # noqa: N802
            self._reject_write()

        def do_PATCH(self) -> None:  # noqa: N802
            self._reject_write()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                try:
                    html_path = _find_monitor_html(resolved_root)
                    self._send_html(html_path.read_bytes())
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/overview":
                report_date = (qs.get("date") or [""])[0].strip() or None
                self._send_json(200, collect_local_overview(resolved_root, report_date=report_date))
                return

            if path == "/api/logs/tail":
                rel_path = (qs.get("path") or qs.get("file") or [""])[0]
                raw_lines = (qs.get("lines") or ["120"])[0]
                raw_offset = (qs.get("since_offset") or ["0"])[0]
                level = (qs.get("level") or ["all"])[0]
                query = (qs.get("q") or [""])[0]
                try:
                    n_lines = int(raw_lines)
                except ValueError:
                    n_lines = 120
                try:
                    since_offset = max(0, int(raw_offset))
                except ValueError:
                    since_offset = 0
                try:
                    data = read_local_log_tail(
                        resolved_root,
                        rel_path,
                        lines=n_lines,
                        level=level,
                        query=query,
                        since_offset=since_offset,
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, data)
                return

            self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})

    return ThreadingHTTPServer((host, port), ReadonlyMonitorHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-Factory Mac 只读局域网监控页")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0 供手机局域网访问）")
    parser.add_argument("--port", type=int, default=8766, help="监听端口（默认 8766）")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent, help="Auto-Factory 根目录")
    args = parser.parse_args()

    srv = make_monitor_server(args.host, args.port, args.root)
    print(f"📡 Mac 只读监控页已启动: http://{args.host}:{args.port}/ (根目录: {Path(args.root).resolve()})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹️ Mac 只读监控页已停止。", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
