const CSRF = window.CSRF_TOKEN;
const READ_ONLY = window.USER_ROLE !== "admin";
const state = { floorId: null, data: null, busy: false, selectedId: null, selectedEventId: null, highlightEventId: null, highlightCameraId: null, cameraFilter: null, eventType: "", snapshotZoom: 1, wallMode: false, wallStart: null, wallPreview: null, zoom: 1, panX: 0, panY: 0, panning: null };

const $ = (sel) => document.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(url, options = {}) {
  const headers = Object.assign({ "X-CSRF-Token": CSRF }, options.headers || {});
  if (options.body && !(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
  const response = await fetch(url, { ...options, headers });
  if (response.status === 401) { window.location = "/login"; throw new Error("unauthorized"); }
  const text = await response.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function setStatus(text) { $("#status").textContent = text || ""; }
function cameraRangeMeters(cam) {
  const floor = state.data?.floor;
  if (!floor) return null;
  const realWidth = Number(floor.real_width_m) || 0;
  const planWidth = Number(floor.plan_width) || 0;
  const planHeight = Number(floor.plan_height) || 0;
  if (!realWidth) return null;
  const heightMeters = planWidth ? realWidth * planHeight / planWidth : realWidth;
  const minMeters = Math.min(realWidth, heightMeters);
  return (Number(cam.view_range) || 35) / 100 * minMeters;
}

function normAngle(value) { let a = Number(value) || 0; a %= 360; return a < 0 ? a + 360 : a; }
function currentCamera() { return (state.data?.floor?.cameras || []).find((c) => String(c.id) === String(state.selectedId)); }

function renderEventSource() {
  const el = $("#eventSource");
  if (!el) return;
  const source = String(state.data?.event_source || "").toLowerCase();
  const labels = { viewer: "Viewer", streamer: "Streamer", both: "Streamer + Viewer" };
  const label = labels[source] || "—";
  el.textContent = `источник: ${label}`;
  el.style.color = source === "both" ? "#58b8d8" : (source === "viewer" ? "#57d87a" : (source === "streamer" ? "#e0a030" : "#8fa8ba"));
  el.title = source
    ? `Журнал событий: ${label}${state.data?.event_source_ts ? `, обновлён ${new Date(Number(state.data.event_source_ts) * 1000).toLocaleTimeString("ru-RU")}` : ""}`
    : "Источник журнала ещё не определён — нажмите «Обновить события».";
}

async function loadState(floorId) {
  setStatus("Загрузка…");
  const query = floorId ? `?floor_id=${encodeURIComponent(floorId)}` : "";
  try {
    state.data = await api(`/api/state${query}`);
    state.floorId = state.data.floor.id;
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("floor", state.floorId);
    window.history.replaceState(null, "", url);
  } catch (e) {}
    renderEventSource();
    renderFloors();
    renderPlan();
    renderMarkers();
    renderEvents();
    applyMapTransform();
    setStatus("");
  } catch (error) {
    setStatus(`Ошибка: ${error.message}`);
  }
}

function renderFloors() {
  const select = $("#floorSelect");
  const buildingSelect = $("#buildingSelect");
  const plans = $("#plansList");
  // Верхний уровень — территория; на карте выбираются только объекты.
  const buildings = (state.data.buildings || []).filter((b) => b.kind !== "territory");
  const currentFloor = state.data.floors.find((f) => String(f.id) === String(state.floorId));
  if (!state.buildingId && currentFloor) state.buildingId = currentFloor.building_id;
  if (!buildings.some((b) => String(b.id) === String(state.buildingId)) && buildings.length) {
    state.buildingId = buildings[0].id;
  }
  buildingSelect.innerHTML = buildings.map((b) =>
    `<option value="${b.id}">${esc(b.name)}${b.kind === "territory" ? " · территория" : ""}</option>`
  ).join("");
  buildingSelect.value = String(state.buildingId || "");
  buildingSelect.onchange = () => {
    state.buildingId = Number(buildingSelect.value);
    const first = state.data.floors.find((f) => String(f.building_id) === String(state.buildingId));
    if (!first) { setStatus("На объекте нет планов."); return; }
    state.selectedId = null;
    resetMapView();
    loadState(first.id);
  };

  select.innerHTML = state.data.floors.map((f) =>
    `<option value="${f.id}">${esc(f.building_name)} · ${esc(f.name)}</option>`
  ).join("");
  select.value = String(state.floorId);

  const floors = state.data.floors.filter((f) => String(f.building_id) === String(state.buildingId));
  plans.innerHTML = floors.length ? floors.map((floor) => {
    const territory = Number(floor.level) === 0 && String(floor.name || "").toLowerCase().includes("территор");
    return `
    <button type="button" class="plan-link${String(floor.id) === String(state.floorId) ? " active" : ""}" data-floor-id="${floor.id}">
      <span>${esc(floor.name)}</span>
      <small class="${territory || floor.plan_filename ? "" : "no-plan"}">${territory ? "онлайн" : (floor.plan_filename ? "план" : "нет плана")}</small>
    </button>`;
  }).join("") : '<p class="muted">Нет этажей.</p>';
  plans.querySelectorAll("[data-floor-id]").forEach((button) => {
    button.addEventListener("click", () => {
      state.selectedId = null;
      resetMapView();
      loadState(Number(button.dataset.floorId));
    });
  });
}

function renderMainGeo() {
  const floor = state.data.floor;
  const container = $("#mainGeoMap");
  if (!window.L) {
    container.innerHTML = '<div class="empty-plan"><b>Карта не загрузилась</b><span>Проверьте доступ к Leaflet.</span></div>';
    return;
  }
  const lat = Number(floor.building_center_lat) || 55.751244;
  const lon = Number(floor.building_center_lon) || 37.618423;
  const geoConfig = window.VHS_GEO_CONFIG || {};
  const useYandex = geoConfig.provider === "yandex" && geoConfig.yandexKey;
  if (!state.mainGeoMap) {
    const mapOptions = { zoomControl: true };
    // Yandex raster tiles используют EPSG:3395, а Leaflet по умолчанию
    // EPSG:3857. Без этого маркер уезжает на десятки километров.
    if (useYandex) mapOptions.crs = window.L.CRS.EPSG3395;
    state.mainGeoMap = window.L.map(container, mapOptions).setView(
      [lat, lon], Number(floor.building_geo_zoom) || 16,
    );
    const tileUrl = useYandex
      ? `https://core-renderer-tiles.maps.yandex.net/tiles?l=map&v=21.06.20&x={x}&y={y}&z={z}&scale=1&lang=ru_RU&apikey=${encodeURIComponent(geoConfig.yandexKey)}`
      : "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png";
    window.L.tileLayer(tileUrl, {
      maxZoom: 19, attribution: useYandex ? "© Яндекс" : "© OpenStreetMap",
    }).addTo(state.mainGeoMap);
  } else {
    state.mainGeoMap.setView([lat, lon], Number(floor.building_geo_zoom) || 16);
  }
  if (state.mainGeoLayer) state.mainGeoMap.removeLayer(state.mainGeoLayer);
  state.mainGeoLayer = window.L.layerGroup().addTo(state.mainGeoMap);
  for (const footprint of (floor.footprints || [])) {
    if ((footprint.points || []).length >= 3) {
      window.L.polygon(footprint.points, {
        color: "#c58b4b", weight: 2, fillColor: "#3a2a1d", fillOpacity: 0.65,
      }).bindTooltip(footprint.name || "Здание").addTo(state.mainGeoLayer);
    }
  }
  for (const camera of (floor.cameras || [])) {
    if (camera.geo_lat == null || camera.geo_lon == null) continue;
    const lat2 = Number(camera.geo_lat), lon2 = Number(camera.geo_lon);
    const azimuth = Number(camera.geo_azimuth) || 0;
    const fov = Number(camera.geo_fov) || 60;
    const range = Number(camera.geo_range_m) || 80;
    const points = [[lat2, lon2]];
    for (let i = 0; i <= 24; i += 1) {
      const a = (azimuth - fov / 2 + fov * i / 24) * Math.PI / 180;
      points.push([
        lat2 + range * Math.cos(a) / 111320,
        lon2 + range * Math.sin(a) / (111320 * Math.cos(lat2 * Math.PI / 180)),
      ]);
    }
    const sector = window.L.polygon(points, {
      color: "#49c6d4", weight: 1, fillColor: "#49c6d4", fillOpacity: 0.18,
    }).addTo(state.mainGeoLayer);
    const marker = window.L.circleMarker([lat2, lon2], {
      radius: 6, color: "#e6ffff", weight: 2, fillColor: "#49c6d4", fillOpacity: 1,
    }).bindTooltip(camera.name || "", { direction: "top" }).addTo(state.mainGeoLayer);
    marker.on("click", () => openCameraView(camera));
    sector.on("click", () => openCameraView(camera));
  }
  setTimeout(() => state.mainGeoMap.invalidateSize(), 50);
}

function renderPlan() {
  const floor = state.data.floor;
  const image = $("#planImage");
  const empty = $("#emptyPlan");
  const geo = $("#mainGeoMap");
  const world = $("#planWorld");
  if (floor.is_territory || floor.building_kind === "territory") {
    image.hidden = true;
    empty.hidden = true;
    world.hidden = true;
    geo.hidden = false;
    renderMainGeo();
    return;
  }
  geo.hidden = true;
  world.hidden = false;
  if (floor.plan_url) {
    image.src = `${floor.plan_url}?v=${Date.now()}`;
    image.hidden = false;
    empty.hidden = true;
  } else {
    image.hidden = true;
    empty.hidden = false;
  }
}

function applyMapTransform() {
  const world = $("#planWorld");
  if (world) world.style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
  const label = $("#zoomLabel");
  if (label) label.textContent = `${Math.round(state.zoom * 100)}%`;
}

function setMapZoom(nextZoom, anchorX, anchorY) {
  const stage = $("#planStage");
  if (!stage) return;
  const rect = stage.getBoundingClientRect();
  const px = anchorX ?? rect.width / 2;
  const py = anchorY ?? rect.height / 2;
  const previous = state.zoom;
  const clamped = Math.max(0.5, Math.min(10, nextZoom));
  if (Math.abs(clamped - previous) < 0.001) return;
  state.panX = px - (px - state.panX) * (clamped / previous);
  state.panY = py - (py - state.panY) * (clamped / previous);
  state.zoom = clamped;
  applyMapTransform();
}

function resetMapView() {
  state.zoom = 1;
  state.panX = 0;
  state.panY = 0;
  applyMapTransform();
}

function panMap(dx, dy) {
  const stage = $("#planStage");
  if (!stage) return;
  const rect = stage.getBoundingClientRect();
  state.panX += dx * rect.width;
  state.panY += dy * rect.height;
  applyMapTransform();
}

function recentAlarm(cameraId) {
  return (state.data.floor.alarms || []).some((a) => Number(a.camera_id) === Number(cameraId) && a.status === "active");
}

function planPoint(event) {
  const stage = $("#planStage");
  const rect = stage.getBoundingClientRect();
  const box = planBounds();
  const x = ((event.clientX - rect.left - box.x) / box.w) * 100;
  const y = ((event.clientY - rect.top - box.y) / box.h) * 100;
  return { x: Math.max(0, Math.min(100, x)), y: Math.max(0, Math.min(100, y)) };
}

function setMarkerGeometry(marker, cam) {
  const angle = normAngle(cam.angle);
  const handle = marker.querySelector(".rotate-handle");
  if (handle) handle.style.transform = `translate(-50%,-50%) rotate(${angle}deg) translateX(46px)`;
}

function planBounds() {
  const stage = $("#planStage");
  const img = $("#planImage");
  const w = stage.clientWidth || 1, h = stage.clientHeight || 1;
  if (!img || !img.naturalWidth || !img.naturalHeight) return { x: 0, y: 0, w, h };
  const scale = Math.min(w / img.naturalWidth, h / img.naturalHeight);
  const pw = img.naturalWidth * scale, ph = img.naturalHeight * scale;
  return { x: (w - pw) / 2, y: (h - ph) / 2, w: pw, h: ph };
}

function cameraOutside(cam) {
  const stage = $("#planStage");
  const w = stage.clientWidth || 1, h = stage.clientHeight || 1;
  const box = planBounds();
  const cx = box.x + (Number(cam.x) / 100) * box.w;
  const cy = box.y + (Number(cam.y) / 100) * box.h;
  const angle = normAngle(cam.angle);
  const fov = Math.max(10, Math.min(180, Number(cam.fov) || 70));
  const radius = Math.max(5, Math.min(100, Number(cam.view_range) || 35)) / 100 * Math.min(box.w, box.h);
  for (let i = 0; i <= 24; i++) {
    const a = (angle - fov / 2 + (fov * i) / 24) * Math.PI / 180;
    const x = cx + Math.cos(a) * radius, y = cy + Math.sin(a) * radius;
    if (x < box.x || x > box.x + box.w || y < box.y || y > box.y + box.h) return true;
  }
  return false;
}

function wallSegments() {
  const walls = state.data?.floor?.walls || [];
  return walls.map((w) => w.map(Number)).filter((w) => w.length === 4);
}

function rayWallDistance(ox, oy, dx, dy, walls) {
  let best = Infinity;
  for (const [x1, y1, x2, y2] of walls) {
    const sx = x2 - x1, sy = y2 - y1;
    const den = dx * sy - dy * sx;
    if (Math.abs(den) < 1e-9) continue;
    const t = ((x1 - ox) * sy - (y1 - oy) * sx) / den;
    const u = ((x1 - ox) * dy - (y1 - oy) * dx) / den;
    if (t > 0.5 && u >= 0 && u <= 1) best = Math.min(best, t);
  }
  return best;
}

function boundaryDistance(ox, oy, dx, dy, box) {
  let best = Infinity;
  if (dx > 0) best = Math.min(best, (box.x + box.w - ox) / dx);
  if (dx < 0) best = Math.min(best, (box.x - ox) / dx);
  if (dy > 0) best = Math.min(best, (box.y + box.h - oy) / dy);
  if (dy < 0) best = Math.min(best, (box.y - oy) / dy);
  return best > 0 ? best : 0;
}

function cameraDeadReason(cam) {
  const stage = $("#planStage");
  const w = stage.clientWidth || 1, h = stage.clientHeight || 1;
  const box = planBounds();
  const cx = (Number(cam.x) / 100) * w, cy = (Number(cam.y) / 100) * h;
  const angle = normAngle(cam.angle);
  const fov = Math.max(10, Math.min(180, Number(cam.fov) || 70));
  const radius = Math.max(5, Math.min(100, Number(cam.view_range) || 35)) / 100 * Math.min(box.w, box.h);
  const walls = wallSegments();
  for (let i = 0; i <= 48; i++) {
    const a = (angle - fov / 2 + (fov * i) / 48) * Math.PI / 180;
    const dx = Math.cos(a), dy = Math.sin(a);
    const edge = boundaryDistance(cx, cy, dx, dy, box);
    const wall = rayWallDistance(cx, cy, dx, dy, walls);
    if (wall < Math.min(radius, edge) - 0.5) return "wall";
    if (edge < radius - 0.5) return "edge";
  }
  return "";
}

function renderCoverage() {
  const svg = $("#coverage");
  const stage = $("#planStage");
  if (!svg || !stage || !state.data) return;
  const w = stage.clientWidth, h = stage.clientHeight;
  if (!w || !h) { svg.innerHTML = ""; return; }
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.innerHTML = "";
  const box = planBounds();
  const planClip = document.createElementNS("http://www.w3.org/2000/svg", "clipPath");
  planClip.setAttribute("id", "plan-clip");
  const clipRect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  clipRect.setAttribute("x", box.x); clipRect.setAttribute("y", box.y);
  clipRect.setAttribute("width", box.w); clipRect.setAttribute("height", box.h);
  planClip.appendChild(clipRect);
  const defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
  defs.appendChild(planClip); svg.appendChild(defs);
  const gridGroup = document.createElementNS("http://www.w3.org/2000/svg", "g");
  gridGroup.setAttribute("class", "plan-grid");
  const realWidth = Number(state.data.floor?.real_width_m) || 0;
  if (realWidth > 0) {
    const metersPerPx = realWidth / box.w;
    const stepMeters = 1;
    const stepPx = stepMeters / metersPerPx;
    for (let x = box.x; x <= box.x + box.w; x += stepPx) {
      const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
      line.setAttribute("x1", x); line.setAttribute("y1", box.y);
      line.setAttribute("x2", x); line.setAttribute("y2", box.y + box.h);
      line.setAttribute("class", "plan-grid-line");
      gridGroup.appendChild(line);
    }
    for (let y = box.y; y <= box.y + box.h; y += stepPx) {
      const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
      line.setAttribute("x1", box.x); line.setAttribute("y1", y);
      line.setAttribute("x2", box.x + box.w); line.setAttribute("y2", y);
      line.setAttribute("class", "plan-grid-line");
      gridGroup.appendChild(line);
    }
    gridGroup.setAttribute("data-step", String(stepMeters));
    const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
    label.setAttribute("x", box.x + 8);
    label.setAttribute("y", box.y + 18);
    label.setAttribute("class", "plan-grid-label");
    label.textContent = "1 клетка = 1 м";
    gridGroup.appendChild(label);
  }
  svg.appendChild(gridGroup);
  const group = document.createElementNS("http://www.w3.org/2000/svg", "g");
  group.setAttribute("clip-path", "url(#plan-clip)");
  svg.appendChild(group);
  const walls = wallSegments();
  const wallsPx = walls.map(([x1, y1, x2, y2]) => [box.x + x1 / 100 * box.w, box.y + y1 / 100 * box.h, box.x + x2 / 100 * box.w, box.y + y2 / 100 * box.h]);
  const cams = state.data.floor.cameras || [];
  for (const cam of cams) {
    const cx = box.x + (Number(cam.x) / 100) * box.w;
    const cy = box.y + (Number(cam.y) / 100) * box.h;
    const angle = normAngle(cam.angle);
    const fov = Math.max(10, Math.min(180, Number(cam.fov) || 70));
    const radius = Math.max(5, Math.min(100, Number(cam.view_range) || 35)) / 100 * Math.min(box.w, box.h);
    const visible = [[cx, cy]];
    const full = [[cx, cy]];
    const steps = 64;
    for (let i = 0; i <= steps; i++) {
      const a = (angle - fov / 2 + (fov * i) / steps) * Math.PI / 180;
      const dx = Math.cos(a), dy = Math.sin(a);
      const edge = boundaryDistance(cx, cy, dx, dy, box);
      const wall = rayWallDistance(cx, cy, dx, dy, wallsPx);
      const outer = Math.max(1, Math.min(radius, edge));
      const hit = Math.min(outer, wall);
      visible.push([cx + dx * hit, cy + dy * hit]);
      full.push([cx + dx * outer, cy + dy * outer]);
    }
    const d = "M " + visible.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ") + " Z";
    const dFull = "M " + full.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ") + " Z";
    const blindPath = document.createElementNS("http://www.w3.org/2000/svg", "path");
    blindPath.setAttribute("d", dFull);
    blindPath.setAttribute("class", "cone-blind");
    const mask = document.createElementNS("http://www.w3.org/2000/svg", "mask");
    mask.setAttribute("id", "blind-mask-" + cam.id);
    mask.setAttribute("maskUnits", "userSpaceOnUse");
    mask.setAttribute("x", "0"); mask.setAttribute("y", "0");
    mask.setAttribute("width", String(w)); mask.setAttribute("height", String(h));
    const maskWhite = document.createElementNS("http://www.w3.org/2000/svg", "path");
    maskWhite.setAttribute("d", dFull);
    maskWhite.setAttribute("fill", "#fff");
    const maskBlack = document.createElementNS("http://www.w3.org/2000/svg", "path");
    maskBlack.setAttribute("d", d);
    maskBlack.setAttribute("fill", "#000");
    mask.appendChild(maskWhite);
    mask.appendChild(maskBlack);
    defs.appendChild(mask);
    blindPath.setAttribute("mask", "url(#blind-mask-" + cam.id + ")");
    group.appendChild(blindPath);
    const gradient = document.createElementNS("http://www.w3.org/2000/svg", "radialGradient");
    gradient.setAttribute("id", "cone-grad-" + cam.id);
    gradient.setAttribute("gradientUnits", "userSpaceOnUse");
    gradient.setAttribute("cx", cx); gradient.setAttribute("cy", cy);
    gradient.setAttribute("r", Math.max(radius, 1));
    const stops = [[0, 0.42], [0.55, 0.22], [1, 0.02]];
    for (const [offset, opacity] of stops) {
      const stop = document.createElementNS("http://www.w3.org/2000/svg", "stop");
      stop.setAttribute("offset", String(offset));
      stop.setAttribute("stop-color", "#49c6d4");
      stop.setAttribute("stop-opacity", String(opacity));
      gradient.appendChild(stop);
    }
    defs.appendChild(gradient);
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", d);
    path.style.fill = "url(#cone-grad-" + cam.id + ")";
    const coneClasses = ["cone-path"];
    if (String(cam.id) === String(state.selectedId)) coneClasses.push("selected");
    if (String(cam.id) === String(state.highlightCameraId)) coneClasses.push("event-zone");
    path.setAttribute("class", coneClasses.join(" "));
    path.addEventListener("click", (event) => { event.stopPropagation(); openCameraJournal(cam.id); });
    group.appendChild(path);
  }
  for (const [x1, y1, x2, y2] of wallsPx) {
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", x1); line.setAttribute("y1", y1);
    line.setAttribute("x2", x2); line.setAttribute("y2", y2);
    line.setAttribute("class", "wall-line");
    group.appendChild(line);
  }
  if (state.wallPreview && state.wallStart) {
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", state.wallStart[0] / 100 * w);
    line.setAttribute("y1", state.wallStart[1] / 100 * h);
    line.setAttribute("x2", state.wallPreview[0] / 100 * w);
    line.setAttribute("y2", state.wallPreview[1] / 100 * h);
    line.setAttribute("class", "wall-preview");
    group.appendChild(line);
  }
}

function syncViewLayers() {
  const layer = $("#markers");
  const box = planBounds();
  if (!layer) return;
  layer.style.left = box.x + "px";
  layer.style.top = box.y + "px";
  layer.style.width = box.w + "px";
  layer.style.height = box.h + "px";
  layer.style.right = "auto";
  layer.style.bottom = "auto";
}

function renderMarkers() {
  const layer = $("#markers");
  syncViewLayers();
  layer.innerHTML = "";
  for (const cam of state.data.floor.cameras) {
    const marker = document.createElement("div");
    marker.className = `marker${(cam.effective_armed ?? cam.armed) ? " armed" : ""}${(cam.effective_armed ?? cam.armed) && recentAlarm(cam.id) ? " alarm" : ""}`;
    marker.style.left = `${cam.x}%`;
    marker.style.top = `${cam.y}%`;
    marker.title = `${cam.name} · ${cam.camera_ref}`;
    marker.dataset.cameraId = String(cam.id);
    marker.tabIndex = 0;
    marker.setAttribute("role", "button");
    const cutoff = Date.now() / 1000 - 15 * 60;
    const effectivelyArmed = cam.effective_armed ?? cam.armed;
    const unread = effectivelyArmed ? (state.data.floor.events || []).filter((e) => Number(e.camera_id) === Number(cam.id) && Number(e.ts) >= cutoff).length : 0;
    marker.innerHTML = `<span class="camera-dot"></span><span class="camera-label">${esc(cam.name)}</span>${unread ? `<button type="button" class="camera-events" data-camera-events="${cam.id}" title="События на охране: ${unread}">${unread}</button>` : ""}`;
    setMarkerGeometry(marker, cam);
    const badge = marker.querySelector(".camera-events");
    if (badge) badge.addEventListener("click", (event) => { event.stopPropagation(); openCameraJournal(cam.id); });
    marker.addEventListener("click", (event) => {
      if (event.target.closest(".camera-events")) return;
      openCameraView(cam);
    });
    marker.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); openCameraView(cam); }
    });
    layer.appendChild(marker);
  }
  const zoneRows = state.data.floor.zones || [];
  const armedCount = zoneRows.filter((z) => z.effective_armed ?? z.armed).length;
  const totalCount = zoneRows.length;
  const alarms = (state.data.floor.alarms || []).length;
  $("#guardSummary").textContent = `Зон на охране: ${armedCount}/${totalCount} · тревог: ${alarms}`;
  renderCoverage();
  hideEditor();
}

