(function () {
  const state = {
    cameras: [], mode: "building", objectKey: null, detailKey: null, page: 0,
    cols: 3, rows: 2, perPage: 6, signature: "", players: new Map(), timer: null,
    connecting: new Set(), reconnectTimers: new Map(), cameraById: new Map(),
  };

  document.body.classList.add("mosaic-body");

  let fsPlayer = null;
  let fsCameraId = null;
  let ptzCaps = {};
  let ptzCamera = null;
  let ptzRetries = 0;

  async function loadPtzCapabilities(force = false) {
    try {
      const url = force ? "/api/ptz/capabilities?refresh=1" : "/api/ptz/capabilities";
      const response = await fetch(url, { headers: { Accept: "application/json" } });
      if (!response.ok) return;
      const data = await response.json();
      ptzCaps = data.cameras || {};
      applyPtzButtons();
      if (!Object.keys(ptzCaps).length && ptzRetries < 2) {
        ptzRetries += 1;
        setTimeout(loadPtzCapabilities, 2500);
      }
    } catch (e) {}
  }

  function applyPtzButtons() {
    document.querySelectorAll(".mosaic-tile[data-camera-id]").forEach((tile) => {
      const button = tile.querySelector(".mosaic-ptz-btn");
      if (button) button.classList.toggle("available", !!ptzCaps[tile.dataset.ptzId]);
    });
    if (fsCameraId) {
      const fsBtn = document.getElementById("mosaicFsPtz");
      if (fsBtn) fsBtn.hidden = !ptzCaps[fsCameraId];
      if (!ptzCaps[fsCameraId]) toggleFsPtzPanel(false);
    }
    updatePtzInvertButtons();
  }

  function setPtzStatus(text) {
    const el = document.getElementById("mosaicPtzStatus");
    if (el) el.textContent = text || "";
  }

  function setFsPtzStatus(text) {
    const el = document.getElementById("mosaicFsPtzStatus");
    if (el) el.textContent = text || "";
  }

  function updatePtzInvertButtons() {
    const modalBtn = document.getElementById("mosaicPtzInvert");
    const fsBtn = document.getElementById("mosaicFsPtzInvert");
    const modalOn = !!(ptzCamera && ptzCaps[ptzCamera] && ptzCaps[ptzCamera].invert);
    const fsOn = !!(fsCameraId && ptzCaps[fsCameraId] && ptzCaps[fsCameraId].invert);
    if (modalBtn) {
      modalBtn.classList.toggle("active", modalOn);
      modalBtn.textContent = "Инверсия: " + (modalOn ? "вкл" : "выкл");
    }
    if (fsBtn) {
      fsBtn.classList.toggle("active", fsOn);
      fsBtn.textContent = "Инверсия: " + (fsOn ? "вкл" : "выкл");
    }
  }

  async function sendFsPtz(action, payload) {
    if (!fsCameraId) return;
    setFsPtzStatus("команда...");
    try {
      const response = await fetch(`/api/ptz/${encodeURIComponent(fsCameraId)}/${action}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": window.CSRF_TOKEN || "",
        },
        body: JSON.stringify(payload || {}),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || data.ok === false) throw new Error(data.error || ("HTTP " + response.status));
      setFsPtzStatus("выполнено");
    } catch (exc) {
      setFsPtzStatus("ошибка: " + exc.message);
    }
  }

  function toggleFsPtzPanel(show) {
    const panel = document.getElementById("mosaicFsPtzPanel");
    if (!panel) return;
    const available = fsCameraId && ptzCaps[fsCameraId];
    panel.hidden = show === false ? true : !available;
  }

  function closeSecurityPtz() {
    document.getElementById("mosaicPtzOverlay")?.classList.remove("open");
    ptzCamera = null;
  }

  function openSecurityPtz(cameraId, name) {
    if (!ptzCaps[cameraId]) return;
    ptzCamera = cameraId;
    const title = document.getElementById("mosaicPtzTitle");
    if (title) title.textContent = "PTZ · " + (name || cameraId);
    setPtzStatus("");
    updatePtzInvertButtons();
    document.getElementById("mosaicPtzOverlay")?.classList.add("open");
  }

  async function sendPtz(action, payload) {
    if (!ptzCamera) return;
    setPtzStatus("команда...");
    try {
      const response = await fetch(`/api/ptz/${encodeURIComponent(ptzCamera)}/${action}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": window.CSRF_TOKEN || "",
        },
        body: JSON.stringify(payload || {}),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || data.ok === false) throw new Error(data.error || ("HTTP " + response.status));
      setPtzStatus("выполнено");
    } catch (exc) {
      setPtzStatus("ошибка: " + exc.message);
    }
  }

  function closeMosaicFullscreen() {
    const root = document.getElementById("mosaicFullscreen");
    if (!root) return;
    fsCameraId = null;
    toggleFsPtzPanel(false);
    if (fsPlayer) {
      try { fsPlayer.close(); } catch (e) {}
      fsPlayer = null;
    }
    const video = document.getElementById("mosaicFsVideo");
    if (video) video.srcObject = null;
    root.classList.remove("open");
    if (document.fullscreenElement && document.exitFullscreen) {
      document.exitFullscreen().catch(() => {});
    }
  }

  async function openMosaicFullscreen(camera) {
    if (!camera) return;
    const root = document.getElementById("mosaicFullscreen");
    const video = document.getElementById("mosaicFsVideo");
    const title = document.getElementById("mosaicFsTitle");
    const error = document.getElementById("mosaicFsError");
    if (!root || !video || !title || !error) return;
    root.classList.add("open");
    if (root.requestFullscreen) root.requestFullscreen().catch(() => {});

    if (fsPlayer) {
      try { fsPlayer.close(); } catch (e) {}
      fsPlayer = null;
    }
    fsCameraId = String(camera.camera_ref || camera.id);
    title.textContent = `${camera.name}${camera.building_name ? " · " + camera.building_name : ""}${camera.floor_name ? " · " + camera.floor_name : ""}`;
    const fsPtz = document.getElementById("mosaicFsPtz");
    const ptzId = fsCameraId;
    try {
      if (!ptzCaps[ptzId]) await loadPtzCapabilities(true);
    } catch (ptzError) {
      setFsPtzStatus("PTZ недоступен");
    }
    if (fsPtz) {
      fsPtz.hidden = !ptzCaps[ptzId];
      fsPtz.onclick = () => toggleFsPtzPanel();
    }
    setFsPtzStatus("");
    updatePtzInvertButtons();
    toggleFsPtzPanel();
    error.hidden = true;
    error.textContent = "";
    video.srcObject = null;
    root.classList.add("open");
    if (root.requestFullscreen) root.requestFullscreen().catch(() => {});

    if (!camera.stream_url || !window.VHSWhep) {
      error.hidden = false;
      error.textContent = camera.stream_url ? "WHEP-клиент не загружен" : "Для камеры не назначен поток";
      return;
    }
    try {
      fsPlayer = await window.VHSWhep.connect(video, camera.stream_url, {
        onState(status) {
          if (status === "playing") error.hidden = true;
        },
      });
    } catch (exc) {
      error.hidden = false;
      error.textContent = `Поток недоступен: ${exc.message}`;
    }
  }

  document.getElementById("mosaicFsClose")?.addEventListener("click", closeMosaicFullscreen);
  document.getElementById("mosaicFsFullscreen")?.addEventListener("click", () => {
    const root = document.getElementById("mosaicFullscreen");
    if (!root) return;
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
    } else {
      root.requestFullscreen?.().catch(() => {});
    }
  });
  document.getElementById("mosaicPtzClose")?.addEventListener("click", closeSecurityPtz);
  document.getElementById("mosaicPtzOverlay")?.addEventListener("click", (event) => {
    if (event.target.id === "mosaicPtzOverlay") closeSecurityPtz();
  });
  document.querySelectorAll("[data-mptz-move]").forEach((button) => {
    button.addEventListener("click", () => {
      const [x, y] = String(button.dataset.mptzMove || "0,0").split(",").map(Number);
      sendPtz("move", { pan: x, tilt: -y, zoom: 0, duration: 0.35 });
    });
  });
  document.querySelectorAll("[data-mptz-zoom]").forEach((button) => {
    button.addEventListener("click", () => sendPtz("move", {
      pan: 0, tilt: 0, zoom: Number(button.dataset.mptzZoom || 0), duration: 0.35,
    }));
  });
  document.querySelectorAll("[data-mptz-home]").forEach((button) => {
    button.addEventListener("click", () => sendPtz("home", {}));
  });
  document.getElementById("mosaicPtzStop")?.addEventListener("click", () => sendPtz("stop", {}));
  document.getElementById("mosaicPtzInvert")?.addEventListener("click", async () => {
    if (!ptzCamera) return;
    const cap = ptzCaps[ptzCamera] || {};
    const next = !cap.invert;
    await sendPtz("invert", { invert: next });
    cap.invert = next;
    updatePtzInvertButtons();
  });
  document.getElementById("mosaicFsPtzInvert")?.addEventListener("click", async () => {
    if (!fsCameraId) return;
    const cap = ptzCaps[fsCameraId] || {};
    const next = !cap.invert;
    await sendFsPtz("invert", { invert: next });
    cap.invert = next;
    updatePtzInvertButtons();
  });
  document.getElementById("mosaicFsPtzClose")?.addEventListener("click", () => toggleFsPtzPanel(false));
  document.querySelectorAll("[data-fsptz-move]").forEach((button) => {
    button.addEventListener("click", () => {
      const [x, y] = String(button.dataset.fsptzMove || "0,0").split(",").map(Number);
      sendFsPtz("move", { pan: x, tilt: -y, zoom: 0, duration: 0.35, speed: Number(document.getElementById("mosaicFsSpeed")?.value) || 0.5 });
    });
  });
  document.querySelectorAll("[data-fsptz-zoom]").forEach((button) => {
    button.addEventListener("click", () => sendFsPtz("move", {
      pan: 0, tilt: 0, zoom: Number(button.dataset.fsptzZoom || 0), duration: 0.35,
      speed: Number(document.getElementById("mosaicFsSpeed")?.value) || 0.5,
    }));
  });
  document.querySelectorAll("[data-fsptz-home]").forEach((button) => {
    button.addEventListener("click", () => sendFsPtz("home", {}));
  });
  document.getElementById("mosaicFsPtzStop")?.addEventListener("click", () => sendFsPtz("stop", {}));
  document.querySelectorAll("[data-fsptz-focus]").forEach((button) => {
    button.addEventListener("click", () => sendFsPtz("focus", {
      direction: Number(button.dataset.fsptzFocus || 0),
      speed: Number(document.getElementById("mosaicFsSpeed")?.value) || 0.5,
    }));
  });
  document.querySelectorAll("[data-fsptz-iris]").forEach((button) => {
    button.addEventListener("click", () => sendFsPtz("iris", {
      direction: Number(button.dataset.fsptzIris || 0),
      speed: Number(document.getElementById("mosaicFsSpeed")?.value) || 0.5,
    }));
  });
  document.querySelectorAll("[data-fsptz-preset-goto]").forEach((button) => {
    button.addEventListener("click", () => {
      const preset = Number(document.getElementById("mosaicFsPreset")?.value);
      if (!preset) { setFsPtzStatus("Укажите номер пресета"); return; }
      sendFsPtz("preset/goto", { preset: preset });
    });
  });
  document.querySelectorAll("[data-fsptz-preset-save]").forEach((button) => {
    button.addEventListener("click", () => {
      const preset = Number(document.getElementById("mosaicFsPreset")?.value);
      if (!preset) { setFsPtzStatus("Укажите номер пресета"); return; }
      const name = window.prompt("Название пресета:", "Пресет " + preset) || ("Пресет " + preset);
      sendFsPtz("preset/set", { preset: preset, name: name });
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && document.getElementById("mosaicFullscreen")?.classList.contains("open")) {
      closeMosaicFullscreen();
    }
  });
  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement && document.getElementById("mosaicFullscreen")?.classList.contains("open")) {
      closeMosaicFullscreen();
    }
  });

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function isRecent(camera) {
    return Number(camera.last_event_ts || 0) > Date.now() / 1000 - 30;
  }

  function buildObjects() {
    const result = new Map();
    for (const camera of state.cameras) {
      const key = `building-${camera.building_id ?? "none"}`;
      if (!result.has(key)) {
        result.set(key, {
          key,
          title: camera.building_name || "Без объекта",
          cameras: [],
        });
      }
      result.get(key).cameras.push(camera);
    }
    return [...result.values()];
  }

  function currentObject() {
    const objects = buildObjects();
    if (!objects.length) return null;
    let object = objects.find((item) => item.key === state.objectKey);
    if (!object) {
      object = objects[0];
      state.objectKey = object.key;
      state.detailKey = null;
      state.page = 0;
    }
    return object;
  }

  function buildDetails(object) {
    if (state.mode === "building") {
      return [{ key: "all", title: object.title, cameras: object.cameras }];
    }
    const result = new Map();
    for (const camera of object.cameras) {
      let key, title;
      if (state.mode === "guard") {
        if (!camera.zone_id) { key = "none"; title = "Без зоны"; }
        else if (camera.effective_armed) { key = "armed"; title = "На охране"; }
        else { key = "disarmed"; title = "Сняты с охраны"; }
      } else {
        key = `floor-${camera.floor_id}`;
        title = camera.floor_name || "Этаж";
      }
      if (!result.has(key)) result.set(key, { key, title, cameras: [] });
      result.get(key).cameras.push(camera);
    }
    return [...result.values()];
  }

  function currentDetail(object) {
    const details = buildDetails(object);
    if (!details.length) return null;
    let detail = details.find((item) => item.key === state.detailKey);
    if (!detail) {
      detail = details[0];
      state.detailKey = detail.key;
      state.page = 0;
    }
    return detail;
  }

  function computeLayout() {
    const stage = document.querySelector(".mosaic-stage");
    const page = document.querySelector(".mosaic-page");
    const width = Math.max(320, stage?.clientWidth || page?.clientWidth || window.innerWidth - 32);
    const height = Math.max(180, stage?.clientHeight || page?.clientHeight - 180 || window.innerHeight - 220);
    const gap = 7;
    const minWidth = 230;
    const cols = Math.max(1, Math.min(6, Math.floor((width + gap) / (minWidth + gap))));
    const tileHeight = ((width - (cols - 1) * gap) / cols) * 9 / 16;
    const rows = Math.max(1, Math.min(4, Math.floor((height + gap) / (tileHeight + gap))));
    state.cols = cols;
    state.rows = rows;
    state.perPage = Math.max(1, cols * rows);
  }

  function teardown() {
    for (const timer of state.reconnectTimers.values()) {
      clearTimeout(timer);
    }
    state.reconnectTimers.clear();
    state.connecting.clear();
    for (const handle of state.players.values()) {
      try { handle.close(); } catch (e) {}
    }
    state.players.clear();
  }

  function scheduleReconnect(tile, camera, delay = 2500) {
    if (!tile || !camera || !camera.stream_url) return;
    const old = state.reconnectTimers.get(camera.id);
    if (old) clearTimeout(old);
    const timer = setTimeout(() => {
      state.reconnectTimers.delete(camera.id);
      if (!document.body.contains(tile)) return;
      connectTile(tile, state.cameraById.get(camera.id) || camera);
    }, delay);
    state.reconnectTimers.set(camera.id, timer);
  }

  function updateTile(tile, camera) {
    const armed = !!camera.effective_armed;
    const recent = isRecent(camera) || !!camera.active_alarm;
    tile.classList.toggle("armed", armed);
    tile.classList.toggle("event", recent && !camera.active_alarm);
    tile.classList.toggle("alarm", !!camera.active_alarm);
    const stateEl = tile.querySelector(".mosaic-state");
    if (stateEl) {
      stateEl.textContent = armed ? "на охране" : "снята";
      stateEl.classList.toggle("on", armed);
    }
    const badge = tile.querySelector(".mosaic-badge");
    if (badge) {
      badge.hidden = !recent;
      badge.textContent = camera.active_alarm ? "Тревога" : "Событие";
      badge.classList.toggle("event", !camera.active_alarm);
    }
  }

  function tileError(tile, message) {
    let box = tile.querySelector(".mosaic-player-error");
    if (!box) {
      box = document.createElement("div");
      box.className = "mosaic-player-error";
      tile.appendChild(box);
    }
    box.textContent = message;
    return box;
  }

  async function connectTile(tile, camera) {
    const fresh = state.cameraById.get(String(camera.id));
    const streamUrl = (fresh && fresh.stream_url) || camera.stream_url;
    if (!streamUrl || state.players.has(camera.id) || state.connecting.has(camera.id)) return;
    const video = tile.querySelector("video");
    if (!video || !window.VHSWhep) return;
    video.muted = true;
    video.autoplay = true;
    video.setAttribute("playsinline", "");
    state.connecting.add(camera.id);
    let handle = null;
    try {
      handle = await window.VHSWhep.connect(video, streamUrl, {
        onState(status) {
          if (status === "playing") {
            const placeholder = tile.querySelector(".mosaic-placeholder");
            if (placeholder) placeholder.remove();
            try { video.play().catch(() => {}); } catch (e) {}
            const old = tile.querySelector(".mosaic-player-error");
            if (old) old.remove();
            const retry = state.reconnectTimers.get(camera.id);
            if (retry) { clearTimeout(retry); state.reconnectTimers.delete(camera.id); }
          }
          if (status === "failed" || status === "disconnected") {
            const placeholder = tile.querySelector(".mosaic-placeholder");
            if (placeholder) placeholder.textContent = "Поток недоступен, переподключение…";
            if (state.players.get(camera.id) === handle) state.players.delete(camera.id);
            scheduleReconnect(tile, state.cameraById.get(camera.id) || camera);
          }
        },
      });
      state.players.set(camera.id, handle);
    } catch (exc) {
      tileError(tile, `Поток недоступен: ${exc.message}`);
      scheduleReconnect(tile, camera, 5000);
    } finally {
      state.connecting.delete(camera.id);
    }
  }

  function renderObjectTabs(objects) {
    const root = document.getElementById("mosaicGroupTabs");
    if (!root) return;
    root.innerHTML = objects.map((object) => (
      `<button type="button" class="mosaic-tab${object.key === state.objectKey ? " active" : ""}" data-object="${esc(object.key)}">${esc(object.title)} <small>${object.cameras.length}</small></button>`
    )).join("");
  }

  function renderDetailTabs(details) {
    const root = document.getElementById("mosaicDetailTabs");
    if (!root) return;
    if (state.mode === "building" || details.length === 0) {
      root.hidden = true;
      root.innerHTML = "";
      return;
    }
    root.hidden = false;
    root.innerHTML = details.map((detail) => (
      `<button type="button" class="mosaic-tab${detail.key === state.detailKey ? " active" : ""}" data-detail="${esc(detail.key)}">${esc(detail.title)} <small>${detail.cameras.length}</small></button>`
    )).join("");
  }

  function renderPager(detail) {
    const root = document.getElementById("mosaicPager");
    if (!root) return;
    const pages = Math.max(1, Math.ceil(detail.cameras.length / state.perPage));
    state.page = Math.max(0, Math.min(state.page, pages - 1));
    if (pages <= 1) { root.innerHTML = ""; return; }
    const buttons = [`<button type="button" class="mosaic-page-btn" data-page="${state.page - 1}" ${state.page === 0 ? "disabled" : ""}>‹</button>`];
    for (let index = 0; index < pages; index += 1) {
      buttons.push(`<button type="button" class="mosaic-page-btn${index === state.page ? " active" : ""}" data-page="${index}">${index + 1}</button>`);
    }
    buttons.push(`<button type="button" class="mosaic-page-btn" data-page="${state.page + 1}" ${state.page >= pages - 1 ? "disabled" : ""}>›</button>`);
    root.innerHTML = buttons.join("");
  }

  function renderGrid(detail) {
    const root = document.getElementById("mosaicGroups");
    if (!root) return;
    if (!detail || !detail.cameras.length) {
      teardown();
      root.innerHTML = '<p class="muted">Камеры не найдены. Проверьте синхронизацию со Streamer.</p>';
      return;
    }
    const start = state.page * state.perPage;
    const cameras = detail.cameras.slice(start, start + state.perPage);
    const signature = cameras.map((c) => c.id + ":" + (c.stream_url || "")).join("|");
    if (state.gridSignature === signature && root.querySelector(".mosaic-tile")) {
      for (const camera of cameras) {
        const tile = root.querySelector('.mosaic-tile[data-camera-id="' + camera.id + '"]');
        if (tile) {
          updateTile(tile, camera);
          if (!state.players.has(camera.id)) connectTile(tile, camera);
        }
      }
      return;
    }
    state.gridSignature = signature;
    teardown();
    root.innerHTML = "";
    const section = document.createElement("section");
    section.className = "mosaic-group";
    const grid = document.createElement("div");
    grid.className = "mosaic-grid";
    grid.dataset.count = String(cameras.length);
    grid.style.setProperty("--cols", state.cols);
    grid.style.setProperty("--rows", state.rows);

    for (const camera of cameras) {
      const tile = document.createElement("article");
      tile.className = "mosaic-tile";
      tile.dataset.cameraId = camera.id;
      tile.dataset.ptzId = String(camera.camera_ref || camera.id);
      tile.innerHTML = `
        <video autoplay muted playsinline></video>
        <div class="mosaic-placeholder">${camera.stream_url ? "Подключение…" : "Поток не назначен"}</div>
        <span class="mosaic-state">снята</span>
        <span class="mosaic-badge" hidden>Событие</span>
        <div class="mosaic-overlay">
          <b class="mosaic-name">${esc(camera.name)}</b>
          <span class="mosaic-meta">${esc(camera.building_name || "")} · ${esc(camera.floor_name || "")}${camera.zone_name ? ` · ${esc(camera.zone_name)}` : ""}</span>
        </div>`;
      updateTile(tile, camera);
      tile.addEventListener("click", () => openMosaicFullscreen(state.cameraById.get(String(camera.id)) || camera));
      tile.title = "Открыть камеру на весь экран";
      grid.appendChild(tile);
      connectTile(tile, camera);
    }
    section.appendChild(grid);
    root.appendChild(section);
    applyPtzButtons();
  }

  function ensureSelection() {
    const object = currentObject();
    const details = object ? buildDetails(object) : [];
    const detail = object ? currentDetail(object) : null;
    return { object, details, detail };
  }

  function render() {
    computeLayout();
    const objects = buildObjects();
    const { object, details, detail } = ensureSelection();
    renderObjectTabs(objects);
    renderDetailTabs(details);
    if (!object || !detail) {
      renderPager({ cameras: [] });
      renderGrid(null);
      return;
    }
    renderPager(detail);
    renderGrid(detail);
    const pages = Math.max(1, Math.ceil(detail.cameras.length / state.perPage));
    const status = document.getElementById("mosaicStatus");
    if (status) {
      status.textContent = `${object.title} · ${detail.title} · камер: ${detail.cameras.length} · страница ${state.page + 1}/${pages}`;
    }
  }

  function updateStatus(data) {
    state.cameras = data.cameras || [];
    state.cameraById = new Map(state.cameras.map((camera) => [String(camera.id), camera]));
    // URL/токен WHEP меняется регулярно; это не повод пересоздавать плееры.
    const signature = state.cameras.map((c) =>
      `${c.id}:${c.camera_ref || ""}:${c.floor_id || ""}:${c.building_id || ""}:${c.name || ""}`
    ).join("|");
    if (signature !== state.signature) {
      state.signature = signature;
      render();
      return;
    }
    const { object, details, detail } = ensureSelection();
    if (!object || !detail) { render(); return; }
    renderObjectTabs(buildObjects());
    renderDetailTabs(details);
    renderPager(detail);
    const start = state.page * state.perPage;
    for (const camera of detail.cameras.slice(start, start + state.perPage)) {
      const tile = document.querySelector(`[data-camera-id="${camera.id}"]`);
      if (!tile) continue;
      updateTile(tile, camera);
      if (!state.players.has(camera.id) && !state.connecting.has(camera.id)) {
        connectTile(tile, camera);
      }
    }
    const pages = Math.max(1, Math.ceil(detail.cameras.length / state.perPage));
    const status = document.getElementById("mosaicStatus");
    if (status) {
      status.textContent = `${object.title} · ${detail.title} · камер: ${detail.cameras.length} · страница ${state.page + 1}/${pages}`;
    }
  }

  async function load(force = false) {
    try {
      const response = await fetch("/api/mosaic", { headers: { Accept: "application/json" } });
      if (response.status === 401) { window.location.href = "/login?next=/mosaic"; return; }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (force) state.signature = "";
      updateStatus(data);
    } catch (exc) {
      const status = document.getElementById("mosaicStatus");
      if (status) status.textContent = `Ошибка загрузки: ${exc.message}`;
    }
  }

  document.getElementById("mosaicGroup")?.addEventListener("change", (event) => {
    state.mode = event.target.value;
    state.objectKey = null;
    state.detailKey = null;
    state.page = 0;
    render();
  });
  document.getElementById("mosaicRefresh")?.addEventListener("click", () => load(true));
  document.getElementById("mosaicGroupTabs")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-object]");
    if (!button) return;
    state.objectKey = button.dataset.object;
    state.detailKey = null;
    state.page = 0;
    render();
  });
  document.getElementById("mosaicDetailTabs")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-detail]");
    if (!button) return;
    state.detailKey = button.dataset.detail;
    state.page = 0;
    render();
  });
  document.getElementById("mosaicPager")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-page]");
    if (!button || button.disabled) return;
    state.page = Number(button.dataset.page);
    render();
  });

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { state.page = 0; render(); }, 150);
  });

  if (window.ResizeObserver) {
    new ResizeObserver(() => {
      const previous = state.perPage;
      computeLayout();
      if (previous !== state.perPage) {
        state.page = 0;
        render();
      }
    }).observe(document.querySelector(".mosaic-stage"));
  }

  load();
  loadPtzCapabilities();
  state.timer = setInterval(load, 5000);
  window.addEventListener("beforeunload", () => {
    clearInterval(state.timer);
    teardown();
  });
})();
