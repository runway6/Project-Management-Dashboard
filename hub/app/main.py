from __future__ import annotations

import asyncio
import hashlib
import hmac
import mimetypes
import platform
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import autofactory, billing, config, database, git_sync, notifier
from app.models import (
    AfResetTodayRequest,
    AfRunRequest,
    AfStopRequest,
    AfStructuredRun,
    AfTaskUpdate,
    AuthUpdateRequest,
    ProjectCreate,
    ProjectUpdate,
    SettingsUpdate,
)

# 修复 Windows 注册表可能将 .js 识别为 text/plain 导致浏览器拒绝加载 ES Modules 的问题
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
from app.runner import runner, sync_auth_file_if_configured
from app.scheduler import hub_scheduler

STATIC_DIR = Path(__file__).resolve().parent / "static"


_AUTH_EPOCH = 0
_SECRET_SETTINGS_KEYS = {
    "panel_password",
    "bark_url",
    "feishu_webhook",
    "wecom_webhook",
    "dingtalk_webhook",
    "telegram_bot_token",
    "custom_webhook",
}
_SECRET_MASK = "••••••••"


def _safe_str_digest(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


def _make_cookie_token(password: str, epoch: int = 0) -> str:
    msg = f"{epoch}:{password}".encode("utf-8")
    return hmac.new(b"mac-automation-hub-v1", msg, hashlib.sha256).hexdigest()


def _sanitize_settings_for_client(raw: dict[str, str]) -> dict[str, str]:
    out = dict(raw)
    for k in _SECRET_SETTINGS_KEYS:
        if out.get(k):
            out[k] = _SECRET_MASK
    return out


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    database.mark_stale_runs_cancelled()
    await hub_scheduler.start()
    try:
        yield
    finally:
        await hub_scheduler.shutdown()


app = FastAPI(
    title="Auto-Factory Hub",
    description="Auto-Factory 跨平台 24 小时自动化任务与登录态管理中控台（Mac / Windows 通用）",
    lifespan=lifespan,
)
app.include_router(billing.router)


@app.middleware("http")
async def optional_password_middleware(request: Request, call_next):
    path = request.url.path
    # 浏览器写请求严格同源校验（scheme + netloc，防 CSRF，不影响无 Origin 的 CLI/测试调用）
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and path.startswith("/api/"):
        origin = (request.headers.get("origin") or "").strip()
        referer = (request.headers.get("referer") or "").strip()
        if origin.lower() == "null":
            return JSONResponse(status_code=403, content={"detail": "禁止空源跨站写请求"})
        source_url = origin or referer
        if source_url:
            parsed = urlparse(source_url)
            src_scheme = (parsed.scheme or "").strip().lower()
            src_netloc = (parsed.netloc or "").strip().lower()
            req_host = (request.headers.get("host") or "").strip().lower()
            req_scheme = (
                (request.headers.get("x-forwarded-proto") or request.url.scheme or "")
                .split(",")[0]
                .strip()
                .lower()
            )
            if not src_scheme or not src_netloc:
                return JSONResponse(status_code=403, content={"detail": "禁止非法来源写请求"})
            if req_host and src_netloc != req_host:
                return JSONResponse(status_code=403, content={"detail": "禁止跨源写请求"})
            if req_scheme and src_scheme != req_scheme:
                return JSONResponse(status_code=403, content={"detail": "禁止跨协议写请求"})

    if (
        path in {"/", "/manifest.json", "/api/health", "/api/auth/status", "/api/auth/login"}
        or path.startswith("/static/")
    ):
        resp = await call_next(request)
        if path in {"/", "/manifest.json"} or path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    password = database.get_settings().get("panel_password", "").strip()
    if not password:
        resp = await call_next(request)
        if path.startswith("/api/billing/"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    expected = _make_cookie_token(password, _AUTH_EPOCH)
    cookie_val = request.cookies.get("hub_auth", "")
    header_val = request.headers.get("X-Hub-Password", "")
    if _safe_str_digest(cookie_val, expected) or _safe_str_digest(header_val, password):
        resp = await call_next(request)
        if path.startswith("/api/billing/"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    return JSONResponse(status_code=401, content={"detail": "需要面板访问密码", "auth_required": True})


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _validate_cron_if_needed(mode: str, cron_expr: str) -> None:
    if mode != "cron":
        return
    if not cron_expr or not cron_expr.strip():
        raise HTTPException(status_code=400, detail="定时任务模式必须填写 Cron 表达式")
    try:
        CronTrigger.from_crontab(cron_expr.strip())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Cron 表达式格式错误：{exc}") from exc


def _enrich_project(project: dict[str, Any], daily_by_proj: dict[int, Any] | None = None) -> dict[str, Any]:
    pid = project["id"]
    item = dict(project)
    item["is_running"] = runner.is_running(pid)
    item["next_run_at"] = hub_scheduler.get_next_run_iso(pid)
    item["resolved_workdir"] = str(config.resolve_project_path(project["workdir"]))
    item["workdir_exists"] = config.resolve_project_path(project["workdir"]).exists()

    qr_available = False
    if project.get("qr_image_path"):
        try:
            qr_file = config.resolve_safe_subpath(
                config.resolve_project_path(project["workdir"]), project["qr_image_path"]
            )
            qr_available = qr_file.exists() and qr_file.is_file()
        except ValueError:
            qr_available = False
    item["qr_available"] = qr_available

    if daily_by_proj is not None:
        item["today_stats"] = daily_by_proj.get(
            pid,
            {
                "total_runs": 0,
                "success_runs": 0,
                "failed_runs": 0,
                "auth_expired_runs": 0,
                "running_runs": 0,
                "latest_started_at": None,
            },
        )
    return item


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def index_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.json", include_in_schema=False)
async def pwa_manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "time": config.local_now_iso(),
        "date": config.local_today_str(),
        "host": platform.node(),
        "arch": platform.machine(),
        "projects_dir": str(config.PROJECTS_DIR),
    }


@app.get("/api/auth/status")
async def auth_status(request: Request):
    password = database.get_settings().get("panel_password", "").strip()
    if not password:
        return {"password_enabled": False, "authenticated": True}
    expected = _make_cookie_token(password, _AUTH_EPOCH)
    cookie_val = request.cookies.get("hub_auth", "")
    return {
        "password_enabled": True,
        "authenticated": _safe_str_digest(cookie_val, expected),
    }


@app.post("/api/auth/login")
async def auth_login(payload: dict[str, str], response: Response):
    password = database.get_settings().get("panel_password", "").strip()
    if not password:
        return {"ok": True}
    submitted = (payload.get("password") or "").strip()
    if not _safe_str_digest(submitted, password):
        raise HTTPException(status_code=401, detail="密码错误")
    response.set_cookie(
        key="hub_auth",
        value=_make_cookie_token(password, _AUTH_EPOCH),
        httponly=True,
        samesite="lax",
        max_age=86400 * 30,
    )
    return {"ok": True}


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    global _AUTH_EPOCH
    _AUTH_EPOCH += 1
    response.delete_cookie("hub_auth")
    return {"ok": True}


@app.get("/api/dashboard")
async def get_dashboard(
    date: str | None = Query(default=None, description="YYYY-MM-DD"),
    include_archived: bool = Query(default=False),
):
    target_date = (date or config.local_today_str()).strip()
    daily = database.get_daily_stats(target_date)
    projects = database.list_projects(include_archived=include_archived)
    enriched = [_enrich_project(p, daily["by_project"]) for p in projects]

    active_projects = [p for p in enriched if not p["archived"]]
    auth_expired_projects = [p for p in active_projects if p["last_status"] == "auth_expired"]
    failed_projects = [p for p in active_projects if p["last_status"] == "failed"]
    running_projects = [p for p in active_projects if p["is_running"]]

    runs = database.list_runs(run_date=target_date, limit=40)
    return {
        "date": target_date,
        "today": config.local_today_str(),
        "server_time": config.local_now_iso(),
        "projects_dir": str(config.PROJECTS_DIR),
        "summary": {
            "total_projects": len(active_projects),
            "enabled_projects": sum(1 for p in active_projects if p["enabled"]),
            "running_now": len(running_projects),
            "auth_expired_count": len(auth_expired_projects),
            "failed_count": len(failed_projects),
            "day_total_runs": daily["total_runs"],
            "day_success_runs": daily["success_runs"],
            "day_failed_runs": daily["failed_runs"],
            "day_auth_expired_runs": daily["auth_expired_runs"],
        },
        "auth_expired_projects": auth_expired_projects,
        "projects": enriched,
        "recent_runs": runs,
    }


@app.get("/api/projects")
async def list_projects_api(include_archived: bool = False):
    daily = database.get_daily_stats(config.local_today_str())
    projects = database.list_projects(include_archived=include_archived)
    return [_enrich_project(p, daily["by_project"]) for p in projects]


@app.post("/api/projects", status_code=201)
async def create_project_api(payload: ProjectCreate):
    _validate_cron_if_needed(payload.mode, payload.cron_expr)
    try:
        created = database.create_project(payload.model_dump())
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"项目名称已存在：{payload.name}") from exc

    full_proj = database.get_project(created["id"], include_secret_values=True)
    if full_proj:
        try:
            sync_auth_file_if_configured(full_proj)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    await hub_scheduler.reload_project(created["id"])
    return _enrich_project(database.get_project(created["id"]) or created)


@app.get("/api/projects/{project_id}")
async def get_project_api(project_id: int, reveal_secrets: bool = False):
    proj = database.get_project(project_id, include_secret_values=reveal_secrets)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    daily = database.get_daily_stats(config.local_today_str())
    return _enrich_project(proj, daily["by_project"])


@app.put("/api/projects/{project_id}")
async def update_project_api(project_id: int, payload: ProjectUpdate):
    existing = database.get_project(project_id)
    if not existing:
        raise HTTPException(status_code=404, detail="项目不存在")

    fields = payload.model_dump(exclude_none=True)
    new_mode = fields.get("mode", existing["mode"])
    new_cron = fields.get("cron_expr", existing["cron_expr"])
    _validate_cron_if_needed(new_mode, new_cron)

    try:
        updated = database.update_project(project_id, fields)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="项目名称重复") from exc

    await hub_scheduler.reload_project(project_id)
    assert updated is not None
    return _enrich_project(updated)


