from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from app import config

DEFAULT_SETTINGS: dict[str, str] = {
    "panel_url": "",
    "panel_password": "",
    "auto_git_sync_minutes": "0",
    "daily_report_enabled": "true",
    "daily_report_time": "21:00",
    "notify_on_auth_expired": "true",
    "notify_on_failure": "true",
    "bark_url": "",
    "feishu_webhook": "",
    "wecom_webhook": "",
    "dingtalk_webhook": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "custom_webhook": "",
    "log_retention_days": "14",
    "billing_display_currency": "USD",
    "billing_default_fx_usdcny": "6.6740",
    "billing_auto_gas_sync_enabled": "false",
    "billing_auto_gas_sync_minutes": "720",
}


def init_db() -> None:
    config.ensure_directories()
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '默认',
                mode TEXT NOT NULL DEFAULT 'cron',
                cron_expr TEXT NOT NULL DEFAULT '0 9 * * *',
                enabled INTEGER NOT NULL DEFAULT 1,
                archived INTEGER NOT NULL DEFAULT 0,
                workdir TEXT NOT NULL,
                command TEXT NOT NULL,
                timeout_seconds INTEGER NOT NULL DEFAULT 600,
                git_repo_url TEXT NOT NULL DEFAULT '',
                git_branch TEXT NOT NULL DEFAULT 'main',
                git_root TEXT NOT NULL DEFAULT '',
                post_sync_command TEXT NOT NULL DEFAULT '',
                auto_sync_before_run INTEGER NOT NULL DEFAULT 0,
                auth_expired_exit_code INTEGER NOT NULL DEFAULT 41,
                auth_expired_pattern TEXT NOT NULL DEFAULT '',
                secrets_json TEXT NOT NULL DEFAULT '{}',
                auth_file_path TEXT NOT NULL DEFAULT '',
                auth_file_content TEXT NOT NULL DEFAULT '',
                relogin_command TEXT NOT NULL DEFAULT '',
                qr_image_path TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT 'idle',
                last_run_at TEXT,
                last_duration_ms INTEGER,
                last_summary TEXT NOT NULL DEFAULT '',
                last_sync_at TEXT,
                last_sync_status TEXT NOT NULL DEFAULT '',
                auth_updated_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL,
                trigger_type TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_ms INTEGER,
                exit_code INTEGER,
                summary TEXT NOT NULL DEFAULT '',
                log_path TEXT NOT NULL DEFAULT '',
                log_tail TEXT NOT NULL DEFAULT '',
                run_date TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_runs_project_started
                ON runs(project_id, started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_runs_date
                ON runs(run_date DESC);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS billing_projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_kind TEXT NOT NULL DEFAULT 'manual',
                instance_id TEXT NOT NULL DEFAULT 'local',
                source_key TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL,
                network TEXT NOT NULL DEFAULT 'BSC',
                gas_symbol TEXT NOT NULL DEFAULT 'BNB',
                stage TEXT NOT NULL DEFAULT 'farming',
                note TEXT NOT NULL DEFAULT '',
                archived_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_projects_af
                ON billing_projects(instance_id, source_key)
                WHERE source_kind = 'af' AND source_key != '';

            CREATE TABLE IF NOT EXISTS billing_quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                base_asset TEXT NOT NULL,
                quote_currency TEXT NOT NULL,
                rate TEXT NOT NULL,
                quoted_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                recorded_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_billing_quotes_lookup
                ON billing_quotes(base_asset, quote_currency, quoted_at DESC, id DESC);

            CREATE TABLE IF NOT EXISTS billing_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES billing_projects(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                occurred_at_utc TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                asset_key TEXT NOT NULL,
                amount_raw TEXT NOT NULL,
                decimals INTEGER NOT NULL DEFAULT 8,
                price_quote_id INTEGER REFERENCES billing_quotes(id),
                fx_quote_id INTEGER REFERENCES billing_quotes(id),
                amount_usd TEXT NOT NULL,
                amount_cny TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'confirmed',
                network_id TEXT NOT NULL DEFAULT '',
                tx_id TEXT NOT NULL DEFAULT '',
                operation_id TEXT NOT NULL UNIQUE,
                reverses_id INTEGER REFERENCES billing_entries(id),
                is_reversed INTEGER NOT NULL DEFAULT 0,
                fee_wei TEXT NOT NULL DEFAULT '',
                block_hash TEXT NOT NULL DEFAULT '',
                from_address TEXT NOT NULL DEFAULT '',
                exec_status TEXT NOT NULL DEFAULT '',
                linked_val_project_id INTEGER,
                linked_val_scope TEXT NOT NULL DEFAULT '',
                linked_val_delta_qty TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT ''
            );

            CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_entries_gas_tx
                ON billing_entries(network_id, tx_id)
                WHERE kind = 'gas' AND reverses_id IS NULL AND is_reversed = 0 AND tx_id != '' AND network_id != '';

            CREATE UNIQUE INDEX IF NOT EXISTS uq_billing_entries_reverses_id
                ON billing_entries(reverses_id)
                WHERE reverses_id IS NOT NULL;

            CREATE TABLE IF NOT EXISTS billing_tx_suppressions (
                network_id TEXT NOT NULL,
                tx_id TEXT NOT NULL,
                suppressed_at TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (network_id, tx_id)
            );

            CREATE INDEX IF NOT EXISTS idx_billing_entries_proj_time
                ON billing_entries(project_id, occurred_at_utc DESC, id DESC);

            CREATE INDEX IF NOT EXISTS idx_billing_entries_time
                ON billing_entries(occurred_at_utc DESC, id DESC);

            CREATE TABLE IF NOT EXISTS billing_valuations (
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
            );

            CREATE INDEX IF NOT EXISTS idx_billing_valuations_scope
                ON billing_valuations(scope_id, effective_at DESC, revision DESC, id DESC);
            """
        )
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
            )
        quote_count = conn.execute("SELECT COUNT(*) FROM billing_quotes").fetchone()[0]
        if quote_count == 0:
            now_utc = config.local_now_iso()
            seed_quotes = (
                ("USD", "CNY", "6.67400000"),
                ("BNB", "USD", "460.32000000"),
                ("ETH", "USD", "1447.33000000"),
                ("SOL", "USD", "61.11000000"),
                ("USDT", "USD", "1.00000000"),
                ("USDC", "USD", "1.00000000"),
                ("USD", "USD", "1.00000000"),
            )
            for base_asset, quote_curr, rate in seed_quotes:
                conn.execute(
                    """
                    INSERT INTO billing_quotes
                        (base_asset, quote_currency, rate, quoted_at, source, recorded_at)
                    VALUES (?, ?, ?, ?, 'default', ?)
                    """,
                    (base_asset, quote_curr, rate, "1970-01-01T00:00:00Z", now_utc),
                )
        conn.commit()

        # 增量补齐 billing_entries 阶段2/冲销联动扩展列
        entry_cols = {r["name"] for r in conn.execute("PRAGMA table_info(billing_entries)").fetchall()}
        extra_entry_cols = (
            ("fee_wei", "TEXT NOT NULL DEFAULT ''"),
            ("block_hash", "TEXT NOT NULL DEFAULT ''"),
            ("from_address", "TEXT NOT NULL DEFAULT ''"),
            ("exec_status", "TEXT NOT NULL DEFAULT ''"),
            ("linked_val_project_id", "INTEGER"),
            ("linked_val_scope", "TEXT NOT NULL DEFAULT ''"),
            ("linked_val_delta_qty", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_ddl in extra_entry_cols:
            if col_name not in entry_cols:
                conn.execute(f"ALTER TABLE billing_entries ADD COLUMN {col_name} {col_ddl}")
        conn.commit()

        # 原子迁移旧版 billing_valuations（支持 project_id 可空、category 与异常中断恢复）
        has_old_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='billing_valuations_old'"
        ).fetchone() is not None
        val_cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(billing_valuations)").fetchall()}
        need_val_migrate = (
            has_old_tbl
            or ("project_id" in val_cols and int(val_cols["project_id"]["notnull"] or 0) == 1)
            or ("category" not in val_cols)
        )
        if need_val_migrate:
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF;")
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur_cnt = int(conn.execute("SELECT COUNT(*) FROM billing_valuations").fetchone()[0] or 0)
                if has_old_tbl and cur_cnt == 0:
                    old_cols = {r["name"] for r in conn.execute("PRAGMA table_info(billing_valuations_old)").fetchall()}
                    old_cnt = int(conn.execute("SELECT COUNT(*) FROM billing_valuations_old").fetchone()[0] or 0)
                    cat_expr = "category" if "category" in old_cols else "''"
                    conn.execute(
                        f"""
                        INSERT INTO billing_valuations (
                            id, project_id, category, scope_id, label, effective_at, revision,
                            quantity, unit_price, currency, quote_id,
                            value_usd, value_cny, status, reason, recorded_at
                        )
                        SELECT
                            id, project_id, {cat_expr}, scope_id, label, effective_at, revision,
                            quantity, unit_price, currency, quote_id,
                            value_usd, value_cny, status, reason, recorded_at
                        FROM billing_valuations_old
                        """
                    )
                    new_cnt = int(conn.execute("SELECT COUNT(*) FROM billing_valuations").fetchone()[0] or 0)
                    if new_cnt != old_cnt:
                        raise RuntimeError(f"billing_valuations 恢复行数不一致: {new_cnt} != {old_cnt}")
                    conn.execute("DROP TABLE billing_valuations_old;")
                elif (
                    ("project_id" in val_cols and int(val_cols["project_id"]["notnull"] or 0) == 1)
                    or ("category" not in val_cols)
                ):
                    if has_old_tbl:
                        raise RuntimeError("存在未清理的 billing_valuations_old 且主表非空，中止迁移")
                    has_cat = "category" in val_cols
                    cat_expr = "category" if has_cat else "''"
                    old_cnt = int(conn.execute("SELECT COUNT(*) FROM billing_valuations").fetchone()[0] or 0)
                    conn.execute("ALTER TABLE billing_valuations RENAME TO billing_valuations_old;")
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
                    conn.execute(
                        f"""
                        INSERT INTO billing_valuations (
                            id, project_id, category, scope_id, label, effective_at, revision,
                            quantity, unit_price, currency, quote_id,
                            value_usd, value_cny, status, reason, recorded_at
                        )
                        SELECT
                            id, project_id, {cat_expr}, scope_id, label, effective_at, revision,
                            quantity, unit_price, currency, quote_id,
                            value_usd, value_cny, status, reason, recorded_at
                        FROM billing_valuations_old
                        """
                    )
                    new_cnt = int(conn.execute("SELECT COUNT(*) FROM billing_valuations").fetchone()[0] or 0)
                    if new_cnt != old_cnt:
                        raise RuntimeError(f"billing_valuations 迁移行数不一致: {new_cnt} != {old_cnt}")
                    fk_bad = conn.execute("PRAGMA foreign_key_check(billing_valuations)").fetchall()
                    if fk_bad:
                        raise RuntimeError(f"billing_valuations 外键校验失败: {len(fk_bad)} 条")
                    conn.execute("DROP TABLE billing_valuations_old;")
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_billing_valuations_scope
                            ON billing_valuations(scope_id, effective_at DESC, revision DESC, id DESC)
                        """
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON;")

    if config.DB_PATH.exists():
        try:
            os.chmod(config.DB_PATH, 0o600)
        except OSError:
            pass


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
    finally:
        conn.close()


def row_to_project(row: sqlite3.Row, include_secret_values: bool = False) -> dict[str, Any]:
    data = dict(row)
    data["enabled"] = bool(data["enabled"])
    data["archived"] = bool(data["archived"])
    data["auto_sync_before_run"] = bool(data["auto_sync_before_run"])

    raw_secrets = data.pop("secrets_json", "{}") or "{}"
    try:
        secrets = json.loads(raw_secrets)
        if not isinstance(secrets, dict):
            secrets = {}
    except json.JSONDecodeError:
        secrets = {}

    data["secret_keys"] = list(secrets.keys())
    data["has_auth_file"] = bool(data.get("auth_file_path") and data.get("auth_file_content"))
    if include_secret_values:
        data["secrets"] = secrets
    else:
        data["secrets"] = {k: "••••••••" if v else "" for k, v in secrets.items()}
        if data.get("auth_file_content"):
            data["auth_file_content"] = "••••••••"
    return data


def list_projects(
    include_archived: bool = False, include_secret_values: bool = False
) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if include_archived:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY archived ASC, id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM projects WHERE archived = 0 ORDER BY id ASC"
            ).fetchall()
    return [row_to_project(r, include_secret_values=include_secret_values) for r in rows]


