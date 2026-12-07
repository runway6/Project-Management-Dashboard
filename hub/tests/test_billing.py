from __future__ import annotations

import csv
import importlib
import io
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def billing_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    af_root = tmp_path / "af_root"
    projects_dir.mkdir(parents=True)
    af_root.mkdir(parents=True)

    # Copy factory_lib/projects_config.py or provide minimal YAML + loader
    real_af_root = Path(__file__).resolve().parent.parent.parent
    real_pc = real_af_root / "factory_lib" / "projects_config.py"
    (af_root / "factory_lib").mkdir()
    (af_root / "factory_lib" / "__init__.py").write_text("", encoding="utf-8")
    (af_root / "factory_lib" / "projects_config.py").write_text(
        real_pc.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (af_root / "projects.yaml").write_text(
        """
timezone: "UTC"
tasks:
  - id: "DemoProject"
    name: "Demo Project"
    enabled: true
    type: "node"
    entry: "projects/DemoProject/index.js"
    utc_time: "00:30"
    timeout_minutes: 120
    retry: 1
""".lstrip(),
        encoding="utf-8",
    )

    monkeypatch.setenv("HUB_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HUB_PROJECTS_DIR", str(projects_dir))
    monkeypatch.setenv("AUTO_FACTORY_ROOT", str(af_root))

    for mod_name in (
        "app.config",
        "app.database",
        "app.autofactory",
        "app.billing",
        "app.billing_rpc",
        "app.notifier",
        "app.git_sync",
        "app.runner",
        "app.scheduler",
        "app.main",
    ):
        if mod_name in sys.modules:
            importlib.reload(sys.modules[mod_name])

    from app.main import app

    with TestClient(app) as tc:
        yield tc, af_root


def test_sync_af_projects_manual_create_and_archive(billing_env):
    client, _af_root = billing_env
    res = client.get("/api/billing/overview")
    assert res.status_code == 200
    data = res.json()
    assert len(data["projects"]) == 1
    af_proj = data["projects"][0]
    assert af_proj["source_kind"] == "af"
    assert af_proj["source_key"] == "DemoProject"
    assert af_proj["display_name"] == "Demo Project"

    # Zero-cost ROI must be None
    assert data["kpi"]["cum_total_roi_pct"] is None
    assert data["kpi"]["cum_realized_roi_pct"] is None

    # Create external manual project + record entry
    ext = client.post(
        "/api/billing/projects",
        json={"display_name": "Monad 测试网", "network": "ETH", "gas_symbol": "ETH", "stage": "farming"},
    )
    assert ext.status_code == 201
    ext_id = ext.json()["id"]

    ent = client.post(
        "/api/billing/entries",
        json={
            "project_id": ext_id,
            "kind": "op_cost",
            "category": "email",
            "asset_key": "USD",
            "amount": "12",
            "occurred_at_utc": "2026-12-01T10:00:00Z",
            "note": "邮箱成本",
        },
    )
    assert ent.status_code == 201

    # Archive hides from default view but preserves history when include_archived=true
    arch = client.patch(f"/api/billing/projects/{ext_id}", json={"archived": True})
    assert arch.status_code == 200
    assert arch.json()["archived_at"] is not None

    ov_default = client.get("/api/billing/overview").json()
    assert all(p["id"] != ext_id for p in ov_default["projects"])
    assert Decimal(ov_default["kpi"]["cost_usd"]) == Decimal("0")

    ov_with_arch = client.get("/api/billing/overview?include_archived=true").json()
    assert any(p["id"] == ext_id for p in ov_with_arch["projects"])
    assert Decimal(ov_with_arch["kpi"]["cost_usd"]) == Decimal("12")


def test_gas_dedupe_reverse_reentry_testnet_and_unpriced(billing_env):
    client, _ = billing_env
    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # 1. Record Gas with tx_id -> second attempt with same (network_id, tx_id) must 409
    g1 = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "gas",
            "asset_key": "BNB",
            "amount": "0.01",
            "unit_price_usd": "500",
            "network_id": "BSC",
            "tx_id": "0xAbCdEf1234",
            "occurred_at_utc": "2026-12-02T01:00:00Z",
        },
    )
    assert g1.status_code == 201
    entry_id = g1.json()["id"]
    assert Decimal(g1.json()["amount_usd"]) == Decimal("5")

    g_dup = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "gas",
            "asset_key": "BNB",
            "amount": "0.01",
            "network_id": "bsc",
            "tx_id": "0xabcdef1234",
            "occurred_at_utc": "2026-12-02T02:00:00Z",
        },
    )
    assert g_dup.status_code == 409

    # 2. Reverse original entry -> double reverse is 409, and now same tx_id can be re-entered
    rev = client.post(f"/api/billing/entries/{entry_id}/reverse", json={"reason": "记错金额"})
    assert rev.status_code == 201
    assert Decimal(rev.json()["amount_usd"]) == Decimal("-5")

    rev2 = client.post(f"/api/billing/entries/{entry_id}/reverse", json={})
    assert rev2.status_code == 409

    g_reenter = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "gas",
            "asset_key": "BNB",
            "amount": "0.02",
            "unit_price_usd": "500",
            "network_id": "BSC",
            "tx_id": "0xabcdef1234",
            "occurred_at_utc": "2026-12-02T03:00:00Z",
        },
    )
    assert g_reenter.status_code == 201
    assert Decimal(g_reenter.json()["amount_usd"]) == Decimal("10")

    # 3. Testnet gas & unpriced token excluded from USD cost KPI, counted separately
    t_gas = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "gas",
            "asset_key": "ETH",
            "amount": "0.5",
            "network_id": "SEPOLIA",
            "tx_id": "0xtestnet1",
        },
    )
    assert t_gas.status_code == 201
    assert t_gas.json()["status"] == "testnet"
    assert Decimal(t_gas.json()["amount_usd"]) == Decimal("0")

    u_tok = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "op_cost",
            "asset_key": "FOO_UNPRICED",
            "amount": "10",
        },
    )
    assert u_tok.status_code == 201
    assert u_tok.json()["status"] == "unpriced"

    ov = client.get("/api/billing/overview").json()
    kpi = ov["kpi"]
    # 5 - 5 + 10 = 10 USD total confirmed cost
    assert Decimal(kpi["gas_usd"]) == Decimal("10")
    assert kpi["testnet_count"] == 1
    assert kpi["unpriced_count"] == 1


