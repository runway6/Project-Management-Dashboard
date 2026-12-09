# -*- coding: utf-8 -*-
"""Windows 主控面板、Mac 只读监控页及时间轴/远程控制扩展接口单元测试。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

FACTORY_DIR = Path(__file__).resolve().parent.parent
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from factory_lib.mac_connection import MacConnection  # noqa: E402
from factory_lib.mac_control import (  # noqa: E402
    fetch_mac_log_tail,
    fetch_mac_overview,
    stop_active_mac_task,
    validate_log_filename,
)
from factory_lib.projects_config import (  # noqa: E402
    load_projects_config,
    save_projects_config,
    shanghai_to_utc_hm,
    suggest_next_utc_slot,
    update_task,
)
from mac_monitor import make_monitor_server  # noqa: E402
from panel_server import make_panel_server  # noqa: E402


def _http_call(url: str, method: str = "GET", payload: Optional[dict[str, Any]] = None) -> tuple[int, str]:
    """发起标准库 HTTP 请求并返回 (status_code, body_text)。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


class ProjectsScheduleHelpersTests(unittest.TestCase):
    """验证北京时间换算、update_task 与 24h 错峰时间建议算法。"""

    def test_shanghai_to_utc_and_update_task(self) -> None:
        self.assertEqual(shanghai_to_utc_hm("09:00"), "01:00")
        self.assertEqual(shanghai_to_utc_hm("02:30"), "18:30")
        with self.assertRaises(ValueError):
            shanghai_to_utc_hm("25:00")

        cfg = {
            "tasks": [
                {
                    "id": "demo",
                    "name": "Demo",
                    "enabled": False,
                    "archived": True,
                    "type": "python",
                    "entry": "projects/demo/main.py",
                    "args": "--action daily",
                    "utc_time": "01:00",
                    "timeout_minutes": 60,
                    "retry": 1,
                }
            ]
        }
        updated = update_task(cfg, "demo", {"name": "新名称", "utc_time": "03:30", "enabled": True, "timeout_minutes": 180})
        self.assertEqual(updated["name"], "新名称")
        self.assertEqual(updated["utc_time"], "03:30")
        self.assertTrue(updated["enabled"])
        self.assertFalse(updated["archived"])
        self.assertEqual(updated["timeout_minutes"], 180)

    def test_suggest_next_utc_slot_avoids_busy_windows(self) -> None:
        self.assertEqual(suggest_next_utc_slot([], duration_minutes=60), "00:15")
        tasks = [
            {"id": "a", "enabled": True, "archived": False, "utc_time": "00:15", "timeout_minutes": 90},
            {"id": "b", "enabled": False, "archived": False, "utc_time": "01:45", "timeout_minutes": 60},
        ]
        # 任务 a 占用 00:15~01:45，任务 b 已暂停不占用，故首个空闲 60m 窗口应推荐 01:45
        self.assertEqual(suggest_next_utc_slot(tasks, duration_minutes=60), "01:45")


class PanelAndMonitorServerTests(unittest.TestCase):
    """在随机空闲端口实测 Windows 管理面板与 Mac 只读监控页全部路由。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_windows_panel_crud_and_validation(self) -> None:
        factory = self.root / "win_factory"
        (factory / "projects/demo").mkdir(parents=True)
        (factory / "projects/demo/main.py").write_text("print('ok')\n", encoding="utf-8")
        (factory / "projects/unreg").mkdir(parents=True)
        (factory / "projects/unreg/index.js").write_text("console.log('hi');\n", encoding="utf-8")
        (factory / "web").mkdir(parents=True)
        (factory / "web/panel.html").write_text((FACTORY_DIR / "web/panel.html").read_text(encoding="utf-8"), encoding="utf-8")
        yaml_path = factory / "projects.yaml"
        save_projects_config(yaml_path, {"timezone": "UTC", "daily_report_utc": "12:00", "webhook_url": "", "tasks": []}, factory_dir=factory)

        srv = make_panel_server("127.0.0.1", 0, factory_dir=factory)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            code, html = _http_call(f"{base}/")
            self.assertEqual(code, 200)
            self.assertIn("Auto-Factory 总控管理面板", html)

            code, body = _http_call(f"{base}/api/config")
            self.assertEqual(code, 200)
            cfg_resp = json.loads(body)
            self.assertEqual(cfg_resp["suggested_utc_time"], "00:15")
            self.assertEqual([u["id"] for u in cfg_resp["unregistered_dirs"]], ["demo", "unreg"])

            # 新增项目（走北京时间自动换算 09:30 -> 01:30 UTC）
            code, body = _http_call(
                f"{base}/api/tasks",
                method="POST",
                payload={
                    "id": "demo",
                    "name": "示例任务",
                    "type": "python",
                    "entry": "projects/demo/main.py",
                    "args": "--action daily",
                    "shanghai_time": "09:30",
                    "timeout_minutes": 120,
                    "retry": 1,
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["task"]["utc_time"], "01:30")

            # 非法时间或目录逃逸应返回 400 且保留原有配置
            code, err_body = _http_call(
                f"{base}/api/tasks/demo",
                method="PUT",
                payload={"entry": "../evil.py", "utc_time": "99:99"},
            )
            self.assertEqual(code, 400)
            self.assertIn("error", json.loads(err_body))
            self.assertEqual(load_projects_config(yaml_path)["tasks"][0]["utc_time"], "01:30")

            # 合法编辑
            code, body = _http_call(
                f"{base}/api/tasks/demo",
                method="PUT",
                payload={"name": "改名后", "utc_time": "04:00", "timeout_minutes": 180},
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["task"]["name"], "改名后")

            # 切换开关、归档与全局设置
            code, body = _http_call(f"{base}/api/tasks/demo/toggle", method="POST", payload={"enabled": False})
            self.assertEqual(code, 200)
            self.assertFalse(json.loads(body)["config"]["tasks"][0]["enabled"])

            code, body = _http_call(f"{base}/api/tasks/demo/archive", method="POST")
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)["config"]["tasks"][0]["archived"])

            code, body = _http_call(
                f"{base}/api/settings",
                method="PUT",
                payload={"daily_report_utc": "14:00", "webhook_url": "https://example.com/hook"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["config"]["daily_report_utc"], "14:00")

            # 删除（不删除硬盘源码）
            code, body = _http_call(f"{base}/api/tasks/demo", method="DELETE")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["config"]["tasks"], [])
            self.assertTrue((factory / "projects/demo/main.py").exists())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mac_readonly_monitor_enforces_get_and_blocks_traversal(self) -> None:
        mac_root = self.root / "mac_root"
        (mac_root / "bin/web").mkdir(parents=True)
        (mac_root / "bin/web/monitor.html").write_text((FACTORY_DIR / "web/monitor.html").read_text(encoding="utf-8"), encoding="utf-8")
        (mac_root / "releases/rel-1/projects/vibe").mkdir(parents=True)
        (mac_root / "releases/rel-1/projects/vibe/main.py").write_text("print('hi')\n", encoding="utf-8")
        (mac_root / "releases/rel-1/projects.yaml").write_text(
            'timezone: "UTC"\ndaily_report_utc: "12:00"\nwebhook_url: "https://secret.hook/token"\ntasks:\n'
            '  - id: "vibe"\n    name: "VIBE"\n    enabled: true\n    archived: false\n'
            '    type: "python"\n    entry: "projects/vibe/main.py"\n    args: "--action daily"\n'
            '    utc_time: "01:00"\n    timeout_minutes: 360\n    retry: 1\n',
            encoding="utf-8",
        )
        # 在 Windows 上直接用目录模拟 current
        (mac_root / "current").mkdir(parents=True)
        (mac_root / "current/projects.yaml").write_text((mac_root / "releases/rel-1/projects.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        (mac_root / "shared/logs/projects/vibe").mkdir(parents=True)
        (mac_root / "shared/scheduler").mkdir(parents=True)
        (mac_root / "shared/projects/vibe/config").mkdir(parents=True)
        (mac_root / "shared/projects/vibe/data").mkdir(parents=True)
        (mac_root / "shared/projects/vibe/config/钱包私钥.txt").write_text("SECRET_KEY_DO_NOT_LEAK\n", encoding="utf-8")
        (mac_root / "shared/projects/vibe/data/daily_tasks_2026-11-19.csv").write_text(
            "号,地址,状态,发币,买入,卖出,清仓,备注\n"
            "1,0xaaaa1111aaaa1111aaaa1111aaaa1111aaaa1111,已完成,1,3,1,0,ok\n"
            "2,0xbbbb2222bbbb2222bbbb2222bbbb2222bbbb2222,失败,0,0,0,0,PRIVATE_ERR\n",
            encoding="utf-8-sig",
        )
        (mac_root / "shared/logs/task_vibe_2026-11-19.log").write_text("line1\nline2\nline3\n", encoding="utf-8")
        (mac_root / "shared/logs/projects/vibe/2026-11-19.log").write_text(
            "===== 启动任务 vibe =====\n普通输出行 OK\n❌ A002 : 动作 buy 异常: timeout\n正常收尾\n",
            encoding="utf-8",
        )

        srv = make_monitor_server("127.0.0.1", 0, root_dir=mac_root)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            code, html = _http_call(f"{base}/")
            self.assertEqual(code, 200)
            self.assertIn("Auto-Factory Mac 监控页", html)

            code, body = _http_call(f"{base}/api/overview?date=2026-11-19")
            self.assertEqual(code, 200)
            self.assertNotIn("0xaaaa", body.lower())
            self.assertNotIn("SECRET_KEY_DO_NOT_LEAK", body)
            ov = json.loads(body)
            self.assertTrue(ov["readonly"])
            self.assertNotIn("webhook_url", ov["config"])
            self.assertEqual(ov["config"]["tasks"][0]["id"], "vibe")
            self.assertIn("task_vibe_2026-11-19.log", ov["log_files"])
            self.assertTrue(any(e["rel_path"] == "projects/vibe/2026-11-19.log" for e in ov["project_logs"]["vibe"]))
            self.assertEqual(ov["daily_report"]["summary"]["accounts_total"], 2)
            self.assertEqual(ov["daily_report"]["summary"]["accounts_success"], 1)
            self.assertEqual(ov["daily_report"]["summary"]["overall_success_rate"], 50.0)
            self.assertEqual(ov["daily_report"]["projects"][0]["launch_count"], 1)

            code, body = _http_call(f"{base}/api/logs/tail?file=task_vibe_2026-11-19.log&lines=2")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["content"], "line2\nline3")

            code, body = _http_call(f"{base}/api/logs/tail?path=projects/vibe/2026-11-19.log&level=errors")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["content"], "❌ A002 : 动作 buy 异常: timeout")

            code, body = _http_call(f"{base}/api/logs/tail?path=projects/vibe/2026-11-19.log&q={urllib.parse.quote('普通输出')}")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["content"], "普通输出行 OK")

            # 越权与写入拒绝验证
            for bad in ("../projects/vibe/config/钱包私钥.txt", "projects/vibe/../../config/钱包私钥.txt", "a/b.log", "secret.txt"):
                code, _ = _http_call(f"{base}/api/logs/tail?path={urllib.parse.quote(bad)}")
                self.assertEqual(code, 400)

            for method in ("POST", "PUT", "DELETE", "PATCH"):
                code, _ = _http_call(f"{base}/api/overview", method=method, payload={"x": 1})
                self.assertEqual(code, 405)
        finally:
            srv.shutdown()
            srv.server_close()


class MacControlTests(unittest.TestCase):
    """离线 mock 测试 mac_control.py 的参数构造、日志校验与停机返回解析。"""

    def setUp(self) -> None:
        self.conn = MacConnection(host="192.0.2.10", user="macuser", port=22, root_dir="~/auto-factory")

    def test_validate_log_filename_and_mock_runners(self) -> None:
        self.assertEqual(validate_log_filename("今日运行看板_2026-11-19.md"), "今日运行看板_2026-11-19.md")
        for bad in ("", "../a.log", "dir/a.log", "a.txt", "a;rm.log"):
            with self.assertRaises(ValueError):
                validate_log_filename(bad)

        def ok_overview_runner(cmd: list[str], *, timeout: int = 15):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"online": True, "current_release": "releases/r1"}), stderr=""
            )

        ov = fetch_mac_overview(self.conn, runner=ok_overview_runner)
        self.assertTrue(ov["online"])
        self.assertEqual(ov["current_release"], "releases/r1")

        def ok_tail_runner(cmd: list[str], *, timeout: int = 15):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "file": "a.log", "content": "ok"}), stderr=""
            )

        tail = fetch_mac_log_tail(self.conn, "a.log", lines=50, runner=ok_tail_runner)
        self.assertEqual(tail["content"], "ok")

        def ok_stop_runner(cmd: list[str], *, timeout: int = 20):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "stopped": True, "killed_pids": [101, 102]}), stderr=""
            )

        stop_res = stop_active_mac_task(self.conn, runner=ok_stop_runner)
        self.assertEqual(stop_res["killed_pids"], [101, 102])


class DailyMetricsAndLogFilterTests(unittest.TestCase):
    """验证 498/500 成功率日报计算、分项目日志隔离、错误过滤及防穿越校验。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_498_of_500_report_and_privacy_isolation(self) -> None:
        from factory_lib.daily_metrics import (
            build_daily_report,
            filter_log_content,
            list_grouped_logs,
            validate_log_rel_path,
        )

        logs_dir = self.root / "shared" / "logs"
        (logs_dir / "projects" / "alpha").mkdir(parents=True)
        (logs_dir / "projects" / "beta").mkdir(parents=True)
        data_dir = self.root / "shared" / "projects" / "alpha" / "data"
        data_dir.mkdir(parents=True)

        rows = ["号,地址,状态,发币,买入,卖出,清仓"]
        for i in range(1, 501):
            st = "已完成" if i <= 498 else "失败"
            rows.append(f"{i},0x1111222233334444555566667777888899990000,{st},0,2,1,0")
        (data_dir / "daily_tasks_2026-11-19.csv").write_text("\n".join(rows), encoding="utf-8-sig")

        (logs_dir / "projects" / "alpha" / "2026-11-19.log").write_text(
            "===== 启动任务 alpha =====\n正常行\n===== 启动任务 alpha =====\n❌ 失败行\n",
            encoding="utf-8",
        )
        (logs_dir / "projects" / "beta" / "2026-11-19.log").write_text("beta ok\n", encoding="utf-8")
        (logs_dir / "mac_daemon.out.log").write_text("daemon ok\n", encoding="utf-8")

        grouped = list_grouped_logs(logs_dir, task_ids=["alpha", "beta"])
        self.assertEqual(grouped["project_logs"]["alpha"][0]["rel_path"], "projects/alpha/2026-11-19.log")
        self.assertEqual(grouped["project_logs"]["beta"][0]["rel_path"], "projects/beta/2026-11-19.log")
        self.assertEqual(grouped["system_logs"][0]["rel_path"], "mac_daemon.out.log")

        rep = build_daily_report(
            self.root,
            [{"id": "alpha", "name": "Alpha", "enabled": True, "archived": False, "utc_time": "01:00"}],
            {"utc_date": "2026-11-19", "runs": {}},
            utc_date="2026-11-19",
        )
        self.assertEqual(rep["summary"]["accounts_success"], 498)
        self.assertEqual(rep["summary"]["accounts_total"], 500)
        self.assertEqual(rep["summary"]["overall_completion_rate"], 99.6)
        self.assertEqual(rep["summary"]["overall_success_rate"], 99.6)
        self.assertEqual(rep["projects"][0]["launch_count"], 2)
        self.assertIn("498 / 500", rep["markdown_report"])
        self.assertIn("99.6%", rep["markdown_report"])
        self.assertNotIn("0x11112222", json.dumps(rep, ensure_ascii=False))

        filtered_err = filter_log_content("正常行\n❌ 失败行\n⚠️ 警告\n", level="errors")
        self.assertEqual(filtered_err, "❌ 失败行\n⚠️ 警告")
        filtered_q = filter_log_content("alpha row\nbeta row\n", level="all", query="BETA")
        self.assertEqual(filtered_q, "beta row")

        self.assertEqual(validate_log_rel_path("projects/alpha/2026-11-19.log"), "projects/alpha/2026-11-19.log")
        for bad in ("../secret.log", "projects/alpha/../../x.log", "projects/alpha/sub/x.log", r"C:\x.log"):
            with self.assertRaises(ValueError):
                validate_log_rel_path(bad)

    def test_daily_report_respects_range_cn_status_failed_and_paused(self) -> None:
        """验证：--range 仅统计配置范围内账号、识别'完成'状态、启动失败不被误盖成 PENDING、暂停项目不污染总分母。"""
        from factory_lib.daily_metrics import build_daily_report

        # 1) MiningORE 场景：200 行 CSV，但配置了 --range 1-110，前 110 行全部已完成，后 90 行待跑
        p_range = self.root / "shared" / "projects" / "ranged" / "data" / "daily"
        p_range.mkdir(parents=True)
        rows_r = ["序号,钱包摘要,状态,积分"]
        for i in range(1, 201):
            rows_r.append(f"{i},0x00{i:04d},{'已完成' if i <= 110 else '待跑'},10")
        (p_range / "daily_tasks_2026-12-06.csv").write_text("\n".join(rows_r) + "\n", encoding="utf-8-sig")

        # 2) BullGems / Loqua 场景：状态写 '完成'（而非 '已完成'）
        p_cn = self.root / "shared" / "projects" / "cn_done" / "data" / "daily"
        p_cn.mkdir(parents=True)
        rows_cn = ["序号,钱包摘要,状态,积分"] + [f"{i},0x11{i:04d},{'完成' if i <= 48 else '失败'},5" for i in range(1, 51)]
        (p_cn / "daily_tasks_2026-12-06.csv").write_text("\n".join(rows_cn) + "\n", encoding="utf-8-sig")

        # 3) Di 场景：当日启动失败且无当日 CSV，仅存在 200 行旧 accounts.csv，但配置了 --range 1-134
        p_fail = self.root / "shared" / "projects" / "fail_proj" / "data"
        p_fail.mkdir(parents=True)
        rows_f = ["Index,WalletAddress,Status"] + [f"{i},0x22{i:04d},DONE_2026-11-01" for i in range(1, 201)]
        (p_fail / "accounts.csv").write_text("\n".join(rows_f) + "\n", encoding="utf-8-sig")

        # 4) savior 场景：已暂停项目有 100 行 accounts.csv，不应污染顶部汇总 accounts_total
        p_paused = self.root / "shared" / "projects" / "paused_proj" / "data"
        p_paused.mkdir(parents=True)
        rows_p = ["Index,WalletAddress,Status"] + [f"{i},0x33{i:04d}," for i in range(1, 101)]
        (p_paused / "accounts.csv").write_text("\n".join(rows_p) + "\n", encoding="utf-8-sig")

        tasks = [
            {"id": "ranged", "name": "范围项目", "enabled": True, "archived": False, "utc_time": "01:00", "args": "--auto --action daily --range 1-110"},
            {"id": "cn_done", "name": "中文完成", "enabled": True, "archived": False, "utc_time": "02:00", "args": "--auto --action daily --range all"},
            {"id": "fail_proj", "name": "启动失败", "enabled": True, "archived": False, "utc_time": "03:00", "args": "--auto --action daily --range 1-134"},
            {"id": "paused_proj", "name": "暂停项目", "enabled": False, "archived": False, "utc_time": "04:00", "args": "--auto --action daily --range all"},
        ]
        daily_state = {
            "utc_date": "2026-12-06",
            "runs": {
                "fail_proj": {"status": "FAILED", "summary": {"total": 200, "success": 0, "failed": 200}},
            },
        }
        rep = build_daily_report(self.root, tasks, daily_state, utc_date="2026-12-06")
        by_id = {p["id"]: p for p in rep["projects"]}

        # 范围项目：只统计 1-110，完成率 100.0%，状态 SUCCESS
        self.assertEqual(by_id["ranged"]["total"], 110)
        self.assertEqual(by_id["ranged"]["success"], 110)
        self.assertEqual(by_id["ranged"]["pending"], 0)
        self.assertEqual(by_id["ranged"]["completion_rate"], 100.0)
        self.assertEqual(by_id["ranged"]["status"], "SUCCESS")

        # 中文 '完成' 项目：48 完成 + 2 失败 -> PARTIAL (96.0%)，绝不是 FAILED 0%
        self.assertEqual(by_id["cn_done"]["total"], 50)
        self.assertEqual(by_id["cn_done"]["success"], 48)
        self.assertEqual(by_id["cn_done"]["failed"], 2)
        self.assertEqual(by_id["cn_done"]["completion_rate"], 96.0)
        self.assertEqual(by_id["cn_done"]["status"], "PARTIAL")

        # 启动失败项目：按 --range 1-134 统计为 134，且状态保持 FAILED，不被误盖成 PENDING
        self.assertEqual(by_id["fail_proj"]["total"], 134)
        self.assertEqual(by_id["fail_proj"]["status"], "FAILED")

        # 暂停项目：单卡片 PAUSED，但顶部总计只含 110 + 50 + 134 = 294（不含暂停项目的 100）
        self.assertEqual(by_id["paused_proj"]["status"], "PAUSED")
        self.assertEqual(rep["summary"]["accounts_total"], 294)
        self.assertEqual(rep["summary"]["accounts_success"], 158)


