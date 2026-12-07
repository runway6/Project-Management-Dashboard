# 📱 Auto-Factory Hub — 跨平台手机 5G 与 Web 中控台 (`hub/`)

基于 **FastAPI + SQLite + APScheduler + 移动端 PWA** 构建的轻量级中控台，**原生同时支持 macOS 与 Windows**，默认仅监听本机回环 `127.0.0.1:8765`，配合 **Cloudflare Tunnel + Zero Trust 邮箱验证码门禁** 即可零端口暴露地在手机 5G 上随时掌控全部自动化任务。

---

## ✨ 双视图核心功能

### 1. 默认视图：「🏭 Auto-Factory（现役项目）」
自动发现同级父目录（或环境变量 `AUTO_FACTORY_ROOT` 指定路径）的 Auto-Factory，同时兼容 **Mac 不可变原子发布布局（`current/` + `shared/`）** 与 **Windows / Mac 单机平铺布局**：
- **每日战果看板**：按 UTC 日期查看所有项目的双段进度条（已完成 + 已跳过 / 总数）、成功率、启动次数与耗时；
- **🔑 登录态异常置顶告警**：自动扫描每个项目当日日志末尾 48KB 中的 `401` / `登录过期` / `Cookie 失效` / `Token expired`，异常自动置顶；
- **远程运行与临时参数试跑**：一键触发 `scheduler.py --run-now` 或传入 `--override-args`（如 `--auto --action daily --range 1-5 --workers 1`）做单号排障；遵循原生 5 并发互斥锁，绝不与定时任务撞车；
- **安全停止与强杀**：核验锁文件 PID 与进程命令行后终止进程树（macOS 杀子进程树，Windows 走 `taskkill /T /F`）；
- **热改排期**：在线启停、归档或修改 UTC 时间（自动保留 `webhook_url` 不被泄露或丢失）；
- **隔离日志查看**：严格复用 `mac_monitor.py` 路径防穿越校验，仅允许读取 `logs/`，绝不触碰 `config/`；支持按全部 / 报错 / 登录异常 / 关键字过滤。

### 2. 扩展视图：「🧩 独立扩展项目」
管理 Auto-Factory V2 规范之外的独立 Python / Node.js 脚本：
- 支持 **Cron 定时** 与 **24h 常驻守护**（异常退出自动指数退避重启，遇到登录过期停止盲重启并推告警）；
- 支持一键 Git 拉取更新、在线更新环境变量/Cookie 文件、触发重登脚本并在手机页面直接查看登录二维码；
- 支持 **Bark / 飞书 / 企业微信 / 钉钉 / Telegram / 自定义 Webhook** 失败告警、登录过期告警与每日汇总日报。

---

## 🚀 快速启动

### 方式 A：Windows 启动
```powershell
cd hub
pip install -r requirements.txt

# 方式 1：双击 scripts\start_hub_win.bat
# 方式 2：命令行启动
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```
> 提示：单机 Windows 用户更推荐直接运行根目录的 **`一键启动本地调度与中控.bat`**（或 `python start_local_stack.py`），一次拉起调度器 + 8766 监控 + 8765 中控三件套！

### 方式 B：macOS 启动与开机自启
```bash
cd hub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x scripts/*.sh

# 前台试跑
bash scripts/start_hub.sh

# 注册为 macOS 开机自启 LaunchAgent (com.autofactory.hub)
bash scripts/install_launchagent.sh

# 如需卸载开机自启
bash scripts/uninstall_launchagent.sh
```

### 方式 C：配置手机 5G 公网访问（Cloudflare Tunnel）
在 Cloudflare Zero Trust 控制台创建 Tunnel（路由指向 `http://127.0.0.1:8765`）并复制 Token 后：
- **macOS**：`bash hub/scripts/setup_cloudflare_tunnel.sh --clipboard`
- **Windows**：`powershell -File hub\scripts\setup_cloudflare_tunnel_win.ps1 -FromClipboard`（加 `-InstallService` 注册开机自启）

> **反向代理请求头说明**：Hub 对写接口（`POST`/`PUT`/`PATCH`/`DELETE`）启用了基于 `Origin` / `Referer` 与请求主机协议比对的同源 CSRF 校验。Cloudflare Tunnel 默认会自动透传所需头；若自行使用 Nginx / Caddy 等反向代理对外转发，请务必透传 `Host` 与 `X-Forwarded-Proto` 请求头（例如 `proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto $scheme;`），否则写操作会返回 `403`。

详细域名托管、Zero Trust 邮箱门禁与 Clash 共存规则，请看根目录 [**`DEPLOY_GUIDE.md`**](../DEPLOY_GUIDE.md)。

---

## ⚙️ 可选环境变量

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `HUB_HOST` | `127.0.0.1` | 监听地址（强烈建议保持 `127.0.0.1`，公网访问走 Cloudflare Tunnel） |
| `HUB_PORT` | `8765` | 监听端口 |
| `AUTO_FACTORY_ROOT` | 自动探测同级父目录或 `~/auto-factory` | 关联的 Auto-Factory 根目录 |
| `AUTO_FACTORY_MONITOR_URL` | `http://127.0.0.1:8766` | 只读监控服务地址（未启动时自动回退本地直接读取） |
| `HUB_DATA_DIR` | `hub/data` | SQLite 数据库与运行日志目录（已加入 `.gitignore`） |

---

## 🧪 运行离线单元测试

```bash
cd hub
pytest -v
```
