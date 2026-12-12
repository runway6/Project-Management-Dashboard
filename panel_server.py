#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-Factory Windows 本地全功能 Web 管理控制台服务端 (panel_server.py)
============================================================
仅绑定 127.0.0.1 本机回环接口，通过零依赖 Python 标准库提供：
1. 本地 projects.yaml 可视化增删改查、启停、归档与 24h 错峰时间推荐；
2. 一键原子同步部署到 Mac、一键回滚、配置差异检测与提醒；
3. 一键在 Mac 后台补跑项目、一键安全终止当前运行任务进程树；
4. 实时查看 Mac 运行状态、今日运行看板与实时滚动任务日志。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

FACTORY_DIR = Path(__file__).resolve().parent

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from factory_lib.daily_metrics import (  # noqa: E402
    SAFE_TASK_ID_RE,
    parse_strict_date,
    read_sanitized_daily_accounts,
)
from factory_lib.gas_estimator import enrich_gas_summary_with_estimates  # noqa: E402
from factory_lib.mac_connection import load_mac_connection, ssh_base_args  # noqa: E402
from factory_lib.mac_control import (  # noqa: E402
    VALID_PROXY_MODES,
    fetch_mac_code_fingerprints,
    fetch_mac_gas_summary,
    fetch_mac_log_tail,
    fetch_mac_overview,
    stop_active_mac_task,
    sync_project_proxy_mode_to_mac,
    sync_projects_yaml_to_mac,
)
from factory_lib.project_tags import (  # noqa: E402
    detect_project_tags,
    get_tag_presets,
    normalize_tags,
)
from factory_lib.projects_config import (  # noqa: E402
    add_task,
    archive_task,
    get_task,
    load_projects_config,
    remove_task,
    save_projects_config,
    set_task_enabled,
    shanghai_to_utc_hm,
    suggest_next_utc_slot,
    update_task,
    utc_to_shanghai_hm,
)
from factory_lib.release_builder import (  # noqa: E402
    build_private_release,
    compute_local_code_fingerprints,
    diff_code_fingerprints,
    discover_project_secret_files,
)
import mac_deploy  # noqa: E402