class PanelProxyModeTests(unittest.TestCase):
    """验证面板编辑弹窗的代理模式默认 local_pool、脱敏读取、原子保存与 Mac 热同步校验。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_panel_proxy_mode_default_edit_and_zero_credential_leak(self) -> None:
        factory = self.root / "proxy_panel_factory"
        (factory / "projects/demo/config").mkdir(parents=True)
        (factory / "projects/demo/main.py").write_text("print('ok')\n", encoding="utf-8")
        (factory / "projects/fresh").mkdir(parents=True)
        (factory / "projects/fresh/main.py").write_text("print('ok')\n", encoding="utf-8")
        (factory / "web").mkdir(parents=True)
        (factory / "web/panel.html").write_text((FACTORY_DIR / "web/panel.html").read_text(encoding="utf-8"), encoding="utf-8")

        # 写入包含住宅代理模拟凭证的 proxy.json，验证不会经 /api/config 泄露且修改 mode 时完整保留
        proxy_file = factory / "projects/demo/config/proxy.json"
        proxy_file.write_text(
            json.dumps(
                {
                    "mode": "local_pool",
                    "local_pool": {"host": "127.0.0.1", "ports": "7000-7195"},
                    "dynamic": {
                        "scheme": "http",
                        "host": "127.0.0.1:23010",
                        "username": "secret_user_token_abc",
                        "password": "super_secret_password_xyz",
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        yaml_path = factory / "projects.yaml"
        save_projects_config(
            yaml_path,
            {
                "timezone": "UTC",
                "daily_report_utc": "12:00",
                "webhook_url": "",
                "tasks": [
                    {
                        "id": "demo",
                        "name": "Demo",
                        "enabled": True,
                        "archived": False,
                        "type": "python",
                        "entry": "projects/demo/main.py",
                        "args": "--auto --action daily",
                        "utc_time": "01:00",
                        "timeout_minutes": 60,
                        "retry": 1,
                    }
                ],
            },
            factory_dir=factory,
        )

        srv = make_panel_server("127.0.0.1", 0, factory_dir=factory)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1) HTML 中包含代理选择下拉框且默认 local_pool，且同步弹窗默认全不选
            code, html = _http_call(f"{base}/")
            self.assertEqual(code, 200)
            self.assertIn('id="fProxyMode"', html)
            self.assertIn('value="local_pool" selected', html)
            self.assertIn("setDeploySelection('all')", html)
            self.assertIn("setDeploySelection('none')", html)
            self.assertIn('id="deployStatusBanner"', html)
            self.assertIn("renderDeployStatusBanner(", html)
            self.assertIn("restoreDeployStatusBanner();", html)
            self.assertIn('class="deploy-proj-cb" value="${esc(t.id)}" data-diff="${isDiff ? "1" : "0"}" />', html)
            self.assertNotIn('(changed.size > 0 ? isDiff : true) ? "checked" : ""', html)

            # 2) /api/config 返回 proxy_mode 与 has_dynamic_config，绝不泄露代理账密
            code, body = _http_call(f"{base}/api/config")
            self.assertEqual(code, 200)
            self.assertNotIn("secret_user_token_abc", body)
            self.assertNotIn("super_secret_password_xyz", body)
            t0 = json.loads(body)["config"]["tasks"][0]
            self.assertEqual(t0["proxy_mode"], "local_pool")
            self.assertTrue(t0["proxy_profile"]["has_dynamic_config"])

            # 3) 编辑项目切换为 dynamic，必须保留全部原账密且不写入 projects.yaml
            code, body = _http_call(
                f"{base}/api/tasks/demo",
                method="PUT",
                payload={"name": "Demo", "utc_time": "01:00", "proxy_mode": "dynamic"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["config"]["tasks"][0]["proxy_mode"], "dynamic")
            saved_proxy = json.loads(proxy_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_proxy["mode"], "dynamic")
            self.assertEqual(saved_proxy["dynamic"]["username"], "secret_user_token_abc")
            self.assertEqual(saved_proxy["dynamic"]["password"], "super_secret_password_xyz")
            self.assertNotIn("proxy_mode", yaml_path.read_text(encoding="utf-8"))

            # 4) 非法 proxy_mode 应返回 400
            code, _ = _http_call(
                f"{base}/api/tasks/demo",
                method="PUT",
                payload={"name": "Demo", "utc_time": "01:00", "proxy_mode": "socks_evil"},
            )
            self.assertEqual(code, 400)

            # 5) 新增无 proxy.json 的项目时，默认创建标准 local_pool proxy.json
            code, body = _http_call(
                f"{base}/api/tasks",
                method="POST",
                payload={
                    "id": "fresh",
                    "name": "Fresh",
                    "type": "python",
                    "entry": "projects/fresh/main.py",
                    "args": "--auto --action daily",
                    "utc_time": "03:00",
                    "proxy_mode": "local_pool",
                },
            )
            self.assertEqual(code, 200)
            fresh_proxy = factory / "projects/fresh/config/proxy.json"
            self.assertTrue(fresh_proxy.is_file())
            fresh_data = json.loads(fresh_proxy.read_text(encoding="utf-8"))
            self.assertEqual(fresh_data["mode"], "local_pool")
            self.assertEqual(fresh_data["local_pool"]["ports"], "7000-7195")
            self.assertEqual(fresh_data["local_pool"]["probe_url"], "http://www.gstatic.com/generate_204")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sync_project_proxy_mode_to_mac_validation(self) -> None:
        from factory_lib.mac_control import sync_project_proxy_mode_to_mac

        conn = MacConnection(host="192.0.2.10", user="tester", port=22, root_dir="~/auto-factory")
        for bad_id in ("", "../evil", "a/b", "demo;rm"):
            with self.assertRaises(ValueError):
                sync_project_proxy_mode_to_mac(conn, bad_id, "local_pool")
        with self.assertRaises(ValueError):
            sync_project_proxy_mode_to_mac(conn, "sample_proj", "invalid_mode")

        captured: list[list[str]] = []

        def _fake_runner(cmd: list[str], timeout: int = 12) -> subprocess.CompletedProcess[str]:
            captured.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "synced": True, "mode": "dynamic"}),
                stderr="",
            )

        res = sync_project_proxy_mode_to_mac(conn, "sample_proj", "dynamic", runner=_fake_runner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["synced"])
        self.assertEqual(res["mode"], "dynamic")
        self.assertEqual(len(captured), 1)

    def test_panel_log_highlighter_supports_indexed_wallet_tags(self) -> None:
        html = (FACTORY_DIR / "web" / "panel.html").read_text(encoding="utf-8")
        self.assertIn(r"/(\[(?:\d+\/\d+\s+)?0x[0-9a-fA-F…\.]{4,}\])/g", html)


class PanelDeployFlowAndQueueTests(unittest.TestCase):
    """验证本地 vs Mac 代码差异比对、权威同步状态机防卡死与「空闲自动同步队列」。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare_factory(self) -> Path:
        factory = self.root / "deploy_panel_factory"
        for pid in ("alpha", "beta", "gamma"):
            (factory / "projects" / pid / "config").mkdir(parents=True)
            (factory / "projects" / pid / "data").mkdir(parents=True)
            (factory / "projects" / pid / "_dev" / "captures").mkdir(parents=True)
            (factory / "projects" / pid / "main.py").write_text(f"print('{pid} v1')\n", encoding="utf-8")
            (factory / "projects" / pid / "config" / "wallets.txt").write_text("0x" + "11" * 32 + "\n", encoding="utf-8")
            (factory / "projects" / pid / "data" / "accounts.csv").write_text("id,addr\n1,0xabc\n", encoding="utf-8")
            (factory / "projects" / pid / "_dev" / "captures" / "raw.har").write_text("{}\n", encoding="utf-8")
        (factory / "scheduler.py").write_text("print('sched')\n", encoding="utf-8")
        (factory / "web").mkdir(parents=True)
        (factory / "web" / "panel.html").write_text(
            (FACTORY_DIR / "web" / "panel.html").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (factory / "mac_connection.json").write_text(
            json.dumps({"host": "192.0.2.10", "user": "tester", "port": 22, "root_dir": "~/auto-factory"}),
            encoding="utf-8",
        )
        save_projects_config(
            factory / "projects.yaml",
            {
                "timezone": "UTC",
                "daily_report_utc": "12:00",
                "webhook_url": "",
                "tasks": [
                    {
                        "id": pid,
                        "name": pid.upper(),
                        "enabled": True,
                        "archived": False,
                        "type": "python",
                        "entry": f"projects/{pid}/main.py",
                        "args": "--auto --action daily",
                        "utc_time": f"0{i}:00",
                        "timeout_minutes": 60,
                        "retry": 1,
                    }
                    for i, pid in enumerate(("alpha", "beta", "gamma"), 1)
                ],
            },
            factory_dir=factory,
        )
        return factory

    def test_code_diff_detects_modified_new_and_synced_without_leaking_secrets(self) -> None:
        from factory_lib.release_builder import compute_local_code_fingerprints

        factory = self._prepare_factory()
        # 模拟 Mac 上当前已有 alpha（完全一致）与 beta（旧版本），还没有 gamma
        base_fp = compute_local_code_fingerprints(factory)
        remote_fp = {
            k: v for k, v in base_fp.items()
            if not k.startswith("projects/gamma/")
        }
        remote_fp["projects/beta/main.py"] = "0" * 64
        # 模拟 Mac 上 npm install 自动生成的 package-lock.json、.DS_Store 以及项目运行期写出的 runtime/referral-codes.txt，均不得误报 alpha 有改动
        remote_fp["projects/alpha/package-lock.json"] = "a" * 64
        remote_fp["projects/alpha/.DS_Store"] = "b" * 64
        remote_fp["projects/alpha/runtime/referral-codes.txt"] = "c" * 64

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "fingerprints_fetcher": lambda _conn: {
                    "ok": True,
                    "release_id": "releases/rel-old",
                    "files": remote_fp,
                },
                "overview_fetcher": lambda _conn, **_kw: {"online": True, "active_tasks": []},
                "queue_poll_interval": 0.1,
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            code, body = _http_call(f"{base}/api/mac/code-diff?refresh=1")
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertTrue(data["available"])
            self.assertFalse(data["in_sync"])
            self.assertEqual(data["projects"]["alpha"]["status"], "synced")
            self.assertEqual(data["projects"]["beta"]["status"], "modified")
            self.assertEqual(data["projects"]["beta"]["changed_count"], 1)
            self.assertIn("main.py", data["projects"]["beta"]["sample_files"])
            self.assertEqual(data["projects"]["gamma"]["status"], "new")
            self.assertEqual(sorted(data["changed_projects"]), ["beta", "gamma"])
            # 确认敏感与 _dev 文件绝不进入指纹
            self.assertNotIn("wallets.txt", body)
            self.assertNotIn("accounts.csv", body)
            self.assertNotIn("raw.har", body)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_async_deploy_and_idle_auto_queue_lifecycle(self) -> None:
        import time as _time
        import mac_deploy

        factory = self._prepare_factory()
        state_box = {"busy": True, "calls": []}

        def _fake_overview(_conn, **_kw):
            return {
                "online": True,
                "current_release": "releases/rel-20261129-162102",
                "active_tasks": [{"task_id": "sample_proj", "pid": 15874}] if state_box["busy"] else [],
            }

        def _fake_deploy(_conn, built, wait_seconds=30, factory_dir=None, on_stage=None):
            if on_stage:
                on_stage(2, 3, "上传测试包")
                on_stage(3, 3, "原子切换")
            manifest = json.loads(built.manifest_path.read_text(encoding="utf-8"))
            selected = manifest.get("selected_projects", [])
            state_box["calls"].append(selected)
            if state_box["busy"]:
                return mac_deploy.DeployResult(
                    False,
                    built.release_id,
                    75,
                    "远端激活失败 (code=75): ⏳ 存在活跃任务正在运行 (sample_proj(PID=15874))，拒绝切换版本！",
                )
            return mac_deploy.DeployResult(True, built.release_id, 0, f"✅ 原子激活成功: current -> releases/{built.release_id}")

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "overview_fetcher": _fake_overview,
                "deploy_runner": _fake_deploy,
                "queue_poll_interval": 0.08,
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1) 忙碌时发起异步同步：必须快速返回 202，结束后切入 error + busy_blocked=True（绝不卡在 running）
            code, body = _http_call(f"{base}/api/mac/deploy", method="POST", payload={"only": ["alpha"], "async": True})
            self.assertEqual(code, 202)
            self.assertTrue(json.loads(body)["accepted"])

            deadline = _time.time() + 5.0
            final_st = None
            while _time.time() < deadline:
                _, sbody = _http_call(f"{base}/api/mac/deploy/status")
                final_st = json.loads(sbody)["deploy_state"]
                if final_st["status"] != "running":
                    break
                _time.sleep(0.05)
            assert final_st is not None
            self.assertEqual(final_st["status"], "error")
            self.assertTrue(final_st["busy_blocked"])
            self.assertEqual(final_st["busy_tasks"], ["sample_proj(PID=15874)"])

            # 2) 加入空闲自动同步队列，连续追加 alpha 与 beta，应自动合并去重并维持 queued
            code, body = _http_call(f"{base}/api/mac/deploy/queue", method="POST", payload={"only": ["alpha"]})
            self.assertEqual(code, 200)
            code, body = _http_call(f"{base}/api/mac/deploy/queue", method="POST", payload={"only": ["beta", "alpha"]})
            self.assertEqual(code, 200)
            q_st = json.loads(body)["deploy_state"]
            self.assertEqual(q_st["status"], "queued")
            self.assertEqual(q_st["queue"]["projects"], ["alpha", "beta"])

            # 3) 模拟 Mac 运行中任务结束变为 idle -> 后台自动合并同步并切为 done、清空队列
            state_box["busy"] = False
            deadline = _time.time() + 5.0
            done_st = None
            while _time.time() < deadline:
                _, sbody = _http_call(f"{base}/api/mac/deploy/status")
                done_st = json.loads(sbody)["deploy_state"]
                if done_st["status"] == "done":
                    break
                _time.sleep(0.05)
            assert done_st is not None
            self.assertEqual(done_st["status"], "done")
            self.assertEqual(done_st["triggered_by"], "auto_queue")
            self.assertFalse(done_st["queue"]["active"])
            self.assertEqual(state_box["calls"][-1], ["alpha", "beta"])
            self.assertIn("alpha", done_st["project_history"])
            self.assertIn("beta", done_st["project_history"])

            # 4) 关闭横幅后复位为 idle
            code, body = _http_call(f"{base}/api/mac/deploy/dismiss", method="POST")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["deploy_state"]["status"], "idle")

            # 5) 取消排队测试
            state_box["busy"] = True
            _http_call(f"{base}/api/mac/deploy/queue", method="POST", payload={"only": ["gamma"]})
            code, body = _http_call(f"{base}/api/mac/deploy/cancel-queue", method="POST")
            self.assertEqual(code, 200)
            c_st = json.loads(body)["deploy_state"]
            self.assertEqual(c_st["status"], "idle")
            self.assertFalse(c_st["queue"]["active"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_panel_html_script_syntax_and_sync_controls(self) -> None:
        import re as _re
        import shutil as _shutil

        html = (FACTORY_DIR / "web" / "panel.html").read_text(encoding="utf-8")
        for token in (
            'id="deployQueueFromErrBtn"',
            'id="deployModalQueueBtn"',
            "applyDeployState(",
            "isSelectionAlreadySynced(",
            "/api/mac/code-diff",
            "/api/mac/deploy/queue",
            "/api/panel/heartbeat",
            "/api/panel/client-leave",
            "sendPanelHeartbeat(",
            "notifyPanelLeave(",
            'id="proxyPoolCap"',
            'id="mobileHubLink"',
            'id="proxyPoolModal"',
            'id="accountsModal"',
            "setLogLevel('error')",
            "setLogLevel('auth')",
            "openAccountsModal(",
            "rerunFailedAccounts(",
            "compressIndices(",
            "/api/proxy-pool",
            "/api/mac/gas-summary",
            "max-width: min(2360px, 97vw)",
            "<th>累计花费 Gas</th>",
            "renderProjectGasCell(",
            'id="tableGasTotalBadge"',
            'id="refreshGasBtn"',
            "buildEstimateTooltip(",
        ):
            self.assertIn(token, html)

        # 若本机存在 node，对 <script> 内联代码执行真实语法校验
        node_bin = _shutil.which("node")
        if not node_bin:
            for p in Path.home().glob(".workbuddy-ai/binaries/node/versions/*/node.exe"):
                if p.is_file():
                    node_bin = str(p)
                    break
        if node_bin:
            scripts = _re.findall(r"<script>([\s\S]*?)</script>", html)
            self.assertTrue(scripts)
            tmp_js = self.root / "panel_inline_check.js"
            tmp_js.write_text("\n".join(scripts), encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f"panel.html JS 语法检查失败:\n{proc.stderr}")

    def test_disabled_archived_and_removed_projects_excluded_from_scan_and_sync(self) -> None:
        import mac_deploy
        from factory_lib.release_builder import compute_local_code_fingerprints

        factory = self._prepare_factory()
        # 额外放一个已从排期表移除/未登记的目录 removed_proj
        (factory / "projects" / "removed_proj").mkdir(parents=True)
        (factory / "projects" / "removed_proj" / "main.py").write_text("print('removed')\n", encoding="utf-8")

        # 把 beta 设为停用(enabled=False)，gamma 设为归档(archived=True)，仅 alpha 保持启用
        cfg = load_projects_config(factory / "projects.yaml")
        for t in cfg["tasks"]:
            if t["id"] == "beta":
                t["enabled"] = False
            elif t["id"] == "gamma":
                t["enabled"] = False
                t["archived"] = True
        save_projects_config(factory / "projects.yaml", cfg, factory_dir=factory)

        # 模拟 Mac 上 alpha 一致，beta/gamma/removed_proj 均在本地改动或不存在
        base_fp = compute_local_code_fingerprints(factory, only_projects=["alpha"])
        captured_selected: list[list[str]] = []

        def _fake_deploy(_conn, built, wait_seconds=30, factory_dir=None, on_stage=None):
            manifest = json.loads(built.manifest_path.read_text(encoding="utf-8"))
            captured_selected.append(list(manifest.get("selected_projects") or []))
            return mac_deploy.DeployResult(True, built.release_id, 0, "ok")

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "fingerprints_fetcher": lambda _conn: {
                    "ok": True,
                    "release_id": "releases/rel-cur",
                    "files": dict(base_fp),
                },
                "overview_fetcher": lambda _conn, **_kw: {
                    "online": True,
                    "active_tasks": [{"task_id": "DOW", "pid": 999}],
                },
                "deploy_runner": _fake_deploy,
                "queue_poll_interval": 0.2,
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1) code-diff 仅扫描启用中的 alpha，忽略停用的 beta、归档的 gamma 与已移除的 removed_proj
            code, body = _http_call(f"{base}/api/mac/code-diff?refresh=1")
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertTrue(data["in_sync"])
            self.assertEqual(data["enabled_projects"], ["alpha"])
            self.assertEqual(sorted(data["skipped_inactive_projects"]), ["beta", "gamma"])
            self.assertEqual(list(data["projects"].keys()), ["alpha"])
            self.assertNotIn("beta", data["projects"])
            self.assertNotIn("gamma", data["projects"])
            self.assertNotIn("removed_proj", data["projects"])

            # 2) 针对已停用或已移除项目请求同步/排队应被拒绝 (400)
            code, _ = _http_call(f"{base}/api/mac/deploy", method="POST", payload={"only": ["beta"]})
            self.assertEqual(code, 400)
            code, _ = _http_call(f"{base}/api/mac/deploy/queue", method="POST", payload={"only": ["removed_proj"]})
            self.assertEqual(code, 400)

            # 3) 全量同步 (only=[]) 仅打包当前启用中的 ["alpha"]，绝不包含停用/归档/已移除项目
            code, body = _http_call(f"{base}/api/mac/deploy", method="POST", payload={"only": []})
            self.assertEqual(code, 200, body)
            self.assertEqual(captured_selected[-1], ["alpha"])

            # 4) alpha 加入排队后若在面板停用 alpha，应自动从队列清理并复位为 idle
            from unittest.mock import patch as _patch

            code, _ = _http_call(f"{base}/api/mac/deploy/queue", method="POST", payload={"only": ["alpha"]})
            self.assertEqual(code, 200)
            with _patch("panel_server.sync_projects_yaml_to_mac", return_value={"ok": True, "synced": False, "message": "mock"}):
                code, _ = _http_call(f"{base}/api/tasks/alpha/toggle", method="POST", payload={"enabled": False})
            self.assertEqual(code, 200)
            _, sbody = _http_call(f"{base}/api/mac/deploy/status")
            st = json.loads(sbody)["deploy_state"]
            self.assertEqual(st["status"], "idle")
            self.assertFalse(st["queue"]["active"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_code_diff_ignores_non_runtime_and_separates_base_only(self) -> None:
        from factory_lib.release_builder import compute_local_code_fingerprints

        factory = self._prepare_factory()
        # 为 alpha / beta / gamma 准备文档、测试、底座与自声明保留文件
        (factory / "projects" / "alpha" / "core").mkdir(parents=True)
        (factory / "projects" / "alpha" / "core" / "accountStore.js").write_text("v1\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "test").mkdir(parents=True)
        (factory / "projects" / "alpha" / "test" / "unit.test.js").write_text("t1\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "CHANGELOG.md").write_text("# v1\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "启动_Win.bat").write_text("@echo off\n", encoding="utf-8")

        (factory / "projects" / "beta" / "utils").mkdir(parents=True)
        (factory / "projects" / "beta" / "utils" / "captcha.js").write_text("cap v1\n", encoding="utf-8")
        (factory / "projects" / "beta" / ".autofactory_project").write_text(
            json.dumps({"preserve_base_files": ["utils/captcha.js"]}),
            encoding="utf-8",
        )

        (factory / "projects" / "gamma" / "app").mkdir(parents=True)
        (factory / "projects" / "gamma" / "app" / "worker.py").write_text("w1\n", encoding="utf-8")
        (factory / "projects" / "gamma" / "CHANGELOG.md").write_text("# g1\n", encoding="utf-8")

        # 仅 Windows 本地使用的根目录文件
        (factory / "core_lib" / "js_lib").mkdir(parents=True)
        (factory / "core_lib" / "js_lib" / "base.js").write_text("b1\n", encoding="utf-8")
        (factory / "templates" / "js_project").mkdir(parents=True)
        (factory / "templates" / "js_project" / "index.js").write_text("tpl1\n", encoding="utf-8")
        (factory / "factory_lib").mkdir(parents=True)
        (factory / "factory_lib" / "release_builder.py").write_text("rb1\n", encoding="utf-8")
        (factory / "factory_lib" / "mac_control.py").write_text("mc1\n", encoding="utf-8")

        # 以当前快照作为 Mac 远端基线
        remote_fp = compute_local_code_fingerprints(factory)

        # 场景 1：仅改动非 Mac 运行文件（文档/测试/启动脚本/Windows 控制层）+ alpha 通用底座微调
        (factory / "projects" / "alpha" / "CHANGELOG.md").write_text("# v2\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "test" / "unit.test.js").write_text("t2\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "启动_Win.bat").write_text("@echo v2\n", encoding="utf-8")
        (factory / "projects" / "alpha" / "core" / "accountStore.js").write_text("v2\n", encoding="utf-8")
        (factory / "core_lib" / "js_lib" / "base.js").write_text("b2\n", encoding="utf-8")
        (factory / "templates" / "js_project" / "index.js").write_text("tpl2\n", encoding="utf-8")
        (factory / "factory_lib" / "release_builder.py").write_text("rb2\n", encoding="utf-8")
        (factory / "factory_lib" / "mac_control.py").write_text("mc2\n", encoding="utf-8")

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "fingerprints_fetcher": lambda _conn: {
                    "ok": True,
                    "release_id": "releases/rel-base",
                    "files": dict(remote_fp),
                },
                "overview_fetcher": lambda _conn, **_kw: {"online": True, "active_tasks": []},
                "queue_poll_interval": 0.2,
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            code, body = _http_call(f"{base}/api/mac/code-diff?refresh=1")
            self.assertEqual(code, 200)
            d1 = json.loads(body)
            self.assertTrue(d1["in_sync"], f"纯底座微调与非运行文件不应触发待同步提醒: {d1}")
            self.assertEqual(d1["changed_projects"], [])
            self.assertEqual(d1["base_only_projects"], ["alpha"])
            self.assertEqual(d1["projects"]["alpha"]["status"], "base_only")
            self.assertEqual(d1["projects"]["alpha"]["changed_count"], 0)
            self.assertEqual(d1["projects"]["alpha"]["base_changed_count"], 1)
            self.assertEqual(d1["projects"]["alpha"]["base_sample_files"], ["core/accountStore.js"])
            self.assertFalse(d1["core"]["changed"])

            # 场景 2：改动 beta 的 preserve_base_files (utils/captcha.js)、gamma 业务代码+CHANGELOG 与 scheduler.py
            (factory / "projects" / "beta" / "utils" / "captcha.js").write_text("cap v2\n", encoding="utf-8")
            (factory / "projects" / "gamma" / "CHANGELOG.md").write_text("# g2\n", encoding="utf-8")
            (factory / "projects" / "gamma" / "app" / "worker.py").write_text("w2\n", encoding="utf-8")
            (factory / "scheduler.py").write_text("print('sched v2')\n", encoding="utf-8")

            code, body = _http_call(f"{base}/api/mac/code-diff?refresh=1")
            self.assertEqual(code, 200)
            d2 = json.loads(body)
            self.assertFalse(d2["in_sync"])
            self.assertEqual(sorted(d2["changed_projects"]), ["beta", "gamma"])
            self.assertEqual(d2["base_only_projects"], ["alpha"])
            self.assertEqual(d2["projects"]["beta"]["status"], "modified")
            self.assertEqual(d2["projects"]["beta"]["sample_files"], ["utils/captcha.js"])
            self.assertEqual(d2["projects"]["gamma"]["status"], "modified")
            self.assertEqual(d2["projects"]["gamma"]["changed_count"], 1)
            self.assertEqual(d2["projects"]["gamma"]["sample_files"], ["app/worker.py"])
            self.assertTrue(d2["core"]["changed"])
            self.assertIn("scheduler.py", d2["core"]["sample_files"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_auto_exit_on_browser_close_refresh_guard_and_single_instance(self) -> None:
        import time as _time
        import panel_server as _ps

        factory = self._prepare_factory()
        busy_flag = {"busy": False}
        exit_event = threading.Event()

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "overview_fetcher": lambda _conn, **_kw: {"online": True, "active_tasks": []},
                "queue_poll_interval": 0.2,
            },
            lifecycle_kwargs={
                "auto_exit_on_close": False,
                "close_grace_seconds": 0.35,
                "heartbeat_timeout_seconds": 5.0,
                "initial_connect_timeout_seconds": 10.0,
                "poll_interval_seconds": 0.05,
                "can_exit_check": lambda: not busy_flag["busy"],
                "on_auto_exit": lambda: (exit_event.set(), srv.shutdown()),
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        port = srv.server_port
        base = f"http://127.0.0.1:{port}"
        try:
            # 1) ping 正常，且再次执行 panel_server.main(--auto-exit-on-close --no-browser) 应单实例复用并激活 auto_exit
            code, body = _http_call(f"{base}/api/panel/ping")
            self.assertEqual(code, 200)
            pinfo = json.loads(body)
            self.assertEqual(pinfo["app"], "auto-factory-panel")
            self.assertFalse(pinfo["lifecycle"]["auto_exit_on_close"])

            rc = _ps.main(
                [
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--factory-dir",
                    str(factory),
                    "--no-browser",
                    "--auto-exit-on-close",
                ]
            )
            self.assertEqual(rc, 0)
            _, body2 = _http_call(f"{base}/api/panel/ping")
            self.assertTrue(json.loads(body2)["lifecycle"]["auto_exit_on_close"])

            # 2) 模拟打开 2 个标签页，仅关闭其中 1 个不得退出
            _http_call(f"{base}/api/panel/heartbeat", method="POST", payload={"client_id": "tab-1"})
            _http_call(f"{base}/api/panel/heartbeat", method="POST", payload={"client_id": "tab-2"})
            _http_call(f"{base}/api/panel/client-leave", method="POST", payload={"client_id": "tab-1"})
            _time.sleep(0.5)
            self.assertFalse(exit_event.is_set())

            # 3) 模拟 F5 刷新：关闭 tab-2 后在宽限期内快速连入 tab-3，不得退出
            _http_call(f"{base}/api/panel/client-leave", method="POST", payload={"client_id": "tab-2"})
            _time.sleep(0.1)
            _http_call(f"{base}/api/panel/heartbeat", method="POST", payload={"client_id": "tab-3"})
            _time.sleep(0.5)
            self.assertFalse(exit_event.is_set())

            # 4) 模拟同步进行中关闭全部标签页：不得中途掐断，等同步结束后立刻自动退出
            busy_flag["busy"] = True
            _http_call(f"{base}/api/panel/client-leave", method="POST", payload={"client_id": "tab-3"})
            _time.sleep(0.55)
            self.assertFalse(exit_event.is_set(), "同步进行中不应强行退出后台服务")

            busy_flag["busy"] = False
            self.assertTrue(exit_event.wait(timeout=2.0), "同步结束且无活跃浏览器页面后应自动退出")
            th.join(timeout=2.0)
            self.assertFalse(th.is_alive())
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass
            srv.server_close()

    def test_silent_panel_vbs_launcher_exists_and_is_pure_ascii(self) -> None:
        vbs_path = FACTORY_DIR / "一键启动监控面板.vbs"
        self.assertTrue(vbs_path.is_file(), "根目录缺少 一键启动监控面板.vbs")
        raw = vbs_path.read_bytes()
        self.assertTrue(raw.isascii(), "一键启动监控面板.vbs 必须为纯 ASCII 以防中文 Windows 代码页乱码")
        text = raw.decode("ascii")
        self.assertIn("--auto-exit-on-close", text)
        self.assertIn("--headless-log", text)
        self.assertIn("shell.Run cmd, 0, False", text)

    def test_proxy_pool_and_sanitized_accounts_api(self) -> None:
        from datetime import datetime, timezone

        factory = self._prepare_factory()
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # 构造项目 alpha 的当日台账（包含成功、失败、已完成跳过、冷却跳过及含占位敏感词的报错原因）
        daily_dir = factory / "projects" / "alpha" / "data" / "daily"
        daily_dir.mkdir(parents=True, exist_ok=True)
        full_addr_1 = "0x1234567890abcdef1234567890abcdef12345678"
        full_addr_2 = "0xabcdef1234567890abcdef1234567890abcdef12"
        csv_text = "\n".join([
            "序号,钱包地址,状态,积分,失败原因,更新时间",
            f"1,{full_addr_1},成功,120,,{today_utc} 01:00:00",
            f"2,{full_addr_2},失败,0,HTTP 401 auth_token=example12345678901234567890,{today_utc} 01:02:00",
            f"3,{full_addr_1},跳过,120,今日已完成,{today_utc} 01:03:00",
            f"4,{full_addr_2},冷却中,0,24h冷却限制,{today_utc} 01:04:00",
            f"5,{full_addr_2},失败,0,代理超时,{today_utc} 01:05:00",
        ]) + "\n"
        (daily_dir / f"daily_tasks_{today_utc}.csv").write_text(csv_text, encoding="utf-8-sig")

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "overview_fetcher": lambda _conn, **_kw: {"online": True, "active_tasks": []},
                "queue_poll_interval": 0.2,
            },
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            # 1) 无快照时 /api/proxy-pool 优雅返回 available=False（不误读宿主机 M:\）
            code, body = _http_call(f"{base}/api/proxy-pool")
            self.assertEqual(code, 200)
            p0 = json.loads(body)
            self.assertTrue(p0["ok"])
            self.assertFalse(p0["available"])

            # 2) 写入临时目录 shared/live_clash_ports.json 后正确聚合统计
            shared_dir = factory / "shared"
            shared_dir.mkdir(parents=True, exist_ok=True)
            (shared_dir / "live_clash_ports.json").write_text(
                json.dumps({
                    "ports": [7000, 7001, 7010],
                    "live_count": 3,
                    "total_listeners": 5,
                    "latency_ms": {"7000": 120, "7001": 240, "7010": 180},
                    "unique_ip_count": 3,
                    "subnet_24_count": 2,
                    "updated_at": f"{today_utc}T01:10:00Z",
                    "source": "mihomo-test",
                }),
                encoding="utf-8",
            )
            code, body = _http_call(f"{base}/api/proxy-pool")
            self.assertEqual(code, 200)
            p1 = json.loads(body)
            self.assertTrue(p1["available"])
            self.assertEqual(p1["live_count"], 3)
            self.assertEqual(p1["total_listeners"], 5)
            self.assertEqual(p1["port_range"], "7000–7010")
            self.assertEqual(p1["median_latency_ms"], 180.0)
            self.assertEqual(p1["unique_ip_count"], 3)
            self.assertEqual(p1["subnet_24_count"], 2)

            # 3) /api/tasks/alpha/accounts 返回严格脱敏台账与精准失败编号
            code, body = _http_call(f"{base}/api/tasks/alpha/accounts?date={today_utc}")
            self.assertEqual(code, 200)
            acct = json.loads(body)
            self.assertTrue(acct["available"])
            self.assertEqual(acct["failed_indices"], [2, 5])
            self.assertEqual(acct["failed_range"], "2,5")
            self.assertEqual(acct["summary"]["completed"], 1)
            self.assertEqual(acct["summary"]["failed"], 2)
            self.assertEqual(acct["summary"]["skipped_done"], 1)
            self.assertEqual(acct["summary"]["skipped_other"], 1)
            # 确认绝不泄露完整地址与原始 token
            self.assertNotIn(full_addr_1, body)
            self.assertNotIn(full_addr_2, body)
            self.assertNotIn("example12345678901234567890", body)

            # 4) 反例安全边界：非法 ID / 未登记 ID / 非法日期均精确拦截
            code_bad_id, _ = _http_call(f"{base}/api/tasks/bad$id/accounts")
            self.assertEqual(code_bad_id, 400)
            code_missing, _ = _http_call(f"{base}/api/tasks/not_registered/accounts")
            self.assertEqual(code_missing, 404)
            code_bad_date, _ = _http_call(f"{base}/api/tasks/alpha/accounts?date=invalid-date")
            self.assertEqual(code_bad_date, 400)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mac_log_tail_4_level_filtering(self) -> None:
        from factory_lib.mac_control import fetch_mac_log_tail

        conn = MacConnection(host="192.0.2.10", user="tester", port=22, root_dir="~/auto-factory")
        mixed_log = "\n".join([
            "[01:00:00] [INFO] 开始执行日常任务",
            "[01:00:05] [INFO] 台账汇总：完成 10，失败 0",
            "[01:00:10] [WARN] ⚠️ 端口 7001 延迟偏高，重试中",
            "[01:00:15] [ERROR] ❌ 广播交易异常: timeout",
            "[01:00:20] [ERROR] [AUTH_EXPIRED] HTTP 401 Unauthorized 登录已过期",
        ])

        def _fake_runner(cmd: list[str], timeout: int = 12) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({
                    "ok": True,
                    "file": "2026-12-07.log",
                    "rel_path": "projects/alpha/2026-12-07.log",
                    "exists": True,
                    "size_bytes": len(mixed_log.encode("utf-8")),
                    "lines": 100,
                    "content": mixed_log,
                }),
                stderr="",
            )

        res_all = fetch_mac_log_tail(conn, "projects/alpha/2026-12-07.log", lines=100, level="all", runner=_fake_runner)
        self.assertEqual(res_all["level"], "all")
        self.assertEqual(len(res_all["content"].splitlines()), 5)

        res_strict = fetch_mac_log_tail(conn, "projects/alpha/2026-12-07.log", lines=100, level="error", runner=_fake_runner)
        self.assertEqual(res_strict["level"], "error")
        self.assertNotIn("延迟偏高", res_strict["content"])
        self.assertNotIn("失败 0", res_strict["content"])
        self.assertIn("广播交易异常", res_strict["content"])
        self.assertIn("AUTH_EXPIRED", res_strict["content"])

        res_warn_err = fetch_mac_log_tail(conn, "projects/alpha/2026-12-07.log", lines=100, level="errors", runner=_fake_runner)
        self.assertEqual(res_warn_err["level"], "errors")
        self.assertIn("延迟偏高", res_warn_err["content"])
        self.assertIn("广播交易异常", res_warn_err["content"])
        self.assertNotIn("失败 0", res_warn_err["content"])

        res_auth = fetch_mac_log_tail(conn, "projects/alpha/2026-12-07.log", lines=100, level="auth", runner=_fake_runner)
        self.assertEqual(res_auth["level"], "auth")
        self.assertEqual(len(res_auth["content"].splitlines()), 1)
        self.assertIn("HTTP 401 Unauthorized", res_auth["content"])

        res_unknown = fetch_mac_log_tail(conn, "projects/alpha/2026-12-07.log", lines=100, level="unknown_lvl", runner=_fake_runner)
        self.assertEqual(res_unknown["level"], "all")
        self.assertEqual(len(res_unknown["content"].splitlines()), 5)

    def test_billing_gas_sqlite_summary_and_panel_endpoint_cache(self) -> None:
        import sqlite3
        from factory_lib.mac_control import summarize_billing_gas_sqlite

        db_path = self.root / "test_hub.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE billing_projects (
                id INTEGER PRIMARY KEY,
                source_kind TEXT,
                source_key TEXT,
                network TEXT,
                gas_symbol TEXT
            );
            CREATE TABLE billing_entries (
                id INTEGER PRIMARY KEY,
                project_id INTEGER,
                kind TEXT,
                status TEXT,
                asset_key TEXT,
                amount_raw TEXT,
                amount_usd TEXT,
                amount_cny TEXT,
                is_reversed INTEGER DEFAULT 0,
                reverses_id INTEGER
            );
            INSERT INTO billing_projects VALUES (1, 'af', 'alpha', 'BSC', 'BNB');
            INSERT INTO billing_projects VALUES (2, 'af', 'beta', 'BASE-SEPOLIA', 'ETH');
            INSERT INTO billing_projects VALUES (3, 'af', 'gamma', 'OFFCHAIN', '');
            -- alpha: 2 笔 confirmed + 1 笔冲销 + 1 笔待定价 + 1 笔非 gas 忽略
            INSERT INTO billing_entries VALUES (1, 1, 'gas', 'confirmed', 'BNB', '0.015', '9.00', '65.00', 0, NULL);
            INSERT INTO billing_entries VALUES (2, 1, 'gas', 'confirmed', 'BNB', '0.005', '3.00', '21.00', 1, NULL);
            INSERT INTO billing_entries VALUES (3, 1, 'gas', 'confirmed', 'BNB', '-0.005', '-3.00', '-21.00', 0, 2);
            INSERT INTO billing_entries VALUES (4, 1, 'gas', 'unpriced', 'BNB', '0.002', '0', '0', 0, NULL);
            INSERT INTO billing_entries VALUES (5, 1, 'op_cost', 'confirmed', 'USD', '10', '10', '72', 0, NULL);
            -- beta: 测试网 Gas
            INSERT INTO billing_entries VALUES (6, 2, 'gas', 'testnet', 'ETH', '0.0042', '0', '0', 0, NULL);
            """
        )
        conn.commit()
        conn.close()

        summary = summarize_billing_gas_sqlite(db_path)
        self.assertTrue(summary["available"])
        p_alpha = summary["projects"]["alpha"]
        self.assertEqual(p_alpha["gas_type"], "mainnet")
        self.assertEqual(p_alpha["gas_by_asset"], {"BNB": "0.015"})
        self.assertEqual(p_alpha["unpriced_gas_by_asset"], {"BNB": "0.002"})
        self.assertAlmostEqual(p_alpha["gas_usd"], 9.0, places=4)
        self.assertEqual(p_alpha["unpriced_count"], 1)

        p_beta = summary["projects"]["beta"]
        self.assertEqual(p_beta["gas_type"], "testnet")
        self.assertEqual(p_beta["testnet_gas_by_asset"], {"ETH": "0.0042"})
        self.assertEqual(p_beta["gas_by_asset"], {})

        p_gamma = summary["projects"]["gamma"]
        self.assertEqual(p_gamma["gas_type"], "offchain")

        # 验证 /api/mac/gas-summary 路由与 30s 缓存 / ?refresh=1 强刷
        factory = self._prepare_factory()
        calls = {"n": 0}

        def _fake_gas_fetcher(_conn):
            calls["n"] += 1
            return summary

        srv = make_panel_server(
            "127.0.0.1",
            0,
            factory_dir=factory,
            coordinator_kwargs={
                "overview_fetcher": lambda _conn, **_kw: {"online": True, "active_tasks": []},
                "queue_poll_interval": 0.2,
            },
            gas_summary_fetcher=_fake_gas_fetcher,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            code1, body1 = _http_call(f"{base}/api/mac/gas-summary")
            self.assertEqual(code1, 200)
            self.assertEqual(json.loads(body1)["projects"]["alpha"]["gas_by_asset"], {"BNB": "0.015"})
            self.assertEqual(calls["n"], 1)

            # 第二次命中缓存不再重复调 SSH
            code2, _ = _http_call(f"{base}/api/mac/gas-summary")
            self.assertEqual(code2, 200)
            self.assertEqual(calls["n"], 1)

            # ?refresh=1 强刷
            code3, _ = _http_call(f"{base}/api/mac/gas-summary?refresh=1")
            self.assertEqual(code3, 200)
            self.assertEqual(calls["n"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gas_estimator_l2_fee_rpc_failover_cache_and_privacy(self) -> None:
        from factory_lib.gas_estimator import (
            enrich_gas_summary_with_estimates,
            fetch_avg_gas_for_txs,
            fetch_live_token_prices,
            parse_receipt_fee_native,
        )

        # 1) 验证 OP Stack L2 回执包含 l1Fee 精准换算
        l2_rc = {
            "gasUsed": hex(50_000),
            "effectiveGasPrice": hex(1_000_000),  # 0.001 gwei -> 5e10 wei
            "l1Fee": hex(200_000_000_000),        # 2e11 wei
        }
        fee_eth = parse_receipt_fee_native(l2_rc)
        self.assertIsNotNone(fee_eth)
        self.assertAlmostEqual(fee_eth, 2.5e-7, places=12)

        # 2) 验证首个 RPC 报 403 时自动无缝切第二个 RPC
        rpc_calls: list[str] = []

        def _failover_http(url: str, payload: Any = None, timeout: float = 6.0) -> Any:
            rpc_calls.append(url)
            if len(rpc_calls) == 1:
                raise RuntimeError("HTTP 403 Forbidden")
            return [
                {"id": 0, "result": {"gasUsed": hex(50_000), "effectiveGasPrice": hex(50_000_000)}},
                {"id": 1, "result": {"gasUsed": hex(70_000), "effectiveGasPrice": hex(50_000_000)}},
            ]

        sample_tx_1 = "0x" + "a1" * 32
        sample_tx_2 = "0x" + "b2" * 32
        avg_res = fetch_avg_gas_for_txs("BSC", [sample_tx_1, sample_tx_2], http_fetcher=_failover_http)
        self.assertEqual(len(rpc_calls), 2)
        self.assertEqual(avg_res["sample_count"], 2)
        self.assertAlmostEqual(avg_res["avg_gas_native"], 0.000003, places=9)

        # 3) 验证实时币价优先 Binance，失败平滑降级 Mac 账本报价
        px_ok = fetch_live_token_prices(
            ["BNB", "ETH"],
            fallback_quotes={"BNB": 400.0, "ETH": 1400.0},
            http_fetcher=lambda _u, _p=None, _t=5.0: [
                {"symbol": "BNBUSDT", "price": "500.00"},
                {"symbol": "ETHUSDT", "price": "2000.00"},
            ],
        )
        self.assertEqual(px_ok["source"], "binance")
        self.assertEqual(px_ok["prices_usd"]["BNB"], 500.0)
        self.assertEqual(px_ok["prices_usd"]["ETH"], 2000.0)

        px_fb = fetch_live_token_prices(
            ["BNB"],
            fallback_quotes={"BNB": 420.5},
            http_fetcher=lambda _u, _p=None, _t=5.0: (_ for _ in ()).throw(RuntimeError("offline")),
        )
        self.assertEqual(px_fb["source"], "billing_quote")
        self.assertEqual(px_fb["prices_usd"]["BNB"], 420.5)

        # 4) 验证累计预估公式、磁盘缓存命中与严格剥离 sample_txs 防泄露
        cache_file = self.root / "gas_est_cache.json"
        mac_raw = {
            "ok": True,
            "available": True,
            "quotes_usd": {"BNB": 450.0, "ETH": 1500.0},
            "projects": {
                "DOW": {
                    "network": "BSC",
                    "gas_symbol": "BNB",
                    "gas_type": "mainnet",
                    "gas_by_asset": {},
                    "unpriced_gas_by_asset": {},
                    "testnet_gas_by_asset": {},
                    "gas_usd": 0.0,
                    "gas_cny": 0.0,
                    "unpriced_count": 0,
                    "testnet_count": 0,
                    "entry_count": 0,
                    "checkin_days": 10,
                    "checkin_count": 1000,
                    "sample_txs": [sample_tx_1],
                },
                "SakuraFields": {
                    "network": "OFFCHAIN",
                    "gas_symbol": "",
                    "gas_type": "offchain",
                    "gas_by_asset": {},
                    "unpriced_gas_by_asset": {},
                    "testnet_gas_by_asset": {},
                    "gas_usd": 0.0,
                    "gas_cny": 0.0,
                    "unpriced_count": 0,
                    "testnet_count": 0,
                    "entry_count": 0,
                    "checkin_days": 10,
                    "checkin_count": 500,
                    "sample_txs": [],
                },
            },
            "totals": {
                "gas_by_asset": {},
                "unpriced_gas_by_asset": {},
                "testnet_gas_by_asset": {},
                "gas_usd": 0.0,
                "gas_cny": 0.0,
                "unpriced_count": 0,
            },
        }

        avg_calls = {"n": 0}
        px_calls = {"n": 0}

        def _mock_avg(_net: str, _txs: list[str]) -> dict[str, Any]:
            avg_calls["n"] += 1
            return {"avg_gas_native": 0.000002, "sample_count": 5, "rpc_used": "mock"}

        def _mock_px(_syms: list[str], fallback_quotes: Any = None) -> dict[str, Any]:
            px_calls["n"] += 1
            return {"prices_usd": {"BNB": 500.0}, "source": "binance", "updated_at": "2026-12-08 15:30 UTC"}

        res1 = enrich_gas_summary_with_estimates(
            mac_raw,
            cache_path=cache_file,
            now_ts=1000.0,
            price_fetcher=_mock_px,
            avg_gas_fetcher=_mock_avg,
        )
        self.assertEqual(avg_calls["n"], 1)
        self.assertEqual(px_calls["n"], 1)
        # sample_txs 必须被彻底剥离
        self.assertNotIn("sample_txs", res1["projects"]["DOW"])
        self.assertNotIn(sample_tx_1, json.dumps(res1))
        # 1000 * 0.000002 BNB = 0.002 BNB * $500 = $1.00
        est = res1["projects"]["DOW"]["estimate"]
        self.assertTrue(est["available"])
        self.assertEqual(est["estimated_gas_native"], "0.002")
        self.assertAlmostEqual(est["estimated_gas_usd"], 1.0, places=4)
        self.assertEqual(res1["totals"]["combined_by_asset"], {"BNB": "0.002"})
        self.assertAlmostEqual(res1["totals"]["combined_usd"], 1.0, places=4)
        self.assertNotIn("estimate", res1["projects"]["SakuraFields"])

        # 第二次 60 秒后读取应全部命中磁盘缓存，零重复外网调用
        res2 = enrich_gas_summary_with_estimates(
            mac_raw,
            cache_path=cache_file,
            now_ts=1060.0,
            price_fetcher=_mock_px,
            avg_gas_fetcher=_mock_avg,
        )
        self.assertEqual(avg_calls["n"], 1)
        self.assertEqual(px_calls["n"], 1)
        self.assertAlmostEqual(res2["totals"]["combined_usd"], 1.0, places=4)

        # force_refresh=True 强制重拉
        enrich_gas_summary_with_estimates(
            mac_raw,
            cache_path=cache_file,
            force_refresh=True,
            now_ts=1061.0,
            price_fetcher=_mock_px,
            avg_gas_fetcher=_mock_avg,
        )
        self.assertEqual(avg_calls["n"], 2)
        self.assertEqual(px_calls["n"], 2)

        # 5) 验证含邀请分项（转Gas + 邀请号签到 + 邀请归集）的累计叠加与严格去敏
        inv_tx_fund = "0x" + "c3" * 32
        inv_tx_ck = "0x" + "d4" * 32
        inv_tx_sw = "0x" + "e5" * 32
        jc_raw = {
            "ok": True,
            "available": True,
            "quotes_usd": {"BNB": 500.0},
            "projects": {
                "demo_chain": {
                    "network": "BSC",
                    "gas_symbol": "BNB",
                    "gas_type": "mainnet",
                    "gas_by_asset": {},
                    "unpriced_gas_by_asset": {},
                    "testnet_gas_by_asset": {},
                    "gas_usd": 0.0,
                    "gas_cny": 0.0,
                    "unpriced_count": 0,
                    "testnet_count": 0,
                    "entry_count": 0,
                    "checkin_days": 17,
                    "checkin_count": 1000,
                    "sample_txs": [sample_tx_1],
                    "extra_tx_parts": {
                        "invite_fund": {"count": 10000, "sample_txs": [inv_tx_fund]},
                        "invite_checkin": {"count": 10000, "sample_txs": [inv_tx_ck]},
                        "invite_sweep": {"count": 500, "sample_txs": [inv_tx_sw]},
                    },
                }
            },
            "totals": {
                "gas_by_asset": {},
                "unpriced_gas_by_asset": {},
                "testnet_gas_by_asset": {},
                "gas_usd": 0.0,
                "gas_cny": 0.0,
                "unpriced_count": 0,
            },
        }

        def _mock_jc_avg(_net: str, txs: list[str]) -> dict[str, Any]:
            h0 = txs[0]
            if h0 in (inv_tx_fund, inv_tx_sw):
                return {"avg_gas_native": 0.000001, "sample_count": 5, "rpc_used": "mock"}
            return {"avg_gas_native": 0.000003, "sample_count": 5, "rpc_used": "mock"}

        jc_out = enrich_gas_summary_with_estimates(
            jc_raw,
            cache_path=self.root / "jc_cache.json",
            now_ts=2000.0,
            price_fetcher=_mock_px,
            avg_gas_fetcher=_mock_jc_avg,
        )
        # 主号签到 1000*0.000003=0.003 + 邀请转gas 10000*0.000001=0.01 + 邀请签到 10000*0.000003=0.03 + 归集 500*0.000001=0.0005 = 0.0435 BNB * $500 = $21.75
        jc_est = jc_out["projects"]["demo_chain"]["estimate"]
        self.assertEqual(jc_est["estimated_gas_native"], "0.0435")
        self.assertAlmostEqual(jc_est["estimated_gas_usd"], 21.75, places=4)
        self.assertEqual(jc_est["invite_count"], 10000)
        self.assertEqual(jc_est["total_tx_count"], 21500)
        self.assertEqual([b["key"] for b in jc_est["breakdown"]], ["checkin", "invite_fund", "invite_checkin", "invite_sweep"])
        # 严格剥离所有 extra_tx_parts 与 sample_txs
        dumped = json.dumps(jc_out)
        self.assertNotIn("extra_tx_parts", dumped)
        self.assertNotIn("sample_txs", dumped)
        for h in (sample_tx_1, inv_tx_fund, inv_tx_ck, inv_tx_sw):
            self.assertNotIn(h, dumped)


class PotetoUpgradeFeaturesTests(unittest.TestCase):
    """验证 14 天健康心跳条、7 次耗时趋势、增量日志流、逾期未启动告警、失败单号自动收尾补跑与免停机热部署契约。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_14d_heartbeat_duration_trend_overdue_and_auth_expiry(self) -> None:
        from datetime import datetime, timezone
        from factory_lib.daily_metrics import build_daily_report, record_task_duration

        shared = self.root / "shared"
        logs_dir = shared / "logs"
        alpha_daily = shared / "projects" / "alpha" / "data" / "daily"
        alpha_daily.mkdir(parents=True)
        (logs_dir / "projects" / "alpha").mkdir(parents=True)
        (logs_dir / "projects" / "beta").mkdir(parents=True)
        (logs_dir / "projects" / "gamma").mkdir(parents=True)

        # 构造 alpha 近几天不同状态的历史台账：12-06 全绿、12-07 部分失败、12-08 全失败、12-09(今日) 全绿
        (alpha_daily / "daily_tasks_2026-12-06.csv").write_text(
            "序号,钱包摘要,状态\n1,0x123456…example,已完成\n2,0x123457…example,已完成\n",
            encoding="utf-8-sig",
        )
        (alpha_daily / "daily_tasks_2026-12-07.csv").write_text(
            "序号,钱包摘要,状态\n1,0x123456…example,已完成\n2,0x123457…example,失败\n",
            encoding="utf-8-sig",
        )
        (alpha_daily / "daily_tasks_2026-12-08.csv").write_text(
            "序号,钱包摘要,状态\n1,0x123456…example,失败\n2,0x123457…example,失败\n",
            encoding="utf-8-sig",
        )
        (alpha_daily / "daily_tasks_2026-12-09.csv").write_text(
            "序号,钱包摘要,状态\n1,0x123456…example,已完成\n2,0x123457…example,已完成\n",
            encoding="utf-8-sig",
        )
        # 即使 alpha 今日早期日志曾出现过 401，因最终 2/2 全部 100% 完成，绝不能误报 auth_expired
        (logs_dir / "projects" / "alpha" / "2026-12-09.log").write_text(
            "===== 启动任务 alpha =====\n401 unauthorized retrying...\n✅ 全部完成\n",
            encoding="utf-8",
        )
        for d_s, sec in (("2026-12-06", 100.0), ("2026-12-07", 110.0), ("2026-12-08", 90.0), ("2026-12-09", 240.0)):
            record_task_duration(shared, "alpha", sec, "SUCCESS", utc_date=d_s)

        # beta: 原定 01:00 UTC，当前 03:00 UTC (逾期 120m)，0 启动 0 台账 -> 必须检出 OVERDUE
        # gamma: 启动后报 Cookie 过期且失败 -> 必须检出 auth_expired=True；并验证无 durations JSON 时从日志自动回填耗时
        (logs_dir / "projects" / "gamma" / "2026-12-08.log").write_text(
            "[2026-12-08 02:00:00 UTC] 启动任务 gamma\n[2026-12-08 02:02:00 UTC] 运行完成 (耗时 120.5s)\n",
            encoding="utf-8",
        )
        (logs_dir / "projects" / "gamma" / "2026-12-09.log").write_text(
            "===== 启动任务 gamma =====\n❌ [AUTH_EXPIRED] cookie 过期 YOUR_EXAMPLE_123456\n",
            encoding="utf-8",
        )

        tasks = [
            {"id": "alpha", "name": "Alpha", "enabled": True, "archived": False, "utc_time": "01:00"},
            {"id": "beta", "name": "Beta", "enabled": True, "archived": False, "utc_time": "01:00", "grace_minutes": 30},
            {"id": "gamma", "name": "Gamma", "enabled": True, "archived": False, "utc_time": "02:00"},
        ]
        now_dt = datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc)
        rep = build_daily_report(
            self.root,
            tasks,
            {"utc_date": "2026-12-09", "runs": {"gamma": {"status": "FAILED", "elapsed_sec": 35.0}}},
            utc_date="2026-12-09",
            now_utc=now_dt,
        )
        by_id = {p["id"]: p for p in rep["projects"]}

        # 1) 14 天健康心跳验证
        hb = by_id["alpha"]["heartbeat_14d"]
        self.assertEqual(len(hb), 14)
        hb_map = {c["date"]: c for c in hb}
        self.assertEqual(hb_map["2026-11-30"]["state"], "none")
        self.assertEqual(hb_map["2026-12-06"]["state"], "ok")
        self.assertEqual(hb_map["2026-12-07"]["state"], "partial")
        self.assertEqual(hb_map["2026-12-08"]["state"], "fail")
        self.assertEqual(hb_map["2026-12-09"]["state"], "ok")
        self.assertFalse(by_id["alpha"]["auth_expired"])

        # 2) 耗时趋势与慢速预警验证 (240s vs 基准均值 100s -> ratio 2.4x -> is_slow=True)
        dt_alpha = by_id["alpha"]["duration_trend"]
        self.assertEqual(dt_alpha["last_sec"], 240.0)
        self.assertEqual(dt_alpha["ratio"], 2.4)
        self.assertTrue(dt_alpha["is_slow"])
        # gamma 无 durations/<id>.json，应自动从历史日志回填 120.5s + 本次 35.0s
        dt_gamma = by_id["gamma"]["duration_trend"]
        self.assertEqual(len(dt_gamma["history"]), 2)
        self.assertEqual(dt_gamma["history"][0]["sec"], 120.5)
        self.assertEqual(dt_gamma["last_sec"], 35.0)

        # 3) 逾期漏跑与满并发防误报验证
        self.assertEqual(by_id["beta"]["status"], "OVERDUE")
        self.assertEqual(by_id["beta"]["schedule_health"], "overdue")
        self.assertEqual(by_id["beta"]["overdue_minutes"], 120)
        self.assertEqual(rep["summary"]["overdue_projects"], 1)
        self.assertEqual(rep["summary"]["overdue_list"][0]["id"], "beta")

        # 满 5 并发时，beta 应识别为 queued_slot 而非误报 OVERDUE
        full_active = [{"task_id": f"job{i}", "pid": 1000 + i} for i in range(5)]
        rep_full = build_daily_report(
            self.root,
            tasks,
            {"utc_date": "2026-12-09", "runs": {}},
            utc_date="2026-12-09",
            active_tasks=full_active,
            now_utc=now_dt,
            max_concurrent=5,
        )
        beta_full = {p["id"]: p for p in rep_full["projects"]}["beta"]
        self.assertEqual(beta_full["schedule_health"], "queued_slot")
        self.assertEqual(beta_full["status"], "PENDING")
        self.assertEqual(rep_full["summary"]["overdue_projects"], 0)

        # 4) 鉴权过期专项识别验证
        self.assertTrue(by_id["gamma"]["auth_expired"])
        self.assertEqual(rep["summary"]["auth_expired_projects"], 1)
        self.assertEqual(rep["summary"]["auth_expired_list"][0]["id"], "gamma")

    def test_incremental_log_streaming_unchanged_append_and_rotation_fallback(self) -> None:
        from mac_monitor import read_local_log_tail

        logs_dir = self.root / "shared" / "logs" / "projects" / "demo"
        logs_dir.mkdir(parents=True)
        log_file = logs_dir / "2026-12-09.log"
        log_file.write_text("line1\nline2\n", encoding="utf-8")

        # 1) 首次全量读取
        r1 = read_local_log_tail(self.root, "projects/demo/2026-12-09.log", lines=50)
        self.assertFalse(r1["unchanged"])
        self.assertFalse(r1["append"])
        self.assertEqual(r1["content"], "line1\nline2")
        off1 = r1["next_offset"]
        self.assertGreater(off1, 0)

        # 2) 文件未发生任何变化 -> 0 字节读取，返回 unchanged=True
        r2 = read_local_log_tail(self.root, "projects/demo/2026-12-09.log", lines=50, since_offset=off1)
        self.assertTrue(r2["unchanged"])
        self.assertFalse(r2["append"])
        self.assertEqual(r2["content"], "")
        self.assertEqual(r2["next_offset"], off1)

        # 3) 追加两行新日志 -> 仅增量返回新增内容且 append=True
        with open(log_file, "a", encoding="utf-8") as fp:
            fp.write("line3\n❌ line4 err\n")
        r3 = read_local_log_tail(self.root, "projects/demo/2026-12-09.log", lines=50, since_offset=off1)
        self.assertFalse(r3["unchanged"])
        self.assertTrue(r3["append"])
        self.assertEqual(r3["content"], "line3\n❌ line4 err")
        self.assertGreater(r3["next_offset"], off1)

        # 4) 切换到仅报错过滤或文件轮转缩小时 -> 自动平滑回退全量过滤且 append=False
        r_err = read_local_log_tail(
            self.root, "projects/demo/2026-12-09.log", lines=50, level="error", since_offset=off1
        )
        self.assertFalse(r_err["append"])
        self.assertEqual(r_err["content"], "❌ line4 err")

        log_file.write_text("rotated_short\n", encoding="utf-8")
        r_rot = read_local_log_tail(self.root, "projects/demo/2026-12-09.log", lines=50, since_offset=r3["next_offset"])
        self.assertFalse(r_rot["unchanged"])
        self.assertFalse(r_rot["append"])
        self.assertEqual(r_rot["content"], "rotated_short")

    def test_scheduler_auto_retry_failed_accounts_and_auth_circuit_breaker(self) -> None:
        from unittest.mock import patch
        import scheduler

        factory = self.root / "sched_factory"
        shared = self.root / "shared"
        proj_dir = factory / "projects" / "retry_demo"
        data_daily = shared / "projects" / "retry_demo" / "data" / "daily"
        proj_dir.mkdir(parents=True)
        data_daily.mkdir(parents=True)
        (shared / "logs").mkdir(parents=True)
        (shared / "scheduler").mkdir(parents=True)

        today_str = scheduler.utc_today()
        daily_csv = data_daily / f"daily_tasks_{today_str}.csv"
        calls_log = self.root / "invocations.txt"

        # 模拟一个支持 --range 的项目脚本：
        # 第 1 次全量跑时 #2,#4 失败；第 2 次收到 --range 2,4 补跑时将 #2,#4 修复为已完成！
        script_code = (
            "import argparse, pathlib\n"
            "ap = argparse.ArgumentParser()\n"
            "ap.add_argument('--auto', action='store_true')\n"
            "ap.add_argument('--range', default='all')\n"
            "ap.add_argument('--auth-fail', action='store_true')\n"
            "args = ap.parse_args()\n"
            f"calls_p = pathlib.Path({str(calls_log)!r})\n"
            f"csv_p = pathlib.Path({str(daily_csv)!r})\n"
            "prev = calls_p.read_text(encoding='utf-8').splitlines() if calls_p.is_file() else []\n"
            "prev.append(args.range)\n"
            "calls_p.write_text('\\n'.join(prev) + '\\n', encoding='utf-8')\n"
            "if args.auth_fail:\n"
            "    csv_p.write_text('序号,钱包摘要,状态\\n1,0x123456…example,失败\\n', encoding='utf-8-sig')\n"
            "    print('❌ [AUTH_EXPIRED] cookie expired YOUR_EXAMPLE_123456')\n"
            "    raise SystemExit(1)\n"
            "if len(prev) == 1:\n"
            "    rows = ['序号,钱包摘要,状态']\n"
            "    for i in range(1, 6):\n"
            "        st = '失败' if i in (2, 4) else '已完成'\n"
            "        rows.append(f'{i},0x12345{i}…example,{st}')\n"
            "    csv_p.write_text('\\n'.join(rows) + '\\n', encoding='utf-8-sig')\n"
            "    print('[AUTO_SUMMARY] {\"total\": 5, \"success\": 3, \"failed\": 2}')\n"
            "else:\n"
            "    rows = ['序号,钱包摘要,状态'] + [f'{i},0x12345{i}…example,已完成' for i in range(1, 6)]\n"
            "    csv_p.write_text('\\n'.join(rows) + '\\n', encoding='utf-8-sig')\n"
            "    print('[AUTO_SUMMARY] {\"total\": 2, \"success\": 2, \"failed\": 0}')\n"
        )
        (proj_dir / "main.py").write_text(script_code, encoding="utf-8")

        task_cfg = {
            "id": "retry_demo",
            "name": "自动补跑测试",
            "type": "python",
            "entry": "projects/retry_demo/main.py",
            "args": "--auto --range all",
            "timeout_minutes": 5,
            "retry": 0,
            "auto_retry_failed": 1,
        }
        with (
            patch.object(scheduler, "SHARED_DIR", shared),
            patch.object(scheduler, "LOGS_DIR", shared / "logs"),
            patch.object(scheduler, "STATE_FILE", shared / "scheduler" / "scheduler_daily_state.json"),
        ):
            res = scheduler.execute_task(task_cfg, retry_failed_delay_sec=0.0, factory_dir=factory)
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res.get("auto_retried_rounds"), 1)
            self.assertEqual(res.get("auto_retried_range"), "2,4")
            self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["all", "2,4"])

            # 反例：命中鉴权失效时，必须立即标记 auth_expired=True 且绝不触发第 2 轮无效补跑
            calls_log.unlink()
            auth_task = {**task_cfg, "args": "--auto --range all --auth-fail"}
            res_auth = scheduler.execute_task(auth_task, retry_failed_delay_sec=0.0, factory_dir=factory)
            self.assertEqual(res_auth["status"], "FAILED")
            self.assertTrue(res_auth.get("auth_expired"))
            self.assertIsNone(res_auth.get("auto_retried_rounds"))
            self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["all"])

            # 验证同日 Webhook 告警严格去重（同一个 key 只推 1 次）
            posted: list[dict[str, Any]] = []

            class _FakeResp:
                status_code = 200

            class _FakeClient:
                def __init__(self, **_kw: Any) -> None:
                    pass

                def __enter__(self) -> "_FakeClient":
                    return self

                def __exit__(self, *_a: Any) -> None:
                    pass

                def post(self, url: str, json: dict[str, Any]) -> _FakeResp:
                    posted.append({"url": url, "json": json})
                    return _FakeResp()

            state_obj: dict[str, Any] = {"utc_date": today_str, "runs": {}}
            cfg_wh = {"webhook_url": "https://example.com/webhook/123456"}
            with patch.object(scheduler.httpx, "Client", _FakeClient):
                self.assertTrue(scheduler.send_webhook_alert_once(cfg_wh, state_obj, "overdue:beta", "逾期提醒"))
                self.assertFalse(scheduler.send_webhook_alert_once(cfg_wh, state_obj, "overdue:beta", "重复提醒"))
            self.assertEqual(len(posted), 1)

    def test_pr2_review_fixes_flat_env_auth_precision_summary_sync_webhook_and_gas_concurrency(self) -> None:
        from unittest.mock import patch
        import scheduler
        from factory_lib.gas_estimator import _save_disk_cache

        # 1) 单机平铺模式（_SHARED_ENV 为空）不得向子进程注入 AUTO_FACTORY_SHARED_DIR
        with patch.object(scheduler, "_SHARED_ENV", ""):
            flat_env = scheduler.build_child_scheduler_env(self.root, base_env={"AUTO_FACTORY_SHARED_DIR": "/old"})
            self.assertNotIn("AUTO_FACTORY_SHARED_DIR", flat_env)
        with patch.object(scheduler, "_SHARED_ENV", str(self.root / "shared")), patch.object(scheduler, "SHARED_DIR", self.root / "shared"):
            mac_env = scheduler.build_child_scheduler_env(self.root, base_env={})
            self.assertEqual(mac_env["AUTO_FACTORY_SHARED_DIR"], str(self.root / "shared"))

        # 2) 单号早期 401 后自愈成功 + 另 1 号超时失败 -> 不得误判 auth_expired，必须触发补跑且刷新 res["summary"]
        factory = self.root / "rev_factory"
        shared = self.root / "shared"
        proj_dir = factory / "projects" / "mixed_demo"
        data_daily = shared / "projects" / "mixed_demo" / "data" / "daily"
        proj_dir.mkdir(parents=True)
        data_daily.mkdir(parents=True)
        (shared / "logs").mkdir(parents=True)
        (shared / "scheduler").mkdir(parents=True)
        today_str = scheduler.utc_today()
        daily_csv = data_daily / f"daily_tasks_{today_str}.csv"
        calls_log = self.root / "mixed_calls.txt"

        (proj_dir / "main.py").write_text(
            "import argparse, pathlib\n"
            "ap = argparse.ArgumentParser()\n"
            "ap.add_argument('--auto', action='store_true')\n"
            "ap.add_argument('--range', default='all')\n"
            "args = ap.parse_args()\n"
            f"cp = pathlib.Path({str(calls_log)!r})\n"
            f"dp = pathlib.Path({str(daily_csv)!r})\n"
            "prev = cp.read_text(encoding='utf-8').splitlines() if cp.is_file() else []\n"
            "prev.append(args.range)\n"
            "cp.write_text('\\n'.join(prev) + '\\n', encoding='utf-8')\n"
            "if len(prev) == 1:\n"
            "    print('账号1 401 unauthorized 已自动刷新登录成功')\n"
            "    dp.write_text('序号,钱包摘要,状态,失败原因\\n1,0x123451…example,已完成,\\n2,0x123452…example,失败,proxy timeout\\n', encoding='utf-8-sig')\n"
            "    print('[AUTO_SUMMARY] {\"total\": 2, \"success\": 1, \"failed\": 1}')\n"
            "else:\n"
            "    dp.write_text('序号,钱包摘要,状态,失败原因\\n1,0x123451…example,已完成,\\n2,0x123452…example,已完成,\\n', encoding='utf-8-sig')\n"
            "    print('[AUTO_SUMMARY] {\"total\": 1, \"success\": 1, \"failed\": 0}')\n",
            encoding="utf-8",
        )
        task_cfg = {
            "id": "mixed_demo",
            "name": "混合防误杀测试",
            "type": "python",
            "entry": "projects/mixed_demo/main.py",
            "args": "--auto --range all",
            "timeout_minutes": 5,
            "retry": 0,
            "auto_retry_failed": 1,
        }
        state_path = shared / "scheduler" / "scheduler_daily_state.json"
        with (
            patch.object(scheduler, "SHARED_DIR", shared),
            patch.object(scheduler, "LOGS_DIR", shared / "logs"),
            patch.object(scheduler, "STATE_FILE", state_path),
        ):
            res = scheduler.execute_task(task_cfg, retry_failed_delay_sec=0.0, factory_dir=factory)
            self.assertFalse(res.get("auth_expired", False))
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res.get("auto_retried_range"), "2")
            self.assertEqual(res["summary"]["total"], 2)
            self.assertEqual(res["summary"]["success"], 2)
            self.assertEqual(res["summary"]["failed"], 0)
            self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["all", "2"])

            # 3) Webhook 必须显式传 trust_env=False 且不得用旧快照覆盖磁盘上已新写入的 runs[tid]
            state_path.write_text(
                json.dumps({"utc_date": today_str, "runs": {"concurrent_job": {"status": "SUCCESS"}}, "report_sent": False}),
                encoding="utf-8",
            )
            client_kwargs_seen: list[dict[str, Any]] = []

            class _CheckClient:
                def __init__(self, **kw: Any) -> None:
                    client_kwargs_seen.append(dict(kw))

                def __enter__(self) -> "_CheckClient":
                    return self

                def __exit__(self, *_a: Any) -> None:
                    pass

                def post(self, _u: str, json: dict[str, Any]) -> Any:
                    return type("R", (), {"status_code": 200})()

            stale_state: dict[str, Any] = {"utc_date": today_str, "runs": {}}
            with patch.object(scheduler.httpx, "Client", _CheckClient):
                ok = scheduler.send_webhook_alert_once(
                    {"webhook_url": "https://example.com/hook/123456"},
                    stale_state,
                    "overdue:beta",
                    "test",
                )
            self.assertTrue(ok)
            self.assertEqual(client_kwargs_seen[0].get("trust_env"), False)
            saved_disk = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("concurrent_job", saved_disk["runs"])
            self.assertIn("overdue:beta", saved_disk["alerts_sent"])

        # 4) _save_disk_cache 多线程并发写盘零异常（唯一线程+随机临时文件名）
        cpath = self.root / "concurrent_gas_cache.json"
        errs: list[Exception] = []

        def _writer(i: int) -> None:
            try:
                for j in range(10):
                    _save_disk_cache(cpath, {"prices": {"BNB": {"price": 500 + i + j}}, "projects": {}})
            except Exception as exc:
                errs.append(exc)

        threads = [threading.Thread(target=_writer, args=(k,)) for k in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errs, [])
        self.assertTrue(cpath.is_file())

    def test_hot_deploy_default_vs_require_idle_and_new_ui_controls(self) -> None:
        from factory_lib.mac_connection import MacConnection
        from factory_lib.release_builder import build_private_release
        from mac_deploy import deploy
        from tests.fixtures.fake_ssh import FakeSSHRunner

        # 1) 验证 plist 启用 AbandonProcessGroup 且 activate_release.sh 支持默认免停机热激活
        plist_tpl = (FACTORY_DIR / "mac/com.autofactory.scheduler.plist.template").read_text(encoding="utf-8")
        self.assertIn("<key>AbandonProcessGroup</key>", plist_tpl)
        act_sh = (FACTORY_DIR / "mac/activate_release.sh").read_text(encoding="utf-8")
        self.assertIn("--require-idle", act_sh)
        self.assertIn("免停机热激活成功", act_sh)

        # 2) 验证 mac_deploy.deploy 默认不带 --require-idle（免停机），显式 require_idle=True 时才附带
        mini_factory = self.root / "mini_f"
        (mini_factory / "mac").mkdir(parents=True)
        (mini_factory / "projects").mkdir()
        (mini_factory / "scheduler.py").write_text("print('ok')\n", encoding="utf-8")
        (mini_factory / "mac/activate_release.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        (mini_factory / "mac/run-current.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        save_projects_config(mini_factory / "projects.yaml", {"tasks": []}, factory_dir=mini_factory)
        built = build_private_release(mini_factory, self.root / "rel_out", False, (), release_id="rel-hot-1")
        conn = MacConnection("192.0.2.10", "tester", 22, "~/auto-factory", False, ())

        runner_hot = FakeSSHRunner()
        res_hot = deploy(conn, built, runner_hot, factory_dir=mini_factory)
        self.assertTrue(res_hot.ok)
        self.assertNotIn("--require-idle", runner_hot.calls[-1][-1])

        runner_strict = FakeSSHRunner()
        res_strict = deploy(conn, built, runner_strict, factory_dir=mini_factory, require_idle=True)
        self.assertTrue(res_strict.ok)
        self.assertIn("--require-idle", runner_strict.calls[-1][-1])

        # 3) 验证 panel.html 新 UI 控件齐全且 14d 分级渐变色与去杂乱错误摘录生效
        html = (FACTORY_DIR / "web/panel.html").read_text(encoding="utf-8")
        for tok in (
            "renderHeartbeatStrip(",
            "resolveHeartbeatTone(",
            "hb-g100",
            "hb-g95",
            "hb-g90",
            "hb-y80",
            "hb-r50",
            "hb-r0",
            "m-fail-link",
            "PROJECT_SORT_RANK",
            "compareProjectsByDisplayOrder(",
            "renderDurationTrend(",
            "renderHealthAlertBanner(",
            'id="healthAlertBanner"',
            'id="fAutoRetryFailed"',
            'id="copyErrCtxBtn"',
            "copyLogErrorContext(",
            "quickFilterLogToken(",
            "since_offset=",
            "免停机热同步",
        ):
            self.assertIn(tok, html)
        self.assertNotIn('<div class="err-snippet"', html)

    def test_lifecycle_enable_auto_exit_resets_stale_empty_window(self) -> None:
        import time as _time
        from panel_server import ClientLifecycleManager

        exited = threading.Event()
        lc = ClientLifecycleManager(
            auto_exit_on_close=False,
            close_grace_seconds=0.1,
            initial_connect_timeout_seconds=1.5,
            poll_interval_seconds=0.05,
            on_auto_exit=exited.set,
        )
        try:
            # 模拟旧服务曾连接过一个标签页并已关闭很久（超过 close_grace_seconds）
            lc.touch("old-tab")
            lc.leave("old-tab")
            _time.sleep(0.25)
            # 此时用户双击「一键启动监控面板」复用该实例并开启 auto_exit_on_close
            snap = lc.enable_auto_exit(True)
            self.assertFalse(snap["ever_connected"])
            # 在新浏览器启动的 0.35s 窗口内，绝不能因为旧 _empty_since 瞬间自杀
            _time.sleep(0.35)
            self.assertFalse(exited.is_set())
            # 新浏览器成功连入发心跳后，保持稳定存活
            lc.touch("new-tab")
            _time.sleep(0.2)
            self.assertFalse(exited.is_set())
        finally:
            lc.stop()


if __name__ == "__main__":
    unittest.main()
