#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-Factory Windows -> Mac 原子部署编排器 (mac_deploy.py)
============================================================
子命令：
  python mac_deploy.py dry-run [--sync-secrets]   # 离线构建校验并预览发布内容（不触网）
  python mac_deploy.py deploy [--sync-secrets]    # 构建不可变发布包 -> 校验上传 -> 原子激活
  python mac_deploy.py status                     # 查看 Mac 实机架构、当前版本与守护状态
  python mac_deploy.py rollback                   # 一键回滚到上一版本 (previous)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

FACTORY_DIR = Path(__file__).resolve().parent
DEFAULT_CONN_PATH = FACTORY_DIR / "mac_connection.json"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from factory_lib.mac_connection import MacConnection, load_mac_connection, ssh_base_args  # noqa: E402
from factory_lib.release_builder import (  # noqa: E402
    BuiltRelease,
    build_private_release,
    discover_project_secret_files,
    list_available_projects,
    normalize_only_projects,
)


@dataclass(frozen=True)
class DeployResult:
    ok: bool
    release_id: str
    exit_code: int
    message: str


CommandRunner = Callable[..., Any]


def _configure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def default_command_runner(cmd: list[str], *, input_bytes: Optional[bytes] = None, timeout: int = 300) -> subprocess.CompletedProcess[bytes]:
    """默认本地子进程执行器（参数数组执行，不使用 shell，Windows 无控制台时不弹黑窗）。"""
    extra: dict[str, Any] = {}
    if os.name == "nt":
        extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, input=input_bytes, capture_output=True, timeout=timeout, **extra)


def _decode_out(res: Any) -> str:
    parts: list[str] = []
    for raw in (getattr(res, "stdout", b""), getattr(res, "stderr", b"")):
        if isinstance(raw, bytes):
            txt = raw.decode("utf-8", errors="replace").strip()
        else:
            txt = str(raw or "").strip()
        if txt:
            parts.append(txt)
    return "\n".join(parts)


def deploy(
    conn: MacConnection,
    built: BuiltRelease,
    runner: CommandRunner = default_command_runner,
    wait_seconds: int = 30,
    factory_dir: Path = FACTORY_DIR,
    on_stage: Optional[Callable[[int, int, str], None]] = None,
    require_idle: bool = False,
) -> DeployResult:
    """
    分步编排原子部署：
    1. 准备远端目录；
    2. 逐一上传最新控制脚本与不可变发布包及清单（upload 任一失败绝不触发 activate）；
    3. 调用远端 `activate_release.sh install <release_id>` 执行校验、隔离环境安装与原子切换。
    """
    rid = built.release_id
    root = conn.root_dir
    base = ssh_base_args(conn, batch_mode=True)

    def _report(step: int, total: int, text: str) -> None:
        if on_stage is not None:
            try:
                on_stage(step, total, text)
            except Exception:
                pass

    _report(2, 3, f"正在连接 Mac 并上传发布包 ({rid})...")

    # 1. 创建远端目录结构
    mkdir_cmd = base + [
        f"mkdir -p {root}/bin {root}/incoming/{rid} {root}/releases "
        f"{root}/shared/logs {root}/shared/scheduler {root}/shared/projects"
    ]
    res = runner(mkdir_cmd)
    if res.returncode != 0:
        return DeployResult(False, rid, res.returncode, f"远端创建目录失败: {_decode_out(res)}")

    # 2. 上传 Mac 控制脚本与发布制品
    act_src = built.root / "stage/mac/activate_release.sh"
    if not act_src.exists():
        act_src = factory_dir / "mac/activate_release.sh"
    run_src = built.root / "stage/mac/run-current.sh"
    if not run_src.exists():
        run_src = factory_dir / "mac/run-current.sh"

    uploads: list[tuple[str, bytes, bool]] = []
    if act_src.exists():
        uploads.append((f"{root}/bin/activate_release.sh", act_src.read_bytes().replace(b"\r\n", b"\n"), True))
    if run_src.exists():
        uploads.append((f"{root}/bin/run-current.sh", run_src.read_bytes().replace(b"\r\n", b"\n"), True))
    uploads.append((f"{root}/incoming/{rid}/release.tar.gz", built.archive_path.read_bytes(), False))
    uploads.append((f"{root}/incoming/{rid}/manifest.json", built.manifest_path.read_bytes(), False))

    for remote_path, payload, make_exec in uploads:
        chmod_part = f" && chmod +x {remote_path}" if make_exec else ""
        up_cmd = base + [f"cat > {remote_path}{chmod_part}"]
        up_res = runner(up_cmd, input_bytes=payload)
        if up_res.returncode != 0:
            return DeployResult(
                False,
                rid,
                up_res.returncode,
                f"上传 {remote_path} 失败，已中止激活: {_decode_out(up_res)}",
            )

    # 3. 远端验证与原子激活
    _report(3, 3, f"正在 Mac 端校验清单并原子切换版本 ({rid})...")
    idle_flag = " --require-idle" if require_idle else ""
    act_cmd = base + [f"{root}/bin/activate_release.sh install {rid} --wait-seconds {int(wait_seconds)}{idle_flag}"]
    act_res = runner(act_cmd)
    out_msg = _decode_out(act_res)
    if act_res.returncode != 0:
        return DeployResult(False, rid, act_res.returncode, f"远端激活失败 (code={act_res.returncode}): {out_msg}")
    return DeployResult(True, rid, 0, out_msg or f"发布 {rid} 激活成功")