def get_project(
    project_id: int, include_secret_values: bool = False
) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    if not row:
        return None
    return row_to_project(row, include_secret_values=include_secret_values)


def create_project(payload: dict[str, Any]) -> dict[str, Any]:
    now = config.local_now_iso()
    secrets = payload.get("secrets") or {}
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO projects (
                name, description, category, mode, cron_expr, enabled, archived,
                workdir, command, timeout_seconds,
                git_repo_url, git_branch, git_root, post_sync_command, auto_sync_before_run,
                auth_expired_exit_code, auth_expired_pattern,
                secrets_json, auth_file_path, auth_file_content,
                relogin_command, qr_image_path,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["name"].strip(),
                payload.get("description", "").strip(),
                payload.get("category", "默认").strip() or "默认",
                payload.get("mode", "cron"),
                payload.get("cron_expr", "0 9 * * *").strip(),
                1 if payload.get("enabled", True) else 0,
                payload["workdir"].strip(),
                payload["command"].strip(),
                int(payload.get("timeout_seconds", 600)),
                payload.get("git_repo_url", "").strip(),
                payload.get("git_branch", "main").strip() or "main",
                payload.get("git_root", "").strip(),
                payload.get("post_sync_command", "").strip(),
                1 if payload.get("auto_sync_before_run", False) else 0,
                int(payload.get("auth_expired_exit_code", config.DEFAULT_AUTH_EXPIRED_EXIT_CODE)),
                payload.get("auth_expired_pattern", "").strip(),
                json.dumps(secrets, ensure_ascii=False),
                payload.get("auth_file_path", "").strip(),
                payload.get("auth_file_content", ""),
                payload.get("relogin_command", "").strip(),
                payload.get("qr_image_path", "").strip(),
                now,
                now,
            ),
        )
        conn.commit()
        project_id = int(cur.lastrowid)
    created = get_project(project_id)
    assert created is not None
    return created


