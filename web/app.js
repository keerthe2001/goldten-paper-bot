// Dashboard logic: ask the API for JSON every few seconds and draw it.
const $ = (id) => document.getElementById(id);
const inr = (v, d = 0) => (v === null || v === undefined || Number.isNaN(v)) ? "—"
  : (v < 0 ? "−₹" : "₹") + Math.abs(Number(v)).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
const px = (v) => (v === null || v === undefined) ? "—" : Number(v).toLocaleString("en-IN", { maximumFractionDigits: 0 });
const signed = (el, v) => { el.textContent = inr(v); el.className = "num " + (v > 0 ? "up" : v < 0 ? "down" : ""); };
const SIDE = { "1": "BUY", "-1": "SELL", "0": "" };
// which strategy the detail cards show (Gold Ten by default; remembered per browser)
let sel = "GOLDTEN";
try { sel = localStorage.getItem("strategy") || "GOLDTEN"; } catch (e) { /* storage blocked */ }
let sheetUrls = {}, strategyLabels = {};
const todayPnl = (snap) => (snap ? snap.unrealized : null);   // P/L of the open position

function select(id) {
  if (id === sel) return;
  sel = id;
  try { localStorage.setItem("strategy", id); } catch (e) { /* ignore */ }
  $("trades").replaceChildren(Object.assign(document.createElement("tr"), { innerHTML: '<td colspan="7" class="empty">Loading…</td>' }));
  refreshStatus(); refreshTrades(); refreshCurve(); showSheet();
}

const MENTOR_MARK = { match: " · mentor ✓", mismatch: " · mentor ✗", "no message": " · mentor ?" };

function statusOf(snap) {
  if (!snap) return "—";
  const m = MENTOR_MARK[(snap.mentor || {}).status] || "";
  const p = snap.position;
  if (p) return `${SIDE[p.side]} ${p.lots} lot${p.lots > 1 ? "s" : ""}${m}`;
  const g = snap.gap_entry || {};
  if (g["1"] === "wait" || g["-1"] === "wait") return "Gap: waiting" + m;
  return (snap.entry_block ? "Paused" : "Flat") + m;
}

function drawSummary(s) {
  const rows = (s.strategies || []).map((x) => {
    const snap = (s.snapshots || {})[x.id] || {};
    const w = snap.wallet || {};
    const total = w.realized == null ? null : w.realized - (w.charges || 0) + (snap.unrealized || 0);
    const tr = document.createElement("tr");
    tr.className = x.id === sel ? "sel" : "";
    tr.onclick = () => select(x.id);
    const cells = [x.label, statusOf(snap), px((snap.last_price || {})[snap.active]),
      inr(todayPnl(snap)), inr(total), inr(w.equity)];
    cells.forEach((c, i) => {
      const td = document.createElement("td");
      td.textContent = c;
      if (i >= 2) td.className = "r num";
      if ((i === 3 || i === 4) && c !== "—") {
        const v = i === 3 ? todayPnl(snap) : total;
        td.className += v > 0 ? " up" : v < 0 ? " down" : "";
      }
      tr.appendChild(td);
    });
    return tr;
  });
  if (rows.length) $("summary").replaceChildren(...rows);
}

async function getJSON(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(path + " " + r.status);
  return r.json();
}

