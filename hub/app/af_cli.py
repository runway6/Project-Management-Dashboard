from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any, Mapping, Sequence

SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RANGE_TOKEN_RE = re.compile(r"^(?:\d+|\d+-\d+)(?:,(?:\d+|\d+-\d+))*$")

_ACTION_CHOICES_RE = re.compile(
    r"""add_argument\(\s*['"]--action['"][^)]*?choices\s*=\s*[\[\(]([^\]\)]+)[\]\)]""",
    re.S,
)
_SUPPORTED_ACTIONS_RE = re.compile(
    r"""SUPPORTED_ACTIONS(?:\s*:\s*[^=]+)?\s*=\s*[\[\(]([^\]\)]+)[\]\)]""",
    re.S,
)
_QUOTED_STR_RE = re.compile(r"""['"]([A-Za-z0-9_\-]+)['"]""")
_ACT_BRANCH_EQ_RE = re.compile(r"""\b(?:if|elif)\s+(?:act|action)\s*==\s*['"]([A-Za-z0-9_\-]+)['"]""")
_ACT_BRANCH_IN_RE = re.compile(r"""\b(?:if|elif)\s+(?:act|action)\s+in\s*\(([^)]+)\)""")
_JS_ACT_BRANCH_RE = re.compile(r"""\b(?:act|action)\s*===?\s*['"]([A-Za-z0-9_\-]+)['"]""")
_DECLARED_LONG_FLAG_RE = re.compile(r"""['"](--[A-Za-z][A-Za-z0-9_-]{1,48})['"]""")
_CUSTOM_FLAG_RE = re.compile(r"^--[A-Za-z][A-Za-z0-9_-]{1,48}$")
_SAFE_CUSTOM_VAL_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")
_CORE_CLI_FLAGS = frozenset({"--auto", "--once", "--action", "--range", "--workers", "--threads", "--force"})
_AUX_SOURCE_REL_PATHS = (
    "app/workflow.py",
    "app/workflow.js",
    "app/cli.py",
    "app/cli.js",
    "ui/menu.py",
    "ui/menu.js",
)

_ACTION_LABELS: dict[str, str] = {
    "daily": "daily — 日常任务（默认定时流程）",
    "query": "query — 只读查询模式（刷新积分/余额，不发交易）",
    "force": "force — 强制重跑（忽略今日已完成标记）",
    "preflight": "preflight — 环境与代理只读体检",
    "onetime": "onetime — 一次性建号/绑定流程",
    "all": "all — 全量执行",
    "check": "check — 配置与连通性自检",
}


def _safe_resolve_inside(cand: Path, base_dir: Path) -> Path:
    base_resolved = base_dir.resolve()
    cand_resolved = cand.resolve()
    cand_resolved.relative_to(base_resolved)
    return cand_resolved


def _resolve_base_dir(root: Path) -> Path:
    cur = root / "current"
    if cur.exists():
        return cur.resolve()
    return root.resolve()


def _detect_auto_flag(runner_type: str, text: str, default_args_tokens: Sequence[str]) -> str:
    if "--auto" in default_args_tokens:
        return "--auto"
    if "--once" in default_args_tokens:
        return "--once"
    if "--auto" in text:
        return "--auto"
    if runner_type in ("node", "js", "nodejs"):
        return "--once" if ("--once" in text or not text) else ""
    return ""


def parse_args_defaults(args_str: str, workers_flag: str = "--workers") -> dict[str, Any]:
    raw = str(args_str or "").strip()
    if not raw:
        return {
            "action": "daily",
            "range": "all",
            "workers": None,
            "force_flag": False,
            "auto_flag": "",
            "raw": "",
            "tokens": [],
        }
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    action = ""
    range_val = ""
    workers_val: int | None = None
    force_flag = False
    auto_flag = ""

    wflags = {workers_flag} if workers_flag else set()
    wflags.update({"--workers", "--threads"})

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--auto", "--once"):
            auto_flag = tok
        elif tok == "--force":
            force_flag = True
        elif tok == "--action" and i + 1 < len(tokens):
            action = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--action="):
            action = tok.split("=", 1)[1].strip()
        elif tok == "--range" and i + 1 < len(tokens):
            range_val = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--range="):
            range_val = tok.split("=", 1)[1].strip()
        elif tok in wflags and i + 1 < len(tokens):
            nxt = tokens[i + 1].strip()
            if nxt.isdigit():
                workers_val = int(nxt)
            i += 1
        elif any(tok.startswith(wf + "=") for wf in wflags):
            val_part = tok.split("=", 1)[1].strip()
            if val_part.isdigit():
                workers_val = int(val_part)
        i += 1

    return {
        "action": action or "daily",
        "range": range_val or "all",
        "workers": workers_val,
        "force_flag": force_flag,
        "auto_flag": auto_flag,
        "raw": raw,
        "tokens": tokens,
    }


