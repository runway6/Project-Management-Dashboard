# -*- coding: utf-8 -*-
"""
每日统计日报、分项目日志聚合与安全路径过滤库 (daily_metrics.py)
============================================================
严格安全边界：
1. 日志仅允许访问 `shared/logs/` 根目录及其子目录 `projects/<id>/` 下的 `.log` / `.md` 文件；
2. 对业务项目 CSV 仅做只读状态/动作次数聚合，绝不读取、存储或输出钱包地址、私钥、代理等敏感列。
"""
from __future__ import annotations

import copy
import csv
import json
import os
import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

SAFE_ROOT_LOG_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+\.(?:log|md)$")
SAFE_PROJ_LOG_RE = re.compile(
    r"^projects/[A-Za-z0-9._\-\u4e00-\u9fff]+/[A-Za-z0-9._\-\u4e00-\u9fff]+\.(?:log|md)$"
)
SAFE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DATE_IN_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_TASK_LOG_NAME_RE = re.compile(r"^(?:task|manual)_([A-Za-z0-9._-]+?)_(\d{4}-\d{2}-\d{2}|\d{8}_\d{6})\.log$")
ERROR_KEYWORDS = ("❌", "⚠️", "ERROR", "Traceback", "异常", "失败", "TIMEOUT")
_STRICT_ERROR_KEYWORDS = ("❌", "ERROR", "Traceback", "异常", "失败", "TIMEOUT")
_WARN_KEYWORDS = ("⚠️", "WARN", "WARNING", "警告")
_SUMMARY_HINT_WORDS = ("完成", "台账", "汇总", "摘要", "跳过")
_ZERO_FAIL_RE = re.compile(r"(?:失败\s*[:=：]?\s*0(?!\d)|❌\s*失败\s*0(?!\d))")
_REAL_EXC_RE = re.compile(r"\b(?:Traceback|Exception|ERROR|TIMEOUT)\b")
_CN_SUCCESS_VALUES = frozenset({"已完成", "完成", "已签到", "已处理", "成功", "SUCCESS", "DONE", "OK", "COMPLETED"})
_CN_FAILED_VALUES = frozenset({"失败", "异常", "部分完成", "FAILED", "ERROR", "PARTIAL"})
_CN_RUNNING_VALUES = frozenset({"进行中", "运行中", "RUNNING"})
_CN_SKIPPED_VALUES = frozenset({"跳过", "已跳过", "冷却中", "SKIPPED", "SKIP", "COOLDOWN"})
AUTH_HINT_RE = re.compile(
    r"(\[AUTH_EXPIRED\]|登录已过期|登录过期|登录失效|重新登录|cookie.{0,12}(失效|过期|invalid|expired)|"
    r"token.{0,12}(失效|过期|invalid|expired)|session.{0,12}(expired|invalid)|"
    r"\b401\b.{0,24}(unauthoriz|token|auth|login|session)|unauthorized|not logged in|please login)",
    re.IGNORECASE,
)
_LAUNCH_COUNT_CACHE: dict[tuple[str, int, int], int] = {}
_CSV_SUMMARY_CACHE: dict[tuple[str, int, int, str, str], Optional[dict[str, Any]]] = {}
_LOG_DURATION_CACHE: dict[tuple[str, int, int], Optional[float]] = {}
_LOG_AUTH_CACHE: dict[tuple[str, int, int], str] = {}
_ELAPSED_IN_LOG_RE = re.compile(r"(?:运行完成|执行完成|耗时)[^\d]{0,12}(\d+(?:\.\d+)?)\s*(?:s|秒)\b", re.IGNORECASE)
_FULL_TS_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:\s*UTC)?\]")
_SHORT_TS_RE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]")
_SENSITIVE_REASON_RE = re.compile(
    r"(bearer\s+[A-Za-z0-9._\-]+|(?:token|cookie|session|key|secret|auth)\s*[:=]\s*\S+|0x[0-9a-fA-F]{16,})",
    re.IGNORECASE,
)
_INDEX_COLUMN_CANDIDATES = ("序号", "Index", "index", "ID", "id", "#")


class IndexRangeFilter:
    """轻量 O(k) 区间范围过滤器，用于按 `--range` 参数筛选 CSV 统计行（支持任意大范围无内存膨胀）。"""

    def __init__(self, spans: Sequence[tuple[int, int]]) -> None:
        self.spans: tuple[tuple[int, int], ...] = tuple((int(a), int(b)) for a, b in spans if a <= b)

    def contains(self, idx: int) -> bool:
        return any(lo <= idx <= hi for lo, hi in self.spans)

    def expected_count(self) -> int:
        if not self.spans:
            return 0
        merged: list[list[int]] = []
        for lo, hi in sorted(self.spans):
            if not merged or lo > merged[-1][1] + 1:
                merged.append([lo, hi])
            else:
                merged[-1][1] = max(merged[-1][1], hi)
        return sum(hi - lo + 1 for lo, hi in merged)


def parse_range_filter_from_args(args_str: str) -> Optional[IndexRangeFilter]:
    """从任务启动参数中解析 `--range`（如 `--range 1-110`、`--range=1-50,60-80`）；`all` 或未指定返回 None。"""
    raw = str(args_str or "").strip()
    if not raw:
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    range_val: Optional[str] = None
    for i, tok in enumerate(tokens):
        if tok == "--range" and i + 1 < len(tokens):
            range_val = tokens[i + 1].strip()
        elif tok.startswith("--range="):
            range_val = tok.split("=", 1)[1].strip()

    if not range_val or range_val.lower() == "all":
        return None

    spans: list[tuple[int, int]] = []
    for part in range_val.replace("，", ",").split(","):
        seg = part.strip()
        if not seg:
            continue
        if "-" in seg:
            lo_s, hi_s = seg.split("-", 1)
            if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                lo, hi = int(lo_s.strip()), int(hi_s.strip())
                if lo >= 1 and hi >= lo:
                    spans.append((lo, hi))
        elif seg.isdigit():
            val = int(seg)
            if val >= 1:
                spans.append((val, val))

    return IndexRangeFilter(spans) if spans else None


def _is_warn_or_error_line(line: str) -> bool:
    """判断日志行是否为真实告警或报错，过滤含“失败 0”的正常汇总行。"""
    if not (any(kw in line for kw in ERROR_KEYWORDS) or any(kw in line for kw in _WARN_KEYWORDS)):
        return False
    if _REAL_EXC_RE.search(line) or any(kw in line for kw in _WARN_KEYWORDS):
        return True
    if _ZERO_FAIL_RE.search(line) and any(w in line for w in _SUMMARY_HINT_WORDS):
        return False
    return True


def _is_strict_error_line(line: str) -> bool:
    """判断日志行是否为严格报错（不含纯警告），过滤含“失败 0”的正常汇总行。"""
    if not any(kw in line for kw in _STRICT_ERROR_KEYWORDS):
        return False
    if _REAL_EXC_RE.search(line):
        return True
    if _ZERO_FAIL_RE.search(line) and any(w in line for w in _SUMMARY_HINT_WORDS):
        return False
    return True


def _is_real_error_line(line: str) -> bool:
    """判断日志行是否为真实报错/告警，过滤掉含“失败 0”的正常汇总行。"""
    return _is_warn_or_error_line(line)


def validate_log_rel_path(rel_path: str) -> str:
    """严格校验日志相对路径，仅允许系统根目录日志或 `projects/<id>/<file>`，阻止路径穿越。"""
    cleaned = str(rel_path or "").strip()
    if not cleaned or "\\" in cleaned or cleaned.startswith("/"):
        raise ValueError(f"非法日志路径: {rel_path!r}")
    if ".." in cleaned.split("/"):
        raise ValueError(f"禁止路径穿越: {rel_path!r}")
    if SAFE_ROOT_LOG_RE.fullmatch(cleaned) or SAFE_PROJ_LOG_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(f"不被允许的日志路径或扩展名: {rel_path!r}")


