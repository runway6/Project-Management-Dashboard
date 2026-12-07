export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function utcToBeijing(hm) {
  const m = /^(\d{2}):(\d{2})$/.exec(String(hm || "").trim());
  if (!m) return "--:--";
  const h = Number(m[1]);
  const mm = Number(m[2]);
  if (h > 23 || mm > 59) return "--:--";
  const bjH = (h + 8) % 24;
  return `${String(bjH).padStart(2, "0")}:${String(mm).padStart(2, "0")}${h + 8 >= 24 ? "+1" : ""}`;
}

export function formatUtcClock(isoOrHm) {
  if (!isoOrHm) return "--:--";
  const s = String(isoOrHm).trim();
  if (/^\d{2}:\d{2}/.test(s)) return s.slice(0, 5);
  return s;
}

export function formatCompactNum(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num) || num <= 0) return "0";
  return num.toLocaleString("en-US");
}

export function formatDurationMs(ms) {
  if (ms === null || ms === undefined) return "--";
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export function formatTimeShort(iso) {
  if (!iso) return "--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function compressIndices(indices) {
  const nums = Array.from(new Set(indices.map(Number).filter((x) => Number.isInteger(x) && x > 0))).sort((a, b) => a - b);
  if (nums.length === 0) return "";
  const out = [];
  let start = nums[0];
  let prev = nums[0];
  for (let i = 1; i < nums.length; i++) {
    const n = nums[i];
    if (n === prev + 1) {
      prev = n;
    } else {
      out.push(start === prev ? `${start}` : `${start}-${prev}`);
      start = prev = n;
    }
  }
  out.push(start === prev ? `${start}` : `${start}-${prev}`);
  return out.join(",");
}

export function newClientOpId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return `op-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

const ZERO_FAIL_RE = /(?:失败\s*[:=：]?\s*0(?!\d)|❌\s*失败\s*0(?!\d))/;
const SUMMARY_WORD_RE = /(完成|台账|汇总|摘要|跳过)/;
const STRICT_ERR_RE = /(❌|\bERROR\b|\bTraceback\b|\bTIMEOUT\b|\bException\b|异常|失败)/;
const WARN_RE = /(⚠️|\bWARN\b|\bWARNING\b|警告)/;
const SUCCESS_RE = /(✅|\[AUTO_SUMMARY\]|全部完成|SUCCESS)/;

export function classifyLogLine(line) {
  if (line.startsWith("=====") || line.includes("[CONTROL_RUN]") || line.includes("[MOBILE_RUN]")) {
    return "lv-meta";
  }
  if (STRICT_ERR_RE.test(line)) {
    if (ZERO_FAIL_RE.test(line) && SUMMARY_WORD_RE.test(line) && !/\b(?:Traceback|Exception|ERROR|TIMEOUT)\b/.test(line)) {
      return "lv-success";
    }
    return "lv-error";
  }
  if (WARN_RE.test(line)) return "lv-warn";
  if (SUCCESS_RE.test(line)) return "lv-success";
  return "";
}

const ANSI_ESCAPE_RE = /\x1b\[[0-9;?]*[ -/]*[@-~]/g;

export function stripAnsi(text) {
  return String(text ?? "").replace(ANSI_ESCAPE_RE, "");
}

/**
 * Safely populate an HTMLElement with highlighted matches using pure text nodes + <mark>.
 * Never uses innerHTML so log strings cannot execute scripts.
 */
export function appendHighlightedText(parentEl, rawText, query) {
  const text = stripAnsi(rawText);
  const q = String(query || "").trim();
  if (!q) {
    parentEl.textContent = text;
    return;
  }
  const lower = text.toLowerCase();
  const qLower = q.toLowerCase();
  let cursor = 0;
  let pos = lower.indexOf(qLower, cursor);
  while (pos !== -1) {
    if (pos > cursor) {
      parentEl.appendChild(document.createTextNode(text.slice(cursor, pos)));
    }
    const mark = document.createElement("mark");
    mark.textContent = text.slice(pos, pos + q.length);
    parentEl.appendChild(mark);
    cursor = pos + q.length;
    pos = lower.indexOf(qLower, cursor);
  }
  if (cursor < text.length) {
    parentEl.appendChild(document.createTextNode(text.slice(cursor)));
  }
}

export function showToast(msg, type = "info", ms = 3200) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.className = `toast ${type === "ok" ? "toast-ok" : type === "err" ? "toast-err" : type === "warn" ? "toast-warn" : ""}`;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), ms);
}
