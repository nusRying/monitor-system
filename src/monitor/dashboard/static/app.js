const fmtNumber = (v, d = 2) => (v === null || v === undefined) ? "" :
  Number(v).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });

const fmtPct = (v) => (v === null || v === undefined) ? "" :
  `${Number(v).toFixed(2)}%`;

const cls = (v) => (v === null || v === undefined) ? "" :
  Number(v) > 0 ? "up" : Number(v) < 0 ? "down" : "";

async function jget(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url} -> ${r.status}`);
  return r.json();
}

async function jpost(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const text = await r.text();
  if (!r.ok) throw new Error(text || `${url} -> ${r.status}`);
  return text ? JSON.parse(text) : {};
}

async function jdel(url) {
  const r = await fetch(url, { method: "DELETE" });
  if (!r.ok) throw new Error(`${url} -> ${r.status}`);
  return r.json();
}

function activate(tab) {
  for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("active", b.dataset.tab === tab);
  for (const s of document.querySelectorAll(".panel")) s.classList.toggle("active", s.id === `tab-${tab}`);
}

document.getElementById("tabs").addEventListener("click", (e) => {
  if (e.target.tagName === "BUTTON") activate(e.target.dataset.tab);
});

async function refreshWatchlist() {
  const items = await jget("/api/watchlist");
  const tbody = document.querySelector("#watchlist-table tbody");
  tbody.innerHTML = "";
  for (const it of items) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${it.symbol}</td>
      <td>${it.asset_kind}</td>
      <td>${it.display_name ?? ""}</td>
      <td>${it.note ?? ""}</td>
      <td>${it.active ? `<button class="btn btn-danger" data-rm="${it.symbol}">remove</button>` : "inactive"}</td>`;
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll("[data-rm]").forEach(b =>
    b.addEventListener("click", async () => { await jdel(`/api/watchlist/${b.dataset.rm}`); refreshWatchlist(); })
  );
}

document.getElementById("add-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  if (!body.asset_kind) delete body.asset_kind;
  try { await jpost("/api/watchlist", body); e.target.reset(); refreshWatchlist(); }
  catch (err) { alert(err.message); }
});

async function refreshQuotes() {
  const meta = document.getElementById("quotes-meta");
  meta.textContent = "loading...";
  try {
    const data = await jget("/api/quotes");
    const tbody = document.querySelector("#quotes-table tbody");
    tbody.innerHTML = "";
    let count = 0;
    for (const q of data.quotes) {
      count++;
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${q.symbol}</td>
        <td>${fmtNumber(q.price)} ${q.currency}</td>
        <td class="${cls(q.change_percent)}">${fmtPct(q.change_percent)}</td>
        <td>${fmtNumber(q.day_high)}</td>
        <td>${fmtNumber(q.day_low)}</td>
        <td>${q.volume ? Number(q.volume).toLocaleString() : ""}</td>
        <td>${q.source}</td>
        <td>${q.data_kind}</td>
        <td>${q.timestamp ? new Date(q.timestamp).toLocaleString() : ""}</td>`;
      tbody.appendChild(tr);
    }
    const errs = (data.errors || []).map(e => `${e.symbol}: ${e.error}`).join("; ");
    meta.textContent = `${count} quotes${errs ? ` — errors: ${errs}` : ""}`;
  } catch (err) {
    meta.textContent = "failed to load: " + err.message;
  }
}

async function refreshAlerts() {
  const [rules, events] = await Promise.all([
    jget("/api/alerts"),
    jget("/api/alerts/events?limit=20"),
  ]);
  const tbody = document.querySelector("#alerts-table tbody");
  tbody.innerHTML = "";
  for (const r of rules) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${r.symbol}</td>
      <td>${r.name}</td>
      <td>${r.kind}</td>
      <td>${fmtNumber(r.threshold, 4)}</td>
      <td>${r.direction}</td>
      <td>${r.enabled ? "yes" : "no"}</td>
      <td>${r.last_fired_at ? new Date(r.last_fired_at).toLocaleString() : "never"}</td>`;
    tbody.appendChild(tr);
  }
  const etbody = document.querySelector("#alert-events-table tbody");
  etbody.innerHTML = "";
  for (const e of events) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${new Date(e.fired_at).toLocaleString()}</td>
      <td>${e.symbol}</td>
      <td>${fmtNumber(e.price)}</td>
      <td>${e.message}</td>
      <td>${e.notified ? "yes" : "no"}</td>`;
    etbody.appendChild(tr);
  }
}

document.getElementById("alert-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  body.threshold = Number(body.threshold);
  try { await jpost("/api/alerts", body); e.target.reset(); refreshAlerts(); }
  catch (err) { alert(err.message); }
});

async function refreshPortfolio() {
  const data = await jget("/api/portfolio");
  const tbody = document.querySelector("#portfolio-table tbody");
  tbody.innerHTML = "";
  for (const p of data.positions) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${p.symbol}</td>
      <td>${fmtNumber(p.quantity, 4)}</td>
      <td>${fmtNumber(p.avg_cost)} ${p.currency}</td>
      <td>${fmtNumber(p.price)}</td>
      <td>${fmtNumber(p.market_value)} ${p.currency}</td>
      <td class="${cls(p.unrealized_pnl)}">${fmtNumber(p.unrealized_pnl)}</td>
      <td class="${cls(p.unrealized_pnl_pct)}">${fmtPct(p.unrealized_pnl_pct)}</td>
      <td>${p.price_source}</td>`;
    tbody.appendChild(tr);
  }
  const totals = data.totals;
  document.getElementById("portfolio-totals").textContent =
    `Positions: ${totals.positions} · Cost: ${fmtNumber(totals.total_cost)} · Value: ${fmtNumber(totals.total_market_value)} · Unrealised P&L: ${fmtNumber(totals.unrealized_pnl)} (${fmtPct(totals.unrealized_pnl_pct)})`;
}

document.getElementById("position-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const body = Object.fromEntries(fd.entries());
  body.symbol = body.symbol.trim().toUpperCase();
  body.quantity = Number(body.quantity);
  body.cost_basis = Number(body.cost_basis);
  try { await jpost("/api/portfolio", body); e.target.reset(); refreshPortfolio(); }
  catch (err) { alert(err.message); }
});

async function refreshStatus() {
  const data = await jget("/api/status");
  document.getElementById("status-json").textContent = JSON.stringify(data, null, 2);
}

async function refreshAll() {
  await Promise.allSettled([refreshWatchlist(), refreshQuotes(), refreshAlerts(), refreshPortfolio(), refreshStatus()]);
}

refreshAll();
setInterval(refreshAll, 15000);
