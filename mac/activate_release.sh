#!/usr/bin/env bash
set -euo pipefail

BIN_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="${AUTO_FACTORY_ROOT:-$(cd "$BIN_DIR/.." && pwd)}"
PLIST_PATH="${AUTO_FACTORY_PLIST:-$HOME/Library/LaunchAgents/com.autofactory.scheduler.plist}"
BUSY_EXIT_CODE=75

export PATH="/opt/homebrew/bin:/Library/Frameworks/Python.framework/Versions/3.13/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

probe_python() {
    local cand
    for cand in \
        "/opt/homebrew/bin/python3" \
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" \
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" \
        "/usr/local/bin/python3" \
        "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ]; then
            if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
                echo "$cand"
                return 0
            fi
        fi
    done
    return 1
}

probe_node() {
    local cand
    for cand in \
        "/opt/homebrew/bin/node" \
        "/usr/local/bin/node" \
        "$(command -v node 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ]; then
            echo "$cand"
            return 0
        fi
    done
    return 1
}

HOST_PY="$(probe_python || true)"
if [ -z "$HOST_PY" ]; then
    echo "❌ 未找到 Python 3.10+ 运行环境，请先安装 Python 3.13 (如 brew install python@3.13)。" >&2
    exit 1
fi
HOST_NODE="$(probe_node || true)"

atomic_symlink() {
    local target="$1"
    local link_path="$2"
    local tmp_link="${link_path}.tmp.$$"
    rm -f "$tmp_link"
    ln -s "$target" "$tmp_link"
    "$HOST_PY" -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$tmp_link" "$link_path"
}

validate_release_id() {
    local rid="$1"
    if [[ ! "$rid" =~ ^[A-Za-z0-9._-]+$ ]]; then
        echo "❌ 非法的 release_id: '$rid'" >&2
        exit 2
    fi
}

LOCK_DIR="$ROOT_DIR/deploy.lock"
LOCK_ACQUIRED=0
release_lock() {
    if [ "$LOCK_ACQUIRED" = "1" ]; then
        rmdir "$LOCK_DIR" 2>/dev/null || true
        LOCK_ACQUIRED=0
    fi
}
trap release_lock EXIT

acquire_lock() {
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        echo "❌ 存在另一个正在进行的部署任务 ($LOCK_DIR)" >&2
        exit 1
    fi
    LOCK_ACQUIRED=1
}

list_live_tasks_inline() {
    local sched_dir="$ROOT_DIR/shared/scheduler"
    "$HOST_PY" - "$sched_dir" <<'PYEOF'
import json, os, sys
from pathlib import Path
sched = Path(sys.argv[1])
cands = list(sorted((sched / "active_tasks").glob("*.json"))) if (sched / "active_tasks").is_dir() else []
legacy = sched / "active_task.json"
if legacy.is_file():
    cands.append(legacy)
live = []
for fp in cands:
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        tid = str(data.get("task_id", "")).strip()
    except Exception:
        fp.unlink(missing_ok=True)
        continue
    if pid <= 0:
        fp.unlink(missing_ok=True)
        continue
    try:
        os.kill(pid, 0)
        live.append(f"{tid or '?'}(PID={pid})")
    except PermissionError:
        live.append(f"{tid or '?'}(PID={pid})")
    except OSError:
        fp.unlink(missing_ok=True)
if live:
    print(", ".join(dict.fromkeys(live)))
PYEOF
}

wait_for_active_task_idle() {
    local wait_secs="${1:-30}"
    local deadline=$(( $(date +%s) + wait_secs ))

    while true; do
        local live_info=""
        live_info="$(list_live_tasks_inline)"
        if [ -z "$live_info" ]; then
            break
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "⏳ 存在活跃任务正在运行 ($live_info)，为防止中断任务拒绝切换版本！" >&2
            exit "$BUSY_EXIT_CODE"
        fi
        sleep 1
    done
}

reload_launchd_service() {
    if [ "${AUTO_FACTORY_SKIP_LAUNCHCTL:-0}" = "1" ]; then
        return 0
    fi
    if [ ! -f "$PLIST_PATH" ]; then
        echo "⚠️ 未找到 LaunchAgent 配置文件: $PLIST_PATH（跳过 launchctl 重载）" >&2
        return 0
    fi
    local uid_num
    uid_num="$(id -u)"
    launchctl bootout "gui/${uid_num}" "$PLIST_PATH" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
    launchctl bootstrap "gui/${uid_num}" "$PLIST_PATH" 2>/dev/null || launchctl load "$PLIST_PATH"
}