def cmd_status(conn: MacConnection, runner: CommandRunner = default_command_runner) -> int:
    base = ssh_base_args(conn, batch_mode=True)
    res = runner(base + [f"{conn.root_dir}/bin/activate_release.sh status"])
    out = _decode_out(res)
    if out:
        print(out)
    return res.returncode


def cmd_rollback(conn: MacConnection, wait_seconds: int = 30, runner: CommandRunner = default_command_runner) -> int:
    base = ssh_base_args(conn, batch_mode=True)
    res = runner(base + [f"{conn.root_dir}/bin/activate_release.sh rollback --wait-seconds {int(wait_seconds)}"])
    out = _decode_out(res)
    if out:
        print(out)
    return res.returncode


def prompt_select_projects(factory_dir: Path) -> Optional[list[str]]:
    """
    交互式选择要同步到 Mac 的项目（支持单选、多选或全量同步）。
    返回：
      - []       : 全部项目（全量同步）
      - [p1,...] : 仅同步选中的 1 个或多个项目
      - None     : 用户取消同步
    """
    available = list_available_projects(factory_dir)
    if not available:
        print("⚠️ projects/ 目录下暂无可同步项目，将执行基础控制层全量同步。")
        return []

    print("=" * 66)
    print(" 📦 请选择要同步到 Mac 的项目（支持单选或多选）")
    print("=" * 66)
    print("  [0] 全部项目（全量同步）")
    for idx, name in enumerate(available, 1):
        print(f"  [{idx}] {name}")
    print("  [q] 取消退出")
    print("-" * 66)
    print("提示：支持输入编号或项目名，多个项目用逗号分隔，例如：2 或 1,2 或 DOW")

    while True:
        try:
            raw = input("请输入选择 (回车=0 全部同步): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消同步。")
            return None

        if not raw or raw == "0":
            return []
        if raw.lower() in ("q", "quit", "exit"):
            print("已取消同步。")
            return None

        tokens = [t.strip() for t in raw.replace("，", ",").replace(" ", ",").split(",") if t.strip()]
        if "0" in tokens:
            return []

        picked: list[str] = []
        invalid: list[str] = []
        avail_lower = {name.lower(): name for name in available}
        for tok in tokens:
            if tok.isdigit():
                i = int(tok)
                if 1 <= i <= len(available):
                    name = available[i - 1]
                    if name not in picked:
                        picked.append(name)
                else:
                    invalid.append(tok)
            elif tok.lower() in avail_lower:
                name = avail_lower[tok.lower()]
                if name not in picked:
                    picked.append(name)
            else:
                invalid.append(tok)

        if invalid or not picked:
            print(f"❌ 无效输入: {', '.join(invalid) or raw}，请重新输入 0~{len(available)} 或项目名。")
            continue
        return picked


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Auto-Factory Mac 原子部署编排器")
    parser.add_argument("--connection", type=Path, default=DEFAULT_CONN_PATH, help="mac_connection.json 路径")
    parser.add_argument("--factory-dir", type=Path, default=FACTORY_DIR, help="Auto-Factory 根目录")

    sub = parser.add_subparsers(dest="command", required=True)

    for sub_name in ("deploy", "dry-run"):
        p = sub.add_parser(sub_name, help="部署或预览不可变发布包")
        p.add_argument("--sync-secrets", action="store_true", help="显式按 allowlist 同步授权配置文件")
        p.add_argument("--wait-seconds", type=int, default=30, help="若 Mac 存在运行中任务，最多等待多少秒")
        p.add_argument(
            "--require-idle",
            action="store_true",
            default=False,
            help="要求 Mac 完全空闲才切换版本（默认关闭，支持免停机热激活）",
        )
        p.add_argument(
            "--only",
            action="append",
            default=[],
            help="仅同步指定项目（逗号分隔或多次传入，如 --only DOW 或 --only DOW,vibe_testnet）",
        )
        p.add_argument(
            "--select",
            action="store_true",
            help="进入交互式菜单选择要同步的 1 个或多个项目",
        )

    sub.add_parser("status", help="查看 Mac 原子发布状态与当前版本")

    p_rb = sub.add_parser("rollback", help="回滚到上一个发布版本 (previous)")
    p_rb.add_argument("--wait-seconds", type=int, default=30, help="等待运行中任务结束的最长秒数")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    factory_dir = Path(args.factory_dir).resolve()
    conn_path = Path(args.connection).resolve()

    try:
        conn = load_mac_connection(conn_path)
    except Exception as exc:
        print(f"❌ 读取 Mac 连接配置失败: {exc}")
        return 2

    if args.command == "status":
        return cmd_status(conn)
    if args.command == "rollback":
        return cmd_rollback(conn, wait_seconds=args.wait_seconds)

    only_projects: list[str] = []
    if getattr(args, "only", None):
        try:
            only_projects = normalize_only_projects(factory_dir, args.only)
        except Exception as exc:
            print(f"❌ 项目过滤参数无效: {exc}")
            return 2
    elif getattr(args, "select", False):
        picked = prompt_select_projects(factory_dir)
        if picked is None:
            return 0
        only_projects = picked

    include_secrets = bool(getattr(args, "sync_secrets", False) or conn.sync_secret_files)
    effective_allowlist = list(conn.secret_allowlist)
    if include_secrets:
        for auto_path in discover_project_secret_files(factory_dir, only_projects):
            if auto_path not in effective_allowlist:
                effective_allowlist.append(auto_path)
    with tempfile.TemporaryDirectory(prefix="af_release_") as tmp_dir:
        try:
            built = build_private_release(
                factory_dir=factory_dir,
                output_dir=Path(tmp_dir),
                include_secrets=include_secrets,
                secret_allowlist=effective_allowlist,
                only_projects=only_projects,
            )
        except Exception as exc:
            print(f"❌ 构建不可变发布包失败: {exc}")
            return 2

        manifest = json.loads(built.manifest_path.read_text(encoding="utf-8"))
        file_count = len(manifest.get("files", []))
        proj_count = len(manifest.get("projects", []))
        sec_count = len(manifest.get("secrets", {}).get("included", []))
        arch_kb = round(built.archive_path.stat().st_size / 1024, 1)
        scope_label = (
            f"仅指定项目 ({', '.join(only_projects)}) — Mac 上其他未选中项目保持原样"
            if only_projects
            else f"全部项目 (共登记 {proj_count} 个)"
        )

        if args.command == "dry-run":
            print("=" * 66)
            print(" 🔍 Auto-Factory Mac 原子部署预演 (dry-run，不连接网络)")
            print("=" * 66)
            print(f" 📌 目标节点 : {conn.user}@{conn.host}:{conn.port} -> {conn.root_dir}")
            print(f" 📌 发布 ID  : {built.release_id}")
            print(f" 📌 同步范围 : {scope_label}")
            print(f" 📌 包含文件 : {file_count} 个源码文件 | 压缩包: {arch_kb} KB")
            print(f" 📌 秘密同步 : {'启用' if include_secrets else '关闭'} (包含 {sec_count} 个授权文件)")
            return 0

        print("=" * 66)
        print(" 🚀 Auto-Factory Mac 原子部署启动")
        print("=" * 66)
        print(f" 📌 目标节点 : {conn.user}@{conn.host}:{conn.port} -> {conn.root_dir}")
        print(f" 📌 发布 ID  : {built.release_id} ({file_count} 文件, {arch_kb} KB)")
        print(f" 📌 同步范围 : {scope_label}")

        res = deploy(
            conn,
            built,
            wait_seconds=args.wait_seconds,
            factory_dir=factory_dir,
            require_idle=bool(getattr(args, "require_idle", False)),
        )
        if res.ok:
            print(f"\n{res.message}")
            print("👉 可运行 `一键看Mac状态.bat` 或 `python mac_deploy.py status` 查看实时状态。")
            return 0
        print(f"\n❌ {res.message}")
        return res.exit_code or 1


if __name__ == "__main__":
    sys.exit(main())
