from __future__ import annotations

import asyncio
import csv
import io
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field, StrictFloat, StrictInt, StrictStr, field_validator

from app import autofactory, database

router = APIRouter(prefix="/api/billing", tags=["billing"])

NumOrStr = StrictInt | StrictFloat | StrictStr

QUANT_8 = Decimal("0.00000001")
QUANT_2 = Decimal("0.01")
ZERO = Decimal("0")
DEFAULT_FX_USDCNY = Decimal("6.6740")
FAR_FUTURE_UTC = "9999-12-31T23:59:59Z"

DEFAULT_NETWORK_ASSETS: dict[str, str] = {
    "BSC": "BNB",
    "OPBNB": "BNB",
    "ETH": "ETH",
    "BASE": "ETH",
    "ARB": "ETH",
    "OP": "ETH",
    "SOL": "SOL",
    "SEPOLIA": "ETH",
    "BSC-TESTNET": "BNB",
    "BASE-SEPOLIA": "ETH",
    "OFFCHAIN": "",
}

DEFAULT_TESTNETS = {
    "SEPOLIA",
    "HOLESKY",
    "HOODI",
    "BSC-TESTNET",
    "OPBNB-TESTNET",
    "BASE-SEPOLIA",
    "TESTNET",
}
VALID_KINDS = {"gas", "op_cost", "income"}
VALID_STAGES = {"farming", "tge", "exited", "rugged"}
VALID_VAL_STATUS = {"holding", "sold", "banned", "zeroed"}

_CSV_FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r", "\n", "\uff1d", "\uff0b", "\uff0d", "\uff20")
_AF_DETECT_CACHE: dict[tuple[str, str], tuple[float, tuple[str, str, bool]]] = {}
_TX_HEADER_NAMES = {
    "CHECKINTXHASH",
    "FUNDTXHASH",
    "SWEEPTXHASH",
    "GASTOPUPTXHASH",
    "TXHASH",
    "TRANSACTIONHASH",
    "LASTSETTLETX",
    "TESTNETLASTTX",
}
_ONCHAIN_SEND_RE = re.compile(
    r"eth_sendRawTransaction|send_raw_transaction|sendTransaction|transfer_bnb|writeContract",
    re.I,
)


def classify_network_gas_type(network: str) -> Literal["mainnet", "testnet", "none"]:
    net = str(network or "").strip().upper()
    if not net or net in {"NONE", "OFFCHAIN", "N/A", "-"}:
        return "none"
    if net in DEFAULT_TESTNETS or any(tok in net for tok in ("TESTNET", "SEPOLIA", "DEVNET", "HOLESKY", "HOODI")):
        return "testnet"
    return "mainnet"


_SAFE_SOURCE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _safe_child_dir(parent: Path, child_name: str) -> Path | None:
    if not child_name or not _SAFE_SOURCE_KEY_RE.fullmatch(child_name):
        return None
    if not parent.is_dir():
        return None
    cand = parent / child_name
    if not cand.exists() or not cand.is_dir() or cand.is_symlink():
        return None
    try:
        base_res = parent.resolve(strict=True)
        cand_res = cand.resolve(strict=True)
        cand_res.relative_to(base_res)
    except (OSError, ValueError):
        return None
    return cand_res


def _resolve_af_project_dirs(root_dir: Path, source_key: str) -> tuple[Path | None, Path | None]:
    """同时兼容平铺单机布局与 Win+Mac 原子发布布局 (current/projects + shared/projects)。"""
    key = str(source_key or "").strip()
    if not key or not _SAFE_SOURCE_KEY_RE.fullmatch(key):
        return None, None

    cur_base = autofactory._current_dir(root_dir)
    proj_dir = _safe_child_dir(cur_base / "projects", key)
    if proj_dir is None:
        proj_dir = _safe_child_dir(root_dir / "projects", key)

    data_dir: Path | None = None
    data_bases: list[Path] = []
    shared_env = os.environ.get("AUTO_FACTORY_SHARED_DIR", "").strip()
    if shared_env:
        data_bases.append(Path(shared_env).expanduser())
    if (root_dir / "shared").is_dir():
        data_bases.append(root_dir / "shared")
    if cur_base != root_dir:
        data_bases.append(cur_base)
    data_bases.append(root_dir)

    for base in data_bases:
        pdir = _safe_child_dir(base / "projects", key)
        if pdir is None:
            continue
        ddir = _safe_child_dir(pdir, "data")
        if ddir is not None:
            data_dir = ddir
            break

    return proj_dir, data_dir


def _detect_af_project_profile(source_key: str) -> tuple[str, str, bool]:
    """根据业务源码与脱敏模板自动识别 (network, gas_symbol, has_tx_table)，绝不读取真实 config/ 凭证。"""
    key = str(source_key or "").strip()
    root_dir = autofactory.AUTO_FACTORY_ROOT
    shared_env = os.environ.get("AUTO_FACTORY_SHARED_DIR", "").strip()
    cache_key = (f"{root_dir}|{shared_env}", key)
    now_ts = time.monotonic()
    cached = _AF_DETECT_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < 30.0:
        return cached[1]

    proj_dir, data_dir = _resolve_af_project_dirs(root_dir, key)
    has_tx_table = False
    if data_dir is not None and data_dir.is_dir():
        csv_checks: list[Path] = [data_dir / "accounts.csv"]
        daily_dir = data_dir / "daily"
        if daily_dir.is_dir() and not daily_dir.is_symlink():
            dfiles = sorted(daily_dir.glob("daily_tasks_*.csv"))
            if dfiles:
                csv_checks.append(dfiles[-1])
        for cf in csv_checks:
            if not cf.is_file() or cf.is_symlink():
                continue
            try:
                with cf.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                    hdr = next(csv.reader(fh), [])
                if any(str(c or "").strip().upper() in _TX_HEADER_NAMES for c in hdr):
                    has_tx_table = True
                    break
            except Exception:
                pass

    if proj_dir is None or not proj_dir.is_dir():
        result = ("BSC", "BNB", has_tx_table)
        _AF_DETECT_CACHE[cache_key] = (now_ts, result)
        return result

    biz_texts: list[str] = []
    for dp, dirs, files in os.walk(proj_dir):
        dirs[:] = [
            d
            for d in dirs
            if d not in ("node_modules", "_dev", "test", ".git", "__pycache__", "logs", "data", "config", ".venv", ".autofactory", "lib", "core", "utils")
        ]
        for fn in files:
            if not fn.lower().endswith((".py", ".js", ".mjs", ".cjs")):
                continue
            fp = Path(dp) / fn
            if fp.is_symlink():
                continue
            try:
                biz_texts.append(fp.read_text(encoding="utf-8-sig", errors="replace"))
            except Exception:
                pass

    example_texts: list[str] = []
    cfg_dir = proj_dir / "config"
    if cfg_dir.is_dir():
        for ef in cfg_dir.glob("*example*"):
            if ef.is_file() and not ef.is_symlink():
                try:
                    example_texts.append(ef.read_text(encoding="utf-8-sig", errors="replace"))
                except Exception:
                    pass

    if not biz_texts and not example_texts:
        result = ("BSC", "BNB", has_tx_table)
        _AF_DETECT_CACHE[cache_key] = (now_ts, result)
        return result

    biz_joined = "\n".join(biz_texts)
    all_joined = biz_joined + "\n" + "\n".join(example_texts)
    has_onchain_send = bool(_ONCHAIN_SEND_RE.search(biz_joined))

    if not has_onchain_send:
        profile = ("OFFCHAIN", "")
    else:
        low = all_joined.lower()
        if "sepolia.base" in low or "84532" in all_joined:
            profile = ("BASE-SEPOLIA", "ETH")
        elif "bsc-testnet" in low or re.search(r"chain[_-]?id[\"':=\s]+97\b", low):
            profile = ("BSC-TESTNET", "BNB")
        elif "sepolia" in low or "11155111" in all_joined:
            profile = ("SEPOLIA", "ETH")
        elif "opbnb" in low or re.search(r"chain[_-]?id[\"':=\s]+204\b", low):
            profile = ("OPBNB", "BNB")
        elif re.search(r"chain[_-]?id[\"':=\s]+56\b", low) or "bsc-dataseed" in low or "transfer_bnb" in low or ".bnb" in low or "1rpc.io/bnb" in low:
            profile = ("BSC", "BNB")
        elif re.search(r"chain[_-]?id[\"':=\s]+8453\b", low):
            profile = ("BASE", "ETH")
        elif "42161" in all_joined:
            profile = ("ARB", "ETH")
        else:
            profile = ("ETH", "ETH")

    result = (profile[0], profile[1], has_tx_table)
    _AF_DETECT_CACHE[cache_key] = (now_ts, result)
    return result


class BillingProjectCreate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=120)
    network: str = Field(default="BSC", max_length=40)
    gas_symbol: str = Field(default="", max_length=24)
    stage: Literal["farming", "tge", "exited", "rugged"] = "farming"
    note: str = Field(default="", max_length=500)


class BillingProjectUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    network: str | None = Field(default=None, max_length=40)
    gas_symbol: str | None = Field(default=None, max_length=24)
    stage: Literal["farming", "tge", "exited", "rugged"] | None = None
    note: str | None = Field(default=None, max_length=500)
    archived: bool | None = None


class BillingEntryCreate(BaseModel):
    project_id: int
    kind: Literal["gas", "op_cost", "income"]
    category: str = Field(default="", max_length=48)
    occurred_at_utc: str = ""
    asset_key: str = Field(default="USDT", min_length=1, max_length=32)
    amount: NumOrStr
    unit_price_usd: NumOrStr | None = None
    fx_usdcny: NumOrStr | None = None
    network_id: str = Field(default="", max_length=40)
    tx_id: str = Field(default="", max_length=160)
    is_testnet: bool = False
    is_unpriced: bool = False
    operation_id: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=500)
    reduce_scope_id: str = Field(default="", max_length=120)
    reduce_project_id: int | None = None
    reduce_standalone: bool = False
    reduce_quantity: NumOrStr | None = None
    zero_out_scope: bool = False


class BillingEntryReverse(BaseModel):
    reason: str = Field(default="", max_length=300)


class BillingValuationCreate(BaseModel):
    project_id: int | None = None
    category: str = Field(default="", max_length=64)
    scope_id: str = Field(default="", max_length=120)
    label: str = Field(default="", max_length=120)
    effective_at: str = ""
    quantity: NumOrStr
    unit_price: NumOrStr
    currency: Literal["USD", "CNY"] = "USD"
    fx_usdcny: NumOrStr | None = None
    status: Literal["holding", "sold", "banned", "zeroed"] = "holding"
    reason: str = Field(default="", max_length=300)


class BillingQuoteCreate(BaseModel):
    base_asset: str = Field(..., min_length=1, max_length=32)
    quote_currency: Literal["USD", "CNY"] = "USD"
    rate: NumOrStr
    quoted_at: str = ""
    source: str = Field(default="manual", max_length=32)