def filter_log_content(content: str, level: str = "all", query: str = "", limit: int = 120) -> str:
    """按级别（all / error / errors / warn / auth）及关键字过滤日志文本并返回末尾 limit 行。"""
    lines = str(content or "").splitlines()
    lv = str(level or "all").strip().lower()
    if lv == "error":
        lines = [ln for ln in lines if _is_strict_error_line(ln)]
    elif lv in ("errors", "warn", "warning"):
        lines = [ln for ln in lines if _is_warn_or_error_line(ln)]
    elif lv == "auth":
        lines = [ln for ln in lines if AUTH_HINT_RE.search(ln)]
    q = str(query or "").strip().lower()
    if q:
        lines = [ln for ln in lines if q in ln.lower()]
    bounded = max(1, min(int(limit), 500))
    return "\n".join(lines[-bounded:])


def _extract_date_from_name(name: str) -> str:
    m = _DATE_IN_NAME_RE.search(name)
    if m:
        return m.group(1)
    m2 = re.search(r"_(\d{4})(\d{2})(\d{2})_", name)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return ""


def _make_log_entry(path: Path, rel_posix: str) -> dict[str, Any]:
    st = path.stat()
    return {
        "file": path.name,
        "rel_path": rel_posix,
        "date": _extract_date_from_name(path.name),
        "size_bytes": int(st.st_size),
        "mtime": float(st.st_mtime),
    }


def list_grouped_logs(logs_dir: Path, task_ids: Sequence[str] = ()) -> dict[str, Any]:
    """扫描日志目录，返回按项目 ID 分组的专属日志、系统日志及平铺兼容清单。"""
    logs_dir = Path(logs_dir)
    project_logs: dict[str, list[dict[str, Any]]] = {str(tid): [] for tid in task_ids if str(tid).strip()}
    system_logs: list[dict[str, Any]] = []
    all_entries: list[dict[str, Any]] = []

    if not logs_dir.is_dir():
        return {"project_logs": project_logs, "system_logs": system_logs, "log_files": []}

    # 1. 新隔离目录：shared/logs/projects/<tid>/*.log|*.md
    proj_root = logs_dir / "projects"
    if proj_root.is_dir():
        for pdir in sorted(proj_root.iterdir()):
            if not pdir.is_dir():
                continue
            tid = pdir.name
            for f in pdir.iterdir():
                if not f.is_file():
                    continue
                rel = f"projects/{tid}/{f.name}"
                if not SAFE_PROJ_LOG_RE.fullmatch(rel):
                    continue
                entry = _make_log_entry(f, rel)
                project_logs.setdefault(tid, []).append(entry)
                all_entries.append(entry)

    # 2. 根目录日志与兼容识别旧 task_<tid>_* / manual_<tid>_*
    known_ids = sorted(project_logs.keys(), key=len, reverse=True)
    for f in logs_dir.iterdir():
        if not f.is_file() or not SAFE_ROOT_LOG_RE.fullmatch(f.name):
            continue
        entry = _make_log_entry(f, f.name)
        all_entries.append(entry)

        matched_tid = ""
        for tid in known_ids:
            if f.name.startswith(f"task_{tid}_") or f.name.startswith(f"manual_{tid}_"):
                matched_tid = tid
                break
        if not matched_tid:
            m = _TASK_LOG_NAME_RE.match(f.name)
            if m:
                matched_tid = m.group(1)

        if matched_tid:
            project_logs.setdefault(matched_tid, []).append(entry)
        else:
            system_logs.append(entry)

    for tid in project_logs:
        project_logs[tid].sort(key=lambda e: (e["mtime"], e["rel_path"]), reverse=True)
    system_logs.sort(key=lambda e: (e["mtime"], e["rel_path"]), reverse=True)
    all_entries.sort(key=lambda e: (e["mtime"], e["rel_path"]), reverse=True)

    return {
        "project_logs": project_logs,
        "system_logs": system_logs,
        "log_files": [e["rel_path"] for e in all_entries[:40]],
    }


def _classify_cn_skip(row: Mapping[str, Any]) -> str:
    reason = str(row.get("失败原因") or row.get("SkipReason") or "").strip().lower()
    if any(k in reason for k in ("冷却", "cooldown", "skipreason", "跳过名单", "上限", "未解锁", "余额不足")):
        return "skipped_other"
    return "skipped_done"


def _classify_english_status(
    row: Mapping[str, Any],
    check_date: str,
    *,
    strict_date: bool,
    is_daily_csv: bool = False,
) -> str:
    skip_reason = str(row.get("SkipReason") or "").strip()
    if skip_reason:
        return "skipped_other"
    cooldown = str(row.get("CooldownUntilUTC") or "").strip()[:10]
    if cooldown and check_date and check_date <= cooldown:
        return "skipped_other"

    st = str(row.get("Status") or "").strip().upper()
    if not st:
        return "pending"
    if strict_date and check_date:
        if st in (f"DONE_{check_date}", f"SUCCESS_{check_date}") or (is_daily_csv and st in ("DONE", "SUCCESS")):
            return "success"
        if st in (f"FAILED_{check_date}", f"PARTIAL_{check_date}") or (is_daily_csv and st in ("FAILED", "PARTIAL")):
            return "failed"
        if st == f"SKIPPED_{check_date}":
            return "skipped_done"
        if is_daily_csv and st == "SKIPPED":
            return _classify_cn_skip(row)
        if st == "RUNNING":
            return "running"
        return "pending"

    if st.startswith(("DONE_", "SUCCESS_")) or st in ("DONE", "SUCCESS"):
        return "success"
    if st.startswith(("FAILED_", "PARTIAL_")) or st in ("FAILED", "PARTIAL"):
        return "failed"
    if st.startswith("SKIPPED_"):
        return "skipped_done"
    if st == "SKIPPED":
        return "skipped_other"
    if st == "RUNNING":
        return "running"
    return "pending"


