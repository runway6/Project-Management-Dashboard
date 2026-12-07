from __future__ import annotations

import csv
import ipaddress
import json
import os
import re
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

from app import autofactory, billing, database

WEI_PER_ETHER = Decimal("1000000000000000000")
MAX_RPC_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PASTE_BYTES = 64 * 1024
MAX_CSV_FILES = 64
MAX_CSV_ROWS_PER_FILE = 50000
RPC_BATCH_SIZE = 20

TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
DAILY_CSV_RE = re.compile(r"^daily_tasks_\d{4}-\d{2}-\d{2}\.csv$")
TX_WHITELIST_COLUMNS = {
    "CHECKINTXHASH",
    "FUNDTXHASH",
    "SWEEPTXHASH",
    "GASTOPUPTXHASH",
    "TXHASH",
    "TRANSACTIONHASH",
    "LASTSETTLETX",
    "TESTNETLASTTX",
}

CHAIN_REGISTRY: dict[str, dict[str, Any]] = {
    "BSC": {
        "network": "BSC",
        "label": "BNB Smart Chain",
        "chain_id": 56,
        "gas_symbol": "BNB",
        "is_testnet": False,
        "fee_model": "evm",
        "rpcs": [
            "https://bsc-rpc.publicnode.com",
            "https://bsc-dataseed.binance.org",
            "https://bsc-dataseed1.defibit.io",
        ],
    },
    "OPBNB": {
        "network": "OPBNB",
        "label": "opBNB Mainnet",
        "chain_id": 204,
        "gas_symbol": "BNB",
        "is_testnet": False,
        "fee_model": "op_stack",
        "rpcs": [
            "https://opbnb-rpc.publicnode.com",
            "https://opbnb-mainnet-rpc.bnbchain.org",
        ],
    },
    "ETH": {
        "network": "ETH",
        "label": "Ethereum Mainnet",
        "chain_id": 1,
        "gas_symbol": "ETH",
        "is_testnet": False,
        "fee_model": "evm",
        "rpcs": [
            "https://ethereum-rpc.publicnode.com",
        ],
    },
    "BASE": {
        "network": "BASE",
        "label": "Base Mainnet",
        "chain_id": 8453,
        "gas_symbol": "ETH",
        "is_testnet": False,
        "fee_model": "op_stack",
        "rpcs": [
            "https://base-rpc.publicnode.com",
            "https://mainnet.base.org",
        ],
    },
    "ARB": {
        "network": "ARB",
        "label": "Arbitrum One",
        "chain_id": 42161,
        "gas_symbol": "ETH",
        "is_testnet": False,
        "fee_model": "evm",
        "rpcs": [
            "https://arbitrum-one-rpc.publicnode.com",
        ],
    },
    "OP": {
        "network": "OP",
        "label": "OP Mainnet",
        "chain_id": 10,
        "gas_symbol": "ETH",
        "is_testnet": False,
        "fee_model": "op_stack",
        "rpcs": [
            "https://optimism-rpc.publicnode.com",
        ],
    },
    "SEPOLIA": {
        "network": "SEPOLIA",
        "label": "Ethereum Sepolia",
        "chain_id": 11155111,
        "gas_symbol": "ETH",
        "is_testnet": True,
        "fee_model": "evm",
        "rpcs": [
            "https://ethereum-sepolia-rpc.publicnode.com",
        ],
    },
    "BSC-TESTNET": {
        "network": "BSC-TESTNET",
        "label": "BSC Testnet",
        "chain_id": 97,
        "gas_symbol": "BNB",
        "is_testnet": True,
        "fee_model": "evm",
        "rpcs": [
            "https://bsc-testnet-rpc.publicnode.com",
        ],
    },
    "BASE-SEPOLIA": {
        "network": "BASE-SEPOLIA",
        "label": "Base Sepolia",
        "chain_id": 84532,
        "gas_symbol": "ETH",
        "is_testnet": True,
        "fee_model": "op_stack",
        "rpcs": [
            "https://base-sepolia-rpc.publicnode.com",
        ],
    },
}

_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_KEYS: set[tuple[str, str]] = set()


def list_supported_chains() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, cfg in CHAIN_REGISTRY.items():
        first_rpc = cfg["rpcs"][0] if cfg["rpcs"] else ""
        host = urlparse(first_rpc).hostname or ""
        out.append(
            {
                "network": key,
                "label": cfg["label"],
                "chain_id": cfg["chain_id"],
                "gas_symbol": cfg["gas_symbol"],
                "is_testnet": cfg["is_testnet"],
                "fee_model": cfg["fee_model"],
                "default_rpc_host": host,
            }
        )
    return out