def _extract_static_actions(text: str) -> list[str]:
    if not text:
        return []
    raw_actions: list[str] = []
    m_choices = _ACTION_CHOICES_RE.search(text)
    if m_choices:
        raw_actions = _QUOTED_STR_RE.findall(m_choices.group(1))
        if "SUPPORTED_ACTIONS" in m_choices.group(1) or not raw_actions:
            raw_actions = []
    if not raw_actions:
        m_sup = _SUPPORTED_ACTIONS_RE.search(text)
        if m_sup:
            raw_actions = list(_QUOTED_STR_RE.findall(m_sup.group(1)))
    if not raw_actions:
        main_idx = text.find("def main(")
        cli_body = text[main_idx:] if main_idx >= 0 else text
        hits: list[tuple[int, str]] = []
        for m in _ACT_BRANCH_EQ_RE.finditer(cli_body):
            hits.append((m.start(), m.group(1)))
        for m in _ACT_BRANCH_IN_RE.finditer(cli_body):
            for val in _QUOTED_STR_RE.findall(m.group(1)):
                hits.append((m.start(), val))
        for m in _JS_ACT_BRANCH_RE.finditer(text):
            hits.append((m.start(), m.group(1)))
        hits.sort(key=lambda x: x[0])
        seen: set[str] = set()
        for _, act in hits:
            if act not in seen:
                seen.add(act)
                raw_actions.append(act)
    if "daily" in raw_actions:
        raw_actions = ["daily"] + [a for a in raw_actions if a != "daily"]
    return raw_actions


def _extract_declared_custom_flags(text: str, manifest_data: Mapping[str, Any]) -> list[str]:
    found: set[str] = set()
    for m in _DECLARED_LONG_FLAG_RE.finditer(text or ""):
        flag = m.group(1)
        if flag not in _CORE_CLI_FLAGS and _CUSTOM_FLAG_RE.fullmatch(flag):
            found.add(flag)
    raw_extra = manifest_data.get("extra_flags")
    if isinstance(raw_extra, list):
        for item in raw_extra:
            flag = str(item or "").strip()
            if flag not in _CORE_CLI_FLAGS and _CUSTOM_FLAG_RE.fullmatch(flag):
                found.add(flag)
    return sorted(found)