let previewPlayer = null;

function closePreview() {
  const box = $("#cePreview"), video = $("#cePlayer"), error = $("#cePlayerError");
  if (previewPlayer) { try { previewPlayer.close(); } catch (e) {} previewPlayer = null; }
  if (video) { try { video.srcObject = null; } catch (e) {} }
  if (error) { error.textContent = ""; error.classList.remove("show"); }
  if (box) box.hidden = true;
}

function selectCamera(cam, silent = false) {
  const changed = state.selectedId !== String(cam.id);
  state.selectedId = String(cam.id);
  if (changed) closePreview();
  document.querySelectorAll(".marker").forEach((node) => {
    node.classList.toggle("selected", node.dataset.cameraId === String(cam.id));
  });
  const editor = $("#cameraEditor");
  editor.hidden = false;
  $("#ceName").textContent = cam.name;
  $("#ceAngle").value = Math.round(normAngle(cam.angle));
  $("#ceFov").value = Math.round(cam.fov || 70);
  $("#ceRange").value = Math.round(cam.view_range || 35);
  if (cam.stream_url) $("#ceStream").textContent = "Поток";
  const armBtn = $("#ceArm");
  if (armBtn) {
    const zone = (state.data?.floor?.zones || []).find((z) => String(z.id) === String(cam.zone_id));
    const effective = cam.effective_armed ?? cam.armed;
    const scheduled = zone ? !!zone.schedule_enabled : !!cam.guard_schedule_enabled;
    armBtn.textContent = scheduled
      ? `По расписанию: ${effective ? "на охране" : "снята"}`
      : (effective ? "Снять с охраны" : "Взять на охрану");
    armBtn.classList.toggle("disarm", !!effective);
    armBtn.disabled = scheduled;
  }
  ["#ceAngle", "#ceFov", "#ceRange"].forEach((id) => { const el = $(id); if (el) el.disabled = READ_ONLY; });
  updateEditorLabels(cam);
  refreshRangeMeters();
  renderCoverage();
  if (!silent) setStatus(`Камера «${cam.name}»: настрой направление, сектор и дальность, затем сохрани.`);
}