def test_immutable_quotes_and_cross_month_valuation_pnl(billing_env, monkeypatch: pytest.MonkeyPatch):
    client, _ = billing_env
    from app import billing as billing_mod

    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # Historical quote: 1 USD = 7.0 CNY at 2026-12-01
    q1 = client.post(
        "/api/billing/quotes",
        json={"base_asset": "USD", "quote_currency": "CNY", "rate": "7.0", "quoted_at": "2026-12-01T00:00:00Z"},
    )
    assert q1.status_code == 201

    e_old = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "op_cost",
            "asset_key": "USDT",
            "amount": "10",
            "occurred_at_utc": "2026-12-02T00:00:00Z",
        },
    )
    assert e_old.status_code == 201
    assert Decimal(e_old.json()["amount_cny"]) == Decimal("70")

    # Update FX to 8.0 at 2026-12-05 -> old entry MUST stay 70 CNY!
    q2 = client.post(
        "/api/billing/quotes",
        json={"base_asset": "USD", "quote_currency": "CNY", "rate": "8.0", "quoted_at": "2026-12-05T00:00:00Z"},
    )
    assert q2.status_code == 201

    e_new = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "op_cost",
            "asset_key": "USDT",
            "amount": "10",
            "occurred_at_utc": "2026-12-06T00:00:00Z",
        },
    )
    assert e_new.status_code == 201
    assert Decimal(e_new.json()["amount_cny"]) == Decimal("80")

    # Cross-month PnL: November valuation = 10 x $10 = $100
    v_nov = client.post(
        "/api/billing/valuations",
        json={
            "project_id": proj_id,
            "scope_id": "main_batch",
            "label": "主批10号",
            "effective_at": "2026-11-30T12:00:00Z",
            "quantity": "10",
            "unit_price": "10",
            "currency": "USD",
        },
    )
    assert v_nov.status_code == 201

    # Sell 4 accounts for $40 on 2026-12-04 with linked valuation reduction -> remaining 6 accounts = $60
    sell = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "income",
            "category": "account_sale",
            "asset_key": "USDT",
            "amount": "40",
            "occurred_at_utc": "2026-12-04T12:00:00Z",
            "reduce_scope_id": "main_batch",
            "reduce_quantity": "4",
        },
    )
    assert sell.status_code == 201

    monkeypatch.setattr(billing_mod, "_utc_now", lambda: datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc))
    ov_month = client.get("/api/billing/overview?range=month").json()
    mkpi = ov_month["kpi"]
    # December realized: 40 income - (10 + 10) op_cost = +20
    # Opening val: 100, Ending val: 60 -> delta = -40 -> total PnL in December = 20 - 40 = -20
    assert Decimal(mkpi["opening_valuation_usd"]) == Decimal("100")
    assert Decimal(mkpi["ending_valuation_usd"]) == Decimal("60")
    assert Decimal(mkpi["income_usd"]) == Decimal("40")
    assert Decimal(mkpi["cost_usd"]) == Decimal("20")
    assert Decimal(mkpi["realized_pnl_usd"]) == Decimal("20")
    assert Decimal(mkpi["total_pnl_usd"]) == Decimal("-20")
    # Old CNY entry untouched (70 + 80 = 150 CNY cost)
    assert Decimal(mkpi["cost_cny"]) == Decimal("150")
    # Cumulative total ROI: cum_income(40) - cum_cost(20) + cum_val(60) = 80 / 20 * 100 = 400.0%
    assert mkpi["cum_realized_roi_pct"] == 100.0
    assert mkpi["cum_total_roi_pct"] == 400.0


def test_auth_csrf_and_csv_export_security(billing_env):
    client, _ = billing_env
    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # Insert dangerous formula text & a reversal with legitimate negative amount
    res_e = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "op_cost",
            "asset_key": "USD",
            "amount": "15",
            "occurred_at_utc": "2026-12-03T00:00:00Z",
            "note": "=SUM(A1)",
        },
    )
    assert res_e.status_code == 201
    eid = res_e.json()["id"]
    rev = client.post(f"/api/billing/entries/{eid}/reverse", json={"reason": "＝1+1"})
    assert rev.status_code == 201

    # CSV export checks
    csv_res = client.get("/api/billing/export.csv?range=all&scope=entries")
    assert csv_res.status_code == 200
    assert "no-store" in (csv_res.headers.get("cache-control") or "").lower()
    raw_text = csv_res.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(raw_text)))
    # Header + 2 rows (reversal first)
    assert len(rows) == 3
    notes = [r[-1] for r in rows[1:]]
    assert all(n.startswith("[文本] ") for n in notes)
    # Legitimate negative amount stays numeric (no [文本] prefix)
    usd_vals = [r[8] for r in rows[1:]]
    assert "-15.00000000" in usd_vals

    # Cross-origin POST blocked by CSRF middleware (403)
    csrf_res = client.post(
        "/api/billing/projects",
        headers={"Origin": "https://evil.example.com", "Host": "testserver"},
        json={"display_name": "Evil"},
    )
    assert csrf_res.status_code == 403

    # Password lock enforces 401 on billing endpoints & export.csv
    pw_res = client.put("/api/settings", json={"panel_password": "secret123"})
    assert pw_res.status_code == 200
    assert client.get("/api/billing/overview").status_code == 401
    assert client.get("/api/billing/export.csv").status_code == 401

    assert client.post("/api/auth/login", json={"password": "secret123"}).status_code == 200
    assert client.get("/api/billing/overview").status_code == 200
    assert client.get("/api/billing/export.csv").status_code == 200