async function refreshStatus() {
  try {
    const s = await getJSON("api/status");
    const pill = $("alive"), hb = s.heartbeat || {};
    if (!s.alive) { pill.textContent = "Bot stopped"; pill.className = "pill bad"; }
    else if (hb.session === "login_failed") { pill.textContent = "Login failed: check .env"; pill.className = "pill bad"; }
    else if (hb.session === "open") { pill.textContent = "Monitoring"; pill.className = "pill ok"; }
    else if (hb.session === "preparing") { pill.textContent = "Starting up…"; pill.className = "pill idle"; }
    else if (hb.session === "error") { pill.textContent = "Error: see log"; pill.className = "pill bad"; }
    else { pill.textContent = hb.session === "holiday" ? "Market holiday / closed today" : "Market closed"; pill.className = "pill idle"; }
    $("beat").textContent = s.heartbeat_age_s == null ? (s.reason || "") :
      `heartbeat ${s.heartbeat_age_s}s ago · ${hb.mode || ""}`;

    (s.strategies || []).forEach((x) => { strategyLabels[x.id] = x.label; });
    if (s.strategies && !s.strategies.some((x) => x.id === sel)) sel = s.strategies[0].id;
    drawSummary(s);
    const snap = (s.snapshots || {})[sel] || (sel === "GOLDTEN" ? s.snapshot : null) || {};
    const lv = snap.levels;
    $("contract").textContent = `${strategyLabels[sel] || sel} · ${snap.active || "—"}`;
    const last = snap.last_price || {};
    $("ltp").textContent = px(last[snap.active]);
    $("feed").textContent = hb.market_time ? `${hb.feed} feed · market time ${hb.market_time.replace("T", " ")}` : "—";

    if (lv) {
      // show the trigger that is actually live today: the gap level replaces the normal one
      const g = snap.gap_entry || {};
      const show = (side, normal, target, pct, boxE, boxT) => {
        const v = g[side];
        if (v === "wait") { $(boxE).textContent = "Waiting for 15-min candle"; $(boxT).textContent = "—"; }
        else if (typeof v === "number") {
          $(boxE).textContent = `${px(v)} (gap rule)`;
          $(boxT).textContent = px(side === "1" ? v * (1 + pct) : v * (1 - pct));
        } else { $(boxE).textContent = px(normal); $(boxT).textContent = px(target); }
      };
      const gp = snap.gap_target_pct || 0.0125;
      show("1", lv.buy_entry, lv.buy_target, gp, "buy", "buyT");
      show("-1", lv.sell_entry, lv.sell_target, gp, "sell", "sellT");
      $("d4").textContent = `${px(lv.hh4)} / ${px(lv.ll4)}`; $("d2").textContent = `${px(lv.hh2)} / ${px(lv.ll2)}`;
    } else {
      ["buy", "buyT", "sell", "sellT", "d4", "d2"].forEach((id) => { $(id).textContent = "—"; });
    }
    const flags = [];
    for (const [side, v] of Object.entries(snap.gap_entry || {})) {
      if (v === "wait") flags.push(`Gap ${side === "1" ? "up" : "down"}: waiting for 15-min candle`);
      else if (v) flags.push(`Gap ${side === "1" ? "buy" : "sell"} entry ${px(v)}`);
    }
    if (snap.gap_stop === "wait") flags.push("Opened beyond stop: waiting for 15-min candle");
    if (snap.roll_pending) flags.push("Rollover due today");
    const mt = snap.mentor || {};
    if (mt.status === "match") flags.push(`Mentor check ✓ (${mt.kind} message ${mt.message})`);
    if (mt.status === "no message") flags.push("Mentor check: no message today");
    if (mt.status === "mismatch") (mt.diffs || []).forEach((d) => flags.push(`Mentor ✗ ${d}`));
    if (snap.entry_block) flags.push("New entries paused: levels differ from the mentor's");
    $("flags").replaceChildren(...flags.map((t) => Object.assign(document.createElement("span"), { className: "flag", textContent: t })));

    const p = snap.position;
    if (p) {
      $("pos").className = "";
      $("pos").innerHTML = `<div class="posline"><span class="side ${p.side === 1 ? "up" : "down"}"></span><span class="num" id="pu"></span></div>
        <dl class="grid2"><div><dt>Entry</dt><dd class="num" id="pe"></dd></div><div><dt>Target</dt><dd class="num" id="pt"></dd></div>
        <div><dt>Stop-loss</dt><dd class="num" id="ps"></dd></div><div><dt>Contract</dt><dd class="num small" id="pc"></dd></div></dl>`;
      $("pos").querySelector(".side").textContent = `${SIDE[p.side]} ${p.lots} lot${p.lots > 1 ? "s" : ""}${p.gap_trade ? " · gap rule" : ""}`;
      signed($("pu"), snap.unrealized);
      $("pe").textContent = px(p.entry); $("pt").textContent = p.lots === 2 ? px(p.target) : "Booked";
      $("ps").textContent = px(p.sl); $("pc").textContent = p.contract;
    } else {
      $("pos").className = "empty"; $("pos").textContent = "Flat: waiting for a breakout.";
    }

    const w = snap.wallet || {};
    $("equity").textContent = inr(w.equity); $("avail").textContent = inr(w.available);
    $("blocked").textContent = inr(w.blocked); signed($("realized"), w.realized);
    signed($("unreal"), snap.unrealized); $("charges").textContent = inr(w.charges, 2);
  } catch (e) {
    $("alive").textContent = "Dashboard offline"; $("alive").className = "pill bad";
    $("beat").textContent = "Cannot reach the API";
  }
}