function refreshRangeMeters() {
  const el = $("#ceRangeMeters");
  if (!el) return;
  const floor = state.data?.floor;
  const realWidth = Number(floor?.real_width_m) || 0;
  if (!realWidth) { el.textContent = ""; return; }
  const planWidth = Number(floor?.plan_width) || 0;
  const planHeight = Number(floor?.plan_height) || 0;
  const heightMeters = planWidth ? realWidth * planHeight / planWidth : realWidth;
  const minMeters = Math.min(realWidth, heightMeters);
  const slider = $("#ceRange");
  const percent = Number(slider?.value) || 35;
  el.textContent = "≈ " + Math.round(percent / 100 * minMeters) + " м";
}

function updateEditorLabels(cam) {
  $("#ceAngleOut").textContent = `${Math.round(normAngle(cam.angle))}°`;
  $("#ceFovOut").textContent = `${Math.round(cam.fov || 70)}°`;
  const rangeMeters = cameraRangeMeters(cam);
$("#ceRangeOut").textContent = `${Math.round(cam.view_range || 35)}%` + (rangeMeters ? ` ≈ ${Math.round(rangeMeters)} м` : "");
  const reason = cameraDeadReason(cam);
  $("#ceDead").hidden = !reason;
  $("#ceDead").textContent = reason === "wall"
    ? "⚠ Сектор перекрыт стеной — участок за стеной мёртвый."
    : "⚠ Сектор выходит за границы плана — часть зоны мёртвая.";
}

