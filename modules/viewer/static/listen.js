(function () {
  const wlList = document.getElementById("wl-list");
  const wlCount = document.getElementById("wl-count");
  const evFeed = document.getElementById("ev-feed");
  const evCount = document.getElementById("ev-count");
  const wsStatus = document.getElementById("ws-listen-status");
  const chkRejected = document.getElementById("chk-include-rejected");

  function esc(val) {
    const div = document.createElement("div");
    div.textContent = val == null ? "" : String(val);
    return div.innerHTML;
  }

  function renderWatchlist(entries) {
    wlCount.textContent = String(entries.length);
    if (!entries.length) {
      wlList.innerHTML = '<div class="wl-meta">No watchlist entries yet.</div>';
      return;
    }
    wlList.innerHTML = entries.map((e) => `
      <div class="wl-item" data-id="${esc(e.id)}">
        <div class="wl-item-top">
          <strong>${esc(e.id)}</strong>
          <div style="display:flex;gap:6px;">
            <button class="btn-sm btn-toggle" data-enabled="${e.enabled ? "1" : "0"}">${e.enabled ? "Enabled" : "Disabled"}</button>
            <button class="btn-sm danger btn-del">Delete</button>
          </div>
        </div>
        <div class="wl-meta">[${esc(e.source_type)}] ${esc(e.target)} · ${esc(e.interval_sec)}s</div>
        <div class="wl-meta">Last poll: ${esc(e.last_polled || "never")}${e.last_error ? " · err: " + esc(e.last_error) : ""}</div>
      </div>
    `).join("");

    wlList.querySelectorAll(".btn-toggle").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.closest(".wl-item").dataset.id;
        const nextEnabled = btn.dataset.enabled !== "1";
        await fetch(`/api/listen/watchlist/${encodeURIComponent(id)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        loadWatchlist();
      });
    });

    wlList.querySelectorAll(".btn-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.closest(".wl-item").dataset.id;
        await fetch(`/api/listen/watchlist/${encodeURIComponent(id)}`, { method: "DELETE" });
        loadWatchlist();
      });
    });
  }

  function eventCardHtml(ev) {
    const enr = ev.enrichment || null;
    const banks = enr && Array.isArray(enr.banks_mentioned) && enr.banks_mentioned.length
      ? enr.banks_mentioned.join(", ") : "no bank";
    const scoreBadge = enr
      ? `<span class="ev-score">Relevance ${esc(enr.relevance)}/10 · ${esc(banks)} · ${esc(enr.leak_type || "none")}</span>`
      : `<span class="ev-score">Raw Match</span>`;
    const summary = enr && enr.summary_vi
      ? `<div class="ev-summary">${esc(enr.summary_vi)}</div>` : "";
    const reasons = (ev.match_reasons || []).join(", ");
    return `
      <div class="ev-card ${ev.below_threshold ? "rejected" : ""}">
        <div class="ev-header">
          <span><strong>${esc(ev.watchlist_id)}</strong> (${esc(ev.target)})</span>
          ${scoreBadge}
        </div>
        <div class="wl-meta" style="margin-bottom:6px;">${esc(ev.timestamp)} · reasons: ${esc(reasons || "enricher")}</div>
        ${summary}
        <div class="ev-text">${esc((ev.post_text || "").slice(0, 1200))}</div>
      </div>
    `;
  }

  async function loadWatchlist() {
    const res = await fetch("/api/listen/watchlist");
    if (!res.ok) return;
    const data = await res.json();
    renderWatchlist(data.entries || []);
  }

  async function loadEvents() {
    const inc = chkRejected.checked ? "1" : "0";
    const res = await fetch(`/api/listen/events?include_rejected=${inc}&limit=50`);
    if (!res.ok) return;
    const data = await res.json();
    const events = data.events || [];
    evCount.textContent = String(events.length);
    evFeed.innerHTML = events.length
      ? events.map(eventCardHtml).join("")
      : '<div class="wl-meta">No listen events recorded yet.</div>';
  }

  document.getElementById("wl-add-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = {
      id: document.getElementById("wl-id").value.trim(),
      source_type: document.getElementById("wl-source").value,
      target: document.getElementById("wl-target").value.trim(),
      interval_sec: Number(document.getElementById("wl-interval").value || 60),
      tags: document.getElementById("wl-tags").value.trim(),
    };
    const res = await fetch("/api/listen/watchlist", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (res.ok) {
      e.target.reset();
      loadWatchlist();
    }
  });

  document.getElementById("btn-refresh-wl").addEventListener("click", loadWatchlist);
  document.getElementById("btn-refresh-ev").addEventListener("click", loadEvents);
  chkRejected.addEventListener("change", loadEvents);

  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/listen`);
    ws.onopen = () => { wsStatus.textContent = "WS: Connected"; };
    ws.onclose = () => {
      wsStatus.textContent = "WS: Reconnecting...";
      setTimeout(connectWs, 3000);
    };
    ws.onmessage = (msg) => {
      if (msg.data === "pong") return;
      try {
        const ev = JSON.parse(msg.data);
        const wrapper = document.createElement("div");
        wrapper.innerHTML = eventCardHtml(ev);
        evFeed.prepend(wrapper.firstElementChild);
        evCount.textContent = String(Number(evCount.textContent || 0) + 1);
      } catch (_) {}
    };
  }

  loadWatchlist();
  loadEvents();
  connectWs();
})();