run_health_check() {
    local py_exec="$ROOT_DIR/current/.scheduler-venv/bin/python"
    if [ ! -x "$py_exec" ]; then
        py_exec="$HOST_PY"
    fi
    AUTO_FACTORY_SHARED_DIR="$ROOT_DIR/shared" "$py_exec" "$ROOT_DIR/current/scheduler.py" --status >/dev/null
}

prepare_release_runtimes_and_shared() {
    local rel_dir="$1"
    local manifest_file="${2:-}"
    mkdir -p "$ROOT_DIR/shared/logs" "$ROOT_DIR/shared/scheduler" "$ROOT_DIR/shared/projects"

    # 0. 若为按项目部分发布 (deploy_mode == "partial")，从上一版本 current/projects/ 原样继承未选中的其他项目代码
    if [ -n "$manifest_file" ] && [ -f "$manifest_file" ] && [ -d "$ROOT_DIR/current/projects" ]; then
        "$HOST_PY" - "$manifest_file" "$ROOT_DIR/current/projects" "$rel_dir/projects" <<'PYEOF'
import json, os, shutil, sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if manifest.get("deploy_mode") != "partial":
    sys.exit(0)

selected = set(manifest.get("selected_projects") or [])
cur_projects = Path(sys.argv[2])
rel_projects = Path(sys.argv[3])
rel_projects.mkdir(parents=True, exist_ok=True)
skip_names = {".venv", ".runtime", "__pycache__", "node_modules"}

for old_proj in sorted(cur_projects.iterdir(), key=lambda p: p.name):
    if not old_proj.is_dir() or old_proj.is_symlink():
        continue
    if old_proj.name in selected:
        continue
    dst_proj = rel_projects / old_proj.name
    if dst_proj.exists():
        continue
    dst_proj.mkdir(parents=True, exist_ok=True)
    for item in old_proj.iterdir():
        if item.name in skip_names or item.is_symlink():
            continue
        target = dst_proj / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                symlinks=False,
                ignore=shutil.ignore_patterns(".venv", ".runtime", "__pycache__", "node_modules"),
            )
        elif item.is_file():
            shutil.copy2(item, target)
PYEOF
    fi

    # 1. 创建调度器虚拟环境（优先复用本机系统已安装依赖，快速且支持离线）
    "$HOST_PY" -m venv --system-site-packages "$rel_dir/.scheduler-venv"
    if ! "$rel_dir/.scheduler-venv/bin/python" -c "import httpx, yaml" 2>/dev/null; then
        "$rel_dir/.scheduler-venv/bin/python" -m pip install -q httpx pyyaml
    fi

    # 2. 若包含显式授权的 _secrets/，增量同步至 shared/ 后立即擦除 _secrets
    if [ -d "$rel_dir/_secrets" ]; then
        "$HOST_PY" - "$rel_dir/_secrets" "$ROOT_DIR/shared" <<'PYEOF'
import os, shutil, sys
from pathlib import Path
src_root = Path(sys.argv[1])
dst_root = Path(sys.argv[2])
for cur, _, files in os.walk(src_root):
    for f in files:
        sp = Path(cur) / f
        rel = sp.relative_to(src_root)
        dp = dst_root / rel
        dp.parent.mkdir(parents=True, exist_ok=True)
        tmp = dp.parent / f".{dp.name}.{os.getpid()}.tmp"
        shutil.copy2(sp, tmp)
        os.replace(tmp, dp)
