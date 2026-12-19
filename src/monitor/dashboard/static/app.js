// ------------------------------------------------------------------
// XSS-safe DOM helpers. NEVER use innerHTML with untrusted strings;
// always prefer textContent or build a cell with createElement/setText.
// ------------------------------------------------------------------

function setText(el, value) {
  el.textContent = value == null ? "" : String(value);
}

function cell(tr, value, opts = {}) {
  const td = document.createElement("td");
  if (opts.cls) td.className = opts.cls;
  setText(td, value);
  tr.appendChild(td);
  return td;
}

function fmtNumber(v, d = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "";
  return Number(v).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
}

function fmtPct(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "";
  return `${Number(v).toFixed(2)}%`;
}

function cls(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "";
  return Number(v) > 0 ? "up" : Number(v) < 0 ? "down" : "";
}

function fmtTimestamp(s) {
  if (!s) return "";
  const d = new Date(s);
  if (Number.isNaN(d.getTime())) return s;
  return d.toLocaleString();
}

// ------------------------------------------------------------------
// Auth token (header-only; never URL parameters).
// ------------------------------------------------------------------

let API_TOKEN = sessionStorage.getItem("monitor-token") || "";

function authHeaders(extra = {}) {
  const h = { ...extra };
  if (API_TOKEN) h["Authorization"] = `Bearer ${API_TOKEN}`;
  return h;
}

async function apiGet(url) {
  const r = await fetch(url, { headers: authHeaders() });
  return parseOrThrow(r);
}

async function apiSend(url, method, body) {
  const r = await fetch(url, {
    method,
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: body == null ? null : JSON.stringify(body),
  });
  return parseOrThrow(r);
}

async function parseOrThrow(r) {
  if (r.status === 401) {
    setText(document.getElementById("auth-status"), "Auth required.");
    throw new Error("401 Unauthorized");
  }
  const txt = await r.text();
  let payload = null;
  if (txt) {
    try { payload = JSON.parse(txt); } catch { throw new Error(`${r.status}: ${txt}`); }
  }
  if (!r.ok) throw new Error(payload && payload.detail ? payload.detail : `${r.status}`);
  return payload || {};
}

// ------------------------------------------------------------------
// Tabs
// ------------------------------------------------------------------

function activate(tab) {
  document.querySelectorAll(".tabs button").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === tab)
  );
  document.querySelectorAll(".panel").forEach((s) =>
    s.classList.toggle("active", s.id === `tab-${tab}`)
  );
}

document.getElementById("tabs").addEventListener("click", (e) => {
  if (e.target.tagName === "BUTTON") activate(e.target.dataset.tab);
});

document.getElementById("auth-save").addEventListener("click", () => {
  const v = document.getElementById("api-token").value.trim();
  API_TOKEN = v;
  if (v) sessionStorage.setItem("monitor-token", v);
  else sessionStorage.removeItem("monitor-token");
  setText(document.getElementById("auth-status"), v ? "Token saved for this session." : "Token cleared.");
  refreshAll();
});

// ------------------------------------------------------------------
// Watchlist
// ------------------------------------------------------------------

async function refreshWatchlist() {
  const data = await apiGet("/api/watchlist");
  const tbody = document.querySelector("#watchlist-table tbody");
  tbody.replaceChildren();
  for (const it of data) {
    const tr = document.createElement("tr");
    cell(tr, it.symbol);
    cell(tr, it.asset_kind);
    cell(tr, it.display_name);
    cell(tr, it.note);
    cell(tr, it.quote_currency);
    cell(tr, it.preferred_provider || "");
    cell(tr, it.active ? "yes" : "no");
    const td = document.createElement("td");
    const btn = document.createElement("button");
    btn.className = "btn btn-danger";
    btn.type = "button";
    setText(btn, it.active ? "remove" : "deleted");
    btn.addEventListener("click", async () => {
      await apiSend(`/api/watchlist/${encodeURIComponent(it.symbol)}`, "DELETE");
      refreshWatchlist();
    });
    td.appendChild(btn);
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
}

document.getElementById("add-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  if (!body.asset_kind) delete body.asset_kind;
  try {
    await apiSend("/api/watchlist", "POST", body);
    e.target.reset();
    refreshWatchlist();
  } catch (err) {
    alert(err.message);
  }
});