class BillingGasSyncRequest(BaseModel):
    project_id: int
    mode: Literal["scan", "paste"] = "scan"
    network: str | None = Field(default=None, max_length=40)
    tx_hashes_text: str = Field(default="", max_length=65536)
    custom_rpc_url: str = Field(default="", max_length=300)
    max_txs: int = Field(default=50, ge=1, le=100)
    cursor: int = Field(default=0, ge=0)
    include_invites: bool = False
    include_suppressed: bool = False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    cur = dt or _utc_now()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    else:
        cur = cur.astimezone(timezone.utc)
    return cur.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw: str | None, *, default_now: bool = True) -> str:
    txt = str(raw or "").strip()
    if not txt:
        if default_now:
            return _utc_iso()
        raise ValueError("时间不能为空")
    if len(txt) == 10 and txt[4] == "-" and txt[7] == "-":
        dt = datetime.strptime(txt, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return _utc_iso(dt)
    norm = txt.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise ValueError(f"时间格式无效: {txt}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _utc_iso(dt)


def _parse_decimal(raw: Any, *, field_name: str, allow_zero: bool = False) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{field_name} 不能为空或布尔值")
    txt = str(raw).strip()
    if not txt:
        raise ValueError(f"{field_name} 不能为空")
    try:
        val = Decimal(txt)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} 数值格式无效") from exc
    if not val.is_finite():
        raise ValueError(f"{field_name} 不能为无穷大或 NaN")
    tup = val.as_tuple()
    if len(tup.digits) > 36 or (isinstance(tup.exponent, int) and (tup.exponent > 18 or tup.exponent < -24)):
        raise ValueError(f"{field_name} 精度或位数超出允许范围")
    if allow_zero:
        if val < ZERO:
            raise ValueError(f"{field_name} 不能为负数")
    else:
        if val <= ZERO:
            raise ValueError(f"{field_name} 必须大于 0")
    return val


def _fmt_raw(val: Decimal) -> str:
    """保留原币完整精度（不截断 sub-1e-8 链上 Gas）。"""
    txt = format(val, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def _normalize_tx_id(raw_tx: str, network_id: str = "") -> str:
    txt = str(raw_tx or "").strip()
    if not txt:
        return ""
    if txt.lower().startswith("0x"):
        return txt.lower()
    return txt


def _fmt_q8(val: Decimal) -> str:
    return f"{val.quantize(QUANT_8, rounding=ROUND_HALF_UP):.8f}"


def _fmt_display(val: Decimal) -> float:
    return float(val.quantize(QUANT_2, rounding=ROUND_HALF_UP))


def _sanitize_csv_text(raw: Any) -> str:
    """对导出 CSV 的自由文本执行公式注入中和，保留数据库原值不动。"""
    text = str(raw or "")
    stripped = text.lstrip(" \t\r\n\v\f\x00\x0b\x0c\u3000")
    if stripped and stripped[0] in _CSV_FORMULA_LEAD_CHARS:
        return f"[文本] {text}"
    if text and (ord(text[0]) < 32 or ord(text[0]) == 127):
        return f"[文本] {text}"
    return text


def _compute_window(range_name: str, now_dt: datetime | None = None) -> tuple[str | None, str, str]:
    now = now_dt or _utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    r = (range_name or "all").strip().lower()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if r == "today":
        return _utc_iso(day_start), _utc_iso(day_start + timedelta(days=1)), "today"
    if r == "week":
        monday = day_start - timedelta(days=day_start.weekday())
        return _utc_iso(monday), _utc_iso(monday + timedelta(days=7)), "week"
    if r == "month":
        month_start = day_start.replace(day=1)
        if month_start.month == 12:
            next_month = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month = month_start.replace(month=month_start.month + 1)
        return _utc_iso(month_start), _utc_iso(next_month), "month"
    if r == "all":
        return None, FAR_FUTURE_UTC, "all"
    raise HTTPException(status_code=400, detail=f"不支持的时间范围: {range_name}")


def _load_af_tasks_safe() -> list[dict[str, Any]]:
    try:
        yaml_path = autofactory._projects_yaml_path(autofactory.AUTO_FACTORY_ROOT)
        if not yaml_path.is_file():
            return []
        pc = autofactory._load_projects_config_mod(autofactory.AUTO_FACTORY_ROOT)
        cfg = pc.load_projects_config(yaml_path)
        return [dict(t) for t in cfg.get("tasks", []) if str(t.get("id", "")).strip()]
    except Exception:
        return []


def sync_af_billing_projects(conn: sqlite3.Connection) -> None:
    """将 projects.yaml 任务同步为 billing_projects，绝不覆盖用户自定义的链/币种/阶段/备注。"""
    tasks = _load_af_tasks_safe()
    if not tasks:
        return
    now = _utc_iso()
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid:
            continue
        name = str(t.get("name") or tid).strip() or tid
        row = conn.execute(
            """
            SELECT id, display_name, network, gas_symbol FROM billing_projects
            WHERE source_kind = 'af' AND instance_id = 'local' AND source_key = ?
            """,
            (tid,),
        ).fetchone()
        det_net, det_sym, _ = _detect_af_project_profile(tid)
        if row is None:
            conn.execute(
                """
                INSERT INTO billing_projects
                    (source_kind, instance_id, source_key, display_name, network, gas_symbol, stage, note, archived_at, created_at, updated_at)
                VALUES ('af', 'local', ?, ?, ?, ?, 'farming', '', NULL, ?, ?)
                """,
                (tid, name, det_net, det_sym, now, now),
            )
        else:
            if row["display_name"] != name:
                conn.execute(
                    "UPDATE billing_projects SET display_name = ?, updated_at = ? WHERE id = ?",
                    (name, now, row["id"]),
                )
            # 若项目尚未产生流水且仍处于旧默认 BSC/BNB 占位配置，则自动修正为实测主网/测试网/无Gas分类
            if row["network"] == "BSC" and row["gas_symbol"] == "BNB" and (det_net != "BSC" or det_sym != "BNB"):
                has_entries = conn.execute(
                    "SELECT 1 FROM billing_entries WHERE project_id = ? LIMIT 1", (row["id"],)
                ).fetchone()
                if has_entries is None:
                    conn.execute(
                        "UPDATE billing_projects SET network = ?, gas_symbol = ?, updated_at = ? WHERE id = ?",
                        (det_net, det_sym, now, row["id"]),
                    )
    conn.commit()


def _lookup_latest_quote(
    conn: sqlite3.Connection,
    base_asset: str,
    quote_currency: str,
    at_utc: str,
    *,
    allow_default: bool = True,
) -> sqlite3.Row | None:
    sql = """
        SELECT * FROM billing_quotes
        WHERE base_asset = ? AND quote_currency = ? AND quoted_at <= ?
          AND source != 'entry_override'
    """
    if not allow_default:
        sql += " AND source != 'default'"
    sql += " ORDER BY quoted_at DESC, id DESC LIMIT 1"
    return conn.execute(
        sql,
        (base_asset.upper(), quote_currency.upper(), at_utc),
    ).fetchone()


def _insert_quote(
    conn: sqlite3.Connection,
    *,
    base_asset: str,
    quote_currency: str,
    rate: Decimal,
    quoted_at: str,
    source: str,
) -> tuple[int, Decimal]:
    q_rate = rate.quantize(QUANT_8, rounding=ROUND_HALF_UP)
    if q_rate <= ZERO:
        raise ValueError("报价精度截断后必须大于 0")
    now = _utc_iso()
    cur = conn.execute(
        """
        INSERT INTO billing_quotes (base_asset, quote_currency, rate, quoted_at, source, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (base_asset.upper(), quote_currency.upper(), f"{q_rate:.8f}", quoted_at, source, now),
    )
    return int(cur.lastrowid), q_rate


def _resolve_fx_usdcny(
    conn: sqlite3.Connection,
    *,
    at_utc: str,
    override_fx: Decimal | None,
) -> tuple[int | None, Decimal]:
    if override_fx is not None:
        qid, qrate = _insert_quote(
            conn,
            base_asset="USD",
            quote_currency="CNY",
            rate=override_fx,
            quoted_at=at_utc,
            source="entry_override",
        )
        return qid, qrate

    latest = _lookup_latest_quote(conn, "USD", "CNY", at_utc)
    if latest is not None:
        return int(latest["id"]), Decimal(latest["rate"])

    # 回退设置里的默认汇率（若库里无报价行）
    settings_fx = database.get_settings().get("billing_default_fx_usdcny") or str(DEFAULT_FX_USDCNY)
    try:
        fallback = Decimal(settings_fx)
        if fallback <= ZERO:
            fallback = DEFAULT_FX_USDCNY
    except (InvalidOperation, ValueError):
        fallback = DEFAULT_FX_USDCNY
    qid, qrate = _insert_quote(
        conn,
        base_asset="USD",
        quote_currency="CNY",
        rate=fallback,
        quoted_at=at_utc,
        source="default",
    )
    return qid, qrate


def _resolve_asset_usd_quote(
    conn: sqlite3.Connection,
    *,
    asset_key: str,
    at_utc: str,
    override_price_usd: Decimal | None,
) -> tuple[int | None, Decimal | None]:
    sym = asset_key.upper()
    if sym in {"USD", "USDT", "USDC"} and override_price_usd is None:
        row = _lookup_latest_quote(conn, sym, "USD", at_utc)
        if row is not None:
            return int(row["id"]), Decimal(row["rate"])
        return None, Decimal("1")

    if override_price_usd is not None:
        qid, qrate = _insert_quote(
            conn,
            base_asset=sym,
            quote_currency="USD",
            rate=override_price_usd,
            quoted_at=at_utc,
            source="entry_override",
        )
        return qid, qrate

    latest = _lookup_latest_quote(conn, sym, "USD", at_utc)
    if latest is not None:
        return int(latest["id"]), Decimal(latest["rate"])
    return None, None


def _get_latest_valuations_before(
    conn: sqlite3.Connection,
    *,
    cutoff_utc: str,
    project_id: int | None = None,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    sql = """
        SELECT v.*, p.display_name AS project_name, p.source_key, p.source_kind, p.archived_at
        FROM billing_valuations v
        LEFT JOIN billing_projects p ON p.id = v.project_id
        WHERE v.effective_at < ?
    """
    params: list[Any] = [cutoff_utc]
    if project_id is not None:
        sql += " AND v.project_id = ?"
        params.append(project_id)
    elif not include_archived:
        sql += " AND (v.project_id IS NULL OR p.archived_at IS NULL)"
    sql += " ORDER BY v.effective_at DESC, v.revision DESC, v.id DESC"

    seen: set[tuple[int, str]] = set()
    latest_rows: list[dict[str, Any]] = []
    for r in conn.execute(sql, params).fetchall():
        k = (int(r["project_id"]) if r["project_id"] is not None else 0, str(r["scope_id"]))
        if k in seen:
            continue
        seen.add(k)
        latest_rows.append(dict(r))
    return latest_rows


def _build_billing_state(
    conn: sqlite3.Connection,
    *,
    range_name: str = "all",
    project_id: int | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    start_utc, end_utc, norm_range = _compute_window(range_name)

    all_proj_sql = "SELECT id, display_name, source_kind, source_key, network, gas_symbol, stage, archived_at FROM billing_projects"
    if not include_archived:
        all_proj_sql += " WHERE archived_at IS NULL"
    all_proj_sql += " ORDER BY archived_at IS NOT NULL ASC, source_kind ASC, id ASC"
    all_projects_meta = []
    for r in conn.execute(all_proj_sql).fetchall():
        d_item = dict(r)
        has_tx_tbl = _detect_af_project_profile(str(d_item["source_key"]))[2] if d_item["source_kind"] == "af" else False
        all_projects_meta.append(
            {
                **d_item,
                "archived": bool(d_item["archived_at"]),
                "gas_type": classify_network_gas_type(str(d_item["network"])),
                "has_tx_table": has_tx_tbl,
            }
        )

    proj_sql = "SELECT * FROM billing_projects"
    proj_params: list[Any] = []
    if project_id is not None:
        proj_sql += " WHERE id = ?"
        proj_params.append(project_id)
    elif not include_archived:
        proj_sql += " WHERE archived_at IS NULL"
    proj_sql += " ORDER BY archived_at IS NOT NULL ASC, source_kind ASC, id ASC"
    proj_rows = [dict(r) for r in conn.execute(proj_sql, proj_params).fetchall()]

    # 加载流水（分别统计全历史 ROI 与当前筛选区间 KPI）
    entry_sql = """
        SELECT e.*, p.display_name AS project_name, p.source_key, p.source_kind, p.archived_at
        FROM billing_entries e
        JOIN billing_projects p ON p.id = e.project_id
        WHERE 1=1
    """
    entry_params: list[Any] = []
    if project_id is not None:
        entry_sql += " AND e.project_id = ?"
        entry_params.append(project_id)
    elif not include_archived:
        entry_sql += " AND p.archived_at IS NULL"
    entry_sql += " ORDER BY e.occurred_at_utc DESC, e.id DESC"
    all_entries = [dict(r) for r in conn.execute(entry_sql, entry_params).fetchall()]

    # 估值（期末 & 期初）
    ending_vals = _get_latest_valuations_before(
        conn, cutoff_utc=end_utc, project_id=project_id, include_archived=include_archived
    )
    opening_vals = (
        []
        if start_utc is None
        else _get_latest_valuations_before(
            conn, cutoff_utc=start_utc, project_id=project_id, include_archived=include_archived
        )
    )
    # 全周期当前估值用于累计 ROI
    all_time_vals = _get_latest_valuations_before(
        conn, cutoff_utc=FAR_FUTURE_UTC, project_id=project_id, include_archived=include_archived
    )

    # 估值全历史明细
    vh_sql = """
        SELECT v.*, p.display_name AS project_name
        FROM billing_valuations v
        LEFT JOIN billing_projects p ON p.id = v.project_id
        WHERE 1=1
    """
    vh_params: list[Any] = []
    if project_id is not None:
        vh_sql += " AND v.project_id = ?"
        vh_params.append(project_id)
    elif not include_archived:
        vh_sql += " AND (v.project_id IS NULL OR p.archived_at IS NULL)"
    vh_sql += " ORDER BY v.effective_at DESC, v.revision DESC, v.id DESC LIMIT 200"
    val_history = [dict(r) for r in conn.execute(vh_sql, vh_params).fetchall()]

    def _in_window(occ: str) -> bool:
        if start_utc is not None and occ < start_utc:
            return False
        if occ >= end_utc:
            return False
        return True

    period_entries = [e for e in all_entries if _in_window(str(e["occurred_at_utc"]))]

    # 按项目聚合
    proj_stats: dict[int, dict[str, Any]] = {}
    for p in proj_rows:
        pid = int(p["id"])
        proj_stats[pid] = {
            **p,
            "archived": bool(p["archived_at"]),
            "gas_usd": ZERO,
            "gas_cny": ZERO,
            "gas_by_asset": {},
            "testnet_gas_by_asset": {},
            "op_cost_usd": ZERO,
            "op_cost_cny": ZERO,
            "cost_usd": ZERO,
            "cost_cny": ZERO,
            "income_usd": ZERO,
            "income_cny": ZERO,
            "opening_val_usd": ZERO,
            "opening_val_cny": ZERO,
            "valuation_usd": ZERO,
            "valuation_cny": ZERO,
            "all_time_cost_usd": ZERO,
            "all_time_income_usd": ZERO,
            "all_time_val_usd": ZERO,
            "account_count": 0,
            "unpriced_count": 0,
            "testnet_count": 0,
            "entry_count": 0,
        }

    p_gas_usd = ZERO
    p_gas_cny = ZERO
    p_gas_by_asset: dict[str, Decimal] = {}
    p_testnet_gas_by_asset: dict[str, Decimal] = {}
    p_op_usd = ZERO
    p_op_cny = ZERO
    p_inc_usd = ZERO
    p_inc_cny = ZERO
    unpriced_count = 0
    testnet_count = 0

    cum_cost_usd = ZERO
    cum_income_usd = ZERO

    def _add_asset_qty(bucket: dict[str, Decimal], sym: str, qty: Decimal) -> None:
        key = str(sym or "").strip().upper()
        if not key:
            return
        bucket[key] = bucket.get(key, ZERO) + qty

    def _fmt_asset_map(bucket: dict[str, Decimal]) -> dict[str, str]:
        return {k: _fmt_raw(v) for k, v in sorted(bucket.items()) if v != ZERO}

    for e in all_entries:
        pid = int(e["project_id"])
        st = proj_stats.get(pid)
        kind = e["kind"]
        status = e["status"]
        usd = Decimal(str(e["amount_usd"]))
        cny = Decimal(str(e["amount_cny"]))
        raw_qty = Decimal(str(e["amount_raw"]))
        sym = str(e["asset_key"] or "")

        if status == "confirmed":
            if kind in ("gas", "op_cost"):
                cum_cost_usd += usd
                if st:
                    st["all_time_cost_usd"] += usd
            elif kind == "income":
                cum_income_usd += usd
                if st:
                    st["all_time_income_usd"] += usd

        if not _in_window(str(e["occurred_at_utc"])):
            continue

        if st:
            st["entry_count"] += 1

        # 原始被冲销且还未算冲销行时不单独剔除（原记录 + 负向冲销自然归零），但待定价/测试网按未冲销统计
        if status == "unpriced":
            if int(e.get("is_reversed") or 0) == 0 and e.get("reverses_id") is None:
                unpriced_count += 1
                if st:
                    st["unpriced_count"] += 1
            continue
        if status == "testnet":
            if kind == "gas":
                _add_asset_qty(p_testnet_gas_by_asset, sym, raw_qty)
                if st:
                    _add_asset_qty(st["testnet_gas_by_asset"], sym, raw_qty)
            if int(e.get("is_reversed") or 0) == 0 and e.get("reverses_id") is None:
                testnet_count += 1
                if st:
                    st["testnet_count"] += 1
            continue

        if kind == "gas":
            p_gas_usd += usd
            p_gas_cny += cny
            _add_asset_qty(p_gas_by_asset, sym, raw_qty)
            if st:
                st["gas_usd"] += usd
                st["gas_cny"] += cny
                _add_asset_qty(st["gas_by_asset"], sym, raw_qty)
        elif kind == "op_cost":
            p_op_usd += usd
            p_op_cny += cny
            if st:
                st["op_cost_usd"] += usd
                st["op_cost_cny"] += cny
        elif kind == "income":
            p_inc_usd += usd
            p_inc_cny += cny
            if st:
                st["income_usd"] += usd
                st["income_cny"] += cny

    p_open_usd = ZERO
    p_open_cny = ZERO
    for v in opening_vals:
        pid = int(v["project_id"]) if v["project_id"] is not None else None
        vusd = Decimal(str(v["value_usd"]))
        vcny = Decimal(str(v["value_cny"]))
        p_open_usd += vusd
        p_open_cny += vcny
        if pid is not None and pid in proj_stats:
            proj_stats[pid]["opening_val_usd"] += vusd
            proj_stats[pid]["opening_val_cny"] += vcny

    p_end_usd = ZERO
    p_end_cny = ZERO
    for v in ending_vals:
        pid = int(v["project_id"]) if v["project_id"] is not None else None
        vusd = Decimal(str(v["value_usd"]))
        vcny = Decimal(str(v["value_cny"]))
        p_end_usd += vusd
        p_end_cny += vcny
        if pid is not None and pid in proj_stats:
            proj_stats[pid]["valuation_usd"] += vusd
            proj_stats[pid]["valuation_cny"] += vcny
            qty = Decimal(str(v["quantity"]))
            if qty > ZERO:
                proj_stats[pid]["account_count"] += int(qty)

    cum_val_usd = ZERO
    for v in all_time_vals:
        pid = int(v["project_id"]) if v["project_id"] is not None else None
        vusd = Decimal(str(v["value_usd"]))
        cum_val_usd += vusd
        if pid is not None and pid in proj_stats:
            proj_stats[pid]["all_time_val_usd"] += vusd

    p_cost_usd = p_gas_usd + p_op_usd
    p_cost_cny = p_gas_cny + p_op_cny
    p_realized_usd = p_inc_usd - p_cost_usd
    p_realized_cny = p_inc_cny - p_cost_cny
    p_unrealized_delta_usd = p_end_usd - p_open_usd
    p_unrealized_delta_cny = p_end_cny - p_open_cny
    p_total_pnl_usd = p_realized_usd + p_unrealized_delta_usd
    p_total_pnl_cny = p_realized_cny + p_unrealized_delta_cny

    cum_realized_usd = cum_income_usd - cum_cost_usd
    cum_total_usd = cum_realized_usd + cum_val_usd
    cum_realized_roi_pct = (
        float((cum_realized_usd / cum_cost_usd * Decimal("100")).quantize(QUANT_2, rounding=ROUND_HALF_UP))
        if cum_cost_usd > ZERO
        else None
    )
    cum_total_roi_pct = (
        float((cum_total_usd / cum_cost_usd * Decimal("100")).quantize(QUANT_2, rounding=ROUND_HALF_UP))
        if cum_cost_usd > ZERO
        else None
    )

    projects_out: list[dict[str, Any]] = []
    for st in proj_stats.values():
        c_usd = st["gas_usd"] + st["op_cost_usd"]
        c_cny = st["gas_cny"] + st["op_cost_cny"]
        r_usd = st["income_usd"] - c_usd
        r_cny = st["income_cny"] - c_cny
        t_usd = r_usd + (st["valuation_usd"] - st["opening_val_usd"])
        t_cny = r_cny + (st["valuation_cny"] - st["opening_val_cny"])

        all_cost = st["all_time_cost_usd"]
        all_realized = st["all_time_income_usd"] - all_cost
        all_total = all_realized + st["all_time_val_usd"]
        roi_pct = (
            float((all_total / all_cost * Decimal("100")).quantize(QUANT_2, rounding=ROUND_HALF_UP))
            if all_cost > ZERO
            else None
        )
        projects_out.append(
            {
                "id": st["id"],
                "source_kind": st["source_kind"],
                "instance_id": st["instance_id"],
                "source_key": st["source_key"],
                "display_name": st["display_name"],
                "network": st["network"],
                "gas_symbol": st["gas_symbol"],
                "gas_type": classify_network_gas_type(str(st["network"])),
                "has_tx_table": _detect_af_project_profile(str(st["source_key"]))[2] if st["source_kind"] == "af" else False,
                "stage": st["stage"],
                "note": st["note"],
                "archived": st["archived"],
                "archived_at": st["archived_at"],
                "account_count": st["account_count"],
                "gas_by_asset": _fmt_asset_map(st["gas_by_asset"]),
                "testnet_gas_by_asset": _fmt_asset_map(st["testnet_gas_by_asset"]),
                "gas_usd": _fmt_q8(st["gas_usd"]),
                "gas_cny": _fmt_q8(st["gas_cny"]),
                "op_cost_usd": _fmt_q8(st["op_cost_usd"]),
                "op_cost_cny": _fmt_q8(st["op_cost_cny"]),
                "cost_usd": _fmt_q8(c_usd),
                "cost_cny": _fmt_q8(c_cny),
                "income_usd": _fmt_q8(st["income_usd"]),
                "income_cny": _fmt_q8(st["income_cny"]),
                "opening_valuation_usd": _fmt_q8(st["opening_val_usd"]),
                "opening_valuation_cny": _fmt_q8(st["opening_val_cny"]),
                "valuation_usd": _fmt_q8(st["valuation_usd"]),
                "valuation_cny": _fmt_q8(st["valuation_cny"]),
                "realized_pnl_usd": _fmt_q8(r_usd),
                "realized_pnl_cny": _fmt_q8(r_cny),
                "total_pnl_usd": _fmt_q8(t_usd),
                "total_pnl_cny": _fmt_q8(t_cny),
                "cum_roi_pct": roi_pct,
                "unpriced_count": st["unpriced_count"],
                "testnet_count": st["testnet_count"],
                "entry_count": st["entry_count"],
            }
        )

    # 最近报价
    quotes_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT q.* FROM billing_quotes q
            INNER JOIN (
                SELECT base_asset, quote_currency, MAX(quoted_at || '|' || printf('%010d', id)) AS latest_key
                FROM billing_quotes
                WHERE source != 'entry_override'
                GROUP BY base_asset, quote_currency
            ) m ON q.base_asset = m.base_asset
               AND q.quote_currency = m.quote_currency
               AND (q.quoted_at || '|' || printf('%010d', q.id)) = m.latest_key
            ORDER BY q.base_asset ASC, q.quote_currency ASC
            """
        ).fetchall()
    ]

    fx_row = _lookup_latest_quote(conn, "USD", "CNY", FAR_FUTURE_UTC)
    fx_usdcny = fx_row["rate"] if fx_row else _fmt_q8(DEFAULT_FX_USDCNY)

    from app import billing_rpc

    settings_map = database.get_settings()
    auto_gas_enabled = str(settings_map.get("billing_auto_gas_sync_enabled") or "false").strip().lower() == "true"
    try:
        raw_gas_mins = int(settings_map.get("billing_auto_gas_sync_minutes") or "720")
    except ValueError:
        raw_gas_mins = 720
    auto_gas_mins = max(15, min(1440, raw_gas_mins)) if (auto_gas_enabled and raw_gas_mins > 0) else max(0, raw_gas_mins)
    next_gas_sync_iso: str | None = None
    try:
        from app.scheduler import hub_scheduler

        next_gas_sync_iso = hub_scheduler.get_system_job_next_run_iso("sys_billing_gas_sync")
    except Exception:
        next_gas_sync_iso = None
    last_gas_sync = billing_rpc.get_last_auto_gas_sync()

    return {
        "meta": {
            "range": norm_range,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "project_id": project_id,
            "fx_usdcny": fx_usdcny,
            "generated_at_utc": _utc_iso(),
            "auto_gas_sync": {
                "enabled": auto_gas_enabled and auto_gas_mins > 0,
                "interval_minutes": auto_gas_mins,
                "next_run_at": next_gas_sync_iso,
                "last_run": last_gas_sync,
            },
        },
        "kpi": {
            "gas_by_asset": _fmt_asset_map(p_gas_by_asset),
            "testnet_gas_by_asset": _fmt_asset_map(p_testnet_gas_by_asset),
            "gas_usd": _fmt_q8(p_gas_usd),
            "gas_cny": _fmt_q8(p_gas_cny),
            "op_cost_usd": _fmt_q8(p_op_usd),
            "op_cost_cny": _fmt_q8(p_op_cny),
            "cost_usd": _fmt_q8(p_cost_usd),
            "cost_cny": _fmt_q8(p_cost_cny),
            "income_usd": _fmt_q8(p_inc_usd),
            "income_cny": _fmt_q8(p_inc_cny),
            "opening_valuation_usd": _fmt_q8(p_open_usd),
            "opening_valuation_cny": _fmt_q8(p_open_cny),
            "ending_valuation_usd": _fmt_q8(p_end_usd),
            "ending_valuation_cny": _fmt_q8(p_end_cny),
            "unrealized_delta_usd": _fmt_q8(p_unrealized_delta_usd),
            "unrealized_delta_cny": _fmt_q8(p_unrealized_delta_cny),
            "realized_pnl_usd": _fmt_q8(p_realized_usd),
            "realized_pnl_cny": _fmt_q8(p_realized_cny),
            "total_pnl_usd": _fmt_q8(p_total_pnl_usd),
            "total_pnl_cny": _fmt_q8(p_total_pnl_cny),
            "cum_cost_usd": _fmt_q8(cum_cost_usd),
            "cum_income_usd": _fmt_q8(cum_income_usd),
            "cum_valuation_usd": _fmt_q8(cum_val_usd),
            "cum_realized_roi_pct": cum_realized_roi_pct,
            "cum_total_roi_pct": cum_total_roi_pct,
            "unpriced_count": unpriced_count,
            "testnet_count": testnet_count,
        },
        "projects": projects_out,
        "all_projects": all_projects_meta,
        "entries": period_entries,
        "valuations": ending_vals,
        "valuation_history": val_history,
        "quotes": quotes_rows,
    }


@router.get("/overview")
async def get_billing_overview(
    range: str = Query(default="all"),
    project_id: int | None = Query(default=None),
    include_archived: bool = Query(default=False),
):
    with database.get_conn() as conn:
        sync_af_billing_projects(conn)
        return _build_billing_state(
            conn,
            range_name=range,
            project_id=project_id,
            include_archived=include_archived,
        )


@router.post("/projects", status_code=201)
async def create_billing_project(payload: BillingProjectCreate):
    now = _utc_iso()
    name = payload.display_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="项目名称不能为空")
    net = payload.network.strip().upper() or "BSC"
    sym = payload.gas_symbol.strip().upper() or DEFAULT_NETWORK_ASSETS.get(net, "BNB")
    with database.get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO billing_projects
                (source_kind, instance_id, source_key, display_name, network, gas_symbol, stage, note, archived_at, created_at, updated_at)
            VALUES ('manual', 'local', '', ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (name, net, sym, payload.stage, payload.note.strip(), now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


@router.patch("/projects/{project_id}")
async def update_billing_project(project_id: int, payload: BillingProjectUpdate):
    now = _utc_iso()
    with database.get_conn() as conn:
        row = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="计费项目不存在")
        updates: dict[str, Any] = {"updated_at": now}
        if payload.display_name is not None:
            clean = payload.display_name.strip()
            if not clean:
                raise HTTPException(status_code=400, detail="项目名称不能为空")
            updates["display_name"] = clean
        if payload.network is not None:
            updates["network"] = payload.network.strip().upper() or row["network"]
        if payload.gas_symbol is not None:
            updates["gas_symbol"] = payload.gas_symbol.strip().upper() or row["gas_symbol"]
        if payload.stage is not None:
            updates["stage"] = payload.stage
        if payload.note is not None:
            updates["note"] = payload.note.strip()
        if payload.archived is not None:
            updates["archived_at"] = now if payload.archived else None

        set_sql = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(
            f"UPDATE billing_projects SET {set_sql} WHERE id = ?",
            [*updates.values(), project_id],
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (project_id,)).fetchone()
    return dict(updated)


@router.post("/entries", status_code=201)
async def create_billing_entry(payload: BillingEntryCreate):
    try:
        amount = _parse_decimal(payload.amount, field_name="数量", allow_zero=False)
        occ_utc = _parse_utc_iso(payload.occurred_at_utc, default_now=True)
        override_price = (
            _parse_decimal(payload.unit_price_usd, field_name="单价(USD)", allow_zero=False)
            if payload.unit_price_usd not in (None, "")
            else None
        )
        override_fx = (
            _parse_decimal(payload.fx_usdcny, field_name="USD/CNY汇率", allow_zero=False)
            if payload.fx_usdcny not in (None, "")
            else None
        )
        reduce_qty = (
            _parse_decimal(payload.reduce_quantity, field_name="减持数量", allow_zero=False)
            if payload.reduce_quantity not in (None, "")
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    asset_key = payload.asset_key.strip().upper()
    if not asset_key:
        raise HTTPException(status_code=400, detail="币种不能为空")
    op_id = payload.operation_id.strip() or f"op_{uuid.uuid4().hex}"
    category = payload.category.strip() or (
        "gas" if payload.kind == "gas" else ("airdrop" if payload.kind == "income" else "other")
    )
    now_utc = _utc_iso()
    scope_id = payload.reduce_scope_id.strip()

    with database.get_conn() as conn:
        proj = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (payload.project_id,)).fetchone()
        if proj is None:
            raise HTTPException(status_code=404, detail="计费项目不存在")

        raw_net_in = payload.network_id.strip().upper()
        network_id = raw_net_in or (str(proj["network"]).strip().upper() if payload.kind == "gas" else "")
        tx_id = _normalize_tx_id(payload.tx_id, network_id)
        if payload.kind == "gas" and tx_id and not network_id:
            raise HTTPException(status_code=400, detail="填写交易哈希时必须指定网络")

        # 幂等检查 operation_id（同键同载荷返回原结果，同键异载荷 409）
        existing_op = conn.execute(
            "SELECT * FROM billing_entries WHERE operation_id = ?", (op_id,)
        ).fetchone()
        if existing_op is not None:
            same_payload = (
                int(existing_op["project_id"]) == int(payload.project_id)
                and str(existing_op["kind"]) == str(payload.kind)
                and str(existing_op["asset_key"]) == asset_key
                and Decimal(str(existing_op["amount_raw"])) == amount
                and str(existing_op["network_id"]) == network_id
                and str(existing_op["tx_id"]) == tx_id
            )
            if not same_payload:
                raise HTTPException(status_code=409, detail="operation_id 已被另一笔不同内容的流水占用")
            return dict(existing_op)

        price_quote_id: int | None = None
        fx_quote_id: int | None = None
        is_testnet = bool(payload.is_testnet or (network_id in DEFAULT_TESTNETS))
        if payload.kind == "gas":
            if is_testnet:
                status = "testnet"
                amount_usd = ZERO
                amount_cny = ZERO
            elif payload.is_unpriced:
                status = "unpriced"
                amount_usd = ZERO
                amount_cny = ZERO
            elif override_price is None:
                # 币本位 Gas：只记原币消耗数量，不折算 USD/CNY
                status = "confirmed"
                amount_usd = ZERO
                amount_cny = ZERO
            else:
                fx_quote_id, fx_rate = _resolve_fx_usdcny(conn, at_utc=occ_utc, override_fx=override_fx)
                price_quote_id, price_usd = _resolve_asset_usd_quote(
                    conn,
                    asset_key=asset_key,
                    at_utc=occ_utc,
                    override_price_usd=override_price,
                )
                status = "confirmed"
                amount_usd = amount * (price_usd or ZERO)
                amount_cny = amount_usd * fx_rate
        else:
            fx_quote_id, fx_rate = _resolve_fx_usdcny(conn, at_utc=occ_utc, override_fx=override_fx)
            if payload.is_unpriced:
                status = "unpriced"
                amount_usd = ZERO
                amount_cny = ZERO
            elif asset_key == "CNY":
                status = "confirmed"
                amount_cny = amount
                amount_usd = amount / fx_rate
            else:
                price_quote_id, price_usd = _resolve_asset_usd_quote(
                    conn,
                    asset_key=asset_key,
                    at_utc=occ_utc,
                    override_price_usd=override_price,
                )
                if price_usd is None:
                    status = "unpriced"
                    amount_usd = ZERO
                    amount_cny = ZERO
                else:
                    status = "confirmed"
                    amount_usd = amount * price_usd
                    amount_cny = amount_usd * fx_rate

        try:
            cur = conn.execute(
                """
                INSERT INTO billing_entries (
                    project_id, kind, category, occurred_at_utc, recorded_at,
                    asset_key, amount_raw, decimals, price_quote_id, fx_quote_id,
                    amount_usd, amount_cny, source, status, network_id, tx_id,
                    operation_id, reverses_id, is_reversed, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 8, ?, ?, ?, ?, 'manual', ?, ?, ?, ?, NULL, 0, ?)
                """,
                (
                    payload.project_id,
                    payload.kind,
                    category,
                    occ_utc,
                    now_utc,
                    asset_key,
                    _fmt_raw(amount),
                    price_quote_id,
                    fx_quote_id,
                    _fmt_q8(amount_usd),
                    _fmt_q8(amount_cny),
                    status,
                    network_id,
                    tx_id,
                    op_id,
                    payload.note.strip(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            msg = str(exc)
            if "uq_billing_entries_gas_tx" in msg or ("tx_id" in msg and "network_id" in msg):
                raise HTTPException(
                    status_code=409,
                    detail=f"该网络交易 ({network_id} / {tx_id[:16]}...) 已计入 Gas 流水，请勿重复记账",
                ) from exc
            raise HTTPException(status_code=409, detail="流水唯一性冲突") from exc

        entry_id = int(cur.lastrowid)

        # 卖出/兑现时同事务扣减对应批次估值（校验时间序、整数库存与不超卖）
        if payload.kind == "income" and scope_id:
            if not payload.zero_out_scope:
                if reduce_qty is None:
                    conn.rollback()
                    raise HTTPException(status_code=400, detail="选择扣减估值批次时必须填写卖出数量或选择全清")
                if reduce_qty != reduce_qty.to_integral_value():
                    conn.rollback()
                    raise HTTPException(status_code=400, detail="卖出扣减账号数量必须为正整数")

            if payload.reduce_standalone:
                latest_val = conn.execute(
                    """
                    SELECT * FROM billing_valuations
                    WHERE project_id IS NULL AND scope_id = ? AND effective_at <= ?
                    ORDER BY effective_at DESC, revision DESC, id DESC
                    LIMIT 1
                    """,
                    (scope_id, occ_utc),
                ).fetchone()
            elif payload.reduce_project_id is not None:
                latest_val = conn.execute(
                    """
                    SELECT * FROM billing_valuations
                    WHERE project_id = ? AND scope_id = ? AND effective_at <= ?
                    ORDER BY effective_at DESC, revision DESC, id DESC
                    LIMIT 1
                    """,
                    (payload.reduce_project_id, scope_id, occ_utc),
                ).fetchone()
            else:
                latest_val = conn.execute(
                    """
                    SELECT * FROM billing_valuations
                    WHERE project_id = ? AND scope_id = ? AND effective_at <= ?
                    ORDER BY effective_at DESC, revision DESC, id DESC
                    LIMIT 1
                    """,
                    (payload.project_id, scope_id, occ_utc),
                ).fetchone()
                if latest_val is None:
                    latest_val = conn.execute(
                        """
                        SELECT * FROM billing_valuations
                        WHERE project_id IS NULL AND scope_id = ? AND effective_at <= ?
                        ORDER BY effective_at DESC, revision DESC, id DESC
                        LIMIT 1
                        """,
                        (scope_id, occ_utc),
                    ).fetchone()

            if latest_val is None:
                conn.rollback()
                has_future = conn.execute(
                    "SELECT 1 FROM billing_valuations WHERE scope_id = ? AND effective_at > ? LIMIT 1",
                    (scope_id, occ_utc),
                ).fetchone()
                if has_future is not None:
                    raise HTTPException(status_code=400, detail=f"批次 {scope_id} 在发生时间 {occ_utc} 之前尚无库存快照")
                raise HTTPException(status_code=404, detail=f"未找到要减持的估值批次: {scope_id}")

            target_pid = latest_val["project_id"]
            if target_pid is None:
                later_row = conn.execute(
                    """
                    SELECT 1 FROM billing_valuations
                    WHERE project_id IS NULL AND scope_id = ? AND effective_at > ?
                    LIMIT 1
                    """,
                    (scope_id, occ_utc),
                ).fetchone()
            else:
                later_row = conn.execute(
                    """
                    SELECT 1 FROM billing_valuations
                    WHERE project_id = ? AND scope_id = ? AND effective_at > ?
                    LIMIT 1
                    """,
                    (target_pid, scope_id, occ_utc),
                ).fetchone()
            if later_row is not None:
                conn.rollback()
                raise HTTPException(status_code=409, detail="该账号批次存在更晚时间的估值变动，请勿倒序补录减持")

            cur_qty = Decimal(str(latest_val["quantity"]))
            unit_p = Decimal(str(latest_val["unit_price"]))
            val_curr = str(latest_val["currency"])
            actual_reduce = cur_qty if payload.zero_out_scope else (reduce_qty or ZERO)
            if actual_reduce > cur_qty:
                conn.rollback()
                raise HTTPException(
                    status_code=400,
                    detail=f"卖出扣减数量 ({actual_reduce}) 超过当前剩余库存 ({cur_qty})",
                )
            next_qty = cur_qty - actual_reduce
            val_fx_id, val_fx_rate = _resolve_fx_usdcny(conn, at_utc=occ_utc, override_fx=override_fx)
            if val_curr == "CNY":
                new_cny = next_qty * unit_p
                new_usd = new_cny / val_fx_rate
            else:
                new_usd = next_qty * unit_p
                new_cny = new_usd * val_fx_rate
            if target_pid is None:
                rev_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(revision), 0) FROM billing_valuations
                    WHERE project_id IS NULL AND scope_id = ? AND effective_at = ?
                    """,
                    (scope_id, occ_utc),
                ).fetchone()
            else:
                rev_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(revision), 0) FROM billing_valuations
                    WHERE project_id = ? AND scope_id = ? AND effective_at = ?
                    """,
                    (target_pid, scope_id, occ_utc),
                ).fetchone()
            next_rev = int(rev_row[0] or 0) + 1
            next_status = "sold" if next_qty == ZERO else "holding"
            conn.execute(
                """
                INSERT INTO billing_valuations (
                    project_id, category, scope_id, label, effective_at, revision,
                    quantity, unit_price, currency, quote_id,
                    value_usd, value_cny, status, reason, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_pid,
                    latest_val["category"] or "",
                    scope_id,
                    latest_val["label"],
                    occ_utc,
                    next_rev,
                    _fmt_raw(next_qty),
                    _fmt_q8(unit_p),
                    val_curr,
                    val_fx_id,
                    _fmt_q8(new_usd),
                    _fmt_q8(new_cny),
                    next_status,
                    f"卖出兑现联动减持 (流水#{entry_id})",
                    now_utc,
                ),
            )
            conn.execute(
                """
                UPDATE billing_entries
                SET linked_val_project_id = ?, linked_val_scope = ?, linked_val_delta_qty = ?
                WHERE id = ?
                """,
                (target_pid, scope_id, _fmt_raw(actual_reduce), entry_id),
            )

        conn.commit()
        created = conn.execute("SELECT * FROM billing_entries WHERE id = ?", (entry_id,)).fetchone()
    return dict(created)


@router.post("/entries/{entry_id}/reverse", status_code=201)
async def reverse_billing_entry(entry_id: int, payload: BillingEntryReverse | None = None):
    now_utc = _utc_iso()
    reason = (payload.reason if payload else "").strip()
    with database.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            orig = conn.execute("SELECT * FROM billing_entries WHERE id = ?", (entry_id,)).fetchone()
            if orig is None:
                conn.rollback()
                raise HTTPException(status_code=404, detail="流水记录不存在")
            if orig["reverses_id"] is not None or int(orig["is_reversed"] or 0) != 0:
                conn.rollback()
                raise HTTPException(status_code=409, detail="该流水已冲销或本身为冲销记录")

            upd = conn.execute(
                """
                UPDATE billing_entries
                SET is_reversed = 1
                WHERE id = ? AND is_reversed = 0 AND reverses_id IS NULL
                """,
                (entry_id,),
            )
            if upd.rowcount != 1:
                conn.rollback()
                raise HTTPException(status_code=409, detail="该流水已被并发冲销")

            neg_raw = _fmt_raw(-Decimal(str(orig["amount_raw"])))
            neg_usd = _fmt_q8(-Decimal(str(orig["amount_usd"])))
            neg_cny = _fmt_q8(-Decimal(str(orig["amount_cny"])))
            rev_note = reason or f"冲销流水 #{entry_id}"
            try:
                cur = conn.execute(
                    """
                    INSERT INTO billing_entries (
                        project_id, kind, category, occurred_at_utc, recorded_at,
                        asset_key, amount_raw, decimals, price_quote_id, fx_quote_id,
                        amount_usd, amount_cny, source, status, network_id, tx_id,
                        operation_id, reverses_id, is_reversed, note
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 0, ?)
                    """,
                    (
                        orig["project_id"],
                        orig["kind"],
                        orig["category"],
                        orig["occurred_at_utc"],
                        now_utc,
                        orig["asset_key"],
                        neg_raw,
                        orig["decimals"],
                        orig["price_quote_id"],
                        orig["fx_quote_id"],
                        neg_usd,
                        neg_cny,
                        orig["source"],
                        orig["status"],
                        orig["network_id"],
                        f"rev_{entry_id}_{uuid.uuid4().hex[:12]}",
                        entry_id,
                        rev_note,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise HTTPException(status_code=409, detail="该流水已冲销") from exc

            # 若原收益流水联动扣减了账号库存，则冲销时同事务补回
            l_scope = str(orig["linked_val_scope"] or "").strip()
            l_delta_raw = str(orig["linked_val_delta_qty"] or "").strip()
            if l_scope and l_delta_raw:
                l_pid = orig["linked_val_project_id"]
                delta_qty = Decimal(l_delta_raw)
                if delta_qty > ZERO:
                    if l_pid is None:
                        latest_v = conn.execute(
                            """
                            SELECT * FROM billing_valuations
                            WHERE project_id IS NULL AND scope_id = ?
                            ORDER BY effective_at DESC, revision DESC, id DESC
                            LIMIT 1
                            """,
                            (l_scope,),
                        ).fetchone()
                    else:
                        latest_v = conn.execute(
                            """
                            SELECT * FROM billing_valuations
                            WHERE project_id = ? AND scope_id = ?
                            ORDER BY effective_at DESC, revision DESC, id DESC
                            LIMIT 1
                            """,
                            (l_pid, l_scope),
                        ).fetchone()
                    if latest_v is not None:
                        restored_qty = Decimal(str(latest_v["quantity"])) + delta_qty
                        unit_p = Decimal(str(latest_v["unit_price"]))
                        v_curr = str(latest_v["currency"])
                        eff_comp = max(str(latest_v["effective_at"]), str(orig["occurred_at_utc"]), now_utc)
                        fx_id_c, fx_rate_c = _resolve_fx_usdcny(conn, at_utc=eff_comp, override_fx=None)
                        if v_curr == "CNY":
                            comp_cny = restored_qty * unit_p
                            comp_usd = comp_cny / fx_rate_c
                        else:
                            comp_usd = restored_qty * unit_p
                            comp_cny = comp_usd * fx_rate_c
                        if l_pid is None:
                            rr = conn.execute(
                                "SELECT COALESCE(MAX(revision), 0) FROM billing_valuations WHERE project_id IS NULL AND scope_id = ? AND effective_at = ?",
                                (l_scope, eff_comp),
                            ).fetchone()
                        else:
                            rr = conn.execute(
                                "SELECT COALESCE(MAX(revision), 0) FROM billing_valuations WHERE project_id = ? AND scope_id = ? AND effective_at = ?",
                                (l_pid, l_scope, eff_comp),
                            ).fetchone()
                        next_comp_rev = int(rr[0] or 0) + 1
                        comp_status = "holding" if latest_v["status"] in ("sold", "zeroed") else str(latest_v["status"])
                        conn.execute(
                            """
                            INSERT INTO billing_valuations (
                                project_id, category, scope_id, label, effective_at, revision,
                                quantity, unit_price, currency, quote_id,
                                value_usd, value_cny, status, reason, recorded_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                l_pid,
                                latest_v["category"] or "",
                                l_scope,
                                latest_v["label"],
                                eff_comp,
                                next_comp_rev,
                                _fmt_raw(restored_qty),
                                _fmt_q8(unit_p),
                                v_curr,
                                fx_id_c,
                                _fmt_q8(comp_usd),
                                _fmt_q8(comp_cny),
                                comp_status,
                                f"冲销卖号回补库存 (流水#{entry_id})",
                                now_utc,
                            ),
                        )

            # 若原流水来自链上自动同步，记录抑制避免下次 CSV 扫回
            if (
                orig["kind"] == "gas"
                and str(orig["source"]) == "rpc_sync"
                and str(orig["network_id"] or "").strip()
                and str(orig["tx_id"] or "").strip()
            ):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO billing_tx_suppressions (network_id, tx_id, suppressed_at, reason)
                    VALUES (?, ?, ?, ?)
                    """,
                    (orig["network_id"], orig["tx_id"], now_utc, rev_note),
                )

            conn.commit()
            rev_row = conn.execute("SELECT * FROM billing_entries WHERE id = ?", (cur.lastrowid,)).fetchone()
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise
    return dict(rev_row)


@router.post("/valuations", status_code=201)
async def create_billing_valuation(payload: BillingValuationCreate):
    try:
        qty = _parse_decimal(payload.quantity, field_name="账号数量", allow_zero=True)
        unit_p = _parse_decimal(payload.unit_price, field_name="单号估值", allow_zero=True)
        eff_utc = _parse_utc_iso(payload.effective_at, default_now=True)
        override_fx = (
            _parse_decimal(payload.fx_usdcny, field_name="USD/CNY汇率", allow_zero=False)
            if payload.fx_usdcny not in (None, "")
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if qty != qty.to_integral_value():
        raise HTTPException(status_code=400, detail="账号数量必须为非负整数")

    now_utc = _utc_iso()
    scope_id = payload.scope_id.strip() or f"batch_{uuid.uuid4().hex[:10]}"
    label = payload.label.strip() or scope_id
    category = payload.category.strip()
    status = payload.status
    if qty == ZERO and status == "holding":
        status = "zeroed"
    if status in ("sold", "banned", "zeroed") and qty != ZERO:
        raise HTTPException(status_code=400, detail="已卖出/封号/归零状态的有效账号数量必须为 0")

    with database.get_conn() as conn:
        if payload.project_id is not None:
            proj = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (payload.project_id,)).fetchone()
            if proj is None:
                raise HTTPException(status_code=404, detail="计费项目不存在")

        fx_id, fx_rate = _resolve_fx_usdcny(conn, at_utc=eff_utc, override_fx=override_fx)
        if payload.currency == "CNY":
            val_cny = qty * unit_p
            val_usd = val_cny / fx_rate
        else:
            val_usd = qty * unit_p
            val_cny = val_usd * fx_rate

        if payload.project_id is None:
            rev_row = conn.execute(
                """
                SELECT COALESCE(MAX(revision), 0) FROM billing_valuations
                WHERE project_id IS NULL AND scope_id = ? AND effective_at = ?
                """,
                (scope_id, eff_utc),
            ).fetchone()
        else:
            rev_row = conn.execute(
                """
                SELECT COALESCE(MAX(revision), 0) FROM billing_valuations
                WHERE project_id = ? AND scope_id = ? AND effective_at = ?
                """,
                (payload.project_id, scope_id, eff_utc),
            ).fetchone()
        next_rev = int(rev_row[0] or 0) + 1

        cur = conn.execute(
            """
            INSERT INTO billing_valuations (
                project_id, category, scope_id, label, effective_at, revision,
                quantity, unit_price, currency, quote_id,
                value_usd, value_cny, status, reason, recorded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.project_id,
                category,
                scope_id,
                label,
                eff_utc,
                next_rev,
                _fmt_raw(qty),
                _fmt_q8(unit_p),
                payload.currency,
                fx_id,
                _fmt_q8(val_usd),
                _fmt_q8(val_cny),
                status,
                payload.reason.strip() or "人工手记估值",
                now_utc,
            ),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM billing_valuations WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(created)


@router.get("/quotes")
async def list_billing_quotes():
    with database.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM billing_quotes ORDER BY quoted_at DESC, id DESC LIMIT 100"
        ).fetchall()
    return {"quotes": [dict(r) for r in rows]}


@router.post("/quotes", status_code=201)
async def create_billing_quote(payload: BillingQuoteCreate):
    base_asset = payload.base_asset.strip().upper()
    if not base_asset:
        raise HTTPException(status_code=400, detail="资产名称不能为空")
    try:
        rate = _parse_decimal(payload.rate, field_name="报价汇率", allow_zero=False)
        quoted_at = _parse_utc_iso(payload.quoted_at, default_now=True)
        with database.get_conn() as conn:
            qid, _ = _insert_quote(
                conn,
                base_asset=base_asset,
                quote_currency=payload.quote_currency,
                rate=rate,
                quoted_at=quoted_at,
                source=payload.source.strip() or "manual",
            )
            conn.commit()
            row = conn.execute("SELECT * FROM billing_quotes WHERE id = ?", (qid,)).fetchone()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return dict(row)


def _fetch_live_market_quotes() -> tuple[list[tuple[str, str, Decimal, str]], list[str]]:
    """从公开行情源拉取实时 USD/CNY 汇率与 BNB/ETH/SOL 美元参考价。"""
    fetched: dict[tuple[str, str], tuple[Decimal, str]] = {}
    errors: list[str] = []

    with httpx.Client(trust_env=False, timeout=8.0, follow_redirects=False) as client:
        # 1. USD -> CNY (er-api 主源，frankfurter 备源)
        fx_sources = (
            ("live:er-api", "https://open.er-api.com/v6/latest/USD"),
            ("live:frankfurter", "https://api.frankfurter.app/latest?from=USD&to=CNY"),
        )
        for src_name, url in fx_sources:
            try:
                resp = client.get(url)
                resp.raise_for_status()
                payload = resp.json()
                raw_rate = (payload.get("rates") or {}).get("CNY")
                rate = _parse_decimal(raw_rate, field_name="USD/CNY汇率", allow_zero=False)
                fetched[("USD", "CNY")] = (rate, src_name)
                break
            except Exception as exc:
                errors.append(f"{src_name}: {type(exc).__name__}")

        # 2. BNB / ETH / SOL -> USD (Binance 主源，CoinGecko 补缺/备源)
        binance_map = {"BNBUSDT": "BNB", "ETHUSDT": "ETH", "SOLUSDT": "SOL"}
        try:
            resp = client.get(
                "https://api.binance.com/api/v3/ticker/price",
                params={"symbols": '["BNBUSDT","ETHUSDT","SOLUSDT"]'},
            )
            resp.raise_for_status()
            items = resp.json()
            if isinstance(items, list):
                for item in items:
                    sym = str(item.get("symbol") or "").upper()
                    asset = binance_map.get(sym)
                    if not asset:
                        continue
                    try:
                        rate = _parse_decimal(item.get("price"), field_name=f"{asset}/USD", allow_zero=False)
                        fetched[(asset, "USD")] = (rate, "live:binance")
                    except ValueError as exc:
                        errors.append(f"live:binance({asset}): {exc}")
            else:
                errors.append("live:binance: invalid payload")
        except Exception as exc:
            errors.append(f"live:binance: {type(exc).__name__}")

        missing_crypto = [a for a in ("BNB", "ETH", "SOL") if (a, "USD") not in fetched]
        if missing_crypto:
            cg_map = {"binancecoin": "BNB", "ethereum": "ETH", "solana": "SOL"}
            try:
                resp = client.get(
                    "https://api.coingecko.com/api/v3/simple/price",
                    params={"ids": "binancecoin,ethereum,solana", "vs_currencies": "usd"},
                )
                resp.raise_for_status()
                cg_data = resp.json()
                for cg_id, asset in cg_map.items():
                    if (asset, "USD") in fetched:
                        continue
                    raw_usd = (cg_data.get(cg_id) or {}).get("usd") if isinstance(cg_data, dict) else None
                    try:
                        rate = _parse_decimal(raw_usd, field_name=f"{asset}/USD", allow_zero=False)
                        fetched[(asset, "USD")] = (rate, "live:coingecko")
                    except ValueError as exc:
                        errors.append(f"live:coingecko({asset}): {exc}")
            except Exception as exc:
                errors.append(f"live:coingecko: {type(exc).__name__}")

    ordered: list[tuple[str, str, Decimal, str]] = []
    for key in (("USD", "CNY"), ("BNB", "USD"), ("ETH", "USD"), ("SOL", "USD")):
        if key in fetched:
            rate, src = fetched[key]
            ordered.append((key[0], key[1], rate, src))
    return ordered, errors


@router.post("/quotes/refresh", status_code=201)
async def refresh_billing_quotes():
    fetched, errors = await asyncio.to_thread(_fetch_live_market_quotes)
    if not fetched:
        raise HTTPException(
            status_code=502,
            detail="同步实时行情失败: " + "; ".join(errors or ["无可用行情源"]),
        )
    now_utc = _utc_iso()
    inserted_ids: list[int] = []
    with database.get_conn() as conn:
        for base_asset, quote_curr, rate, source in fetched:
            qid, _ = _insert_quote(
                conn,
                base_asset=base_asset,
                quote_currency=quote_curr,
                rate=rate,
                quoted_at=now_utc,
                source=source,
            )
            inserted_ids.append(qid)
        conn.commit()
        placeholders = ",".join("?" for _ in inserted_ids)
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM billing_quotes WHERE id IN ({placeholders}) ORDER BY id ASC",
                tuple(inserted_ids),
            ).fetchall()
        ]
    return {"updated": rows, "errors": errors, "quoted_at": now_utc}