def inspect_task_cli(root: Path, task: Mapping[str, Any]) -> dict[str, Any]:
    """
    纯静态、安全地探测已登记项目的 CLI 能力与默认参数（绝不导入 panel_server 或读取 config/）。
    校验 projects/<id> 与入口/拆分业务模块/manifest 路径均位于允许目录内，防范符号链接与 Windows Junction 逃逸。
    """
    tid = str(task.get("id") or "").strip()
    if not tid or not SAFE_TASK_ID_RE.fullmatch(tid):
        raise ValueError(f"非法项目 ID: {tid!r}")

    base_dir = _resolve_base_dir(Path(root).expanduser().resolve())
    projects_base = (base_dir / "projects").resolve()
    proj_dir = _safe_resolve_inside(projects_base / tid, projects_base)

    entry_rel = str(task.get("entry") or f"projects/{tid}/main.py").strip()
    if not entry_rel:
        entry_rel = f"projects/{tid}/main.py"
    entry_path = _safe_resolve_inside(base_dir / entry_rel, proj_dir)

    text = ""
    if entry_path.is_file():
        text = entry_path.read_text(encoding="utf-8", errors="ignore")

    aux_texts: list[str] = []
    for rel_aux in _AUX_SOURCE_REL_PATHS:
        cand_aux = proj_dir / rel_aux
        if not cand_aux.exists() or cand_aux.is_symlink():
            continue
        try:
            safe_aux = _safe_resolve_inside(cand_aux, proj_dir)
            if safe_aux.is_file() and safe_aux != entry_path:
                aux_texts.append(safe_aux.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError):
            continue
    combined_text = "\n".join([t for t in (text, *aux_texts) if t])

    runner_type = str(task.get("type") or "python").strip().lower()
    raw_args = str(task.get("args") or "").strip()
    default_tokens = parse_args_defaults(raw_args)["tokens"]

    manifest_data: dict[str, Any] = {}
    manifest_cand = proj_dir / ".autofactory_actions.json"
    if manifest_cand.exists():
        manifest_safe = _safe_resolve_inside(manifest_cand, proj_dir)
        if manifest_safe.is_file():
            try:
                parsed = json.loads(manifest_safe.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    manifest_data = parsed
            except Exception:
                manifest_data = {}

    # 仅按白名单字段提取，避免透传无关或潜在自定义扩展字段
    actions_out: list[dict[str, str]] = []
    seen_acts: set[str] = set()
    raw_manifest_actions = manifest_data.get("actions")
    has_manifest_actions = isinstance(raw_manifest_actions, list) and len(raw_manifest_actions) > 0
    if has_manifest_actions:
        for item in raw_manifest_actions:
            if not isinstance(item, Mapping):
                continue
            val = str(item.get("value") or "").strip()
            if not val or not SAFE_TASK_ID_RE.fullmatch(val) or val in seen_acts:
                continue
            seen_acts.add(val)
            lbl = str(item.get("label") or _ACTION_LABELS.get(val, val)).strip()
            actions_out.append({"value": val, "label": lbl[:160]})
    else:
        extracted = _extract_static_actions(combined_text)
        if not extracted and "--action" in combined_text and ("workflow" in combined_text or "accountStore" in combined_text):
            extracted = ["daily", "query", "force", "preflight"]
        for act in extracted:
            if act not in seen_acts and SAFE_TASK_ID_RE.fullmatch(act):
                seen_acts.add(act)
                actions_out.append({"value": act, "label": _ACTION_LABELS.get(act, f"{act} — 项目流程")})

    # 若默认 args 中指定了自定义 action，确保它在可选列表内
    defaults_pre = parse_args_defaults(raw_args)
    has_explicit_default_action = any(
        t == "--action" or t.startswith("--action=") for t in default_tokens
    )
    if (
        (has_explicit_default_action or actions_out)
        and defaults_pre["action"]
        and defaults_pre["action"] not in seen_acts
        and SAFE_TASK_ID_RE.fullmatch(defaults_pre["action"])
    ):
        val = defaults_pre["action"]
        seen_acts.add(val)
        actions_out.insert(0, {"value": val, "label": _ACTION_LABELS.get(val, f"{val} — 默认流程")})

    supports_action = (
        bool(manifest_data["supports_action"])
        if "supports_action" in manifest_data
        else bool(
            has_manifest_actions
            or "--action" in combined_text
            or has_explicit_default_action
            or len(actions_out) > 0
        )
    )
    if not actions_out:
        actions_out.append({"value": "daily", "label": _ACTION_LABELS["daily"]})

    # auto_flag 优先采信默认 args 或源码真实声明，修复 Node 项目实际用 --auto 被误判成 --once 的问题
    manifest_auto = str(manifest_data.get("auto_flag") or "").strip()
    detected_auto = _detect_auto_flag(runner_type, combined_text, default_tokens)
    if defaults_pre["auto_flag"]:
        auto_flag = defaults_pre["auto_flag"]
    elif manifest_auto in ("--auto", "--once") and (manifest_auto in combined_text or not combined_text):
        auto_flag = manifest_auto
    else:
        auto_flag = detected_auto or (manifest_auto if manifest_auto in ("--auto", "--once") else "")

    workers_flag = str(manifest_data.get("workers_flag") or "").strip()
    if workers_flag not in ("--workers", "--threads", ""):
        workers_flag = ""
    if not workers_flag:
        if "--workers" in combined_text or "--workers" in default_tokens:
            workers_flag = "--workers"
        elif "--threads" in combined_text or "--threads" in default_tokens:
            workers_flag = "--threads"

    supports_range = bool(manifest_data["supports_range"]) if "supports_range" in manifest_data else (
        ("--range" in combined_text or "--range" in default_tokens) if combined_text else False
    )
    has_standard_range_helper = any(
        tok in combined_text
        for tok in (
            "parse_account_range",
            "parseRange",
            "parseRangeSpec",
            "_parse_range",
            "AccountLedgerStore",
            "storage_account",
            'split(",")',
            "split(',')",
        )
    )
    supports_multi_range = (
        bool(manifest_data["supports_multi_range"])
        if "supports_multi_range" in manifest_data
        else bool(
            supports_range
            and (
                has_standard_range_helper
                or re.search(r"\d+(?:-\d+)?,\d+(?:-\d+)?", combined_text) is not None
            )
        )
    )
    supports_force = (
        bool(manifest_data["supports_force"])
        if "supports_force" in manifest_data
        else ("--force" in combined_text or "--force" in default_tokens)
    )
    allowed_custom_flags = _extract_declared_custom_flags(combined_text, manifest_data)

    defaults = parse_args_defaults(raw_args, workers_flag=workers_flag or "--workers")
    defaults.pop("tokens", None)

    return {
        "task_id": tid,
        "type": runner_type,
        "auto_flag": auto_flag,
        "workers_flag": workers_flag,
        "supports_action": supports_action,
        "supports_range": supports_range,
        "supports_multi_range": supports_multi_range,
        "supports_force": supports_force,
        "allowed_custom_flags": allowed_custom_flags,
        "actions": actions_out,
        "defaults": defaults,
    }


def compress_indices(indices: Sequence[int]) -> str:
    """将正整数编号列表验证去重后压缩为多段范围字符串（空集合直接报错，绝不退回 all）。"""
    clean: list[int] = []
    for raw in indices:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise ValueError(f"账号编号必须为正整数: {raw!r}")
        clean.append(raw)
    nums = sorted(set(clean))
    if not nums:
        raise ValueError("账号选择列表不能为空")
    parts: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            parts.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(parts)


def validate_range_spec(
    spec: str,
    *,
    supports_multi_range: bool = True,
    max_index: int | None = None,
) -> str:
    """严格校验账号范围字符串，防止空串/非法字符/超界范围被当成 all 误跑。"""
    cleaned = str(spec or "").strip()
    if not cleaned:
        raise ValueError("账号范围不能为空")
    if cleaned.lower() == "all":
        return "all"
    if not _RANGE_TOKEN_RE.fullmatch(cleaned):
        raise ValueError(f"无效账号范围格式: {spec!r}（支持 all、1-10 或 1,3,10-20）")

    segments = cleaned.split(",")
    if len(segments) > 1 and not supports_multi_range:
        raise ValueError("该项目尚未声明支持多段逗号分隔 range")

    indices: list[int] = []
    for seg in segments:
        if "-" in seg:
            a_s, b_s = seg.split("-", 1)
            a, b = int(a_s), int(b_s)
            if a <= 0 or b <= 0 or a > b:
                raise ValueError(f"账号范围区间无效: {seg!r}")
            if max_index is not None and max_index > 0 and b > max_index:
                raise ValueError(f"账号编号 {b} 超出当前台账最大编号 {max_index}")
            if b - a > 10000:
                raise ValueError(f"单段范围过大: {seg!r}")
            if max_index is not None or len(segments) > 1:
                indices.extend(range(a, b + 1))
        else:
            val = int(seg)
            if val <= 0:
                raise ValueError(f"账号编号必须大于 0: {seg!r}")
            if max_index is not None and max_index > 0 and val > max_index:
                raise ValueError(f"账号编号 {val} 超出当前台账最大编号 {max_index}")
            if max_index is not None or len(segments) > 1:
                indices.append(val)

    if indices:
        return compress_indices(indices)
    return cleaned


def build_structured_args(
    cli_spec: Mapping[str, Any],
    default_args_str: str,
    structured: Mapping[str, Any],
    *,
    max_index: int | None = None,
) -> dict[str, Any]:
    """
    基于项目已登记的默认参数与 CLI 能力结构化生成运行 argv 与预览字符串。
    预览接口与真实运行共用同一生成器，确保所见即所得并彻底阻止未授权参数拼接。
    """
    default_info = parse_args_defaults(
        default_args_str, workers_flag=str(cli_spec.get("workers_flag") or "--workers")
    )
    base_tokens = list(default_info["tokens"])

    allowed_actions = {
        str(a.get("value") or "").strip()
        for a in (cli_spec.get("actions") or [])
        if isinstance(a, Mapping)
    }
    workers_flag = str(cli_spec.get("workers_flag") or "").strip()
    supports_action = bool(cli_spec.get("supports_action", True))
    supports_range = bool(cli_spec.get("supports_range"))
    supports_multi_range = bool(cli_spec.get("supports_multi_range"))
    supports_force = bool(cli_spec.get("supports_force"))
    auto_flag = str(cli_spec.get("auto_flag") or "").strip()
    allowed_custom_flags = {
        str(f).strip()
        for f in (cli_spec.get("allowed_custom_flags") or [])
        if _CUSTOM_FLAG_RE.fullmatch(str(f).strip())
    }

    # 解析用户覆盖项
    action = structured.get("action")
    if action is not None:
        action = str(action).strip()
        if not action or action not in allowed_actions:
            raise ValueError(f"不支持的运行动作 action: {action!r}")

    account_indices = structured.get("account_indices")
    range_spec = structured.get("range_spec")
    final_range: str | None = None
    if account_indices is not None:
        if not supports_range:
            raise ValueError("该项目不支持 --range 按账号重跑")
        if not isinstance(account_indices, Sequence) or isinstance(account_indices, (str, bytes)):
            raise ValueError("account_indices 必须为正整数数组")
        compressed = compress_indices(list(account_indices))
        if "," in compressed and not supports_multi_range:
            raise ValueError("该项目不支持多段离散账号重跑")
        if max_index is not None and max_index > 0:
            max_picked = max(int(x) for x in account_indices)
            if max_picked > max_index:
                raise ValueError(f"所选账号编号 {max_picked} 超出当前台账最大编号 {max_index}")
        final_range = compressed
    elif range_spec is not None:
        if not supports_range:
            raise ValueError("该项目不支持 --range 参数")
        final_range = validate_range_spec(
            str(range_spec),
            supports_multi_range=supports_multi_range,
            max_index=max_index,
        )

    workers = structured.get("workers")
    final_workers: int | None = None
    if workers is not None:
        if not workers_flag:
            raise ValueError("该项目未声明并发参数")
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1 or workers > 64:
            raise ValueError("并发线程数 workers 必须为 1–64 的整数")
        final_workers = workers

    force_flag = structured.get("force_flag")
    if force_flag is not None:
        if not isinstance(force_flag, bool):
            raise ValueError("force_flag 必须为布尔值")
        if force_flag and not supports_force:
            raise ValueError("该项目不支持 --force 标志")

    # 从已登记默认 tokens 开始，就地保留未改动项，精确替换/删改用户修改项
    out_tokens: list[str] = []
    skip_flags = {"--action", "--range", "--workers", "--threads", "--force"}
    has_auto = False
    i = 0
    while i < len(base_tokens):
        tok = base_tokens[i]
        if tok in ("--auto", "--once"):
            has_auto = True
            out_tokens.append(tok)
        elif tok == "--action":
            i += 1
        elif tok.startswith("--action="):
            pass
        elif tok == "--range":
            i += 1
        elif tok.startswith("--range="):
            pass
        elif tok in ("--workers", "--threads"):
            i += 1
        elif tok.startswith("--workers=") or tok.startswith("--threads="):
            pass
        elif tok == "--force":
            pass
        elif tok in skip_flags:
            pass
        else:
            out_tokens.append(tok)
        i += 1

    if auto_flag and not has_auto:
        out_tokens.insert(0, auto_flag)

    if supports_action or action is not None:
        chosen_action = action if action is not None else default_info["action"]
        out_tokens.extend(["--action", chosen_action])

    chosen_range = final_range if final_range is not None else (default_info["range"] if supports_range else None)
    if supports_range and chosen_range:
        out_tokens.extend(["--range", chosen_range])

    chosen_workers = final_workers if final_workers is not None else default_info["workers"]
    if workers_flag and chosen_workers is not None and chosen_workers > 0:
        out_tokens.extend([workers_flag, str(chosen_workers)])

    chosen_force = force_flag if force_flag is not None else bool(default_info["force_flag"])
    if supports_force and chosen_force:
        out_tokens.append("--force")

    extra_tokens = structured.get("extra_tokens")
    if extra_tokens is not None:
        if not isinstance(extra_tokens, Sequence) or isinstance(extra_tokens, (str, bytes)):
            raise ValueError("extra_tokens 必须为字符串数组")
        ei = 0
        et_list = [str(x) for x in extra_tokens]
        while ei < len(et_list):
            etok = et_list[ei].strip()
            if "=" in etok and etok.startswith("--"):
                f_name, f_val = etok.split("=", 1)
                if f_name not in allowed_custom_flags:
                    raise ValueError(f"不允许未在项目脚本声明的运行参数: {f_name!r}")
                if not _SAFE_CUSTOM_VAL_RE.fullmatch(f_val):
                    raise ValueError(f"参数 {f_name} 的取值包含非法字符")
                out_tokens.append(f"{f_name}={f_val}")
            elif etok.startswith("--"):
                if etok not in allowed_custom_flags:
                    raise ValueError(f"不允许未在项目脚本声明的运行参数: {etok!r}")
                out_tokens.append(etok)
                if ei + 1 < len(et_list) and not et_list[ei + 1].startswith("-"):
                    nxt_val = et_list[ei + 1].strip()
                    if not _SAFE_CUSTOM_VAL_RE.fullmatch(nxt_val):
                        raise ValueError(f"参数 {etok} 的取值包含非法字符")
                    out_tokens.append(nxt_val)
                    ei += 1
            else:
                raise ValueError(f"不允许孤立位置参数: {etok!r}")
            ei += 1

    args_str = shlex.join(out_tokens)
    return {
        "argv": out_tokens,
        "args_str": args_str,
        "changed": args_str != str(default_args_str or "").strip(),
    }


def parse_override_args_strict(cli_spec: Mapping[str, Any], override_str: str) -> dict[str, Any]:
    """
    将客户端传入的 override_args 严格解析为结构化参数字典；
    允许项目脚本/manifest 中明确声明的自定义 `--flag`，拒绝未声明标志与孤立位置参数。
    """
    raw = str(override_str or "").strip()
    if not raw:
        return {}
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"命令行参数语法错误: {exc}") from exc

    workers_flag = str(cli_spec.get("workers_flag") or "").strip()
    auto_flag = str(cli_spec.get("auto_flag") or "").strip()
    allowed_custom_flags = {
        str(f).strip()
        for f in (cli_spec.get("allowed_custom_flags") or [])
        if _CUSTOM_FLAG_RE.fullmatch(str(f).strip())
    }
    structured: dict[str, Any] = {}
    extra_tokens: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--auto", "--once"):
            if auto_flag and tok != auto_flag:
                raise ValueError(f"该项目期望自动标志 {auto_flag}，不允许混用 {tok}")
        elif tok == "--force":
            structured["force_flag"] = True
        elif tok == "--action":
            if i + 1 >= len(tokens):
                raise ValueError("--action 缺少取值")
            structured["action"] = tokens[i + 1]
            i += 1
        elif tok.startswith("--action="):
            structured["action"] = tok.split("=", 1)[1]
        elif tok == "--range":
            if i + 1 >= len(tokens):
                raise ValueError("--range 缺少取值")
            structured["range_spec"] = tokens[i + 1]
            i += 1
        elif tok.startswith("--range="):
            structured["range_spec"] = tok.split("=", 1)[1]
        elif tok in ("--workers", "--threads"):
            if not workers_flag:
                raise ValueError("该项目不支持并发参数")
            if i + 1 >= len(tokens):
                raise ValueError(f"{tok} 缺少整数取值")
            val_raw = tokens[i + 1]
            if not val_raw.isdigit():
                raise ValueError(f"{tok} 必须为正整数: {val_raw!r}")
            structured["workers"] = int(val_raw)
            i += 1
        elif tok.startswith("--workers=") or tok.startswith("--threads="):
            if not workers_flag:
                raise ValueError("该项目不支持并发参数")
            val_raw = tok.split("=", 1)[1]
            if not val_raw.isdigit():
                raise ValueError(f"workers 必须为正整数: {val_raw!r}")
            structured["workers"] = int(val_raw)
        elif "=" in tok and tok.startswith("--"):
            f_name, f_val = tok.split("=", 1)
            if f_name not in allowed_custom_flags:
                raise ValueError(f"不允许未在能力白名单内的运行参数: {tok!r}")
            if not _SAFE_CUSTOM_VAL_RE.fullmatch(f_val):
                raise ValueError(f"参数 {f_name} 取值非法")
            extra_tokens.append(f"{f_name}={f_val}")
        elif tok in allowed_custom_flags:
            extra_tokens.append(tok)
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                nxt_val = tokens[i + 1]
                if not _SAFE_CUSTOM_VAL_RE.fullmatch(nxt_val):
                    raise ValueError(f"参数 {tok} 取值非法")
                extra_tokens.append(nxt_val)
                i += 1
        else:
            raise ValueError(f"不允许未在能力白名单内的运行参数: {tok!r}")
        i += 1
    if extra_tokens:
        structured["extra_tokens"] = extra_tokens
    return structured