// ------------------------------------------------------------------
// Quotes
// ------------------------------------------------------------------

async function refreshQuotes() {
  const meta = document.getElementById("quotes-meta");
  setText(meta, "loading...");
  try {
    const data = await apiGet("/api/quotes");
    const tbody = document.querySelector("#quotes-table tbody");
    tbody.replaceChildren();
    let live = 0, delayed = 0, stale = 0, unavailable = 0;
    for (const q of data.quotes) {
      const tr = document.createElement("tr");
      cell(tr, q.symbol);
      cell(tr, q.price == null ? "" : `${fmtNumber(q.price)} ${q.quote_currency}`);
      const chgTd = cell(tr, fmtPct(q.change_percent), { cls: cls(q.change_percent) });
      chgTd.classList.add(cls(q.change_percent));
      cell(tr, fmtNumber(q.day_high));
      cell(tr, fmtNumber(q.day_low));
      cell(tr, q.volume ? Number(q.volume).toLocaleString() : "");
      cell(tr, q.source || "");
      const kindTd = cell(tr, q.data_kind);
      if (q.data_kind === "unavailable") kindTd.classList.add("bad");
      else if (!q.is_fresh) kindTd.classList.add("warn");
      const freshTd = cell(tr, q.is_fresh ? "fresh" : "stale");
      freshTd.classList.add(q.is_fresh ? "up" : "warn");
      cell(tr, fmtTimestamp(q.timestamp));
      tbody.appendChild(tr);
      if (q.data_kind === "live") live++;
      else if (q.data_kind === "delayed") delayed++;
      else if (q.data_kind === "unavailable") unavailable++;
      else if (!q.is_fresh) stale++;
    }
    const notes = [];
    if (data.stale_symbols?.length) notes.push(`stale: ${data.stale_symbols.join(", ")}`);
    if (data.unavailable_symbols?.length) notes.push(`unavailable: ${data.unavailable_symbols.join(", ")}`);
    setText(
      meta,
      `${data.quotes.length} symbols · ${live} live · ${delayed} delayed · ${stale} stale · ${unavailable} unavailable${notes.length ? " — " + notes.join(" | ") : ""} (served from ${data.fetched_via})`
    );
  } catch (err) {
    setText(meta, "failed to load: " + err.message);
  }
}

// ------------------------------------------------------------------
// Alerts
// ------------------------------------------------------------------

async function refreshAlerts() {
  const [rules, events] = await Promise.all([
    apiGet("/api/alerts"),
    apiGet("/api/alerts/events?limit=20"),
  ]);
  const tbody = document.querySelector("#alerts-table tbody");
  tbody.replaceChildren();
  for (const r of rules) {
    const tr = document.createElement("tr");
    cell(tr, r.symbol);
    cell(tr, r.name);
    cell(tr, r.kind);
    cell(tr, fmtNumber(r.threshold, 4));
    cell(tr, r.direction);
    cell(tr, r.mode);
    const enabledTd = cell(tr, r.enabled ? "yes" : "no");
    enabledTd.classList.add(r.enabled ? "up" : "warn");
    const armedTd = cell(tr, r.armed ? "armed" : "disarmed");
    armedTd.classList.add(r.armed ? "up" : "warn");
    cell(tr, r.last_fired_at ? fmtTimestamp(r.last_fired_at) : "never");
    const td = document.createElement("td");
    const toggle = document.createElement("button");
    toggle.className = "btn";
    toggle.type = "button";
    setText(toggle, r.enabled ? "disable" : "enable");
    toggle.addEventListener("click", async () => {
      await apiSend(`/api/alerts/${r.id}/enabled`, "POST", { enabled: !r.enabled });
      refreshAlerts();
    });
    const del = document.createElement("button");
    del.className = "btn btn-danger";
    del.type = "button";
    setText(del, "delete");
    del.style.marginLeft = "0.4rem";
    del.addEventListener("click", async () => {
      if (!confirm(`Delete alert ${r.name}?`)) return;
      await apiSend(`/api/alerts/${r.id}`, "DELETE");
      refreshAlerts();
    });
    td.appendChild(toggle);
    td.appendChild(del);
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
  const etbody = document.querySelector("#alert-events-table tbody");
  etbody.replaceChildren();
  for (const ev of events) {
    const tr = document.createElement("tr");
    cell(tr, fmtTimestamp(ev.fired_at));
    cell(tr, ev.symbol);
    cell(tr, fmtNumber(ev.price));
    cell(tr, ev.source);
    cell(tr, ev.data_kind);
    cell(tr, ev.message);
    etbody.appendChild(tr);
  }
}

document.getElementById("alert-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  body.threshold = Number(body.threshold);
  if (body.period_seconds) body.period_seconds = Number(body.period_seconds);
  else delete body.period_seconds;
  body.notify_on_create = fd.get("notify_on_create") === "on";
  try {
    await apiSend("/api/alerts", "POST", body);
    e.target.reset();
    refreshAlerts();
  } catch (err) {
    alert(err.message);
  }
});