@app.delete("/api/projects/{project_id}")
async def delete_project_api(project_id: int):
    existing = database.get_project(project_id)
    if not existing:
        raise HTTPException(status_code=404, detail="项目不存在")
    await hub_scheduler.remove_project(project_id)
    database.delete_project(project_id)
    return {"ok": True, "message": f"已删除项目：{existing['name']}（本地代码目录保留未删）"}


@app.post("/api/projects/{project_id}/run")
async def run_project_api(project_id: int, wait: bool = False):
    proj = database.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")

    if proj["mode"] == "daemon":
        return await runner.start_daemon(project_id)

    if runner.is_running(project_id):
        return {"ok": False, "message": "该项目正在运行中"}

    if wait:
        return await runner.run_once(project_id, trigger_type="manual")

    asyncio.create_task(runner.run_once(project_id, trigger_type="manual"))
    return {"ok": True, "message": f"已触发运行：{proj['name']}"}


@app.post("/api/projects/{project_id}/stop")
async def stop_project_api(project_id: int):
    proj = database.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    stopped = await runner.stop_project(project_id)
    return {"ok": True, "stopped": stopped, "message": "已停止" if stopped else "当前未在运行"}


@app.post("/api/projects/{project_id}/sync")
async def sync_project_api(project_id: int):
    proj = database.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    return await git_sync.sync_project_git(project_id)


