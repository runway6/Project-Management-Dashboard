from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app import config, database, git_sync, notifier
from app.runner import cleanup_old_logs, runner


class HubScheduler:
    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler(timezone=config.local_now().tzinfo)
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self.scheduler.start()
        self._started = True
        await self.reload_all_projects()
        self.reload_system_jobs()

    async def shutdown(self) -> None:
        await runner.stop_all()
        if self._started:
            self.scheduler.shutdown(wait=False)
            self._started = False

    def _job_id(self, project_id: int) -> str:
        return f"project_{project_id}"

    async def _run_scheduled_project(self, project_id: int) -> None:
        await runner.run_once(project_id, trigger_type="cron")

    async def _run_auto_gas_sync(self) -> None:
        try:
            from app import billing_rpc

            await asyncio.to_thread(billing_rpc.sync_all_mainnet_projects_gas, trigger="auto")
        except Exception:
            pass

    async def reload_project(self, project_id: int) -> None:
        job_id = self._job_id(project_id)
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

        project = database.get_project(project_id)
        if not project or not project["enabled"] or project["archived"]:
            if runner.is_running(project_id):
                await runner.stop_project(project_id)
            return

        if project["mode"] == "cron":
            cron_expr = (project.get("cron_expr") or "").strip()
            if cron_expr:
                trigger = CronTrigger.from_crontab(
                    cron_expr, timezone=config.local_now().tzinfo
                )
                self.scheduler.add_job(
                    self._run_scheduled_project,
                    trigger=trigger,
                    id=job_id,
                    args=[project_id],
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=300,
                )
        elif project["mode"] == "daemon":
            if not runner.is_running(project_id):
                await runner.start_daemon(project_id)

    async def remove_project(self, project_id: int) -> None:
        job_id = self._job_id(project_id)
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
        await runner.stop_project(project_id)

    async def reload_all_projects(self) -> None:
        projects = database.list_projects(include_archived=False)
        for p in projects:
            try:
                await self.reload_project(p["id"])
            except Exception:
                pass

    def reload_system_jobs(self) -> None:
        settings = database.get_settings()
        tz = config.local_now().tzinfo

        # 1. Daily summary report job
        for jid in ("sys_daily_report", "sys_git_sync", "sys_log_cleanup", "sys_billing_gas_sync"):
            if self.scheduler.get_job(jid):
                self.scheduler.remove_job(jid)

        if settings.get("daily_report_enabled") == "true":
            report_time = (settings.get("daily_report_time") or "21:00").strip()
            parts = report_time.split(":")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                hour, minute = int(parts[0]) % 24, int(parts[1]) % 60
                self.scheduler.add_job(
                    notifier.send_daily_report,
                    trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
                    id="sys_daily_report",
                    replace_existing=True,
                    coalesce=True,
                )

        # 2. Periodic auto git sync
        try:
            sync_mins = int(settings.get("auto_git_sync_minutes") or "0")
        except ValueError:
            sync_mins = 0
        if sync_mins > 0:
            self.scheduler.add_job(
                git_sync.sync_all_git_projects,
                trigger=IntervalTrigger(minutes=sync_mins, timezone=tz),
                id="sys_git_sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )

        # 3. Daily log cleanup at 03:30
        try:
            retention = int(settings.get("log_retention_days") or "14")
        except ValueError:
            retention = 14
        self.scheduler.add_job(
            lambda: cleanup_old_logs(retention),
            trigger=CronTrigger(hour=3, minute=30, timezone=tz),
            id="sys_log_cleanup",
            replace_existing=True,
        )

        # 4. Periodic auto Gas sync for real mainnet projects (opt-in by default for privacy)
        gas_sync_enabled = str(settings.get("billing_auto_gas_sync_enabled") or "false").strip().lower() == "true"
        try:
            gas_sync_mins = int(settings.get("billing_auto_gas_sync_minutes") or "0")
        except ValueError:
            gas_sync_mins = 720
        if gas_sync_enabled and gas_sync_mins > 0:
            eff_mins = max(15, min(1440, gas_sync_mins))
            self.scheduler.add_job(
                self._run_auto_gas_sync,
                trigger=IntervalTrigger(minutes=eff_mins, timezone=tz),
                id="sys_billing_gas_sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )

    def get_system_job_next_run_iso(self, job_id: str) -> str | None:
        job = self.scheduler.get_job(job_id)
        if not job or not job.next_run_time:
            return None
        dt: datetime = job.next_run_time
        return dt.isoformat(timespec="seconds")

    def get_next_run_iso(self, project_id: int) -> str | None:
        job = self.scheduler.get_job(self._job_id(project_id))
        if not job or not job.next_run_time:
            return None
        dt: datetime = job.next_run_time
        return dt.isoformat(timespec="seconds")


hub_scheduler = HubScheduler()
