import { icon } from "../icons.js";
import { store } from "../store.js";
import { escapeHtml, formatDurationMs, formatTimeShort } from "../utils.js";

function hubStatusBadge(status, isRunning) {
  if (isRunning || status === "running") return `<span class="badge badge-running">运行中</span>`;
  if (status === "auth_expired") return `<span class="badge badge-warn">登录过期</span>`;
  if (status === "success") return `<span class="badge badge-completed">正常</span>`;
  if (status === "failed") return `<span class="badge badge-error">失败</span>`;
  if (status === "stopped" || status === "cancelled") return `<span class="badge badge-pending">已停止</span>`;
  return `<span class="badge badge-pending">待机</span>`;
}

export function renderHubView() {
  const host = document.getElementById("viewHub");
  if (!host) return;
  const d = store.hubDashboard;
  if (!d) {
    host.innerHTML = `<div class="muted-text" style="padding:24px;text-align:center;">正在加载独立扩展项目...</div>`;
    return;
  }

  const kw = store.hubSearch.trim().toLowerCase();
  const filtered = (d.projects || []).filter((p) => {
    if (store.hubFilter === "archived") {
      if (!p.archived) return false;
    } else if (p.archived) {
      return false;
    }
    if (store.hubFilter === "auth_expired" && p.last_status !== "auth_expired") return false;
    if (store.hubFilter === "failed" && p.last_status !== "failed") return false;
    if (store.hubFilter === "running" && !p.is_running) return false;
    if (store.hubFilter === "cron" && p.mode !== "cron") return false;
    if (store.hubFilter === "daemon" && p.mode !== "daemon") return false;
    if (kw && !`${p.name} ${p.category} ${p.description} ${p.workdir}`.toLowerCase().includes(kw)) return false;
    return true;
  });

  const filters = [
    ["all", "全部"],
    ["auth_expired", "登录过期"],
    ["failed", "报错"],
    ["running", "运行中"],
    ["cron", "定时"],
    ["daemon", "常驻"],
    ["archived", "已归档"],
  ];

  const metaLine = `服务器本地时间 ${formatTimeShort(d.server_time)} · 活跃 ${d.summary.enabled_projects}/${d.summary.total_projects} · 运行中 ${d.summary.running_now}`;
  const pillsHtml = filters
    .map(
      ([k, lbl]) =>
        `<button type="button" class="filter-pill ${store.hubFilter === k ? "active" : ""}" data-action="hub-set-filter" data-filter="${k}">${lbl}</button>`
    )
    .join("");

  if (!host.querySelector("#hubGridHost")) {
    host.innerHTML = `
      <div class="hub-header">
        <div>
          <h2 style="margin:0;font-size:16px;">独立扩展项目中心</h2>
          <div id="hubMetaLine" class="muted-text mono" style="font-size:11.5px;"></div>
        </div>
        <div class="toolbar-controls">
          <input id="hubDatePicker" type="date" class="input" value="${escapeHtml(store.hubDate || d.date || "")}" />
          <button type="button" class="btn" data-action="hub-sync-all">${icon("refresh")}<span>同步全部 Git</span></button>
          <button type="button" class="btn btn-primary" data-action="hub-open-create">${icon("plus")}<span>新增项目</span></button>
        </div>
      </div>

      <div class="matrix-toolbar" style="margin-bottom:12px;">
        <div class="filter-pills" id="hubFilterPills">${pillsHtml}</div>
        <input id="hubSearchInput" class="input" type="search" placeholder="搜索扩展项目..." style="width:200px;" />
      </div>

      <div class="hub-grid" id="hubGridHost"></div>
      <div class="hub-runs" id="hubRunsHost"></div>
    `;
  } else {
    const pillsWrap = document.getElementById("hubFilterPills");
    if (pillsWrap) pillsWrap.innerHTML = pillsHtml;
  }

  const metaEl = document.getElementById("hubMetaLine");
  if (metaEl) metaEl.textContent = metaLine;
  const searchEl = document.getElementById("hubSearchInput");
  if (searchEl && document.activeElement !== searchEl && searchEl.value !== store.hubSearch) {
    searchEl.value = store.hubSearch;
  }

  const gridHost = document.getElementById("hubGridHost");
  if (gridHost) {
    gridHost.innerHTML =
      filtered.length === 0
        ? `<div class="muted-text" style="grid-column:1/-1;padding:24px;text-align:center;">暂无符合条件的独立扩展项目</div>`
        : filtered
            .map((p) => {
              const ts = p.today_stats || { total_runs: 0, success_runs: 0, failed_runs: 0 };
              return `
                <article class="hub-card ${p.enabled ? "" : "disabled-card"}">
                  <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
                    <div>
                      <div style="font-weight:600;font-size:14px;">${escapeHtml(p.name)}</div>
                      <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:4px;">
                        ${hubStatusBadge(p.last_status, p.is_running)}
                        <span class="badge">${escapeHtml(p.category || "默认")}</span>
                        <span class="badge mono">${escapeHtml(p.mode === "daemon" ? "24h常驻" : p.mode === "manual" ? "手动" : p.cron_expr)}</span>
                      </div>
                    </div>
                    <label class="switch">
                      <input type="checkbox" data-action="hub-toggle-enabled" data-id="${p.id}" ${p.enabled ? "checked" : ""} />
                    </label>
                  </div>
                  ${p.description ? `<div class="muted-text">${escapeHtml(p.description)}</div>` : ""}
                  <div class="muted-text mono" style="font-size:11.5px;">
                    当日 ${ts.total_runs} 次 (成功 ${ts.success_runs} / 失败 ${ts.failed_runs}) · 最近 ${escapeHtml(formatTimeShort(p.last_run_at))} (${escapeHtml(formatDurationMs(p.last_duration_ms))})
                  </div>
                  <div class="muted-text mono" style="font-size:11px;">目录：${escapeHtml(p.workdir)} ${p.workdir_exists ? "" : "(不存在)"}</div>
                  ${p.last_summary ? `<div class="cmd-preview-box" style="padding:6px 8px;">${escapeHtml(p.last_summary)}</div>` : ""}
                  <div style="display:flex;gap:6px;flex-wrap:wrap;padding-top:6px;border-top:1px solid var(--border-hairline);">
                    ${
                      p.is_running
                        ? `<button type="button" class="btn btn-danger btn-xs" data-action="hub-stop" data-id="${p.id}">停止</button>`
                        : `<button type="button" class="btn btn-primary btn-xs" data-action="hub-run" data-id="${p.id}">运行</button>`
                    }
                    <button type="button" class="btn btn-xs ${p.last_status === "auth_expired" ? "btn-warn" : ""}" data-action="hub-auth" data-id="${p.id}">凭证/重登</button>
                    <button type="button" class="btn btn-xs" data-action="hub-log" data-id="${p.id}">日志</button>
                    ${p.git_repo_url ? `<button type="button" class="btn btn-xs" data-action="hub-sync" data-id="${p.id}">同步Git</button>` : ""}
                    <button type="button" class="btn btn-xs" data-action="hub-edit" data-id="${p.id}">编辑</button>
                    <button type="button" class="btn btn-xs" data-action="hub-archive" data-id="${p.id}" data-archived="${!p.archived}">${p.archived ? "恢复" : "归档"}</button>
                    <button type="button" class="btn btn-danger btn-xs" data-action="hub-delete" data-id="${p.id}">${icon("trash")}</button>
                  </div>
                </article>`;
            })
            .join("");
  }

  const runsHost = document.getElementById("hubRunsHost");
  if (runsHost) {
    runsHost.innerHTML = `
      <div style="font-weight:600;margin-bottom:8px;">当日运行记录</div>
      ${
        !d.recent_runs || d.recent_runs.length === 0
          ? `<div class="muted-text">该日期暂无执行记录</div>`
          : d.recent_runs
              .map(
                (r) => `
                <div class="hub-run-row" data-action="hub-run-row-log" data-proj-id="${r.project_id}" data-run-id="${r.id}">
                  <div style="display:flex;align-items:center;gap:8px;">
                    ${hubStatusBadge(r.status, r.status === "running")}
                    <strong>${escapeHtml(r.project_name)}</strong>
                    <span class="muted-text">[${escapeHtml(r.trigger_type)}] ${escapeHtml(r.summary || "")}</span>
                  </div>
                  <div class="muted-text mono">${escapeHtml(formatTimeShort(r.started_at))} · ${escapeHtml(formatDurationMs(r.duration_ms))}</div>
                </div>`
              )
              .join("")
      }
    `;
  }
}