@app.post("/api/projects/sync-all")
async def sync_all_projects_api():
    results = await git_sync.sync_all_git_projects()
    return {"ok": True, "count": len(results), "results": results}


@app.put("/api/projects/{project_id}/auth")
async def update_project_auth_api(project_id: int, payload: AuthUpdateRequest):
    proj = database.get_project(project_id, include_secret_values=True)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")

    updates: dict[str, Any] = {"auth_updated_at": config.local_now_iso()}
    if payload.secrets is not None:
        cleaned = {str(k).strip(): str(v) for k, v in payload.secrets.items() if str(k).strip()}
        updates["secrets"] = cleaned
    if payload.auth_file_path is not None:
        updates["auth_file_path"] = payload.auth_file_path.strip()
    if payload.auth_file_content is not None:
        updates["auth_file_content"] = payload.auth_file_content

    if proj["last_status"] == "auth_expired":
        updates["last_status"] = "idle"
        updates["last_summary"] = "凭证已更新，等待验证运行"

    database.update_project(project_id, updates)
    refreshed = database.get_project(project_id, include_secret_values=True)
    assert refreshed is not None
    try:
        written = sync_auth_file_if_configured(refreshed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rerun_started = False
    if payload.rerun_after_save:
        if refreshed["mode"] == "daemon":
            await runner.stop_project(project_id)
            await runner.start_daemon(project_id)
            rerun_started = True
        elif not runner.is_running(project_id):
            asyncio.create_task(runner.run_once(project_id, trigger_type="recovery"))
            rerun_started = True

    return {
        "ok": True,
        "auth_file_written": str(written) if written else None,
        "rerun_started": rerun_started,
        "message": "凭证已保存" + ("并已立即触发验证重跑" if rerun_started else ""),
    }


@app.post("/api/projects/{project_id}/relogin")
async def trigger_relogin_api(project_id: int, wait: bool = False):
    proj = database.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    relogin_cmd = (proj.get("relogin_command") or "").strip()
    if not relogin_cmd:
        raise HTTPException(status_code=400, detail="该项目未配置重登命令（relogin_command）")
    if runner.is_running(project_id):
        raise HTTPException(status_code=409, detail="该项目正在运行其他任务，请先停止")

    if wait:
        return await runner.run_once(project_id, trigger_type="relogin", command_override=relogin_cmd)

    asyncio.create_task(
        runner.run_once(project_id, trigger_type="relogin", command_override=relogin_cmd)
    )
    return {"ok": True, "message": f"已启动重登流程：{proj['name']}"}


@app.get("/api/projects/{project_id}/qr")
async def get_project_qr_api(project_id: int):
    proj = database.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    rel_qr = (proj.get("qr_image_path") or "").strip()
    if not rel_qr:
        raise HTTPException(status_code=404, detail="未配置二维码图片路径")

    workdir = config.resolve_project_path(proj["workdir"])
    try:
        qr_file = config.resolve_safe_subpath(workdir, rel_qr)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not qr_file.exists() or not qr_file.is_file():
        raise HTTPException(status_code=404, detail="二维码图片尚未生成")

    media_type, _ = mimetypes.guess_type(str(qr_file))
    return FileResponse(
        qr_file,
        media_type=media_type or "image/png",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/runs")
async def list_runs_api(
    project_id: int | None = None,
    date: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
):
    return database.list_runs(project_id=project_id, run_date=date, limit=limit)


@app.get("/api/runs/{run_id}/log")
async def get_run_log_api(run_id: int):
    run = database.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    log_path = Path(run["log_path"]) if run.get("log_path") else None
    content = run.get("log_tail") or ""
    if log_path and log_path.exists():
        raw = log_path.read_text(encoding="utf-8", errors="replace")
        # Cap response at ~200 KB to stay snappy on mobile 5G
        if len(raw) > 200_000:
            content = "...(仅展示最后 200KB 日志)...\n" + raw[-200_000:]
        else:
            content = raw
    return {"run": run, "log": content}


@app.get("/api/settings")
async def get_settings_api():
    return _sanitize_settings_for_client(database.get_settings())


@app.put("/api/settings")
async def update_settings_api(payload: SettingsUpdate):
    updates = payload.model_dump(exclude_none=True)
    for k in list(updates.keys()):
        if k in _SECRET_SETTINGS_KEYS and updates[k] == _SECRET_MASK:
            updates.pop(k)
    updated = database.update_settings(updates)
    hub_scheduler.reload_system_jobs()
    return _sanitize_settings_for_client(updated)


@app.post("/api/notifications/test")
async def test_notification_api():
    res = await notifier.send_notification(
        title="✅ Auto-Factory 自动化中控测试推送",
        body=f"推送通道配置成功！当前服务器时间：{config.local_now_iso()}",
        level="info",
    )
    return {"ok": True, "channels": res}


@app.post("/api/notifications/daily-report")
async def trigger_daily_report_api(date: str | None = None):
    title, body = notifier.build_daily_report(date)
    channels = await notifier.send_notification(
        title=title,
        body=body,
        level="auth_expired" if "登录过期" in title else "info",
    )
    return {"ok": True, "title": title, "body": body, "channels": channels}


# ============================================================
# Auto-Factory 深度融合控制接口 (/api/af/*)
# ============================================================


@app.get("/api/af/overview")
async def af_overview_api(date: str | None = Query(default=None)):
    try:
        return await autofactory.get_overview(date=date)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取 Auto-Factory 状态失败：{exc}") from exc


@app.get("/api/af/logs/tail")
async def af_logs_tail_api(
    path: str = Query(..., min_length=1),
    lines: int = Query(default=150, ge=1, le=500),
    level: str = Query(default="all"),
    q: str = Query(default=""),
):
    try:
        return await autofactory.read_log_tail(path, lines=lines, level=level, query=q)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取日志失败：{exc}") from exc


@app.get("/api/af/tasks/{task_id}/cli")
async def af_task_cli_api(task_id: str):
    try:
        return await autofactory.get_task_cli(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/af/tasks/{task_id}/preview-args")
async def af_preview_args_api(task_id: str, payload: AfStructuredRun):
    try:
        return await autofactory.preview_task_args(task_id, payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/af/tasks/{task_id}/accounts")
async def af_task_accounts_api(task_id: str, date: str | None = Query(default=None)):
    try:
        return await autofactory.get_task_accounts(task_id, date=date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/af/proxy-pool")
async def af_proxy_pool_api():
    return await autofactory.get_proxy_pool_status()


@app.post("/api/af/proxy-pool/refresh", status_code=202)
async def af_proxy_pool_refresh_api():
    try:
        return await autofactory.trigger_proxy_pool_refresh()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/af/tasks/{task_id}/run", status_code=202)
async def af_run_task_api(task_id: str, payload: AfRunRequest | None = None):
    try:
        override = payload.override_args if payload else ""
        expected_date = payload.expected_utc_date if payload else None
        op_id = payload.client_op_id if payload else None
        structured = payload.structured.model_dump(exclude_none=True) if (payload and payload.structured) else None
        return await asyncio.to_thread(
            autofactory.run_task_now,
            task_id,
            override_args=override,
            expected_utc_date=expected_date,
            client_op_id=op_id,
            structured=structured,
        )
    except autofactory.AfReadOnlyConfigError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except autofactory.AfConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/af/tasks/{task_id}/stop")
async def af_stop_task_api(task_id: str, payload: AfStopRequest | None = None):
    try:
        force = payload.force if payload else False
        expected_date = payload.expected_utc_date if payload else None
        expected_pid = payload.expected_pid if payload else None
        return await asyncio.to_thread(
            autofactory.stop_running_task,
            task_id,
            force=force,
            expected_utc_date=expected_date,
            expected_pid=expected_pid,
        )
    except autofactory.AfReadOnlyConfigError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except autofactory.AfConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.patch("/api/af/tasks/{task_id}")
async def af_update_task_api(task_id: str, payload: AfTaskUpdate):
    try:
        return await asyncio.to_thread(
            autofactory.update_task_config,
            task_id,
            payload.model_dump(exclude_none=True),
        )
    except autofactory.AfReadOnlyConfigError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except autofactory.AfConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/af/tasks/{task_id}/reset-today")
async def af_reset_today_api(task_id: str, payload: AfResetTodayRequest | None = None):
    try:
        expected_date = payload.expected_utc_date if payload else None
        return await asyncio.to_thread(
            autofactory.reset_today_run_state,
            task_id,
            expected_utc_date=expected_date,
        )
    except autofactory.AfReadOnlyConfigError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except autofactory.AfConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/af/scheduler/restart")
async def af_restart_scheduler_api():
    return await asyncio.to_thread(autofactory.restart_scheduler_daemon)