async function refreshTrades() {
  try {
    const want = sel;
    const rows = await getJSON(`api/events?trades_only=true&limit=100&strategy=${encodeURIComponent(want)}`);
    const tb = $("trades");
    if (want !== sel) return;
    if (!rows.length) {
      tb.replaceChildren(Object.assign(document.createElement("tr"), { innerHTML: '<td colspan="7" class="empty">No trades yet.</td>' }));
      return;
    }
    tb.replaceChildren(...rows.map((r) => {
      const tr = document.createElement("tr");
      const cells = [r.ts.replace("T", " ").slice(5, 16), r.kind, SIDE[r.side], r.lots, px(r.price),
        r.pnl ? inr(r.pnl) : "", r.note];
      cells.forEach((c, i) => {
        const td = document.createElement("td");
        td.textContent = c ?? "";
        if (i === 4 || i === 5) td.className = "r num" + (i === 5 && r.pnl ? (r.pnl > 0 ? " up" : " down") : "");
        if (i === 6) td.className = "note";
        tr.appendChild(td);
      });
      return tr;
    }));
  } catch (e) { /* status card already shows the problem */ }
}

async function refreshCurve() {
  try {
    const pts = await getJSON(`api/equity?strategy=${encodeURIComponent(sel)}`);
    const c = $("curve"), ctx = c.getContext("2d");
    const dpr = window.devicePixelRatio || 1, W = c.clientWidth, H = 90;
    c.width = W * dpr; c.height = H * dpr; ctx.scale(dpr, dpr); ctx.clearRect(0, 0, W, H);
    if (pts.length < 2) return;
    const ys = pts.map((p) => p.equity), lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
    const css = getComputedStyle(document.documentElement);
    ctx.strokeStyle = css.getPropertyValue("--gold"); ctx.lineWidth = 1.6; ctx.beginPath();
    pts.forEach((p, i) => {
      const x = (i / (pts.length - 1)) * (W - 4) + 2, y = H - 6 - ((p.equity - lo) / span) * (H - 12);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.stroke();
  } catch (e) { /* ignore */ }
}

function startLogs() {
  const box = $("log");
  const add = (line) => {
    box.textContent += line + "\n";
    if (box.textContent.length > 60000) box.textContent = box.textContent.slice(-40000);
    if ($("follow").checked) box.scrollTop = box.scrollHeight;
  };
  getJSON("api/logs?lines=150").then((d) => d.lines.forEach((l) => add(l.trimEnd()))).catch(() => {});
  const es = new EventSource("api/logs/stream");
  es.onmessage = (ev) => add(ev.data);
  es.onerror = () => { /* the browser reconnects automatically */ };
}

function showSheet() {
  const u = sheetUrls[sel];
  if (!u) return;
  if ($("sheet").src !== u) $("sheet").src = u;
  $("sheetLink").href = u.replace("?rm=minimal", "");
  $("sheetTitle").textContent = `${strategyLabels[sel] || sel} sheet`;
  $("sheetCard").hidden = false;
}

async function loadSheet() {
  try {
    const c = await getJSON("api/config");
    sheetUrls = c.sheet_urls || (c.sheet_url ? { GOLDTEN: c.sheet_url } : {});
    showSheet();
  } catch (e) { /* no sheet configured */ }
}

refreshStatus().then(loadSheet); refreshTrades(); refreshCurve(); startLogs();
setInterval(refreshStatus, 3000);
setInterval(refreshTrades, 10000);
setInterval(refreshCurve, 60000);