@router.get("/export.csv")
async def export_billing_csv(
    range: str = Query(default="all"),
    project_id: int | None = Query(default=None),
    scope: Literal["entries", "projects"] = Query(default="entries"),
    include_archived: bool = Query(default=False),
):
    with database.get_conn() as conn:
        sync_af_billing_projects(conn)
        state = _build_billing_state(
            conn,
            range_name=range,
            project_id=project_id,
            include_archived=include_archived,
        )

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    if scope == "projects":
        writer.writerow(
            [
                "项目名称",
                "来源",
                "链",
                "Gas币种",
                "阶段",
                "账号数",
                "Gas消耗(币本位)",
                "Gas费(USD)",
                "运维成本(USD)",
                "总成本(USD)",
                "账号估值(USD)",
                "空投实收(USD)",
                "已实现盈亏(USD)",
                "含浮盈盈亏(USD)",
                "总成本(CNY)",
                "含浮盈盈亏(CNY)",
                "累计ROI(%)",
                "备注",
            ]
        )
        for p in state["projects"]:
            writer.writerow(
                [
                    _sanitize_csv_text(p["display_name"]),
                    p["source_kind"],
                    _sanitize_csv_text(p["network"]),
                    _sanitize_csv_text(p["gas_symbol"]),
                    p["stage"],
                    p["account_count"],
                    " + ".join(f"{v} {k}" for k, v in (p.get("gas_by_asset") or {}).items()) or f"0 {p['gas_symbol']}",
                    p["gas_usd"],
                    p["op_cost_usd"],
                    p["cost_usd"],
                    p["valuation_usd"],
                    p["income_usd"],
                    p["realized_pnl_usd"],
                    p["total_pnl_usd"],
                    p["cost_cny"],
                    p["total_pnl_cny"],
                    "" if p["cum_roi_pct"] is None else str(p["cum_roi_pct"]),
                    _sanitize_csv_text(p["note"]),
                ]
            )
    else:
        writer.writerow(
            [
                "ID",
                "发生时间(UTC)",
                "项目名称",
                "类型",
                "分类",
                "状态",
                "币种",
                "原始数量",
                "金额(USD)",
                "金额(CNY)",
                "网络",
                "交易哈希",
                "冲销原ID",
                "备注",
            ]
        )
        for e in state["entries"]:
            writer.writerow(
                [
                    e["id"],
                    e["occurred_at_utc"],
                    _sanitize_csv_text(e["project_name"]),
                    e["kind"],
                    _sanitize_csv_text(e["category"]),
                    e["status"],
                    _sanitize_csv_text(e["asset_key"]),
                    e["amount_raw"],
                    e["amount_usd"],
                    e["amount_cny"],
                    _sanitize_csv_text(e["network_id"]),
                    _sanitize_csv_text(e["tx_id"]),
                    "" if e["reverses_id"] is None else str(e["reverses_id"]),
                    _sanitize_csv_text(e["note"]),
                ]
            )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    fname = f"autofactory-billing-{scope}-{state['meta']['range']}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        },
    )


@router.get("/rpc/chains")
async def list_billing_rpc_chains():
    from app import billing_rpc

    return {"chains": billing_rpc.list_supported_chains()}


@router.post("/gas/sync")
async def sync_billing_gas(payload: BillingGasSyncRequest):
    from app import billing_rpc

    return await asyncio.to_thread(
        billing_rpc.sync_project_gas_from_rpc,
        project_id=payload.project_id,
        mode=payload.mode,
        network=payload.network,
        tx_hashes_text=payload.tx_hashes_text,
        custom_rpc_url=payload.custom_rpc_url,
        max_txs=payload.max_txs,
        cursor=payload.cursor,
        include_invites=payload.include_invites,
        include_suppressed=payload.include_suppressed,
    )


@router.post("/gas/sync-all")
async def sync_all_billing_gas():
    from app import billing_rpc

    return await asyncio.to_thread(
        billing_rpc.sync_all_mainnet_projects_gas,
        max_batches_per_project=3,
        max_txs_per_batch=100,
        trigger="manual",
    )