function hideEditor() {
  closePreview();
  const editor = $("#cameraEditor");
  if (editor) editor.hidden = true;
  const dead = $("#ceDead");
  if (dead) dead.hidden = true;
  state.selectedId = null;
  document.querySelectorAll(".marker.selected").forEach((node) => node.classList.remove("selected"));
}

// ---------------------------------------------------------------------
// Просмотр камеры с карты: видео + PTZ в модальном окне.
// ---------------------------------------------------------------------
let cameraViewPlayer = null;
let cameraViewCamera = null;
let cameraViewCaps = {};
let cameraViewCap = null;

function setCameraViewStatus(text) {
  const el = $("#cameraViewPtzStatus");
  if (el) el.textContent = text || "";
}

function updateCameraViewInvert() {
  const btn = $("#cameraViewInvert");
  if (!btn) return;
  const on = !!(cameraViewCap && cameraViewCap.invert);
  btn.classList.toggle("active", on);
  btn.textContent = "Инверсия: " + (on ? "вкл" : "выкл");
}

function closeCameraView() {
  if (cameraViewPlayer) {
    try { cameraViewPlayer.close(); } catch (e) {}
    cameraViewPlayer = null;
  }
  const video = $("#cameraViewVideo");
  if (video) video.srcObject = null;
  const overlay = $("#cameraViewOverlay");
  if (overlay) overlay.hidden = true;
  cameraViewCamera = null;
  cameraViewCap = null;
}

async function openCameraView(cam) {
  const overlay = $("#cameraViewOverlay");
  const video = $("#cameraViewVideo");
  const error = $("#cameraViewError");
  const ptz = $("#cameraViewPtz");
  if (!overlay || !video || !error) return;
  closeCameraView();
  cameraViewCamera = cam;
  cameraViewCap = null;
  $("#cameraViewName").textContent = cam.name || "Камера";
  $("#cameraViewMeta").textContent = [cam.building_name, cam.floor_name, cam.zone_name].filter(Boolean).join(" · ");
  error.hidden = true;
  error.textContent = "";
  if (ptz) ptz.hidden = true;
  setCameraViewStatus("");
  overlay.hidden = false;

  try {
    const response = await fetch("/api/ptz/capabilities?refresh=1", { headers: { Accept: "application/json" } });
    if (response.ok) {
      const data = await response.json();
      cameraViewCaps = data.cameras || {};
      cameraViewCap = cameraViewCaps[String(cam.camera_ref || cam.id)] || null;
    }
  } catch (e) { cameraViewCaps = {}; }
  if (cameraViewCap && ptz) {
    ptz.hidden = false;
    updateCameraViewInvert();
  }

  if (!cam.stream_url || !window.VHSWhep) {
    error.hidden = false;
    error.textContent = cam.stream_url ? "WHEP-клиент не загружен" : "Для камеры не назначен поток";
    return;
  }
  try {
    cameraViewPlayer = await window.VHSWhep.connect(video, cam.stream_url, {
      onState(state) { if (state === "playing") error.hidden = true; },
    });
  } catch (exc) {
    error.hidden = false;
    error.textContent = "Поток недоступен: " + exc.message;
  }
}

