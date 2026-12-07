import { icon } from "../icons.js";
import { store } from "../store.js";
import { escapeHtml, formatCompactNum, utcToBeijing } from "../utils.js";

const STATUS_PRIORITY = { running: 0, error: 1, pending: 2, completed: 3 };

function statusBadgeHtml(p) {
  const st = p.ui_status || "pending";
  if (st === "running") return `<span class="badge badge-running"><span class="status-dot dot-running"></span>运行中</span>`;
  if (st === "completed") return `<span class="badge badge-completed">${icon("check", "icon")}已完成</span>`;
  if (st === "error") return `<span class="badge badge-error">${icon("alert", "icon")}异常</span>`;
  return `<span class="badge badge-pending">待运行</span>`;
}

function renderCardInner(p) {
  const total = Number(p.total || 0);
  const done = Number(p.effective_done ?? (Number(p.success || 0) + Number(p.skipped || 0)));
  const fail = Number(p.failed || 0);
  const skip = Number(p.skipped || 0);
  const pending = Math.max(0, Number(p.pending ?? total - done - fail));
  const compPct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
  const errPct = total > 0 ? Math.min(100 - compPct, (fail / total) * 100) : 0;
  const compVal = p.completion_rate !== null && p.completion_rate !== undefined ? Number(p.completion_rate) : null;
  const succVal = p.success_rate !== null && p.success_rate !== undefined ? Number(p.success_rate) : null;
  const compText = compVal !== null && Number.isFinite(compVal) ? `${compVal}%` : "0%";
  const rateText = succVal !== null && Number.isFinite(succVal) ? `成功率 ${succVal}%` : "成功率 —";
  const bjTime = p.shanghai_time ? String(p.shanghai_time).replace(" (次日)", "+1") : utcToBeijing(p.utc_time);

  let detailHtml = "";
  if (total === 0) {
    detailHtml = p.launch_count > 0 ? `已启动 ${p.launch_count} 次` : "暂无台账";
  } else if (fail === 0 && pending === 0 && p.ui_status === "completed") {
    detailHtml = `<span class="c-ok">全部完成</span>`;
  } else {
    const parts = [];
    if (fail > 0) parts.push(`<span class="c-err">失败 ${fail}</span>`);
    if (skip > 0) parts.push(`跳过 ${skip}`);
    if (pending > 0) parts.push(`待跑 ${pending}`);
    detailHtml = parts.join(" · ") || "待执行";
  }

  let fruitText = "";
  if (Number(p.points_total || 0) > 0) {
    fruitText = `积分 ${formatCompactNum(p.points_total)}`;
  } else if (Number(p.invites_total || 0) > 0) {
    fruitText = `邀请 ${formatCompactNum(p.invites_total)}`;
  } else if (p.fruit_summary && p.fruit_summary !== "待执行") {
    fruitText = p.fruit_summary;
  }

  const isToday = store.af ? Boolean(store.af.is_today) && !store.dateSwitching : true;
  const busy = store.busyTasks.has(p.id);
  let quickBtn = "";
  if (isToday && store.af?.write_enabled === true) {
    if (p.is_running) {
      quickBtn = `<button type="button" class="m-quick-btn is-stop" data-action="card-stop" data-task-id="${escapeHtml(p.id)}" title="停止 ${escapeHtml(p.id)}" ${busy ? "disabled" : ""}>${icon("stop")}</button>`;
    } else {
      quickBtn = `<button type="button" class="m-quick-btn" data-action="card-run" data-task-id="${escapeHtml(p.id)}" title="运行默认 ${escapeHtml(p.id)}" ${busy ? "disabled" : ""}>${icon("play")}</button>`;
    }
  }

  return `
    <div class="m-row-1">
      <div class="m-title-block">
        <span class="m-name" title="${escapeHtml(p.name)} (${escapeHtml(p.id)})">${escapeHtml(p.name)}</span>
        <span class="m-sched" title="每日排期：北京 ${escapeHtml(bjTime)} (${escapeHtml(p.utc_time)} UTC)">
          ${!p.enabled || p.archived ? icon("pause") : ""}
          <span>${escapeHtml(bjTime)}</span>
        </span>
      </div>
      <div class="m-status-area">
        ${quickBtn}
        ${statusBadgeHtml(p)}
      </div>
    </div>
    <div class="m-row-2 tabular-nums">
      <span class="m-progress-text"><strong>${done} / ${total}</strong> (${compText})</span>
      <span class="m-rate">${rateText}</span>
    </div>
    <div class="m-track" aria-hidden="true">
      <div class="seg-ok" style="width:${compPct.toFixed(1)}%"></div>
      <div class="seg-err" style="width:${errPct.toFixed(1)}%"></div>
    </div>
    <div class="m-row-4 tabular-nums">
      <span class="m-detail">${detailHtml}</span>
      <span class="m-fruit">${escapeHtml(fruitText)}</span>
    </div>
  `;
}

