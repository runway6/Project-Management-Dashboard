# -*- coding: utf-8 -*-
"""项目标签自动探测、安全隔离、YAML 持久化与面板 API 全链路单元测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

FACTORY_DIR = Path(__file__).resolve().parent.parent
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from factory_lib.project_tags import (  # noqa: E402
    detect_project_tags,
    get_tag_category,
    get_tag_presets,
    normalize_tags,
)
from factory_lib.projects_config import (  # noqa: E402
    _fallback_parse_yaml,
    load_projects_config,
    save_projects_config,
    update_task,
    validate_projects_config,
)
from panel_server import diff_projects_yaml, make_panel_server  # noqa: E402


def _http_call(url: str, method: str = "GET", payload: Optional[dict[str, Any]] = None) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


class ProjectTagsUnitTests(unittest.TestCase):
    """验证标签归一化、自动探测准确率及绝不读取真实凭证文件的安全红线。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_aliases_and_categories(self) -> None:
        self.assertEqual(
            normalize_tags(["evm", "Solana", "推特", "telegram", "discord", "谷歌", "hotmail", "Base", "EVM"]),
            ["EVM", "SOL", "X", "TG", "DC", "Gmail", "Outlook", "Base"],
        )
        self.assertEqual(normalize_tags("evm, x，tg;自定义"), ["EVM", "X", "TG", "自定义"])
        self.assertEqual(get_tag_category("EVM"), "chain")
        self.assertEqual(get_tag_category("SOL"), "chain")
        self.assertEqual(get_tag_category("X"), "social")
        self.assertEqual(get_tag_category("Gmail"), "mail")
        self.assertEqual(get_tag_category("Outlook"), "mail")
        self.assertEqual(get_tag_category("自定义"), "custom")
        preset_vals = [p["value"] for p in get_tag_presets()]
        for required in ("EVM", "SOL", "X", "TG", "DC", "Gmail", "Outlook", "Sui", "BTC", "GitHub", "邮箱"):
            self.assertIn(required, preset_vals)

    def test_detect_evm_sol_substrate_gmail_outlook_and_social(self) -> None:
        # 1) EVM + X + TG
        p_evm = self.root / "evm_social"
        (p_evm / "app").mkdir(parents=True)
        (p_evm / "config").mkdir(parents=True)
        (p_evm / "config/wallets.txt").write_text("", encoding="utf-8")
        (p_evm / "app/api.py").write_text("from eth_account.messages import encode_defunct\n# bind_x & 加入 Telegram\n", encoding="utf-8")
        self.assertEqual(detect_project_tags(p_evm), ["EVM", "X", "TG"])

        # 2) SOL 项目不应误标为 EVM
        p_sol = self.root / "sol_proj"
        (p_sol / "app").mkdir(parents=True)
        (p_sol / "config").mkdir(parents=True)
        (p_sol / "config/wallets.txt").write_text("", encoding="utf-8")
        (p_sol / "package.json").write_text('{"dependencies":{"@solana/web3.js":"^1.95.0"}}', encoding="utf-8")
        self.assertEqual(detect_project_tags(p_sol), ["SOL"])

        # 3) Substrate 项目含否定句不应误标 X / 邮箱 / EVM
        p_sub = self.root / "sub_proj"
        (p_sub / "config").mkdir(parents=True)
        (p_sub / "config/wallets.txt").write_text("", encoding="utf-8")
        (p_sub / "README.md").write_text(
            "纯 Substrate 钱包助记词登录，❌ 不需要邮箱 ❌ 不需要 X (Twitter) Cookie，无需 Discord。\n",
            encoding="utf-8",
        )
        self.assertEqual(detect_project_tags(p_sub), ["Substrate"])

        # 4) Google OAuth + Sui zkLogin：注册方式 Gmail 应排在第一位
        p_sui = self.root / "sui_gmail"
        p_sui.mkdir(parents=True)
        (p_sui / "README.md").write_text("| **怎么登录与前置凭证** | Google OAuth + Sui zkLogin 会话登录。\n", encoding="utf-8")
        self.assertEqual(detect_project_tags(p_sui), ["Gmail", "Sui"])

        # 5) Google OAuth 登录 + EVM 钱包绑定 + X/TG 任务：Gmail 排首位
        p_ryf = self.root / "gmail_evm_social"
        (p_ryf / "config").mkdir(parents=True)
        (p_ryf / "config/wallets.txt").write_text("", encoding="utf-8")
        (p_ryf / "config/x_cookies.txt").write_text("", encoding="utf-8")
        (p_ryf / "README.md").write_text("| **怎么登录与前置凭证** | Google OAuth 登录态 Cookie + EVM 钱包绑定。\n", encoding="utf-8")
        self.assertEqual(detect_project_tags(p_ryf), ["Gmail", "EVM", "X"])

        # 6) Outlook 普通邮箱注册 + 嵌入式以太坊钱包 + DC：Outlook 排首位
        p_mail = self.root / "outlook_dc"
        (p_mail / "config").mkdir(parents=True)
        (p_mail / "config/100outlook.txt").write_text("", encoding="utf-8")
        (p_mail / "app").mkdir(parents=True)
        (p_mail / "app/api.py").write_text("# SIWE embedded wallet\n", encoding="utf-8")
        (p_mail / "README.md").write_text("支持 Outlook 邮箱批量注册、嵌入式以太坊钱包与绑定 Discord 任务。\n", encoding="utf-8")
        self.assertEqual(detect_project_tags(p_mail), ["Outlook", "EVM", "DC"])

    def test_detect_ignores_template_examples_base_lib_and_never_reads_secret_contents(self) -> None:
        proj = self.root / "clean_evm"
        (proj / "config").mkdir(parents=True)
        (proj / "lib").mkdir(parents=True)
        (proj / "app").mkdir(parents=True)

        # 模板残留的 example 文件与底座 lib/ 通用文件绝不应引发误报
        (proj / "config/emails.example.txt").write_text("user@outlook.com\n", encoding="utf-8")
        (proj / "config/x_cookies.example.txt").write_text("auth_token=example123456\n", encoding="utf-8")
        (proj / "lib/mail_otp.py").write_text("# Outlook Gmail imaplib\n", encoding="utf-8")
        (proj / "lib/social_browser.py").write_text("# bind_x discord_oauth telethon\n", encoding="utf-8")

        # 真实敏感文件即使内容写满各种关键字，探测函数也绝不读取其正文
        (proj / "config/wallets.txt").write_text("Google OAuth Solana Discord Telegram GitHub\n", encoding="utf-8")
        (proj / "config/config.json").write_text('{"note": "Google OAuth Discord Outlook"}', encoding="utf-8")
        (proj / "app/api.py").write_text("# pure EVM SIWE\n", encoding="utf-8")

        self.assertEqual(detect_project_tags(proj), ["EVM"])


