from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from app import config, database


async def send_notification(
    title: str,
    body: str,
    level: str = "info",
    click_url: str | None = None,
) -> dict[str, Any]:
    """Send notification to all configured channels. Never raises on channel errors."""
    settings = database.get_settings()
    panel_url = (click_url or settings.get("panel_url") or "").strip()
    full_text = f"{title}\n\n{body}" + (f"\n\n管理面板：{panel_url}" if panel_url else "")

    results: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
        # 1. Bark (iPhone)
        bark_url = settings.get("bark_url", "").strip().rstrip("/")
        if bark_url:
            try:
                payload: dict[str, Any] = {
                    "title": title,
                    "body": body,
                    "group": "Mac自动化中控",
                }
                if panel_url:
                    payload["url"] = panel_url
                if level == "auth_expired":
                    payload["level"] = "timeSensitive"
                resp = await client.post(bark_url, json=payload)
                results["bark"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["bark"] = {"ok": False, "error": str(exc)}

        # 2. Feishu (飞书机器人)
        feishu = settings.get("feishu_webhook", "").strip()
        if feishu:
            try:
                resp = await client.post(
                    feishu,
                    json={"msg_type": "text", "content": {"text": full_text}},
                )
                results["feishu"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["feishu"] = {"ok": False, "error": str(exc)}

        # 3. WeCom (企业微信机器人)
        wecom = settings.get("wecom_webhook", "").strip()
        if wecom:
            try:
                resp = await client.post(
                    wecom,
                    json={"msgtype": "text", "text": {"content": full_text}},
                )
                results["wecom"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["wecom"] = {"ok": False, "error": str(exc)}

        # 4. DingTalk (钉钉机器人)
        dingtalk = settings.get("dingtalk_webhook", "").strip()
        if dingtalk:
            try:
                resp = await client.post(
                    dingtalk,
                    json={
                        "msgtype": "markdown",
                        "markdown": {"title": title, "text": f"### {title}\n\n{body}"},
                    },
                )
                results["dingtalk"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["dingtalk"] = {"ok": False, "error": str(exc)}

        # 5. Telegram
        tg_token = settings.get("telegram_bot_token", "").strip()
        tg_chat = settings.get("telegram_chat_id", "").strip()
        if tg_token and tg_chat:
            try:
                url = f"https://api.telegram.org/bot{quote(tg_token, safe=':')}/sendMessage"
                resp = await client.post(
                    url,
                    json={"chat_id": tg_chat, "text": full_text},
                )
                results["telegram"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["telegram"] = {"ok": False, "error": str(exc)}

        # 6. Custom Webhook
        custom = settings.get("custom_webhook", "").strip()
        if custom:
            try:
                resp = await client.post(
                    custom,
                    json={
                        "title": title,
                        "body": body,
                        "level": level,
                        "panel_url": panel_url,
                        "timestamp": config.local_now_iso(),
                    },
                )
                results["custom"] = {"ok": resp.is_success, "status": resp.status_code}
            except Exception as exc:
                results["custom"] = {"ok": False, "error": str(exc)}

    return results


def build_daily_report(target_date: str | None = None) -> tuple[str, str]:
    date_str = target_date or config.local_today_str()
    projects = database.list_projects(include_archived=False)
    stats = database.get_daily_stats(date_str)
    by_proj = stats["by_project"]

    auth_expired_names: list[str] = []
    failed_names: list[str] = []
    lines: list[str] = []

    for p in projects:
        if not p["enabled"]:
            continue
        p_stat = by_proj.get(p["id"])
        status = p["last_status"]
        if status == "auth_expired":
            auth_expired_names.append(p["name"])
            icon = "🔑"
        elif status == "failed":
            failed_names.append(p["name"])
            icon = "❌"
        elif status == "running":
            icon = "🟢"
        elif p_stat and p_stat["success_runs"] > 0:
            icon = "✅"
        else:
            icon = "⏳"

        run_info = (
            f"今日跑 {p_stat['total_runs']} 次（成功 {p_stat['success_runs']} / 失败 {p_stat['failed_runs']} / 过期 {p_stat['auth_expired_runs']}）"
            if p_stat
            else "今日未运行"
        )
        lines.append(f"{icon} {p['name']} [{p['category']}]：{run_info}")

    title = f"📊 Mac 自动化日报 ({date_str})"
    if auth_expired_names:
        title = f"🔑 Mac 自动化日报：有 {len(auth_expired_names)} 个项目登录过期"

    header = [
        f"活跃项目：{sum(1 for p in projects if p['enabled'])} 个 | 今日总运行：{stats['total_runs']} 次",
        f"✅ 成功：{stats['success_runs']} | ❌ 失败：{stats['failed_runs']} | 🔑 登录过期：{stats['auth_expired_runs']}",
    ]
    if auth_expired_names:
        header.append(f"⚠️ 需重新登录：{', '.join(auth_expired_names)}")
    if failed_names:
        header.append(f"⚠️ 最近报错：{', '.join(failed_names)}")

    body = "\n".join(header) + "\n\n" + ("\n".join(lines) if lines else "暂无启用中的项目。")
    return title, body


async def send_daily_report(target_date: str | None = None) -> dict[str, Any]:
    title, body = build_daily_report(target_date)
    level = "auth_expired" if "登录过期" in title else "info"
    return await send_notification(title, body, level=level)