def validate_and_redact_rpc_url(raw_url: str) -> tuple[str, str]:
    """校验自定义 RPC URL 仅允许公网 HTTPS，禁止 SSRF 访问内网/环回/元数据地址，返回 (原URL, 脱敏Host)。"""
    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("自定义 RPC URL 不能为空")
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("自定义 RPC 仅允许使用 https:// 协议")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("自定义 RPC URL 不允许包含用户名、密码或锚点片段")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("自定义 RPC URL 缺少主机名")
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError(f"禁止将内网或本机地址用作自定义 RPC: {host}")
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"自定义 RPC 主机解析失败 ({host}): {exc}") from exc
    if not infos:
        raise ValueError(f"自定义 RPC 未解析到任何 IP 地址: {host}")
    for info in infos:
        ip_str = str(info[4][0]).split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f"无法识别的解析 IP: {ip_str}") from exc
        if not ip_obj.is_global:
            raise ValueError(f"自定义 RPC 解析到非公网地址 ({ip_str})，已被 SSRF 防护拦截")
    redacted = f"https://{host}" + (f":{port}" if parsed.port else "")
    return url, redacted


def _is_remote_monitor_url(url: str) -> bool:
    txt = str(url or "").strip()
    if not txt:
        return False
    host = (urlparse(txt).hostname or "").strip().lower()
    if not host:
        return False
    return host not in {"127.0.0.1", "localhost", "::1"}


def _ensure_contained_file(path: Path, root: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"禁止读取符号链接或 Junction 文件: {path.name}")
    parent = path.parent
    while parent != root and parent != parent.parent:
        if parent.is_symlink():
            raise ValueError(f"禁止穿透符号链接目录: {parent.name}")
        parent = parent.parent
    resolved_root = root.resolve(strict=True)
    resolved_file = path.resolve(strict=True)
    resolved_file.relative_to(resolved_root)
    return resolved_file


def _resolve_project_data_dir(source_key: str) -> Path:
    key = str(source_key or "").strip()
    if not key or "/" in key or "\\" in key or ".." in key or "\x00" in key:
        raise ValueError(f"无效的项目目录标识: {source_key}")

    root_dir = autofactory.AUTO_FACTORY_ROOT
    shared_dir = os.environ.get("AUTO_FACTORY_SHARED_DIR", "").strip()
    local_shared = root_dir / "shared"
    if not shared_dir and not local_shared.is_dir() and _is_remote_monitor_url(autofactory.MONITOR_BASE_URL):
        raise ValueError(
            "当前面板连接了远端监控节点且未配置共享数据目录，无法直接扫描远端数据，请改用「手动粘贴 TxHash」同步"
        )

    candidates: list[tuple[Path, Path]] = []
    if shared_dir:
        sb = Path(shared_dir).expanduser()
        candidates.append((sb / "projects", sb / "projects" / key / "data"))
    if local_shared.is_dir():
        candidates.append((local_shared / "projects", local_shared / "projects" / key / "data"))
    cur_base = autofactory._current_dir(root_dir)
    if cur_base != root_dir:
        candidates.append((cur_base / "projects", cur_base / "projects" / key / "data"))
    candidates.append((root_dir / "projects", root_dir / "projects" / key / "data"))

    for proj_base, cand in candidates:
        if cand.exists():
            proj_parent = cand.parent
            if proj_parent.is_symlink() or not cand.is_dir() or cand.is_symlink():
                raise ValueError(f"项目数据目录不可用或为符号链接: {cand}")
            resolved_base = proj_base.resolve(strict=True)
            resolved_cand = cand.resolve(strict=True)
            try:
                resolved_cand.relative_to(resolved_base)
            except ValueError as exc:
                raise ValueError(f"项目数据目录越界: {cand}") from exc
            return resolved_cand
    raise ValueError(f"未找到项目 {key} 的 data/ 运行目录")