// ------------------------------------------------------------------
// Portfolio (currency-aware)
// ------------------------------------------------------------------

async function refreshPortfolio() {
  const data = await apiGet("/api/portfolio");
  const wrap = document.getElementById("portfolio-totals");
  wrap.replaceChildren();
  for (const [currency, group] of Object.entries(data.by_currency)) {
    const h = document.createElement("h3");
    setText(h, `Positions in ${currency}`);
    wrap.appendChild(h);
    const table = document.createElement("table");
    const thead = document.createElement("thead");
    const trh = document.createElement("tr");
    ["Symbol", "Qty", "Avg cost", "Last", "Market value", "P&L", "%", "Source", "Fresh"].forEach((label) => {
      const th = document.createElement("th");
      setText(th, label);
      trh.appendChild(th);
    });
    thead.appendChild(trh);
    table.appendChild(thead);
    const tbody = document.createElement("tbody");
    for (const p of group.positions) {
      const tr = document.createElement("tr");
      cell(tr, p.symbol);
      cell(tr, fmtNumber(p.quantity, 4));
      cell(tr, fmtNumber(p.avg_cost));
      cell(tr, p.price == null ? "n/a" : fmtNumber(p.price));
      cell(tr, p.market_value == null ? "n/a" : fmtNumber(p.market_value));
      const pnlTd = cell(tr, p.unrealized_pnl == null ? "n/a" : fmtNumber(p.unrealized_pnl), { cls: cls(p.unrealized_pnl) });
      pnlTd.classList.add(cls(p.unrealized_pnl));
      cell(tr, fmtPct(p.unrealized_pnl_pct), { cls: cls(p.unrealized_pnl_pct) });
      cell(tr, p.source || "");
      const freshTd = cell(tr, p.is_fresh ? "fresh" : (p.data_kind === "unavailable" ? "unavailable" : "stale"));
      freshTd.classList.add(p.is_fresh ? "up" : (p.data_kind === "unavailable" ? "bad" : "warn"));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
    const totals = group.totals;
    const t = document.createElement("div");
    t.className = "muted";
    setText(
      t,
      `${currency} totals · positions=${totals.positions} · unavailable=${totals.unavailable} · cost=${fmtNumber(totals.total_cost)} · value=${fmtNumber(totals.total_market_value)} · P&L=${fmtNumber(totals.unrealized_pnl)} (${fmtPct(totals.unrealized_pnl_pct)})`
    );
    wrap.appendChild(t);
  }
}

document.getElementById("position-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  body.quantity = Number(body.quantity);
  body.cost_basis = Number(body.cost_basis);
  try {
    await apiSend("/api/portfolio", "POST", body);
    e.target.reset();
    refreshPortfolio();
  } catch (err) {
    alert(err.message);
  }
});

// ------------------------------------------------------------------
// History / inline SVG chart (no external library required)
// ------------------------------------------------------------------

let historyChart = null;