def _configure_utf8(factory_dir: Optional[Path] = None, *, headless_log: bool = False) -> None:
    """确保 Windows 控制台正确显示中文日志；在 pythonw 无控制台环境下自动落盘到 .runtime/panel_server.log。"""
    need_file_redirect = headless_log or sys.stdout is None or sys.stderr is None
    if need_file_redirect:
        try:
            base = Path(factory_dir).resolve() if factory_dir else FACTORY_DIR
            log_path = base / ".runtime" / "panel_server.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 若日志文件大于 2MB 则自动截断重启，避免长期无限制膨胀
            mode = "w" if (log_path.is_file() and log_path.stat().st_size > 2 * 1024 * 1024) else "a"
            fh = open(log_path, mode, encoding="utf-8", errors="replace", buffering=1)
            sys.stdout = fh
            sys.stderr = fh
            return
        except OSError:
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def _load_status_module(factory_dir: Path) -> Any:
    mod_path = factory_dir / "5_查看Mac状态.py"
    spec = importlib.util.spec_from_file_location("auto_factory_panel_status_helper", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载模块: {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _scan_unregistered_dirs(factory_dir: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    projects_dir = factory_dir / "projects"
    if not projects_dir.is_dir():
        return []
    registered = {str(t.get("id", "")).strip() for t in cfg.get("tasks", [])}
    out: list[dict[str, Any]] = []
    for p in sorted(projects_dir.iterdir()):
        if not p.is_dir() or p.name.startswith(".") or p.name in registered:
            continue
        detected = detect_project_tags(p)
        if (p / "main.py").is_file():
            out.append({"id": p.name, "type": "python", "entry": f"projects/{p.name}/main.py", "args": "--action daily", "detected_tags": detected})
        elif (p / "index.js").is_file():
            out.append({"id": p.name, "type": "node", "entry": f"projects/{p.name}/index.js", "args": "--once --range all", "detected_tags": detected})
        else:
            py_files = sorted(p.glob("*.py"))
            if py_files:
                out.append({"id": p.name, "type": "python", "entry": f"projects/{p.name}/{py_files[0].name}", "args": "--action daily", "detected_tags": detected})
    return out


_ACTION_LABELS: dict[str, str] = {
    "daily": "daily — 日常任务（默认定时流程）",
    "onetime": "onetime — 流程2 一次性（建号 / 绑Sui / 绑邀请码 / 社交）",
    "all": "all — 全部执行（一次性未完成先补 + 日常）",
    "query": "query — 查询模式（刷新积分与邀请码，不发交易）",
    "force": "force — 强制重跑（忽略今日已完成标记）",
    "preflight": "preflight — 环境体检（只读自检）",
    "trade": "trade — 交易调度（买卖 / 活跃度）",
    "create": "create — 发币任务",
    "onboard": "onboard — 建号与初始化",
    "check": "check — 环境与链上自检",
    "probe": "probe — 实测盘源",
    "status": "status — 进度看板（只读）",
    "prepare": "prepare — 生成号池分层与人设",
    "daily-report": "daily-report — 输出今日统计日报（只读）",
    "daily-reset": "daily-reset — 重置今日台账",
    "refill": "refill — 账号补水（余额补齐）",
    "refill_status": "refill_status — 查看余额与补水状态（只读）",
    "guild_status": "guild_status — 查看公会状态（只读）",
    "guild_join": "guild_join — 批量加入公会",
    "guild_list": "guild_list — 查看公会名单",
    "guild_create": "guild_create — 创建未建公会",
    "trade_once": "trade_once — 跑一轮交易（每号到期动作各做一遍）",
    "gas_scan": "gas_scan — 补水层扫描（查看 gas.txt 余额）",
    "gas_sweep": "gas_sweep — 补水层归集",
    "gas_restore": "gas_restore — 补水层退回",
    "bridge_scan": "bridge_scan — 跨链余额扫描",
    "bridge_in": "bridge_in — 跨链补 gas（Sepolia → 46630）",
    "bridge_check": "bridge_check — 跨链到账核对",
    "disperse_status": "disperse_status — 分发合约与欠费分档状态",
    "disperse_run": "disperse_run — 批量分发 ETH",
    "import-keys": "import-keys — 导入钱包私钥",
    "selftest": "selftest — 离线自检",
}

_ACTION_CHOICES_RE = re.compile(
    r"""add_argument\(\s*['"]--action['"][^)]*?choices\s*=\s*[\[\(]([^\]\)]+)[\]\)]""",
    re.S,
)
_SUPPORTED_ACTIONS_RE = re.compile(
    r"""SUPPORTED_ACTIONS\s*=\s*[\[\(]([^\]\)]+)[\]\)]""",
    re.S,
)
_QUOTED_STR_RE = re.compile(r"""['"]([A-Za-z0-9_\-]+)['"]""")
_ACT_BRANCH_EQ_RE = re.compile(r"""\b(?:if|elif)\s+act\s*==\s*['"]([A-Za-z0-9_\-]+)['"]""")
_ACT_BRANCH_IN_RE = re.compile(r"""\b(?:if|elif)\s+act\s+in\s*\(([^)]+)\)""")


def inspect_project_cli(factory_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    """
    静态探测单个项目入口脚本实际支持的 CLI 能力（流程列表 / 线程数参数名 / 是否支持 --auto 与 --range），
    让 Web 管理面板为每个项目动态展示它自己真实的流程，绝不张冠李戴。
    """
    runner_type = str(task.get("type") or "python").strip().lower()
    entry_rel = str(task.get("entry") or "").strip()
    entry_path = (factory_dir / entry_rel) if entry_rel else None
    proj_dir = entry_path.parent if entry_path is not None else None

    # 1. 若项目自带 .autofactory_actions.json，优先按项目显式声明返回
    if proj_dir is not None and (proj_dir / ".autofactory_actions.json").is_file():
        try:
            custom = json.loads((proj_dir / ".autofactory_actions.json").read_text(encoding="utf-8"))
            if isinstance(custom, dict) and isinstance(custom.get("actions"), list):
                return custom
        except Exception:
            pass

    text = ""
    if entry_path is not None and entry_path.is_file():
        try:
            text = entry_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            text = ""

    # 2. 探测自动模式标志、线程参数名与账号范围参数
    if runner_type in ("node", "js", "nodejs"):
        auto_flag = "--once" if ("--once" in text or not text) else ""
    else:
        auto_flag = "--auto" if "--auto" in text else ""

    if "--workers" in text:
        workers_flag = "--workers"
    elif "--threads" in text:
        workers_flag = "--threads"
    else:
        workers_flag = ""

    supports_range = "--range" in text if text else True

    # 3. 提取该项目真实支持的 --action 列表
    raw_actions: list[str] = []
    m_choices = _ACTION_CHOICES_RE.search(text)
    if m_choices:
        raw_actions = _QUOTED_STR_RE.findall(m_choices.group(1))
        # 若 DOW 这类项目在 help 里未列出的纯兼容占位 invite，自动隐藏不干扰日常选择
        if "invite" in raw_actions and "invite" not in (
            re.search(r"""add_argument\(\s*['"]--action['"][^)]*help\s*=\s*['"]([^'"]+)['"]""", text, re.S).group(1)
            if re.search(r"""add_argument\(\s*['"]--action['"][^)]*help\s*=\s*['"]([^'"]+)['"]""", text, re.S)
            else ""
        ):
            raw_actions = [a for a in raw_actions if a != "invite"]
    if not raw_actions:
        m_sup = _SUPPORTED_ACTIONS_RE.search(text)
        if m_sup:
            raw_actions = [
                a for a in _QUOTED_STR_RE.findall(m_sup.group(1))
                if a not in ("self", "revisit", "guild_status_all")
            ]
    if not raw_actions:
        # 仅在 def main() 函数体之后按源码顺序提取 CLI --action 分支，避免误扫交互菜单内部函数
        main_idx = text.find("def main(")
        cli_body = text[main_idx:] if main_idx >= 0 else text
        branch_hits: list[tuple[int, str]] = []
        for m in _ACT_BRANCH_EQ_RE.finditer(cli_body):
            branch_hits.append((m.start(), m.group(1)))
        for m in _ACT_BRANCH_IN_RE.finditer(cli_body):
            for val in _QUOTED_STR_RE.findall(m.group(1)):
                branch_hits.append((m.start(), val))
        branch_hits.sort(key=lambda x: x[0])
        seen: set[str] = set()
        for _, act in branch_hits:
            if act not in seen and act not in ("self", "revisit", "guild_status_all"):
                seen.add(act)
                raw_actions.append(act)

    # 将 daily 排在第一位更符合日常直觉
    if "daily" in raw_actions:
        raw_actions = ["daily"] + [a for a in raw_actions if a != "daily"]

    actions = [
        {"value": act, "label": _ACTION_LABELS.get(act, f"{act} — 项目自定义流程")}
        for act in raw_actions
    ]
    return {
        "auto_flag": auto_flag,
        "workers_flag": workers_flag,
        "supports_range": supports_range,
        "actions": actions,
    }


def diff_projects_yaml(local_text: str, remote_text: Optional[str]) -> dict[str, Any]:
    """
    逐项目比对本地与 Mac 当前生效的 projects.yaml，精确指出是哪个项目、哪一项配置不同。
    返回 {"changed_projects": [...], "items": [{"scope": ..., "name": ..., "summary": ...}]}。
    """
    if remote_text is None:
        return {
            "changed_projects": [],
            "items": [{"scope": "全局", "name": "Mac 尚未初始化", "summary": "Mac 尚未同步过 projects.yaml"}],
        }
    if local_text.replace("\r\n", "\n").strip() == remote_text.replace("\r\n", "\n").strip():
        return {"changed_projects": [], "items": []}

    try:
        import yaml

        local_cfg = yaml.safe_load(local_text) or {}
        remote_cfg = yaml.safe_load(remote_text) or {}
    except Exception:
        return {
            "changed_projects": [],
            "items": [{"scope": "全局", "name": "配置文件", "summary": "本地与 Mac 的 projects.yaml 文本不一致"}],
        }

    items: list[dict[str, str]] = []
    changed_projects: list[str] = []

    for gkey, glabel in (("daily_report_utc", "每日汇总时间"), ("webhook_url", "Webhook 地址")):
        lv = str(local_cfg.get(gkey) or "").strip()
        rv = str(remote_cfg.get(gkey) or "").strip()
        if lv != rv:
            items.append({
                "scope": "全局设置",
                "name": glabel,
                "summary": f"{glabel}不同（本地: {lv or '空'} / Mac: {rv or '空'}）",
            })

    local_tasks = {str(t.get("id") or "").strip(): t for t in (local_cfg.get("tasks") or []) if isinstance(t, dict) and t.get("id")}
    remote_tasks = {str(t.get("id") or "").strip(): t for t in (remote_cfg.get("tasks") or []) if isinstance(t, dict) and t.get("id")}

    field_labels = (
        ("enabled", "定时开关"),
        ("archived", "归档状态"),
        ("utc_time", "每日 UTC 时间"),
        ("args", "运行参数 args"),
        ("timeout_minutes", "超时(分钟)"),
        ("retry", "重试次数"),
        ("auto_retry_failed", "失败自动补跑轮数"),
        ("name", "显示名称"),
        ("tags", "项目标签"),
        ("entry", "入口路径"),
        ("type", "运行类型"),
    )

    for tid, lt in local_tasks.items():
        tname = str(lt.get("name") or tid)
        if tid not in remote_tasks:
            changed_projects.append(tid)
            items.append({
                "scope": tid,
                "name": tname,
                "summary": "本地新增项目（Mac 尚未同步）",
            })
            continue
        rt = remote_tasks[tid]
        diffs: list[str] = []
        for fkey, flabel in field_labels:
            lv = lt.get(fkey)
            rv = rt.get(fkey)
            if str(lv if lv is not None else "") != str(rv if rv is not None else ""):
                diffs.append(f"{flabel}: 本地 `{lv}` / Mac `{rv}`")
        if diffs:
            changed_projects.append(tid)
            items.append({
                "scope": tid,
                "name": tname,
                "summary": "；".join(diffs),
            })

    for tid, rt in remote_tasks.items():
        if tid not in local_tasks:
            tname = str(rt.get("name") or tid)
            items.append({
                "scope": tid,
                "name": tname,
                "summary": "本地已从排期表移除（Mac 仍有旧排期）",
            })

    if not items:
        items.append({
            "scope": "格式",
            "name": "注释或空行",
            "summary": "项目参数一致，仅 projects.yaml 注释或换行格式略有差异",
        })

    return {"changed_projects": changed_projects, "items": items}


def _resolve_project_dir_safe(factory_dir: Path, task: dict[str, Any]) -> Optional[Path]:
    """安全解析任务对应的项目目录，强制约束在 `factory_dir/projects/` 之下防路径穿越。"""
    projects_root = (factory_dir / "projects").resolve()
    cand: Optional[Path] = None
    entry_rel = str(task.get("entry") or "").strip()
    if entry_rel:
        cand = (factory_dir / entry_rel).resolve().parent
    else:
        tid = str(task.get("id") or "").strip()
        if tid:
            cand = (projects_root / tid).resolve()
    if cand is None:
        return None
    try:
        cand.relative_to(projects_root)
    except ValueError:
        return None
    return cand if cand != projects_root else None


def _default_proxy_template(mode: str = "local_pool") -> dict[str, Any]:
    """返回符合 Auto-Factory 规范的标准默认 proxy.json 结构（默认本地代理池 7000-7195）。"""
    return {
        "_说明": "三模式代理配置：mode 可选 local_pool（本地 Clash 代理池）/ dynamic（动态住宅代理）/ direct（本机直连）。",
        "mode": mode,
        "daily_timezone": "UTC",
        "rotate_tries": 5,
        "breaker_threshold": 5,
        "retry": {
            "max_retries": 3,
            "min_wait_seconds": 5,
            "max_wait_seconds": 60,
            "rate_limit_wait_seconds": 30,
            "respect_retry_after": True,
        },
        "local_pool": {
            "host": "127.0.0.1",
            "ports": "7000-7195",
            "assignment": "account",
            "check_ports": True,
            "connect_timeout": 0.5,
            "probe_egress": True,
            "probe_url": "http://www.gstatic.com/generate_204",
            "probe_timeout": 5.0,
            "probe_concurrency": 32,
            "rotate_on_429": True,
            "rotate_on_connect_error": True,
            "node_cooldown_seconds": 120,
            "blacklist_first_ttl": 300,
            "blacklist_ttl": 1800,
            "blacklist_floor": 8,
            "cooldown": 120,
        },
        "dynamic": {
            "scheme": "http",
            "host": "YOUR_PROXY_HOST:PORT",
            "username": "YOUR_USER-sid-{session}-t-{sticky}",
            "password": "YOUR_PASSWORD",
            "session_style": "random",
            "sticky_minutes": 30,
            "max_accounts_per_ip": 1,
        },
    }


def _find_proxy_file(proj_dir: Path) -> Optional[Path]:
    for rel in ("config/proxy.json", "代理.json", "proxy.json"):
        p = proj_dir / rel
        if p.is_file():
            return p
    return None


def inspect_project_proxy(factory_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    """
    脱敏读取单个项目的代理模式概况（严禁返回任何用户名、密码或代理主机地址原文）。
    缺失或无配置文件时默认返回 mode='local_pool'。
    """
    proj_dir = _resolve_project_dir_safe(factory_dir, task)
    default_out = {
        "mode": "local_pool",
        "has_file": False,
        "has_dynamic_config": False,
        "local_ports": "7000-7195",
        "rel_path": "config/proxy.json",
    }
    if proj_dir is None or not proj_dir.is_dir():
        return default_out

    pfile = _find_proxy_file(proj_dir)
    if pfile is None:
        return default_out

    try:
        raw = json.loads(pfile.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return default_out
    except Exception:
        return default_out

    raw_mode = str(raw.get("mode") or "").strip().lower()
    mode = raw_mode if raw_mode in VALID_PROXY_MODES else "local_pool"

    dyn = raw.get("dynamic") if isinstance(raw.get("dynamic"), dict) else {}
    dyn_host = str(dyn.get("host") or "").strip()
    has_dyn = bool(dyn_host) and ("YOUR_" not in dyn_host.upper()) and ("示例" not in dyn_host)

    lp = raw.get("local_pool") if isinstance(raw.get("local_pool"), dict) else {}
    raw_ports = lp.get("ports")
    if isinstance(raw_ports, list):
        local_ports = f"{len(raw_ports)} 个端口"
    else:
        local_ports = str(raw_ports or "7000-7195").strip()

    return {
        "mode": mode,
        "has_file": True,
        "has_dynamic_config": has_dyn,
        "local_ports": local_ports,
        "rel_path": pfile.relative_to(proj_dir).as_posix(),
    }


def save_project_proxy_mode(factory_dir: Path, task: dict[str, Any], proxy_mode: str) -> dict[str, Any]:
    """
    原子更新项目本地代理配置文件中的 `"mode"` 字段，完整保留原有 `local_pool` / `dynamic` 全部字段与凭证。
    若项目尚无真实 proxy.json，优先基于 `config/proxy.example.json` 或标准模板初始化 `config/proxy.json`。
    """
    mode = str(proxy_mode or "").strip().lower()
    if mode not in VALID_PROXY_MODES:
        raise ValueError(f"不支持的代理模式: {proxy_mode!r}（仅支持 local_pool / dynamic / direct）")

    proj_dir = _resolve_project_dir_safe(factory_dir, task)
    if proj_dir is None or not proj_dir.is_dir():
        return {"updated": False, "mode": mode, "reason": "项目目录不存在"}

    target = _find_proxy_file(proj_dir)
    if target is not None:
        try:
            data = json.loads(target.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                data = _default_proxy_template(mode)
        except Exception:
            data = _default_proxy_template(mode)
        prev_mode = str(data.get("mode") or "").strip().lower()
        data["mode"] = mode
    else:
        cfg_dir = proj_dir / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        target = cfg_dir / "proxy.json"
        ex_file = cfg_dir / "proxy.example.json"
        if ex_file.is_file():
            try:
                ex_data = json.loads(ex_file.read_text(encoding="utf-8-sig"))
                data = ex_data if isinstance(ex_data, dict) else _default_proxy_template(mode)
            except Exception:
                data = _default_proxy_template(mode)
        else:
            data = _default_proxy_template(mode)
        prev_mode = ""
        data["mode"] = mode

    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return {
        "updated": True,
        "changed": prev_mode != mode,
        "mode": mode,
        "rel_path": target.relative_to(proj_dir).as_posix(),
    }


def _resolve_task_project_dir(factory_dir: Path, task: dict[str, Any]) -> Optional[Path]:
    """根据任务 entry 或 id 解析项目根目录路径。"""
    entry_rel = str(task.get("entry") or "").strip().replace("\\", "/")
    if entry_rel:
        cand = (factory_dir / entry_rel).parent
        if cand.is_dir():
            return cand
    tid = str(task.get("id") or "").strip()
    if tid:
        cand = factory_dir / "projects" / tid
        if cand.is_dir():
            return cand
    return None


def _enrich_config_for_ui(cfg: dict[str, Any], factory_dir: Optional[Path] = None) -> dict[str, Any]:
    out = dict(cfg)
    rep_utc = str(cfg.get("daily_report_utc") or "12:00")
    out["daily_report_shanghai"] = utc_to_shanghai_hm(rep_utc)
    enriched_tasks: list[dict[str, Any]] = []
    for t in cfg.get("tasks", []):
        item = dict(t)
        item["shanghai_time"] = utc_to_shanghai_hm(str(t.get("utc_time") or ""))
        detected_tags: list[str] = []
        if factory_dir is not None:
            item["cli_profile"] = inspect_project_cli(factory_dir, item)
            proxy_prof = inspect_project_proxy(factory_dir, item)
            item["proxy_profile"] = proxy_prof
            item["proxy_mode"] = proxy_prof["mode"]
            proj_dir = _resolve_task_project_dir(factory_dir, item)
            if proj_dir is not None:
                detected_tags = detect_project_tags(proj_dir)
        else:
            item["proxy_mode"] = "local_pool"
        item["detected_tags"] = detected_tags
        if "tags" in item and isinstance(item["tags"], list):
            item["tags_source"] = "manual"
            item["effective_tags"] = list(item["tags"])
        else:
            item["tags_source"] = "auto"
            item["effective_tags"] = list(detected_tags)
        enriched_tasks.append(item)
    out["tasks"] = enriched_tasks
    return out


def _extract_busy_tasks_from_msg(msg: str) -> list[str]:
    text = str(msg or "")
    m = re.search(r"存在活跃任务正在运行\s*\(", text)
    if not m:
        return []
    start = m.end()
    depth = 1
    end = -1
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    inner = text[start:end] if end > start else text[start:].split("，", 1)[0]
    return [x.strip() for x in inner.split(",") if x.strip()]


def _format_deploy_scope(only_projects: list[str]) -> str:
    return f"仅项目: {', '.join(only_projects)}" if only_projects else "全量全部项目"


class DeployCoordinator:
    """
    Windows Web 面板的权威同步状态机、逐项目代码差异缓存与「空闲自动同步队列」守护：
    1. 以服务端为唯一事实源，彻底杜绝前端定时器覆盖已完成状态或页面刷新卡在同步中的问题；
    2. 缓存并按需计算本地 vs Mac 当前版本的逐项目源码 SHA-256 差异，避免重复同步；
    3. 当 Mac 有任务在跑时支持一键加入等待队列（支持多次追加自动合并去重），检测到 Mac 空闲后自动完成原子同步。
    """

    def __init__(
        self,
        factory_dir: Path,
        conn_path: Path,
        yaml_path: Path,
        op_lock: threading.Lock,
        *,
        overview_fetcher: Optional[Callable[..., dict[str, Any]]] = None,
        fingerprints_fetcher: Optional[Callable[..., dict[str, Any]]] = None,
        deploy_runner: Optional[Callable[..., mac_deploy.DeployResult]] = None,
        queue_poll_interval: float = 10.0,
        diff_cache_ttl: float = 20.0,
    ) -> None:
        self.factory_dir = Path(factory_dir).resolve()
        self.conn_path = Path(conn_path)
        self.yaml_path = Path(yaml_path)
        self.op_lock = op_lock
        self._overview_fetcher = overview_fetcher or fetch_mac_overview
        self._fingerprints_fetcher = fingerprints_fetcher or fetch_mac_code_fingerprints
        self._deploy_runner = deploy_runner or mac_deploy.deploy
        self._queue_poll_interval = max(0.05, float(queue_poll_interval))
        self._diff_cache_ttl = max(1.0, float(diff_cache_ttl))

        self.state_file = self.factory_dir / ".runtime" / "panel_deploy_state.json"
        self._state_lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        self._state: dict[str, Any] = self._load_persisted_state()
        self._diff_cache: Optional[dict[str, Any]] = None
        self._diff_cache_ts: float = 0.0
        self._last_seen_release: Optional[str] = None

        self._watcher = threading.Thread(
            target=self._queue_watch_loop,
            name="af-panel-deploy-queue",
            daemon=True,
        )
        self._watcher.start()

    def _default_state(self) -> dict[str, Any]:
        return {
            "status": "idle",  # idle | running | queued | done | error
            "phase": "",
            "phase_step": 0,
            "phase_total": 3,
            "only": [],
            "scope_text": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "elapsed_sec": 0.0,
            "release_id": "",
            "exit_code": 0,
            "busy_blocked": False,
            "busy_tasks": [],
            "message": "",
            "triggered_by": "manual",
            "queue": {
                "active": False,
                "full_all": False,
                "projects": [],
                "queued_at": 0.0,
                "last_check_at": 0.0,
                "waiting_tasks": [],
            },
            "project_history": {},
        }

    def _load_persisted_state(self) -> dict[str, Any]:
        base = self._default_state()
        if not self.state_file.is_file():
            return base
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return base
            for k in (
                "status",
                "phase",
                "phase_step",
                "phase_total",
                "only",
                "scope_text",
                "started_at",
                "finished_at",
                "elapsed_sec",
                "release_id",
                "exit_code",
                "busy_blocked",
                "busy_tasks",
                "message",
                "triggered_by",
            ):
                if k in raw:
                    base[k] = raw[k]
            if isinstance(raw.get("queue"), dict):
                base["queue"].update(raw["queue"])
            if isinstance(raw.get("project_history"), dict):
                base["project_history"] = raw["project_history"]
            # 重启面板后，不可能仍有上次残留的 running 线程；自动复位防永久卡在同步中
            if base["status"] == "running":
                base["status"] = "queued" if base["queue"].get("active") else "idle"
                base["phase"] = ""
            # 超过 12 小时的历史 done/error 横幅不再自动弹出，但保留 project_history 与有效排队
            fin = float(base.get("finished_at") or 0.0)
            if base["status"] in ("done", "error") and fin > 0 and (time.time() - fin) > 12 * 3600:
                base["status"] = "queued" if base["queue"].get("active") else "idle"
            return base
        except Exception:
            return base

    def _save_state_locked(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(f".{self.state_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._watcher.is_alive():
            self._watcher.join(timeout=1.5)

    def invalidate_diff_cache(self) -> None:
        with self._state_lock:
            self._diff_cache = None
            self._diff_cache_ts = 0.0

    def _list_enabled_and_inactive_projects(self) -> tuple[list[str], list[str]]:
        """返回面板中 `(启用且未归档的项目ID列表, 停用或归档的项目ID列表)`。"""
        enabled_ids: list[str] = []
        inactive_ids: list[str] = []
        try:
            cfg = load_projects_config(self.yaml_path)
            for t in cfg.get("tasks") or []:
                tid = str(t.get("id") or "").strip()
                if not tid:
                    continue
                if bool(t.get("enabled", True)) and not bool(t.get("archived", False)):
                    enabled_ids.append(tid)
                else:
                    inactive_ids.append(tid)
        except Exception:
            pass
        return enabled_ids, inactive_ids

    def _resolve_active_sync_targets(self, only_projects: list[str]) -> tuple[list[str], bool, str]:
        """
        将待同步/待排队目标严格收敛到「面板中处于启用状态（未停用、未归档、未移除）」的项目。
        返回 `(effective_only, is_all_enabled, scope_text)`；若无有效启用项目则抛出 ValueError。
        """
        enabled_ids, _ = self._list_enabled_and_inactive_projects()
        enabled_map = {pid.lower(): pid for pid in enabled_ids}
        clean_only = [str(x).strip() for x in (only_projects or []) if str(x).strip()]

        if not clean_only:
            if not enabled_ids:
                raise ValueError("面板当前没有处于启用状态的项目，无需同步（已停用/已移除项目不再同步）")
            return list(enabled_ids), True, f"全部启用项目 ({len(enabled_ids)} 个)"

        filtered: list[str] = []
        skipped: list[str] = []
        for pid in clean_only:
            canon = enabled_map.get(pid.lower())
            if canon:
                if canon not in filtered:
                    filtered.append(canon)
            else:
                skipped.append(pid)

        if not filtered:
            raise ValueError(
                f"所选项目 ({', '.join(skipped)}) 均已停用、归档或从面板移除，不再同步；如需同步请先在面板启用"
            )
        return filtered, False, _format_deploy_scope(filtered)

    def on_tasks_changed(self) -> None:
        """项目增删改/启停/归档后立即失效代码差异缓存，并从空闲队列自动剔除已停用/已移除项目。"""
        enabled_ids, _ = self._list_enabled_and_inactive_projects()
        enabled_set = set(enabled_ids)
        with self._state_lock:
            self._diff_cache = None
            self._diff_cache_ts = 0.0
            q = self._state["queue"]
            if q.get("active"):
                if q.get("full_all"):
                    if not enabled_ids:
                        q["active"] = False
                        q["full_all"] = False
                        q["projects"] = []
                        q["queued_at"] = 0.0
                        q["waiting_tasks"] = []
                        if self._state["status"] == "queued":
                            self._state["status"] = "idle"
                            self._state["phase"] = ""
                            self._state["message"] = ""
                else:
                    kept = [p for p in (q.get("projects") or []) if p in enabled_set]
                    q["projects"] = kept
                    if not kept:
                        q["active"] = False
                        q["queued_at"] = 0.0
                        q["waiting_tasks"] = []
                        if self._state["status"] == "queued":
                            self._state["status"] = "idle"
                            self._state["phase"] = ""
                            self._state["message"] = ""
                    elif self._state["status"] == "queued":
                        self._state["only"] = list(kept)
                        self._state["scope_text"] = _format_deploy_scope(kept)
                        self._state["message"] = f"已预约空闲自动同步（{self._state['scope_text']}），任务结束后将自动发版"
                self._save_state_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            snap = json.loads(json.dumps(self._state, ensure_ascii=False))
            if snap["status"] == "running" and snap.get("started_at"):
                snap["elapsed_sec"] = round(max(0.0, time.time() - float(snap["started_at"])), 1)
            return snap

    def _set_stage(self, step: int, total: int, phase: str) -> None:
        with self._state_lock:
            if self._state["status"] == "running":
                self._state["phase_step"] = int(step)
                self._state["phase_total"] = int(total)
                self._state["phase"] = str(phase)

    def observe_overview(self, ov: dict[str, Any]) -> None:
        """在拉取 /api/mac/overview 时联动更新排队状态与代码差异缓存失效。"""
        if not isinstance(ov, dict) or not ov.get("online"):
            return
        cur_rel = str(ov.get("current_release") or "").strip()
        active_list = ov.get("active_tasks")
        if not isinstance(active_list, list):
            active_list = [ov["active_task"]] if ov.get("active_task") else []
        waiting_names = [
            f"{a.get('task_id') or '?'}(PID={a.get('pid') or '?'})"
            for a in active_list
            if isinstance(a, dict)
        ]

        should_wake = False
        with self._state_lock:
            if cur_rel and self._last_seen_release is not None and cur_rel != self._last_seen_release:
                self._diff_cache = None
                self._diff_cache_ts = 0.0
            if cur_rel:
                self._last_seen_release = cur_rel

            q = self._state["queue"]
            if q.get("active"):
                q["last_check_at"] = time.time()
                q["waiting_tasks"] = waiting_names
                if not waiting_names and self._state["status"] != "running":
                    should_wake = True
        if should_wake:
            self._wake_event.set()

    def enqueue_when_idle(self, only_projects: list[str], *, waiting_tasks: Optional[list[str]] = None) -> dict[str, Any]:
        """将已启用项目加入「等 Mac 任务结束自动同步」队列（自动过滤停用/移除项目、合并去重并持久化）。"""
        effective_only, is_all_enabled, resolved_scope = self._resolve_active_sync_targets(only_projects)
        now = time.time()
        with self._state_lock:
            q = self._state["queue"]
            if is_all_enabled:
                q["full_all"] = True
                q["projects"] = []
            else:
                if not q.get("full_all"):
                    merged = list(q.get("projects") or [])
                    for pid in effective_only:
                        if pid not in merged:
                            merged.append(pid)
                    q["projects"] = merged
            q["active"] = True
            if not q.get("queued_at"):
                q["queued_at"] = now
            if waiting_tasks is not None:
                q["waiting_tasks"] = list(waiting_tasks)
            q["last_check_at"] = now

            if self._state["status"] != "running":
                target_only = [] if q["full_all"] else list(q["projects"])
                self._state["status"] = "queued"
                self._state["only"] = target_only
                self._state["scope_text"] = resolved_scope if q["full_all"] else _format_deploy_scope(target_only)
                self._state["busy_blocked"] = False
                self._state["phase"] = "已加入自动同步队列，等待 Mac 运行中任务结束..."
                self._state["message"] = f"已预约空闲自动同步（{self._state['scope_text']}），任务结束后将自动发版"
            self._save_state_locked()
            snap = self.snapshot()
        self._wake_event.set()
        return snap

    def cancel_queue(self) -> dict[str, Any]:
        with self._state_lock:
            self._state["queue"] = {
                "active": False,
                "full_all": False,
                "projects": [],
                "queued_at": 0.0,
                "last_check_at": 0.0,
                "waiting_tasks": [],
            }
            if self._state["status"] == "queued":
                self._state["status"] = "idle"
                self._state["phase"] = ""
                self._state["message"] = ""
            self._save_state_locked()
            return self.snapshot()

    def dismiss_banner(self) -> dict[str, Any]:
        """用户手动关闭已完成/失败横幅，服务端同步复位为 idle（不干扰 running/queued）。"""
        with self._state_lock:
            if self._state["status"] in ("done", "error"):
                self._state["status"] = "queued" if self._state["queue"].get("active") else "idle"
                self._state["phase"] = ""
                self._state["message"] = ""
                self._state["busy_blocked"] = False
                self._save_state_locked()
            return self.snapshot()

    def _record_project_history_locked(self, only_projects: list[str], release_id: str, synced_at: float) -> None:
        hist = self._state.setdefault("project_history", {})
        targets = list(only_projects)
        if not targets:
            try:
                cfg = load_projects_config(self.yaml_path)
                targets = [str(t.get("id") or "").strip() for t in (cfg.get("tasks") or []) if t.get("id")]
            except Exception:
                targets = []
        for pid in targets:
            if pid:
                hist[pid] = {"release_id": release_id, "synced_at": synced_at}

    def _execute_deploy(
        self,
        only_projects: list[str],
        *,
        triggered_by: str = "manual",
        wait_seconds: int = 30,
        require_idle: bool = False,
    ) -> dict[str, Any]:
        clean_only, is_all_enabled, scope_text = self._resolve_active_sync_targets(only_projects)
        started_at = time.time()

        if not self._exec_lock.acquire(blocking=False):
            return {
                "ok": False,
                "busy_running": True,
                "error": "已有同步部署任务正在执行中，请等待当前同步完成",
                "deploy_state": self.snapshot(),
            }

        try:
            with self._state_lock:
                self._state.update(
                    {
                        "status": "running",
                        "phase": "正在打包源码并校验 SHA-256 清单...",
                        "phase_step": 1,
                        "phase_total": 3,
                        "only": clean_only,
                        "scope_text": scope_text,
                        "started_at": started_at,
                        "finished_at": 0.0,
                        "elapsed_sec": 0.0,
                        "release_id": "",
                        "exit_code": 0,
                        "busy_blocked": False,
                        "busy_tasks": [],
                        "message": "",
                        "triggered_by": triggered_by,
                    }
                )
                self._save_state_locked()

            conn = load_mac_connection(self.conn_path)
            with self.op_lock:
                with tempfile.TemporaryDirectory(prefix="af_panel_rel_") as tmp_dir:
                    effective_allowlist = list(conn.secret_allowlist)
                    if conn.sync_secret_files:
                        for auto_p in discover_project_secret_files(self.factory_dir, clean_only):
                            if auto_p not in effective_allowlist:
                                effective_allowlist.append(auto_p)
                    built = build_private_release(
                        factory_dir=self.factory_dir,
                        output_dir=Path(tmp_dir),
                        include_secrets=conn.sync_secret_files,
                        secret_allowlist=effective_allowlist,
                        only_projects=clean_only,
                    )
                    try:
                        res = self._deploy_runner(
                            conn,
                            built,
                            wait_seconds=wait_seconds,
                            factory_dir=self.factory_dir,
                            on_stage=self._set_stage,
                            require_idle=require_idle,
                        )
                    except TypeError:
                        try:
                            res = self._deploy_runner(
                                conn,
                                built,
                                wait_seconds=wait_seconds,
                                factory_dir=self.factory_dir,
                                on_stage=self._set_stage,
                            )
                        except TypeError:
                            # 兼容测试中未声明 on_stage / require_idle 参数的 mock runner
                            res = self._deploy_runner(
                                conn,
                                built,
                                wait_seconds=wait_seconds,
                                factory_dir=self.factory_dir,
                            )

            finished_at = time.time()
            elapsed = round(max(0.0, finished_at - started_at), 1)
            busy_tasks = _extract_busy_tasks_from_msg(res.message)
            is_busy_blocked = (not res.ok) and (int(res.exit_code or 0) == 75 or bool(busy_tasks))

            with self._state_lock:
                if res.ok:
                    self._record_project_history_locked(clean_only, res.release_id, finished_at)
                    # 清理已完成的排队项（若同步期间用户又新排队了其他项目则保留未同步部分）
                    q = self._state["queue"]
                    if q.get("active"):
                        if is_all_enabled or not clean_only:
                            q["active"] = False
                            q["full_all"] = False
                            q["projects"] = []
                            q["queued_at"] = 0.0
                            q["waiting_tasks"] = []
                        elif not q.get("full_all"):
                            rem = [p for p in (q.get("projects") or []) if p not in clean_only]
                            q["projects"] = rem
                            if not rem:
                                q["active"] = False
                                q["queued_at"] = 0.0
                                q["waiting_tasks"] = []

                    self._state.update(
                        {
                            "status": "done",
                            "phase": "同步已完成",
                            "phase_step": 3,
                            "phase_total": 3,
                            "only": clean_only,
                            "scope_text": scope_text,
                            "finished_at": finished_at,
                            "elapsed_sec": elapsed,
                            "release_id": res.release_id,
                            "exit_code": 0,
                            "busy_blocked": False,
                            "busy_tasks": [],
                            "message": res.message,
                            "triggered_by": triggered_by,
                        }
                    )
                    self._diff_cache = None
                    self._diff_cache_ts = 0.0
                elif is_busy_blocked and triggered_by == "auto_queue":
                    # 队列自动触发时碰巧新任务启动撞忙碌保护：优雅保留队列，不报红，继续等空闲
                    q = self._state["queue"]
                    q["last_check_at"] = finished_at
                    if busy_tasks:
                        q["waiting_tasks"] = busy_tasks
                    self._state.update(
                        {
                            "status": "queued",
                            "phase": "检测到新任务正在运行，继续排队等待空闲...",
                            "phase_step": 0,
                            "finished_at": finished_at,
                            "elapsed_sec": elapsed,
                            "exit_code": int(res.exit_code or 75),
                            "busy_blocked": True,
                            "busy_tasks": busy_tasks,
                            "message": res.message,
                        }
                    )
                else:
                    self._state.update(
                        {
                            "status": "error",
                            "phase": "同步未完成（Mac 有任务正在运行）" if is_busy_blocked else "同步失败",
                            "phase_step": 0,
                            "finished_at": finished_at,
                            "elapsed_sec": elapsed,
                            "release_id": res.release_id,
                            "exit_code": int(res.exit_code or 1),
                            "busy_blocked": is_busy_blocked,
                            "busy_tasks": busy_tasks,
                            "message": res.message,
                            "triggered_by": triggered_by,
                        }
                    )
                self._save_state_locked()
                snap = self.snapshot()

            return {
                "ok": res.ok,
                "release_id": res.release_id,
                "only": clean_only,
                "message": res.message,
                "exit_code": res.exit_code,
                "busy_blocked": is_busy_blocked,
                "busy_tasks": busy_tasks,
                "deploy_state": snap,
            }
        except Exception as exc:
            finished_at = time.time()
            elapsed = round(max(0.0, finished_at - started_at), 1)
            with self._state_lock:
                self._state.update(
                    {
                        "status": "error",
                        "phase": "同步异常",
                        "phase_step": 0,
                        "finished_at": finished_at,
                        "elapsed_sec": elapsed,
                        "exit_code": 1,
                        "busy_blocked": False,
                        "busy_tasks": [],
                        "message": str(exc),
                        "triggered_by": triggered_by,
                    }
                )
                self._save_state_locked()
                snap = self.snapshot()
            return {
                "ok": False,
                "release_id": "",
                "only": clean_only,
                "message": str(exc),
                "error": str(exc),
                "exit_code": 1,
                "busy_blocked": False,
                "busy_tasks": [],
                "deploy_state": snap,
            }
        finally:
            self._exec_lock.release()
            # 如果还有新追加的排队项，立即唤醒检测循环
            with self._state_lock:
                if self._state["queue"].get("active"):
                    self._wake_event.set()

    def start_async_deploy(
        self,
        only_projects: list[str],
        *,
        wait_seconds: int = 30,
        require_idle: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        clean_only, is_all_enabled, scope_text = self._resolve_active_sync_targets(only_projects)
        with self._state_lock:
            if self._state["status"] == "running":
                return False, {
                    "ok": False,
                    "error": "已有同步部署任务正在执行中，请等待完成",
                    "deploy_state": self.snapshot(),
                }
            # 预先切入 running 状态，避免前端立即轮询时看到旧状态
            self._state.update(
                {
                    "status": "running",
                    "phase": "准备启动同步任务...",
                    "phase_step": 1,
                    "phase_total": 3,
                    "only": [] if is_all_enabled else clean_only,
                    "scope_text": scope_text,
                    "started_at": time.time(),
                    "finished_at": 0.0,
                    "elapsed_sec": 0.0,
                    "release_id": "",
                    "exit_code": 0,
                    "busy_blocked": False,
                    "busy_tasks": [],
                    "message": "",
                    "triggered_by": "manual",
                }
            )
            self._save_state_locked()
            snap = self.snapshot()

        th = threading.Thread(
            target=self._execute_deploy,
            args=([] if is_all_enabled else clean_only,),
            kwargs={"triggered_by": "manual", "wait_seconds": wait_seconds, "require_idle": require_idle},
            name="af-panel-deploy-worker",
            daemon=True,
        )
        th.start()
        return True, {"ok": True, "accepted": True, "deploy_state": snap}

    def run_sync_deploy(
        self,
        only_projects: list[str],
        *,
        wait_seconds: int = 30,
        require_idle: bool = False,
    ) -> dict[str, Any]:
        return self._execute_deploy(
            only_projects,
            triggered_by="manual",
            wait_seconds=wait_seconds,
            require_idle=require_idle,
        )

    def _queue_watch_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._state_lock:
                q_active = bool(self._state["queue"].get("active"))
                is_running = self._state["status"] == "running"
            if not q_active or is_running:
                self._wake_event.wait(timeout=self._queue_poll_interval)
                self._wake_event.clear()
                continue

            if not self.conn_path.is_file():
                self._wake_event.wait(timeout=self._queue_poll_interval)
                self._wake_event.clear()
                continue

            try:
                conn = load_mac_connection(self.conn_path)
                ov = self._overview_fetcher(conn)
            except Exception:
                ov = {"online": False}

            if not isinstance(ov, dict) or not ov.get("online"):
                with self._state_lock:
                    if self._state["queue"].get("active"):
                        self._state["queue"]["last_check_at"] = time.time()
                self._wake_event.wait(timeout=self._queue_poll_interval)
                self._wake_event.clear()
                continue

            active_list = ov.get("active_tasks")
            if not isinstance(active_list, list):
                active_list = [ov["active_task"]] if ov.get("active_task") else []
            waiting_names = [
                f"{a.get('task_id') or '?'}(PID={a.get('pid') or '?'})"
                for a in active_list
                if isinstance(a, dict)
            ]

            target_only: Optional[list[str]] = None
            with self._state_lock:
                q = self._state["queue"]
                if not q.get("active"):
                    continue
                q["last_check_at"] = time.time()
                q["waiting_tasks"] = waiting_names
                if not waiting_names and self._state["status"] != "running":
                    target_only = [] if q.get("full_all") else list(q.get("projects") or [])
                self._save_state_locked()

            if target_only is not None:
                self._execute_deploy(target_only, triggered_by="auto_queue", wait_seconds=15)
                continue

            self._wake_event.wait(timeout=self._queue_poll_interval)
            self._wake_event.clear()

    def get_code_diff(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """获取本地与 Mac 当前版本的逐项目代码差异（带短缓存，同步完成自动失效）。"""
        now = time.time()
        with self._state_lock:
            if (
                not force_refresh
                and self._diff_cache is not None
                and (now - self._diff_cache_ts) < self._diff_cache_ttl
            ):
                return json.loads(json.dumps(self._diff_cache, ensure_ascii=False))

        if not self.conn_path.is_file():
            return {
                "ok": True,
                "available": False,
                "in_sync": True,
                "changed_projects": [],
                "projects": {},
                "core": {"changed": False, "changed_count": 0, "sample_files": []},
                "error": "尚未配置 mac_connection.json",
                "checked_at": now,
            }

        try:
            conn = load_mac_connection(self.conn_path)
            remote_res = self._fingerprints_fetcher(conn)
        except Exception as exc:
            return {
                "ok": True,
                "available": False,
                "in_sync": False,
                "changed_projects": [],
                "projects": {},
                "core": {"changed": False, "changed_count": 0, "sample_files": []},
                "error": str(exc),
                "checked_at": now,
            }

        if not isinstance(remote_res, dict) or not remote_res.get("ok") or not isinstance(remote_res.get("files"), dict):
            return {
                "ok": True,
                "available": False,
                "in_sync": False,
                "changed_projects": [],
                "projects": {},
                "core": {"changed": False, "changed_count": 0, "sample_files": []},
                "error": (remote_res or {}).get("error") or "无法获取 Mac 代码指纹",
                "checked_at": now,
            }

        # 仅扫描面板中处于「启用且未归档」状态的项目（停用、归档与已移除目录不再扫描）
        enabled_ids, inactive_ids = self._list_enabled_and_inactive_projects()
        preserved_map: dict[str, list[str]] = {}
        for pid in enabled_ids:
            meta_p = self.factory_dir / "projects" / pid / ".autofactory_project"
            if meta_p.is_file():
                try:
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    if isinstance(meta, dict) and isinstance(meta.get("preserve_base_files"), list):
                        preserved_map[pid] = [str(x) for x in meta["preserve_base_files"] if str(x).strip()]
                except Exception:
                    pass
        local_map = compute_local_code_fingerprints(self.factory_dir, only_projects=enabled_ids)
        diff = diff_code_fingerprints(
            local_map,
            remote_res["files"],
            registered_projects=enabled_ids,
            preserved_project_files=preserved_map,
        )
        with self._state_lock:
            hist = dict(self._state.get("project_history") or {})
        for pid, pinfo in diff.get("projects", {}).items():
            h = hist.get(pid)
            if isinstance(h, dict):
                pinfo["last_synced_at"] = h.get("synced_at")
                pinfo["last_release_id"] = h.get("release_id")

        payload = {
            "ok": True,
            "remote_release_id": remote_res.get("release_id") or "",
            "checked_at": time.time(),
            "enabled_projects": enabled_ids,
            "skipped_inactive_projects": inactive_ids,
            **diff,
        }
        with self._state_lock:
            self._diff_cache = payload
            self._diff_cache_ts = payload["checked_at"]
        return json.loads(json.dumps(payload, ensure_ascii=False))


class ClientLifecycleManager:
    """
    管理浏览器监控面板标签页的活跃心跳与自动退出生命周期：
    - 每个打开的监控面板标签页会周期发送 /api/panel/heartbeat，并在关闭时通过 sendBeacon 发送 /api/panel/client-leave；
    - 仅在 auto_exit_on_close=True 且全部标签页关闭超过 close_grace_seconds（避开 F5 刷新）后触发自动退出；
    - 心跳超时兜底默认 90s（兼容 Chrome/Edge 后台标签页定时器节流，防止切去别的标签页时被误杀）；
    - 若此时存在正在进行的同步任务或排队中的空闲自动同步队列（can_exit_check 返回 False），会延后退出直到同步/队列完成。
    """

    def __init__(
        self,
        *,
        auto_exit_on_close: bool = False,
        close_grace_seconds: float = 5.0,
        heartbeat_timeout_seconds: float = 90.0,
        initial_connect_timeout_seconds: float = 45.0,
        poll_interval_seconds: float = 0.5,
        can_exit_check: Optional[Callable[[], bool]] = None,
        on_auto_exit: Optional[Callable[[], None]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._auto_exit = bool(auto_exit_on_close)
        self._close_grace = max(0.05, float(close_grace_seconds))
        self._heartbeat_timeout = max(0.2, float(heartbeat_timeout_seconds))
        self._initial_timeout = max(0.2, float(initial_connect_timeout_seconds))
        self._poll_interval = max(0.05, float(poll_interval_seconds))
        self._can_exit_check = can_exit_check
        self._on_auto_exit = on_auto_exit

        self._started_at = time.monotonic()
        self._clients: dict[str, float] = {}
        self._ever_connected = False
        self._empty_since: Optional[float] = None
        self._exit_triggered = False

        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._watch_loop, name="panel-lifecycle-guard", daemon=True)
        self._thread.start()

    def set_on_auto_exit(self, cb: Callable[[], None]) -> None:
        with self._lock:
            self._on_auto_exit = cb

    def enable_auto_exit(self, enabled: bool = True) -> dict[str, Any]:
        with self._lock:
            self._auto_exit = bool(enabled)
            if self._auto_exit:
                now = time.monotonic()
                self._prune_stale_locked(now)
                if not self._clients:
                    # 复用旧实例打开新标签页时，给新浏览器完整的初始连接宽限窗口，防止沿用旧 _empty_since 瞬间自杀
                    self._ever_connected = False
                    self._empty_since = None
                    self._started_at = now
        return self.snapshot()

    def touch(self, client_id: str) -> dict[str, Any]:
        cid = str(client_id or "").strip() or "default"
        now = time.monotonic()
        with self._lock:
            self._clients[cid] = now
            self._ever_connected = True
            self._empty_since = None
        return self.snapshot()

    def leave(self, client_id: str) -> dict[str, Any]:
        cid = str(client_id or "").strip()
        now = time.monotonic()
        with self._lock:
            if cid:
                self._clients.pop(cid, None)
            if self._ever_connected and not self._clients and self._empty_since is None:
                self._empty_since = now
        return self.snapshot()

    def _prune_stale_locked(self, now: float) -> None:
        had_clients = bool(self._clients)
        expired = [cid for cid, ts in self._clients.items() if (now - ts) > self._heartbeat_timeout]
        for cid in expired:
            self._clients.pop(cid, None)
        if had_clients and not self._clients and self._empty_since is None:
            self._empty_since = now

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            idle_sec = round(max(0.0, now - self._empty_since), 2) if self._empty_since is not None else 0.0
            return {
                "auto_exit_on_close": self._auto_exit,
                "active_clients": len(self._clients),
                "ever_connected": self._ever_connected,
                "idle_seconds": idle_sec,
                "close_grace_seconds": self._close_grace,
                "exit_triggered": self._exit_triggered,
            }

    def _should_exit_now(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._exit_triggered or not self._auto_exit:
                return False
            self._prune_stale_locked(now)
            if self._clients:
                return False
            ready = False
            if self._ever_connected:
                if self._empty_since is not None and (now - self._empty_since) >= self._close_grace:
                    ready = True
            else:
                if (now - self._started_at) >= self._initial_timeout:
                    ready = True
        if not ready:
            return False
        if self._can_exit_check is not None:
            try:
                if not self._can_exit_check():
                    return False
            except Exception:
                return False
        with self._lock:
            # 二次核验：防止在 can_exit_check 期间有新浏览器连入
            self._prune_stale_locked(time.monotonic())
            if self._clients or self._exit_triggered or not self._auto_exit:
                return False
            self._exit_triggered = True
            return True

    def _watch_loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            if not self._should_exit_now():
                continue
            cb = None
            with self._lock:
                cb = self._on_auto_exit
            if cb is not None:
                try:
                    cb()
                except Exception:
                    pass
            return

    def stop(self) -> None:
        self._stop_event.set()


def _resolve_mac_share_dir(factory_dir: Path) -> Optional[Path]:
    """解析可选的远端 Mac 共享挂载目录（优先环境变量 AUTO_FACTORY_MAC_SHARE_DIR，不硬编码个人盘符）。"""
    env_dir = os.environ.get("AUTO_FACTORY_MAC_SHARE_DIR", "").strip()
    if env_dir:
        cand = Path(env_dir).expanduser()
        try:
            if cand.is_dir():
                return cand
        except OSError:
            return None
    if os.name == "nt" and Path(factory_dir).resolve() == FACTORY_DIR.resolve():
        default_win_share = Path("M:/")
        try:
            if default_win_share.is_dir():
                return default_win_share
        except OSError:
            return None
    return None


def _read_proxy_pool_status(factory_dir: Path) -> dict[str, Any]:
    """只读读取代理池活端口快照（优先自定义环境变量与 Mac 共享目录，回退本地快照）。"""
    resolved = Path(factory_dir).resolve()
    candidates: list[tuple[Path, str]] = []
    env_snap = os.environ.get("AUTO_FACTORY_PROXY_SNAPSHOT", "").strip()
    if env_snap:
        candidates.append((Path(env_snap).expanduser(), "自定义快照"))
    mac_share = _resolve_mac_share_dir(resolved)
    if mac_share is not None:
        candidates.append((mac_share / "live_clash_ports.json", "Mac 共享代理池"))
    candidates.append((resolved / "shared" / "live_clash_ports.json", "共享代理池"))
    candidates.append((resolved / "live_clash_ports.json", "本机代理池"))

    snap_path: Optional[Path] = None
    location = ""
    for cand, loc in candidates:
        try:
            if cand.is_file():
                snap_path = cand.resolve()
                location = loc
                break
        except OSError:
            continue

    if snap_path is None:
        return {
            "ok": True,
            "available": False,
            "live_count": 0,
            "total_listeners": 0,
            "port_range": "",
            "median_latency_ms": None,
            "unique_ip_count": None,
            "subnet_24_count": None,
            "updated_at": "",
            "source": "",
            "location": "",
        }

    try:
        raw = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "ok": True,
            "available": False,
            "live_count": 0,
            "total_listeners": 0,
            "port_range": "",
            "median_latency_ms": None,
            "unique_ip_count": None,
            "subnet_24_count": None,
            "updated_at": "",
            "source": "",
            "location": location,
            "error": f"快照解析失败: {exc}",
        }

    ports = [int(p) for p in (raw.get("ports") or []) if str(p).isdigit()]
    port_range = f"{min(ports)}–{max(ports)}" if ports else ""
    lat_map = raw.get("latency_ms") if isinstance(raw.get("latency_ms"), dict) else {}
    lat_vals = [float(v) for v in lat_map.values() if isinstance(v, (int, float))]
    median_ms = round(statistics.median(lat_vals), 1) if lat_vals else None
    unique_ip_count = raw.get("unique_ip_count") if isinstance(raw.get("unique_ip_count"), int) else None
    subnet_24_count = raw.get("subnet_24_count") if isinstance(raw.get("subnet_24_count"), int) else None

    return {
        "ok": True,
        "available": True,
        "live_count": int(raw.get("live_count") or len(ports)),
        "total_listeners": int(raw.get("total_listeners") or len(ports)),
        "port_range": port_range,
        "median_latency_ms": median_ms,
        "unique_ip_count": unique_ip_count,
        "subnet_24_count": subnet_24_count,
        "updated_at": str(raw.get("updated_at") or ""),
        "source": str(raw.get("source") or "mihomo-pool"),
        "location": location,
    }


def _read_task_accounts_best_source(
    factory_dir: Path,
    task_id: str,
    target_date: str,
    *,
    is_today: bool,
    conn_path: Path,
) -> dict[str, Any]:
    """优先从 Mac 共享目录（AUTO_FACTORY_MAC_SHARE_DIR）读取脱敏账号台账，缺失时平滑回退本地目录。"""
    resolved = Path(factory_dir).resolve()
    mac_share = _resolve_mac_share_dir(resolved)
    if mac_share is not None:
        try:
            if (mac_share / "projects").is_dir():
                acct_m = read_sanitized_daily_accounts(mac_share, task_id, target_date, is_today=is_today)
                if acct_m.get("available"):
                    acct_m["data_origin"] = "mac_shared"
                    return acct_m
        except OSError:
            pass
    acct_local = read_sanitized_daily_accounts(resolved, task_id, target_date, is_today=is_today)
    acct_local["data_origin"] = "local" if acct_local.get("available") else "none"
    return acct_local


def make_panel_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    factory_dir: Path = FACTORY_DIR,
    *,
    coordinator_kwargs: Optional[dict[str, Any]] = None,
    lifecycle_kwargs: Optional[dict[str, Any]] = None,
    gas_summary_fetcher: Optional[Callable[[Any], dict[str, Any]]] = None,
    gas_estimator_kwargs: Optional[dict[str, Any]] = None,
) -> ThreadingHTTPServer:
    """构建 Windows 本地管理控制台 ThreadingHTTPServer（线程安全、可测试）。"""
    resolved_dir = Path(factory_dir).resolve()
    yaml_path = resolved_dir / "projects.yaml"
    conn_path = resolved_dir / "mac_connection.json"
    html_path = resolved_dir / "web" / "panel.html"
    op_lock = threading.Lock()
    gas_lock = threading.Lock()
    gas_fetch_lock = threading.Lock()
    gas_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    gas_fetcher = gas_summary_fetcher or fetch_mac_gas_summary
    gas_est_opts = dict(gas_estimator_kwargs or {})
    gas_est_cache_path = resolved_dir / ".runtime" / "gas_estimate_cache.json"
    coordinator = DeployCoordinator(
        resolved_dir,
        conn_path,
        yaml_path,
        op_lock,
        **(coordinator_kwargs or {}),
    )
    lc_opts = dict(lifecycle_kwargs or {})
    lc_opts.setdefault(
        "can_exit_check",
        lambda: coordinator.snapshot().get("status") not in ("running", "queued"),
    )
    lifecycle = ClientLifecycleManager(**lc_opts)

    class PanelHandler(BaseHTTPRequestHandler):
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

        def _read_json_body(self, required: bool = False) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                length = int(raw_len) if raw_len else 0
            except ValueError as exc:
                raise ValueError("无效的 Content-Length") from exc
            if length < 0 or length > 1024 * 1024:
                raise ValueError("请求体大小超出限制")
            if length == 0:
                if required:
                    raise ValueError("请求体不能为空")
                return {}
            raw_bytes = self.rfile.read(length)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"JSON 解析失败: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON 根节点必须是对象")
            return parsed

        def _conn_info(self) -> Optional[dict[str, Any]]:
            if not conn_path.is_file():
                return None
            try:
                c = load_mac_connection(conn_path)
                return {
                    "host": c.host,
                    "user": c.user,
                    "port": c.port,
                    "root_dir": c.root_dir,
                    "monitor_url": f"http://{c.host}:8766",
                    "mobile_hub_url": os.environ.get("AUTO_FACTORY_HUB_URL", "").strip() or f"http://{c.host}:8765",
                }
            except Exception as exc:
                return {"error": str(exc)}

        def _try_hot_sync_yaml(self) -> dict[str, Any]:
            """若已配置 mac_connection.json，保存本地排期后自动尝试秒级热同步 projects.yaml 到 Mac。"""
            if not conn_path.is_file() or not yaml_path.is_file():
                return {"ok": False, "synced": False, "message": "未配置 Mac 连接"}
            try:
                conn = load_mac_connection(conn_path)
                yaml_text = yaml_path.read_text(encoding="utf-8")
                return sync_projects_yaml_to_mac(conn, yaml_text)
            except Exception as exc:
                return {"ok": False, "synced": False, "message": str(exc)}

        def _try_hot_sync_proxy_mode(self, project_id: str, proxy_mode: str) -> dict[str, Any]:
            """若已配置 mac_connection.json，修改代理模式后自动热同步 Mac `shared/projects/<id>/config/proxy.json`。"""
            if not conn_path.is_file():
                return {"ok": False, "synced": False, "mode": proxy_mode, "message": "未配置 Mac 连接"}
            try:
                conn = load_mac_connection(conn_path)
                return sync_project_proxy_mode_to_mac(conn, project_id, proxy_mode)
            except Exception as exc:
                return {"ok": False, "synced": False, "mode": proxy_mode, "message": str(exc)}

        def _build_config_payload(self) -> dict[str, Any]:
            now_utc = datetime.now(timezone.utc)
            now_bj = now_utc.astimezone(timezone(timedelta(hours=8)))
            cfg = load_projects_config(yaml_path)
            suggested_utc = suggest_next_utc_slot(cfg.get("tasks", []), duration_minutes=60)
            return {
                "ok": True,
                "config": _enrich_config_for_ui(cfg, resolved_dir),
                "tag_presets": get_tag_presets(),
                "unregistered_dirs": _scan_unregistered_dirs(resolved_dir, cfg),
                "suggested_utc_time": suggested_utc,
                "suggested_shanghai_time": utc_to_shanghai_hm(suggested_utc),
                "mac_connection": self._conn_info(),
                "utc_now": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "shanghai_now": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
            }

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                target = html_path if html_path.is_file() else (FACTORY_DIR / "web" / "panel.html")
                if not target.is_file():
                    self._send_json(500, {"ok": False, "error": "未找到 web/panel.html"})
                    return
                self._send_html(target.read_bytes())
                return

            if path == "/api/panel/ping":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "app": "auto-factory-panel",
                        "pid": os.getpid(),
                        "lifecycle": lifecycle.snapshot(),
                    },
                )
                return

            if path == "/api/config":
                with op_lock:
                    try:
                        payload = self._build_config_payload()
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                self._send_json(200, payload)
                return

            if path == "/api/mac/overview":
                qs = parse_qs(parsed.query)
                report_date = (qs.get("date") or [""])[0].strip() or None
                if not conn_path.is_file():
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "online": False,
                            "error": "尚未配置 mac_connection.json",
                            "deploy_state": coordinator.snapshot(),
                        },
                    )
                    return
                try:
                    conn = load_mac_connection(conn_path)
                    ov = coordinator._overview_fetcher(conn, report_date=report_date)
                    local_text = yaml_path.read_text(encoding="utf-8") if yaml_path.is_file() else ""
                    remote_text = ov.get("remote_yaml")
                    in_sync = bool(
                        ov.get("online")
                        and isinstance(remote_text, str)
                        and local_text.replace("\r\n", "\n").strip() == remote_text.replace("\r\n", "\n").strip()
                    )
                    ov["ok"] = True
                    ov["config_in_sync"] = in_sync
                    ov["config_diff"] = (
                        {"changed_projects": [], "items": []}
                        if in_sync
                        else diff_projects_yaml(local_text, remote_text if isinstance(remote_text, str) else None)
                    )
                    ov["monitor_url"] = f"http://{conn.host}:8766"
                    coordinator.observe_overview(ov)
                    ov["deploy_state"] = coordinator.snapshot()
                    self._send_json(200, ov)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "online": False,
                            "error": str(exc),
                            "config_in_sync": False,
                            "deploy_state": coordinator.snapshot(),
                        },
                    )
                return

            if path == "/api/mac/deploy/status":
                self._send_json(200, {"ok": True, "deploy_state": coordinator.snapshot()})
                return

            if path == "/api/mac/code-diff":
                qs = parse_qs(parsed.query)
                force_refresh = (qs.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                try:
                    diff_payload = coordinator.get_code_diff(force_refresh=force_refresh)
                    self._send_json(200, diff_payload)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "available": False, "error": str(exc)})
                return

            if path == "/api/proxy-pool":
                self._send_json(200, _read_proxy_pool_status(resolved_dir))
                return

            if path == "/api/mac/gas-summary":
                qs = parse_qs(parsed.query)
                force_refresh = (qs.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                if not conn_path.is_file():
                    self._send_json(
                        200,
                        {"ok": True, "available": False, "projects": {}, "totals": {}, "error": "尚未配置 mac_connection.json"},
                    )
                    return
                with gas_fetch_lock:
                    now_ts = time.monotonic()
                    with gas_lock:
                        cached = gas_cache.get("data")
                        if not force_refresh and cached is not None and (now_ts - float(gas_cache.get("ts") or 0.0)) < 30.0:
                            self._send_json(200, cached)
                            return
                    try:
                        conn = load_mac_connection(conn_path)
                        raw_payload = gas_fetcher(conn)
                        payload = (
                            enrich_gas_summary_with_estimates(
                                raw_payload,
                                cache_path=gas_est_cache_path,
                                force_refresh=force_refresh,
                                **gas_est_opts,
                            )
                            if isinstance(raw_payload, dict)
                            else raw_payload
                        )
                        if isinstance(payload, dict) and payload.get("available"):
                            with gas_lock:
                                gas_cache["data"] = payload
                                gas_cache["ts"] = time.monotonic()
                        self._send_json(200, payload)
                    except Exception as exc:
                        self._send_json(200, {"ok": True, "available": False, "projects": {}, "totals": {}, "error": str(exc)})
                return

            if path.startswith("/api/tasks/") and path.endswith("/accounts"):
                raw_id = path[len("/api/tasks/") : -len("/accounts")].strip("/")
                if not raw_id or "/" in raw_id:
                    self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})
                    return
                tid = unquote(raw_id)
                qs = parse_qs(parsed.query)
                raw_date = (qs.get("date") or [""])[0].strip()
                try:
                    if not SAFE_TASK_ID_RE.fullmatch(tid):
                        raise ValueError(f"非法项目 ID: {tid!r}")
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        if get_task(cfg, tid) is None:
                            raise FileNotFoundError(f"未在 projects.yaml 中找到项目: {tid}")
                    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    target_date = parse_strict_date(raw_date) if raw_date else utc_today
                    is_today = target_date == utc_today
                    acct = _read_task_accounts_best_source(
                        resolved_dir,
                        tid,
                        target_date,
                        is_today=is_today,
                        conn_path=conn_path,
                    )
                    self._send_json(200, acct)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except FileNotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/logs/tail":
                qs = parse_qs(parsed.query)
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
                if not conn_path.is_file():
                    self._send_json(400, {"ok": False, "error": "尚未配置 mac_connection.json"})
                    return
                try:
                    conn = load_mac_connection(conn_path)
                    data = fetch_mac_log_tail(
                        conn,
                        rel_path,
                        lines=n_lines,
                        level=level,
                        query=query,
                        since_offset=since_offset,
                    )
                    self._send_json(200, data)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(502, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/panel/heartbeat":
                try:
                    body = self._read_json_body(required=False)
                except ValueError:
                    body = {}
                cid = str(body.get("client_id") or "").strip() or "default"
                self._send_json(200, {"ok": True, "lifecycle": lifecycle.touch(cid)})
                return

            if path == "/api/panel/client-leave":
                try:
                    body = self._read_json_body(required=False)
                except ValueError:
                    body = {}
                cid = str(body.get("client_id") or "").strip()
                self._send_json(200, {"ok": True, "lifecycle": lifecycle.leave(cid)})
                return

            if path == "/api/panel/lifecycle":
                try:
                    body = self._read_json_body(required=False)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if "auto_exit_on_close" in body:
                    snap = lifecycle.enable_auto_exit(bool(body.get("auto_exit_on_close")))
                else:
                    snap = lifecycle.snapshot()
                self._send_json(200, {"ok": True, "lifecycle": snap})
                return

            if path == "/api/tasks":
                try:
                    body = self._read_json_body(required=True)
                    raw_proxy_mode = body.get("proxy_mode")
                    proxy_mode_clean: Optional[str] = None
                    if raw_proxy_mode is not None and str(raw_proxy_mode).strip() != "":
                        proxy_mode_clean = str(raw_proxy_mode).strip().lower()
                        if proxy_mode_clean not in VALID_PROXY_MODES:
                            raise ValueError(
                                f"不支持的代理模式: {raw_proxy_mode!r}（仅支持 local_pool / dynamic / direct）"
                            )
                    utc_time = str(body.get("utc_time") or "").strip()
                    if not utc_time and body.get("shanghai_time"):
                        utc_time = shanghai_to_utc_hm(str(body.get("shanghai_time")))
                    task_dict: dict[str, Any] = {
                        "id": str(body.get("id") or "").strip(),
                        "name": str(body.get("name") or "").strip(),
                        "type": str(body.get("type") or "python").strip(),
                        "entry": str(body.get("entry") or "").strip(),
                        "args": body.get("args"),
                        "utc_time": utc_time,
                        "timeout_minutes": body.get("timeout_minutes", 60),
                        "retry": body.get("retry", 1),
                        "auto_retry_failed": body.get("auto_retry_failed", 1),
                        "enabled": body.get("enabled", True),
                        "archived": body.get("archived", False),
                    }
                    tags_mode = str(body.get("tags_mode") or "").strip().lower()
                    if tags_mode != "auto" and "tags" in body and body.get("tags") is not None:
                        raw_tags = body.get("tags")
                        if not isinstance(raw_tags, (list, str)):
                            raise ValueError("tags 字段必须为字符串列表或 null")
                        task_dict["tags"] = normalize_tags(raw_tags)
                    proxy_res: Optional[dict[str, Any]] = None
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        add_task(cfg, task_dict)
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        saved_task = get_task(cfg, task_dict["id"])
                        if proxy_mode_clean is not None and saved_task is not None:
                            proxy_res = save_project_proxy_mode(resolved_dir, saved_task, proxy_mode_clean)
                        payload = self._build_config_payload()
                    coordinator.on_tasks_changed()
                    payload["task"] = saved_task
                    if proxy_res is not None:
                        payload["proxy_update"] = proxy_res
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                        if proxy_mode_clean is not None:
                            payload["mac_proxy_sync"] = self._try_hot_sync_proxy_mode(task_dict["id"], proxy_mode_clean)
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path.startswith("/api/tasks/") and path.endswith("/toggle"):
                raw_id = path[len("/api/tasks/") : -len("/toggle")].strip("/")
                tid = unquote(raw_id)
                try:
                    body = self._read_json_body(required=False)
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        cur = get_task(cfg, tid)
                        if cur is None:
                            raise ValueError(f"未找到项目 id: '{tid}'")
                        target_enabled = bool(body["enabled"]) if "enabled" in body else not bool(cur.get("enabled", True))
                        set_task_enabled(cfg, tid, target_enabled)
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        payload = self._build_config_payload()
                    coordinator.on_tasks_changed()
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path.startswith("/api/tasks/") and path.endswith("/archive"):
                raw_id = path[len("/api/tasks/") : -len("/archive")].strip("/")
                tid = unquote(raw_id)
                try:
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        archive_task(cfg, tid)
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        payload = self._build_config_payload()
                    coordinator.on_tasks_changed()
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/deploy":
                try:
                    body = self._read_json_body(required=False)
                    raw_only = body.get("only") or []
                    if isinstance(raw_only, str):
                        only_projects = [x.strip() for x in raw_only.split(",") if x.strip()]
                    elif isinstance(raw_only, list):
                        only_projects = [str(x).strip() for x in raw_only if str(x).strip()]
                    else:
                        only_projects = []
                    async_mode = bool(body.get("async") or body.get("async_mode"))
                    wait_seconds = int(body.get("wait_seconds", 30))
                    require_idle = bool(body.get("require_idle", False))
                    if async_mode:
                        started, payload = coordinator.start_async_deploy(
                            only_projects,
                            wait_seconds=wait_seconds,
                            require_idle=require_idle,
                        )
                        self._send_json(202 if started else 409, payload)
                        return
                    res_payload = coordinator.run_sync_deploy(
                        only_projects,
                        wait_seconds=wait_seconds,
                        require_idle=require_idle,
                    )
                    status_code = 200 if res_payload.get("ok") else (409 if res_payload.get("busy_running") else 500)
                    self._send_json(status_code, res_payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/deploy/queue":
                try:
                    body = self._read_json_body(required=False)
                    raw_only = body.get("only") or []
                    if isinstance(raw_only, str):
                        only_projects = [x.strip() for x in raw_only.split(",") if x.strip()]
                    elif isinstance(raw_only, list):
                        only_projects = [str(x).strip() for x in raw_only if str(x).strip()]
                    else:
                        only_projects = []
                    waiting_tasks = body.get("waiting_tasks") if isinstance(body.get("waiting_tasks"), list) else None
                    snap = coordinator.enqueue_when_idle(only_projects, waiting_tasks=waiting_tasks)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "deploy_state": snap,
                            "message": snap.get("message") or "已加入等待队列，任务结束后将自动同步到 Mac",
                        },
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/deploy/cancel-queue":
                try:
                    snap = coordinator.cancel_queue()
                    self._send_json(200, {"ok": True, "deploy_state": snap, "message": "已取消预约空闲自动同步"})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/deploy/dismiss":
                try:
                    snap = coordinator.dismiss_banner()
                    self._send_json(200, {"ok": True, "deploy_state": snap})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/rollback":
                try:
                    conn = load_mac_connection(conn_path)
                    with op_lock:
                        res = mac_deploy.default_command_runner(
                            ssh_base_args(conn, batch_mode=True)
                            + [f"{conn.root_dir}/bin/activate_release.sh rollback --wait-seconds 30"],
                            timeout=60,
                        )
                    out = (
                        (res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else str(res.stdout or ""))
                        + "\n"
                        + (res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else str(res.stderr or ""))
                    ).strip()
                    if res.returncode == 0:
                        coordinator.invalidate_diff_cache()
                    self._send_json(200 if res.returncode == 0 else 500, {"ok": res.returncode == 0, "message": out or "执行完毕"})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/run":
                try:
                    body = self._read_json_body(required=True)
                    tid = str(body.get("id") or "").strip()
                    if not tid:
                        raise ValueError("必须指定要启动的项目 id")
                    override_args = str(body.get("override_args") or "").strip()
                    conn = load_mac_connection(conn_path)
                    status_mod = _load_status_module(FACTORY_DIR)
                    remote_cmd = status_mod.build_remote_run_command(
                        conn.root_dir, tid, background=True, override_args=override_args
                    )
                    run_extra: dict[str, Any] = {}
                    if os.name == "nt":
                        run_extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    res = subprocess.run(
                        ssh_base_args(conn, batch_mode=True) + [remote_cmd],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        **run_extra,
                    )
                    out = (res.stdout or "").strip()
                    err = (res.stderr or "").strip()
                    if res.returncode == 3:
                        self._send_json(409, {"ok": False, "error": out or err or "Mac 上已有任务正在运行中"})
                        return
                    if res.returncode == 4:
                        self._send_json(400, {"ok": False, "error": out or err or "Mac 当前版本尚未同步该项目"})
                        return
                    if res.returncode != 0:
                        self._send_json(500, {"ok": False, "error": err or out or f"启动失败 (exit={res.returncode})"})
                        return

                    meta: dict[str, str] = {}
                    for line in out.splitlines():
                        if "=" in line and not line.startswith("==="):
                            k, v = line.split("=", 1)
                            meta[k.strip()] = v.strip()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "task_id": tid,
                            "pid": meta.get("STARTED_PID", ""),
                            "process_state": meta.get("PROCESS_STATE", ""),
                            "task_log": meta.get("TASK_LOG", ""),
                            "manual_log": meta.get("MANUAL_LOG", ""),
                            "output": out,
                            "message": f"已在 Mac 后台启动 `{tid}` (PID: {meta.get('STARTED_PID', '-')})",
                        },
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mac/sync-config":
                try:
                    hs = self._try_hot_sync_yaml()
                    self._send_json(200 if hs.get("synced") else 502, hs)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "synced": False, "error": str(exc)})
                return

            if path == "/api/mac/stop":
                try:
                    body = self._read_json_body(required=False)
                    tid = str(body.get("id") or "").strip()
                    conn = load_mac_connection(conn_path)
                    res = stop_active_mac_task(conn, task_id=tid)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": f"未知接口: {path}"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/settings":
                try:
                    body = self._read_json_body(required=True)
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        if "daily_report_utc" in body and str(body["daily_report_utc"]).strip():
                            cfg["daily_report_utc"] = str(body["daily_report_utc"]).strip()
                        elif "daily_report_shanghai" in body and str(body["daily_report_shanghai"]).strip():
                            cfg["daily_report_utc"] = shanghai_to_utc_hm(str(body["daily_report_shanghai"]).strip())
                        if "webhook_url" in body:
                            cfg["webhook_url"] = str(body["webhook_url"] or "").strip()
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        payload = self._build_config_payload()
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path.startswith("/api/tasks/"):
                raw_id = path[len("/api/tasks/") :].strip("/")
                if not raw_id or "/" in raw_id:
                    self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})
                    return
                tid = unquote(raw_id)
                try:
                    body = self._read_json_body(required=True)
                    updates = dict(body)
                    tags_mode = str(updates.pop("tags_mode", "") or "").strip().lower()
                    if tags_mode == "auto":
                        updates["tags"] = None
                    elif "tags" in updates and updates.get("tags") is not None:
                        raw_tags = updates.get("tags")
                        if not isinstance(raw_tags, (list, str)):
                            raise ValueError("tags 字段必须为字符串列表或 null")
                        updates["tags"] = normalize_tags(raw_tags)
                    raw_proxy_mode = updates.pop("proxy_mode", None)
                    proxy_mode_clean: Optional[str] = None
                    if raw_proxy_mode is not None and str(raw_proxy_mode).strip() != "":
                        proxy_mode_clean = str(raw_proxy_mode).strip().lower()
                        if proxy_mode_clean not in VALID_PROXY_MODES:
                            raise ValueError(
                                f"不支持的代理模式: {raw_proxy_mode!r}（仅支持 local_pool / dynamic / direct）"
                            )
                    if (not str(updates.get("utc_time") or "").strip()) and updates.get("shanghai_time"):
                        updates["utc_time"] = shanghai_to_utc_hm(str(updates["shanghai_time"]))
                    proxy_res: Optional[dict[str, Any]] = None
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        updated = update_task(cfg, tid, updates)
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        if proxy_mode_clean is not None:
                            proxy_res = save_project_proxy_mode(resolved_dir, updated, proxy_mode_clean)
                        payload = self._build_config_payload()
                    coordinator.on_tasks_changed()
                    payload["task"] = updated
                    if proxy_res is not None:
                        payload["proxy_update"] = proxy_res
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                        if proxy_mode_clean is not None:
                            payload["mac_proxy_sync"] = self._try_hot_sync_proxy_mode(tid, proxy_mode_clean)
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": f"未知接口: {path}"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path.startswith("/api/tasks/"):
                raw_id = path[len("/api/tasks/") :].strip("/")
                if not raw_id or "/" in raw_id:
                    self._send_json(404, {"ok": False, "error": f"未知路径: {path}"})
                    return
                tid = unquote(raw_id)
                try:
                    with op_lock:
                        cfg = load_projects_config(yaml_path)
                        remove_task(cfg, tid)
                        save_projects_config(yaml_path, cfg, factory_dir=resolved_dir)
                        payload = self._build_config_payload()
                    coordinator.on_tasks_changed()
                    if conn_path.is_file():
                        payload["mac_hot_sync"] = self._try_hot_sync_yaml()
                    self._send_json(200, payload)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": f"未知接口: {path}"})

    class _PanelHTTPServer(ThreadingHTTPServer):
        deploy_coordinator = coordinator
        client_lifecycle = lifecycle

        def server_close(self) -> None:
            try:
                lifecycle.stop()
            finally:
                try:
                    coordinator.stop()
                finally:
                    super().server_close()

    server = _PanelHTTPServer((host, port), PanelHandler)
    if lc_opts.get("on_auto_exit") is None:
        def _auto_shutdown() -> None:
            print(
                f"⏹️ [{datetime.now().strftime('%H:%M:%S')}] 所有监控面板浏览器标签页已关闭，后台服务自动退出。",
                flush=True,
            )
            server.shutdown()

        lifecycle.set_on_auto_exit(_auto_shutdown)
    return server


