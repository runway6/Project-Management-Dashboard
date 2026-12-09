# -*- coding: utf-8 -*-
"""
链上每日签到 Gas 自动预估引擎 (gas_estimator.py)
============================================================
基于「历史累计成功签到次数 × 链上真实回执抽样单次平均 Gas × 实时币价」计算各主网项目累计预估 Gas：
1. 绝不覆盖 Mac 权威计费库（hub.db）中已入账的真实 Gas 流水；
2. 仅对主网且存在真实签到 TxHash 样本的项目抽样最多 5 笔 `eth_getTransactionReceipt`（自动计入 OP Stack L2 的 `l1Fee`），多 RPC 自动容错切换；
3. 实时币价优先读取 Binance 公开行情，失败依次降级 CoinGecko 与 Mac 账本报价；
4. 单项目均耗磁盘缓存 6 小时、实时币价缓存 10 分钟，响应零卡顿；返回结果严格剔除原始 `sample_txs`。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# 各主网公共只读 JSON-RPC 容错池（按实测稳定性排序）
DEFAULT_CHAIN_RPCS: dict[str, list[str]] = {
    "BSC": [
        "https://bsc-dataseed.bnbchain.org",
        "https://bsc-dataseed.binance.org",
        "https://bsc-dataseed1.defibit.io",
        "https://bsc-rpc.publicnode.com",
    ],
    "OPBNB": [
        "https://opbnb-mainnet-rpc.bnbchain.org",
        "https://opbnb-rpc.publicnode.com",
    ],
    "BASE": [
        "https://mainnet.base.org",
        "https://base-rpc.publicnode.com",
        "https://base.llamarpc.com",
    ],
    "ETH": [
        "https://ethereum-rpc.publicnode.com",
        "https://eth.llamarpc.com",
        "https://cloudflare-eth.com",
    ],
    "ARB": [
        "https://arb1.arbitrum.io/rpc",
        "https://arbitrum-one-rpc.publicnode.com",
    ],
    "OP": [
        "https://mainnet.optimism.io",
        "https://optimism-rpc.publicnode.com",
    ],
    "POLYGON": [
        "https://polygon-bor-rpc.publicnode.com",
        "https://polygon-rpc.com",
    ],
}

_COINGECKO_IDS: dict[str, str] = {
    "BNB": "binancecoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "MATIC": "matic-network",
    "POL": "matic-network",
    "AVAX": "avalanche-2",
}

AVG_GAS_CACHE_TTL_SEC = 6 * 3600
PRICE_CACHE_TTL_SEC = 10 * 60

_PART_LABELS: dict[str, str] = {
    "checkin": "主号每日签到",
    "invite_fund": "邀请转 Gas",
    "invite_checkin": "邀请号签到",
    "invite_sweep": "邀请号归集",
}
_EXTRA_PART_ORDER: tuple[str, ...] = ("invite_fund", "invite_checkin", "invite_sweep")

JsonHttpFetcher = Callable[[str, Optional[Any], float], Any]


def _default_json_http(url: str, payload: Optional[Any] = None, timeout: float = 6.0) -> Any:
    """使用标准库发起只读 JSON 请求（自动复用 Windows 系统/Clash 代理，不引入第三方依赖）。"""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}
    data_bytes: Optional[bytes] = None
    method = "GET"
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _to_dec(val: Any) -> Decimal:
    try:
        d = Decimal(str(val if val is not None else "0").strip() or "0")
        return d if d.is_finite() else Decimal("0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _fmt_dec(val: Decimal, max_dp: int = 8) -> str:
    if val <= 0:
        return "0"
    q = Decimal(10) ** (-max_dp)
    rounded = val.quantize(q)
    txt = format(rounded, "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def _parse_hex_int(raw: Any) -> int:
    if isinstance(raw, int):
        return max(0, raw)
    txt = str(raw or "").strip()
    if not txt:
        return 0
    try:
        return max(0, int(txt, 16) if txt.lower().startswith("0x") else int(txt))
    except ValueError:
        return 0


def parse_receipt_fee_native(receipt: Mapping[str, Any]) -> Optional[float]:
    """从 EVM 交易回执解析总手续费（原生币单位），自动包含 OP Stack L2 的 l1Fee。"""
    if not isinstance(receipt, Mapping):
        return None
    gas_used = _parse_hex_int(receipt.get("gasUsed"))
    eff_price = _parse_hex_int(receipt.get("effectiveGasPrice") or receipt.get("gasPrice"))
    l1_fee = _parse_hex_int(receipt.get("l1Fee"))
    total_wei = gas_used * eff_price + l1_fee
    if total_wei <= 0:
        return None
    return float(Decimal(total_wei) / Decimal("1000000000000000000"))


def fetch_avg_gas_for_txs(
    network: str,
    tx_hashes: Sequence[str],
    *,
    timeout: float = 7.0,
    http_fetcher: JsonHttpFetcher = _default_json_http,
) -> dict[str, Any]:
    """
    通过批量 JSON-RPC 抽样查询最多 5 笔交易回执，计算单次平均 Gas（原生币）。
    多 RPC 自动故障切换，单项目独立小 Batch 防大批量触发公共节点 403/限流。
    """
    net_key = str(network or "").strip().upper()
    rpcs = DEFAULT_CHAIN_RPCS.get(net_key, [])
    clean_hashes: list[str] = []
    for h in tx_hashes or []:
        s = str(h or "").strip()
        if TX_HASH_RE.fullmatch(s) and s.lower() not in {x.lower() for x in clean_hashes}:
            clean_hashes.append(s)
            if len(clean_hashes) >= 5:
                break

    if not rpcs or not clean_hashes:
        return {"avg_gas_native": 0.0, "sample_count": 0, "rpc_used": ""}

    batch_req = [
        {"jsonrpc": "2.0", "id": idx, "method": "eth_getTransactionReceipt", "params": [txh]}
        for idx, txh in enumerate(clean_hashes)
    ]
    for rpc_url in rpcs:
        try:
            resp = http_fetcher(rpc_url, batch_req, timeout)
            if not isinstance(resp, list):
                continue
            fees: list[float] = []
            for item in resp:
                if not isinstance(item, Mapping):
                    continue
                rc = item.get("result")
                if not isinstance(rc, Mapping):
                    continue
                fee = parse_receipt_fee_native(rc)
                if fee is not None and fee > 0:
                    fees.append(fee)
            if fees:
                return {
                    "avg_gas_native": sum(fees) / len(fees),
                    "sample_count": len(fees),
                    "rpc_used": rpc_url,
                }
        except Exception:
            continue

    return {"avg_gas_native": 0.0, "sample_count": 0, "rpc_used": ""}


def fetch_live_token_prices(
    symbols: Sequence[str],
    *,
    fallback_quotes: Optional[Mapping[str, float]] = None,
    timeout: float = 5.0,
    http_fetcher: JsonHttpFetcher = _default_json_http,
) -> dict[str, Any]:
    """
    获取代币当前实时 USD 价格：
    1. 优先 Binance 公开 Ticker（单次批量请求，亚秒级）；
    2. 失败回退 CoinGecko 公开行情；
    3. 离线兜底 Mac 计费账本报价（billing_quotes）。
    """
    clean_syms = sorted({str(s or "").strip().upper() for s in symbols if str(s or "").strip()})
    prices: dict[str, float] = {}
    for sym in clean_syms:
        if sym in ("USD", "USDT", "USDC"):
            prices[sym] = 1.0

    need_fetch = [s for s in clean_syms if s not in prices]
    source = "none"

    if need_fetch:
        # 1) Binance 批量现价
        try:
            pairs = [f'"{s}USDT"' for s in need_fetch]
            q_enc = "%5B" + ",".join(pairs).replace('"', "%22") + "%5D"
            url = f"https://api.binance.com/api/v3/ticker/price?symbols={q_enc}"
            data = http_fetcher(url, None, timeout)
            if isinstance(data, list):
                hit = 0
                for item in data:
                    if not isinstance(item, Mapping):
                        continue
                    pair = str(item.get("symbol") or "").upper()
                    if pair.endswith("USDT"):
                        base = pair[:-4]
                        px = float(item.get("price") or 0)
                        if base in need_fetch and px > 0:
                            prices[base] = round(px, 4)
                            hit += 1
                if hit > 0:
                    source = "binance"
        except Exception:
            pass

    missing = [s for s in clean_syms if s not in prices]
    if missing:
        # 2) CoinGecko 备选现价
        cg_map = {_COINGECKO_IDS[s]: s for s in missing if s in _COINGECKO_IDS}
        if cg_map:
            try:
                ids_str = ",".join(sorted(cg_map.keys()))
                url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids_str}&vs_currencies=usd"
                data = http_fetcher(url, None, timeout)
                if isinstance(data, Mapping):
                    hit = 0
                    for cg_id, sym in cg_map.items():
                        entry = data.get(cg_id)
                        if isinstance(entry, Mapping) and float(entry.get("usd") or 0) > 0:
                            prices[sym] = round(float(entry["usd"]), 4)
                            hit += 1
                    if hit > 0 and source == "none":
                        source = "coingecko"
            except Exception:
                pass

    # 3) 离线兜底 Mac 账本报价
    if fallback_quotes:
        for sym in clean_syms:
            if sym not in prices:
                fb = float(fallback_quotes.get(sym) or 0)
                if fb > 0:
                    prices[sym] = round(fb, 4)
                    if source == "none":
                        source = "billing_quote"

    return {
        "prices_usd": prices,
        "source": source,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def _load_disk_cache(cache_path: Optional[Path]) -> dict[str, Any]:
    if cache_path is None or not cache_path.is_file():
        return {"prices": {}, "projects": {}}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "prices": raw.get("prices") if isinstance(raw.get("prices"), dict) else {},
                "projects": raw.get("projects") if isinstance(raw.get("projects"), dict) else {},
            }
    except Exception:
        pass
    return {"prices": {}, "projects": {}}


def _save_disk_cache(cache_path: Optional[Path], data: dict[str, Any]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(
            f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def enrich_gas_summary_with_estimates(
    mac_payload: Mapping[str, Any],
    *,
    cache_path: Optional[Path] = None,
    force_refresh: bool = False,
    now_ts: Optional[float] = None,
    price_fetcher: Optional[Callable[..., dict[str, Any]]] = None,
    avg_gas_fetcher: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    在 Mac 权威计费 Gas 汇总的基础上，自动叠加「历史签到次数 × 链上均耗 × 实时币价」预估：
    - 无样本的项目零外网调用；
    - 严格剔除所有 `sample_txs` 原始哈希再返回给前端。
    """
    out = json.loads(json.dumps(dict(mac_payload), ensure_ascii=False))
    if not out.get("available") or not isinstance(out.get("projects"), dict):
        return out

    now = float(now_ts if now_ts is not None else time.time())
    cache = _load_disk_cache(cache_path)
    cache_dirty = False

    raw_quotes = out.pop("quotes_usd", None)
    fallback_quotes: dict[str, float] = {}
    if isinstance(raw_quotes, Mapping):
        for k, v in raw_quotes.items():
            try:
                fv = float(v)
                if fv > 0:
                    fallback_quotes[str(k).upper()] = fv
            except (TypeError, ValueError):
                pass

    projects: dict[str, dict[str, Any]] = out["projects"]
    needed_symbols: set[str] = set()
    p_avg_fn = avg_gas_fetcher or fetch_avg_gas_for_txs
    p_price_fn = price_fetcher or fetch_live_token_prices

    # 1) 逐项目、逐分项（主号签到 + 邀请转Gas/邀请签到/邀请归集）解析或复用均耗缓存
    def _resolve_avg(cache_key: str, net: str, sym: str, txs: list[str]) -> Optional[dict[str, Any]]:
        nonlocal cache_dirty
        if not txs:
            return None
        cached_item = cache["projects"].get(cache_key) if isinstance(cache["projects"].get(cache_key), dict) else None
        cache_valid = (
            not force_refresh
            and cached_item is not None
            and cached_item.get("network") == net
            and float(cached_item.get("avg_gas_native") or 0) > 0
            and (now - float(cached_item.get("ts") or 0)) < AVG_GAS_CACHE_TTL_SEC
        )
        if cache_valid:
            return cached_item
        fetched = p_avg_fn(net, txs)
        avg_val = float(fetched.get("avg_gas_native") or 0)
        scnt = int(fetched.get("sample_count") or 0)
        if avg_val > 0 and scnt > 0:
            entry = {
                "network": net,
                "gas_symbol": sym,
                "avg_gas_native": avg_val,
                "sample_count": scnt,
                "rpc_used": str(fetched.get("rpc_used") or ""),
                "ts": now,
            }
            cache["projects"][cache_key] = entry
            cache_dirty = True
            return entry
        if cached_item is not None and float(cached_item.get("avg_gas_native") or 0) > 0:
            return cached_item
        return None

    proj_parts_resolved: dict[str, list[dict[str, Any]]] = {}
    for tid, pinfo in projects.items():
        if not isinstance(pinfo, dict):
            continue
        sample_txs = pinfo.pop("sample_txs", None)
        if not isinstance(sample_txs, list):
            sample_txs = []
        raw_extra = pinfo.pop("extra_tx_parts", None)
        if not isinstance(raw_extra, dict):
            raw_extra = {}

        net = str(pinfo.get("network") or "").strip().upper()
        sym = str(pinfo.get("gas_symbol") or "").strip().upper()
        gas_type = str(pinfo.get("gas_type") or "").strip().lower()
        checkins = max(0, int(pinfo.get("checkin_count") or 0))
        if gas_type != "mainnet" or not sym:
            continue

        resolved_list: list[dict[str, Any]] = []
        if sample_txs and checkins > 0:
            avg_main = _resolve_avg(tid, net, sym, sample_txs)
            if avg_main is not None:
                resolved_list.append({
                    "key": "checkin",
                    "label": _PART_LABELS["checkin"],
                    "count": checkins,
                    "avg_gas_native": float(avg_main["avg_gas_native"]),
                    "sample_count": int(avg_main.get("sample_count") or 0),
                })

        for pkey in _EXTRA_PART_ORDER:
            pobj = raw_extra.get(pkey)
            if not isinstance(pobj, Mapping):
                continue
            pcnt = max(0, int(pobj.get("count") or 0))
            ptxs = pobj.get("sample_txs") if isinstance(pobj.get("sample_txs"), list) else []
            if pcnt <= 0 or not ptxs:
                continue
            avg_ext = _resolve_avg(f"{tid}:{pkey}", net, sym, ptxs)
            if avg_ext is not None:
                resolved_list.append({
                    "key": pkey,
                    "label": _PART_LABELS.get(pkey, pkey),
                    "count": pcnt,
                    "avg_gas_native": float(avg_ext["avg_gas_native"]),
                    "sample_count": int(avg_ext.get("sample_count") or 0),
                })

        if resolved_list:
            needed_symbols.add(sym)
            proj_parts_resolved[tid] = resolved_list

    # 2) 拉取或复用实时币价缓存（仅当存在有效抽样分项时）
    prices_usd: dict[str, float] = {}
    price_source = "none"
    price_updated_at = ""
    if proj_parts_resolved:
        cached_px = cache.get("prices") if isinstance(cache.get("prices"), dict) else {}
        cached_map = cached_px.get("prices_usd") if isinstance(cached_px.get("prices_usd"), dict) else {}
        px_valid = (
            not force_refresh
            and bool(cached_map)
            and all(s in cached_map for s in needed_symbols)
            and (now - float(cached_px.get("ts") or 0)) < PRICE_CACHE_TTL_SEC
        )
        if px_valid:
            prices_usd = {str(k).upper(): float(v) for k, v in cached_map.items()}
            price_source = str(cached_px.get("source") or "cache")
            price_updated_at = str(cached_px.get("updated_at") or "")
        else:
            px_res = p_price_fn(sorted(needed_symbols), fallback_quotes=fallback_quotes)
            prices_usd = {str(k).upper(): float(v) for k, v in (px_res.get("prices_usd") or {}).items()}
            price_source = str(px_res.get("source") or "none")
            price_updated_at = str(px_res.get("updated_at") or "")
            if prices_usd:
                cache["prices"] = {
                    "prices_usd": prices_usd,
                    "source": price_source,
                    "updated_at": price_updated_at,
                    "ts": now,
                }
                cache_dirty = True
            elif cached_map:
                prices_usd = {str(k).upper(): float(v) for k, v in cached_map.items()}
                price_source = str(cached_px.get("source") or "cache")
                price_updated_at = str(cached_px.get("updated_at") or "")

    if cache_dirty:
        _save_disk_cache(cache_path, cache)

    # 3) 逐项目汇总分项预估与全局合并汇总（实测账本优先 + 未同步项目补预估）
    zero = Decimal("0")
    est_totals_by_asset: dict[str, Decimal] = {}
    comb_totals_by_asset: dict[str, Decimal] = {}
    est_total_usd = zero
    comb_total_usd = zero
    estimated_projects_count = 0

    for tid, pinfo in projects.items():
        if not isinstance(pinfo, dict):
            continue
        sym = str(pinfo.get("gas_symbol") or "").strip().upper()
        checkins = max(0, int(pinfo.get("checkin_count") or 0))
        days = max(0, int(pinfo.get("checkin_days") or 0))
        has_actual = bool(pinfo.get("gas_by_asset")) or bool(pinfo.get("unpriced_gas_by_asset"))

        # 先将已入账真实 Gas 计入合并总额
        if has_actual:
            for m_key in ("gas_by_asset", "unpriced_gas_by_asset"):
                amap = pinfo.get(m_key)
                if isinstance(amap, Mapping):
                    for a_sym, a_val in amap.items():
                        d = _to_dec(a_val)
                        if d > zero:
                            comb_totals_by_asset[a_sym] = comb_totals_by_asset.get(a_sym, zero) + d
            comb_total_usd += _to_dec(pinfo.get("gas_usd"))

        parts = proj_parts_resolved.get(tid)
        if parts and sym:
            px = _to_dec(prices_usd.get(sym, 0.0))
            proj_est_nat = zero
            proj_est_usd = zero
            total_tx_count = 0
            breakdown_out: list[dict[str, Any]] = []
            main_avg_str = ""
            main_samples = 0
            invite_count = 0

            for part in parts:
                pcnt = int(part["count"])
                pavg = _to_dec(part["avg_gas_native"])
                pnat = pavg * Decimal(pcnt)
                pusd = pnat * px if px > zero else zero
                proj_est_nat += pnat
                proj_est_usd += pusd
                total_tx_count += pcnt
                if part["key"] == "checkin":
                    main_avg_str = _fmt_dec(pavg, 9)
                    main_samples = int(part["sample_count"])
                elif part["key"] in ("invite_checkin", "invite_fund"):
                    invite_count = max(invite_count, pcnt)
                breakdown_out.append({
                    "key": part["key"],
                    "label": part["label"],
                    "count": pcnt,
                    "avg_gas_native": _fmt_dec(pavg, 9),
                    "sample_count": int(part["sample_count"]),
                    "estimated_gas_native": _fmt_dec(pnat, 8),
                    "estimated_gas_usd": round(float(pusd), 4) if px > zero else None,
                })

            pinfo["estimate"] = {
                "available": True,
                "checkin_count": checkins,
                "checkin_days": days,
                "invite_count": invite_count,
                "total_tx_count": total_tx_count,
                "gas_symbol": sym,
                "avg_gas_native": main_avg_str or breakdown_out[0]["avg_gas_native"],
                "sample_count": main_samples or breakdown_out[0]["sample_count"],
                "token_price_usd": round(float(px), 4) if px > zero else None,
                "price_source": price_source,
                "estimated_gas_native": _fmt_dec(proj_est_nat, 8),
                "estimated_gas_usd": round(float(proj_est_usd), 4) if px > zero else None,
                "breakdown": breakdown_out,
            }
            est_totals_by_asset[sym] = est_totals_by_asset.get(sym, zero) + proj_est_nat
            est_total_usd += proj_est_usd
            estimated_projects_count += 1
            if not has_actual:
                comb_totals_by_asset[sym] = comb_totals_by_asset.get(sym, zero) + proj_est_nat
                comb_total_usd += proj_est_usd

    totals = out.get("totals")
    if not isinstance(totals, dict):
        totals = {}
        out["totals"] = totals

    totals["estimated_by_asset"] = {k: _fmt_dec(v, 8) for k, v in sorted(est_totals_by_asset.items()) if v > zero}
    totals["estimated_usd"] = round(float(est_total_usd), 4)
    totals["combined_by_asset"] = {k: _fmt_dec(v, 8) for k, v in sorted(comb_totals_by_asset.items()) if v > zero}
    totals["combined_usd"] = round(float(comb_total_usd), 4)
    totals["estimated_projects_count"] = estimated_projects_count
    totals["prices_usd"] = prices_usd
    totals["price_source"] = price_source
    totals["price_updated_at"] = price_updated_at
    return out