def test_refresh_live_quotes_appends_immutable_snapshots(billing_env, monkeypatch: pytest.MonkeyPatch):
    client, _ = billing_env
    from app import billing as billing_mod

    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # Record an earlier entry at historical FX 7.0 on 2026-12-01
    q_hist = client.post(
        "/api/billing/quotes",
        json={"base_asset": "USD", "quote_currency": "CNY", "rate": "7.0", "quoted_at": "2026-12-01T00:00:00Z"},
    )
    assert q_hist.status_code == 201

    e_old = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "op_cost",
            "asset_key": "USDT",
            "amount": "10",
            "occurred_at_utc": "2026-12-02T00:00:00Z",
        },
    )
    assert e_old.status_code == 201
    old_entry_id = e_old.json()["id"]
    assert Decimal(e_old.json()["amount_cny"]) == Decimal("70")

    monkeypatch.setattr(
        billing_mod,
        "_fetch_live_market_quotes",
        lambda: (
            [
                ("USD", "CNY", Decimal("6.6740"), "live:er-api"),
                ("BNB", "USD", Decimal("460.32"), "live:binance"),
                ("ETH", "USD", Decimal("1447.33"), "live:binance"),
                ("SOL", "USD", Decimal("61.11"), "live:binance"),
            ],
            [],
        ),
    )

    res = client.post("/api/billing/quotes/refresh")
    assert res.status_code == 201
    body = res.json()
    assert len(body["updated"]) == 4
    assert all(q["source"].startswith("live:") for q in body["updated"])

    ov = client.get("/api/billing/overview").json()
    assert ov["meta"]["fx_usdcny"] == "6.67400000"
    latest_map = {(q["base_asset"], q["quote_currency"]): Decimal(q["rate"]) for q in ov["quotes"]}
    assert latest_map[("USD", "CNY")] == Decimal("6.6740")
    assert latest_map[("BNB", "USD")] == Decimal("460.32")
    assert latest_map[("ETH", "USD")] == Decimal("1447.33")
    assert latest_map[("SOL", "USD")] == Decimal("61.11")

    # Earlier entry must remain immutable at 70 CNY
    old_row = next(e for e in ov["entries"] if e["id"] == old_entry_id)
    assert Decimal(old_row["amount_cny"]) == Decimal("70")

    # Upstream failure -> 502
    monkeypatch.setattr(billing_mod, "_fetch_live_market_quotes", lambda: ([], ["upstream error"]))
    fail_res = client.post("/api/billing/quotes/refresh")
    assert fail_res.status_code == 502


def test_standalone_account_assets_without_project(billing_env):
    client, _ = billing_env
    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # 1. Create two standalone account assets (project_id omitted / None)
    x_res = client.post(
        "/api/billing/valuations",
        json={
            "category": "X / Twitter",
            "scope_id": "x_blue_100",
            "label": "老蓝V账号",
            "effective_at": "2026-12-01T00:00:00Z",
            "quantity": "10",
            "unit_price": "12",
            "currency": "USD",
            "reason": "独立社媒资产",
        },
    )
    assert x_res.status_code == 201
    assert x_res.json()["project_id"] is None
    assert x_res.json()["category"] == "X / Twitter"
    assert Decimal(x_res.json()["value_usd"]) == Decimal("120")

    mail_res = client.post(
        "/api/billing/valuations",
        json={
            "category": "邮箱",
            "scope_id": "outlook_200",
            "label": "Outlook 邮箱",
            "effective_at": "2026-12-02T00:00:00Z",
            "quantity": "100",
            "unit_price": "0.5",
            "currency": "USD",
        },
    )
    assert mail_res.status_code == 201
    assert mail_res.json()["project_id"] is None
    assert Decimal(mail_res.json()["value_usd"]) == Decimal("50")

    # 2. Update price on x_blue_100 -> new revision supersedes old in valuations, kept in valuation_history
    x_upd = client.post(
        "/api/billing/valuations",
        json={
            "category": "X / Twitter",
            "scope_id": "x_blue_100",
            "label": "老蓝V账号",
            "effective_at": "2026-12-03T00:00:00Z",
            "quantity": "10",
            "unit_price": "15",
            "currency": "USD",
        },
    )
    assert x_upd.status_code == 201

    ov = client.get("/api/billing/overview").json()
    assert len(ov["valuations"]) == 2
    assert len(ov["valuation_history"]) == 3
    assert all(v["project_id"] is None for v in ov["valuations"])
    # 10 * 15 + 100 * 0.5 = 200 USD
    assert Decimal(ov["kpi"]["ending_valuation_usd"]) == Decimal("200")
    assert Decimal(ov["kpi"]["total_pnl_usd"]) == Decimal("200")

    # 3. Record income entry that atomically reduces standalone account asset stock
    sell = client.post(
        "/api/billing/entries",
        json={
            "project_id": proj_id,
            "kind": "income",
            "category": "account_sale",
            "asset_key": "USDT",
            "amount": "45",
            "occurred_at_utc": "2026-12-04T00:00:00Z",
            "reduce_scope_id": "x_blue_100",
            "reduce_quantity": "3",
        },
    )
    assert sell.status_code == 201

    ov2 = client.get("/api/billing/overview").json()
    x_latest = next(v for v in ov2["valuations"] if v["scope_id"] == "x_blue_100")
    assert x_latest["project_id"] is None
    assert x_latest["category"] == "X / Twitter"
    assert Decimal(x_latest["quantity"]) == Decimal("7")
    assert Decimal(x_latest["value_usd"]) == Decimal("105")
    # Remaining: 105 + 50 = 155 USD
    assert Decimal(ov2["kpi"]["ending_valuation_usd"]) == Decimal("155")