def _probe_existing_panel(
    host: str,
    port: int,
    *,
    enable_auto_exit: bool = False,
    timeout: float = 0.8,
) -> Optional[dict[str, Any]]:
    """探测本机指定端口是否已有 Auto-Factory 监控面板在运行，防止重复多开进程。"""
    base = f"http://{host}:{port}"
    try:
        req = Request(f"{base}/api/panel/ping", method="GET")
        with urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict) or data.get("app") != "auto-factory-panel":
                return None
    except (URLError, OSError, ValueError, TimeoutError):
        return None

    if enable_auto_exit:
        try:
            body = json.dumps({"auto_exit_on_close": True}).encode("utf-8")
            req2 = Request(
                f"{base}/api/panel/lifecycle",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req2, timeout=timeout) as _:
                pass
        except (URLError, OSError, TimeoutError):
            pass
    return data


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Auto-Factory Windows 本地 Web 管理控制台")
    parser.add_argument("--host", default="127.0.0.1", help="绑定监听地址（默认 127.0.0.1 本机）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--factory-dir", type=Path, default=FACTORY_DIR, help="Auto-Factory 根目录")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    parser.add_argument(
        "--auto-exit-on-close",
        action="store_true",
        help="关闭全部监控面板浏览器标签页后自动退出后台进程（防残留与多开）",
    )
    parser.add_argument(
        "--close-grace",
        type=float,
        default=5.0,
        help="浏览器关闭后延迟退出宽限秒数（默认 5.0，防止 F5 刷新误退）",
    )
    parser.add_argument(
        "--headless-log",
        action="store_true",
        help="无窗口静默运行并将日志写入 .runtime/panel_server.log",
    )
    args = parser.parse_args(argv)
    _configure_utf8(args.factory_dir, headless_log=args.headless_log)

    url = f"http://{args.host}:{args.port}/"

    # 单实例检测：如果已有监控面板服务在运行，直接打开浏览器复用已有实例并退出
    existing = _probe_existing_panel(
        args.host,
        args.port,
        enable_auto_exit=args.auto_exit_on_close,
    )
    if existing is not None:
        print(f"ℹ️ 监控面板已在运行 (PID={existing.get('pid')})，复用现有服务并打开页面: {url}", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    try:
        srv = make_panel_server(
            args.host,
            args.port,
            args.factory_dir,
            lifecycle_kwargs={
                "auto_exit_on_close": args.auto_exit_on_close,
                "close_grace_seconds": args.close_grace,
            },
        )
    except OSError:
        # 毫秒级并发双击保护：端口刚被另一个同时启动的实例占住时，二次探测并直接复用
        existing2 = _probe_existing_panel(
            args.host,
            args.port,
            enable_auto_exit=args.auto_exit_on_close,
            timeout=1.5,
        )
        if existing2 is not None:
            if not args.no_browser:
                webbrowser.open(url)
            return 0
        raise

    url = f"http://{args.host}:{srv.server_port}/"
    print("=" * 66, flush=True)
    print(" 🎛️  Auto-Factory Windows 本地管理控制台已启动", flush=True)
    print(f" 🌐 访问地址 : {url}", flush=True)
    print(f" 📁 工作目录 : {Path(args.factory_dir).resolve()}", flush=True)
    if args.auto_exit_on_close:
        print(f" 🔄 自动退出 : 已开启（关闭所有监控面板页面 {args.close_grace:.0f}s 后自动退出）", flush=True)
    else:
        print(" 💡 提示: 请保持本窗口开启；在网页内可管理排期、同步与启停 Mac 任务 (Ctrl+C 退出)", flush=True)
    print("=" * 66, flush=True)

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹️ 管理控制台已关闭。", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