function renderSvgChart(container, bars, symbol, source) {
  container.replaceChildren();
  if (!bars || bars.length === 0) {
    const p = document.createElement("p");
    p.className = "muted";
    setText(p, "No history returned.");
    container.appendChild(p);
    return;
  }
  const width = Math.max(640, container.clientWidth || 800);
  const height = 320;
  const pad = { left: 50, right: 12, top: 18, bottom: 28 };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;

  const closes = bars.map((b) => Number(b.close));
  const minC = Math.min(...closes);
  const maxC = Math.max(...closes);
  const range = maxC - minC || 1;

  const svgNs = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.style.background = "var(--panel)";
  svg.style.borderRadius = "8px";
  svg.style.border = "1px solid var(--border)";

  // Axes (gridlines + labels)
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (innerH / 4) * i;
    const line = document.createElementNS(svgNs, "line");
    line.setAttribute("x1", String(pad.left));
    line.setAttribute("x2", String(width - pad.right));
    line.setAttribute("y1", String(y));
    line.setAttribute("y2", String(y));
    line.setAttribute("stroke", "#232735");
    line.setAttribute("stroke-width", "1");
    svg.appendChild(line);
    const value = maxC - (range / 4) * i;
    const txt = document.createElementNS(svgNs, "text");
    txt.setAttribute("x", String(pad.left - 6));
    txt.setAttribute("y", String(y + 4));
    txt.setAttribute("text-anchor", "end");
    txt.setAttribute("fill", "#8a93a6");
    txt.setAttribute("font-size", "11");
    setText(txt, value.toFixed(2));
    svg.appendChild(txt);
  }

  // Line + area
  const step = innerW / Math.max(1, bars.length - 1);
  let dLine = "";
  let dArea = "";
  bars.forEach((bar, i) => {
    const x = pad.left + step * i;
    const y = pad.top + innerH - ((Number(bar.close) - minC) / range) * innerH;
    dLine += (i === 0 ? "M" : "L") + x.toFixed(2) + "," + y.toFixed(2) + " ";
    dArea += (i === 0 ? "M" : "L") + x.toFixed(2) + "," + y.toFixed(2) + " ";
  });
  dArea += `L${(pad.left + innerW).toFixed(2)},${(pad.top + innerH).toFixed(2)} L${pad.left.toFixed(2)},${(pad.top + innerH).toFixed(2)} Z`;

  const area = document.createElementNS(svgNs, "path");
  area.setAttribute("d", dArea);
  area.setAttribute("fill", "rgba(78,161,255,0.18)");
  svg.appendChild(area);

  const line = document.createElementNS(svgNs, "path");
  line.setAttribute("d", dLine.trim());
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", "#4ea1ff");
  line.setAttribute("stroke-width", "1.6");
  svg.appendChild(line);

  // Title
  const title = document.createElementNS(svgNs, "text");
  title.setAttribute("x", String(pad.left));
  title.setAttribute("y", "14");
  title.setAttribute("fill", "#e8eaf0");
  title.setAttribute("font-size", "12");
  setText(title, `${symbol} close — source: ${source}`);
  svg.appendChild(title);

  // X-axis labels (first / middle / last)
  const labels = [
    { idx: 0, anchor: "start" },
    { idx: Math.floor((bars.length - 1) / 2), anchor: "middle" },
    { idx: bars.length - 1, anchor: "end" },
  ];
  for (const l of labels) {
    const x = pad.left + step * l.idx;
    const txt = document.createElementNS(svgNs, "text");
    txt.setAttribute("x", String(x));
    txt.setAttribute("y", String(height - 8));
    txt.setAttribute("text-anchor", l.anchor);
    txt.setAttribute("fill", "#8a93a6");
    txt.setAttribute("font-size", "11");
    const ts = bars[l.idx].timestamp.split("T")[0];
    setText(txt, ts);
    svg.appendChild(txt);
  }
  container.appendChild(svg);
}

async function loadHistory(symbol, range, interval) {
  const data = await apiGet(`/api/history/${encodeURIComponent(symbol)}?range=${range}&interval=${interval}`);
  const wrap = document.getElementById("history-wrap");
  renderSvgChart(wrap, data.bars, data.symbol, data.source);
  document.getElementById("history-stats").textContent = JSON.stringify(data.stats, null, 2);
}