def scan_project_tx_hashes(source_key: str, *, include_invites: bool = False) -> dict[str, Any]:
    """仅读取白名单数据表中的白名单 TxHash 列，绝不读取 config/ 目录。"""
    data_dir = _resolve_project_data_dir(source_key)

    target_files: list[tuple[Path, str]] = []
    accounts_csv = data_dir / "accounts.csv"
    if accounts_csv.exists() and accounts_csv.is_file():
        target_files.append((accounts_csv, "accounts.csv"))

    daily_dir = data_dir / "daily"
    if daily_dir.exists() and daily_dir.is_dir() and not daily_dir.is_symlink():
        daily_files = sorted(
            [p for p in daily_dir.iterdir() if p.is_file() and DAILY_CSV_RE.fullmatch(p.name)],
            key=lambda p: p.name,
            reverse=True,
        )
        for df in daily_files[: MAX_CSV_FILES - 2]:
            target_files.append((df, f"daily/{df.name}"))

    if include_invites:
        inv_csv = data_dir / "invites" / "invite_wallets.csv"
        if inv_csv.exists() and inv_csv.is_file():
            target_files.append((inv_csv, "invites/invite_wallets.csv"))

    seen: set[str] = set()
    candidates: list[dict[str, str]] = []
    scanned_files: list[str] = []
    any_col_matched = False

    for fpath, rel_name in target_files:
        safe_path = _ensure_contained_file(fpath, data_dir)
        scanned_files.append(rel_name)
        with safe_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                continue
            col_indices: list[tuple[int, str]] = []
            for idx, col_name in enumerate(header):
                norm_col = str(col_name or "").strip().upper()
                if norm_col in TX_WHITELIST_COLUMNS:
                    col_indices.append((idx, str(col_name).strip()))
            if not col_indices:
                continue
            any_col_matched = True
            for row_no, row in enumerate(reader, start=1):
                if row_no > MAX_CSV_ROWS_PER_FILE:
                    break
                for idx, orig_col in col_indices:
                    if idx >= len(row):
                        continue
                    cell = str(row[idx] or "").strip()
                    if not cell or not TX_HASH_RE.fullmatch(cell):
                        continue
                    tx_norm = cell.lower()
                    if tx_norm in seen:
                        continue
                    seen.add(tx_norm)
                    candidates.append(
                        {
                            "tx_hash": tx_norm,
                            "column": orig_col,
                            "file_rel": rel_name,
                        }
                    )

    return {
        "candidates": candidates,
        "scanned_files": scanned_files,
        "has_tx_column": any_col_matched,
    }


def parse_pasted_tx_hashes(raw_text: str) -> tuple[list[dict[str, str]], list[str]]:
    text = str(raw_text or "")
    if len(text.encode("utf-8", errors="ignore")) > MAX_PASTE_BYTES:
        raise ValueError("单次粘贴文本不能超过 64 KB")
    tokens = [tok.strip() for tok in re.split(r"[\s,;，；]+", text) if tok.strip()]
    seen: set[str] = set()
    candidates: list[dict[str, str]] = []
    errors: list[str] = []
    for tok in tokens:
        if not TX_HASH_RE.fullmatch(tok):
            errors.append(f"忽略无效哈希格式: {tok[:24]}")
            continue
        tx_norm = tok.lower()
        if tx_norm in seen:
            continue
        seen.add(tx_norm)
        candidates.append({"tx_hash": tx_norm, "column": "manual_paste", "file_rel": ""})
        if len(candidates) >= 100:
            if len(tokens) > 100:
                errors.append("手动粘贴单次最多处理 100 条去重后的有效交易哈希")
            break
    return candidates, errors


def _parse_hex_int(raw: Any, *, field_name: str = "hex") -> int:
    if raw is None:
        raise ValueError(f"缺失整数字段 {field_name}")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    txt = str(raw).strip()
    if not txt:
        raise ValueError(f"整数字段为空: {field_name}")
    if txt.startswith(("0x", "0X")):
        return int(txt, 16)
    return int(txt, 10)