def update_project(project_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    existing = get_project(project_id, include_secret_values=True)
    if not existing:
        return None

    allowed_columns = {
        "name",
        "description",
        "category",
        "mode",
        "cron_expr",
        "enabled",
        "archived",
        "workdir",
        "command",
        "timeout_seconds",
        "git_repo_url",
        "git_branch",
        "git_root",
        "post_sync_command",
        "auto_sync_before_run",
        "auth_expired_exit_code",
        "auth_expired_pattern",
        "auth_file_path",
        "auth_file_content",
        "relogin_command",
        "qr_image_path",
        "last_status",
        "last_run_at",
        "last_duration_ms",
        "last_summary",
        "last_sync_at",
        "last_sync_status",
        "auth_updated_at",
    }

    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k == "secrets" and isinstance(v, dict):
            updates["secrets_json"] = json.dumps(v, ensure_ascii=False)
        elif k in allowed_columns:
            if k in {"enabled", "archived", "auto_sync_before_run"}:
                updates[k] = 1 if v else 0
            elif isinstance(v, str) and k not in {"auth_file_content", "last_summary", "last_sync_status"}:
                updates[k] = v.strip()
            else:
                updates[k] = v

    if not updates:
        return get_project(project_id)

    updates["updated_at"] = config.local_now_iso()
    assignments = ", ".join(f"{col} = ?" for col in updates.keys())
    values = list(updates.values()) + [project_id]

    with get_conn() as conn:
        conn.execute(f"UPDATE projects SET {assignments} WHERE id = ?", values)
        conn.commit()
    return get_project(project_id)


def delete_project(project_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        return cur.rowcount > 0


def create_run(
    project_id: int, trigger_type: str, log_path: str
) -> dict[str, Any]:
    now = config.local_now_iso()
    today = config.local_today_str()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO runs (
                project_id, trigger_type, status, started_at, log_path, run_date
            ) VALUES (?, ?, 'running', ?, ?, ?)
            """,
            (project_id, trigger_type, now, log_path, today),
        )
        conn.commit()
        run_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    assert row is not None
    return dict(row)


def finish_run(
    run_id: int,
    status: str,
    exit_code: int | None,
    duration_ms: int,
    summary: str,
    log_tail: str,
) -> dict[str, Any] | None:
    now = config.local_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE runs
            SET status = ?, finished_at = ?, duration_ms = ?,
                exit_code = ?, summary = ?, log_tail = ?
            WHERE id = ?
            """,
            (status, now, duration_ms, exit_code, summary, log_tail, run_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    return dict(row) if row else None


def list_runs(
    project_id: int | None = None,
    run_date: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = """
        SELECT r.*, p.name AS project_name, p.category AS project_category
        FROM runs r
        JOIN projects p ON p.id = r.project_id
        WHERE 1=1
    """
    params: list[Any] = []
    if project_id is not None:
        query += " AND r.project_id = ?"
        params.append(project_id)
    if run_date:
        query += " AND r.run_date = ?"
        params.append(run_date)
    query += " ORDER BY r.id DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT r.*, p.name AS project_name
            FROM runs r
            JOIN projects p ON p.id = r.project_id
            WHERE r.id = ?
            """,
            (run_id,),
        ).fetchone()
    return dict(row) if row else None


def get_daily_stats(target_date: str) -> dict[str, Any]:
    """Return per-project and aggregate stats for a specific YYYY-MM-DD date."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                project_id,
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_runs,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_runs,
                SUM(CASE WHEN status = 'auth_expired' THEN 1 ELSE 0 END) AS auth_expired_runs,
                SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running_runs,
                MAX(started_at) AS latest_started_at
            FROM runs
            WHERE run_date = ?
            GROUP BY project_id
            """,
            (target_date,),
        ).fetchall()
    by_project = {int(r["project_id"]): dict(r) for r in rows}
    return {
        "date": target_date,
        "by_project": by_project,
        "total_runs": sum(v["total_runs"] for v in by_project.values()),
        "success_runs": sum(v["success_runs"] for v in by_project.values()),
        "failed_runs": sum(v["failed_runs"] for v in by_project.values()),
        "auth_expired_runs": sum(v["auth_expired_runs"] for v in by_project.values()),
    }


def get_settings() -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    result = dict(DEFAULT_SETTINGS)
    for r in rows:
        result[r["key"]] = r["value"]
    return result


def update_settings(updates: dict[str, Any]) -> dict[str, str]:
    with get_conn() as conn:
        for k, v in updates.items():
            if k in DEFAULT_SETTINGS:
                if isinstance(v, bool):
                    val = "true" if v else "false"
                else:
                    val = str(v)
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, val),
                )
        conn.commit()
    return get_settings()


def mark_stale_runs_cancelled() -> None:
    """Clean up runs left in 'running' state after an unexpected hub restart."""
    now = config.local_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE runs
            SET status = 'cancelled', finished_at = ?, summary = '中控台重启导致任务中断'
            WHERE status = 'running'
            """,
            (now,),
        )
        conn.execute(
            """
            UPDATE projects
            SET last_status = 'stopped'
            WHERE last_status = 'running'
            """
        )
        conn.commit()