async function sendCameraViewPtz(action, payload) {
  if (!cameraViewCamera) return;
  const id = String(cameraViewCamera.camera_ref || cameraViewCamera.id);
  setCameraViewStatus("команда...");
  try {
    const response = await fetch(`/api/ptz/${encodeURIComponent(id)}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": window.CSRF_TOKEN || "" },
      body: JSON.stringify(payload || {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.ok === false) throw new Error(data.error || ("HTTP " + response.status));
    setCameraViewStatus("выполнено");
  } catch (exc) {
    setCameraViewStatus("ошибка: " + exc.message);
  }
}

function syncSelectedMarker(cam) {
  const marker = document.querySelector(`.marker[data-camera-id="${cam.id}"]`);
  if (marker) setMarkerGeometry(marker, cam);
  updateEditorLabels(cam);
  renderCoverage();
}

function bindRotate(marker, cam) {
  if (READ_ONLY) return;
  const handle = marker.querySelector(".rotate-handle");
  let rotating = false;
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    event.stopPropagation();
    rotating = true;
    marker.classList.add("rotating");
    handle.setPointerCapture(event.pointerId);
    const move = (ev) => {
      if (!rotating) return;
      const stage = $("#planStage").getBoundingClientRect();
      const cx = stage.left + state.panX + (cam.x / 100) * stage.width * state.zoom;
      const cy = stage.top + state.panY + (cam.y / 100) * stage.height * state.zoom;
      cam.angle = normAngle(Math.atan2(ev.clientY - cy, ev.clientX - cx) * 180 / Math.PI);
      syncSelectedMarker(cam);
    };
    const up = async () => {
      if (!rotating) return;
      rotating = false;
      marker.classList.remove("rotating");
      handle.removeEventListener("pointermove", move);
      try {
        await saveCamera(cam);
        setStatus(`Камера «${cam.name}» повернута: ${Math.round(cam.angle)}°.`);
      } catch (error) { setStatus(`Не удалось сохранить поворот: ${error.message}`); }
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up, { once: true });
    handle.addEventListener("pointercancel", up, { once: true });
  });
}

function bindDrag(marker, cam) {
  if (READ_ONLY) return;
  let dragging = false, moved = false;
  marker.addEventListener("pointerdown", (event) => {
    if (event.altKey || event.target.closest(".rotate-handle") || event.button !== 0) return;
    event.preventDefault();
    dragging = true; moved = false;
    marker.setPointerCapture(event.pointerId);
    marker.classList.add("dragging");
  });
  marker.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const [x, y] = stagePoint(event);
    marker.style.left = `${x}%`; marker.style.top = `${y}%`;
    cam.x = x; cam.y = y; moved = true;
    renderCoverage();
  });
  marker.addEventListener("pointerup", async () => {
    if (!dragging) return;
    dragging = false; marker.classList.remove("dragging");
    if (!moved) return;
    marker.dataset.dragged = "1";
    try {
      await saveCamera(cam);
      setStatus(`Камера «${cam.name}» перемещена.`);
    } catch (error) { setStatus(`Не удалось сохранить: ${error.message}`); }
  });
}

async function saveCamera(cam) {
  await api(`/api/cameras/${cam.id}/position`, {
    method: "POST",
    body: JSON.stringify({ x: cam.x, y: cam.y, angle: cam.angle, fov: cam.fov, view_range: cam.view_range }),
  });
}

function ts(value) {
  return new Date(Number(value) * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}

const WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"];

function currentZone(cam) {
  return (state.data?.floor?.zones || []).find((z) => String(z.id) === String(cam?.zone_id));
}

function openSchedule(cam) {
  if (READ_ONLY || !cam) return;
  const zone = currentZone(cam);
  if (!zone) { setStatus("Для камеры не назначена зона."); return; }
  state.scheduleCameraId = cam.id;
  $("#scheduleEnabled").checked = !!zone.schedule_enabled;
  const rules = Object.fromEntries((zone.schedule || []).map((r) => [Number(r.weekday), r]));
  $("#scheduleRows").innerHTML = WEEKDAYS.map((name, index) => {
    const day = index + 1;
    const rule = rules[day] || {};
    return `<tr><td><label><input type="checkbox" data-day-enabled="${day}" ${rule.id || rule.arm_time ? "checked" : ""}>${name}</label></td>
      <td><input type="time" data-arm="${day}" value="${esc(rule.arm_time || "20:00")}"></td>
      <td><input type="time" data-disarm="${day}" value="${esc(rule.disarm_time || "08:00")}"></td></tr>`;
  }).join("");
  $("#holidayMode").value = zone.holiday_mode || "weekday";
  $("#holidayArm").value = zone.holiday_arm_time || "20:00";
  $("#holidayDisarm").value = zone.holiday_disarm_time || "08:00";
  $("#weekendArm").value = zone.weekend_arm_time || "20:00";
  $("#weekendDisarm").value = zone.weekend_disarm_time || "08:00";
  toggleHolidayInputs();
  document.querySelectorAll("#alarmTypeChecks input").forEach((input) => {
    input.checked = (cam.alarm_types || ["person", "vehicle", "plate"]).includes(input.value);
  });
  $("#scheduleModal").hidden = false;
}

function toggleHolidayInputs() {
  const mode = $("#holidayMode").value;
  $("#holidayTimes").hidden = mode !== "custom";
  $("#weekendTimes").hidden = mode !== "weekend";
}

async function saveSchedule() {
  const cam = currentCamera(); if (!cam) return;
  const zone = currentZone(cam);
  if (!zone) { setStatus("Для камеры не назначена зона."); return; }
  const rules = WEEKDAYS.map((_, index) => {
    const day = index + 1;
    return {
      weekday: day,
      enabled: $(`[data-day-enabled="${day}"]`).checked,
      arm_time: $(`[data-arm="${day}"]`).value,
      disarm_time: $(`[data-disarm="${day}"]`).value,
    };
  }).filter((r) => r.enabled);
  const alarm_types = [...document.querySelectorAll("#alarmTypeChecks input:checked")].map((i) => i.value);
  try {
    await api(`/api/cameras/${cam.id}/schedule`, {
      method: "POST",
      body: JSON.stringify({ enabled: false, rules: [], alarm_types }),
    });
    await api(`/api/zones/${zone.id}/schedule`, {
      method: "POST",
      body: JSON.stringify({
        enabled: $("#scheduleEnabled").checked, rules,
        holiday_mode: $("#holidayMode").value,
        holiday_arm_time: $("#holidayArm").value,
        holiday_disarm_time: $("#holidayDisarm").value,
        weekend_arm_time: $("#weekendArm").value,
        weekend_disarm_time: $("#weekendDisarm").value,
      }),
    });
    $("#scheduleModal").hidden = true;
    await loadState(state.floorId);
    setStatus("Расписание зоны сохранено.");
  } catch (error) { setStatus(`Ошибка расписания: ${error.message}`); }
}

function closeSchedule() { $("#scheduleModal").hidden = true; }

function applySnapshotZoom() {
  const image = $("#snapshotImage");
  if (!image) return;
  image.style.transform = `scale(${state.snapshotZoom})`;
  image.style.cursor = state.snapshotZoom > 1 ? "zoom-out" : "zoom-in";
}

function openClip(eventId) {
  const modal = document.getElementById("clipModal");
  const video = document.getElementById("clipVideo");
  const error = document.getElementById("clipError");
  if (!modal || !video) return;
  const src = "/api/events/" + eventId + "/clip?v=" + Date.now();
  error.hidden = true;
  video.pause();
  video.removeAttribute("src");
  video.load();
  video.src = src;
  const open = document.getElementById("clipOpen");
  if (open) open.href = src;
  const download = document.getElementById("clipDownload");
  if (download) download.onclick = () => { window.location.href = src; };
  video.onerror = () => {
    error.hidden = false;
    error.textContent = "Клип ещё записывается или недоступен. Проверьте архив Viewer.";
  };
  modal.hidden = false;
  video.play().catch(() => {});
}

function closeClip() {
  const modal = document.getElementById("clipModal");
  const video = document.getElementById("clipVideo");
  if (video) { video.pause(); video.removeAttribute("src"); video.load(); }
  if (modal) modal.hidden = true;
}

document.getElementById("clipClose")?.addEventListener("click", closeClip);
document.getElementById("clipModal")?.addEventListener("click", (event) => {
  if (event.target.id === "clipModal") closeClip();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeClip();
});

function openSnapshot(eventId) {
  const event = (state.data?.floor?.events || []).find((e) => String(e.id) === String(eventId));
  if (!event?.snapshot_endpoint) { setStatus("У события нет снепшота."); return; }
  const image = $("#snapshotImage"), error = $("#snapshotError");
  const src = `${event.snapshot_endpoint}?v=${Date.now()}`;
  error.hidden = true;
  $("#snapshotCaption").textContent = `${event.title} · ${ts(event.ts)}`;
  image.onerror = () => { error.hidden = false; error.textContent = "Не удалось загрузить снепшот из Viewer."; };
  image.src = src;
  $("#snapshotDownload").href = src;
  $("#snapshotOpen").href = src;
  state.snapshotZoom = 1;
  applySnapshotZoom();
  $("#snapshotModal").hidden = false;
}

$("#snapshotZoomIn")?.addEventListener("click", () => { state.snapshotZoom = Math.min(6, state.snapshotZoom * 1.3); applySnapshotZoom(); });
$("#snapshotZoomOut")?.addEventListener("click", () => { state.snapshotZoom = Math.max(0.4, state.snapshotZoom / 1.3); applySnapshotZoom(); });
$("#snapshotZoomReset")?.addEventListener("click", () => { state.snapshotZoom = 1; applySnapshotZoom(); });
$("#snapshotImage")?.addEventListener("click", () => {
  state.snapshotZoom = state.snapshotZoom > 1 ? 1 : 2;
  applySnapshotZoom();
});
$("#snapshotImage")?.addEventListener("wheel", (event) => {
  event.preventDefault();
  state.snapshotZoom = Math.max(0.4, Math.min(6, state.snapshotZoom * (event.deltaY < 0 ? 1.15 : 0.87)));
  applySnapshotZoom();
}, { passive: false });

function closeSnapshot() {
  $("#snapshotModal").hidden = true;
  $("#snapshotImage").src = "";
}

function renderEventMarkers() {
  const layer = $("#eventMarkers");
  if (layer) layer.innerHTML = "";
}

function openCameraJournal(cameraId) {
  const cam = (state.data?.floor?.cameras || []).find((c) => String(c.id) === String(cameraId));
  if (!cam) return;
  state.cameraFilter = String(cameraId);
  state.selectedEventId = null;
  selectCamera(cam, true);
  $("#eventFilterBar").hidden = false;
  $("#eventFilterName").textContent = `Камера: ${cam.name}`;
  $("#eventList").scrollTop = 0;
  renderEvents();
  setStatus(`Журнал камеры «${cam.name}».`);
}

function clearCameraFilter() {
  state.cameraFilter = null;
  $("#eventFilterBar").hidden = true;
  renderEvents();
}

function selectEvent(eventId) {
  state.selectedEventId = String(eventId);
  const event = (state.data?.floor?.events || []).find((e) => String(e.id) === String(eventId));
  if (event?.camera_id) {
    const camera = (state.data.floor.cameras || []).find((c) => Number(c.id) === Number(event.camera_id));
    if (camera) selectCamera(camera, true);
  }
  renderEvents();
  const node = document.querySelector(`.event[data-event-id="${eventId}"]`);
  if (node) node.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function renderEvents() {
  const allEvents = state.data.floor.events || [];
  const type = state.eventType;
  const events = allEvents.filter((e) => {
    if (state.cameraFilter && String(e.camera_id) !== String(state.cameraFilter)) return false;
    if (!type) return true;
    const category = String(e.object_class || e.event_type || "").toLowerCase();
    if (type === "other") return !["person", "vehicle", "plate", "animal"].includes(category);
    return category === type;
  });
  const list = $("#eventList");
  $("#eventCount").textContent = events.length;
  if (state.cameraFilter) {
    const cam = (state.data.floor.cameras || []).find((c) => String(c.id) === String(state.cameraFilter));
    if (!cam) { state.cameraFilter = null; return renderEvents(); }
    $("#eventFilterBar").hidden = false;
    $("#eventFilterName").textContent = `Камера: ${cam.name}`;
  } else {
    $("#eventFilterBar").hidden = true;
  }
  if (!events.length) {
    state.selectedEventId = null;
    list.innerHTML = `<p class="muted">${state.cameraFilter ? "В зоне этой камеры событий нет." : "Событий нет. Нажмите «Обновить события»."}</p>`;
    renderEventMarkers();
    return;
  }
  if (state.selectedEventId && !events.some((e) => String(e.id) === String(state.selectedEventId))) {
    state.selectedEventId = null;
  }
  const previousScroll = list.scrollTop;
  const groups = new Map();
  for (const event of events) {
    const key = event.zone_name || "Без зоны";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(event);
  }
  const renderOne = (e) => {
    const camera = (state.data.floor.cameras || []).find((c) => Number(c.id) === Number(e.camera_id));
    const selected = String(e.id) === String(state.selectedEventId);
    const sourceLabel = e.source === "viewer" ? "Viewer" : (e.source === "streamer" ? "Streamer" : "");
    const sourceBadge = sourceLabel
      ? `<span class="event-source" style="font-size:10px;padding:1px 5px;border-radius:3px;background:${e.source === "viewer" ? "#1f4a32" : "#4a3a1f"};color:${e.source === "viewer" ? "#8fe0aa" : "#f0c27a"}">${sourceLabel}</span>`
      : "";
    const snapshot = e.snapshot_endpoint
      ? `<button type="button" class="snap" data-snapshot="${e.id}">Снепшот</button>`
      : (e.snapshot_url ? `<a href="${esc(e.snapshot_url)}" target="_blank" rel="noopener">Снимок</a>` : "");
    return `<article class="event${selected ? " selected" : ""}${e.alarm_id ? " alarm-event" : ((camera?.effective_armed ?? camera?.armed) ? " armed-event" : " unarmed-event")}" data-event-id="${e.id}" data-camera="${camera ? camera.id : ""}">
      <div class="event-head"><b>${esc(e.title)}</b>${sourceBadge}${e.alarm_id ? `<span class="alarm-badge">Тревога</span>` : ""}<time>${ts(e.ts)}</time></div>
      <p>${esc(e.camera_name || camera?.name || "Камера не привязана")}${camera ? ` · ${camera.armed ? "на охране" : "не на охране"}` : ""}${e.description ? ` · ${esc(e.description)}` : ""}</p>
      ${e.plate ? `<span class="plate">${esc(e.plate)}</span>` : ""}
      ${e.object_class ? `<span class="event-object">${esc(e.object_class)}${e.confidence ? " · " + Math.round(Number(e.confidence) * 100) + "%" : ""}</span>` : ""}
      <div class="event-actions">
        ${camera && state.data.streamer_url ? `<a href="${state.data.streamer_url}/player/${encodeURIComponent(camera.camera_ref)}" target="_blank" rel="noopener">Поток</a>` : ""}
        ${e.source === "viewer" ? `<button type="button" class="ghost" data-clip="${e.id}">Клип</button>` : ""}
        ${snapshot}
      </div>
    </article>`;
  };
  list.innerHTML = Array.from(groups.entries()).map(([zoneName, zoneEvents]) =>
    `<div class="event-group"><div class="event-group-head"><b>${esc(zoneName)}</b><span>${zoneEvents.length}</span></div>` +
    zoneEvents.map(renderOne).join("") + "</div>"
  ).join("");
  list.querySelectorAll(".event").forEach((node) => {
    node.addEventListener("click", (event) => {
      if (event.target.closest("button,a")) return;
      selectEvent(node.dataset.eventId);
    });
  });
  list.querySelectorAll("[data-clip]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      openClip(button.dataset.clip);
    });
  });
  list.querySelectorAll("[data-snapshot]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      openSnapshot(button.dataset.snapshot);
    });
  });
  list.scrollTop = previousScroll;
  renderEventMarkers();
  updateEventHighlight();
}