def summarize_project_csv(
    csv_path: Path,
    target_date: Optional[str] = None,
    *,
    range_filter: Optional[IndexRangeFilter] = None,
) -> Optional[dict[str, Any]]:
    """只读聚合项目每日 CSV 台账或标准 accounts.csv 进度与动作次数（绝不返回地址或敏感列）。

    当提供 `range_filter`（源自 `projects.yaml` 的 `--range` 参数）时，仅统计配置范围内的账号行，
    防止将未启用范围的钱包误计入分母导致完成率失真。
    """
    csv_path = Path(csv_path)
    if not csv_path.is_file():
        return None

    total = 0
    raw_total = 0
    success = 0
    failed = 0
    running = 0
    pending = 0
    skipped = 0
    skipped_done = 0
    skipped_other = 0
    points_total = 0
    invites_total = 0
    actions = {"发币": 0, "买入": 0, "卖出": 0, "清仓": 0}
    check_date = str(target_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    is_daily_csv = bool(_DATE_IN_NAME_RE.search(csv_path.name))

    try:
        with open(csv_path, encoding="utf-8-sig", newline="", errors="replace") as fp:
            reader = csv.DictReader(fp)
            fields = set(reader.fieldnames or [])
            has_cn_status = "状态" in fields
            has_en_status = ("Status" in fields) or ("CooldownUntilUTC" in fields) or ("SkipReason" in fields)
            idx_col = next((c for c in _INDEX_COLUMN_CANDIDATES if c in fields), None)

            for row_no, row in enumerate(reader, start=1):
                raw_total += 1
                if range_filter is not None:
                    row_idx = row_no
                    if idx_col is not None:
                        raw_idx = str(row.get(idx_col) or "").strip()
                        if raw_idx.isdigit():
                            row_idx = int(raw_idx)
                    if not range_filter.contains(row_idx):
                        continue
                total += 1
                if has_cn_status or not has_en_status:
                    st = str(row.get("状态") or "").strip()
                    st_up = st.upper()
                    if st in _CN_SUCCESS_VALUES or st_up in _CN_SUCCESS_VALUES:
                        success += 1
                    elif st in _CN_FAILED_VALUES or st_up in _CN_FAILED_VALUES:
                        failed += 1
                    elif st in _CN_RUNNING_VALUES or st_up in _CN_RUNNING_VALUES:
                        running += 1
                    elif st in _CN_SKIPPED_VALUES or st_up in _CN_SKIPPED_VALUES:
                        skipped += 1
                        if st == "冷却中" or st_up == "COOLDOWN" or _classify_cn_skip(row) == "skipped_other":
                            skipped_other += 1
                        else:
                            skipped_done += 1
                    else:
                        pending += 1
                else:
                    bucket = _classify_english_status(
                        row, check_date, strict_date=bool(target_date), is_daily_csv=is_daily_csv
                    )
                    if bucket == "success":
                        success += 1
                    elif bucket == "failed":
                        failed += 1
                    elif bucket == "running":
                        running += 1
                    elif bucket == "skipped_done":
                        skipped += 1
                        skipped_done += 1
                    elif bucket in ("skipped", "skipped_other"):
                        skipped += 1
                        skipped_other += 1
                    else:
                        pending += 1

                for col in actions:
                    raw_val = str(row.get(col) or "").strip()
                    if raw_val:
                        try:
                            actions[col] += max(0, int(raw_val))
                        except ValueError:
                            pass

                for p_col in ("积分", "Points"):
                    if p_col in fields:
                        p_raw = str(row.get(p_col) or "").strip()
                        if p_raw:
                            try:
                                points_total += max(0, int(float(p_raw)))
                                break
                            except ValueError:
                                pass

                for i_col in ("今日邀请数", "邀请人数", "InviteCount", "InviteTodayCount"):
                    if i_col in fields:
                        i_raw = str(row.get(i_col) or "").strip()
                        if i_raw:
                            try:
                                invites_total += max(0, int(float(i_raw)))
                                break
                            except ValueError:
                                pass
    except Exception:
        return None

    return {
        "total": total,
        "raw_total": raw_total,
        "success": success,
        "failed": failed,
        "running": running,
        "pending": pending,
        "skipped": skipped,
        "skipped_done": skipped_done,
        "skipped_other": skipped_other,
        "points_total": points_total,
        "invites_total": invites_total,
        "actions": actions,
    }


def summarize_project_csv_cached(
    csv_path: Path,
    target_date: Optional[str] = None,
    *,
    range_filter: Optional[IndexRangeFilter] = None,
) -> Optional[dict[str, Any]]:
    """带 (path, mtime_ns, size, date, range) 内存缓存的 CSV 台账统计，避免 14 天心跳条高频重复读盘。"""
    p = Path(csv_path)
    if not p.is_file():
        return None
    try:
        st = p.stat()
        range_sig = ",".join(f"{a}-{b}" for a, b in range_filter.spans) if range_filter is not None else "all"
        key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size), str(target_date or ""), range_sig)
    except OSError:
        return summarize_project_csv(p, target_date=target_date, range_filter=range_filter)

    if key in _CSV_SUMMARY_CACHE:
        cached = _CSV_SUMMARY_CACHE[key]
        return copy.deepcopy(cached) if cached is not None else None

    res = summarize_project_csv(p, target_date=target_date, range_filter=range_filter)
    if len(_CSV_SUMMARY_CACHE) >= 2048:
        _CSV_SUMMARY_CACHE.clear()
    _CSV_SUMMARY_CACHE[key] = copy.deepcopy(res) if res is not None else None
    return res


def _safe_duration_file(shared_dir: Path, task_id: str) -> Optional[Path]:
    tid = str(task_id or "").strip()
    if not tid or not SAFE_TASK_ID_RE.fullmatch(tid):
        return None
    dur_dir = Path(shared_dir) / "scheduler" / "durations"
    return dur_dir / f"{tid}.json"


def record_task_duration(
    shared_dir: Path,
    task_id: str,
    elapsed_sec: float,
    status: str,
    *,
    utc_date: str = "",
    utc_time_str: str = "",
    max_entries: int = 14,
) -> None:
    """按项目独立文件原子追加运行耗时记录，消除多任务并发结束写同一文件的共享状态竞争。"""
    fp = _safe_duration_file(shared_dir, task_id)
    if fp is None or elapsed_sec is None or float(elapsed_sec) < 0:
        return
    now_dt = datetime.now(timezone.utc)
    day_str = str(utc_date or "").strip() or now_dt.strftime("%Y-%m-%d")
    tm_str = str(utc_time_str or "").strip() or now_dt.strftime("%H:%M:%S UTC")

    history: list[dict[str, Any]] = []
    if fp.is_file():
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("history"), list):
                history = [x for x in raw["history"] if isinstance(x, dict)]
        except Exception:
            history = []

    history.append({
        "date": day_str,
        "utc_time": tm_str,
        "sec": round(float(elapsed_sec), 2),
        "status": str(status or "UNKNOWN").upper(),
    })
    history = history[-max(2, int(max_entries)) :]
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.parent / f".{fp.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({"task_id": task_id, "history": history}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, fp)
    except OSError:
        pass


