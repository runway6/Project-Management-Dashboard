# -*- coding: utf-8 -*-
"""
项目登录与任务类型标签词典、归一化与安全只读自动探测 (project_tags.py)
====================================================================
安全红线：
- 自动探测仅读取 README.md、依赖清单、.autofactory_actions.json、业务源码 (app/、入口文件)
  以及 config/ 下的**文件名列表**，严禁读取 config/ 下任何真实凭证文件的内容。
- 自动跳过 lib/、core/、utils/ 固定底座目录及 test/、_dev/，避免模板通用代码引发误报。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

# 内置标签预设（前后端共享单一事实源，按 钱包/链 -> 邮箱/谷歌 -> 社交 稳定排序）
TAG_PRESETS: tuple[dict[str, str], ...] = (
    {"value": "EVM", "label": "EVM", "category": "chain", "hint": "EVM 钱包登录（ETH / BSC / Base 等）"},
    {"value": "SOL", "label": "SOL", "category": "chain", "hint": "Solana 钱包登录"},
    {"value": "Sui", "label": "Sui", "category": "chain", "hint": "Sui 钱包 / zkLogin"},
    {"value": "BTC", "label": "BTC", "category": "chain", "hint": "Bitcoin 钱包登录"},
    {"value": "Substrate", "label": "Substrate", "category": "chain", "hint": "Substrate / Polkadot 钱包"},
    {"value": "Gmail", "label": "Gmail", "category": "mail", "hint": "Google / Gmail 注册登录"},
    {"value": "Outlook", "label": "Outlook", "category": "mail", "hint": "Outlook / 普通邮箱注册登录"},
    {"value": "邮箱", "label": "邮箱", "category": "mail", "hint": "通用邮箱 / IMAP 接码登录"},
    {"value": "X", "label": "X", "category": "social", "hint": "需绑定或执行推特 (X) 任务"},
    {"value": "TG", "label": "TG", "category": "social", "hint": "需绑定或执行 Telegram 任务"},
    {"value": "DC", "label": "DC", "category": "social", "hint": "需绑定或执行 Discord 任务"},
    {"value": "GitHub", "label": "GitHub", "category": "social", "hint": "需绑定或使用 GitHub"},
)

_PRESET_ORDER: dict[str, int] = {item["value"]: idx for idx, item in enumerate(TAG_PRESETS)}
_PRESET_CATEGORY: dict[str, str] = {item["value"]: item["category"] for item in TAG_PRESETS}

_TAG_ALIASES: dict[str, str] = {
    "evm": "EVM",
    "sol": "SOL",
    "solana": "SOL",
    "sui": "Sui",
    "btc": "BTC",
    "bitcoin": "BTC",
    "substrate": "Substrate",
    "polkadot": "Substrate",
    "gmail": "Gmail",
    "google": "Gmail",
    "谷歌": "Gmail",
    "outlook": "Outlook",
    "hotmail": "Outlook",
    "微软邮箱": "Outlook",
    "mail": "邮箱",
    "email": "邮箱",
    "邮箱": "邮箱",
    "x": "X",
    "twitter": "X",
    "推特": "X",
    "tg": "TG",
    "telegram": "TG",
    "dc": "DC",
    "discord": "DC",
    "github": "GitHub",
}

MAX_TAG_LENGTH = 24
MAX_TAGS_PER_TASK = 15

# 匹配 README 中的否定子句，在关键词扫描前剔除，防止“不需要 X / 零邮箱”误报
_NEGATION_CLAUSE_RE = re.compile(
    r"(?:❌|不需要|无需|不需|不用|零|免|未启用|默认关闭)[^，。；;\n|]{0,36}",
    re.I,
)
_OPTIONAL_OFF_LINE_RE = re.compile(r"可选.{0,12}(?:默认关闭|不启用)", re.I)
_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.S)


def normalize_tag(raw: Any) -> str:
    """规范化单个标签字符串；已知预设与别名自动统一为标准名称。"""
    text = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    if not text:
        return ""
    return _TAG_ALIASES.get(text.lower(), text)


def normalize_tags(raw_tags: Any) -> list[str]:
    """将标签列表或逗号分隔字符串归一化为去重保序的非空标签数组。"""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        items: Iterable[Any] = re.split(r"[,，;/|]+", raw_tags)
    elif isinstance(raw_tags, (list, tuple, set)):
        items = raw_tags
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = normalize_tag(item)
        if not norm:
            continue
        key = norm.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def get_tag_category(tag: str) -> str:
    """返回标签分类（chain / mail / social / custom），供前端按类别着色。"""
    norm = normalize_tag(tag)
    return _PRESET_CATEGORY.get(norm, "custom")


def get_tag_presets() -> list[dict[str, str]]:
    """返回内置预设标签列表的浅拷贝，供 /api/config 下发前端。"""
    return [dict(item) for item in TAG_PRESETS]


def _is_example_or_backup_name(name: str) -> bool:
    low = name.lower()
    return (
        ".example." in low
        or ".示例." in low
        or low.endswith(".example")
        or ".bak" in low
        or low.startswith(".")
    )


def _strip_readme_noise(text: str) -> str:
    """移除 README 中的目录树代码块与否定子句，仅保留正向业务描述。"""
    cleaned = _FENCED_BLOCK_RE.sub(" ", text)
    kept_lines: list[str] = []
    for line in cleaned.splitlines():
        if re.match(r"^\s*[├└│┌┐┘─]+", line):
            continue
        if _OPTIONAL_OFF_LINE_RE.search(line):
            continue
        kept_lines.append(_NEGATION_CLAUSE_RE.sub(" ", line))
    return "\n".join(kept_lines)


def _collect_safe_project_signals(project_dir: Path) -> dict[str, Any]:
    """
    安全收集项目非敏感信号：
    - cfg_real_names: config/ 下非示例/非备份的真实文件名集合（绝不读文件内容）
    - readme_pos: README.md 前 140 行清洗后的正向文本
    - actions_text: .autofactory_actions.json 文本
    - deps_text: package.json + requirements.txt 文本
    - app_code: 入口文件与 app/ 下业务源码片段（严格跳过 lib/core/utils/test/_dev）
    """
    cfg_real_names: set[str] = set()
    cfg_dir = project_dir / "config"
    if cfg_dir.is_dir():
        try:
            for item in cfg_dir.iterdir():
                if item.is_file() and not _is_example_or_backup_name(item.name):
                    cfg_real_names.add(item.name.lower())
        except OSError:
            pass

    readme_pos = ""
    readme_path = project_dir / "README.md"
    if readme_path.is_file():
        try:
            raw_lines = readme_path.read_text(encoding="utf-8", errors="replace").splitlines()[:140]
            readme_pos = _strip_readme_noise("\n".join(raw_lines))
        except OSError:
            pass

    actions_text = ""
    actions_path = project_dir / ".autofactory_actions.json"
    if actions_path.is_file():
        try:
            data = json.loads(actions_path.read_text(encoding="utf-8", errors="replace"))
            actions_text = json.dumps(data, ensure_ascii=False)
        except Exception:
            pass

    deps_parts: list[str] = []
    for dep_name in ("package.json", "requirements.txt"):
        dep_path = project_dir / dep_name
        if dep_path.is_file():
            try:
                deps_parts.append(dep_path.read_text(encoding="utf-8", errors="replace")[:8192])
            except OSError:
                pass
    deps_text = "\n".join(deps_parts)

    code_parts: list[str] = []
    for entry_name in ("main.py", "index.js"):
        ep = project_dir / entry_name
        if ep.is_file():
            try:
                code_parts.append(ep.read_text(encoding="utf-8", errors="replace")[:12288])
            except OSError:
                pass

    app_dir = project_dir / "app"
    if app_dir.is_dir():
        scanned = 0
        try:
            for src in sorted(app_dir.rglob("*")):
                if scanned >= 25:
                    break
                if not src.is_file() or src.suffix.lower() not in (".py", ".js", ".cjs", ".mjs"):
                    continue
                if any(part in ("__pycache__", "node_modules", "test", "tests", "_dev") for part in src.parts):
                    continue
                try:
                    code_parts.append(src.read_text(encoding="utf-8", errors="replace")[:12288])
                    scanned += 1
                except OSError:
                    pass
        except OSError:
            pass

    return {
        "cfg_real_names": cfg_real_names,
        "readme_pos": readme_pos,
        "actions_text": actions_text,
        "deps_text": deps_text,
        "app_code": "\n".join(code_parts),
    }


def _extract_login_context(readme_pos: str) -> str:
    """从清洗后的 README 中提取专门描述登录/注册方式的段落。"""
    matched = [
        line.strip()
        for line in readme_pos.splitlines()
        if re.search(r"怎么登录|拿什么登录|登录方式|登录与前置凭证|注册.*登录|邮箱(?:批量)?注册", line, re.I)
    ]
    return "\n".join(matched[:6])


def _detect_primary_registration_tag(tags: set[str], login_ctx: str, doc_and_code: str) -> str:
    """
    识别项目的主注册/登录方式，确保它始终排在标签第一位：
    - 若项目明确由 Google/Gmail 或 Outlook/邮箱注册登录，则将对应邮箱标签排首位；
    - 若项目明确由钱包（EVM / SOL / Substrate / Sui / BTC）直接签名注册登录，则将主钱包标签排首位。
    """
    if not tags:
        return ""

    # 1. 优先依据 README 中的“怎么登录 / 登录方式”行判断主注册入口
    if login_ctx:
        # 明确以钱包直接签名登录时，对应钱包排首位（如纯 EVM 钱包、Substrate 钱包、SOL 钱包）
        wallet_first_patterns = (
            ("Substrate", r"Substrate\s*钱包"),
            ("SOL", r"(?:Solana|SOL)\s*钱包"),
            ("BTC", r"(?:Bitcoin|BTC)\s*钱包"),
            ("EVM", r"(?:纯\s*)?EVM\s*(?:钱包|私钥)|BSC\s*网络.*SIWE|SIWE\s*钱包登录"),
        )
        mail_first_patterns = (
            ("Gmail", r"Google\s*OAuth|Gmail|谷歌登录|Google/X\s*登录|Google\s*登录"),
            ("Outlook", r"\bOutlook\b|\bHotmail\b|微软\s*OAuth"),
            ("邮箱", r"邮箱(?:批量)?注册|邮箱\s*OTP|Privy\s*OTP\s*登录"),
        )
        candidates: list[tuple[int, str]] = []
        for tag, pat in (*mail_first_patterns, *wallet_first_patterns):
            if tag not in tags:
                continue
            m = re.search(pat, login_ctx, re.I)
            if m:
                candidates.append((m.start(), tag))
        if candidates:
            candidates.sort(key=lambda pair: pair[0])
            return candidates[0][1]

    # 2. 若无显式登录行，检查是否属于邮箱/Google 账号注册体系（此类项目钱包多为后续绑定或嵌入式钱包）
    if "Gmail" in tags:
        return "Gmail"
    if "Outlook" in tags:
        return "Outlook"
    if "邮箱" in tags and re.search(r"邮箱(?:批量)?注册|邮箱\s*OTP|Privy\s*OTP", doc_and_code, re.I):
        return "邮箱"

    # 3. 默认按主链钱包优先（EVM / SOL / Substrate / Sui / BTC），再兜底邮箱与社交
    for tag in ("EVM", "SOL", "Substrate", "Sui", "BTC", "邮箱", "X", "TG", "DC", "GitHub"):
        if tag in tags:
            return tag
    return ""


def detect_project_tags(project_dir: Path) -> list[str]:
    """
    基于项目非敏感特征自动探测标签（链/钱包、邮箱/谷歌、社交任务）。
    返回按内置优先级排序的标签列表。
    """
    project_dir = Path(project_dir)
    if not project_dir.is_dir():
        return []

    sig = _collect_safe_project_signals(project_dir)
    cfg_names: set[str] = sig["cfg_real_names"]
    readme_pos: str = sig["readme_pos"]
    actions_text: str = sig["actions_text"]
    deps_text: str = sig["deps_text"]
    app_code: str = sig["app_code"]
    doc_and_code = f"{readme_pos}\n{actions_text}\n{app_code}"
    all_text = f"{doc_and_code}\n{deps_text}"

    tags: set[str] = set()

    # ---------- 1. 钱包 / 链类探测 ----------
    is_substrate = bool(
        re.search(
            r"substrate\s*钱包|substrateinterface|polkadot\.js|subwallet|ss58|sr25519|ed25519\s*种子",
            all_text,
            re.I,
        )
    )
    if is_substrate:
        tags.add("Substrate")

    is_sol = bool(
        re.search(
            r"@solana/web3\.js|\bsolders\b|solana\s*钱包|\bsol\s*钱包|solana_wallets|phantom\s*钱包|Keypair\.fromSecretKey",
            all_text,
            re.I,
        )
        or any("solana" in n or n in ("sol_wallets.txt", "sol.txt") for n in cfg_names)
    )
    if is_sol:
        tags.add("SOL")

    is_sui = bool(
        re.search(
            r"@mysten/sui|sui\s*zklogin|sui\s*钱包|绑\s*sui|sui\s*rpc|sui_address|zklogin",
            doc_and_code,
            re.I,
        )
        or any("sui" in n for n in cfg_names)
    )
    if is_sui:
        tags.add("Sui")

    is_btc = bool(
        re.search(
            r"bitcoinjs-lib|\bunisat\b|btc\s*钱包|bitcoin\s*钱包|taproot\s*签名",
            all_text,
            re.I,
        )
        or any(n in ("btc_wallets.txt", "btc.txt") for n in cfg_names)
    )
    if is_btc:
        tags.add("BTC")

    has_wallet_file = any(
        n in ("wallets.txt", "wallet.txt", "wallet.json", "wallets.json", "钱包私钥.txt", "evm_wallets.txt")
        for n in cfg_names
    )
    has_evm_signal = bool(
        re.search(
            r"\bSIWE\b|EIP-191|personal_sign|encode_defunct|\beth_account\b|\bethers\b|\bviem\b|"
            r"EVM\s*(?:钱包|私钥|签名|/TON)|BSC\s*主网|Base\s*链|Sepolia|Chain\s*ID\s*`?(?:1|56|8453|42161|11155111)",
            doc_and_code,
            re.I,
        )
        or re.search(
            r'"ethers"\s*:|"viem"\s*:|"web3"\s*:|(?:^|\n)\s*(?:web3|eth-account)\b',
            deps_text,
            re.I,
        )
    )
    # 明确有 EVM 信号，或者存在钱包文件且非纯 Substrate/SOL/Sui/BTC 钱包时标 EVM
    if has_evm_signal and not is_substrate:
        tags.add("EVM")
    elif has_wallet_file and not (is_substrate or is_sol or is_sui or is_btc):
        tags.add("EVM")

    # ---------- 2. 邮箱 / 谷歌登录探测 ----------
    is_gmail = bool(
        re.search(
            r"Google\s*OAuth|Gmail|Google\s*登录|谷歌登录|Google/X\s*登录|Google\s*账号|accounts\.google\.com",
            doc_and_code,
            re.I,
        )
        or any("gmail" in n for n in cfg_names)
    )
    if is_gmail:
        tags.add("Gmail")

    is_outlook = bool(
        re.search(
            r"\bOutlook\b|\bHotmail\b|微软\s*OAuth|graph\.microsoft\.com|login\.microsoftonline\.com",
            doc_and_code,
            re.I,
        )
        or any("outlook" in n or "hotmail" in n for n in cfg_names)
    )
    if is_outlook:
        tags.add("Outlook")

    has_generic_mail_file = any(n in ("emails.txt", "mail.json", "mails.txt") for n in cfg_names)
    has_generic_mail_code = bool(
        re.search(r"邮箱(?:批量)?注册|邮箱\s*OTP|接码邮箱|imaplib|mail_otp", doc_and_code, re.I)
    )
    if (has_generic_mail_file or has_generic_mail_code) and not is_outlook and not is_gmail:
        tags.add("邮箱")

    # ---------- 3. 社交任务 / 绑定探测 ----------
    has_x_file = any(
        n in ("x_cookies.txt", "twitter_handles.txt", "twitter.txt", "x_tokens.txt", "x_accounts.txt")
        for n in cfg_names
    )
    has_x_signal = bool(
        re.search(
            r"绑定\s*X|绑\s*X|bind_x|social_bind|x_required|X\s*社交任务|推特账号|推特绑定|"
            r"twitter_oauth|x\.com/i/oauth2|api\.twitter\.com/2|XOAuthHttpClient|X\s*或\s*Discord|"
            r"Google/X\s*登录|关注\s*X",
            doc_and_code,
            re.I,
        )
    )
    if has_x_file or has_x_signal:
        tags.add("X")

    has_tg_file = any(
        n in ("tg_session.json", "tg_source.json", "tg_sessions.txt", "telegram.json", "tg.txt")
        for n in cfg_names
    )
    has_tg_signal = bool(
        re.search(
            r"Telegram\s*消息|加入\s*Telegram|加\s*TG|绑定\s*TG|bind_tg|\btelethon\b|\bpyrogram\b|tg_session",
            doc_and_code,
            re.I,
        )
    )
    if has_tg_file or has_tg_signal:
        tags.add("TG")

    has_dc_file = any(
        n in ("discord.txt", "dc_tokens.txt", "discord_tokens.txt", "discord.json")
        for n in cfg_names
    )
    has_dc_signal = bool(
        re.search(
            r"绑定\s*(?:X\s*或\s*)?Discord|discord_oauth|discord\.com/api/v|DC\s*绑定|bind_dc|bind_discord",
            doc_and_code,
            re.I,
        )
    )
    if has_dc_file or has_dc_signal:
        tags.add("DC")

    has_gh_file = any("github" in n for n in cfg_names)
    has_gh_signal = bool(
        re.search(r"GitHub\s*登录|绑定\s*GitHub|github\.com/login/oauth|bind_github", doc_and_code, re.I)
    )
    if has_gh_file or has_gh_signal:
        tags.add("GitHub")

    login_ctx = _extract_login_context(readme_pos)
    primary = _detect_primary_registration_tag(tags, login_ctx, doc_and_code)
    return sorted(
        tags,
        key=lambda t: (0 if t == primary else 1, _PRESET_ORDER.get(t, 999), t),
    )
