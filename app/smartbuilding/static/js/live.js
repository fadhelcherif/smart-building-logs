// "En direct" panel: reads the WebSocket /ws/live and updates counters, chart and table.
(function () {
  const root = document.getElementById("live");
  if (!root) return;
  const MAX_ROWS = Number(root.dataset.maxRows);   // 15 on the home page, 200 on /live
  const BUFFER = 200;                              // readings kept in memory (circular buffer)
  const $ = (id) => document.getElementById(id);
  // The compact panel (home page) only has the table: counters, chart and controls are optional
  const setText = (id, text) => { const el = $(id); if (el) el.textContent = text; };
  const value = (id) => ($(id) ? $(id).value : "");

  let rows = [];          // newest first
  let pending = [];       // readings received while paused
  let paused = false;
  let renderQueued = false;

  const fr = (n, digits) => n.toLocaleString("fr-FR", {maximumFractionDigits: digits === undefined ? 2 : digits});

  // ---------- Connection indicator ----------
  function setStatus(kind, text) {
    const el = $("live-status");
    el.className = "pill pill-" + kind;
    el.textContent = text;
  }

  // ---------- Chart: readings per second ----------
  Chart.defaults.font.family = '"IBM Plex Sans", system-ui, sans-serif';
  Chart.defaults.font.size = 12;
  Chart.defaults.color = "#556170";
  Chart.defaults.borderColor = "#E8ECF0";
  const secondsAgo = Array.from({length: 60}, (_, i) => (i === 59 ? "0" : "-" + (59 - i)));
  const chart = !$("live-chart") ? null : new Chart($("live-chart"), {
    type: "line",
    data: {labels: secondsAgo, datasets: [{label: "Relevés par seconde", data: new Array(60).fill(0),
      borderColor: "#0B5F7A", backgroundColor: "rgba(11, 95, 122, 0.12)", fill: true,
      borderWidth: 2, pointRadius: 0, tension: 0.25}]},
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,   // no animation jumps every second
      plugins: {legend: {display: false}, tooltip: {backgroundColor: "#0F1E2B", padding: 10, cornerRadius: 8,
        callbacks: {title: (items) => "Il y a " + (59 - items[0].dataIndex) + " s"}}},
      scales: {
        x: {grid: {display: false}, ticks: {maxTicksLimit: 7, maxRotation: 0}, title: {display: true, text: "Secondes (0 = maintenant)", font: {weight: "500"}}},
        y: {beginAtZero: true, ticks: {precision: 0}, title: {display: true, text: "Relevés", font: {weight: "500"}}},
      },
    },
  });

  // ---------- Metrics message (once per second) ----------
  function showMetrics(m) {
    setText("live-rate", fr(m.readings_per_second, 1));
    setText("live-alerts", fr(m.warning + m.critical + m.error, 0));
    setText("live-alerts-detail", m.warning + " avert. · " + m.critical + " crit. · " + m.error + " err.");
    setText("live-sensors", fr(m.active_sensors, 0));
    setText("live-lag", m.avg_lag_seconds === null ? "–" : fr(m.avg_lag_seconds, 1));
    if (chart) {
      chart.data.datasets[0].data = m.per_second;
      chart.update("none");
    }
    // The browser is connected, but the server may have lost Kafka
    if (m.kafka_ok) setStatus("green", "Connecté");
    else setStatus("red", "Flux Kafka interrompu — reconnexion…");
  }

  // ---------- Table ----------
  const matches = (r) => (!value("live-level") || r.level === value("live-level")) &&
                         (!value("live-zone") || r.zone === value("live-zone"));

  function cell(tr, text, className) {
    const td = document.createElement("td");
    td.textContent = text;
    if (className) td.className = className;
    tr.appendChild(td);
    return td;
  }

  function buildRow(r) {
    const tr = document.createElement("tr");
    tr.className = "lvl-" + r.level + (r.fresh ? " row-new" : "");
    cell(tr, (r.timestamp || "").slice(11, 19), "mono");
    const badge = document.createElement("span");
    badge.className = "badge " + r.level;
    badge.textContent = r.level;
    cell(tr, "").appendChild(badge);
    const link = document.createElement("a");
    link.href = "/sensors/" + encodeURIComponent(r.sensor_id);
    link.textContent = r.sensor_id;
    cell(tr, "", "mono").appendChild(link);
    cell(tr, r.zone + " · " + r.room);
    cell(tr, fr(r.value, 4) + (r.unit ? " " + r.unit : ""), "nowrap");
    cell(tr, r.message || "");
    r.fresh = false;   // highlight only once
    return tr;
  }

  function render() {
    renderQueued = false;
    if (!$("live-body")) return;     // the home page only shows the chart
    const body = $("live-body");
    body.innerHTML = "";
    const shown = rows.filter(matches).slice(0, MAX_ROWS);
    if (!shown.length) {
      body.innerHTML = '<tr class="empty-row"><td colspan="6">' +
        (rows.length ? "Aucun relevé ne correspond aux filtres." : "En attente de relevés…") + "</td></tr>";
      return;
    }
    shown.forEach((r) => body.appendChild(buildRow(r)));
    if (!$("live-scroll") || $("live-scroll").checked) $("live-scroll-box").scrollTop = 0;   // newest rows are on top
  }

  // Many readings can arrive at once: draw the table at most once per frame
  function queueRender() {
    if (!renderQueued) {
      renderQueued = true;
      requestAnimationFrame(render);
    }
  }

  function showPending() {
    const el = $("live-pending");
    if (!el) return;
    el.hidden = !paused;
    el.textContent = pending.length + " nouveau" + (pending.length > 1 ? "x" : "") + " relevé" + (pending.length > 1 ? "s" : "") + " en attente";
  }

  function addReading(r) {
    r.fresh = true;
    if (paused) {
      pending.unshift(r);            // keep counting while paused
      if (pending.length > BUFFER) pending.pop();
      showPending();
      return;
    }
    rows.unshift(r);
    if (rows.length > BUFFER) rows.pop();   // circular buffer
    queueRender();
  }

  // ---------- Controls ----------
  if ($("live-pause")) {
    $("live-pause").addEventListener("click", () => {
      paused = !paused;
      $("live-pause").textContent = paused ? "Reprendre" : "Pause";
      if (!paused) {                    // resume: show what arrived meanwhile
        rows = pending.concat(rows).slice(0, BUFFER);
        pending = [];
        queueRender();
      }
      showPending();
    });
    $("live-level").addEventListener("change", queueRender);
    $("live-zone").addEventListener("change", queueRender);
  }

  // ---------- WebSocket with automatic reconnection ----------
  let delay = 1000;
  function connect() {
    const protocol = location.protocol === "https:" ? "wss://" : "ws://";
    const socket = new WebSocket(protocol + location.host + "/ws/live");
    socket.onopen = () => { delay = 1000; };
    socket.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.kind === "reading") addReading(message);
      else if (message.kind === "metrics") showMetrics(message);
      else if (message.kind === "history") {      // sent once when we connect
        rows = message.readings.slice().reverse();
        queueRender();
      }
    };
    socket.onclose = () => {
      setStatus("red", "Déconnecté — reconnexion…");
      setTimeout(connect, delay);
      delay = Math.min(delay * 2, 10000);
    };
  }
  connect();
})();