function updateEventHighlight() {
  const list = $("#eventList");
  if (!list) return;
  const nodes = [...list.querySelectorAll(".event")];
  if (!nodes.length) {
    state.highlightEventId = null;
    state.highlightCameraId = null;
    renderCoverage();
    return;
  }
  const listRect = list.getBoundingClientRect();
  let active = null, best = Infinity;
  for (const node of nodes) {
    const rect = node.getBoundingClientRect();
    if (rect.bottom < listRect.top || rect.top > listRect.bottom) continue;
    const distance = Math.abs(rect.top - listRect.top - 6);
    if (distance < best) { best = distance; active = node; }
  }
  if (!active) active = nodes[0];
  state.highlightEventId = active.dataset.eventId || null;
  const event = (state.data?.floor?.events || []).find((e) => String(e.id) === String(state.highlightEventId));
  state.highlightCameraId = event?.camera_id || null;
  nodes.forEach((node) => node.classList.toggle("active", node === active));
  document.querySelectorAll(".event-marker").forEach((marker) => {
    marker.classList.toggle("active", marker.dataset.eventId === String(state.highlightEventId));
  });
  document.querySelectorAll(".marker").forEach((marker) => {
    marker.classList.toggle("event-zone", marker.dataset.cameraId === String(state.highlightCameraId));
  });
  renderCoverage();
}