PYEOF
        rm -rf "$rel_dir/_secrets"
    fi

    # 3. 为每个项目准备独立运行时并把 shared/projects/<pid> 持久文件软链挂入发布目录
    if [ -d "$rel_dir/projects" ]; then
        local proj_dir
        for proj_dir in "$rel_dir/projects"/*; do
            [ -d "$proj_dir" ] || continue
            local pid
            pid="$(basename "$proj_dir")"
            mkdir -p "$ROOT_DIR/shared/projects/$pid"

            # 挂载持久文件（如 accounts.csv, 代理.json, wallets.txt, .env, data 等）
            "$HOST_PY" - "$ROOT_DIR/shared/projects/$pid" "$proj_dir" <<'PYEOF'
import os, shutil, sys
from pathlib import Path
shared_proj = Path(sys.argv[1])
rel_proj = Path(sys.argv[2])
skip_names = {".venv", ".runtime", "__pycache__", "node_modules"}
for item in shared_proj.iterdir():
    if item.name in skip_names:
        continue
    dst = rel_proj / item.name
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        if item.name in ("config", "data") and item.is_dir():
            shutil.rmtree(dst)
        else:
            continue
    os.symlink(item, dst)
PYEOF

            if [ -f "$proj_dir/requirements.txt" ]; then
                "$HOST_PY" -m venv --system-site-packages "$proj_dir/.venv"
                if ! "$proj_dir/.venv/bin/python" -c "import httpx, eth_account" 2>/dev/null; then
                    "$proj_dir/.venv/bin/python" -m pip install -q -r "$proj_dir/requirements.txt"
                fi
            fi

            if [ -f "$proj_dir/package.json" ] || [ -f "$proj_dir/index.js" ]; then
                if [ -n "$HOST_NODE" ]; then
                    mkdir -p "$proj_dir/.runtime/bin"
                    ln -sfn "$HOST_NODE" "$proj_dir/.runtime/bin/node"
                    if [ -f "$proj_dir/package.json" ] && [ "${AUTO_FACTORY_SKIP_NPM:-0}" != "1" ]; then
                        local npm_bin
                        npm_bin="$(dirname "$HOST_NODE")/npm"
                        if [ -x "$npm_bin" ]; then
                            if [ -f "$proj_dir/package-lock.json" ]; then
                                (cd "$proj_dir" && "$npm_bin" ci --omit=dev --no-audit --no-fund >/dev/null 2>&1 || true)
                            else
                                (cd "$proj_dir" && "$npm_bin" install --omit=dev --no-audit --no-fund >/dev/null 2>&1 || true)
                            fi
                        fi
                    fi
                fi
            fi
        done
    fi
}

cleanup_old_releases() {
    local keep="${1:-3}"
    local releases_dir="$ROOT_DIR/releases"
    [ -d "$releases_dir" ] || return 0

    "$HOST_PY" - "$ROOT_DIR" "$keep" <<'PYEOF'
import json, shutil, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
keep = int(sys.argv[2])
releases_dir = root / "releases"

protected = set()
for link_name in ("current", "previous"):
    lp = root / link_name
    if lp.is_symlink() or lp.exists():
        try:
            protected.add(lp.resolve().name)
        except OSError:
            pass

sched_dir = root / "shared/scheduler"
marker_files = list((sched_dir / "active_tasks").glob("*.json")) if (sched_dir / "active_tasks").is_dir() else []
if (sched_dir / "active_task.json").exists():
    marker_files.append(sched_dir / "active_task.json")
for mf in marker_files:
    try:
        rid = json.loads(mf.read_text(encoding="utf-8")).get("release_id", "")
        if rid:
            protected.add(str(rid))
    except Exception:
        pass

inactive = []
for item in releases_dir.iterdir():
    if not item.is_dir() or item.is_symlink():
        continue
    if item.name in protected:
        continue
    inactive.append(item)

inactive.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
for old_dir in inactive[keep:]:
    if old_dir.parent.resolve() == releases_dir.resolve():
        shutil.rmtree(old_dir, ignore_errors=True)
PYEOF
}

cmd_install() {
    local rid="${1:-}"
    shift || true
    local wait_secs=30
    local require_idle=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --wait-seconds)
                wait_secs="${2:-30}"
                shift 2
                ;;
            --require-idle)
                require_idle=1
                shift
                ;;
            *)
                echo "❌ 未知参数: $1" >&2
                exit 2
                ;;
        esac
    done

    validate_release_id "$rid"
    local inc_dir="$ROOT_DIR/incoming/$rid"
    local manifest="$inc_dir/manifest.json"
    local archive="$inc_dir/release.tar.gz"

    if [ ! -f "$manifest" ] || [ ! -f "$archive" ]; then
        echo "❌ 找不到完整的 incoming 发布文件: $inc_dir" >&2
        exit 1
    fi

    acquire_lock
    if [ "$require_idle" = "1" ]; then
        wait_for_active_task_idle "$wait_secs"
    fi

    mkdir -p "$ROOT_DIR/releases" "$ROOT_DIR/shared/logs" "$ROOT_DIR/shared/scheduler"
    # 首次从平铺目录升级时，把旧日志迁移到 shared/logs/
    if [ ! -e "$ROOT_DIR/current" ] && [ -d "$ROOT_DIR/logs" ] && [ ! -L "$ROOT_DIR/logs" ]; then
        cp -rn "$ROOT_DIR/logs/." "$ROOT_DIR/shared/logs/" 2>/dev/null || true
    fi

    local rel_dir="$ROOT_DIR/releases/$rid"
    rm -rf "$rel_dir"
    mkdir -p "$rel_dir"

    # 校验压缩包、解压并逐文件校验 manifest SHA-256（失败绝不切 current）
    if ! "$HOST_PY" - "$manifest" "$archive" "$rel_dir" <<'PYEOF'
import hashlib, json, sys, tarfile
from pathlib import Path

manifest_path = Path(sys.argv[1])
archive_path = Path(sys.argv[2])
rel_dir = Path(sys.argv[3]).resolve()

def sha256_of(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()

manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
arch_info = manifest.get("archive", {})
if arch_info.get("sha256") and sha256_of(archive_path) != arch_info["sha256"]:
    raise SystemExit("release.tar.gz SHA-256 校验失败")

with tarfile.open(archive_path, "r:gz") as tf:
    import inspect
    for member in tf.getmembers():
        if member.issym() or member.islnk() or member.name.startswith("/") or ".." in Path(member.name).parts:
            raise SystemExit(f"归档包含不安全路径或链接: {member.name}")
    if "filter" in inspect.signature(tf.extractall).parameters:
        tf.extractall(rel_dir, filter="data")
    else:
        tf.extractall(rel_dir)

for item in manifest.get("files", []):
    fp = (rel_dir / item["path"]).resolve()
    fp.relative_to(rel_dir)
    if not fp.is_file():
        raise SystemExit(f"缺失文件: {item['path']}")
    if fp.stat().st_size != item["size"]:
        raise SystemExit(f"文件大小不匹配: {item['path']}")
    if sha256_of(fp) != item["sha256"]:
        raise SystemExit(f"文件哈希不匹配: {item['path']}")
PYEOF
    then
        rm -rf "$rel_dir"
        echo "❌ 发布包校验或解压失败，已自动清理并保持 current 不变" >&2
        exit 1
    fi

    if ! prepare_release_runtimes_and_shared "$rel_dir" "$manifest"; then
        rm -rf "$rel_dir"
        echo "❌ 依赖或共享目录挂载准备失败，保持 current 不变" >&2
        exit 1
    fi

    local old_target=""
    if [ -L "$ROOT_DIR/current" ]; then
        old_target="$(readlink "$ROOT_DIR/current")"
    fi

    if [ -n "$old_target" ] && [ "$old_target" != "releases/$rid" ]; then
        atomic_symlink "$old_target" "$ROOT_DIR/previous"
    fi
    atomic_symlink "releases/$rid" "$ROOT_DIR/current"

    local live_now=""
    live_now="$(list_live_tasks_inline)"
    if [ -z "$live_now" ]; then
        if ! reload_launchd_service || ! run_health_check; then
            echo "⚠️ 切换后健康检查失败！正在自动回滚到上一版本 ($old_target)..." >&2
            if [ -n "$old_target" ]; then
                atomic_symlink "$old_target" "$ROOT_DIR/current"
                reload_launchd_service || true
            fi
            exit 1
        fi
    else
        if ! run_health_check; then
            echo "⚠️ 切换后健康检查失败！正在自动回滚到上一版本 ($old_target)..." >&2
            if [ -n "$old_target" ]; then
                atomic_symlink "$old_target" "$ROOT_DIR/current"
            fi
            exit 1
        fi
    fi

    rm -rf "$inc_dir"
    # 同步最新监控与控制模块到 bin/，确保常驻监控服务与远程探针始终使用最新版本
    if [ -f "$ROOT_DIR/current/mac_monitor.py" ]; then
        cp "$ROOT_DIR/current/mac_monitor.py" "$ROOT_DIR/bin/mac_monitor.py" 2>/dev/null || true
    fi
    if [ -d "$ROOT_DIR/current/factory_lib" ]; then
        mkdir -p "$ROOT_DIR/bin/factory_lib"
        cp "$ROOT_DIR/current/factory_lib/"*.py "$ROOT_DIR/bin/factory_lib/" 2>/dev/null || true
    fi
    if [ -f "$ROOT_DIR/current/web/monitor.html" ]; then
        mkdir -p "$ROOT_DIR/bin/web"
        cp "$ROOT_DIR/current/web/monitor.html" "$ROOT_DIR/bin/web/monitor.html" 2>/dev/null || true
    fi
    # 同步完监控模块后自动重启 com.autofactory.monitor，防止 8766 内存继续运行旧版统计逻辑
    if [ "${AUTO_FACTORY_SKIP_LAUNCHCTL:-0}" != "1" ] && command -v launchctl >/dev/null 2>&1; then
        local mon_uid
        mon_uid="$(id -u)"
        launchctl kickstart -k "gui/${mon_uid}/com.autofactory.monitor" 2>/dev/null || true
    fi
    cleanup_old_releases 3
    if [ -n "$live_now" ]; then
        echo "✅ 免停机热激活成功: current -> releases/$rid（运行中任务 [$live_now] 继续在旧版本安全执行，新启动任务立即使用新版）"
    else
        echo "✅ 原子激活成功: current -> releases/$rid"
    fi
}

cmd_rollback() {
    local wait_secs=30
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --wait-seconds)
                wait_secs="${2:-30}"
                shift 2
                ;;
            *)
                shift
                ;;
        esac
    done

    if [ ! -L "$ROOT_DIR/previous" ]; then
        echo "❌ 没有可回滚的历史版本 (previous 不存在)" >&2
        exit 1
    fi

    acquire_lock
    wait_for_active_task_idle "$wait_secs"

    local prev_target cur_target=""
    prev_target="$(readlink "$ROOT_DIR/previous")"
    if [ -L "$ROOT_DIR/current" ]; then
        cur_target="$(readlink "$ROOT_DIR/current")"
    fi
    if [ ! -d "$ROOT_DIR/$prev_target" ]; then
        echo "❌ 回滚目标目录不存在: $ROOT_DIR/$prev_target" >&2
        exit 1
    fi

    atomic_symlink "$prev_target" "$ROOT_DIR/current"
    if [ -n "$cur_target" ] && [ "$cur_target" != "$prev_target" ]; then
        atomic_symlink "$cur_target" "$ROOT_DIR/previous"
    fi

    reload_launchd_service || true
    run_health_check
    echo "✅ 已回滚至: current -> $prev_target"
}

cmd_status() {
    echo "=== Mac 系统与原子发布状态 ==="
    echo "Architecture : $(uname -m)"
    echo "macOS        : $(sw_vers -productVersion 2>/dev/null || echo 'non-macos')"
    echo "Root Dir     : $ROOT_DIR"
    if [ -L "$ROOT_DIR/current" ]; then
        echo "Current      : $(readlink "$ROOT_DIR/current")"
    else
        echo "Current      : not-installed"
    fi
    if [ -L "$ROOT_DIR/previous" ]; then
        echo "Previous     : $(readlink "$ROOT_DIR/previous")"
    else
        echo "Previous     : none"
    fi
    echo "Python       : $HOST_PY"
    echo "Node         : ${HOST_NODE:-not-found}"
    local active_desc
    active_desc="$("$HOST_PY" - "$ROOT_DIR/shared/scheduler" <<'PYEOF'
import json, os, sys
from pathlib import Path
sched = Path(sys.argv[1])
cands = list(sorted((sched / "active_tasks").glob("*.json"))) if (sched / "active_tasks").is_dir() else []
if (sched / "active_task.json").is_file():
    cands.append(sched / "active_task.json")
found = {}
for fp in cands:
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        tid = str(data.get("task_id", "")).strip() or f"pid:{pid}"
        if pid > 0:
            try:
                os.kill(pid, 0)
            except PermissionError:
                pass
            except OSError:
                continue
            if tid not in found:
                found[tid] = f"{tid}(PID {pid})"
    except Exception:
        continue
if found:
    print(f"{len(found)}/5 -> " + ", ".join(found.values()))
else:
    print("idle")
PYEOF
)"
    echo "Active Task  : $active_desc"
    if command -v launchctl >/dev/null 2>&1; then
        echo "Launchd      : $(launchctl list | grep com.autofactory.scheduler || echo 'not-loaded')"
    fi
    echo "Releases     : $(ls -1 "$ROOT_DIR/releases" 2>/dev/null | tr '\n' ' ' || echo 'none')"

    local utc_today
    utc_today="$(date -u '+%Y-%m-%d')"
    local report="$ROOT_DIR/shared/logs/今日运行看板_${utc_today}.md"
    if [ -f "$report" ]; then
        echo ""
        echo "=== 今日运行看板 (${utc_today} UTC) ==="
        cat "$report"
    fi
}

SUBCMD="${1:-status}"
shift || true
case "$SUBCMD" in
    install)
        cmd_install "$@"
        ;;
    rollback)
        cmd_rollback "$@"
        ;;
    status)
        cmd_status
        ;;
    *)
        echo "用法: $0 {install <release_id> [--wait-seconds N] [--require-idle]|status|rollback [--wait-seconds N]}" >&2
        exit 2
        ;;
esac