function getVisibleProjects() {
  const all = store.af?.daily_report?.projects || [];
  const base = all.filter((p) => store.afShowArchived || !p.archived);
  const kw = store.afSearch.trim().toLowerCase();

  let list = base.filter((p) => {
    if (store.afFilter !== "all" && p.ui_status !== store.afFilter) return false;
    if (kw) {
      const hay = `${p.id} ${p.name} ${p.type || ""}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  if (store.afSortMode === "priority") {
    list = list.slice().sort((a, b) => {
      const pa = STATUS_PRIORITY[a.ui_status] ?? 9;
      const pb = STATUS_PRIORITY[b.ui_status] ?? 9;
      if (pa !== pb) return pa - pb;
      return 0;
    });
  }
  return { base, list };
}

export function renderMatrixToolbar(base) {
  const el = document.getElementById("afMatrixToolbar");
  if (!el) return;

  const counts = { all: base.length, running: 0, error: 0, completed: 0, pending: 0 };
  for (const p of base) {
    if (counts[p.ui_status] !== undefined) counts[p.ui_status]++;
  }

  const tabs = [
    ["all", "全部"],
    ["running", "运行中"],
    ["error", "异常"],
    ["completed", "已完成"],
    ["pending", "待运行"],
  ];

  // Preserve search input focus if user is currently typing inside #afSearchInput
  const searchFocused = document.activeElement?.id === "afSearchInput";
  const pillsHtml = tabs
    .map(
      ([key, label]) => `
      <button type="button" class="filter-pill ${store.afFilter === key ? "active" : ""}" data-action="set-af-filter" data-filter="${key}">
        <span>${label}</span>
        <span class="filter-count">${counts[key]}</span>
      </button>`
    )
    .join("");

  let pillsWrap = el.querySelector(".filter-pills");
  if (!pillsWrap) {
    el.innerHTML = `
      <div class="filter-pills">${pillsHtml}</div>
      <div class="toolbar-controls">
        <input id="afSearchInput" class="input" type="search" placeholder="搜索项目..." style="width:168px;" />
        <select id="afSortSelect" class="select" aria-label="排序方式">
          <option value="fixed">固定顺序</option>
          <option value="priority">运行/异常置顶</option>
        </select>
        <label class="checkbox-label">
          <input id="afShowArchivedChk" type="checkbox" />
          <span>显示归档</span>
        </label>
      </div>
    `;
  } else {
    pillsWrap.innerHTML = pillsHtml;
  }

  const searchInput = document.getElementById("afSearchInput");
  if (searchInput && !searchFocused && searchInput.value !== store.afSearch) {
    searchInput.value = store.afSearch;
  }
  const sortSelect = document.getElementById("afSortSelect");
  if (sortSelect && sortSelect.value !== store.afSortMode) {
    sortSelect.value = store.afSortMode;
  }
  const archChk = document.getElementById("afShowArchivedChk");
  if (archChk) {
    archChk.checked = Boolean(store.afShowArchived);
  }
}

export function renderMatrix() {
  const grid = document.getElementById("afMatrixGrid");
  if (!grid) return;

  if (!store.af) {
    grid.innerHTML = `<div class="muted-text" style="grid-column:1/-1;padding:24px;text-align:center;">正在读取调度状态与项目台账...</div>`;
    return;
  }
  if (!store.af.available) {
    grid.innerHTML = `<div class="muted-text" style="grid-column:1/-1;padding:24px;text-align:center;">${escapeHtml(store.af.error || "Auto-Factory 不可用")}</div>`;
    return;
  }

  const { base, list } = getVisibleProjects();
  renderMatrixToolbar(base);

  if (list.length === 0) {
    grid.innerHTML = `<div class="muted-text" style="grid-column:1/-1;padding:24px;text-align:center;">当前筛选下暂无项目</div>`;
    return;
  }

  // Keyed DOM diff update: reuses existing card elements so hover/focus stay intact
  const existingMap = new Map();
  for (const node of Array.from(grid.children)) {
    const tid = node.classList.contains("m-card") ? node.getAttribute("data-task-id") : null;
    if (tid) existingMap.set(tid, node);
    else node.remove();
  }

  const targetIds = new Set(list.map((p) => p.id));
  for (const [tid, node] of existingMap.entries()) {
    if (!targetIds.has(tid)) {
      node.remove();
      existingMap.delete(tid);
    }
  }

  list.forEach((p, idx) => {
    let card = existingMap.get(p.id);
    const isSelected = store.selectedTaskId === p.id;
    const cls = `m-card status-${p.ui_status} ${isSelected ? "selected" : ""} ${!p.enabled || p.archived ? "paused-card" : ""}`;
    const snapKey = JSON.stringify([
      p.name,
      p.ui_status,
      p.enabled,
      p.archived,
      p.utc_time,
      p.is_running,
      p.total,
      p.effective_done,
      p.failed,
      p.skipped,
      p.pending,
      p.points_total,
      p.invites_total,
      p.completion_rate,
      p.success_rate,
      p.launch_count,
      p.fruit_summary,
      isSelected,
      store.busyTasks.has(p.id),
      store.af?.is_today,
      store.af?.write_enabled,
      store.dateSwitching,
    ]);

    if (!card) {
      card = document.createElement("article");
      card.setAttribute("role", "listitem");
      card.setAttribute("tabindex", "0");
      card.setAttribute("data-task-id", p.id);
      card.className = cls;
      card.dataset.snapKey = snapKey;
      card.innerHTML = renderCardInner(p);
    } else {
      if (card.className !== cls) card.className = cls;
      if (card.dataset.snapKey !== snapKey) {
        card.dataset.snapKey = snapKey;
        card.innerHTML = renderCardInner(p);
      }
    }

    const currentAtIdx = grid.children[idx];
    if (currentAtIdx !== card) {
      grid.insertBefore(card, currentAtIdx || null);
    }
  });
}