def test_stage1_codex_hardening_fixes(billing_env):
    client, _ = billing_env
    from app import database

    # 1. Crashed migration recovery (billing_valuations_old exists while main table empty)
    with database.get_conn() as conn:
        conn.execute(
            """
            INSERT INTO billing_valuations (
                project_id, category, scope_id, label, effective_at, revision,
                quantity, unit_price, currency, quote_id, value_usd, value_cny, status, reason, recorded_at
            ) VALUES (NULL, '推特', 'rec_batch', '恢复批', '2026-12-01T00:00:00Z', 1, '5', '2.00000000', 'USD', NULL, '10.00000000', '66.74000000', 'holding', 'test', '2026-12-01T00:00:00Z')
            """
        )
        conn.commit()
        conn.execute("ALTER TABLE billing_valuations RENAME TO billing_valuations_old")
        conn.execute(
            """
            CREATE TABLE billing_valuations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER REFERENCES billing_projects(id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT '',
                scope_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                effective_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                quantity TEXT NOT NULL,
                unit_price TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USD',
                quote_id INTEGER REFERENCES billing_quotes(id),
                value_usd TEXT NOT NULL,
                value_cny TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'holding',
                reason TEXT NOT NULL DEFAULT '',
                recorded_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    database.init_db()
    with database.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM billing_valuations").fetchone()[0] == 1
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='billing_valuations_old'").fetchone() is None

    # 2. Network auto-derivation + bool rejection + tiny ETH precision + entry_override FX isolation
    eth_p = client.post("/api/billing/projects", json={"display_name": "ETH 测试", "network": "ETH"})
    assert eth_p.status_code == 201
    assert eth_p.json()["gas_symbol"] == "ETH"
    pid = eth_p.json()["id"]

    # Boolean amount rejected (422)
    assert client.post(
        "/api/billing/entries",
        json={"project_id": pid, "kind": "op_cost", "asset_key": "USD", "amount": True},
    ).status_code == 422

    # Tiny ETH 0.000000001 preserved without truncating to 0.00000000
    tiny_gas = client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "gas",
            "asset_key": "ETH",
            "amount": "0.000000001",
            "unit_price_usd": "2000",
            "fx_usdcny": "9.0",
            "occurred_at_utc": "2026-12-01T12:00:00Z",
            "operation_id": "op_same_1",
        },
    )
    assert tiny_gas.status_code == 201
    assert tiny_gas.json()["amount_raw"] == "0.000000001"

    # Same operation_id + same payload -> idempotent return; different payload -> 409
    assert client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "gas",
            "asset_key": "ETH",
            "amount": "0.000000001",
            "occurred_at_utc": "2026-12-01T12:00:00Z",
            "operation_id": "op_same_1",
        },
    ).status_code == 201
    assert client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "gas",
            "asset_key": "ETH",
            "amount": "0.5",
            "occurred_at_utc": "2026-12-01T12:00:00Z",
            "operation_id": "op_same_1",
        },
    ).status_code == 409

    # Subsequent entry must NOT inherit previous entry's 9.0 FX override
    next_e = client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "op_cost",
            "asset_key": "USD",
            "amount": "10",
            "occurred_at_utc": "2026-12-02T00:00:00Z",
        },
    )
    assert next_e.status_code == 201
    assert Decimal(next_e.json()["amount_cny"]) < Decimal("80")

    # 3. Valuation validation & sell -> reverse restores inventory
    assert client.post(
        "/api/billing/valuations",
        json={"category": "推特", "scope_id": "bad_frac", "quantity": "1.5", "unit_price": "10"},
    ).status_code == 400
    assert client.post(
        "/api/billing/valuations",
        json={"category": "推特", "scope_id": "bad_sold", "quantity": "3", "unit_price": "10", "status": "sold"},
    ).status_code == 400

    val_ok = client.post(
        "/api/billing/valuations",
        json={"category": "推特", "scope_id": "tw_10", "label": "TW10", "effective_at": "2026-12-02T00:00:00Z", "quantity": "10", "unit_price": "5"},
    )
    assert val_ok.status_code == 201

    # Oversell blocked (400)
    assert client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "income",
            "asset_key": "USDT",
            "amount": "50",
            "occurred_at_utc": "2026-12-03T00:00:00Z",
            "reduce_scope_id": "tw_10",
            "reduce_standalone": True,
            "reduce_quantity": "11",
        },
    ).status_code == 400

    # Sell 4 -> quantity becomes 6 -> reverse sell -> quantity restored to 10!
    sell4 = client.post(
        "/api/billing/entries",
        json={
            "project_id": pid,
            "kind": "income",
            "asset_key": "USDT",
            "amount": "20",
            "occurred_at_utc": "2026-12-03T00:00:00Z",
            "reduce_scope_id": "tw_10",
            "reduce_standalone": True,
            "reduce_quantity": "4",
        },
    )
    assert sell4.status_code == 201
    sell_id = sell4.json()["id"]
    ov_filtered = client.get(f"/api/billing/overview?project_id={pid}").json()
    # all_projects keeps full selector even when project_id filter active
    assert len(ov_filtered["all_projects"]) >= 2
    ov_mid = client.get("/api/billing/overview").json()
    assert Decimal(next(v for v in ov_mid["valuations"] if v["scope_id"] == "tw_10")["quantity"]) == Decimal("6")

    rev_sell = client.post(f"/api/billing/entries/{sell_id}/reverse", json={"reason": "误录卖号"})
    assert rev_sell.status_code == 201
    ov_after = client.get("/api/billing/overview").json()
    assert Decimal(next(v for v in ov_after["valuations"] if v["scope_id"] == "tw_10")["quantity"]) == Decimal("10")


def test_stage2_rpc_gas_sync_and_security(billing_env, monkeypatch: pytest.MonkeyPatch):
    client, af_root = billing_env
    from app import billing_rpc

    # Create live quotes on 2026-12-01
    client.post("/api/billing/quotes", json={"base_asset": "USD", "quote_currency": "CNY", "rate": "6.674", "quoted_at": "2026-12-01T00:00:00Z", "source": "live:er-api"})
    client.post("/api/billing/quotes", json={"base_asset": "BNB", "quote_currency": "USD", "rate": "500", "quoted_at": "2026-12-01T00:00:00Z", "source": "live:binance"})
    client.post("/api/billing/quotes", json={"base_asset": "ETH", "quote_currency": "USD", "rate": "2000", "quoted_at": "2026-12-01T00:00:00Z", "source": "live:binance"})

    proj_id = client.get("/api/billing/overview").json()["projects"][0]["id"]

    # Create AF project CSV fixtures (accounts.csv + daily + invites) + non-whitelisted hash
    data_dir = af_root / "projects" / "DemoProject" / "data"
    (data_dir / "daily").mkdir(parents=True)
    (data_dir / "invites").mkdir(parents=True)
    tx1 = "0x" + "1" * 64
    tx2 = "0x" + "2" * 64
    tx_not_found = "0x" + "3" * 64
    tx_invite = "0x" + "4" * 64
    tx_ignored_col = "0x" + "5" * 64

    (data_dir / "accounts.csv").write_text(
        f"Index,WalletAddress,CheckInTxHash,FakeCol\n1,0xabc,{tx1},{tx_ignored_col}\n2,0xdef,{tx2},\n",
        encoding="utf-8",
    )
    (data_dir / "daily" / "daily_tasks_2026-12-06.csv").write_text(
        f"Index,TxHash\n3,{tx_not_found}\n4,{tx1}\n",
        encoding="utf-8",
    )
    (data_dir / "invites" / "invite_wallets.csv").write_text(
        f"Status,FundTxHash\nOK,{tx_invite}\n",
        encoding="utf-8",
    )

    rpc_calls: list[dict] = []

    class FakeResponse:
        def __init__(self, data, status_code=200):
            self._data = data
            self.status_code = status_code
            self.headers = {}
            self.content = b"{}"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("trust_env") is False
            assert kwargs.get("follow_redirects") is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _handle(self, url: str, body: dict):
            method = body["method"]
            params = body["params"]
            if method == "eth_chainId":
                if "base-rpc" in url:
                    return {"jsonrpc": "2.0", "id": body["id"], "result": hex(8453)}
                if "sepolia" in url:
                    return {"jsonrpc": "2.0", "id": body["id"], "result": hex(11155111)}
                return {"jsonrpc": "2.0", "id": body["id"], "result": hex(56)}
            if method == "eth_getTransactionReceipt":
                h = params[0].lower()
                if h == tx1:
                    return {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "transactionHash": tx1,
                            "blockNumber": "0x10",
                            "blockHash": "0x" + "a" * 64,
                            "from": "0x1111",
                            "gasUsed": hex(21000),
                            "effectiveGasPrice": hex(3_000_000_000),
                            "status": "0x1",
                        },
                    }
                if h == tx2:
                    return {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "transactionHash": tx2,
                            "blockNumber": "0x10",
                            "blockHash": "0x" + "a" * 64,
                            "from": "0x2222",
                            "gasUsed": hex(50000),
                            "effectiveGasPrice": hex(3_000_000_000),
                            "status": "0x0",
                        },
                    }
                if h == tx_invite:
                    # Base tx with l1Fee
                    return {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "transactionHash": tx_invite,
                            "blockNumber": "0x20",
                            "blockHash": "0x" + "b" * 64,
                            "from": "0x3333",
                            "gasUsed": hex(20000),
                            "effectiveGasPrice": hex(1_000_000_000),
                            "l1Fee": hex(5_000_000_000_000),
                            "type": "0x2",
                            "status": "0x1",
                        },
                    }
                return {"jsonrpc": "2.0", "id": body["id"], "result": None}
            if method == "eth_getBlockByNumber":
                bnum = params[0]
                if bnum == "0x10":
                    return {"jsonrpc": "2.0", "id": body["id"], "result": {"hash": "0x" + "a" * 64, "timestamp": hex(1796515200)}}
                return {"jsonrpc": "2.0", "id": body["id"], "result": {"hash": "0x" + "b" * 64, "timestamp": hex(1796518800)}}
            return {"jsonrpc": "2.0", "id": body["id"], "result": None}

        def post(self, url, json=None, headers=None):
            rpc_calls.append({"url": url, "json": json})
            if isinstance(json, list):
                return FakeResponse([self._handle(url, item) for item in json])
            return FakeResponse(self._handle(url, json))

    monkeypatch.setattr(billing_rpc.httpx, "Client", FakeClient)

    # 1. Verify /api/billing/rpc/chains endpoint
    chains_res = client.get("/api/billing/rpc/chains")
    assert chains_res.status_code == 200
    assert any(c["network"] == "BSC" for c in chains_res.json()["chains"])

    # 2. SSRF & Chain validation tests
    assert client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "SOL", "tx_hashes_text": tx1},
    ).status_code == 400
    assert client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "BSC", "tx_hashes_text": tx1, "custom_rpc_url": "http://rpc.example.com"},
    ).status_code == 400
    assert client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "BSC", "tx_hashes_text": tx1, "custom_rpc_url": "https://127.0.0.1/rpc"},
    ).status_code == 400

    # DNS private IP SSRF blocked
    monkeypatch.setattr(billing_rpc.socket, "getaddrinfo", lambda host, port, **kw: [(None, None, None, None, ("10.0.0.5", 443))])
    assert client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "BSC", "tx_hashes_text": tx1, "custom_rpc_url": "https://internal.evil.com"},
    ).status_code == 400

    # 3. Cursor pagination + scan whitelist (excludes invites by default, ignores FakeCol)
    s1 = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "scan", "network": "BSC", "max_txs": 1, "cursor": 0},
    )
    assert s1.status_code == 200
    d1 = s1.json()
    assert d1["total_candidates"] == 3  # tx1, tx2, tx_not_found (tx_invite excluded, tx_ignored_col ignored)
    assert d1["synced"] == 1
    assert d1["has_more"] is True
    assert d1["next_cursor"] == 0

    # Complete remaining pending txs using returned next_cursor
    s2 = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "scan", "network": "BSC", "max_txs": 10, "cursor": d1["next_cursor"]},
    )
    assert s2.status_code == 200
    d2 = s2.json()
    assert d2["already_synced"] == 1
    assert d2["synced"] == 1  # tx2 (reverted!)
    assert d2["not_found"] == 1  # tx_not_found
    assert d2["reverted_count"] == 1
    assert d2["has_more"] is False

    # Re-run with paste of already-synced tx1 & tx2 -> TRUE 0 RPC calls!
    rpc_calls.clear()
    zero_res = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "BSC", "tx_hashes_text": f"{tx1}\n{tx2}"},
    )
    assert zero_res.status_code == 200
    assert zero_res.json()["already_synced"] == 2
    assert len(rpc_calls) == 0

    # Reverse synced tx1 -> suppressed -> scan does NOT re-import tx1!
    ov_gas = client.get("/api/billing/overview").json()
    e_tx1 = next(e for e in ov_gas["entries"] if e["tx_id"] == tx1)
    assert e_tx1["source"] == "rpc_sync"
    assert e_tx1["status"] == "confirmed"
    assert Decimal(e_tx1["amount_usd"]) == Decimal("0")
    assert int(e_tx1["fee_wei"]) == 21000 * 3_000_000_000
    # Total BNB coin-denominated gas = tx1 (0.000063) + tx2 (0.00015) = 0.000213 BNB
    assert Decimal(ov_gas["kpi"]["gas_by_asset"]["BNB"]) == Decimal("0.000213")
    assert Decimal(ov_gas["projects"][0]["gas_by_asset"]["BNB"]) == Decimal("0.000213")
    assert client.post(f"/api/billing/entries/{e_tx1['id']}/reverse", json={}).status_code == 201

    ov_rev = client.get("/api/billing/overview").json()
    # After reversing tx1, remaining coin-denominated BNB gas = 0.00015 BNB
    assert Decimal(ov_rev["kpi"]["gas_by_asset"]["BNB"]) == Decimal("0.00015")

    res_after_rev = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "scan", "network": "BSC", "max_txs": 10},
    )
    assert res_after_rev.status_code == 200
    assert res_after_rev.json()["suppressed"] == 1
    assert res_after_rev.json()["synced"] == 0

    # 4. OP-Stack BASE l1Fee test (include_invites=True) + Sepolia testnet zero-USD test
    base_res = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "scan", "network": "BASE", "include_invites": True, "max_txs": 10},
    )
    assert base_res.status_code == 200
    ov_base = [e for e in client.get("/api/billing/overview").json()["entries"] if e["tx_id"] == tx_invite and e["network_id"] == "BASE"]
    assert len(ov_base) == 1
    expected_wei = 20000 * 1_000_000_000 + 5_000_000_000_000
    assert int(ov_base[0]["fee_wei"]) == expected_wei

    sep_res = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "paste", "network": "SEPOLIA", "tx_hashes_text": tx1},
    )
    assert sep_res.status_code == 200
    ov_sep_full = client.get("/api/billing/overview").json()
    ov_sep = [e for e in ov_sep_full["entries"] if e["tx_id"] == tx1 and e["network_id"] == "SEPOLIA"]
    assert ov_sep[0]["status"] == "testnet"
    assert Decimal(ov_sep[0]["amount_usd"]) == Decimal("0")
    assert Decimal(ov_sep_full["kpi"]["testnet_gas_by_asset"]["ETH"]) == Decimal("0.000063")

    # 5. Manual coin-denominated +Gas without unit_price_usd + GasTopUpTxHash CSV scanning
    manual_gas = client.post(
        "/api/billing/entries",
        json={"project_id": proj_id, "kind": "gas", "asset_key": "BNB", "amount": "0.025", "network_id": "BSC"},
    )
    assert manual_gas.status_code == 201
    assert manual_gas.json()["status"] == "confirmed"
    assert Decimal(manual_gas.json()["amount_usd"]) == Decimal("0")

    tx_topup = "0x" + "6" * 64
    (data_dir / "accounts.csv").write_text(
        f"Index,CheckInTxHash,GasTopUpTxHash\n1,{tx2},{tx_topup}\n",
        encoding="utf-8",
    )
    topup_scan = client.post(
        "/api/billing/gas/sync",
        json={"project_id": proj_id, "mode": "scan", "network": "BSC", "max_txs": 10},
    )
    assert topup_scan.status_code == 200
    assert topup_scan.json()["total_candidates"] == 4  # tx2, tx_topup, tx_not_found, tx1


def test_gas_type_classification_and_af_profile_detection(billing_env):
    client, af_root = billing_env
    from app import billing as billing_mod

    billing_mod._AF_DETECT_CACHE.clear()
    (af_root / "projects.yaml").write_text(
        """
timezone: "UTC"
tasks:
  - id: "MainnetBsc"
    name: "MainnetBsc"
    enabled: true
    type: "python"
    entry: "projects/MainnetBsc/main.py"
  - id: "TestnetDemo"
    name: "TestnetDemo"
    enabled: true
    type: "python"
    entry: "projects/TestnetDemo/main.py"
  - id: "OffchainDemo"
    name: "OffchainDemo"
    enabled: true
    type: "node"
    entry: "projects/OffchainDemo/index.js"
""".lstrip(),
        encoding="utf-8",
    )

    p_main = af_root / "projects" / "MainnetBsc"
    (p_main / "app").mkdir(parents=True)
    (p_main / "data").mkdir(parents=True)
    (p_main / "app" / "rpc.py").write_text("CHAIN_ID = 56\nMETHOD = 'eth_sendRawTransaction'\n", encoding="utf-8")
    (p_main / "data" / "accounts.csv").write_text("Index,CheckInTxHash\n1,0x" + "1" * 64 + "\n", encoding="utf-8")

    p_test = af_root / "projects" / "TestnetDemo"
    (p_test / "app").mkdir(parents=True)
    (p_test / "app" / "api.py").write_text("CHAIN_ID = 84532\nRPC = 'https://sepolia.base.org'\nMETHOD = 'eth_sendRawTransaction'\n", encoding="utf-8")

    p_off = af_root / "projects" / "OffchainDemo"
    (p_off / "app").mkdir(parents=True)
    (p_off / "app" / "task.js").write_text("fetch('https://api.example.com/checkin');\n", encoding="utf-8")

    ov = client.get("/api/billing/overview").json()
    by_key = {p["source_key"]: p for p in ov["projects"]}
    assert by_key["MainnetBsc"]["network"] == "BSC"
    assert by_key["MainnetBsc"]["gas_type"] == "mainnet"
    assert by_key["MainnetBsc"]["has_tx_table"] is True

    assert by_key["TestnetDemo"]["network"] == "BASE-SEPOLIA"
    assert by_key["TestnetDemo"]["gas_type"] == "testnet"
    assert by_key["TestnetDemo"]["has_tx_table"] is False

    assert by_key["OffchainDemo"]["network"] == "OFFCHAIN"
    assert by_key["OffchainDemo"]["gas_type"] == "none"
    assert by_key["OffchainDemo"]["has_tx_table"] is False


def test_auto_mainnet_gas_sync_and_scheduler_job(billing_env, monkeypatch):
    client, af_root = billing_env
    from app import billing as billing_mod
    from app import billing_rpc
    from app.scheduler import hub_scheduler

    billing_mod._AF_DETECT_CACHE.clear()
    billing_rpc._LAST_AUTO_GAS_SYNC.clear()
    tx_main = "0x" + "9" * 64
    tx_test = "0x" + "8" * 64

    (af_root / "projects.yaml").write_text(
        """
timezone: "UTC"
tasks:
  - id: "RealMainnet"
    name: "RealMainnet"
    enabled: true
    type: "python"
    entry: "projects/RealMainnet/main.py"
  - id: "TestnetFree"
    name: "TestnetFree"
    enabled: true
    type: "python"
    entry: "projects/TestnetFree/main.py"
  - id: "OffchainZero"
    name: "OffchainZero"
    enabled: true
    type: "node"
    entry: "projects/OffchainZero/index.js"
""".lstrip(),
        encoding="utf-8",
    )

    p_main = af_root / "projects" / "RealMainnet"
    (p_main / "app").mkdir(parents=True)
    (p_main / "data").mkdir(parents=True)
    (p_main / "app" / "rpc.py").write_text("CHAIN_ID = 56\neth_sendRawTransaction\n", encoding="utf-8")
    (p_main / "data" / "accounts.csv").write_text(f"Index,CheckInTxHash\n1,{tx_main}\n", encoding="utf-8")

    # Even if TestnetFree happens to record a TxHash CSV, auto mainnet sync must skip it!
    p_test = af_root / "projects" / "TestnetFree"
    (p_test / "app").mkdir(parents=True)
    (p_test / "data").mkdir(parents=True)
    (p_test / "app" / "api.py").write_text(
        "CHAIN_ID = 84532\nRPC = 'https://sepolia.base.org'\neth_sendRawTransaction\n",
        encoding="utf-8",
    )
    (p_test / "data" / "accounts.csv").write_text(f"Index,CheckInTxHash\n1,{tx_test}\n", encoding="utf-8")

    p_off = af_root / "projects" / "OffchainZero"
    (p_off / "app").mkdir(parents=True)
    (p_off / "app" / "task.js").write_text("fetch('https://api.example.com');\n", encoding="utf-8")

    class FakeResp:
        def __init__(self, data):
            self._data = data
            self.status_code = 200
            self.headers = {}
            self.content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    rpc_calls: list[str] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("trust_env") is False
            assert kwargs.get("follow_redirects") is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _handle(self, body: dict):
            m = body["method"]
            rpc_calls.append(m)
            if m == "eth_chainId":
                return {"jsonrpc": "2.0", "id": body["id"], "result": hex(56)}
            if m == "eth_getTransactionReceipt":
                h = body["params"][0].lower()
                assert h == tx_main
                return {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "transactionHash": tx_main,
                        "blockNumber": "0x10",
                        "blockHash": "0x" + "c" * 64,
                        "from": "0x1234",
                        "gasUsed": hex(21000),
                        "effectiveGasPrice": hex(2_000_000_000),
                        "status": "0x1",
                    },
                }
            if m == "eth_getBlockByNumber":
                return {"jsonrpc": "2.0", "id": body["id"], "result": {"hash": "0x" + "c" * 64, "timestamp": hex(1796515200)}}
            return {"jsonrpc": "2.0", "id": body["id"], "result": None}

        def post(self, url, json=None, headers=None):
            if isinstance(json, list):
                return FakeResp([self._handle(item) for item in json])
            return FakeResp(self._handle(json))

    monkeypatch.setattr(billing_rpc.httpx, "Client", FakeClient)

    res = client.post("/api/billing/gas/sync-all")
    assert res.status_code == 200
    body = res.json()
    assert body["trigger"] == "manual"
    assert body["projects_checked"] == 1
    assert body["total_synced"] == 1
    assert body["per_project"][0]["display_name"] == "RealMainnet"

    ov = client.get("/api/billing/overview").json()
    ags = ov["meta"]["auto_gas_sync"]
    assert ags["enabled"] is False
    assert hub_scheduler.scheduler.get_job("sys_billing_gas_sync") is None
    assert ags["interval_minutes"] == 720
    assert ags["last_run"]["projects_checked"] == 1
    assert ags["last_run"]["total_synced"] == 1
    assert len([e for e in ov["entries"] if e["tx_id"] == tx_main]) == 1
    assert len([e for e in ov["entries"] if e["tx_id"] == tx_test]) == 0

    # Second run finds tx_main already synced -> 0 RPC calls!
    rpc_calls.clear()
    res2 = client.post("/api/billing/gas/sync-all")
    assert res2.status_code == 200
    assert res2.json()["total_synced"] == 0
    assert res2.json()["total_already_synced"] == 1
    assert len(rpc_calls) == 0

    # Verify scheduler job toggle & settings update (opt-in)
    assert client.put(
        "/api/settings",
        json={"billing_auto_gas_sync_enabled": True, "billing_auto_gas_sync_minutes": "60"},
    ).status_code == 200
    assert hub_scheduler.scheduler.get_job("sys_billing_gas_sync") is not None
    assert client.get("/api/billing/overview").json()["meta"]["auto_gas_sync"]["enabled"] is True

    assert client.put(
        "/api/settings",
        json={"billing_auto_gas_sync_enabled": False},
    ).status_code == 200
    assert hub_scheduler.scheduler.get_job("sys_billing_gas_sync") is None

    assert client.put(
        "/api/settings",
        json={"billing_auto_gas_sync_enabled": True, "billing_auto_gas_sync_minutes": "0"},
    ).status_code == 200
    assert hub_scheduler.scheduler.get_job("sys_billing_gas_sync") is None


def test_atomic_layout_billing_detection_and_rpc_scan(billing_env, monkeypatch):
    client, af_root = billing_env
    from app import billing as billing_mod
    from app import billing_rpc

    billing_mod._AF_DETECT_CACHE.clear()
    tx_atomic = "0x" + "7" * 64
    (af_root / "projects.yaml").unlink(missing_ok=True)
    (af_root / "current" / "projects" / "AtomicMainnet" / "app").mkdir(parents=True)
    (af_root / "shared" / "projects" / "AtomicMainnet" / "data").mkdir(parents=True)
    (af_root / "current" / "projects.yaml").write_text(
        'timezone: "UTC"\ntasks:\n  - id: "AtomicMainnet"\n    name: "AtomicMainnet"\n'
        '    enabled: true\n    type: "python"\n    entry: "projects/AtomicMainnet/main.py"\n',
        encoding="utf-8",
    )
    (af_root / "current" / "projects" / "AtomicMainnet" / "app" / "chain.py").write_text(
        "CHAIN_ID = 56\neth_sendRawTransaction\n",
        encoding="utf-8",
    )
    (af_root / "shared" / "projects" / "AtomicMainnet" / "data" / "accounts.csv").write_text(
        f"Index,CheckInTxHash\n1,{tx_atomic}\n",
        encoding="utf-8",
    )

    net, sym, has_tx = billing_mod._detect_af_project_profile("AtomicMainnet")
    assert (net, sym, has_tx) == ("BSC", "BNB", True)

    class FakeResp:
        def __init__(self, data):
            self._data = data
            self.status_code = 200
            self.headers = {}
            self.content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _handle(self, body):
            m = body["method"]
            if m == "eth_chainId":
                return {"jsonrpc": "2.0", "id": body["id"], "result": hex(56)}
            if m == "eth_getTransactionReceipt":
                return {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "transactionHash": tx_atomic,
                        "blockNumber": "0x20",
                        "blockHash": "0x" + "e" * 64,
                        "from": "0x1234",
                        "gasUsed": hex(21000),
                        "effectiveGasPrice": hex(1_000_000_000),
                        "status": "0x1",
                    },
                }
            if m == "eth_getBlockByNumber":
                return {"jsonrpc": "2.0", "id": body["id"], "result": {"hash": "0x" + "e" * 64, "timestamp": hex(1796515200)}}
            return {"jsonrpc": "2.0", "id": body["id"], "result": None}

        def post(self, url, json=None, headers=None):
            if isinstance(json, list):
                return FakeResp([self._handle(x) for x in json])
            return FakeResp(self._handle(json))

    monkeypatch.setattr(billing_rpc.httpx, "Client", FakeClient)
    res = client.post("/api/billing/gas/sync-all")
    assert res.status_code == 200
    assert res.json()["projects_checked"] == 1
    assert res.json()["total_synced"] == 1


def test_auto_gas_sync_advances_cursor_past_empty_batch(billing_env, monkeypatch):
    client, af_root = billing_env
    from app import billing as billing_mod
    from app import billing_rpc

    billing_mod._AF_DETECT_CACHE.clear()
    tx_missing = "0x" + "a" * 64
    tx_valid = "0x" + "b" * 64
    (af_root / "projects.yaml").write_text(
        'timezone: "UTC"\ntasks:\n  - id: "CursorProj"\n    name: "CursorProj"\n'
        '    enabled: true\n    type: "python"\n    entry: "projects/CursorProj/main.py"\n',
        encoding="utf-8",
    )
    pdir = af_root / "projects" / "CursorProj"
    (pdir / "app").mkdir(parents=True)
    (pdir / "data").mkdir(parents=True)
    (pdir / "app" / "chain.py").write_text("CHAIN_ID = 56\neth_sendRawTransaction\n", encoding="utf-8")
    (pdir / "data" / "accounts.csv").write_text(
        f"Index,CheckInTxHash\n1,{tx_missing}\n2,{tx_valid}\n",
        encoding="utf-8",
    )

    class FakeResp:
        def __init__(self, data):
            self._data = data
            self.status_code = 200
            self.headers = {}
            self.content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _handle(self, body):
            m = body["method"]
            if m == "eth_chainId":
                return {"jsonrpc": "2.0", "id": body["id"], "result": hex(56)}
            if m == "eth_getTransactionReceipt":
                h = body["params"][0].lower()
                if h == tx_missing:
                    return {"jsonrpc": "2.0", "id": body["id"], "result": None}
                return {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "transactionHash": tx_valid,
                        "blockNumber": "0x21",
                        "blockHash": "0x" + "f" * 64,
                        "from": "0x1234",
                        "gasUsed": hex(21000),
                        "effectiveGasPrice": hex(1_000_000_000),
                        "status": "0x1",
                    },
                }
            if m == "eth_getBlockByNumber":
                return {"jsonrpc": "2.0", "id": body["id"], "result": {"hash": "0x" + "f" * 64, "timestamp": hex(1796515200)}}
            return {"jsonrpc": "2.0", "id": body["id"], "result": None}

        def post(self, url, json=None, headers=None):
            if isinstance(json, list):
                return FakeResp([self._handle(x) for x in json])
            return FakeResp(self._handle(json))

    monkeypatch.setattr(billing_rpc.httpx, "Client", FakeClient)
    summary = billing_rpc.sync_all_mainnet_projects_gas(max_batches_per_project=3, max_txs_per_batch=1, trigger="manual")
    assert summary["total_not_found"] == 1
    assert summary["total_synced"] == 1