document.getElementById("history-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    await loadHistory(fd.get("symbol"), fd.get("range"), fd.get("interval"));
  } catch (err) {
    alert(err.message);
  }
});

// ------------------------------------------------------------------
// Worker status
// ------------------------------------------------------------------

async function refreshStatus() {
  const data = await apiGet("/api/status");
  document.getElementById("status-json").textContent = JSON.stringify(data, null, 2);
}

// ------------------------------------------------------------------
// Notification outbox
// ------------------------------------------------------------------

async function refreshOutbox() {
  const data = await apiGet("/api/notifications?limit=30");
  const tbody = document.querySelector("#outbox-table tbody");
  tbody.replaceChildren();
  for (const n of data) {
    const tr = document.createElement("tr");
    cell(tr, fmtTimestamp(n.created_at));
    cell(tr, n.symbol);
    cell(tr, n.title);
    const statusTd = cell(tr, n.status);
    if (n.status === "delivered") statusTd.classList.add("up");
    else if (n.status === "failed") statusTd.classList.add("bad");
    else statusTd.classList.add("warn");
    cell(tr, n.attempts);
    cell(tr, fmtTimestamp(n.next_attempt_at));
    cell(tr, n.last_error || "");
    tbody.appendChild(tr);
  }
}

document.getElementById("notify-test").addEventListener("click", async () => {
  const out = document.getElementById("notify-test-result");
  setText(out, "sending test...");
  try {
    const data = await apiSend("/api/notify-test", "POST", {});
    setText(out, JSON.stringify(data, null, 2));
    refreshOutbox();
  } catch (err) {
    setText(out, "error: " + err.message);
  }
});

// ------------------------------------------------------------------
// Periodic refresh
// ------------------------------------------------------------------

async function refreshAll() {
  await Promise.allSettled([
    refreshWatchlist(),
    refreshQuotes(),
    refreshAlerts(),
    refreshPortfolio(),
    refreshStatus(),
    refreshOutbox(),
    refreshOpportunities(),
    refreshReports(),
  ]);
}

refreshAll();
setInterval(refreshAll, 15000);

// ------------------------------------------------------------------
// Phase 3 - opportunities / fundamentals / technical / crypto / news
// ------------------------------------------------------------------

async function refreshOpportunities() {
  const assetKind = (document.querySelector('#op-filter select[name=asset_kind]') || {}).value || 'stock';
  const minScore = parseFloat((document.querySelector('#op-filter input[name=min_score]') || {}).value || '0') || 0;
  const minComp = parseFloat((document.querySelector('#op-filter input[name=min_completeness]') || {}).value || '0') || 0;
  const params = new URLSearchParams({ asset_kind: assetKind, min_score: String(minScore), min_completeness: String(minComp), limit: '25' });
  const data = await apiGet('/api/research/opportunities?' + params.toString());
  const tbody = document.querySelector('#op-table tbody');
  tbody.replaceChildren();
  for (const s of data || []) {
    const tr = document.createElement('tr');
    cell(tr, s.asset_kind || '');
    cell(tr, s.symbol);
    const overallTd = cell(tr, (s.overall_score ?? s.model_score)?.toFixed?.(1) ?? 'n/a');
    if (s.is_actionable) overallTd.classList.add('up'); else overallTd.classList.add('warn');
    cell(tr, s.valuation_score?.toFixed?.(0) ?? '-');
    cell(tr, s.quality_score?.toFixed?.(0) ?? '-');
    cell(tr, s.growth_score?.toFixed?.(0) ?? '-');
    cell(tr, s.momentum_score?.toFixed?.(0) ?? '-');
    cell(tr, s.risk_score?.toFixed?.(0) ?? '-');
    const compTd = cell(tr, ((s.data_completeness || 0) * 100).toFixed(0) + '%');
    if (s.data_completeness < 0.6) compTd.classList.add('warn');
    cell(tr, s.is_actionable ? 'yes' : 'no');
    const notes = [
      ...(s.positives || []),
      ...(s.negatives || []),
    ].slice(0, 3);
    cell(tr, notes.join('; '));
    const actionsTd = document.createElement('td');
    actionsTd.appendChild(makeWatchlistButton(s.symbol, s.asset_kind));
    actionsTd.appendChild(makeAlertButton(s.symbol, s.asset_kind));
    tr.appendChild(actionsTd);
    tbody.appendChild(tr);
  }
  await refreshInsufficientData(assetKind);
  await refreshUniverse();
}

