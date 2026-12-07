from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True)

    # Copy demo project into isolated temp projects dir
    demo_src = Path(__file__).resolve().parent.parent / "projects" / "demo_api_checker"
    demo_dst = projects_dir / "demo_api_checker"
    demo_dst.mkdir()
    for fname in ("main.py", "relogin.py"):
        (demo_dst / fname).write_text((demo_src / fname).read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setenv("HUB_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HUB_PROJECTS_DIR", str(projects_dir))

    # Reload config & modules so temp paths take effect
    for mod_name in ("app.config", "app.database", "app.notifier", "app.git_sync", "app.runner", "app.scheduler", "app.main"):
        if mod_name in sys.modules:
            importlib.reload(sys.modules[mod_name])

    from app.main import app

    with TestClient(app) as tc:
        yield tc


def test_health_and_dashboard(client: TestClient):
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json()["ok"] is True

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    assert dash.json()["summary"]["total_projects"] == 0


def test_auth_expired_and_cookie_recovery_flow(client: TestClient):
    # 1. Create demo project with expired cookie
    create_res = client.post(
        "/api/projects",
        json={
            "name": "示例接口巡检",
            "category": "测试",
            "mode": "cron",
            "cron_expr": "0 9 * * *",
            "workdir": "demo_api_checker",
            "command": f"{sys.executable} main.py",
            "relogin_command": f"{sys.executable} relogin.py",
            "qr_image_path": "login_qr.svg",
            "secrets": {"COOKIE": "EXPIRED"},
        },
    )
    assert create_res.status_code == 201, create_res.text
    proj = create_res.json()
    pid = proj["id"]
    assert proj["secrets"]["COOKIE"] == "••••••••"

    # 2. Run project -> must detect auth_expired (exit 41)
    run_res = client.post(f"/api/projects/{pid}/run?wait=true")
    assert run_res.status_code == 200
    assert run_res.json()["run"]["status"] == "auth_expired"
    assert run_res.json()["run"]["exit_code"] == 41

    dash = client.get("/api/dashboard").json()
    assert dash["summary"]["auth_expired_count"] == 1
    assert dash["auth_expired_projects"][0]["id"] == pid

    # 3. Update cookie via auth endpoint and verify recovery
    auth_res = client.put(
        f"/api/projects/{pid}/auth",
        json={
            "secrets": {"COOKIE": "valid_session_token_12345"},
            "auth_file_path": "cookies.json",
            "auth_file_content": '{"cookie": "valid_session_token_12345"}',
            "rerun_after_save": False,
        },
    )
    assert auth_res.status_code == 200
    assert auth_res.json()["auth_file_written"] is not None

    run_ok = client.post(f"/api/projects/{pid}/run?wait=true")
    assert run_ok.status_code == 200
    assert run_ok.json()["run"]["status"] == "success"

    # 4. Run relogin command & fetch QR code image
    relogin_res = client.post(f"/api/projects/{pid}/relogin?wait=true")
    assert relogin_res.status_code == 200
    assert relogin_res.json()["run"]["status"] == "success"

    qr_res = client.get(f"/api/projects/{pid}/qr")
    assert qr_res.status_code == 200
    assert "svg" in qr_res.headers["content-type"]

    # 5. Inspect log endpoint
    run_id = run_ok.json()["run"]["id"]
    log_res = client.get(f"/api/runs/{run_id}/log")
    assert log_res.status_code == 200
    assert "HTTP 200 OK" in log_res.json()["log"]

    # 6. Daily report preview
    report_res = client.post("/api/notifications/daily-report")
    assert report_res.status_code == 200
    assert "示例接口巡检" in report_res.json()["body"]

    # 7. Delete project cleanly
    del_res = client.delete(f"/api/projects/{pid}")
    assert del_res.status_code == 200
    assert client.get(f"/api/projects/{pid}").status_code == 404


def test_optional_password_protection(client: TestClient):
    res = client.put("/api/settings", json={"panel_password": "secret123"})
    assert res.status_code == 200

    # Without password -> 401
    unauth = client.get("/api/dashboard")
    assert unauth.status_code == 401

    # Login sets HttpOnly cookie -> 200
    login = client.post("/api/auth/login", json={"password": "secret123"})
    assert login.status_code == 200
    authed = client.get("/api/dashboard")
    assert authed.status_code == 200


def test_autofactory_security_and_config_update(tmp_path: Path):
    """Verify Auto-Factory bridge preserves webhook_url, validates schema, blocks log traversal, and supports flat local layout."""
    import asyncio
    import shutil
    from app import autofactory

    repo_root = Path(__file__).resolve().parents[2]
    assert (repo_root / "factory_lib" / "projects_config.py").is_file()

    # A. Mac 原子发布布局 (current/ + shared/)
    fake_af = tmp_path / "af_atomic"
    (fake_af / "current" / "factory_lib").mkdir(parents=True)
    (fake_af / "current" / "projects" / "demo_proj").mkdir(parents=True)
    (fake_af / "bin" / "factory_lib").mkdir(parents=True)
    (fake_af / "shared" / "logs" / "projects" / "demo_proj").mkdir(parents=True)
    (fake_af / "shared" / "scheduler").mkdir(parents=True)

    shutil.copy(repo_root / "factory_lib" / "projects_config.py", fake_af / "current" / "factory_lib" / "projects_config.py")
    shutil.copy(repo_root / "mac_monitor.py", fake_af / "bin" / "mac_monitor.py")
    shutil.copy(repo_root / "factory_lib" / "daily_metrics.py", fake_af / "bin" / "factory_lib" / "daily_metrics.py")
    (fake_af / "current" / "projects" / "demo_proj" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    # Seed projects.yaml with a secret webhook_url
    (fake_af / "current" / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'daily_report_utc: "12:00"\n'
        'webhook_url: "https://secret.webhook.example/token123"\n'
        'tasks:\n'
        '  - id: "demo_proj"\n'
        '    name: "测试项目"\n'
        '    enabled: true\n'
        '    archived: false\n'
        '    type: "python"\n'
        '    entry: "projects/demo_proj/main.py"\n'
        '    args: "--auto --range all"\n'
        '    utc_time: "02:00"\n'
        '    timeout_minutes: 60\n'
        '    retry: 1\n',
        encoding="utf-8",
    )

    # 1. Update task enabled/utc_time -> preserves webhook_url untouched
    res = autofactory.update_task_config(
        "demo_proj",
        {"enabled": False, "utc_time": "05:30", "args": "--auto --range 1-10"},
        root=fake_af,
    )
    assert res["ok"] is True
    assert res["task"]["enabled"] is False
    assert res["task"]["utc_time"] == "05:30"
    assert res["task"]["shanghai_time"] == "13:30"
    saved_text = (fake_af / "current" / "projects.yaml").read_text(encoding="utf-8")
    assert "https://secret.webhook.example/token123" in saved_text

    # 2. Invalid UTC time must be rejected
    with pytest.raises(ValueError):
        autofactory.update_task_config("demo_proj", {"utc_time": "25:99"}, root=fake_af)

    # 3. Log path traversal to config/ MUST be blocked
    with pytest.raises(ValueError):
        asyncio.run(autofactory.read_log_tail("../../projects/demo_proj/config/accounts.csv", root=fake_af))

    # 4. Auth hint scanner detects 401/expired log lines cleanly
    today_log = fake_af / "shared" / "logs" / "projects" / "demo_proj" / "2026-11-24.log"
    today_log.write_text("info ok\n[ERROR] HTTP 401 Unauthorized: token expired\n", encoding="utf-8")
    warns = autofactory._scan_auth_warnings(fake_af, ["demo_proj"], "2026-11-24")
    assert "demo_proj" in warns and warns["demo_proj"]["count"] == 1
    filtered = asyncio.run(autofactory.read_log_tail("projects/demo_proj/2026-11-24.log", level="auth", root=fake_af))
    assert "401 Unauthorized" in filtered["content"]
    assert "info ok" not in filtered["content"]

    # B. 单机平铺布局（Windows / Mac 直接运行根目录，无 current/ 与 shared/）
    flat_af = tmp_path / "af_flat"
    (flat_af / "factory_lib").mkdir(parents=True)
    (flat_af / "projects" / "demo_flat").mkdir(parents=True)
    (flat_af / "logs" / "projects" / "demo_flat").mkdir(parents=True)
    shutil.copy(repo_root / "factory_lib" / "projects_config.py", flat_af / "factory_lib" / "projects_config.py")
    shutil.copy(repo_root / "factory_lib" / "daily_metrics.py", flat_af / "factory_lib" / "daily_metrics.py")
    shutil.copy(repo_root / "mac_monitor.py", flat_af / "mac_monitor.py")
    (flat_af / "projects" / "demo_flat" / "main.py").write_text("print('flat ok')\n", encoding="utf-8")
    (flat_af / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'daily_report_utc: "12:00"\n'
        'tasks:\n'
        '  - id: "demo_flat"\n'
        '    name: "单机平铺示例"\n'
        '    enabled: true\n'
        '    archived: false\n'
        '    type: "python"\n'
        '    entry: "projects/demo_flat/main.py"\n'
        '    args: "--auto --action daily"\n'
        '    utc_time: "03:00"\n'
        '    timeout_minutes: 30\n'
        '    retry: 0\n',
        encoding="utf-8",
    )
    overview = asyncio.run(autofactory.get_overview(root=flat_af))
    assert overview["available"] is True
    assert overview["control_enabled"] is True
    proj_ids = [p["id"] for p in overview["daily_report"]["projects"]]
    assert "demo_flat" in proj_ids


def test_esm_static_mime_and_csrf_origin_guard(client: TestClient):
    js_res = client.get("/static/js/main.js")
    assert js_res.status_code == 200
    assert "javascript" in js_res.headers["content-type"].lower()

    # Cross-origin POST must be blocked with 403
    bad_post = client.post(
        "/api/settings",
        json={},
        headers={"Origin": "https://evil.example", "Host": "127.0.0.1:8765"},
    )
    assert bad_post.status_code == 403

    bad_null = client.put(
        "/api/settings",
        json={},
        headers={"Origin": "null", "Host": "127.0.0.1:8765"},
    )
    assert bad_null.status_code == 403


def test_historical_date_isolation_409_and_reset_preserves_history(tmp_path: Path):
    import asyncio
    import json
    import os
    import shutil
    from datetime import datetime, timezone
    from app import autofactory

    repo_root = Path(__file__).resolve().parents[2]
    af_root = tmp_path / "af_hist"
    (af_root / "factory_lib").mkdir(parents=True)
    (af_root / "projects" / "demo_p" / "data" / "daily").mkdir(parents=True)
    (af_root / "logs" / "projects" / "demo_p").mkdir(parents=True)
    (af_root / "logs" / "scheduler" / "active_tasks").mkdir(parents=True)
    shutil.copy(repo_root / "factory_lib" / "projects_config.py", af_root / "factory_lib" / "projects_config.py")
    shutil.copy(repo_root / "factory_lib" / "daily_metrics.py", af_root / "factory_lib" / "daily_metrics.py")
    shutil.copy(repo_root / "mac_monitor.py", af_root / "mac_monitor.py")
    (af_root / "projects" / "demo_p" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (af_root / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'daily_report_utc: "12:00"\n'
        'tasks:\n'
        '  - id: "demo_p"\n'
        '    name: "历史隔离测试"\n'
        '    enabled: true\n'
        '    archived: false\n'
        '    type: "python"\n'
        '    entry: "projects/demo_p/main.py"\n'
        '    args: "--auto --action daily --range all"\n'
        '    utc_time: "02:00"\n'
        '    timeout_minutes: 60\n'
        '    retry: 1\n',
        encoding="utf-8",
    )

    # Plant an active lock with current live PID (os.getpid())
    (af_root / "logs" / "scheduler" / "active_tasks" / "demo_p.json").write_text(
        json.dumps({"task_id": "demo_p", "pid": os.getpid(), "started_at": "01:00:00 UTC"}),
        encoding="utf-8",
    )
    # Historical date view must NEVER show today's live lock
    hist_ov = asyncio.run(autofactory.get_overview(date="2026-01-01", root=af_root))
    assert hist_ov["is_today"] is False
    assert hist_ov["write_enabled"] is False
    assert hist_ov["active_tasks"] == []
    assert hist_ov["daily_report"]["projects"][0]["is_running"] is False

    # Date mismatch on run / stop / reset-today must raise AfConflictError
    with pytest.raises(autofactory.AfConflictError):
        autofactory.run_task_now("demo_p", expected_utc_date="2026-01-01", root=af_root)
    with pytest.raises(autofactory.AfConflictError):
        autofactory.stop_running_task("demo_p", expected_utc_date="2026-01-01", root=af_root)
    with pytest.raises(autofactory.AfConflictError):
        autofactory.reset_today_run_state("demo_p", expected_utc_date="2026-01-01", root=af_root)

    # Remove active lock (simulate finished run) before testing today's reset
    (af_root / "logs" / "scheduler" / "active_tasks" / "demo_p.json").unlink()

    # Reset today preserves launch_history into reset_history while unblocking runs[demo_p]
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state_file = af_root / "logs" / "scheduler_daily_state.json"
    state_file.write_text(
        json.dumps({
            "utc_date": utc_today,
            "runs": {
                "demo_p": {
                    "id": "demo_p",
                    "status": "FAILED",
                    "launch_count": 2,
                    "launch_history": [{"utc_time": "01:00:00 UTC", "status": "FAILED"}],
                }
            },
        }),
        encoding="utf-8",
    )
    reset_res = autofactory.reset_today_run_state("demo_p", expected_utc_date=utc_today, root=af_root)
    assert reset_res["ok"] is True
    after_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert "demo_p" not in after_state["runs"]
    assert len(after_state["reset_history"]["demo_p"]["launch_history"]) == 1


def test_config_etag_conflict_and_archived_decouple(tmp_path: Path):
    import shutil
    from app import autofactory

    repo_root = Path(__file__).resolve().parents[2]
    af_root = tmp_path / "af_etag"
    (af_root / "factory_lib").mkdir(parents=True)
    (af_root / "projects" / "p1").mkdir(parents=True)
    shutil.copy(repo_root / "factory_lib" / "projects_config.py", af_root / "factory_lib" / "projects_config.py")
    (af_root / "projects" / "p1" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (af_root / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'daily_report_utc: "12:00"\n'
        'tasks:\n'
        '  - id: "p1"\n'
        '    name: "P1"\n'
        '    enabled: false\n'
        '    archived: true\n'
        '    type: "python"\n'
        '    entry: "projects/p1/main.py"\n'
        '    args: "--auto --action daily --range all"\n'
        '    utc_time: "02:00"\n'
        '    timeout_minutes: 60\n'
        '    retry: 1\n',
        encoding="utf-8",
    )

    # Archived project rejects enabled=True unless archived=False explicitly
    with pytest.raises(ValueError):
        autofactory.update_task_config("p1", {"enabled": True}, root=af_root)

    # Unarchive explicitly works and returns config_etag
    res = autofactory.update_task_config("p1", {"archived": False}, root=af_root)
    assert res["ok"] is True
    assert res["task"]["archived"] is False

    # Stale config_etag must trigger AfConflictError (409)
    with pytest.raises(autofactory.AfConflictError):
        autofactory.update_task_config("p1", {"name": "Changed", "config_etag": "0000000000000000"}, root=af_root)


def test_af_cli_contracts_all_seven_shapes_and_guards(tmp_path: Path):
    from app import af_cli

    proj_root = tmp_path / "af_cli_ws"
    # Node project using --auto (DemoNode)
    (proj_root / "projects" / "NodeAuto").mkdir(parents=True)
    (proj_root / "projects" / "NodeAuto" / "index.js").write_text(
        "// --auto --once --action --range --workers --force\n// 1,3,10-20\n",
        encoding="utf-8",
    )
    (proj_root / "projects" / "NodeAuto" / ".autofactory_actions.json").write_text(
        '{"auto_flag":"--auto","workers_flag":"--workers","supports_range":true,"actions":[{"value":"daily","label":"Daily"},{"value":"query","label":"Query"}]}',
        encoding="utf-8",
    )
    node_spec = af_cli.inspect_task_cli(
        proj_root,
        {
            "id": "NodeAuto",
            "type": "node",
            "entry": "projects/NodeAuto/index.js",
            "args": "--auto --action daily --range all",
        },
    )
    assert node_spec["auto_flag"] == "--auto"
    assert node_spec["supports_multi_range"] is True
    assert node_spec["supports_force"] is True

    # Python project with non-daily default & workers (DemoPython)
    (proj_root / "projects" / "PyCustom").mkdir(parents=True)
    (proj_root / "projects" / "PyCustom" / "main.py").write_text(
        'SUPPORTED_ACTIONS = ["direct_infer", "query", "force"]\n# --auto --workers --range --force\n',
        encoding="utf-8",
    )
    custom_spec = af_cli.inspect_task_cli(
        proj_root,
        {
            "id": "PyCustom",
            "type": "python",
            "entry": "projects/PyCustom/main.py",
            "args": "--auto --action direct_infer --range all --workers 4",
        },
    )
    assert custom_spec["defaults"]["action"] == "direct_infer"
    assert custom_spec["defaults"]["workers"] == 4

    # Structured args preserves direct_infer & workers=4 if user only changes force_flag
    built = af_cli.build_structured_args(
        custom_spec,
        "--auto --action direct_infer --range all --workers 4",
        {"force_flag": True},
    )
    assert built["argv"] == ["--auto", "--action", "direct_infer", "--range", "all", "--workers", "4", "--force"]

    # Empty account_indices or empty range_spec MUST fail loudly, never fall back to 'all'
    with pytest.raises(ValueError):
        af_cli.build_structured_args(custom_spec, "--auto --action daily", {"account_indices": []})
    with pytest.raises(ValueError):
        af_cli.build_structured_args(custom_spec, "--auto --action daily", {"range_spec": ""})

    # Multi-range compression
    assert af_cli.compress_indices([19, 2, 17, 18, 45, 18]) == "2,17-19,45"


def test_accounts_sanitization_and_log_filter_levels(tmp_path: Path):
    import sys
    from datetime import datetime, timezone

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from factory_lib.daily_metrics import filter_log_content, read_sanitized_daily_accounts

    # Test log level filtering + normal "失败 0" summary exclusion
    raw_log = (
        "2026-12-06 INFO start\n"
        "✅ 汇总完成：成功 100 · 失败 0\n"
        "⚠️ WARN proxy slow\n"
        "❌ ERROR HTTP 401 Unauthorized\n"
    )
    assert filter_log_content(raw_log, level="error") == "❌ ERROR HTTP 401 Unauthorized"
    assert filter_log_content(raw_log, level="warn") == "⚠️ WARN proxy slow\n❌ ERROR HTTP 401 Unauthorized"
    assert filter_log_content(raw_log, level="auth") == "❌ ERROR HTTP 401 Unauthorized"

    # Test strict account wallet masking & history fallback block
    af_root = tmp_path / "af_acct"
    data_dir = af_root / "projects" / "sakura_sim" / "data"
    (data_dir / "daily").mkdir(parents=True)
    # Only accounts.csv exists, no historical daily CSV
    (data_dir / "accounts.csv").write_text(
        "Index,WalletAddress,Status,Points,LastError\n"
        "1,0x111122223333444455556666777788889999aaaa,DONE,120,bearer secret_token_xyz\n",
        encoding="utf-8-sig",
    )
    hist_res = read_sanitized_daily_accounts(af_root, "sakura_sim", "2026-01-05", is_today=False)
    assert hist_res["available"] is False
    assert hist_res["source"] == "none"

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_fallback = read_sanitized_daily_accounts(af_root, "sakura_sim", today_utc, is_today=True)
    assert today_fallback["available"] is True
    assert today_fallback["source"] == "accounts_fallback"
    assert today_fallback["rerunnable_failed"] is False
    assert today_fallback["rows"][0]["status"] == "unverified"
    assert "11112222" not in today_fallback["rows"][0]["wallet_masked"]
    assert today_fallback["rows"][0]["wallet_masked"] == "0x1111…aaaa"
    assert "secret_token_xyz" not in today_fallback["rows"][0]["reason"]

    # Create daily CSV with failed items -> failed_indices compressed & rerunnable
    (data_dir / "daily" / f"daily_tasks_{today_utc}.csv").write_text(
        "序号,钱包地址,状态,积分,失败原因,更新时间\n"
        "2,5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty,失败,10,timeout,\n"
        "3,5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy,已完成,50,,\n"
        "4,5HGjWAeFDfFCWPsjFQdVV2Msvz2XtMktvgocEZcCj68kUMaw,失败,0,rpc err,\n",
        encoding="utf-8-sig",
    )
    daily_res = read_sanitized_daily_accounts(af_root, "sakura_sim", today_utc, is_today=True)
    assert daily_res["source"] == "daily_csv"
    assert daily_res["rerunnable_failed"] is True
    assert daily_res["failed_indices"] == [2, 4]
    assert daily_res["failed_range"] == "2,4"
    assert daily_res["rows"][0]["wallet_masked"] == "5FHneW…94ty"


def test_latest_run_auth_hint_auto_clears_and_proxy_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import asyncio
    import json
    import shutil
    from datetime import datetime, timezone
    from app import autofactory

    repo_root = Path(__file__).resolve().parents[2]
    af_root = tmp_path / "af_auth_hint"
    (af_root / "factory_lib").mkdir(parents=True)
    (af_root / "projects" / "demo_a" / "data" / "daily").mkdir(parents=True)
    (af_root / "logs" / "projects" / "demo_a").mkdir(parents=True)
    shutil.copy(repo_root / "factory_lib" / "projects_config.py", af_root / "factory_lib" / "projects_config.py")
    shutil.copy(repo_root / "factory_lib" / "daily_metrics.py", af_root / "factory_lib" / "daily_metrics.py")
    shutil.copy(repo_root / "mac_monitor.py", af_root / "mac_monitor.py")
    (af_root / "projects" / "demo_a" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (af_root / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'tasks:\n'
        '  - id: "demo_a"\n'
        '    name: "DemoA"\n'
        '    enabled: true\n'
        '    archived: false\n'
        '    type: "python"\n'
        '    entry: "projects/demo_a/main.py"\n'
        '    args: "--auto --action daily"\n'
        '    utc_time: "02:00"\n'
        '    timeout_minutes: 60\n'
        '    retry: 0\n',
        encoding="utf-8",
    )

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log_fp = af_root / "logs" / "projects" / "demo_a" / f"{today_utc}.log"
    csv_fp = af_root / "projects" / "demo_a" / "data" / "daily" / f"daily_tasks_{today_utc}.csv"

    # Round 1: fails with 401 -> auth_hint MUST appear
    csv_fp.write_text("序号,钱包摘要,状态,积分,失败原因,更新时间\n1,0x11..aa,失败,0,401,\n", encoding="utf-8-sig")
    log_fp.write_text("===== 启动任务 demo_a (第 1 次) =====\nHTTP 401 Unauthorized\n", encoding="utf-8")
    ov1 = asyncio.run(autofactory.get_overview(root=af_root))
    p1 = ov1["daily_report"]["projects"][0]
    assert p1["ui_status"] == "error"
    assert p1["auth_hint"] is not None and p1["auth_hint"]["count"] == 1

    # Round 2: rerun succeeds with 0 failures -> auth_hint MUST clear automatically even with historical 401 above
    csv_fp.write_text("序号,钱包摘要,状态,积分,失败原因,更新时间\n1,0x11..aa,已完成,10,,\n", encoding="utf-8-sig")
    log_fp.write_text(
        "===== 启动任务 demo_a (第 1 次) =====\nHTTP 401 Unauthorized\n"
        "===== 启动任务 demo_a (第 2 次) =====\n✅ 全部完成\n",
        encoding="utf-8",
    )
    ov2 = asyncio.run(autofactory.get_overview(root=af_root))
    p2 = ov2["daily_report"]["projects"][0]
    assert p2["ui_status"] == "completed"
    assert p2["auth_hint"] is None

    # Proxy pool snapshot read without inventing IP counts + missing sync script
    snap = tmp_path / "live_clash_ports.json"
    snap.write_text(
        json.dumps({"updated_at": "2026-12-06 02:00:00", "total_listeners": 89, "live_count": 82, "ports": [7000, 7088], "latency_ms": {"7000": 120.5}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTO_FACTORY_PROXY_SNAPSHOT", str(snap))
    monkeypatch.setenv("AUTO_FACTORY_POOL_SYNC_SCRIPT", str(tmp_path / "nonexistent_sync.py"))
    pool = autofactory.get_proxy_pool_status_sync(root=af_root)
    assert pool["available"] is True
    assert pool["live_count"] == 82
    assert pool["total_listeners"] == 89
    assert pool["port_range"] == "7000–7088"
    assert pool["unique_ip_count"] is None
    assert pool["refresh_supported"] is False


def test_stop_pid_ownership_rejects_ambiguous_and_wrong_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json
    import os
    from app import autofactory

    af_root = tmp_path / "af_stop_guard"
    (af_root / "logs" / "scheduler" / "active_tasks").mkdir(parents=True)
    lock_file = af_root / "logs" / "scheduler" / "active_tasks" / "demo_p.json"
    lock_file.write_text(json.dumps({"task_id": "demo_p", "pid": os.getpid()}), encoding="utf-8")

    # Empty command line -> MUST refuse kill
    monkeypatch.setattr(autofactory, "_pid_command", lambda _pid: "")
    res1 = autofactory.stop_running_task("demo_p", root=af_root)
    assert res1["ok"] is False and res1["stopped"] is False

    # Ambiguous generic `python main.py` -> MUST refuse kill
    monkeypatch.setattr(autofactory, "_pid_command", lambda _pid: "python main.py")
    res2 = autofactory.stop_running_task("demo_p", root=af_root)
    assert res2["ok"] is False and res2["stopped"] is False

    # Bare scheduler.py daemon (no --run-now) -> MUST refuse kill
    monkeypatch.setattr(autofactory, "_pid_command", lambda _pid: "python E:\\Airdrop\\scheduler.py")
    res3 = autofactory.stop_running_task("demo_p", root=af_root)
    assert res3["ok"] is False and res3["stopped"] is False

    # Another task's --run-now -> MUST refuse kill
    monkeypatch.setattr(autofactory, "_pid_command", lambda _pid: "python scheduler.py --run-now other_proj")
    res4 = autofactory.stop_running_task("demo_p", root=af_root)
    assert res4["ok"] is False and res4["stopped"] is False


def test_proxy_pool_refresh_concurrent_202(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import subprocess
    import time
    from app import autofactory

    pool_dir = tmp_path / "pool"
    pool_dir.mkdir()
    sync_script = pool_dir / "sync_pool.py"
    sync_script.write_text("print('ok')\n", encoding="utf-8")
    (pool_dir / "pool_config.json").write_text("{}", encoding="utf-8")

    monkeypatch.setenv("AUTO_FACTORY_POOL_SYNC_SCRIPT", str(sync_script))
    with autofactory._POOL_LOCK:
        autofactory._POOL_STATE["running"] = False
        autofactory._POOL_STATE["last_error"] = ""
        autofactory._POOL_STATE["stale"] = False

    def fake_run(*_args, **_kwargs):
        time.sleep(0.25)
        return subprocess.CompletedProcess(["py"], 0, "", "")

    monkeypatch.setattr(autofactory.subprocess, "run", fake_run)

    r1 = client.post("/api/af/proxy-pool/refresh")
    assert r1.status_code == 202
    assert r1.json()["already_running"] is False

    r2 = client.post("/api/af/proxy-pool/refresh")
    assert r2.status_code == 202
    assert r2.json()["already_running"] is True


def test_override_args_strict_cross_instance_and_state_guard(tmp_path: Path):
    import json
    import os
    import shutil
    from datetime import datetime, timezone
    from app import af_cli, autofactory

    repo_root = Path(__file__).resolve().parents[2]
    af_root = tmp_path / "af_strict"
    (af_root / "factory_lib").mkdir(parents=True)
    (af_root / "projects" / "demo_p" / "data").mkdir(parents=True)
    (af_root / "logs" / "scheduler" / "active_tasks").mkdir(parents=True)
    shutil.copy(repo_root / "factory_lib" / "projects_config.py", af_root / "factory_lib" / "projects_config.py")
    shutil.copy(repo_root / "factory_lib" / "daily_metrics.py", af_root / "factory_lib" / "daily_metrics.py")
    (af_root / "scheduler.py").write_text("print('sched')\n", encoding="utf-8")
    (af_root / "projects" / "demo_p" / "main.py").write_text(
        'SUPPORTED_ACTIONS = ["daily", "query"]\n# --auto --range --workers\n',
        encoding="utf-8",
    )
    (af_root / "projects.yaml").write_text(
        'timezone: "UTC"\n'
        'tasks:\n'
        '  - id: "demo_p"\n'
        '    name: "Demo"\n'
        '    enabled: true\n'
        '    archived: false\n'
        '    type: "python"\n'
        '    entry: "projects/demo_p/main.py"\n'
        '    args: "--auto --action daily --range all"\n'
        '    utc_time: "02:00"\n'
        '    timeout_minutes: 60\n'
        '    retry: 0\n',
        encoding="utf-8",
    )

    # Unknown CLI flag in override_args MUST be rejected loudly
    with pytest.raises(ValueError):
        autofactory.run_task_now("demo_p", override_args="--evil 123", root=af_root)

    # Space-containing token survives shlex.join round-trip
    spec = af_cli.inspect_task_cli(
        af_root,
        {"id": "demo_p", "type": "python", "entry": "projects/demo_p/main.py", "args": "--auto --label 'a b' --action daily"},
    )
    built = af_cli.build_structured_args(spec, "--auto --label 'a b' --action daily", {"action": "query"})
    assert "'a b'" in built["args_str"] or '"a b"' in built["args_str"]

    # Running task CANNOT be reset while active lock is alive
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (af_root / "logs" / "scheduler" / "active_tasks" / "demo_p.json").write_text(
        json.dumps({"task_id": "demo_p", "pid": os.getpid()}),
        encoding="utf-8",
    )
    with pytest.raises(autofactory.AfConflictError):
        autofactory.reset_today_run_state("demo_p", expected_utc_date=utc_today, root=af_root)

    # Cross-instance mismatch disables all writes
    autofactory._INSTANCE_WRITE_ALLOWED[str(af_root.resolve())] = False
    try:
        with pytest.raises(autofactory.AfReadOnlyConfigError):
            autofactory.run_task_now("demo_p", root=af_root)
        with pytest.raises(autofactory.AfReadOnlyConfigError):
            autofactory.stop_running_task("demo_p", root=af_root)
        with pytest.raises(autofactory.AfReadOnlyConfigError):
            autofactory.reset_today_run_state("demo_p", expected_utc_date=utc_today, root=af_root)
    finally:
        autofactory._INSTANCE_WRITE_ALLOWED.pop(str(af_root.resolve()), None)


def test_cross_project_symlink_and_non_ascii_auth_and_settings_mask(client: TestClient, tmp_path: Path):
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from factory_lib.daily_metrics import read_sanitized_daily_accounts

    # Test cross-project symlink escape protection when OS permits creating symlinks
    af_ws = tmp_path / "af_sym"
    (af_ws / "projects" / "proj_a").mkdir(parents=True)
    (af_ws / "projects" / "proj_b" / "data").mkdir(parents=True)
    (af_ws / "projects" / "proj_b" / "data" / "accounts.csv").write_text(
        "Index,WalletAddress,Status\n1,0x111122223333444455556666777788889999bbbb,DONE\n",
        encoding="utf-8",
    )
    try:
        (af_ws / "projects" / "proj_a" / "data").symlink_to(af_ws / "projects" / "proj_b" / "data", target_is_directory=True)
        sym_res = read_sanitized_daily_accounts(af_ws, "proj_a", "2026-12-06", is_today=True)
        assert sym_res["available"] is False
    except OSError:
        pass

    # Non-ASCII password login + logout server-side revocation + settings secret masking + scheme CSRF guard
    assert client.put(
        "/api/settings",
        json={"panel_password": "密码测试123", "feishu_webhook": "https://open.feishu.cn/hook/abc"},
    ).status_code == 200
    assert client.post("/api/auth/login", json={"password": "密码测试123"}).status_code == 200

    # Settings GET masks secrets as '••••••••'
    s_res = client.get("/api/settings")
    assert s_res.status_code == 200
    assert s_res.json()["panel_password"] == "••••••••"
    assert s_res.json()["feishu_webhook"] == "••••••••"

    # Saving masked placeholder preserves real password
    assert client.put("/api/settings", json={"panel_password": "••••••••", "daily_report_time": "22:00"}).status_code == 200

    # Scheme mismatch on same host rejected by CSRF middleware
    assert (
        client.post(
            "/api/settings",
            json={},
            headers={"Origin": "https://testserver", "Host": "testserver"},
        ).status_code
        == 403
    )

    # Logout invalidates old auth cookie server-side via _AUTH_EPOCH bump
    old_cookie = client.cookies.get("hub_auth")
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/dashboard", cookies={"hub_auth": old_cookie}).status_code == 401


def test_af_cli_inspects_registered_repo_projects_integration():
    from app import af_cli, autofactory

    repo_root = Path(__file__).resolve().parents[2]
    pc = autofactory._load_projects_config_mod(repo_root)
    cfg = pc.load_projects_config(repo_root / "projects.yaml")
    tasks = cfg.get("tasks") or []
    assert len(tasks) >= 1

    by_id = {}
    for t in tasks:
        spec = af_cli.inspect_task_cli(repo_root, t)
        by_id[t["id"]] = spec
        assert spec["actions"]

    assert "demo_hello" in by_id
    assert by_id["demo_hello"]["auto_flag"] == "--auto"
    assert by_id["demo_hello"]["supports_range"] is True


def test_partial_status_classification_in_daily_metrics_and_accounts(tmp_path: Path):
    import sys
    from datetime import datetime, timezone

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from factory_lib.daily_metrics import (
        build_daily_report,
        read_sanitized_daily_accounts,
        summarize_project_csv,
    )

    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    af_ws = tmp_path / "af_partial"
    data_dir = af_ws / "projects" / "DemoPartial" / "data"
    daily_dir = data_dir / "daily"
    daily_dir.mkdir(parents=True)
    daily_csv = daily_dir / f"daily_tasks_{utc_today}.csv"
    daily_csv.write_text(
        "序号,钱包摘要,状态,积分,失败原因,更新时间\n"
        f"1,0x1111..aaaa,跳过,600,,{utc_today} 01:00:00 UTC\n"
        f"2,0x2222..bbbb,完成,600,,{utc_today} 01:05:00 UTC\n"
        f"3,0x3333..cccc,部分完成,340,部分完成 签到=ALREADY_DONE,{utc_today} 01:10:00 UTC\n",
        encoding="utf-8-sig",
    )

    sm = summarize_project_csv(daily_csv, target_date=utc_today)
    assert sm is not None
    assert sm["total"] == 3
    assert sm["skipped_done"] == 1
    assert sm["success"] == 1
    assert sm["failed"] == 1
    assert sm["pending"] == 0
    assert sm["points_total"] == 1540

    acct = read_sanitized_daily_accounts(af_ws, "DemoPartial", utc_today, is_today=True)
    assert acct["summary"]["total"] == 3
    assert acct["summary"]["completed"] == 1
    assert acct["summary"]["skipped_done"] == 1
    assert acct["summary"]["failed"] == 1
    assert acct["summary"]["pending"] == 0
    assert acct["rerunnable_failed"] is True
    assert acct["failed_indices"] == [3]

    # Also verify fallback accounts.csv PARTIAL_<date> handling
    (data_dir / "accounts.csv").write_text(
        "Index,WalletAddress,Status,Points\n"
        f"1,0x111122223333444455556666777788889999aaaa,DONE_{utc_today},600\n"
        f"2,0x22223333444455556666777788889999aaaabbbb,PARTIAL_{utc_today},340\n",
        encoding="utf-8-sig",
    )
    sm_fb = summarize_project_csv(data_dir / "accounts.csv", target_date=utc_today)
    assert sm_fb is not None
    assert sm_fb["success"] == 1
    assert sm_fb["failed"] == 1
    assert sm_fb["pending"] == 0

    rep = build_daily_report(
        root_dir=af_ws,
        tasks=[{"id": "DemoPartial", "name": "DemoPartial", "enabled": True, "type": "python", "entry": "projects/DemoPartial/main.py"}],
        daily_state={"utc_date": utc_today, "runs": {"DemoPartial": {"status": "SUCCESS"}}},
        utc_date=utc_today,
    )
    demo_proj = rep["projects"][0]
    assert demo_proj["total"] == 3
    assert demo_proj["effective_done"] == 2
    assert demo_proj["failed"] == 1
    assert demo_proj["pending"] == 0
    assert demo_proj["status"] == "PARTIAL"
    assert demo_proj["ui_status"] == "error"
    assert demo_proj["points_total"] == 1540


def test_state_file_lock_timeout_raises_conflict_without_unlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import os
    from app import autofactory

    state_file = tmp_path / "scheduler_daily_state.json"
    state_file.write_text("{}", encoding="utf-8")
    calls: list[object] = []

    if os.name == "nt":
        import msvcrt

        def fake_locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append(mode)
            if mode == msvcrt.LK_NBLCK:
                raise OSError("locked")

        monkeypatch.setattr(msvcrt, "locking", fake_locking)
    else:
        import fcntl

        def fake_flock(fd: int, op: int) -> None:
            calls.append(op)
            if op & fcntl.LOCK_EX:
                raise OSError("locked")

        monkeypatch.setattr(fcntl, "flock", fake_flock)

    ticks = iter([0.0, 0.0, 10.0])
    monkeypatch.setattr(autofactory.time, "monotonic", lambda: next(ticks, 10.0))
    monkeypatch.setattr(autofactory.time, "sleep", lambda _sec: None)

    with pytest.raises(autofactory.AfConflictError):
        with autofactory._state_file_lock(state_file):
            pytest.fail("lock body should not execute when lock acquisition times out")

    if os.name == "nt":
        import msvcrt

        assert msvcrt.LK_UNLCK not in calls
    else:
        import fcntl

        assert fcntl.LOCK_UN not in calls


def test_logout_requires_authentication_to_bump_epoch(client: TestClient):
    assert client.put("/api/settings", json={"panel_password": "secret123"}).status_code == 200
    assert client.post("/api/auth/login", json={"password": "secret123"}).status_code == 200
    valid_cookie = client.cookies.get("hub_auth")
    assert valid_cookie

    # Unauthenticated logout (no cookie, no header) MUST be rejected with 401 and MUST NOT evict valid session
    client.cookies.clear()
    assert client.post("/api/auth/logout").status_code == 401
    assert client.get("/api/dashboard", cookies={"hub_auth": valid_cookie}).status_code == 200

    # Authenticated logout succeeds and revokes old cookie
    assert client.post("/api/auth/logout", cookies={"hub_auth": valid_cookie}).status_code == 200
    assert client.get("/api/dashboard", cookies={"hub_auth": valid_cookie}).status_code == 401


def test_daily_metrics_wide_cn_whitelist_raw_total_and_daily_en_status(tmp_path: Path):
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from factory_lib.daily_metrics import parse_range_filter_from_args, read_sanitized_daily_accounts, summarize_project_csv

    # 1. Wide CN status values + raw_total with range filter
    cn_csv = tmp_path / "daily_tasks_2026-12-07.csv"
    cn_csv.write_text(
        "序号,钱包摘要,状态\n"
        "1,0x1111..aaaa,已签到\n"
        "2,0x2222..bbbb,异常\n"
        "3,0x3333..cccc,冷却中\n"
        "4,0x4444..dddd,DONE\n",
        encoding="utf-8-sig",
    )
    rf = parse_range_filter_from_args("--range 1-3")
    sm = summarize_project_csv(cn_csv, target_date="2026-12-07", range_filter=rf)
    assert sm is not None
    assert sm["raw_total"] == 4
    assert sm["total"] == 3
    assert sm["success"] == 1
    assert sm["failed"] == 1
    assert sm["skipped_other"] == 1

    # 2. English daily CSV allows dateless DONE/FAILED/SKIPPED while accounts.csv stays strict
    en_daily = tmp_path / "daily_tasks_2026-12-07_en.csv"
    en_daily.write_text(
        "Index,Status\n1,DONE\n2,FAILED\n3,SKIPPED\n",
        encoding="utf-8-sig",
    )
    sm_en_daily = summarize_project_csv(en_daily, target_date="2026-12-07")
    assert sm_en_daily is not None
    assert sm_en_daily["success"] == 1
    assert sm_en_daily["failed"] == 1
    assert sm_en_daily["skipped"] == 1

    en_accounts = tmp_path / "accounts.csv"
    en_accounts.write_text("Index,Status\n1,DONE\n2,DONE_2026-12-07\n", encoding="utf-8-sig")
    sm_en_acc = summarize_project_csv(en_accounts, target_date="2026-12-07")
    assert sm_en_acc is not None
    assert sm_en_acc["success"] == 1
    assert sm_en_acc["pending"] == 1

    # 3. read_sanitized_daily_accounts matches wide CN whitelist
    ws = tmp_path / "ws"
    ddir = ws / "projects" / "CnProj" / "data" / "daily"
    ddir.mkdir(parents=True)
    (ddir / "daily_tasks_2026-12-07.csv").write_text(cn_csv.read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    acct = read_sanitized_daily_accounts(ws, "CnProj", "2026-12-07", is_today=True)
    assert acct["summary"]["completed"] == 2
    assert acct["summary"]["failed"] == 1
    assert acct["summary"]["skipped_other"] == 1

    # 4. 100% completed daily CSV must render ui_status='completed' even if stale raw_status was FAILED
    from factory_lib.daily_metrics import build_daily_report

    ok_dir = ws / "projects" / "AllDone" / "data" / "daily"
    ok_dir.mkdir(parents=True)
    (ok_dir / "daily_tasks_2026-12-07.csv").write_text(
        "序号,钱包摘要,状态\n1,0x1111..aaaa,已完成\n2,0x2222..bbbb,完成\n",
        encoding="utf-8-sig",
    )
    rep_ok = build_daily_report(
        root_dir=ws,
        tasks=[{"id": "AllDone", "name": "AllDone", "enabled": True, "type": "python", "entry": "projects/AllDone/main.py"}],
        daily_state={"utc_date": "2026-12-07", "runs": {"AllDone": {"status": "FAILED"}}},
        utc_date="2026-12-07",
    )
    assert rep_ok["projects"][0]["status"] == "SUCCESS"
    assert rep_ok["projects"][0]["ui_status"] == "completed"


def test_af_cli_split_js_multi_range_custom_flag_and_optional_action(tmp_path: Path):
    from app import af_cli

    # 1. Split JS project (index.js + app/workflow.js) discovers all actions & multi-range & declared custom flags
    js_dir = tmp_path / "projects" / "SplitJs"
    (js_dir / "app").mkdir(parents=True)
    (js_dir / "index.js").write_text(
        'const { AccountLedgerStore } = require("./core/accountStore");\n'
        'if (a === "--auto" || a === "--once") {}\n'
        'if (a === "--action") {}\n'
        'if (a === "--range") {}\n'
        'if (a === "--workers") {}\n'
        'if (a === "--proxy-mode") {}\n',
        encoding="utf-8",
    )
    (js_dir / "app" / "workflow.js").write_text(
        'if (action === "preflight") return;\n'
        'if (action === "query") return;\n'
        'if (action === "force") return;\n'
        'if (action === "invite") return;\n',
        encoding="utf-8",
    )
    spec = af_cli.inspect_task_cli(
        tmp_path,
        {"id": "SplitJs", "type": "node", "entry": "projects/SplitJs/index.js", "args": "--auto --action daily"},
    )
    act_vals = [a["value"] for a in spec["actions"]]
    assert {"daily", "preflight", "query", "force", "invite"}.issubset(set(act_vals))
    assert spec["supports_multi_range"] is True
    assert "--proxy-mode" in spec["allowed_custom_flags"]

    parsed_ok = af_cli.parse_override_args_strict(spec, "--action query --range 1,3 --proxy-mode dynamic")
    built_ok = af_cli.build_structured_args(spec, "--auto --action daily", parsed_ok)
    assert "--action query" in built_ok["args_str"]
    assert "--range 1,3" in built_ok["args_str"]
    assert "--proxy-mode dynamic" in built_ok["args_str"]

    with pytest.raises(ValueError):
        af_cli.parse_override_args_strict(spec, "--undeclared-evil 1")

    # 2. Shipped demo_hello must recognize multi-range (e.g. 1,3)
    repo_root = Path(__file__).resolve().parents[2]
    demo_spec = af_cli.inspect_task_cli(
        repo_root,
        {"id": "demo_hello", "type": "python", "entry": "projects/demo_hello/main.py", "args": "--auto --action daily"},
    )
    assert demo_spec["supports_multi_range"] is True
    built_demo = af_cli.build_structured_args(demo_spec, "--auto --action daily", {"account_indices": [1, 3]})
    assert "--range 1,3" in built_demo["args_str"]

    # 3. Minimal script without --action must NOT have --action daily forced
    min_dir = tmp_path / "projects" / "MinimalJs"
    min_dir.mkdir(parents=True)
    (min_dir / "index.js").write_text('if (process.argv.includes("--once")) console.log("ok");\n', encoding="utf-8")
    min_spec = af_cli.inspect_task_cli(
        tmp_path,
        {"id": "MinimalJs", "type": "node", "entry": "projects/MinimalJs/index.js", "args": "--once"},
    )
    assert min_spec["supports_action"] is False
    built_min = af_cli.build_structured_args(min_spec, "--once", {})
    assert "--action" not in built_min["argv"]


def test_atomic_symlink_config_writable_by_default_and_opt_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import os
    from app import autofactory

    target_rel = tmp_path / "releases" / "r1"
    target_rel.mkdir(parents=True)
    link_cur = tmp_path / "current"
    try:
        os.symlink(target_rel, link_cur, target_is_directory=True)
    except OSError:
        link_cur.mkdir(parents=True)
        orig_is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == link_cur else orig_is_symlink(self))

    monkeypatch.delenv("AUTO_FACTORY_READONLY_ATOMIC_CONFIG", raising=False)
    assert autofactory._is_config_writable(tmp_path) is True

    monkeypatch.setenv("AUTO_FACTORY_READONLY_ATOMIC_CONFIG", "true")
    assert autofactory._is_config_writable(tmp_path) is False
