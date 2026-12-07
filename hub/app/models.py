from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field, field_validator


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = ""
    category: str = "默认"
    mode: Literal["cron", "daemon", "manual"] = "cron"
    cron_expr: str = "0 9 * * *"
    enabled: bool = True
    workdir: str = Field(..., min_length=1)
    command: str = Field(..., min_length=1)
    timeout_seconds: int = Field(default=600, ge=5, le=86400)
    git_repo_url: str = ""
    git_branch: str = "main"
    git_root: str = ""
    post_sync_command: str = ""
    auto_sync_before_run: bool = False
    auth_expired_exit_code: int = Field(default=41, ge=1, le=255)
    auth_expired_pattern: str = ""
    secrets: dict[str, str] = Field(default_factory=dict)
    auth_file_path: str = ""
    auth_file_content: str = ""
    relogin_command: str = ""
    qr_image_path: str = ""

    @field_validator("cron_expr")
    @classmethod
    def validate_cron(cls, v: str) -> str:
        return v.strip()


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    category: str | None = None
    mode: Literal["cron", "daemon", "manual"] | None = None
    cron_expr: str | None = None
    enabled: bool | None = None
    archived: bool | None = None
    workdir: str | None = Field(default=None, min_length=1)
    command: str | None = Field(default=None, min_length=1)
    timeout_seconds: int | None = Field(default=None, ge=5, le=86400)
    git_repo_url: str | None = None
    git_branch: str | None = None
    git_root: str | None = None
    post_sync_command: str | None = None
    auto_sync_before_run: bool | None = None
    auth_expired_exit_code: int | None = Field(default=None, ge=1, le=255)
    auth_expired_pattern: str | None = None
    auth_file_path: str | None = None
    relogin_command: str | None = None
    qr_image_path: str | None = None


class AuthUpdateRequest(BaseModel):
    secrets: dict[str, str] | None = None
    auth_file_path: str | None = None
    auth_file_content: str | None = None
    rerun_after_save: bool = False


class SettingsUpdate(BaseModel):
    panel_url: str | None = None
    panel_password: str | None = None
    auto_git_sync_minutes: str | int | None = None
    daily_report_enabled: bool | str | None = None
    daily_report_time: str | None = None
    notify_on_auth_expired: bool | str | None = None
    notify_on_failure: bool | str | None = None
    bark_url: str | None = None
    feishu_webhook: str | None = None
    wecom_webhook: str | None = None
    dingtalk_webhook: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    custom_webhook: str | None = None
    log_retention_days: str | int | None = None
    billing_auto_gas_sync_enabled: bool | str | None = None
    billing_auto_gas_sync_minutes: str | int | None = None


class AfStructuredRun(BaseModel):
    action: str | None = None
    range_spec: str | None = None
    account_indices: list[int] | None = None
    workers: int | None = Field(default=None, ge=1, le=64)
    force_flag: bool | None = None
    snapshot_version: str | None = None
    extra_tokens: list[str] | None = None


class AfRunRequest(BaseModel):
    override_args: str = ""
    expected_utc_date: str | None = None
    client_op_id: str | None = None
    structured: AfStructuredRun | None = None


class AfStopRequest(BaseModel):
    force: bool = False
    expected_utc_date: str | None = None
    expected_pid: int | None = None


class AfResetTodayRequest(BaseModel):
    expected_utc_date: str | None = None


class AfTaskUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    enabled: bool | None = None
    archived: bool | None = None
    utc_time: str | None = None
    args: str | None = None
    timeout_minutes: int | None = Field(default=None, ge=1, le=1440)
    retry: int | None = Field(default=None, ge=0, le=10)
    config_etag: str | None = None