async function refreshInsufficientData(assetKind) {
  const tbody = document.querySelector('#op-insufficient-table tbody');
  if (!tbody) return;
  tbody.replaceChildren();
  try {
    const data = await apiGet(`/api/research/insufficient?asset_kind=${assetKind}&limit=20`);
    if (!data || !data.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 4;
      setText(td, 'No skipped symbols recorded.');
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    for (const row of data) {
      const tr = document.createElement('tr');
      cell(tr, row.asset_kind);
      cell(tr, row.symbol);
      cell(tr, row.reason);
      const actionsTd = document.createElement('td');
      actionsTd.appendChild(makeWatchlistButton(row.symbol, row.asset_kind));
      actionsTd.appendChild(makeAlertButton(row.symbol, row.asset_kind));
      tr.appendChild(actionsTd);
      tbody.appendChild(tr);
    }
  } catch (err) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 4;
    setText(td, 'error: ' + err.message);
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
}

async function refreshUniverse() {
  const target = document.getElementById('op-universe');
  if (!target) return;
  try {
    const data = await apiGet('/api/research/universe');
    const lines = [];
    lines.push('config_path: ' + (data.config_path || '(defaults)'));
    for (const kind of ['stock', 'etf', 'crypto']) {
      const u = (data.universes || {})[kind] || [];
      lines.push(`${kind} (${u.length}): ${u.slice(0, 12).join(', ')}${u.length > 12 ? ', ...' : ''}`);
    }
    lines.push('schedule: ' + JSON.stringify(data.schedule || {}));
    setText(target, lines.join('\n'));
  } catch (err) {
    setText(target, 'error: ' + err.message);
  }
}

function makeWatchlistButton(symbol, assetKind) {
  const btn = document.createElement('button');
  btn.type = 'button';
  setText(btn, '+ Watchlist');
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      await apiSend('/api/watchlist', 'POST', {
        symbol: symbol,
        asset_kind: assetKind,
      });
      setText(btn, 'added');
    } catch (err) {
      setText(btn, 'err');
      btn.title = err.message;
    } finally {
      btn.disabled = false;
    }
  });
  return btn;
}

function makeAlertButton(symbol, assetKind) {
  const btn = document.createElement('button');
  btn.type = 'button';
  setText(btn, '+ Alert');
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      await apiSend('/api/alerts', 'POST', {
        symbol: symbol,
        name: `${symbol} price > 5% change`,
        kind: 'percent_change',
        threshold: 5.0,
        direction: 'up',
        mode: 'recurring',
        period_seconds: 86400,
        notify_on_create: false,
      });
      setText(btn, 'added');
    } catch (err) {
      setText(btn, 'err');
      btn.title = err.message;
    } finally {
      btn.disabled = false;
    }
  });
  return btn;
}

document.getElementById('op-filter').addEventListener('submit', (e) => { e.preventDefault(); refreshOpportunities(); });

document.getElementById('op-scan').addEventListener('click', async () => {
  const out = document.getElementById('op-scan-result');
  setText(out, 'scanning...');
  try {
    const data = await apiSend('/api/research/scan', 'POST', {});
    const lines = [];
    for (const kind of Object.keys(data)) {
      lines.push(`${kind}: scanned=${data[kind].scanned} skipped=${data[kind].skipped} snapshots=${data[kind].snapshots.length}`);
    }
    setText(out, lines.join('\n'));
    refreshOpportunities();
  } catch (err) {
    setText(out, 'error: ' + err.message);
  }
});