def _rpc_post_json(client: httpx.Client, rpc_url: str, payload: Any) -> Any:
    resp = client.post(
        rpc_url,
        json=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    if resp.status_code == 429:
        retry_after = resp.headers.get("Retry-After", "").strip()
        raise RuntimeError(f"RPC 限流 (HTTP 429{', Retry-After=' + retry_after if retry_after else ''})")
    resp.raise_for_status()
    if len(resp.content) > MAX_RPC_RESPONSE_BYTES:
        raise RuntimeError("RPC 响应体积超过 2 MB 上限")
    return resp.json()


def _probe_working_rpc(
    client: httpx.Client,
    *,
    rpc_candidates: list[tuple[str, str]],
    expected_chain_id: int,
    custom_mode: bool,
) -> tuple[str, str, list[str]]:
    errors: list[str] = []
    for url, host_label in rpc_candidates:
        try:
            data = _rpc_post_json(client, url, {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
            if not isinstance(data, dict) or data.get("error"):
                err_msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else "invalid json"
                errors.append(f"{host_label}: {err_msg}")
                continue
            got_cid = _parse_hex_int(data.get("result"), field_name="eth_chainId")
            if got_cid != expected_chain_id:
                msg = f"RPC 链 ID 不匹配: 节点 {host_label} 返回 {got_cid}，预期 {expected_chain_id}"
                if custom_mode:
                    raise HTTPException(status_code=400, detail=msg)
                errors.append(msg)
                continue
            return url, host_label, errors
        except HTTPException:
            raise
        except Exception as exc:
            errors.append(f"{host_label}: {type(exc).__name__}({str(exc)[:80]})")
            if custom_mode:
                raise HTTPException(status_code=502, detail=f"自定义 RPC 校验失败 ({host_label}): {exc}") from exc
    raise HTTPException(
        status_code=502,
        detail="所有 EVM RPC 节点不可达或链 ID 不匹配: " + "; ".join(errors or ["无可用节点"]),
    )


def _batch_rpc_get_receipts(
    client: httpx.Client,
    rpc_url: str,
    tx_hashes: list[str],
) -> tuple[dict[str, dict[str, Any] | None], dict[str, str]]:
    """按 JSON-RPC id 与 transactionHash 严格配对查询回执，Batch 失败自动降级单条查询。"""
    receipts: dict[str, dict[str, Any] | None] = {}
    errors: dict[str, str] = {}

    for start in range(0, len(tx_hashes), RPC_BATCH_SIZE):
        chunk = tx_hashes[start : start + RPC_BATCH_SIZE]
        req_payload = [
            {
                "jsonrpc": "2.0",
                "id": start + offset + 1,
                "method": "eth_getTransactionReceipt",
                "params": [txh],
            }
            for offset, txh in enumerate(chunk)
        ]
        id_to_tx = {start + offset + 1: txh for offset, txh in enumerate(chunk)}
        batch_ok = False
        try:
            res = _rpc_post_json(client, rpc_url, req_payload)
            if isinstance(res, list):
                for item in res:
                    if not isinstance(item, dict):
                        continue
                    rid = item.get("id")
                    txh = id_to_tx.get(rid)
                    if not txh:
                        continue
                    if item.get("error"):
                        errors[txh] = str((item.get("error") or {}).get("message") or "RPC error")
                        continue
                    rcp = item.get("result")
                    if rcp is None:
                        receipts[txh] = None
                    elif isinstance(rcp, dict):
                        got_hash = str(rcp.get("transactionHash") or "").lower()
                        if got_hash and got_hash != txh:
                            errors[txh] = f"回执哈希不匹配: {got_hash[:16]}"
                        else:
                            receipts[txh] = rcp
                if all((txh in receipts or txh in errors) for txh in chunk):
                    batch_ok = True
        except Exception:
            batch_ok = False

        if not batch_ok:
            for offset, txh in enumerate(chunk):
                if txh in receipts or txh in errors:
                    continue
                try:
                    item = _rpc_post_json(
                        client,
                        rpc_url,
                        {
                            "jsonrpc": "2.0",
                            "id": start + offset + 1,
                            "method": "eth_getTransactionReceipt",
                            "params": [txh],
                        },
                    )
                    if not isinstance(item, dict):
                        errors[txh] = "回执响应格式错误"
                    elif item.get("error"):
                        errors[txh] = str((item.get("error") or {}).get("message") or "RPC error")
                    else:
                        rcp = item.get("result")
                        if rcp is None:
                            receipts[txh] = None
                        elif isinstance(rcp, dict):
                            got_hash = str(rcp.get("transactionHash") or "").lower()
                            if got_hash and got_hash != txh:
                                errors[txh] = f"回执哈希不匹配: {got_hash[:16]}"
                            else:
                                receipts[txh] = rcp
                except Exception as exc:
                    errors[txh] = f"{type(exc).__name__}: {str(exc)[:80]}"
    return receipts, errors


def sync_project_gas_from_rpc(
    *,
    project_id: int,
    mode: str,
    network: str | None = None,
    tx_hashes_text: str = "",
    custom_rpc_url: str = "",
    max_txs: int = 50,
    cursor: int = 0,
    include_invites: bool = False,
    include_suppressed: bool = False,
) -> dict[str, Any]:
    if max_txs < 1 or max_txs > 100:
        raise HTTPException(status_code=400, detail="max_txs 必须在 1 到 100 之间")
    if cursor < 0:
        raise HTTPException(status_code=400, detail="cursor 不能为负数")

    # 1. 短读事务校验项目 & 网络
    with database.get_conn() as conn:
        proj = conn.execute("SELECT * FROM billing_projects WHERE id = ?", (project_id,)).fetchone()
        if proj is None:
            raise HTTPException(status_code=404, detail="计费项目不存在")
        net_norm = (network or str(proj["network"]) or "").strip().upper()

    if net_norm not in CHAIN_REGISTRY:
        raise HTTPException(
            status_code=400,
            detail=f"网络 {net_norm or '(空)'} 暂不支持 EVM 链上 Gas 自动同步（支持: {', '.join(CHAIN_REGISTRY.keys())}）",
        )
    chain_cfg = CHAIN_REGISTRY[net_norm]
    chain_id = int(chain_cfg["chain_id"])
    gas_symbol = str(chain_cfg["gas_symbol"])
    is_testnet = bool(chain_cfg["is_testnet"])
    fee_model = str(chain_cfg["fee_model"])

    # 校验自定义 RPC（若有）
    rpc_candidates: list[tuple[str, str]] = []
    custom_mode = bool(custom_rpc_url and custom_rpc_url.strip())
    if custom_mode:
        try:
            url_ok, redacted = validate_and_redact_rpc_url(custom_rpc_url)
            rpc_candidates.append((url_ok, redacted))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        for u in chain_cfg["rpcs"]:
            h = urlparse(u).hostname or u
            rpc_candidates.append((u, f"https://{h}"))

    # 2. 提取候选 TxHash
    scanned_files: list[str] = []
    parse_errors: list[str] = []
    if mode == "scan":
        if str(proj["source_kind"]) != "af":
            raise HTTPException(status_code=400, detail="仅 Auto-Factory 本地项目支持自动扫描 data/，外部项目请选手动粘贴 TxHash")
        try:
            scan_res = scan_project_tx_hashes(str(proj["source_key"]), include_invites=include_invites)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        candidates = scan_res["candidates"]
        scanned_files = scan_res["scanned_files"]
        if not candidates and not scan_res.get("has_tx_column"):
            parse_errors.append("该项目 data/ 表中暂未记录 TxHash 列，请改用「手动粘贴 TxHash」或在项目端补写交易哈希列")
    elif mode == "paste":
        try:
            candidates, parse_errors = parse_pasted_tx_hashes(tx_hashes_text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        raise HTTPException(status_code=400, detail=f"不支持的同步模式: {mode}")

    # 3. 本地预去重与抑制剔除（全部命中时 0 次 RPC 直接返回）
    with database.get_conn() as conn:
        existing_rows = conn.execute(
            """
            SELECT tx_id FROM billing_entries
            WHERE kind = 'gas' AND reverses_id IS NULL AND is_reversed = 0
              AND network_id = ? AND tx_id != ''
            """,
            (net_norm,),
        ).fetchall()
        existing_set = {str(r["tx_id"]).lower() for r in existing_rows}

        supp_rows = conn.execute(
            "SELECT tx_id FROM billing_tx_suppressions WHERE network_id = ?",
            (net_norm,),
        ).fetchall()
        suppressed_set = {str(r["tx_id"]).lower() for r in supp_rows}

    already_synced = 0
    suppressed_cnt = 0
    pending: list[dict[str, str]] = []
    for item in candidates:
        txh = item["tx_hash"]
        if txh in existing_set:
            already_synced += 1
            continue
        if not include_suppressed and txh in suppressed_set:
            suppressed_cnt += 1
            continue
        pending.append(item)

    batch_slice = pending[cursor : cursor + max_txs]
    remaining = max(0, len(pending) - (cursor + len(batch_slice)))
    next_cursor = (cursor + len(batch_slice)) if remaining > 0 else None

    if not batch_slice:
        return {
            "project_id": project_id,
            "network": net_norm,
            "chain_id": chain_id,
            "rpc_host": "",
            "scanned_files": scanned_files,
            "total_candidates": len(candidates),
            "already_synced": already_synced,
            "suppressed": suppressed_cnt,
            "synced": 0,
            "not_found": 0,
            "reverted_count": 0,
            "total_fee_native": "0",
            "gas_symbol": gas_symbol,
            "total_fee_usd": "0.00000000",
            "remaining": remaining,
            "next_cursor": next_cursor,
            "has_more": remaining > 0,
            "errors": parse_errors,
        }

    # 4. 占用内存并发锁（不持有数据库锁进行网络请求）
    claimed: list[dict[str, str]] = []
    in_flight_skipped = 0
    with _IN_FLIGHT_LOCK:
        for item in batch_slice:
            ck = (net_norm, item["tx_hash"])
            if ck in _IN_FLIGHT_KEYS:
                in_flight_skipped += 1
            else:
                _IN_FLIGHT_KEYS.add(ck)
                claimed.append(item)
    if in_flight_skipped:
        parse_errors.append(f"{in_flight_skipped} 笔交易正在被另一个同步请求处理，已跳过")

    if not claimed:
        return {
            "project_id": project_id,
            "network": net_norm,
            "chain_id": chain_id,
            "rpc_host": "",
            "scanned_files": scanned_files,
            "total_candidates": len(candidates),
            "already_synced": already_synced,
            "suppressed": suppressed_cnt,
            "synced": 0,
            "not_found": 0,
            "reverted_count": 0,
            "total_fee_native": "0",
            "gas_symbol": gas_symbol,
            "total_fee_usd": "0.00000000",
            "remaining": remaining,
            "next_cursor": next_cursor,
            "has_more": remaining > 0,
            "errors": parse_errors,
        }

    # 5. 执行只读链上 RPC 查询（不持 DB 锁）
    not_found = 0
    reverted_count = 0
    synced = 0
    total_fee_wei = 0
    total_fee_usd = billing.ZERO
    rpc_host = ""
    ready_records: list[dict[str, Any]] = []

    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=12.0) as client:
            rpc_url, rpc_host, probe_warns = _probe_working_rpc(
                client,
                rpc_candidates=rpc_candidates,
                expected_chain_id=chain_id,
                custom_mode=custom_mode,
            )
            receipt_map, rec_errs = _batch_rpc_get_receipts(
                client, rpc_url, [item["tx_hash"] for item in claimed]
            )
            for txh, emsg in rec_errs.items():
                parse_errors.append(f"{txh[:12]}...: {emsg}")

            block_cache: dict[tuple[int, str], str] = {}
            for item in claimed:
                txh = item["tx_hash"]
                if txh not in receipt_map:
                    continue
                rcp = receipt_map[txh]
                if rcp is None:
                    not_found += 1
                    continue

                try:
                    gas_used = _parse_hex_int(rcp.get("gasUsed"), field_name="gasUsed")
                    block_num_hex = str(rcp.get("blockNumber") or "").strip()
                    block_hash = str(rcp.get("blockHash") or "").strip().lower()
                    if not block_num_hex or not block_hash:
                        raise ValueError("回执缺少区块信息")

                    eff_raw = rcp.get("effectiveGasPrice")
                    if eff_raw is None:
                        tx_res = _rpc_post_json(
                            client,
                            rpc_url,
                            {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionByHash", "params": [txh]},
                        )
                        tx_obj = tx_res.get("result") if isinstance(tx_res, dict) else None
                        if not isinstance(tx_obj, dict) or tx_obj.get("gasPrice") is None:
                            raise ValueError("回执与交易均缺少 gasPrice")
                        eff_price = _parse_hex_int(tx_obj["gasPrice"], field_name="gasPrice")
                    else:
                        eff_price = _parse_hex_int(eff_raw, field_name="effectiveGasPrice")

                    exec_wei = gas_used * eff_price
                    blob_wei = 0
                    if rcp.get("blobGasUsed") is not None and rcp.get("blobGasPrice") is not None:
                        blob_wei = _parse_hex_int(rcp["blobGasUsed"], field_name="blobGasUsed") * _parse_hex_int(
                            rcp["blobGasPrice"], field_name="blobGasPrice"
                        )

                    l1_wei = 0
                    note_tags: list[str] = []
                    tx_type = _parse_hex_int(rcp.get("type") or "0x0", field_name="type")
                    if fee_model == "op_stack" and tx_type != 0x7E:
                        if rcp.get("l1Fee") is not None:
                            l1_wei += _parse_hex_int(rcp["l1Fee"], field_name="l1Fee")
                        else:
                            note_tags.append("[L1Fee缺失]")
                        if rcp.get("operatorFee") is not None:
                            l1_wei += _parse_hex_int(rcp["operatorFee"], field_name="operatorFee")

                    fee_wei = exec_wei + blob_wei + l1_wei
                    exec_status = "reverted" if str(rcp.get("status") or "0x1").lower() == "0x0" else "success"
                    if exec_status == "reverted":
                        note_tags.append("[Reverted]")
                        reverted_count += 1

                    # 获取区块时间戳并核对 blockHash
                    bkey = (chain_id, block_hash)
                    if bkey not in block_cache:
                        blk_res = _rpc_post_json(
                            client,
                            rpc_url,
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "eth_getBlockByNumber",
                                "params": [block_num_hex, False],
                            },
                        )
                        blk_obj = blk_res.get("result") if isinstance(blk_res, dict) else None
                        if not isinstance(blk_obj, dict) or blk_obj.get("timestamp") is None:
                            raise ValueError("无法读取区块时间戳")
                        got_bhash = str(blk_obj.get("hash") or "").lower()
                        if got_bhash and got_bhash != block_hash:
                            raise ValueError("区块发生重组或哈希校验不一致")
                        ts = _parse_hex_int(blk_obj["timestamp"], field_name="timestamp")
                        block_cache[bkey] = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                    occ_utc = block_cache[bkey]
                    from_addr = str(rcp.get("from") or "").strip().lower()
                    src_label = f"{item['column']} ({item['file_rel']})" if item["file_rel"] else item["column"]
                    ready_records.append(
                        {
                            "tx_hash": txh,
                            "fee_wei": fee_wei,
                            "amount_native": Decimal(fee_wei) / WEI_PER_ETHER,
                            "occurred_at_utc": occ_utc,
                            "block_hash": block_hash,
                            "from_address": from_addr,
                            "exec_status": exec_status,
                            "note_tags": note_tags,
                            "src_label": src_label,
                        }
                    )
                except Exception as exc:
                    parse_errors.append(f"{txh[:12]}...: {exc}")

        # 6. 短写事务统一入账（同 `(network_id, tx_id)` 遇竞态冲突记为 already_synced）
        if ready_records:
            now_utc = billing._utc_iso()
            with database.get_conn() as conn:
                for rec in ready_records:
                    occ_utc = rec["occurred_at_utc"]
                    amt_native: Decimal = rec["amount_native"]
                    tags = list(rec["note_tags"])
                    price_qid: int | None = None
                    fx_qid: int | None = None

                    if is_testnet:
                        status = "testnet"
                    else:
                        status = "confirmed"
                    amt_usd = billing.ZERO
                    amt_cny = billing.ZERO

                    note_parts = [f"RPC同步 · {rec['src_label']}", *tags]
                    note_txt = " ".join(p for p in note_parts if p)[:500]
                    op_id = (
                        f"rpc_{chain_id}_{rec['tx_hash']}_{uuid.uuid4().hex[:8]}"
                        if include_suppressed
                        else f"rpc_{chain_id}_{rec['tx_hash']}"
                    )
                    try:
                        conn.execute(
                            """
                            INSERT INTO billing_entries (
                                project_id, kind, category, occurred_at_utc, recorded_at,
                                asset_key, amount_raw, decimals, price_quote_id, fx_quote_id,
                                amount_usd, amount_cny, source, status, network_id, tx_id,
                                operation_id, reverses_id, is_reversed,
                                fee_wei, block_hash, from_address, exec_status, note
                            )
                            VALUES (?, 'gas', 'gas', ?, ?, ?, ?, 18, ?, ?, ?, ?, 'rpc_sync', ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?)
                            """,
                            (
                                project_id,
                                occ_utc,
                                now_utc,
                                gas_symbol,
                                billing._fmt_raw(amt_native),
                                price_qid,
                                fx_qid,
                                billing._fmt_q8(amt_usd),
                                billing._fmt_q8(amt_cny),
                                status,
                                net_norm,
                                rec["tx_hash"],
                                op_id,
                                str(rec["fee_wei"]),
                                rec["block_hash"],
                                rec["from_address"],
                                rec["exec_status"],
                                note_txt,
                            ),
                        )
                        synced += 1
                        total_fee_wei += int(rec["fee_wei"])
                        total_fee_usd += amt_usd
                    except sqlite3.IntegrityError:
                        already_synced += 1
                conn.commit()
    finally:
        with _IN_FLIGHT_LOCK:
            for item in claimed:
                _IN_FLIGHT_KEYS.discard((net_norm, item["tx_hash"]))

    computed_next_cursor = (cursor + max(0, len(batch_slice) - synced)) if remaining > 0 else None
    return {
        "project_id": project_id,
        "network": net_norm,
        "chain_id": chain_id,
        "rpc_host": rpc_host,
        "scanned_files": scanned_files,
        "total_candidates": len(candidates),
        "already_synced": already_synced,
        "suppressed": suppressed_cnt,
        "synced": synced,
        "not_found": not_found,
        "reverted_count": reverted_count,
        "total_fee_native": billing._fmt_raw(Decimal(total_fee_wei) / WEI_PER_ETHER),
        "gas_symbol": gas_symbol,
        "total_fee_usd": billing._fmt_q8(total_fee_usd),
        "remaining": remaining,
        "next_cursor": computed_next_cursor,
        "has_more": remaining > 0,
        "errors": parse_errors[:20],
    }


_AUTO_SYNC_RUN_LOCK = threading.Lock()
_AUTO_SYNC_STATE_LOCK = threading.Lock()
_LAST_AUTO_GAS_SYNC: dict[str, dict[str, Any]] = {}
_AUTO_SYNC_SETTINGS_KEY = "_billing_last_auto_gas_sync"


def _db_cache_key() -> str:
    try:
        return str(database.config.DB_PATH)
    except Exception:
        return "default"


def _save_last_auto_gas_sync(summary: dict[str, Any]) -> None:
    snap = dict(summary)
    db_key = _db_cache_key()
    with _AUTO_SYNC_STATE_LOCK:
        _LAST_AUTO_GAS_SYNC[db_key] = snap
    try:
        with database.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (_AUTO_SYNC_SETTINGS_KEY, json.dumps(snap, ensure_ascii=False)),
            )
            conn.commit()
    except Exception:
        pass


def get_last_auto_gas_sync() -> dict[str, Any] | None:
    db_key = _db_cache_key()
    with _AUTO_SYNC_STATE_LOCK:
        cached = _LAST_AUTO_GAS_SYNC.get(db_key)
        if cached is not None:
            return dict(cached)
    try:
        with database.get_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (_AUTO_SYNC_SETTINGS_KEY,),
            ).fetchone()
        if not row or not row["value"]:
            return None
        parsed = json.loads(row["value"])
        if isinstance(parsed, dict):
            with _AUTO_SYNC_STATE_LOCK:
                _LAST_AUTO_GAS_SYNC[db_key] = dict(parsed)
            return parsed
    except Exception:
        return None
    return None


def sync_all_mainnet_projects_gas(
    *,
    max_batches_per_project: int = 3,
    max_txs_per_batch: int = 100,
    trigger: str = "auto",
) -> dict[str, Any]:
    """扫描所有活跃的本地真Gas项目（gas_type == 'mainnet' 且含 TxHash 列）并自动增量入账。"""
    if not _AUTO_SYNC_RUN_LOCK.acquire(blocking=False):
        return {
            "trigger": trigger,
            "skipped_busy": True,
            "ran_at_utc": billing._utc_iso(),
            "projects_checked": 0,
            "total_synced": 0,
            "total_already_synced": 0,
            "total_not_found": 0,
            "total_errors": 0,
            "per_project": [],
        }

    try:
        with database.get_conn() as conn:
            billing.sync_af_billing_projects(conn)
            rows = conn.execute(
                """
                SELECT id, source_kind, source_key, display_name, network, gas_symbol
                FROM billing_projects
                WHERE archived_at IS NULL
                ORDER BY id ASC
                """
            ).fetchall()

        eligible: list[dict[str, Any]] = []
        for r in rows:
            if str(r["source_kind"]) != "af":
                continue
            src_key = str(r["source_key"] or "").strip()
            if not src_key:
                continue
            net = str(r["network"] or "").strip().upper()
            if billing.classify_network_gas_type(net) != "mainnet":
                continue
            if net not in CHAIN_REGISTRY:
                continue
            _det_net, _det_sym, has_tx_table = billing._detect_af_project_profile(src_key)
            if not has_tx_table:
                continue
            eligible.append(
                {
                    "id": int(r["id"]),
                    "source_key": src_key,
                    "display_name": str(r["display_name"]),
                    "network": net,
                    "gas_symbol": str(r["gas_symbol"]),
                }
            )

        per_project: list[dict[str, Any]] = []
        total_synced = 0
        total_already_synced = 0
        total_not_found = 0
        total_errors = 0
        batch_limit = max(1, int(max_batches_per_project))
        tx_limit = max(1, min(100, int(max_txs_per_batch)))

        for proj in eligible:
            p_synced = 0
            p_already = 0
            p_not_found = 0
            p_reverted = 0
            p_remaining = 0
            p_errors: list[str] = []
            cursor = 0

            for _ in range(batch_limit):
                try:
                    res = sync_project_gas_from_rpc(
                        project_id=proj["id"],
                        mode="scan",
                        network=proj["network"],
                        max_txs=tx_limit,
                        cursor=cursor,
                        include_invites=False,
                        include_suppressed=False,
                    )
                except HTTPException as exc:
                    p_errors.append(str(exc.detail))
                    break
                except Exception as exc:
                    p_errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
                    break

                b_synced = int(res.get("synced") or 0)
                b_already = int(res.get("already_synced") or 0)
                p_synced += b_synced
                p_already = max(p_already, b_already)
                p_not_found += int(res.get("not_found") or 0)
                p_reverted += int(res.get("reverted_count") or 0)
                p_remaining = int(res.get("remaining") or 0)
                if res.get("errors"):
                    p_errors.extend(str(e) for e in res["errors"][:5])

                next_cur = res.get("next_cursor")
                if not res.get("has_more") or next_cur is None:
                    break
                next_cur_int = int(next_cur)
                if b_synced <= 0 and next_cur_int <= cursor:
                    break
                cursor = next_cur_int

            total_synced += p_synced
            total_already_synced += p_already
            total_not_found += p_not_found
            total_errors += len(p_errors)
            per_project.append(
                {
                    "project_id": proj["id"],
                    "display_name": proj["display_name"],
                    "network": proj["network"],
                    "synced": p_synced,
                    "already_synced": p_already,
                    "not_found": p_not_found,
                    "reverted_count": p_reverted,
                    "remaining": p_remaining,
                    "errors": p_errors[:5],
                }
            )

        summary = {
            "trigger": trigger,
            "skipped_busy": False,
            "ran_at_utc": billing._utc_iso(),
            "projects_checked": len(eligible),
            "total_synced": total_synced,
            "total_already_synced": total_already_synced,
            "total_not_found": total_not_found,
            "total_errors": total_errors,
            "per_project": per_project,
        }
        _save_last_auto_gas_sync(summary)
        return summary
    finally:
        _AUTO_SYNC_RUN_LOCK.release()