async function syncNow() {
  const button = $("#syncBtn");
  if (state.busy) return;
  state.busy = true; button.disabled = true; button.textContent = "Обновление…";
  try {
    const result = await api("/api/sync", { method: "POST", body: JSON.stringify({ floor_id: state.floorId }) });
    await loadState(state.floorId);
    $("#lastSync").textContent = `обновлено ${new Date().toLocaleTimeString("ru-RU")}`;
    setStatus(`Камер: ${result.cameras || 0} · событий Streamer: ${result.streamer_events || 0} · событий Viewer: ${result.viewer_events || 0}${(result.warnings || []).length ? ` · ${result.warnings.join("; ")}` : ""}`);
  } catch (error) { setStatus(`Ошибка синхронизации: ${error.message}`); }
  state.busy = false; button.disabled = false; button.textContent = "Обновить события";
}

$("#ceClose").addEventListener("click", hideEditor);
$("#ceAngle").addEventListener("input", () => {
  const cam = currentCamera(); if (!cam) return;
  cam.angle = normAngle($("#ceAngle").value); syncSelectedMarker(cam);
});
$("#ceFov").addEventListener("input", () => {
  const cam = currentCamera(); if (!cam) return;
  cam.fov = Number($("#ceFov").value); syncSelectedMarker(cam);
});
$("#ceAngle").addEventListener("change", async () => { const cam = currentCamera(); if (cam) { try { await saveCamera(cam); } catch (e) { setStatus(e.message); } } });
$("#ceFov").addEventListener("change", async () => { const cam = currentCamera(); if (cam) { try { await saveCamera(cam); } catch (e) { setStatus(e.message); } } });
$("#ceRange")?.addEventListener("input", refreshRangeMeters);
$("#ceRange").addEventListener("input", () => {
  const cam = currentCamera(); if (!cam) return;
  cam.view_range = Number($("#ceRange").value); syncSelectedMarker(cam);
});
$("#ceRange").addEventListener("change", async () => { const cam = currentCamera(); if (cam) { try { await saveCamera(cam); } catch (e) { setStatus(e.message); } } });
$("#ceSchedule").addEventListener("click", () => openSchedule(currentCamera()));
$("#scheduleClose").addEventListener("click", closeSchedule);
$("#scheduleCancel").addEventListener("click", closeSchedule);
$("#scheduleSave").addEventListener("click", saveSchedule);
$("#holidayMode").addEventListener("change", toggleHolidayInputs);

$("#ceArm").addEventListener("click", async () => {
  if (READ_ONLY) return;
  const cam = currentCamera(); if (!cam) return;
  const zone = currentZone(cam);
  const current = zone
    ? (zone.effective_armed ?? zone.armed)
    : (cam.effective_armed ?? cam.armed);
  const next = !current;
  try {
    await api(`/api/zones/${zone ? zone.id : cam.id}/arm`, { method: "POST", body: JSON.stringify({ armed: next }) });
    if (zone) zone.armed = next; else cam.armed = next;
    await loadState(state.floorId);
    setStatus(next
      ? `Зона «${zone ? zone.name : cam.name}» взята на охрану.`
      : `Зона «${zone ? zone.name : cam.name}» снята с охраны.`);
  } catch (error) { setStatus(`Ошибка охраны: ${error.message}`); }
});

$("#ceSave").addEventListener("click", async () => {
  const cam = currentCamera(); if (!cam) return;
  try { await saveCamera(cam); setStatus(`Сохранено: ${Math.round(cam.angle)}°, сектор ${Math.round(cam.fov)}°, дальность ${Math.round(cam.view_range)}%.`); }
  catch (error) { setStatus(`Ошибка сохранения: ${error.message}`); }
});
$("#ceStream").addEventListener("click", () => {
  const cam = currentCamera();
  if (!cam) return;
  if (!cam.stream_url) {
    if (!state.data.streamer_url) { setStatus("Поток недоступен: не задан STREAMER_URL."); return; }
    window.open(`${state.data.streamer_url}/player/${encodeURIComponent(cam.camera_ref)}`, "_blank", "noopener");
    return;
  }
  const box = $("#cePreview"), frame = $("#cePlayer");
  if (box.hidden) {
    const video = $("#cePlayer"), error = $("#cePlayerError");
    box.hidden = false;
    error.textContent = ""; error.classList.remove("show");
    setStatus(`Подключение к камере «${cam.name}»…`);
    if (!window.VHSWhep) {
      error.textContent = "WHEP-клиент не загружен"; error.classList.add("show");
      return;
    }
    window.VHSWhep.connect(video, cam.stream_url, {
      onState: (state) => {
        if (state === "playing" || state === "connected") setStatus(`Поток камеры «${cam.name}» открыт.`);
        if (state === "failed" || state === "disconnected") {
          error.textContent = "Поток отключился"; error.classList.add("show");
        }
      },
    }).then((player) => { previewPlayer = player; }).catch((err) => {
      error.textContent = "Поток: " + (err.message || err); error.classList.add("show");
      setStatus(`Ошибка потока: ${err.message || err}`);
    });
  } else {
    closePreview();
    setStatus("Поток скрыт.");
  }
});

function stagePoint(event) {
  const stage = $("#planStage");
  const rect = stage.getBoundingClientRect();
  const box = planBounds();
  const x = ((event.clientX - rect.left - state.panX) / state.zoom - box.x) / box.w;
  const y = ((event.clientY - rect.top - state.panY) / state.zoom - box.y) / box.h;
  return [
    Math.max(0, Math.min(100, x * 100)),
    Math.max(0, Math.min(100, y * 100)),
  ];
}

$("#zoomIn").addEventListener("click", () => setMapZoom(state.zoom * 1.25));
$("#zoomOut").addEventListener("click", () => setMapZoom(state.zoom / 1.25));
$("#zoomFit").addEventListener("click", resetMapView);
$("#panLeft").addEventListener("click", () => panMap(0.2, 0));
$("#panUp").addEventListener("click", () => panMap(0, 0.2));
$("#panDown").addEventListener("click", () => panMap(0, -0.2));
$("#panRight").addEventListener("click", () => panMap(-0.2, 0));

$("#planStage").addEventListener("wheel", (event) => {
  event.preventDefault();
  const rect = $("#planStage").getBoundingClientRect();
  const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
  setMapZoom(state.zoom * factor, event.clientX - rect.left, event.clientY - rect.top);
}, { passive: false });

$("#planStage").addEventListener("pointerdown", (event) => {
  const panButton = event.button === 1 || (event.button === 0 && event.altKey);
  if (!panButton || event.target.closest(".camera-editor")) return;
  event.preventDefault();
  state.panning = {
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    panX: state.panX,
    panY: state.panY,
  };
  $("#planStage").classList.add("panning");
  $("#planStage").setPointerCapture(event.pointerId);
});
$("#planStage").addEventListener("pointermove", (event) => {
  if (!state.panning || state.panning.pointerId !== event.pointerId) return;
  state.panX = state.panning.panX + event.clientX - state.panning.startX;
  state.panY = state.panning.panY + event.clientY - state.panning.startY;
  applyMapTransform();
});
$("#planStage").addEventListener("pointerup", (event) => {
  if (!state.panning || state.panning.pointerId !== event.pointerId) return;
  state.panning = null;
  $("#planStage").classList.remove("panning");
});
$("#planStage").addEventListener("pointercancel", () => {
  state.panning = null;
  $("#planStage").classList.remove("panning");
});