document.getElementById('fundamentals-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const symbol = e.target.symbol.value.trim();
  if (!symbol) return;
  const out = document.getElementById('fundamentals-content');
  setText(out, 'loading...');
  try {
    const data = await apiGet('/api/research/fundamentals/' + encodeURIComponent(symbol));
    const rows = [];
    rows.push(`Symbol: ${data.symbol}`);
    rows.push('');
    rows.push('-- SEC EDGAR fundamentals --');
    const fkeys = Object.keys(data.fundamentals || {});
    if (!fkeys.length) rows.push('(no fundamentals available)');
    for (const k of fkeys) {
      const f = data.fundamentals[k];
      rows.push(`  ${k}: value=${f.value === null ? 'n/a' : f.value} ${f.scale || f.unit || ''} (period ${f.period_end || 'n/a'})`);
    }
    rows.push('');
    rows.push('-- Yahoo Finance ratios --');
    for (const [k, v] of Object.entries(data.yahoo_ratios || {})) {
      if (v === null || v === undefined || k === 'symbol' || k === 'source_url' || k === 'quote_timestamp') continue;
      rows.push(`  ${k}: ${v}`);
    }
    setText(out, rows.join('\n'));
  } catch (err) {
    setText(out, 'error: ' + err.message);
  }
});

async function renderIndicators(symbol, range, targetEl) {
  setText(targetEl, 'loading...');
  try {
    const data = await apiGet(`/api/history/${encodeURIComponent(symbol)}?range=${range}&interval=1d`);
    const stats = data.stats || {};
    const keys = ['sma_20', 'sma_50', 'sma_200', 'rsi_14', 'macd', 'volatility_30d', 'max_drawdown', 'fifty_two_week_high', 'fifty_two_week_low', 'distance_from_52w_high', 'return_1d', 'return_1w', 'return_1m', 'return_3m', 'return_1y', 'volume_trend_30d', 'support_estimate', 'resistance_estimate'];
    const lines = [];
    for (const k of keys) {
      const v = stats[k];
      if (v === undefined || v === null) continue;
      lines.push(`  ${k}: ${typeof v === 'number' ? v.toFixed(2) : v}`);
    }
    setText(targetEl, lines.length ? lines.join('\n') : 'No indicators computed (insufficient history).');
  } catch (err) {
    setText(targetEl, 'error: ' + err.message);
  }
}

document.getElementById('technical-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  renderIndicators(fd.get('symbol'), fd.get('range'), document.getElementById('technical-content'));
});

document.getElementById('crypto-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  renderIndicators(fd.get('symbol'), fd.get('range'), document.getElementById('crypto-content'));
});

document.getElementById('news-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const symbols = e.target.symbols.value.trim();
  const url = '/api/research/news?limit=30' + (symbols ? '&symbols=' + encodeURIComponent(symbols) : '');
  const data = await apiGet(url);
  const tbody = document.querySelector('#news-table tbody');
  tbody.replaceChildren();
  for (const item of data.items || []) {
    const tr = document.createElement('tr');
    cell(tr, fmtTimestamp(item.published_at));
    cell(tr, item.source);
    cell(tr, item.title);
    cell(tr, item.symbols);
    const linkTd = document.createElement('td');
    if (item.url) {
      const a = document.createElement('a');
      a.href = item.url;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      setText(a, 'open');
      linkTd.appendChild(a);
    } else {
      setText(linkTd, '');
    }
    tr.appendChild(linkTd);
    tbody.appendChild(tr);
  }
});

async function refreshReports() {
  const data = await apiGet('/api/research/reports?limit=10');
  const tbody = document.querySelector('#reports-table tbody');
  tbody.replaceChildren();
  for (const r of data.reports || []) {
    const tr = document.createElement('tr');
    cell(tr, r.period);
    cell(tr, `${r.period_start.slice(0, 10)}..${r.period_end.slice(0, 10)}`);
    cell(tr, r.scoring_model_version);
    cell(tr, r.delivered ? 'yes' : 'no');
    cell(tr, fmtTimestamp(r.created_at));
    tbody.appendChild(tr);
  }
  const body = document.getElementById('reports-body');
  if (data.reports && data.reports.length) {
    body.textContent = data.reports[0].body_markdown || '';
  } else {
    body.textContent = '';
  }
}