def _estimate_duration_from_log(log_path: Path) -> Optional[float]:
    """从单个项目日志文件提取真实运行耗时（优先显式耗时摘要，回退首尾时间戳差值，带 mtime 缓存）。"""
    if not log_path.is_file():
        return None
    try:
        st = log_path.stat()
        key = (str(log_path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None
    if key in _LOG_DURATION_CACHE:
        return _LOG_DURATION_CACHE[key]

    sec_val: Optional[float] = None
    try:
        size = st.st_size
        with open(log_path, "rb") as f:
            head_raw = f.read(min(size, 8192))
            if size > 65536:
                f.seek(size - 65536)
                tail_raw = f.read()
            else:
                f.seek(0)
                tail_raw = f.read()
        tail_txt = tail_raw.decode("utf-8", errors="replace")
        matches = _ELAPSED_IN_LOG_RE.findall(tail_txt)
        if matches:
            cand = float(matches[-1])
            if 0 < cand <= 86400:
                sec_val = round(cand, 1)
        if sec_val is None:
            head_txt = head_raw.decode("utf-8", errors="replace")
            full_h = _FULL_TS_RE.search(head_txt)
            full_t_all = _FULL_TS_RE.findall(tail_txt)
            if full_h and full_t_all:
                dt0 = datetime.strptime(full_h.group(1), "%Y-%m-%d %H:%M:%S")
                dt1 = datetime.strptime(full_t_all[-1], "%Y-%m-%d %H:%M:%S")
                diff = (dt1 - dt0).total_seconds()
                if 1.0 <= diff <= 43200:
                    sec_val = round(diff, 1)
            if sec_val is None:
                sh_h = next((_SHORT_TS_RE.match(ln.strip()) for ln in head_txt.splitlines() if _SHORT_TS_RE.match(ln.strip())), None)
                sh_t = None
                for ln in reversed(tail_txt.splitlines()):
                    m = _SHORT_TS_RE.match(ln.strip())
                    if m:
                        sh_t = m
                        break
                if sh_h and sh_t:
                    s0 = int(sh_h.group(1)) * 3600 + int(sh_h.group(2)) * 60 + int(sh_h.group(3))
                    s1 = int(sh_t.group(1)) * 3600 + int(sh_t.group(2)) * 60 + int(sh_t.group(3))
                    diff = s1 - s0 if s1 >= s0 else (s1 + 86400 - s0)
                    if 1 <= diff <= 43200:
                        sec_val = float(diff)
    except Exception:
        sec_val = None

    if len(_LOG_DURATION_CACHE) >= 1024:
        _LOG_DURATION_CACHE.clear()
    _LOG_DURATION_CACHE[key] = sec_val
    return sec_val


def build_project_duration_trend(
    shared_dir: Path,
    logs_dir: Path,
    task_id: str,
    *,
    current_elapsed_sec: Optional[float] = None,
    current_date: str = "",
    current_status: str = "",
) -> dict[str, Any]:
    """构建项目近 7 次耗时趋势与慢速预警（优先独立持久化记录，自动从历史日志回填兜底）。"""
    items: list[dict[str, Any]] = []
    fp = _safe_duration_file(shared_dir, task_id)
    if fp is not None and fp.is_file():
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            for row in raw.get("history") or []:
                if isinstance(row, dict) and isinstance(row.get("sec"), (int, float)) and float(row["sec"]) > 0:
                    items.append({
                        "date": str(row.get("date") or ""),
                        "sec": round(float(row["sec"]), 1),
                        "status": str(row.get("status") or "SUCCESS"),
                    })
        except Exception:
            items = []

    if len(items) < 2 and SAFE_TASK_ID_RE.fullmatch(str(task_id or "").strip()):
        existing_dates = {x["date"] for x in items if x.get("date")}
        proj_log_dir = Path(logs_dir) / "projects" / task_id
        log_cands: list[tuple[str, Path]] = []
        if proj_log_dir.is_dir():
            for lf in proj_log_dir.glob("*.log"):
                d_str = _extract_date_from_name(lf.name)
                if d_str and d_str not in existing_dates:
                    log_cands.append((d_str, lf))
        log_cands.sort(key=lambda x: x[0])
        for d_str, lf in log_cands[-7:]:
            est = _estimate_duration_from_log(lf)
            if est is not None and est > 0:
                items.append({"date": d_str, "sec": est, "status": "LOG"})
                existing_dates.add(d_str)
        items.sort(key=lambda x: x.get("date") or "")

    if current_elapsed_sec is not None and float(current_elapsed_sec) > 0:
        c_sec = round(float(current_elapsed_sec), 1)
        if not items or (items[-1].get("date") != current_date or abs(float(items[-1]["sec"]) - c_sec) > 1.0):
            items.append({
                "date": current_date,
                "sec": c_sec,
                "status": str(current_status or "SUCCESS"),
            })

    recent = items[-7:]
    if not recent:
        return {"last_sec": None, "avg_sec": None, "ratio": None, "is_slow": False, "history": []}

    last_sec = float(recent[-1]["sec"])
    baseline_pool = [float(x["sec"]) for x in recent[:-1]] if len(recent) >= 2 else [last_sec]
    avg_all = round(sum(float(x["sec"]) for x in recent) / len(recent), 1)
    base_avg = sum(baseline_pool) / len(baseline_pool) if baseline_pool else last_sec
    ratio = round(last_sec / base_avg, 2) if base_avg > 0 else 1.0
    is_slow = bool(len(recent) >= 2 and ratio >= 1.8 and last_sec >= 60.0 and (last_sec - base_avg) >= 30.0)
    return {
        "last_sec": round(last_sec, 1),
        "avg_sec": avg_all,
        "ratio": ratio,
        "is_slow": is_slow,
        "history": recent,
    }


def detect_project_auth_expired(
    logs_dir: Path,
    task_id: str,
    utc_date: str,
    *,
    recent_errors: Sequence[str] = (),
    all_done_clean: bool = False,
) -> tuple[bool, str]:
    """检测项目当日是否存在未愈合的鉴权/Cookie/Token 过期报错（若已 100% 全部完成则不误报）。"""
    if all_done_clean:
        return False, ""
    for err in reversed(list(recent_errors or [])):
        if AUTH_HINT_RE.search(err):
            return True, sanitize_reason_text(err)

    for p in _candidate_task_log_paths(Path(logs_dir), task_id, utc_date):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
            if key in _LOG_AUTH_CACHE:
                hit = _LOG_AUTH_CACHE[key]
            else:
                size = st.st_size
                with open(p, "rb") as fp:
                    if size > 128 * 1024:
                        fp.seek(size - 128 * 1024)
                    raw = fp.read()
                text = raw.decode("utf-8", errors="replace")
                hit = ""
                for ln in reversed(text.splitlines()):
                    if AUTH_HINT_RE.search(ln):
                        hit = sanitize_reason_text(ln.strip())
                        break
                if len(_LOG_AUTH_CACHE) >= 1024:
                    _LOG_AUTH_CACHE.clear()
                _LOG_AUTH_CACHE[key] = hit
            if hit:
                return True, hit
        except Exception:
            pass
    return False, ""


def build_project_heartbeat_14d(
    safe_data_dirs: Sequence[Path],
    logs_dir: Path,
    task_id: str,
    target_date: str,
    *,
    range_filter: Optional[IndexRangeFilter] = None,
    current_day_cell: Optional[Mapping[str, Any]] = None,
    days: int = 14,
) -> list[dict[str, Any]]:
    """生成从 `target_date - (days-1)` 到 `target_date` 的连续公历日健康心跳色块数组（左旧 -> 右新）。"""
    try:
        end_dt = datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError:
        end_dt = datetime.now(timezone.utc)

    cells: list[dict[str, Any]] = []
    span = max(1, min(int(days), 30))
    for offset in range(span - 1, -1, -1):
        d_str = (end_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        if d_str == target_date and current_day_cell is not None:
            cells.append(dict(current_day_cell))
            continue

        csv_stats: Optional[dict[str, Any]] = None
        for sdir in safe_data_dirs:
            for cand in (sdir / "daily" / f"daily_tasks_{d_str}.csv", sdir / f"daily_tasks_{d_str}.csv"):
                resolved = _safe_resolve_inside(cand, sdir)
                if resolved is not None and resolved.is_file():
                    csv_stats = summarize_project_csv_cached(resolved, target_date=d_str, range_filter=range_filter)
                    if csv_stats is not None:
                        break
            if csv_stats is not None:
                break

        if csv_stats is not None:
            tot = int(csv_stats["total"])
            done = int(csv_stats["success"]) + int(csv_stats.get("skipped_done", csv_stats["skipped"]))
            fail = int(csv_stats["failed"])
            rate = round(done / tot * 100, 1) if tot > 0 else None
            if tot > 0 and fail == 0 and done >= tot:
                st = "ok"
            elif done > 0 and (fail > 0 or done < tot):
                st = "partial"
            elif fail > 0 and done == 0:
                st = "fail"
            else:
                st = "none"
            cells.append({"date": d_str, "state": st, "done": done, "total": tot, "failed": fail, "rate": rate})
        else:
            launches = count_launches_from_logs(logs_dir, task_id, d_str)
            if launches > 0:
                errs = extract_recent_errors(logs_dir, task_id, d_str, limit=1)
                st = "fail" if errs else "ok"
            else:
                st = "none"
            cells.append({"date": d_str, "state": st, "done": 0, "total": 0, "failed": 0, "rate": None})
    return cells


def _candidate_task_log_paths(logs_dir: Path, task_id: str, utc_date: str) -> list[Path]:
    tid = str(task_id or "").strip()
    if not tid or not SAFE_TASK_ID_RE.fullmatch(tid):
        return []
    base_logs = Path(logs_dir).resolve()
    raw_cands = [
        base_logs / "projects" / tid / f"{utc_date}.log",
        base_logs / f"task_{tid}_{utc_date}.log",
    ]
    safe: list[Path] = []
    for cand in raw_cands:
        resolved = _safe_resolve_inside(cand, base_logs)
        if resolved is None:
            continue
        if cand.parent.name == tid and resolved.parent.name != tid:
            continue
        safe.append(resolved)
    return safe


def count_launches_from_logs(logs_dir: Path, task_id: str, utc_date: str) -> int:
    """从项目日志统计当日 `启动任务 <id>` 触发次数（带文件 mtime/size 缓存，兼容旧日志）。"""
    marker = f"启动任务 {task_id}"
    count = 0
    for p in _candidate_task_log_paths(Path(logs_dir), task_id, utc_date):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            cache_key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
            cached = _LAUNCH_COUNT_CACHE.get(cache_key)
            if cached is not None:
                count += cached
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            cnt = text.count(marker)
            if len(_LAUNCH_COUNT_CACHE) >= 512:
                _LAUNCH_COUNT_CACHE.clear()
            _LAUNCH_COUNT_CACHE[cache_key] = cnt
            count += cnt
        except Exception:
            pass
    return count


def extract_recent_errors(logs_dir: Path, task_id: str, utc_date: str, limit: int = 3) -> list[str]:
    """提取指定项目当日日志中最近几条报错或告警摘要（已脱敏，防范凭证泄入概览）。"""
    collected: list[str] = []
    for p in _candidate_task_log_paths(Path(logs_dir), task_id, utc_date):
        if not p.is_file():
            continue
        try:
            size = p.stat().st_size
            with open(p, "rb") as fp:
                if size > 128 * 1024:
                    fp.seek(size - 128 * 1024)
                raw = fp.read()
            text = raw.decode("utf-8", errors="replace")
            for ln in text.splitlines():
                if _is_real_error_line(ln):
                    collected.append(sanitize_reason_text(ln.strip()))
        except Exception:
            pass
    return collected[-max(1, limit) :]


def _collect_available_dates(root_dir: Path, logs_dir: Path, today_utc: str) -> list[str]:
    dates: set[str] = {today_utc}
    for sub_base in (root_dir / "shared" / "projects", root_dir / "projects"):
        if sub_base.is_dir():
            for pdir in sub_base.iterdir():
                data_dir = pdir / "data"
                if data_dir.is_dir():
                    for pattern_dir in (data_dir, data_dir / "daily"):
                        if pattern_dir.is_dir():
                            for f in pattern_dir.glob("daily_tasks_*.csv"):
                                m = _DATE_IN_NAME_RE.search(f.name)
                                if m:
                                    dates.add(m.group(1))
    if logs_dir.is_dir():
        for f in logs_dir.iterdir():
            if f.is_file():
                m = _DATE_IN_NAME_RE.search(f.name)
                if m:
                    dates.add(m.group(1))
        proj_logs_dir = logs_dir / "projects"
        if proj_logs_dir.is_dir():
            for pdir in proj_logs_dir.iterdir():
                if pdir.is_dir():
                    for f in pdir.glob("*.log"):
                        m = _DATE_IN_NAME_RE.search(f.name)
                        if m:
                            dates.add(m.group(1))
    return sorted(dates, reverse=True)[:14]


def _resolve_logs_and_shared_dirs(root_dir: Path) -> tuple[Path, Path]:
    root_dir = Path(root_dir)
    if (root_dir / "shared").is_dir() or (root_dir / "current").exists():
        shared = root_dir / "shared"
        logs_dir = shared / "logs"
    else:
        shared = root_dir
        logs_dir = root_dir / "logs"
    return shared, logs_dir


def build_daily_report(
    root_dir: Path,
    tasks: Sequence[Mapping[str, Any]],
    daily_state: Mapping[str, Any],
    *,
    utc_date: Optional[str] = None,
    active_task: Optional[Mapping[str, Any]] = None,
    active_tasks: Optional[Sequence[Mapping[str, Any]]] = None,
    now_utc: Optional[datetime] = None,
    max_concurrent: int = 5,
) -> dict[str, Any]:
    """生成完整每日统计日报：每项目完成度、成功率、14天健康心跳、耗时趋势、鉴权/漏跑状态及 Markdown 日报。"""
    root_dir = Path(root_dir)
    shared_dir, logs_dir = _resolve_logs_and_shared_dirs(root_dir)
    now_dt = now_utc.astimezone(timezone.utc) if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    today_utc = now_dt.strftime("%Y-%m-%d")
    now_utc_minutes = now_dt.hour * 60 + now_dt.minute

    target_date = str(utc_date or "").strip() or str(daily_state.get("utc_date") or today_utc)
    if not SAFE_DATE_RE.fullmatch(target_date):
        target_date = today_utc

    state_matches_date = str(daily_state.get("utc_date") or "") == target_date
    runs = daily_state.get("runs", {}) if (state_matches_date and isinstance(daily_state.get("runs"), Mapping)) else {}
    active_tids: set[str] = set()
    if target_date == today_utc:
        if active_tasks:
            for item in active_tasks:
                tid_a = str(item.get("task_id") or "").strip()
                if tid_a:
                    active_tids.add(tid_a)
        if active_task:
            tid_s = str(active_task.get("task_id") or "").strip()
            if tid_s:
                active_tids.add(tid_s)

    project_items: list[dict[str, Any]] = []
    tot_projects = len(tasks)
    enabled_projects = 0
    running_projects = 0
    total_launches = 0
    acc_total = 0
    acc_success = 0
    acc_failed = 0
    acc_running = 0
    acc_pending = 0
    acc_skipped = 0
    actions_total = {"发币": 0, "买入": 0, "卖出": 0, "清仓": 0}
    overdue_list: list[dict[str, Any]] = []
    auth_expired_list: list[dict[str, Any]] = []

    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid:
            continue
        tname = str(t.get("name") or tid)
        archived = bool(t.get("archived", False))
        enabled = bool(t.get("enabled", True)) and not archived
        if enabled:
            enabled_projects += 1

        run_info = runs.get(tid) if isinstance(runs.get(tid), Mapping) else {}
        is_active_now = tid in active_tids
        range_filter = parse_range_filter_from_args(str(t.get("args") or ""))

        # 查找业务台账 CSV（逐层校验项目与 data 目录边界，阻断跨项目软链/Junction 逃逸）
        csv_stats: Optional[dict[str, Any]] = None
        safe_data_dirs = _resolve_safe_task_data_dirs(root_dir, shared_dir, tid)
        csv_candidates: list[Path] = []
        for sdir in safe_data_dirs:
            csv_candidates.append(sdir / "daily" / f"daily_tasks_{target_date}.csv")
            csv_candidates.append(sdir / f"daily_tasks_{target_date}.csv")
        for sdir in safe_data_dirs:
            # 存在 V2 daily 目录且查历史日期缺当日表时，不再回退 accounts.csv
            if target_date != today_utc and (sdir / "daily").is_dir():
                continue
            csv_candidates.append(sdir / "accounts.csv")
        for cand_csv in csv_candidates:
            safe_csv = next(
                (sd for sd in safe_data_dirs if _safe_resolve_inside(cand_csv, sd) is not None),
                None,
            )
            if safe_csv is None:
                continue
            resolved_csv = _safe_resolve_inside(cand_csv, safe_csv)
            if resolved_csv is not None and resolved_csv.is_file():
                csv_stats = summarize_project_csv_cached(resolved_csv, target_date=target_date, range_filter=range_filter)
                if csv_stats is not None:
                    break

        if csv_stats is not None:
            p_total = csv_stats["total"]
            p_success = csv_stats["success"]
            p_failed = csv_stats["failed"]
            p_running = csv_stats["running"]
            p_pending = csv_stats["pending"]
            p_skipped = csv_stats["skipped"]
            p_skipped_done = csv_stats.get("skipped_done", p_skipped)
            p_skipped_other = csv_stats.get("skipped_other", 0)
            p_points = csv_stats.get("points_total", 0)
            p_invites = csv_stats.get("invites_total", 0)
            p_actions = csv_stats["actions"]
        else:
            sm = run_info.get("summary") if isinstance(run_info.get("summary"), Mapping) else {}
            p_total = int(sm.get("total") or 0)
            p_success = int(sm.get("success") or 0)
            p_failed = int(sm.get("failed") or 0)
            p_skipped = int(sm.get("skipped") or 0)
            p_skipped_done = p_skipped
            p_skipped_other = 0
            p_running = 0
            p_pending = max(0, p_total - p_success - p_failed - p_skipped)
            p_points = 0
            p_invites = 0
            p_actions = {"发币": 0, "买入": 0, "卖出": 0, "清仓": 0}

        # 有效完成数 = 本日新增成功 + 当日已完成跳过（仅计 skipped_done，排除冷却跳过虚高）
        p_done = p_success + p_skipped_done
        comp_rate = round(p_done / p_total * 100, 1) if p_total > 0 else None
        attempted = p_done + p_failed
        succ_rate = round(p_done / attempted * 100, 1) if attempted > 0 else None

        log_launches = count_launches_from_logs(logs_dir, tid, target_date)
        reset_map = (
            daily_state.get("reset_history", {})
            if (state_matches_date and isinstance(daily_state.get("reset_history"), Mapping))
            else {}
        )
        reset_info = reset_map.get(tid) if isinstance(reset_map.get(tid), Mapping) else {}
        reset_hist = list(reset_info.get("launch_history") or [])
        cur_hist = list(run_info.get("launch_history") or []) if state_matches_date else []
        launch_history = (reset_hist + cur_hist)[-20:]
        state_launches = max(
            int(run_info.get("launch_count") or (1 if run_info else 0)) if state_matches_date else 0,
            len(launch_history),
        )
        launch_count = max(log_launches, state_launches)

        raw_status = str(run_info.get("status") or "").strip().upper() if run_info else ""
        # 若进程已不在真实活跃列表，绝不沿用 daily_state 中残留的 RUNNING
        if raw_status == "RUNNING" and not is_active_now:
            raw_status = ""

        if is_active_now:
            status = "RUNNING"
        elif archived:
            status = "ARCHIVED"
        elif not enabled and launch_count == 0 and p_done == 0 and p_failed == 0:
            status = "PAUSED"
        elif raw_status == "TIMEOUT":
            status = "TIMEOUT"
        elif p_total > 0:
            if p_done == 0 and p_failed == 0:
                if raw_status in ("FAILED", "TIMEOUT", "STOPPED", "ERROR"):
                    status = raw_status
                else:
                    status = "PENDING"
            elif p_failed == 0 and p_pending == 0 and p_running == 0:
                status = "SUCCESS"
            elif p_failed > 0 and p_done > 0:
                status = "PARTIAL"
            elif p_failed > 0 and p_done == 0:
                status = "FAILED"
            else:
                status = raw_status if raw_status in ("SUCCESS", "PARTIAL", "FAILED") else "PARTIAL"
        elif raw_status:
            status = raw_status
        elif not enabled:
            status = "PAUSED"
        else:
            status = "PENDING"

        # 逾期未启动（漏跑）检测：仅针对今日已启用项目，过排期+宽限期仍 0 启动、0 进度且非满并发排队
        schedule_health = "ok"
        overdue_minutes = 0
        utime_str = str(t.get("utc_time") or "").strip()
        if (
            target_date == today_utc
            and enabled
            and status == "PENDING"
            and launch_count == 0
            and p_done == 0
            and p_failed == 0
            and not is_active_now
            and re.fullmatch(r"^(?:[01]\d|2[0-3]):[0-5]\d$", utime_str)
        ):
            sh_h, sh_m = utime_str.split(":", 1)
            sched_min = int(sh_h) * 60 + int(sh_m)
            try:
                grace_min = max(5, min(int(t.get("grace_minutes", 30) or 30), 720))
            except (TypeError, ValueError):
                grace_min = 30
            if now_utc_minutes >= sched_min + grace_min:
                if len(active_tids) >= max(1, int(max_concurrent)):
                    schedule_health = "queued_slot"
                else:
                    schedule_health = "overdue"
                    overdue_minutes = now_utc_minutes - sched_min
                    status = "OVERDUE"

        # 统一 4 态口径供前端使用: running | error | warn | completed | pending
        all_done_clean = p_total > 0 and p_done == p_total and p_failed == 0 and p_pending == 0 and p_running == 0
        if is_active_now:
            ui_status = "running"
        elif all_done_clean or (p_total == 0 and raw_status == "SUCCESS"):
            ui_status = "completed"
        elif (
            raw_status in ("FAILED", "ERROR", "TIMEOUT", "STOPPED")
            or p_failed > 0
            or status in ("FAILED", "ERROR", "TIMEOUT", "PARTIAL")
        ):
            ui_status = "error"
        elif status == "OVERDUE":
            ui_status = "warn"
        else:
            ui_status = "pending"

        if status == "RUNNING":
            running_projects += 1

        recent_errors = extract_recent_errors(logs_dir, tid, target_date, limit=3)
        has_unhealed_issue = bool(p_failed > 0 or status in ("FAILED", "PARTIAL", "ERROR", "TIMEOUT"))
        auth_expired, auth_error_hint = (
            detect_project_auth_expired(
                logs_dir,
                tid,
                target_date,
                recent_errors=recent_errors,
                all_done_clean=all_done_clean,
            )
            if (has_unhealed_issue or (launch_count > 0 and p_done == 0 and not all_done_clean))
            else (False, "")
        )
        if schedule_health == "overdue":
            overdue_list.append({
                "id": tid,
                "name": tname,
                "utc_time": utime_str,
                "overdue_minutes": overdue_minutes,
            })
        if auth_expired:
            auth_expired_list.append({
                "id": tid,
                "name": tname,
                "hint": auth_error_hint,
            })

        if is_active_now:
            cur_hb_state = "running"
        elif all_done_clean or (p_total == 0 and status == "SUCCESS"):
            cur_hb_state = "ok"
        elif status in ("FAILED", "TIMEOUT", "ERROR") and p_done == 0:
            cur_hb_state = "fail"
        elif p_done > 0 and (p_failed > 0 or p_done < p_total):
            cur_hb_state = "partial"
        elif p_failed > 0:
            cur_hb_state = "fail"
        else:
            cur_hb_state = "none"

        cur_hb_cell = {
            "date": target_date,
            "state": cur_hb_state,
            "done": p_done,
            "total": p_total,
            "failed": p_failed,
            "rate": comp_rate,
        }
        heartbeat_14d = build_project_heartbeat_14d(
            safe_data_dirs,
            logs_dir,
            tid,
            target_date,
            range_filter=range_filter,
            current_day_cell=cur_hb_cell,
            days=14,
        )
        cur_elapsed = run_info.get("elapsed_sec") if (run_info and status != "RUNNING") else None
        duration_trend = build_project_duration_trend(
            shared_dir,
            logs_dir,
            tid,
            current_elapsed_sec=cur_elapsed if isinstance(cur_elapsed, (int, float)) else None,
            current_date=target_date,
            current_status=status,
        )

        # 生成单项目简洁业务战果摘要（兼顾交易类项目的动作次数与签到/积分/拉新类项目的积分和邀请数）
        fruit_parts: list[str] = []
        for ak, av in p_actions.items():
            if av > 0:
                fruit_parts.append(f"{ak} {av}")
        if p_points > 0:
            fruit_parts.append(f"积分 {p_points:,}")
        if p_invites > 0:
            fruit_parts.append(f"邀请 {p_invites}")
        if not fruit_parts and p_total > 0:
            if p_skipped > 0:
                fruit_parts.append(f"新增 {p_success} · 跳过 {p_skipped}")
            elif p_done > 0:
                fruit_parts.append(f"已完成 {p_done}/{p_total} 号")
        fruit_summary = " · ".join(fruit_parts) if fruit_parts else ("待执行" if status == "PENDING" else "")

        project_items.append({
            "id": tid,
            "name": tname,
            "status": status,
            "ui_status": ui_status,
            "raw_status": raw_status,
            "enabled": enabled,
            "archived": archived,
            "utc_time": str(t.get("utc_time") or ""),
            "total": p_total,
            "success": p_success,
            "effective_done": p_done,
            "failed": p_failed,
            "running": p_running,
            "pending": p_pending,
            "skipped": p_skipped,
            "skipped_done": p_skipped_done,
            "skipped_other": p_skipped_other,
            "points_total": p_points,
            "invites_total": p_invites,
            "fruit_summary": fruit_summary,
            "completion_rate": comp_rate,
            "success_rate": succ_rate,
            "launch_count": launch_count,
            "launch_history": launch_history,
            "actions": p_actions,
            "elapsed_sec": run_info.get("elapsed_sec") if run_info else None,
            "last_utc_time": str(run_info.get("utc_time") or "") if run_info else "",
            "recent_errors": recent_errors,
            "schedule_health": schedule_health,
            "overdue_minutes": overdue_minutes,
            "auth_expired": auth_expired,
            "auth_error_hint": auth_error_hint,
            "heartbeat_14d": heartbeat_14d,
            "duration_trend": duration_trend,
        })

        total_launches += launch_count
        # 已暂停/归档且今日从未运行过的项目不计入全局今日进度分母，避免拉低整体完成率
        include_in_global = enabled or launch_count > 0 or p_done > 0 or p_failed > 0 or is_active_now
        if include_in_global:
            acc_total += p_total
            acc_success += p_success
            acc_failed += p_failed
            acc_running += p_running
            acc_pending += p_pending
            acc_skipped += p_skipped
        for k in actions_total:
            actions_total[k] += p_actions.get(k, 0)

    acc_done_total = sum(
        int(it.get("effective_done") or 0)
        for it in project_items
        if it.get("enabled")
        or int(it.get("launch_count") or 0) > 0
        or int(it.get("effective_done") or 0) > 0
        or int(it.get("failed") or 0) > 0
        or str(it.get("status") or "") == "RUNNING"
    )
    overall_completion = round(acc_done_total / acc_total * 100, 1) if acc_total > 0 else None
    overall_attempted = acc_done_total + acc_failed
    overall_success = round(acc_done_total / overall_attempted * 100, 1) if overall_attempted > 0 else None

    available_dates = _collect_available_dates(root_dir, logs_dir, today_utc)
    if target_date not in available_dates:
        available_dates = sorted({target_date, *available_dates}, reverse=True)[:14]

    summary = {
        "total_projects": tot_projects,
        "enabled_projects": enabled_projects,
        "running_projects": running_projects,
        "total_launches": total_launches,
        "accounts_total": acc_total,
        "accounts_success": acc_success,
        "accounts_failed": acc_failed,
        "accounts_running": acc_running,
        "accounts_pending": acc_pending,
        "accounts_skipped": acc_skipped,
        "overall_completion_rate": overall_completion,
        "overall_success_rate": overall_success,
        "actions_summary": actions_total,
        "overdue_projects": len(overdue_list),
        "overdue_list": overdue_list,
        "auth_expired_projects": len(auth_expired_list),
        "auth_expired_list": auth_expired_list,
    }

    markdown_report = _render_markdown_summary(target_date, summary, project_items)
    return {
        "utc_date": target_date,
        "summary": summary,
        "projects": project_items,
        "available_dates": available_dates,
        "markdown_report": markdown_report,
    }


def _render_markdown_summary(target_date: str, summary: dict[str, Any], items: list[dict[str, Any]]) -> str:
    comp_txt = f"{summary['overall_completion_rate']}%" if summary["overall_completion_rate"] is not None else "-"
    succ_txt = f"{summary['overall_success_rate']}%" if summary["overall_success_rate"] is not None else "-"
    lines = [
        f"# 📊 Auto-Factory 每日运行统计日报 ({target_date} UTC)",
        "",
        f"- **总进度**：`{summary['accounts_success']} / {summary['accounts_total']}`（完成率 `{comp_txt}` · 执行成功率 `{succ_txt}` · 失败 `{summary['accounts_failed']}` · 进行中 `{summary['accounts_running']}`）",
        f"- **项目与启动**：共 `{summary['total_projects']}` 个项目（启用 `{summary['enabled_projects']}` · 运行中 `{summary['running_projects']}`）· 今日累计启动 `{summary['total_launches']}` 次",
    ]
    acts = summary.get("actions_summary") or {}
    act_parts = [f"{k} {v}" for k, v in acts.items() if v > 0]
    if act_parts:
        lines.append(f"- **业务成果汇总**：{' / '.join(act_parts)}")
    lines.extend([
        "",
        "| 项目 | 状态 | 完成 / 总数 | 完成率 | 成功率 | 启动次数 | 耗时 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for it in items:
        progress = f"{it['effective_done']} / {it['total']}" if it["total"] > 0 else "-"
        c_str = f"{it['completion_rate']}%" if it["completion_rate"] is not None else "-"
        s_str = f"{it['success_rate']}%" if it["success_rate"] is not None else "-"
        el_str = f"{it['elapsed_sec']}s" if it["elapsed_sec"] is not None else "-"
        lines.append(
            f"| `{it['id']}` ({it['name']}) | {it['status']} | {progress} | {c_str} | {s_str} | {it['launch_count']} 次 | {el_str} |"
        )
    return "\n".join(lines) + "\n"


def parse_strict_date(date_str: str) -> str:
    """严格校验 YYYY-MM-DD 公历日期，合法则返回规范化字符串，否则抛出 ValueError。"""
    cleaned = str(date_str or "").strip()
    if not SAFE_DATE_RE.fullmatch(cleaned):
        raise ValueError(f"日期格式必须为 YYYY-MM-DD: {date_str!r}")
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"无效的公历日期: {date_str!r}") from exc
    return cleaned


def mask_wallet_display(raw_val: str) -> str:
    """强制脱敏钱包地址为 `前6…后4`，绝不输出完整地址或长十六进制串。"""
    val = str(raw_val or "").strip()
    if not val:
        return ""
    if (".." in val or "…" in val) and len(val) <= 18:
        return val
    if len(val) > 12:
        return f"{val[:6]}…{val[-4:]}"
    if len(val) > 6:
        return f"{val[:3]}…{val[-2:]}"
    return "***"


def sanitize_reason_text(raw: str) -> str:
    """脱敏失败/跳过原因文本，掩码疑似密钥/Token/长十六进制并限制长度。"""
    txt = str(raw or "").strip().replace("\r", " ").replace("\n", " ")
    if not txt:
        return ""
    txt = _SENSITIVE_REASON_RE.sub("[REDACTED]", txt)
    if len(txt) > 160:
        return txt[:157] + "..."
    return txt


def compress_indices_list(indices: Sequence[int]) -> str:
    """将正整数账号编号列表去重排序并压缩为多段范围字符串（如 `2,17-19,45`）。"""
    nums = sorted({int(x) for x in indices if int(x) > 0})
    if not nums:
        return ""
    ranges: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(ranges)


def _safe_resolve_inside(cand: Path, base_dir: Path) -> Optional[Path]:
    try:
        base_resolved = base_dir.resolve()
        cand_resolved = cand.resolve()
        cand_resolved.relative_to(base_resolved)
    except (OSError, ValueError):
        return None
    return cand_resolved


def _resolve_safe_task_data_dirs(root_dir: Path, shared_dir: Path, tid: str) -> list[Path]:
    """逐级校验 projects/<tid>/data，彻底阻断跨项目 symlink/Junction 与 root 外逃逸。"""
    if not tid or not SAFE_TASK_ID_RE.fullmatch(tid):
        return []
    safe_dirs: list[Path] = []
    for base in (shared_dir, root_dir):
        proj_base = base / "projects"
        if not proj_base.is_dir():
            continue
        proj_dir = _safe_resolve_inside(proj_base / tid, proj_base)
        if proj_dir is None or proj_dir.name != tid or not proj_dir.is_dir():
            continue
        data_dir = _safe_resolve_inside(proj_dir / "data", proj_dir)
        if data_dir is not None and data_dir.is_dir() and data_dir not in safe_dirs:
            safe_dirs.append(data_dir)
    return safe_dirs


def read_sanitized_daily_accounts(
    root_dir: Path,
    task_id: str,
    target_date: str,
    *,
    is_today: bool,
) -> dict[str, Any]:
    """
    严格白名单读取项目账号台账（逐层校验项目/数据目录边界，禁止任何路径逃逸/软链逃逸/敏感列回传）。
    - 历史日期（is_today=False）：仅读 daily_tasks_<date>.csv，缺失不回退 accounts.csv；
    - 今日（is_today=True）：优先 daily_tasks_<date>.csv，缺失才回退只读展示 accounts.csv（无日期戳状态标 unverified）。
    """
    tid = str(task_id or "").strip()
    if not tid or not SAFE_TASK_ID_RE.fullmatch(tid):
        raise ValueError(f"非法项目 ID: {task_id!r}")
    date_clean = parse_strict_date(target_date)

    root_resolved = Path(root_dir).expanduser().resolve()
    shared_dir, _ = _resolve_logs_and_shared_dirs(root_resolved)
    safe_data_dirs = _resolve_safe_task_data_dirs(root_resolved, shared_dir, tid)

    candidates: list[tuple[Path, Path, str]] = []
    for safe_data in safe_data_dirs:
        candidates.append((safe_data, safe_data / "daily" / f"daily_tasks_{date_clean}.csv", "daily_csv"))
        candidates.append((safe_data, safe_data / f"daily_tasks_{date_clean}.csv", "daily_csv"))
    if is_today:
        for safe_data in safe_data_dirs:
            candidates.append((safe_data, safe_data / "accounts.csv", "accounts_fallback"))

    chosen_file: Optional[Path] = None
    source = "none"
    for data_root, cand_path, cand_src in candidates:
        safe_csv = _safe_resolve_inside(cand_path, data_root)
        if safe_csv is not None and safe_csv.is_file():
            chosen_file = safe_csv
            source = cand_src
            break

    empty_summary = {
        "total": 0,
        "completed": 0,
        "skipped_done": 0,
        "skipped_other": 0,
        "failed": 0,
        "running": 0,
        "pending": 0,
        "unverified": 0,
    }
    if chosen_file is None:
        return {
            "ok": True,
            "task_id": tid,
            "date": date_clean,
            "is_today": bool(is_today),
            "available": False,
            "source": "none",
            "rerunnable_failed": False,
            "rerunnable_selection": False,
            "snapshot_version": "",
            "summary": empty_summary,
            "failed_indices": [],
            "failed_range": "",
            "rows": [],
        }

    st_stat = chosen_file.stat()
    snapshot_version = f"{int(st_stat.st_mtime_ns)}:{int(st_stat.st_size)}"
    rows_out: list[dict[str, Any]] = []
    summary = dict(empty_summary)
    failed_indices: list[int] = []
    max_index = 0

    with open(chosen_file, encoding="utf-8-sig", newline="", errors="replace") as fp:
        reader = csv.DictReader(fp)
        fields = set(reader.fieldnames or [])
        has_cn_status = "状态" in fields
        has_en_status = ("Status" in fields) or ("CooldownUntilUTC" in fields) or ("SkipReason" in fields)

        for row in reader:
            raw_idx = ""
            for idx_col in ("序号", "Index", "号", "index"):
                if idx_col in fields and str(row.get(idx_col) or "").strip():
                    raw_idx = str(row.get(idx_col) or "").strip()
                    break
            idx_val: Optional[int] = int(raw_idx) if raw_idx.isdigit() and int(raw_idx) > 0 else None
            if idx_val is not None and idx_val > max_index:
                max_index = idx_val

            raw_wallet = ""
            for w_col in ("钱包摘要", "钱包地址", "WalletAddress", "Address", "wallet"):
                if w_col in fields and str(row.get(w_col) or "").strip():
                    raw_wallet = str(row.get(w_col) or "").strip()
                    break
            wallet_masked = mask_wallet_display(raw_wallet)

            raw_status = ""
            norm_status = "pending"
            if has_cn_status or not has_en_status:
                raw_status = str(row.get("状态") or "").strip()
                raw_up = raw_status.upper()
                if raw_status in _CN_SUCCESS_VALUES or raw_up in _CN_SUCCESS_VALUES:
                    norm_status = "completed"
                elif raw_status in _CN_FAILED_VALUES or raw_up in _CN_FAILED_VALUES:
                    norm_status = "failed"
                elif raw_status in _CN_RUNNING_VALUES or raw_up in _CN_RUNNING_VALUES:
                    norm_status = "running"
                elif raw_status in _CN_SKIPPED_VALUES or raw_up in _CN_SKIPPED_VALUES:
                    norm_status = (
                        "skipped_other"
                        if (raw_status == "冷却中" or raw_up == "COOLDOWN")
                        else _classify_cn_skip(row)
                    )
                elif raw_status in ("", "待跑", "待执行", "PENDING") or raw_up == "PENDING":
                    norm_status = "pending"
                else:
                    norm_status = "unverified" if source == "accounts_fallback" else "pending"
            else:
                raw_status = str(row.get("Status") or "").strip()
                up = raw_status.upper()
                skip_reason = str(row.get("SkipReason") or "").strip()
                cooldown = str(row.get("CooldownUntilUTC") or "").strip()[:10]
                if skip_reason or (cooldown and date_clean <= cooldown):
                    norm_status = "skipped_other"
                elif not up:
                    norm_status = "pending"
                elif up in (f"DONE_{date_clean}", f"SUCCESS_{date_clean}"):
                    norm_status = "completed"
                elif up in (f"FAILED_{date_clean}", f"PARTIAL_{date_clean}"):
                    norm_status = "failed"
                elif up == f"SKIPPED_{date_clean}":
                    norm_status = "skipped_done"
                elif up == "RUNNING":
                    norm_status = "running"
                elif up in ("DONE", "SUCCESS"):
                    norm_status = "completed" if source == "daily_csv" else "unverified"
                elif up in ("FAILED", "PARTIAL"):
                    norm_status = "failed" if source == "daily_csv" else "unverified"
                elif up == "SKIPPED":
                    norm_status = _classify_cn_skip(row) if source == "daily_csv" else "unverified"
                else:
                    norm_status = "unverified"

            points_val: Optional[float | int] = None
            for p_col in ("积分", "Points"):
                if p_col in fields:
                    p_raw = str(row.get(p_col) or "").strip()
                    if p_raw:
                        try:
                            fval = float(p_raw)
                            points_val = int(fval) if fval.is_integer() else round(fval, 4)
                            break
                        except ValueError:
                            pass

            reason_raw = ""
            for r_col in ("失败原因", "LastError", "SkipReason"):
                if r_col in fields and str(row.get(r_col) or "").strip():
                    reason_raw = str(row.get(r_col) or "").strip()
                    break
            reason_clean = sanitize_reason_text(reason_raw)

            updated_at = ""
            for u_col in ("更新时间", "LastRunUTC"):
                if u_col in fields and str(row.get(u_col) or "").strip():
                    updated_at = str(row.get(u_col) or "").strip()[:32]
                    break

            summary["total"] += 1
            if norm_status in summary:
                summary[norm_status] += 1
            if norm_status == "failed" and idx_val is not None:
                failed_indices.append(idx_val)

            rows_out.append({
                "index": idx_val,
                "wallet_masked": wallet_masked,
                "status": norm_status,
                "raw_status": raw_status[:32],
                "points": points_val,
                "reason": reason_clean,
                "updated_at": updated_at,
            })

    dedup_failed = sorted(set(failed_indices))
    return {
        "ok": True,
        "task_id": tid,
        "date": date_clean,
        "is_today": bool(is_today),
        "available": True,
        "source": source,
        "rerunnable_failed": source == "daily_csv" and len(dedup_failed) > 0,
        "rerunnable_selection": bool(is_today and max_index > 0),
        "max_index": max_index,
        "snapshot_version": snapshot_version,
        "summary": summary,
        "failed_indices": dedup_failed,
        "failed_range": compress_indices_list(dedup_failed),
        "rows": rows_out,
    }

