import { icon } from "../icons.js";
import { store } from "../store.js";
import { escapeHtml } from "../utils.js";

function schedulerPill(af) {
  const st = af?.scheduler_status || "unknown";
  if (st === "running") {
    return `<span class="tel-pill" title="调度器守护进程运行中"><span class="status-dot dot-ok"></span><strong>调度在线</strong></span>`;
  }
  if (st === "stopped") {
    return `<span class="tel-pill" title="未检测到调度器守护进程"><span class="status-dot dot-err"></span><strong>调度停止</strong></span>`;
  }
  return `<span class="tel-pill" title="无法确认调度器进程状态"><span class="status-dot dot-muted"></span><span>调度未知</span></span>`;
}

function proxyPopoverHtml(pool) {
  if (!pool) {
    return `<div class="popover-card"><div class="muted-text">正在读取代理池快照...</div></div>`;
  }
  if (!pool.available) {
    return `
      <div class="popover-card" id="proxyPopoverCard">
        <div class="popover-row"><span>代理池快照</span><strong>未检测到</strong></div>
        <div class="muted-text">${escapeHtml(pool.last_refresh_error || "当前未找到 live_clash_ports.json")}</div>
        ${
          pool.refresh_supported
            ? `<button type="button" class="btn btn-primary btn-xs w-full" data-action="refresh-proxy" ${pool.refresh_running ? "disabled" : ""}>${icon("refresh")}<span>${pool.refresh_running ? "探活刷新中..." : "立即探活刷新"}</span></button>`
            : ""
        }
      </div>`;
  }

  return `
    <div class="popover-card" id="proxyPopoverCard">
      <div class="popover-row"><span>可用端口</span><strong class="tabular-nums">${pool.live_count} / ${pool.total_listeners}</strong></div>
      <div class="popover-row"><span>端口段</span><strong>${escapeHtml(pool.port_range || "--")}</strong></div>
      ${pool.median_latency_ms !== null && pool.median_latency_ms !== undefined ? `<div class="popover-row"><span>中位延迟</span><strong>${pool.median_latency_ms} ms</strong></div>` : ""}
      ${pool.unique_ip_count !== null && pool.unique_ip_count !== undefined ? `<div class="popover-row"><span>独立 IP / 网段</span><strong>${pool.unique_ip_count} IP / ${pool.subnet_24_count ?? "--"} /24</strong></div>` : ""}
      <div class="popover-row"><span>更新时间</span><strong>${escapeHtml(pool.updated_at || "--")}</strong></div>
      ${pool.stale ? `<div class="badge badge-warn">上次刷新失败，当前展示缓存快照</div>` : ""}
      ${pool.last_refresh_error ? `<div class="muted-text" style="color:var(--err-text);">${escapeHtml(pool.last_refresh_error)}</div>` : ""}
      ${
        pool.refresh_supported
          ? `<button type="button" class="btn btn-primary btn-xs w-full" data-action="refresh-proxy" ${pool.refresh_running ? "disabled" : ""}>${icon("refresh")}<span>${pool.refresh_running ? "后台探活刷新中..." : "立即探活刷新"}</span></button>`
          : `<div class="muted-text">当前主机未配置独立池脚本（仅只读展示）</div>`
      }
    </div>`;
}

