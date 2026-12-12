# -*- coding: utf-8 -*-
"""
projects.yaml 统一配置加载、严格校验与原子持久化 API
============================================================
Windows 本地 `projects.yaml` 是唯一权威排期配置源，Mac 仅读取同步过去的不可变发布副本。
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Sequence

from factory_lib.project_tags import MAX_TAG_LENGTH, MAX_TAGS_PER_TASK, normalize_tags

DEFAULT_TIMEZONE = "UTC"
DEFAULT_DAILY_REPORT_UTC = "12:00"
SUPPORTED_TASK_TYPES = ("python", "node")
_HH_MM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")


def is_valid_hh_mm(value: Any) -> bool:
    """严格校验 HH:MM（00:00 ~ 23:59）。"""
    return isinstance(value, str) and bool(_HH_MM_RE.fullmatch(value.strip()))


def utc_to_shanghai_hm(utc_hm: str) -> str:
    """将 HH:MM 的 UTC 时间换算为 Asia/Shanghai (UTC+8) 展示字符串。"""
    if not is_valid_hh_mm(utc_hm):
        return "?"
    h_str, m_str = utc_hm.strip().split(":", 1)
    h, mm = int(h_str), int(m_str)
    bj_h = (h + 8) % 24
    cross = " (次日)" if h + 8 >= 24 else ""
    return f"{bj_h:02d}:{mm:02d}{cross}"


def shanghai_to_utc_hm(shanghai_hm: str) -> str:
    """将 Asia/Shanghai (UTC+8) 的 HH:MM 换算为标准 UTC HH:MM，格式非法时抛出 ValueError。"""
    raw = str(shanghai_hm or "").strip()
    if not is_valid_hh_mm(raw):
        raise ValueError(f"北京时间 '{shanghai_hm}' 无效，必须为严格 HH:MM (00:00~23:59)")
    h_str, m_str = raw.split(":", 1)
    h, mm = int(h_str), int(m_str)
    utc_h = (h - 8) % 24
    return f"{utc_h:02d}:{mm:02d}"


def default_args_for_type(task_type: str) -> str:
    return "--once --range all" if str(task_type).strip().lower() == "node" else "--auto --range all"


def normalize_task(raw_task: Mapping[str, Any]) -> dict[str, Any]:
    """将单条任务字典归一化为完整标准结构。"""
    if not isinstance(raw_task, Mapping):
        raise ValueError("任务条目必须是字典对象 (mapping)")
    tid = str(raw_task.get("id", "")).strip()
    raw_type = str(raw_task.get("type", "python")).strip().lower()
    if raw_type in ("py",):
        raw_type = "python"
    elif raw_type in ("js", "nodejs"):
        raw_type = "node"

    archived = bool(raw_task.get("archived", False))
    enabled = False if archived else bool(raw_task.get("enabled", True))
    default_entry = f"projects/{tid}/index.js" if raw_type == "node" else f"projects/{tid}/main.py"
    entry = str(raw_task.get("entry") or default_entry).strip().replace("\\", "/")

    raw_args = raw_task.get("args")
    args = str(raw_args).strip() if raw_args is not None and str(raw_args).strip() else default_args_for_type(raw_type)

    raw_timeout = raw_task.get("timeout_minutes", 60)
    raw_retry = raw_task.get("retry", 1)
    raw_auto_retry_failed = raw_task.get("auto_retry_failed", 1)
    raw_grace_minutes = raw_task.get("grace_minutes", 30)

    def _norm_int(val: Any) -> Any:
        if isinstance(val, bool):
            return val
        if isinstance(val, int):
            return val
        if str(val).strip().lstrip("-").isdigit():
            return int(str(val).strip())
        return val

    task_dict: dict[str, Any] = {
        "id": tid,
        "name": str(raw_task.get("name") or f"{tid} 每日自动任务").strip(),
        "enabled": enabled,
        "archived": archived,
        "type": raw_type,
        "entry": entry,
        "args": args,
        "utc_time": str(raw_task.get("utc_time", "02:00")).strip(),
        "timeout_minutes": _norm_int(raw_timeout),
        "retry": _norm_int(raw_retry),
        "auto_retry_failed": _norm_int(raw_auto_retry_failed),
        "grace_minutes": _norm_int(raw_grace_minutes),
    }
    if "tags" in raw_task and raw_task.get("tags") is not None:
        raw_tags = raw_task.get("tags")
        task_dict["tags"] = normalize_tags(raw_tags) if isinstance(raw_tags, (list, tuple, set, str)) else raw_tags
    return task_dict


def normalize_projects_config(raw_data: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """归一化整份 projects.yaml 配置字典。"""
    if raw_data is None:
        raw_data = {}
    if not isinstance(raw_data, Mapping):
        raise ValueError("projects.yaml 根节点必须是键值映射对象")

    tasks_raw = raw_data.get("tasks")
    if tasks_raw is None:
        tasks_list: list[Any] = []
    elif not isinstance(tasks_raw, list):
        raise ValueError("projects.yaml 中的 tasks 字段必须是列表")
    else:
        tasks_list = [normalize_task(item) for item in tasks_raw]

    return {
        "timezone": str(raw_data.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE,
        "daily_report_utc": str(raw_data.get("daily_report_utc") or DEFAULT_DAILY_REPORT_UTC).strip(),
        "webhook_url": str(raw_data.get("webhook_url") or "").strip(),
        "tasks": tasks_list,
    }


def _parse_inline_yaml_list(raw_val: str) -> list[str]:
    """解析单行 YAML 数组（如 `["EVM", "X"]` 或 `[EVM, X]`）。"""
    s = raw_val.strip()
    if s == "[]":
        return []
    try:
        loaded = json.loads(s)
        if isinstance(loaded, list):
            return normalize_tags(loaded)
    except Exception:
        pass
    inner = s[1:-1] if (s.startswith("[") and s.endswith("]")) else s
    parts = [p.strip().strip('"').strip("'") for p in inner.split(",")]
    return normalize_tags(parts)


def _fallback_parse_yaml(text: str) -> dict[str, Any]:
    """当 PyYAML 不可用时的轻量级兼容解析器。"""
    cfg: dict[str, Any] = {
        "timezone": DEFAULT_TIMEZONE,
        "daily_report_utc": DEFAULT_DAILY_REPORT_UTC,
        "webhook_url": "",
        "tasks": [],
    }
    current_task: Optional[dict[str, Any]] = None
    in_tags_block = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        stripped = line.strip()
        if stripped.startswith("- id:"):
            if current_task is not None:
                cfg["tasks"].append(current_task)
            val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            current_task = {"id": val}
            in_tags_block = False
        elif current_task is not None and in_tags_block and stripped.startswith("- "):
            tag_val = stripped[2:].strip().strip('"').strip("'")
            if tag_val:
                current_task.setdefault("tags", [])
                if isinstance(current_task["tags"], list):
                    current_task["tags"].append(tag_val)
        elif current_task is not None and line.startswith("  ") and ":" in stripped:
            in_tags_block = False
            k, v = stripped.split(":", 1)
            k = k.strip()
            raw_v = v.strip()
            v = raw_v.strip('"').strip("'")
            if k in ("enabled", "archived"):
                current_task[k] = v.lower() in ("true", "1", "yes")
            elif k in ("timeout_minutes", "retry", "auto_retry_failed", "grace_minutes"):
                current_task[k] = int(v) if v.lstrip("-").isdigit() else v
            elif k == "tags":
                if raw_v == "":
                    current_task["tags"] = []
                    in_tags_block = True
                else:
                    current_task["tags"] = _parse_inline_yaml_list(raw_v)
            else:
                current_task[k] = v
        elif ":" in stripped and not stripped.startswith("-"):
            in_tags_block = False
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k == "tasks" and v == "[]":
                cfg["tasks"] = []
            elif k != "tasks":
                cfg[k] = v
    if current_task is not None:
        cfg["tasks"].append(current_task)
    return cfg


def load_projects_config(path: Path) -> dict[str, Any]:
    """加载并归一化 projects.yaml；若根结构非法则抛出 ValueError。"""
    path = Path(path)
    if not path.exists():
        return normalize_projects_config({})
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return normalize_projects_config({})

    parsed: Any = None
    try:
        import yaml  # type: ignore

        parsed = yaml.safe_load(text)
    except ImportError:
        parsed = _fallback_parse_yaml(text)
    except Exception as exc:
        raise ValueError(f"YAML 解析失败 ({path}): {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, Mapping):
        raise ValueError("projects.yaml 根节点必须是映射字典，而非列表或标量")
    return normalize_projects_config(parsed)


def _is_entry_inside_projects(entry: str, factory_dir: Path) -> bool:
    """校验入口相对路径必须严格落于 <factory_dir>/projects 之下，杜绝目录穿越。"""
    if not entry or "\\" in entry:
        # 已在 normalize 中转换过，但如果直接调用 validate 传了反斜杠，先统一再审
        pass
    norm = entry.strip().replace("\\", "/")
    if not norm or norm.startswith("/") or ":" in norm:
        return False
    posix = PurePosixPath(norm)
    if posix.is_absolute() or ".." in posix.parts or "." in posix.parts:
        return False
    if not posix.parts or posix.parts[0] != "projects" or len(posix.parts) < 2:
        return False

    projects_root = (Path(factory_dir).resolve() / "projects").resolve()
    candidate = (Path(factory_dir).resolve() / Path(*posix.parts)).resolve()
    try:
        rel = candidate.relative_to(projects_root)
    except ValueError:
        return False
    return bool(rel.parts)


def validate_projects_config(data: Mapping[str, Any], factory_dir: Path) -> list[str]:
    """
    严格校验整份配置字典，返回中文错误信息列表（空列表表示全部合法）。
    检查项：重复 ID、合法类型、严格 HH:MM、正整数超时、非负整数重试、入口严格落在 projects/ 内。
    """
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return ["根节点必须是映射字典"]

    report_time = str(data.get("daily_report_utc", DEFAULT_DAILY_REPORT_UTC)).strip()
    if not is_valid_hh_mm(report_time):
        errors.append(f"daily_report_utc 时间格式无效 '{report_time}'，必须为严格 HH:MM (00:00~23:59)")

    tasks = data.get("tasks", [])
    if not isinstance(tasks, list):
        errors.append("tasks 必须是列表")
        return errors

    seen_ids: set[str] = set()
    for idx, raw in enumerate(tasks, start=1):
        if not isinstance(raw, Mapping):
            errors.append(f"第 {idx} 个任务不是有效的映射对象")
            continue
        tid = str(raw.get("id", "")).strip()
        if not tid:
            errors.append(f"第 {idx} 个任务缺少非空 id")
        elif not _SAFE_ID_RE.fullmatch(tid):
            errors.append(f"任务 id '{tid}' 包含非法字符或路径分隔符")
        elif tid in seen_ids:
            errors.append(f"任务 id '{tid}' 重复")
        else:
            seen_ids.add(tid)

        ttype = str(raw.get("type", "python")).strip().lower()
        if ttype not in SUPPORTED_TASK_TYPES:
            errors.append(f"任务 '{tid or idx}' 的 type '{ttype}' 不受支持，仅允许: {', '.join(SUPPORTED_TASK_TYPES)}")

        utime = str(raw.get("utc_time", "")).strip()
        if not is_valid_hh_mm(utime):
            errors.append(f"任务 '{tid or idx}' 的 utc_time '{utime}' 无效，必须为严格 HH:MM (00:00~23:59)")

        timeout = raw.get("timeout_minutes", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            errors.append(f"任务 '{tid or idx}' 的 timeout_minutes 必须为正整数，当前为: {timeout!r}")

        retry = raw.get("retry", 1)
        if isinstance(retry, bool) or not isinstance(retry, int) or retry < 0:
            errors.append(f"任务 '{tid or idx}' 的 retry 必须为非负整数，当前为: {retry!r}")

        auto_rf = raw.get("auto_retry_failed", 1)
        if isinstance(auto_rf, bool) or not isinstance(auto_rf, int) or auto_rf < 0 or auto_rf > 5:
            errors.append(f"任务 '{tid or idx}' 的 auto_retry_failed 必须为 0~5 的整数，当前为: {auto_rf!r}")

        grace_m = raw.get("grace_minutes", 30)
        if isinstance(grace_m, bool) or not isinstance(grace_m, int) or grace_m < 5 or grace_m > 720:
            errors.append(f"任务 '{tid or idx}' 的 grace_minutes 必须为 5~720 的整数，当前为: {grace_m!r}")

        entry = str(raw.get("entry", "")).strip()
        if not _is_entry_inside_projects(entry, Path(factory_dir)):
            errors.append(f"任务 '{tid or idx}' 的入口路径 '{entry}' 非法，必须位于 projects/ 子目录内")

        if "tags" in raw and raw.get("tags") is not None:
            raw_tags = raw.get("tags")
            if not isinstance(raw_tags, list):
                errors.append(f"任务 '{tid or idx}' 的 tags 必须是字符串列表")
            else:
                if len(raw_tags) > MAX_TAGS_PER_TASK:
                    errors.append(f"任务 '{tid or idx}' 的标签数量超过上限 ({MAX_TAGS_PER_TASK})")
                for tg in raw_tags:
                    if not isinstance(tg, str) or not tg.strip():
                        errors.append(f"任务 '{tid or idx}' 包含空或非字符串标签: {tg!r}")
                    elif len(tg.strip()) > MAX_TAG_LENGTH:
                        errors.append(f"任务 '{tid or idx}' 的标签 '{tg}' 超过 {MAX_TAG_LENGTH} 个字符上限")

    return errors


def _yaml_quote(val: Any) -> str:
    s = str(val if val is not None else "")
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_projects_yaml(cfg: Mapping[str, Any]) -> str:
    lines = [
        "# ============================================================",
        "# ⏰ Auto-Factory 每日项目总控与 UTC 排期清单 (projects.yaml)",
        "# ============================================================",
        "# 说明：Windows 本地的 projects.yaml 是唯一权威排期配置源，Mac 仅读取已部署的副本。",
        "# 推荐使用 `python manage_projects.py` 或 `一键管理项目.bat` 增删、暂停（归档）和修改排期。",
        "# 所有时间字段严格采用标准 UTC 时间 (HH:MM, 00:00 ~ 23:59)。",
        "# ============================================================",
        "",
        f"timezone: {_yaml_quote(cfg.get('timezone', DEFAULT_TIMEZONE))}",
        f"daily_report_utc: {_yaml_quote(cfg.get('daily_report_utc', DEFAULT_DAILY_REPORT_UTC))}",
        f"webhook_url: {_yaml_quote(cfg.get('webhook_url', ''))}",
        "",
    ]

    tasks = cfg.get("tasks", [])
    if not tasks:
        lines.append("tasks: []")
    else:
        lines.append("tasks:")
        for raw_t in tasks:
            t = normalize_task(raw_t)
            item_lines = [
                f"  - id: {_yaml_quote(t['id'])}",
                f"    name: {_yaml_quote(t['name'])}",
                f"    enabled: {'true' if t['enabled'] else 'false'}",
                f"    archived: {'true' if t['archived'] else 'false'}",
                f"    type: {_yaml_quote(t['type'])}",
                f"    entry: {_yaml_quote(t['entry'])}",
                f"    args: {_yaml_quote(t['args'])}",
                f"    utc_time: {_yaml_quote(t['utc_time'])}",
                f"    timeout_minutes: {int(t['timeout_minutes'])}",
                f"    retry: {int(t['retry'])}",
            ]
            if int(t.get("auto_retry_failed", 1)) != 1:
                item_lines.append(f"    auto_retry_failed: {int(t['auto_retry_failed'])}")
            if int(t.get("grace_minutes", 30)) != 30:
                item_lines.append(f"    grace_minutes: {int(t['grace_minutes'])}")
            if "tags" in t and isinstance(t["tags"], list):
                tags_rendered = ", ".join(_yaml_quote(tg) for tg in t["tags"])
                item_lines.append(f"    tags: [{tags_rendered}]")
            item_lines.append("")
            lines.extend(item_lines)
    return "\n".join(lines).rstrip() + "\n"


def save_projects_config(path: Path, data: Mapping[str, Any], factory_dir: Optional[Path] = None) -> None:
    """
    将配置归一化（如提供 factory_dir 则先校验）后，通过同目录临时文件 + os.replace 原子落盘。
    写入或替换失败时清理临时文件并保留旧文件不受影响。
    """
    path = Path(path)
    normalized = normalize_projects_config(data)
    if factory_dir is not None:
        errors = validate_projects_config(normalized, Path(factory_dir))
        if errors:
            raise ValueError("配置校验失败: " + "; ".join(errors))

    path.parent.mkdir(parents=True, exist_ok=True)
    content = _render_projects_yaml(normalized)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def get_task(data: Mapping[str, Any], task_id: str) -> Optional[dict[str, Any]]:
    """按项目 ID 查找任务字典，不存在返回 None。"""
    tid = str(task_id or "").strip()
    for t in data.get("tasks", []):
        if isinstance(t, dict) and t.get("id") == tid:
            return t
    return None


def add_task(data: dict[str, Any], task: Mapping[str, Any]) -> None:
    """向配置新增任务；若 ID 已存在或任务字典非法则抛出 ValueError。"""
    normalized = normalize_task(task)
    tid = normalized["id"]
    if not tid:
        raise ValueError("任务 id 不能为空")
    if get_task(data, tid) is not None:
        raise ValueError(f"任务 id '{tid}' 重复，不能重复添加")
    data.setdefault("tasks", []).append(copy.deepcopy(normalized))


def set_task_enabled(data: dict[str, Any], task_id: str, enabled: bool) -> None:
    """启用或暂停任务；启用时自动解除 archived 归档标记。"""
    target = get_task(data, task_id)
    if target is None:
        raise ValueError(f"未找到项目 id: '{task_id}'")
    target["enabled"] = bool(enabled)
    if enabled:
        target["archived"] = False


def update_task_time(data: dict[str, Any], task_id: str, utc_time: str) -> None:
    """更新任务每日 UTC 运行时间（严格 HH:MM）。"""
    target = get_task(data, task_id)
    if target is None:
        raise ValueError(f"未找到项目 id: '{task_id}'")
    t_str = str(utc_time or "").strip()
    if not is_valid_hh_mm(t_str):
        raise ValueError(f"utc_time '{t_str}' 无效，必须为严格 HH:MM (00:00~23:59)")
    target["utc_time"] = t_str


def update_task(data: dict[str, Any], task_id: str, updates: Mapping[str, Any]) -> dict[str, Any]:
    """原地更新指定任务的允许字段并返回归一化后的新字典。"""
    tid = str(task_id or "").strip()
    tasks = data.get("tasks", [])
    target_idx = -1
    for idx, t in enumerate(tasks):
        if isinstance(t, dict) and t.get("id") == tid:
            target_idx = idx
            break
    if target_idx < 0:
        raise ValueError(f"未找到项目 id: '{task_id}'")

    allowed_fields = {
        "name",
        "type",
        "entry",
        "args",
        "utc_time",
        "timeout_minutes",
        "retry",
        "auto_retry_failed",
        "grace_minutes",
        "enabled",
        "archived",
        "tags",
    }
    merged = dict(tasks[target_idx])
    for key, val in updates.items():
        if key in allowed_fields:
            if key == "tags" and val is None:
                merged.pop("tags", None)
            else:
                merged[key] = val
    if updates.get("enabled") is True and "archived" not in updates:
        merged["archived"] = False

    merged["id"] = tid
    normalized = normalize_task(merged)
    tasks[target_idx] = normalized
    return copy.deepcopy(normalized)


def suggest_next_utc_slot(tasks: Sequence[Mapping[str, Any]], duration_minutes: int = 60) -> str:
    """
    基于现有启用任务的起始 UTC 时间与超时上限，寻找全天 15 分钟步进下首个零重叠的错峰窗口；
    从 00:15 UTC 起探测（避开 00:00 整点拥堵），若全天均重叠则返回重叠分钟数最少的最优窗口。
    """
    try:
        dur = max(1, min(int(duration_minutes), 720))
    except (TypeError, ValueError):
        dur = 60

    occupied = [False] * 1440
    for t in tasks:
        if not isinstance(t, Mapping):
            continue
        if bool(t.get("archived", False)) or not bool(t.get("enabled", True)):
            continue
        utime = str(t.get("utc_time", "")).strip()
        if not is_valid_hh_mm(utime):
            continue
        h_str, m_str = utime.split(":", 1)
        start_min = int(h_str) * 60 + int(m_str)
        try:
            win = max(1, min(int(t.get("timeout_minutes", 60) or 60), 720))
        except (TypeError, ValueError):
            win = 60
        for offset in range(win):
            occupied[(start_min + offset) % 1440] = True

    best_slot = 15
    best_overlap: Optional[int] = None
    for step in range(96):
        cand = (15 + step * 15) % 1440
        overlap = sum(1 for offset in range(dur) if occupied[(cand + offset) % 1440])
        if overlap == 0:
            return f"{cand // 60:02d}:{cand % 60:02d}"
        if best_overlap is None or overlap < best_overlap:
            best_overlap = overlap
            best_slot = cand
    return f"{best_slot // 60:02d}:{best_slot % 60:02d}"


def archive_task(data: dict[str, Any], task_id: str) -> None:
    """归档任务：停用并将 archived 设为 True，不删除本地项目文件。"""
    target = get_task(data, task_id)
    if target is None:
        raise ValueError(f"未找到项目 id: '{task_id}'")
    target["enabled"] = False
    target["archived"] = True


def remove_task(data: dict[str, Any], task_id: str) -> None:
    """从排期列表永久移除任务条目（仅在显式 --purge 时调用）。"""
    if get_task(data, task_id) is None:
        raise ValueError(f"未找到项目 id: '{task_id}'")
    data["tasks"] = [t for t in data.get("tasks", []) if t.get("id") != task_id]
