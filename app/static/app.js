(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);

  function cell(tr, text, cls) {
    const td = document.createElement("td");
    td.textContent = text === null || text === undefined ? "" : String(text);
    if (cls) td.className = cls;
    tr.appendChild(td);
    return td;
  }

  function money(v) {
    if (v === null || v === undefined || v === "") return "";
    const n = Number(v);
    return (n >= 0 ? "" : "-") + "₹" + Math.abs(n).toLocaleString("en-IN", { maximumFractionDigits: 2 });
  }

  function pnlClass(v) {
    if (v === null || v === undefined || v === "") return "";
    return Number(v) >= 0 ? "pos" : "neg";
  }

  function closeButton(td, id) {
    const f = document.createElement("form");
    f.method = "post";
    f.action = "/admin/positions/" + id + "/close";
    f.className = "inline";
    const c = document.createElement("input");
    c.type = "hidden"; c.name = "csrf"; c.value = window.CSRF;
    const b = document.createElement("button");
    b.textContent = "Close";
    b.className = "danger small";
    b.onclick = () => confirm("Close position #" + id + " now?");
    f.appendChild(c); f.appendChild(b); td.appendChild(f);
  }

  function render(s) {
    $("chip-time").textContent = s.now;
    const m = s.market || {};
    $("chip-market").textContent = "Market data (" + m.feed + "): " + (m.connected ? "connected" : "DISCONNECTED") +
      (m.last_error ? " — " + m.last_error : "");
    $("chip-market").className = "chip " + (m.connected ? "ok" : "bad");
    const k = s.kite || {};
    $("chip-kite").textContent = !k.configured ? "Kite: not configured (demo)" :
      (k.logged_in ? "Kite: logged in today" + (k.user_id ? " (" + k.user_id + ")" : "") : "Kite: LOGIN NEEDED");
    $("chip-kite").className = "chip " + (!k.configured || k.logged_in ? "ok" : "bad");
    const block = s.summary.entry_block;
    $("chip-block").textContent = block ? "Entries blocked: " + block : "Entries allowed";
    $("chip-block").className = "chip " + (block ? "warn" : "ok");
    const sg = s.signals || {};
    if (!sg.enabled) {
      $("chip-signals").textContent = "Signal engine: off (needs Kite market data)";
      $("chip-signals").className = "chip";
    } else if (sg.last_error) {
      $("chip-signals").textContent = "Signal engine: " + sg.last_error;
      $("chip-signals").className = "chip warn";
    } else {
      $("chip-signals").textContent = "Signal engine: " + ((sg.strategies || []).join(", ") || "no strategy enabled") +
        (sg.last_candle ? " · last candle " + sg.last_candle : "") + (sg.last_signal ? " · signals " + sg.last_signal : "");
      $("chip-signals").className = "chip ok";
    }
    $("realized").textContent = money(s.summary.realized_today);
    $("realized").className = pnlClass(s.summary.realized_today);
    $("net-today").textContent = "after charges " + money(s.summary.charges_today) + ": " + money(s.summary.net_today);
    $("unrealized").textContent = money(s.summary.unrealized);
    $("unrealized").className = pnlClass(s.summary.unrealized);
    $("open").textContent = s.summary.open;
    $("kill").textContent = s.kill_switch ? "ON" : "OFF";

    const sb = $("strategies");
    sb.replaceChildren();
    $("stats-since").textContent = s.stats_since ? "(from " + s.stats_since + ")" : "(all time)";
    for (const r of s.strategies || []) {
      const tr = document.createElement("tr");
      cell(tr, r.indicator + (r.configured ? (r.enabled ? "" : " (disabled)") : " (removed)"));
      cell(tr, r.mode.toUpperCase(), r.mode === "live" ? "live" : "");
      cell(tr, r.sides); cell(tr, r.trades); cell(tr, r.win_rate);
      cell(tr, r.trades ? r.wins + " / " + r.losses : "");
      cell(tr, r.targets); cell(tr, r.stops); cell(tr, r.other_exits);
      cell(tr, money(r.total_pnl), pnlClass(r.total_pnl));
      cell(tr, r.trades ? money(r.charges) : "");
      cell(tr, money(r.net_pnl), pnlClass(r.net_pnl));
      cell(tr, money(r.avg_pnl), pnlClass(r.avg_pnl));
      cell(tr, money(r.best), pnlClass(r.best)); cell(tr, money(r.worst), pnlClass(r.worst));
      cell(tr, r.today_trades ? r.today_trades + " · " + money(r.today_net) : "", pnlClass(r.today_trades ? r.today_net : ""));
      cell(tr, r.open || "");
      sb.appendChild(tr);
    }

    const pb = $("positions");
    pb.replaceChildren();
    for (const p of s.positions) {
      const tr = document.createElement("tr");
      if (p.needs_attention) tr.className = "attention";
      cell(tr, p.id); cell(tr, p.mode.toUpperCase(), p.mode === "live" ? "live" : "");
      cell(tr, p.source); cell(tr, p.indicator); cell(tr, p.contract); cell(tr, p.expiry);
      cell(tr, p.strike); cell(tr, p.side); cell(tr, p.quantity);
      cell(tr, p.entry_price); cell(tr, p.ltp); cell(tr, money(p.next_target));
      cell(tr, p.stop + (p.stop_floor !== null && p.stop_floor !== undefined && p.stop ? " (floor " + money(p.stop_floor) + ")" : ""));
      cell(tr, money(p.unrealized_pnl), pnlClass(p.unrealized_pnl));
      cell(tr, money(p.realized_pnl), pnlClass(p.realized_pnl));
      cell(tr, p.entry_time); cell(tr, p.exit_time);
      cell(tr, p.status + (p.needs_attention ? " ⚠ " + p.needs_attention : ""), "st-" + p.status);
      cell(tr, p.exit_reason || p.error || "");
      const td = cell(tr, "");
      if (p.status === "OPEN" || p.status === "PENDING") closeButton(td, p.id);
      pb.appendChild(tr);
    }
    if (!s.positions.length) {
      const tr = document.createElement("tr");
      const td = cell(tr, "No positions yet."); td.colSpan = 20; pb.appendChild(tr);
    }

    const eb = $("events");
    eb.replaceChildren();
    for (const e of s.events) {
      const tr = document.createElement("tr");
      cell(tr, e.id); cell(tr, e.received_at); cell(tr, e.source); cell(tr, e.indicator);
      cell(tr, e.side === "C" ? "CE" : e.side === "P" ? "PE" : ""); cell(tr, e.signal_time_raw);
      cell(tr, e.status); cell(tr, e.outcome); cell(tr, e.duplicate_count || "");
      cell(tr, e.position_id); cell(tr, e.error, "neg");
      eb.appendChild(tr);
    }
  }

  render(JSON.parse($("initial").textContent));

  let delay = 1000;
  function connect() {
    const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
    ws.onopen = () => { delay = 1000; $("chip-ws").textContent = "Live updates: on"; $("chip-ws").className = "chip ok"; };
    ws.onmessage = (ev) => render(JSON.parse(ev.data));
    ws.onclose = (ev) => {
      $("chip-ws").textContent = "Live updates: reconnecting";
      $("chip-ws").className = "chip bad";
      if (ev.code === 4401) { location.href = "/login"; return; }
      setTimeout(connect, delay);
      delay = Math.min(delay * 2, 15000);
    };
  }
  connect();
})();