export function renderTopbar() {
  const el = document.getElementById("topbar");
  if (!el) return;

  const af = store.af;
  const projects = af?.daily_report?.projects || [];
  const visibleCount = projects.filter((p) => store.afShowArchived || !p.archived).length;
  const activeCount = (af?.active_tasks || []).length;
  const maxConc = af?.max_concurrent_tasks || 10;
  const utcHm = af?.utc_hm || "--:--";
  const bjClock = af?.shanghai_now ? String(af.shanghai_now).slice(11, 19) : "--:--:--";
  const isToday = af ? Boolean(af.is_today) : true;
  const availDates = af?.daily_report?.available_dates || (af?.report_date ? [af.report_date] : []);
  const curDate = store.afDate || af?.report_date || "";

  const pool = store.proxyPool;
  let poolLabel = "代理池 --";
  let poolDot = "dot-muted";
  if (pool?.refresh_running) {
    poolLabel = "代理池 探活中...";
    poolDot = "dot-running";
  } else if (pool?.available) {
    poolLabel = `代理池 ${pool.live_count}/${pool.total_listeners}`;
    if (pool.unique_ip_count !== null && pool.unique_ip_count !== undefined) {
      poolLabel += ` · ${pool.unique_ip_count} IP`;
    }
    poolDot = pool.stale ? "dot-warn" : pool.live_count > 0 ? "dot-ok" : "dot-err";
  }

  const dateOptions = availDates
    .map((dt) => `<option value="${escapeHtml(dt)}" ${dt === curDate ? "selected" : ""}>${escapeHtml(dt)} UTC</option>`)
    .join("");
  const datesKey = availDates.join(",");
  const proxySig = JSON.stringify([
    Boolean(store.proxyPopoverOpen),
    poolLabel,
    poolDot,
    pool?.available,
    pool?.live_count,
    pool?.total_listeners,
    pool?.port_range,
    pool?.median_latency_ms,
    pool?.unique_ip_count,
    pool?.subnet_24_count,
    pool?.updated_at,
    pool?.stale,
    pool?.refresh_supported,
    pool?.refresh_running,
    pool?.last_refresh_error,
  ]);
  const viewKey = ["af", "billing", "hub"].includes(store.mainView) ? store.mainView : "af";

  if (el.dataset.view !== viewKey || !el.querySelector("#tbVisibleCount")) {
    el.dataset.view = viewKey;
    el.innerHTML = `
      <div class="topbar-left">
        <div class="seg-group" role="tablist" aria-label="主视图切换">
          <button type="button" class="seg-btn ${viewKey === "af" ? "active" : ""}" data-action="switch-view" data-view="af">
            ${icon("terminal")}
            <span>Auto-Factory</span>
            <span class="filter-count" id="tbVisibleCount">${visibleCount}</span>
          </button>
          <button type="button" class="seg-btn ${viewKey === "billing" ? "active" : ""}" data-action="switch-view" data-view="billing">
            ${icon("wallet")}
            <span>计费盈亏</span>
          </button>
          <button type="button" class="seg-btn ${viewKey === "hub" ? "active" : ""}" data-action="switch-view" data-view="hub">
            ${icon("sliders")}
            <span>独立扩展</span>
          </button>
        </div>
      </div>

      ${
        viewKey === "af"
          ? `
      <div class="topbar-center">
        <span class="tel-pill tabular-nums hide-compact" title="服务端标准 UTC 与北京时间">
          ${icon("clock")}
          <span id="tbClockText">UTC <strong>${escapeHtml(utcHm)}</strong> · 北京 <strong>${escapeHtml(bjClock)}</strong></span>
        </span>
        <span id="tbSchedulerSlot">${schedulerPill(af)}</span>
        <span class="tel-pill tabular-nums" id="tbConcSlot" title="调度器并发占用">
          <span class="status-dot ${activeCount > 0 ? "dot-running" : "dot-muted"}"></span>
          <span>并发 <strong>${activeCount}/${maxConc}</strong></span>
        </span>
        <div class="popover-anchor" id="tbProxyAnchor">
          <button type="button" class="tel-pill tel-btn tabular-nums" data-action="toggle-proxy-popover" title="点击查看代理池与探活">
            <span class="status-dot ${poolDot}"></span>
            <span>${escapeHtml(poolLabel)}</span>
            ${icon("chevronDown")}
          </button>
          ${store.proxyPopoverOpen ? proxyPopoverHtml(pool) : ""}
        </div>
        <select class="select tabular-nums" id="afDatePicker" aria-label="切换 UTC 日期" data-dates="${escapeHtml(datesKey)}" data-synced-date="${escapeHtml(curDate)}" ${availDates.length === 0 ? "disabled" : ""}>
          ${dateOptions || `<option value="">--</option>`}
        </select>
        <button type="button" id="tbHistoryBtn" class="tel-pill history-pill ${isToday ? "hidden" : ""}" data-action="back-to-today" title="当前处于历史日期只读视图，点击回到今日">历史视图 · 回到今日</button>
      </div>`
          : `<div class="topbar-center"><span class="tel-pill">${
              viewKey === "billing" ? "Gas 统计 · 账号估值 · 空投盈亏账本" : "独立脚本调度与凭证中心"
            }</span></div>`
      }

      <div class="topbar-right">
        <button type="button" id="tbRestartSchedBtn" class="btn btn-xs ${af?.can_restart_scheduler && store.mainView === "af" ? "" : "hidden"}" data-action="restart-scheduler" title="重启 macOS 调度守护">${icon("refresh")}<span>重启调度</span></button>
        <button type="button" id="tbThemeBtn" class="btn btn-icon" data-action="toggle-theme" data-theme="${escapeHtml(store.theme)}" title="切换暗色 / 浅色主题" aria-label="切换主题">
          ${store.theme === "dark" ? icon("sun") : icon("moon")}
        </button>
        <button type="button" class="btn btn-icon" data-action="open-settings" title="系统设置与通知推送" aria-label="系统设置">
          ${icon("settings")}
        </button>
      </div>
    `;
    const anchor = document.getElementById("tbProxyAnchor");
    if (anchor) anchor.dataset.proxySig = proxySig;
    return;
  }

  const visCountEl = document.getElementById("tbVisibleCount");
  if (visCountEl) visCountEl.textContent = String(visibleCount);

  if (store.mainView === "af") {
    const clockEl = document.getElementById("tbClockText");
    if (clockEl) {
      const nextClockHtml = `UTC <strong>${escapeHtml(utcHm)}</strong> · 北京 <strong>${escapeHtml(bjClock)}</strong>`;
      if (clockEl.innerHTML !== nextClockHtml) clockEl.innerHTML = nextClockHtml;
    }

    const schedEl = document.getElementById("tbSchedulerSlot");
    if (schedEl) {
      const nextSchedHtml = schedulerPill(af);
      if (schedEl.innerHTML !== nextSchedHtml) schedEl.innerHTML = nextSchedHtml;
    }

    const concEl = document.getElementById("tbConcSlot");
    if (concEl) {
      const nextConcHtml = `<span class="status-dot ${activeCount > 0 ? "dot-running" : "dot-muted"}"></span><span>并发 <strong>${activeCount}/${maxConc}</strong></span>`;
      if (concEl.innerHTML !== nextConcHtml) concEl.innerHTML = nextConcHtml;
    }

    const proxyAnchor = document.getElementById("tbProxyAnchor");
    if (proxyAnchor && proxyAnchor.dataset.proxySig !== proxySig) {
      proxyAnchor.dataset.proxySig = proxySig;
      proxyAnchor.innerHTML = `
        <button type="button" class="tel-pill tel-btn tabular-nums" data-action="toggle-proxy-popover" title="点击查看代理池与探活">
          <span class="status-dot ${poolDot}"></span>
          <span>${escapeHtml(poolLabel)}</span>
          ${icon("chevronDown")}
        </button>
        ${store.proxyPopoverOpen ? proxyPopoverHtml(pool) : ""}
      `;
    }

    const picker = document.getElementById("afDatePicker");
    if (picker) {
      const datesChanged = picker.dataset.dates !== datesKey;
      if (datesChanged) {
        picker.dataset.dates = datesKey;
        picker.innerHTML = dateOptions || `<option value="">--</option>`;
      }
      picker.disabled = availDates.length === 0;
      const appDateChanged = picker.dataset.syncedDate !== curDate;
      if (datesChanged || appDateChanged || (picker.value !== curDate && document.activeElement !== picker)) {
        picker.value = curDate;
        picker.dataset.syncedDate = curDate;
      }
    }

    const historyBtn = document.getElementById("tbHistoryBtn");
    if (historyBtn) {
      historyBtn.classList.toggle("hidden", isToday);
    }
  }

  const restartBtn = document.getElementById("tbRestartSchedBtn");
  if (restartBtn) {
    restartBtn.classList.toggle("hidden", !(af?.can_restart_scheduler && store.mainView === "af"));
  }

  const themeBtn = document.getElementById("tbThemeBtn");
  if (themeBtn && themeBtn.dataset.theme !== store.theme) {
    themeBtn.dataset.theme = store.theme;
    themeBtn.innerHTML = store.theme === "dark" ? icon("sun") : icon("moon");
  }
}