$("#wallBtn")?.addEventListener("click", () => {
  state.wallMode = !state.wallMode;
  $("#wallBtn").classList.toggle("active", state.wallMode);
  $("#planStage").classList.toggle("wall-mode", state.wallMode);
  setStatus(state.wallMode ? "Режим стен: протащи мышью по плану, чтобы добавить стену." : "Режим стен выключен.");
});
$("#wallClear")?.addEventListener("click", async () => {
  if (!state.data) return;
  try {
    await api(`/api/floors/${state.floorId}/walls`, { method: "POST", body: JSON.stringify({ walls: [] }) });
    state.data.floor.walls = [];
    renderCoverage();
    setStatus("Стены удалены.");
  } catch (error) { setStatus(`Ошибка: ${error.message}`); }
});
$("#planStage").addEventListener("pointerdown", (event) => {
  if (!state.wallMode || event.button !== 0 || event.altKey) return;
  if (event.target.closest(".marker") || event.target.closest(".camera-editor")) return;
  event.preventDefault();
  state.wallStart = stagePoint(event);
  state.wallPreview = state.wallStart;
  $("#planStage").setPointerCapture(event.pointerId);
});
$("#planStage").addEventListener("pointermove", (event) => {
  if (!state.wallStart) return;
  state.wallPreview = stagePoint(event);
  renderCoverage();
});
$("#planStage").addEventListener("pointerup", async (event) => {
  if (!state.wallStart) return;
  const start = state.wallStart;
  const end = stagePoint(event);
  state.wallStart = null; state.wallPreview = null;
  const length = Math.hypot(end[0] - start[0], end[1] - start[1]);
  if (length < 0.8) { renderCoverage(); return; }
  state.data.floor.walls = [...(state.data.floor.walls || []), [start[0], start[1], end[0], end[1]]];
  renderCoverage();
  try {
    await api(`/api/floors/${state.floorId}/walls`, {
      method: "POST",
      body: JSON.stringify({ walls: state.data.floor.walls }),
    });
    setStatus("Стена добавлена.");
  } catch (error) { setStatus(`Не удалось сохранить стену: ${error.message}`); }
});

function renderDiscovery(data) {
  const list = $("#discoveryList");
  if (!data.viewers || !data.viewers.length) {
    list.innerHTML = `<p class="muted">Viewer не найден в подсети ${esc(data.network || "")}. Проверь сеть или укажи подсеть вручную.</p>`;
    return;
  }
  list.innerHTML = data.viewers.map((s) => `
    <div class="discovery-item${s.url === data.current ? " current" : ""}">
      <div><b>${esc(s.url)}</b><br><span class="muted">VHS-Viewer${s.version ? ` v${esc(s.version)}` : ""}${s.url === data.current ? " · текущий" : ""}</span></div>
      <button type="button" class="ghost" data-use="${esc(s.url)}">${s.url === data.current ? "Выбран" : "Использовать"}</button>
    </div>`).join("");
}

async function discoverViewers() {
  const button = $("#discoveryRun");
  button.disabled = true; button.textContent = "Ищу…";
  $("#discoveryList").innerHTML = `<p class="muted">Сканирую локальную сеть…</p>`;
  try {
    const data = await api("/api/discovery/viewers", {
      method: "POST",
      body: JSON.stringify({ subnet: $("#discoverySubnet").value.trim() }),
    });
    renderDiscovery(data);
    setStatus(`Найдено Viewer: ${(data.viewers || []).length}`);
  } catch (error) {
    $("#discoveryList").innerHTML = `<p class="muted">Ошибка поиска: ${esc(error.message)}</p>`;
  }
  button.disabled = false; button.textContent = "Искать";
}

$("#discoverBtn")?.addEventListener("click", () => {
  $("#discovery").hidden = false;
  discoverViewers();
});
$("#discoveryClose").addEventListener("click", () => { $("#discovery").hidden = true; });
$("#discovery").addEventListener("click", (event) => {
  if (event.target === $("#discovery")) $("#discovery").hidden = true;
});
$("#discoveryRun").addEventListener("click", discoverViewers);
$("#discoveryList").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-use]");
  if (!button) return;
  button.disabled = true; button.textContent = "Подключаю…";
  try {
    await api("/api/discovery/use-viewer", { method: "POST", body: JSON.stringify({ url: button.dataset.use }) });
    $("#discovery").hidden = true;
    await loadState(state.floorId);
    await syncNow();
    setStatus(`Подключён Viewer: ${button.dataset.use}`);
  } catch (error) {
    setStatus(`Не удалось подключить Viewer: ${error.message}`);
    button.disabled = false; button.textContent = "Использовать";
  }
});

$("#clearEventFilter").addEventListener("click", clearCameraFilter);

$("#snapshotClose").addEventListener("click", closeSnapshot);
$("#snapshotModal").addEventListener("click", (event) => {
  if (event.target === $("#snapshotModal")) closeSnapshot();
});

$("#clearEvents").addEventListener("click", async () => {
  if (!state.floorId) return;
  if (!confirm("Очистить оперативный журнал текущего этажа? События будут удалены без возможности восстановления.")) return;
  try {
    const result = await api("/api/events/clear", {
      method: "POST",
      body: JSON.stringify({ floor_id: state.floorId }),
    });
    await loadState(state.floorId);
    setStatus(`Журнал очищен. Удалено событий: ${result.deleted || 0}.`);
  } catch (error) {
    setStatus(`Ошибка очистки: ${error.message}`);
  }
});

$("#eventList").addEventListener("scroll", () => {
  if (state.scrollRaf) return;
  state.scrollRaf = requestAnimationFrame(() => {
    state.scrollRaf = null;
    updateEventHighlight();
  });
});

$("#syncBtn").addEventListener("click", syncNow);
$("#planImage").addEventListener("load", renderCoverage);
window.addEventListener("resize", renderCoverage);
document.getElementById("cameraViewClose")?.addEventListener("click", closeCameraView);
document.getElementById("cameraViewOverlay")?.addEventListener("click", (event) => {
  if (event.target.id === "cameraViewOverlay") closeCameraView();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !document.getElementById("cameraViewOverlay")?.hidden) closeCameraView();
});
document.querySelectorAll("[data-cv-move]").forEach((button) => {
  button.addEventListener("click", () => {
    const [x, y] = String(button.dataset.cvMove || "0,0").split(",").map(Number);
    sendCameraViewPtz("move", { pan: x, tilt: -y, zoom: 0, duration: 0.35 });
  });
});
document.querySelectorAll("[data-cv-zoom]").forEach((button) => {
  button.addEventListener("click", () => sendCameraViewPtz("move", {
    pan: 0, tilt: 0, zoom: Number(button.dataset.cvZoom || 0), duration: 0.35,
  }));
});
document.querySelectorAll("[data-cv-home]").forEach((button) => {
  button.addEventListener("click", () => sendCameraViewPtz("home", {}));
});
document.getElementById("cameraViewStop")?.addEventListener("click", () => sendCameraViewPtz("stop", {}));
document.getElementById("cameraViewInvert")?.addEventListener("click", async () => {
  if (!cameraViewCap) return;
  const next = !cameraViewCap.invert;
  await sendCameraViewPtz("invert", { invert: next });
  cameraViewCap.invert = next;
  updateCameraViewInvert();
});

const initialFloorParam = new URLSearchParams(window.location.search).get("floor")
  || new URLSearchParams(window.location.search).get("floor_id");
loadState(initialFloorParam ? Number(initialFloorParam) : undefined);
setInterval(() => {
  if (!document.querySelector(".marker.dragging, .marker.rotating")) loadState(state.floorId);
}, 15000);


state.eventType = state.eventType || "";
const _eventTypeFilter = document.getElementById("eventTypeFilter");
if (_eventTypeFilter) {
  _eventTypeFilter.addEventListener("change", (event) => {
    state.eventType = event.target.value;
    renderEvents();
  });
}