class ProjectsConfigTagsTests(unittest.TestCase):
    """验证 projects.yaml 中 tags 字段的读写、fallback 解析、校验与清除逻辑。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_save_load_fallback_and_reset_tags(self) -> None:
        yaml_path = self.root / "projects.yaml"
        cfg = {
            "timezone": "UTC",
            "daily_report_utc": "12:00",
            "webhook_url": "",
            "tasks": [
                {
                    "id": "demo",
                    "name": "Demo 任务",
                    "entry": "projects/demo/main.py",
                    "utc_time": "01:00",
                    "tags": ["evm", "twitter", "自定义A"],
                },
                {
                    "id": "auto_only",
                    "name": "自动标签项目",
                    "entry": "projects/auto_only/main.py",
                    "utc_time": "02:00",
                },
            ],
        }
        save_projects_config(yaml_path, cfg, factory_dir=self.root)
        raw_text = yaml_path.read_text(encoding="utf-8")
        self.assertIn('tags: ["EVM", "X", "自定义A"]', raw_text)
        # 未设置 tags 的项目不输出多余 tags 行
        self.assertEqual(raw_text.count("tags:"), 1)

        loaded = load_projects_config(yaml_path)
        self.assertEqual(loaded["tasks"][0]["tags"], ["EVM", "X", "自定义A"])
        self.assertNotIn("tags", loaded["tasks"][1])

        # 验证无 PyYAML 时的轻量解析器也能完整还原流式数组
        fb = _fallback_parse_yaml(raw_text)
        self.assertEqual(fb["tasks"][0]["tags"], ["EVM", "X", "自定义A"])

        # 传 tags=None 可恢复为自动模式（移除手动覆盖）
        updated = update_task(loaded, "demo", {"tags": None})
        self.assertNotIn("tags", updated)

    def test_validate_rejects_invalid_tags(self) -> None:
        bad_cfg = {
            "tasks": [
                {
                    "id": "bad1",
                    "entry": "projects/bad1/main.py",
                    "utc_time": "01:00",
                    "tags": ["x" * 25],
                },
                {
                    "id": "bad2",
                    "entry": "projects/bad2/main.py",
                    "utc_time": "02:00",
                    "tags": [f"t{i}" for i in range(16)],
                },
            ]
        }
        errors = validate_projects_config(bad_cfg, self.root)
        self.assertTrue(any("24" in e for e in errors), errors)
        self.assertTrue(any("上限" in e for e in errors), errors)


class PanelTagsApiTests(unittest.TestCase):
    """端到端实测 Windows 面板 /api/config、/api/tasks 对标签的自动识别、手动保存与恢复自动。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_panel_api_auto_detect_manual_override_and_diff(self) -> None:
        factory = self.root / "factory"
        (factory / "projects/alpha/app").mkdir(parents=True)
        (factory / "projects/alpha/config").mkdir(parents=True)
        (factory / "projects/alpha/main.py").write_text("print('ok')\n", encoding="utf-8")
        (factory / "projects/alpha/config/wallets.txt").write_text("", encoding="utf-8")
        (factory / "projects/alpha/app/api.py").write_text("# SIWE & bind_x\n", encoding="utf-8")

        (factory / "projects/unreg_sol").mkdir(parents=True)
        (factory / "projects/unreg_sol/index.js").write_text("console.log('sol')\n", encoding="utf-8")
        (factory / "projects/unreg_sol/package.json").write_text('{"dependencies":{"@solana/web3.js":"1.0.0"}}', encoding="utf-8")

        (factory / "web").mkdir(parents=True)
        (factory / "web/panel.html").write_text((FACTORY_DIR / "web/panel.html").read_text(encoding="utf-8"), encoding="utf-8")
        yaml_path = factory / "projects.yaml"
        save_projects_config(
            yaml_path,
            {
                "timezone": "UTC",
                "daily_report_utc": "12:00",
                "webhook_url": "",
                "tasks": [
                    {
                        "id": "alpha",
                        "name": "Alpha 测试",
                        "entry": "projects/alpha/main.py",
                        "utc_time": "01:00",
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
            code, body = _http_call(f"{base}/api/config")
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertTrue(data["ok"])
            self.assertTrue(len(data["tag_presets"]) >= 11)
            alpha = data["config"]["tasks"][0]
            self.assertEqual(alpha["tags_source"], "auto")
            self.assertEqual(alpha["detected_tags"], ["EVM", "X"])
            self.assertEqual(alpha["effective_tags"], ["EVM", "X"])
            unreg = data["unregistered_dirs"][0]
            self.assertEqual(unreg["id"], "unreg_sol")
            self.assertEqual(unreg["detected_tags"], ["SOL"])

            # 手动编辑标签为 ["SOL", "DC", "测试标签"]
            code, body = _http_call(
                f"{base}/api/tasks/alpha",
                method="PUT",
                payload={
                    "name": "Alpha 测试",
                    "type": "python",
                    "entry": "projects/alpha/main.py",
                    "args": "--auto --action daily",
                    "utc_time": "01:00",
                    "timeout_minutes": 60,
                    "retry": 1,
                    "tags_mode": "manual",
                    "tags": ["sol", "dc", "测试标签"],
                },
            )
            self.assertEqual(code, 200, body)
            updated = json.loads(body)["config"]["tasks"][0]
            self.assertEqual(updated["tags_source"], "manual")
            self.assertEqual(updated["effective_tags"], ["SOL", "DC", "测试标签"])
            self.assertEqual(updated["detected_tags"], ["EVM", "X"])

            # 差异比对能识别项目标签变更
            local_yaml_with_tags = yaml_path.read_text(encoding="utf-8")
            diff_res = diff_projects_yaml(local_yaml_with_tags, local_yaml_with_tags.replace('    tags: ["SOL", "DC", "测试标签"]\n', ""))
            self.assertIn("alpha", diff_res["changed_projects"])
            self.assertTrue(any("项目标签" in item["summary"] for item in diff_res["items"]))

            # 恢复自动识别
            code, body = _http_call(
                f"{base}/api/tasks/alpha",
                method="PUT",
                payload={
                    "name": "Alpha 测试",
                    "type": "python",
                    "entry": "projects/alpha/main.py",
                    "args": "--auto --action daily",
                    "utc_time": "01:00",
                    "timeout_minutes": 60,
                    "retry": 1,
                    "tags_mode": "auto",
                    "tags": None,
                },
            )
            self.assertEqual(code, 200, body)
            reverted = json.loads(body)["config"]["tasks"][0]
            self.assertEqual(reverted["tags_source"], "auto")
            self.assertEqual(reverted["effective_tags"], ["EVM", "X"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
