(function () {
  const state = { outOfZone: new Set(), editZoneId: null, editPreview: [], zoom: 1, panX: 0, panY: 0, panMode: false, gridEnabled: localStorage.getItem("vhsGridEnabled") !== "0", data: null, buildingId: null, floorId: null, search: "", draggingCamera: null, geoMap: null, geoLayer: null, geoSelected: null, floorSelected: null, drawMode: null, drawPoints: [], zones: [], footprints: [], footprintMode: false, footprintPoints: [] };
  const $ = (selector) => document.querySelector(selector);
  const CSRF = window.CSRF_TOKEN;

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  async function api(url, options = {}) {
    const headers = Object.assign({ "X-CSRF-Token": CSRF }, options.headers || {});
    if (options.body) headers["Content-Type"] = "application/json";
    const response = await fetch(url, { ...options, headers });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
    return payload;
  }

  function setStatus(text) { $("#setupStatus").textContent = text || ""; }

  function selectedBuilding() {
    return (state.data?.buildings || []).find((b) => String(b.id) === String(state.buildingId));
  }

  function isTerritory() {
    const building = selectedBuilding();
    if (building?.kind === "territory") return true;
    const floor = selectedFloor();
    if (!floor) return false;
    return Number(floor.level) === 0 || /территор/i.test(String(floor.name || ""));
  }

  function selectedFloor() {
    return (state.data?.floors || []).find((f) => String(f.id) === String(state.floorId));
  }

  function floorsForBuilding() {
    if (isTerritory()) {
      const floor = territoryFloor();
      return floor ? [floor] : [];
    }
    return (state.data?.floors || []).filter((f) => String(f.building_id) === String(state.buildingId));
  }

  function objectBuildings() {
    return (state.data?.buildings || []).filter((b) => b.kind !== "territory");
  }

  function setupBuildings() {
    const all = state.data?.buildings || [];
    return [...all.filter((b) => b.kind === "territory"), ...all.filter((b) => b.kind !== "territory")];
  }

  function territoryFloor() {
    const floors = state.data?.floors || [];
    return floors.find((f) => Number(f.level) === 0 && /территор/i.test(String(f.name || "")))
      || floors.find((f) => Number(f.level) === 0)
      || null;
  }

  function renderBuildingSelect() {
    const select = $("#setupBuilding");
    const buildings = setupBuildings();
    select.innerHTML = buildings.map((b) =>
      `<option value="${b.id}">${b.kind === "territory" ? "Территория · " : "Объект · "}${esc(b.name)}</option>`
    ).join("");
    if (!buildings.length) {
      select.innerHTML = '<option value="">Нет территорий и объектов</option>';
      state.buildingId = null;
      return;
    }
    if (!buildings.some((b) => String(b.id) === String(state.buildingId))) {
      state.buildingId = buildings[0].id;
    }
    select.value = String(state.buildingId);
  }

  function renderFloorSelect() {
    const select = $("#setupFloor");
    const floors = floorsForBuilding();
    select.innerHTML = floors.map((f) =>
      `<option value="${f.id}">${esc(f.name)}${isTerritory() ? " · онлайн-карта" : (f.plan_filename ? "" : " · без плана")}</option>`
    ).join("");
    if (!floors.length) {
      select.innerHTML = '<option value="">Нет этажей</option>';
      state.floorId = null;
      return;
    }
    if (!floors.some((f) => String(f.id) === String(state.floorId))) {
      state.floorId = floors[0].id;
    }
    select.value = String(state.floorId);
  }

  function camerasForSelectedFloor(placedOnly = false) {
    return (state.data?.cameras || []).filter((c) =>
      String(c.floor_id) === String(state.floorId) &&
      (!placedOnly || Number(c.placed) === 1)
    );
  }

  function renderCameras() {
    const root = $("#setupCameras");
    const query = state.search.trim().toLowerCase();
    const cameras = (state.data?.cameras || []).filter((camera) => {
      if (!query) return true;
      return `${camera.name} ${camera.camera_ref} ${camera.building_name} ${camera.floor_name} ${camera.zone_name || ""}`
        .toLowerCase().includes(query);
    });
    cameras.sort((a, b) =>
      (Number(a.placed) === 1 ? 1 : 0) - (Number(b.placed) === 1 ? 1 : 0) ||
      String(a.name || "").localeCompare(String(b.name || ""), "ru")
    );
    const unplaced = cameras.filter((c) => Number(c.placed) !== 1).length;
    $("#setupCameraCount").textContent = `${unplaced} / ${cameras.length}`;
    if (!cameras.length) {
      root.innerHTML = '<p class="muted">Камеры не найдены.</p>';
      return;
    }
    const groups = new Map();
    for (const camera of cameras) {
      const stateLabel = Number(camera.placed) === 1 ? "На плане" : "Не размещены";
      const key = `${stateLabel} · ${camera.building_name || "Без объекта"} · ${camera.floor_name || "Без этажа"}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(camera);
    }
    root.innerHTML = [...groups.entries()].map(([title, items]) => `
      <div class="tray-group">${esc(title)} · ${items.length}</div>
      ${items.map((camera) => {
        const locked = Number(camera.placed) === 1;
        return `
        <div class="camera-card${locked ? " locked" : ""}" draggable="true" data-camera-id="${camera.id}" title="${locked ? "Перетащите на карту, чтобы переместить камеру" : "Перетащите на карту или нажмите «Привязать»"}">
          <span class="cam-ico">${locked ? "●" : "◉"}</span>
          <span><b>${esc(camera.name)}</b><small>${esc(camera.camera_ref)}${camera.zone_name ? ` · ${esc(camera.zone_name)}` : ""}${locked ? " · установлена" : " · не установлена"}</small></span>
          ${locked ? `<button type="button" class="camera-unplace" data-unplace="${camera.id}">Снять</button>` : `<button type="button" class="camera-bind" data-bind="${camera.id}">Привязать</button>`}
        </div>`;
      }).join("")}
    `).join("");
  }

  function renderMarkers() {
    const layer = $("#setupMarkers");
    layer.innerHTML = "";
    if (!state.data || !state.floorId) return;
    for (const camera of camerasForSelectedFloor(true)) {
      const marker = document.createElement("div");
      marker.className = "setup-marker";
      marker.dataset.cameraId = camera.id;
      marker.style.left = `${Number(camera.x) || 0}%`;
      marker.style.top = `${Number(camera.y) || 0}%`;
      marker.innerHTML = `${esc((camera.name || "?").slice(0, 2).toUpperCase())}<span class="setup-marker-label">${esc(camera.name)}</span>`;
    if (state.outOfZone.has(String(camera.id))) marker.classList.add("out-of-zone");
      marker.addEventListener("click", (event) => {
        event.stopPropagation();
        if (state.drawMode) return;
        selectFloorCamera(camera);
      });
      bindMarkerDrag(marker, camera);
      layer.appendChild(marker);
    }
  }

  function geoCameras() {
    return (state.data?.cameras || []).filter((camera) =>
      camera.geo_lat !== null && camera.geo_lat !== undefined &&
      camera.geo_lon !== null && camera.geo_lon !== undefined
    );
  }

  function sectorPoints(lat, lon, azimuth, fov, range) {
    const points = [[lat, lon]];
    const steps = 24;
    for (let index = 0; index <= steps; index += 1) {
      const angle = (Number(azimuth) - Number(fov) / 2 + (Number(fov) * index) / steps) * Math.PI / 180;
      const dLat = (Number(range) * Math.cos(angle)) / 111320;
      const dLon = (Number(range) * Math.sin(angle)) / (111320 * Math.cos(lat * Math.PI / 180));
      points.push([lat + dLat, lon + dLon]);
    }
    return points;
  }

  function recenterGeoMap() {
    if (!state.geoMap) return;
    const building = selectedBuilding();
    if (!building) return;
    const lat = Number(building.center_lat);
    const lon = Number(building.center_lon);
    if (Math.abs(lat) > 1 && Math.abs(lon) > 1) {
      state.geoMap.setView([lat, lon], Number(building.geo_zoom) || 16);
      renderGeoGrid();
    }
  }

  function initGeoMap() {
    if (!window.L) {
      const stage = $("#setupGeoStage");
      if (stage && !stage.querySelector(".setup-geo-note")) {
        stage.innerHTML = '<div class="setup-geo-note">Гео-карта не загрузилась. Проверьте доступ к библиотеке Leaflet.</div>';
      }
      return false;
    }
    const building = selectedBuilding();
    const geoConfig = window.VHS_GEO_CONFIG || {};
    const useYandex = geoConfig.provider === "yandex" && geoConfig.yandexKey;
    if (!state.geoMap) {
      const mapOptions = { zoomControl: true };
      // Yandex raster tiles используют EPSG:3395, а Leaflet по умолчанию
      // EPSG:3857. Без этого маркер уезжает на десятки километров.
      if (useYandex) mapOptions.crs = window.L.CRS.EPSG3395;
      state.geoMap = window.L.map("setupGeoStage", mapOptions);
      state.geoMap.on("moveend zoomend", () => { renderGeoGrid(); });
      const configCenter = geoConfig.center || {};
      const buildingLat = Number(building?.center_lat);
      const buildingLon = Number(building?.center_lon);
      const hasBuilding = Math.abs(buildingLat) > 1 && Math.abs(buildingLon) > 1;
      const startLat = hasBuilding ? buildingLat : Number(configCenter.lat) || 55.751244;
      const startLon = hasBuilding ? buildingLon : Number(configCenter.lon) || 37.618423;
      const startZoom = Number(building?.geo_zoom) || Number(configCenter.zoom) || 16;
      state.geoMap.setView([startLat, startLon], startZoom);
      const tileUrl = useYandex
        ? `https://core-renderer-tiles.maps.yandex.net/tiles?l=map&v=21.06.20&x={x}&y={y}&z={z}&scale=1&lang=ru_RU&apikey=${encodeURIComponent(geoConfig.yandexKey)}`
        : "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png";
      window.L.tileLayer(tileUrl, {
        maxZoom: 19,
        attribution: useYandex ? "© Яндекс" : "© OpenStreetMap",
      }).addTo(state.geoMap);
      state.geoMap.on("click", (event) => {
        if (handleGeoMeasureClick(event)) return;
        if (!state.footprintMode) return;
        state.footprintPoints.push([event.latlng.lat, event.latlng.lng]);
        window.L.circle(event.latlng, { radius: 4, color: "#c58b4b", fillOpacity: 1 }).addTo(state.geoLayer || state.geoMap);
      });
    } else {
      state.geoMap.setView(
        [Number(building?.center_lat) || 55.751244, Number(building?.center_lon) || 37.618423],
        Number(building?.geo_zoom) || 16,
      );
    }
    return true;
  }

  function setPair(numberId, rangeId, value) {
    const number = $(numberId), range = $(rangeId);
    if (number) number.value = String(Math.round(value));
    if (range) range.value = String(Math.round(value));
  }

  function selectFloorCamera(camera) {
    state.floorSelected = camera;
    state.geoSelected = null;
    const tools = $("#floorCameraTools");
    if (tools) tools.hidden = false;
    const geo = $("#geoCameraTools");
    if (geo) geo.hidden = true;
    $("#floorSelectedName").textContent = camera.name || "Камера";
    setPair("#floorAngle", "#floorAngleRange", Number(camera.angle) || 0);
    setPair("#floorFov", "#floorFovRange", Number(camera.fov) || 70);
    setPair("#floorRange", "#floorRangeRange", Number(camera.view_range) || 35);
    updateRangeMeters();
    renderWallLayer();
  }

  function previewFloorCamera() {
    const camera = state.floorSelected;
    if (!camera) return;
    camera.angle = Number($("#floorAngle").value) || 0;
    camera.fov = Number($("#floorFov").value) || 70;
    camera.view_range = Number($("#floorRange").value) || 35;
    setPair("#floorAngle", "#floorAngleRange", camera.angle);
    setPair("#floorFov", "#floorFovRange", camera.fov);
    setPair("#floorRange", "#floorRangeRange", camera.view_range);
    updateRangeMeters();
    renderWallLayer();
  }

  function selectGeoCamera(camera) {
    state.geoSelected = camera;
    state.floorSelected = null;
    const floorTools = $("#floorCameraTools");
    if (floorTools) floorTools.hidden = true;
    const tools = $("#geoCameraTools");
    tools.hidden = false;
    $("#geoSelectedName").textContent = camera.name || "";
    setPair("#geoAzimuth", "#geoAzimuthRange", Number(camera.geo_azimuth) || 0);
    setPair("#geoFov", "#geoFovRange", Number(camera.geo_fov) || 60);
    setPair("#geoRange", "#geoRangeRange", Number(camera.geo_range_m) || 80);
  }

  function previewGeoCamera() {
    const camera = state.geoSelected;
    if (!camera) return;
    camera.geo_azimuth = Number($("#geoAzimuth").value) || 0;
    camera.geo_fov = Number($("#geoFov").value) || 60;
    camera.geo_range_m = Number($("#geoRange").value) || 80;
    setPair("#geoAzimuth", "#geoAzimuthRange", camera.geo_azimuth);
    setPair("#geoFov", "#geoFovRange", camera.geo_fov);
    setPair("#geoRange", "#geoRangeRange", camera.geo_range_m);
    renderGeo();
  }

  function territoryFootprints() {
    return (state.footprints || []).filter(
      (item) => String(item.territory_id) === String(state.buildingId)
    );
  }

  function renderFootprintList() {
    const list = $("#geoFootprintList");
    if (!list) return;
    list.innerHTML = territoryFootprints().map((item) =>
      `<span class="geo-footprint-item">${esc(item.name)} <button type="button" data-delete-footprint="${item.id}" title="Удалить">×</button></span>`
    ).join("");
  }

  function addSectorLayer(camera) {
    const lat = Number(camera.geo_lat);
    const lon = Number(camera.geo_lon);
    const fov = Number(camera.geo_fov) || 60;
    const range = Number(camera.geo_range_m) || 80;
    const azimuth = Number(camera.geo_azimuth) || 0;
    const points = sectorPoints(lat, lon, azimuth, fov, range);
    let polygons = [points];
    if (window.turf) {
      try {
        const ring = points.map(([la, lo]) => [lo, la]);
        ring.push(ring[0]);
        const sector = window.turf.polygon([ring]);
        const cuts = territoryFootprints().map((item) => {
          const cutRing = (item.points || []).map(([la, lo]) => [lo, la]);
          if (cutRing.length < 3) return null;
          cutRing.push(cutRing[0]);
          return window.turf.polygon([cutRing]);
        }).filter(Boolean);
        let result = sector;
        for (const cut of cuts) result = window.turf.difference(result, cut);
        if (result?.geometry) {
          const geometry = result.geometry;
          polygons = geometry.type === "Polygon"
            ? [geometry.coordinates[0].map(([lo, la]) => [la, lo])]
            : geometry.coordinates.map((poly) => poly[0].map(([lo, la]) => [la, lo]));
        }
      } catch (error) {
        polygons = [points];
      }
    }
    for (const polygon of polygons) {
      window.L.polygon(polygon, {
        color: "#49c6d4", weight: 1, fillColor: "#49c6d4", fillOpacity: 0.18,
      }).addTo(state.geoLayer);
    }
  }

  function renderGeo() {
    if (!isTerritory()) return;
    if (!initGeoMap()) return;
    if (state.geoLayer) state.geoMap.removeLayer(state.geoLayer);
    state.geoLayer = window.L.layerGroup().addTo(state.geoMap);
    for (const footprint of territoryFootprints()) {
      window.L.polygon(footprint.points.map(([lat, lon]) => [lat, lon]), {
        color: "#c58b4b", weight: 2, fillColor: "#3a2a1d", fillOpacity: 0.65,
      }).addTo(state.geoLayer);
    }
    renderFootprintList();
    for (const camera of geoCameras()) {
      const lat = Number(camera.geo_lat);
      const lon = Number(camera.geo_lon);
      addSectorLayer(camera);
      const icon = window.L.divIcon({
        className: "",
        html: `<div class="geo-camera-marker">${esc((camera.name || "?").slice(0, 2).toUpperCase())}</div>`,
        iconSize: [28, 28], iconAnchor: [14, 14],
      });
      const marker = window.L.marker([lat, lon], { draggable: true, icon }).addTo(state.geoLayer);
      marker.bindTooltip(camera.name || "", { direction: "top", offset: [0, -14] });
      marker.on("click", () => selectGeoCamera(camera));
      marker.on("dragend", async () => {
        const position = marker.getLatLng();
        try {
          await placeCameraGeo(camera.id, state.floorId, position.lat, position.lng);
          setStatus(`Камера «${camera.name}» установлена.`);
        } catch (error) {
          setStatus(`Ошибка: ${error.message}`);
        }
      });
    }
    setStatus(`${selectedBuilding()?.name || ""} · камер: ${geoCameras().length}`);
  }

  function renderPlan() {
    const floor = selectedFloor();
    const image = $("#setupPlan");
    const empty = $("#setupEmpty");
    const link = $("#setupPlanLink");
    if (isTerritory()) {
      $("#setupCalibrate").hidden = true;
      $("#setupMeasure").hidden = false;
      $("#setupCellsLabel").hidden = false;
      const stepInput = $("#setupGridStep");
      if (stepInput && Number(stepInput.value) < 5) stepInput.value = "10";
      const scaleInfo = $("#setupScaleInfo");
      if (scaleInfo) scaleInfo.textContent = "1 клетка = " + (Number(stepInput?.value) || 10) + " м";
      $("#setupStage").hidden = true;
      $("#setupGeoStage").hidden = false;
      $("#geoBuildingTools").hidden = false;
      $("#floorCameraTools").hidden = true;
      state.floorSelected = null;
      image.hidden = true;
      empty.hidden = true;
      link.hidden = true;
      renderGeo();
      return;
    }
    $("#setupCalibrate").hidden = false;
    $("#setupMeasure").hidden = true;
    $("#setupCellsLabel").hidden = true;
    $("#setupStage").hidden = false;
    $("#setupGeoStage").hidden = true;
    $("#geoBuildingTools").hidden = true;
    $("#geoCameraTools").hidden = true;
    if (state.floorSelected && String(state.floorSelected.floor_id) !== String(state.floorId)) {
      state.floorSelected = null;
    }
    $("#floorCameraTools").hidden = !state.floorSelected;
    state.geoSelected = null;
    if (!floor) {
      image.hidden = true;
      image.removeAttribute("src");
      empty.hidden = false;
      link.hidden = true;
      setStatus("Выберите этаж.");
      return;
    }
    if (floor.plan_url) {
      image.src = `${floor.plan_url}?v=${Date.now()}`;
      image.hidden = false;
      empty.hidden = true;
      link.hidden = true;
      setStatus(`${floor.building_name} · ${floor.name} · камер на плане: ${camerasForSelectedFloor(true).length}`);
    } else {
      image.hidden = true;
      image.removeAttribute("src");
      empty.hidden = false;
      link.hidden = false;
      setStatus(`${floor.building_name} · ${floor.name} · план не загружен`);
    }
    renderMarkers();
  }

  function renderAll() {
    renderBuildingSelect();
    renderFloorSelect();
    renderCameras();
    renderPlan();
    syncPlanLayers();
    renderWallLayer();
    renderZoneOptions();
  }

  function currentCamera(id) {
    return (state.data?.cameras || []).find((c) => String(c.id) === String(id));
  }

  async function placeCamera(cameraId, floorId, x, y, zoneId = null) {
    const result = await api(`/api/cameras/${cameraId}/place`, {
      method: "POST",
      body: JSON.stringify({ floor_id: floorId, x, y, zone_id: zoneId }),
    });
    const camera = currentCamera(cameraId);
    if (camera) {
      const floor = (state.data.floors || []).find((f) => String(f.id) === String(floorId));
      camera.floor_id = floorId;
      camera.floor_name = floor?.name || camera.floor_name;
      camera.building_id = floor?.building_id || camera.building_id;
      camera.building_name = floor?.building_name || camera.building_name;
      camera.x = x;
      camera.y = y;
      camera.zone_id = zoneId;
      camera.zone_name = state.zones.find((z) => String(z.id) === String(zoneId))?.name || "";
    }
    renderCameras();
    renderMarkers();
    renderPlan();
    return result;
  }

  async function placeCameraGeo(cameraId, floorId, lat, lon) {
    await api(`/api/cameras/${cameraId}/place-geo`, {
      method: "POST",
      body: JSON.stringify({ floor_id: floorId, lat, lon }),
    });
    const camera = currentCamera(cameraId);
    if (camera) {
      const floor = (state.data.floors || []).find((f) => String(f.id) === String(floorId));
      camera.floor_id = floorId;
      camera.floor_name = floor?.name || camera.floor_name;
      camera.building_id = floor?.building_id || camera.building_id;
      camera.building_name = floor?.building_name || camera.building_name;
      camera.geo_lat = lat;
      camera.geo_lon = lon;
      camera.placed = 1;
    }
    renderCameras();
    renderGeo();
  }

  async function bindCameraToSelectedFloor(cameraId) {
    if (!state.floorId) {
      setStatus("Сначала выберите объект и этаж вверху.");
      return;
    }
    const floor = selectedFloor();
    if (!floor) {
      setStatus("Этаж не найден. Выберите объект и этаж заново.");
      return;
    }
    try {
      await placeCamera(cameraId, state.floorId, 50, 50, null);
      const camera = currentCamera(cameraId);
      setStatus(
        `Камера «${camera?.name || cameraId}» привязана к этажу «${floor.name}».` +
        (floor.plan_url ? "" : " План этажа пока не загружен — камера привязана к объекту, но не видна на плане.")
      );
    } catch (error) {
      setStatus(`Ошибка привязки: ${error.message}`);
    }
  }

  function stagePoint(event) {
    const view = $("#setupViewport") || $("#setupStage");
    const rect = view.getBoundingClientRect();
    return {
      x: Math.max(0, Math.min(100, ((event.clientX - rect.left) / rect.width) * 100)),
      y: Math.max(0, Math.min(100, ((event.clientY - rect.top) / rect.height) * 100)),
    };
  }

  function bindMarkerDrag(marker, camera) {
    let dragging = false;
    let moved = false;
    marker.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      event.stopPropagation();
      dragging = true;
      moved = false;
      marker.classList.add("dragging");
      marker.setPointerCapture(event.pointerId);
    });
    marker.addEventListener("pointermove", (event) => {
      if (!dragging) return;
      const point = stagePoint(event);
      marker.style.left = `${point.x}%`;
      marker.style.top = `${point.y}%`;
      camera.x = point.x;
      camera.y = point.y;
      moved = true;
    });
    marker.addEventListener("pointerup", async (event) => {
      if (!dragging) return;
      dragging = false;
      marker.classList.remove("dragging");
      if (!moved) {
        selectFloorCamera(camera);
        return;
      }
      const point = stagePoint(event);
      try {
        const result = await placeCamera(camera.id, state.floorId, point.x, point.y, camera.zone_id || null);
        if (result && result.out_of_zone) {
          state.outOfZone.add(String(camera.id));
          marker.classList.add("out-of-zone");
          setStatus("⚠ " + (result.warning || "Камера вышла из зоны."));
        } else {
          state.outOfZone.delete(String(camera.id));
          marker.classList.remove("out-of-zone");
          setStatus(`Камера «${camera.name}» установлена.`);
        }
      } catch (error) {
        setStatus(`Ошибка: ${error.message}`);
      }
    });
  }

  $("#setupCameras").addEventListener("dragstart", (event) => {
    const card = event.target.closest(".camera-card");
    if (!card) return;
    state.draggingCamera = card.dataset.cameraId;
    card.classList.add("dragging");
    event.dataTransfer.setData("text/plain", card.dataset.cameraId);
    event.dataTransfer.effectAllowed = "copy";
  });
  $("#setupCameras").addEventListener("dragend", (event) => {
    event.target.closest(".camera-card")?.classList.remove("dragging");
    state.draggingCamera = null;
    $("#setupStage").classList.remove("drop-target");
  });
  $("#setupCameras").addEventListener("click", async (event) => {
    const bindButton = event.target.closest("[data-bind]");
    if (bindButton) {
      event.stopPropagation();
      await bindCameraToSelectedFloor(bindButton.dataset.bind);
      return;
    }
    const button = event.target.closest("[data-unplace]");
    if (!button) return;
    try {
      await api(`/api/cameras/${button.dataset.unplace}/unplace`, { method: "POST" });
      const camera = currentCamera(button.dataset.unplace);
      if (camera) camera.placed = 0;
      renderCameras();
      renderMarkers();
      setStatus("Камера снята с карты.");
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });
  const stage = $("#setupStage");
  stage.addEventListener("dragover", (event) => {
    if (!state.draggingCamera) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    stage.classList.add("drop-target");
  });
  stage.addEventListener("dragleave", (event) => {
    if (!stage.contains(event.relatedTarget)) stage.classList.remove("drop-target");
  });
  stage.addEventListener("drop", async (event) => {
    event.preventDefault();
    stage.classList.remove("drop-target");
    const cameraId = event.dataTransfer.getData("text/plain") || state.draggingCamera;
    state.draggingCamera = null;
    if (!cameraId || !state.floorId || !selectedFloor()?.plan_url) {
      setStatus("Сначала выберите этаж с загруженным планом.");
      return;
    }
    const point = stagePoint(event);
    const activeZone = $("#setupZoneSelect")?.value;
    const zone = activeZone
      ? state.zones.find((item) => String(item.id) === String(activeZone))
      : zoneAtPoint(point.x, point.y);
    try {
      const result = await placeCamera(cameraId, state.floorId, point.x, point.y, zone?.id || null);
      setStatus(result.warning || `Камера установлена: ${point.x.toFixed(1)}%, ${point.y.toFixed(1)}%.`);
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });

  $("#setupCameraSearch").addEventListener("input", (event) => {
    state.search = event.target.value;
    renderCameras();
  });
  $("#setupBuilding").addEventListener("change", (event) => {
    state.buildingId = Number(event.target.value);
    state.floorId = null;
    renderFloorSelect();
    renderPlan();
  });
  function wallsList() {
    return selectedFloor()?.walls || [];
  }

  function renderZoneOptions() {
    const select = $("#setupZoneSelect");
    if (!select) return;
    const zones = (state.zones || []).filter((z) => String(z.floor_id) === String(state.floorId));
    select.innerHTML = '<option value="">Без зоны</option>' + zones.map((zone) =>
      `<option value="${zone.id}">${esc(zone.name)}</option>`
    ).join("");
    if (zones.length === 1) select.value = String(zones[0].id);
  }

  function zoneAtPoint(x, y) {
    for (const zone of (state.zones || []).filter((z) => String(z.floor_id) === String(state.floorId))) {
      const points = zone.points || [];
      if (points.length < 3) continue;
      let inside = false;
      for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
        const xi = Number(points[i][0]), yi = Number(points[i][1]);
        const xj = Number(points[j][0]), yj = Number(points[j][1]);
        if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / ((yj - yi) || 1e-9) + xi) {
          inside = !inside;
        }
      }
      if (inside) return zone;
    }
    return null;
  }

  function syncPlanLayers() {
    const image = $("#setupPlan");
    const markers = $("#setupMarkers");
    const svg = $("#setupWallLayer");
    if (!image || image.hidden || !markers || !svg) return;
    const left = image.offsetLeft, top = image.offsetTop;
    const width = image.clientWidth || 1, height = image.clientHeight || 1;
    for (const layer of [markers, svg]) {
      layer.style.left = left + "px";
      layer.style.top = top + "px";
      layer.style.width = width + "px";
      layer.style.height = height + "px";
      layer.style.right = "auto";
      layer.style.bottom = "auto";
    }
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  }

  function renderWallLayer() {
    const svg = $("#setupWallLayer");
    const stage = $("#setupStage");
    if (!svg || !stage) return;
    const width = svg.clientWidth || stage.clientWidth || 1;
    const height = svg.clientHeight || stage.clientHeight || 1;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.innerHTML = "";
    const ns = "http://www.w3.org/2000/svg";
    for (const wall of wallsList()) {
      if (!Array.isArray(wall) || wall.length !== 4) continue;
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", (Number(wall[0]) / 100) * width);
      line.setAttribute("y1", (Number(wall[1]) / 100) * height);
      line.setAttribute("x2", (Number(wall[2]) / 100) * width);
      line.setAttribute("y2", (Number(wall[3]) / 100) * height);
      line.setAttribute("class", "wall-line");
      svg.appendChild(line);
    }
    for (const zone of (state.zones || []).filter((z) => String(z.floor_id) === String(state.floorId))) {
      if (!zone.points || zone.points.length < 3) continue;
      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", "M " + zone.points.map(([x, y]) =>
        `${(Number(x) / 100) * width} ${(Number(y) / 100) * height}`
      ).join(" L ") + " Z");
      path.setAttribute("class", "zone-polygon");
      svg.appendChild(path);
    }
    for (const camera of camerasForSelectedFloor(true)) {
      const cx = (Number(camera.x) / 100) * width;
      const cy = (Number(camera.y) / 100) * height;
      if (!isFinite(cx) || !isFinite(cy)) continue;
      const angle = Number(camera.angle) || 0;
      const fov = Math.max(10, Math.min(180, Number(camera.fov) || 70));
      const radius = Math.max(5, Math.min(100, Number(camera.view_range) || 35)) / 100 * Math.min(width, height);
      const steps = 24;
      const points = [[cx, cy]];
      for (let index = 0; index <= steps; index += 1) {
        const rad = (angle - fov / 2 + (fov * index) / steps) * Math.PI / 180;
        points.push([cx + Math.cos(rad) * radius, cy + Math.sin(rad) * radius]);
      }
      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", "M " + points.map(([x, y]) => `${x} ${y}`).join(" L ") + " Z");
      path.setAttribute("class", "camera-sector" + (String(camera.id) === String(state.floorSelected?.id) ? " selected" : ""));
      svg.appendChild(path);
      const rad = angle * Math.PI / 180;
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", cx);
      line.setAttribute("y1", cy);
      line.setAttribute("x2", cx + Math.cos(rad) * radius);
      line.setAttribute("y2", cy + Math.sin(rad) * radius);
      line.setAttribute("class", "camera-sector-axis");
      svg.appendChild(line);
    }
    if (state.editPreview && state.editPreview.length >= 3) {
      const preview = document.createElementNS(ns, "path");
      preview.setAttribute("d", "M " + state.editPreview.map(([x, y]) =>
        `${(Number(x) / 100) * width} ${(Number(y) / 100) * height}`
      ).join(" L ") + " Z");
      preview.setAttribute("class", "zone-preview");
      svg.appendChild(preview);
    }
    if (state.drawPoints.length) {
      const points = state.drawPoints;
      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", "M " + points.map(([x, y]) => `${(x / 100) * width} ${(y / 100) * height}`).join(" L ") + (state.drawMode === "polygon" || state.drawMode === "zone" ? " Z" : ""));
      path.setAttribute("class", "wall-preview");
      svg.appendChild(path);
      for (const [x, y] of points) {
        const circle = document.createElementNS(ns, "circle");
        circle.setAttribute("cx", (x / 100) * width);
        circle.setAttribute("cy", (y / 100) * height);
        circle.setAttribute("r", "4");
        circle.setAttribute("class", "wall-point");
        svg.appendChild(circle);
      }
    }
  }

  async function saveWalls(walls) {
    const response = await api(`/api/floors/${state.floorId}/walls`, {
      method: "POST",
      body: JSON.stringify({ walls }),
    });
    const floor = selectedFloor();
    if (floor) floor.walls = response.walls || walls;
    renderWallLayer();
  }

  function resetWallDrawing() {
    state.drawMode = null;
    state.drawPoints = [];
    $("#setupWallFinish").hidden = true;
    $("#setupWallCancel").hidden = true;
    $("#setupStage").classList.remove("wall-drawing");
    $("#setupWallLine").classList.remove("active");
    $("#setupWallPolygon").classList.remove("active");
    $("#setupZoneDraw").classList.remove("active");
    $("#setupZoneEdit")?.classList.remove("active");
    state.editZoneId = null;
    state.editPreview = [];
    renderWallLayer();
  }

  async function finishWallDrawing() {
    if (state.drawMode === "line") {
      if (state.drawPoints.length < 2) { setStatus("Нужны две точки."); return; }
      const [a, b] = state.drawPoints;
      await saveWalls([...wallsList(), [a[0], a[1], b[0], b[1]]]);
      resetWallDrawing();
      setStatus("Стена-линия добавлена.");
      return;
    }
    if (state.drawMode === "polygon") {
      if (state.drawPoints.length < 3) { setStatus("Нужно минимум 3 точки."); return; }
      const additions = [];
      for (let i = 0; i < state.drawPoints.length; i += 1) {
        const a = state.drawPoints[i];
        const b = state.drawPoints[(i + 1) % state.drawPoints.length];
        additions.push([a[0], a[1], b[0], b[1]]);
      }
      await saveWalls([...wallsList(), ...additions]);
      resetWallDrawing();
      setStatus("Стена-контур добавлена.");
      return;
    }
    if (state.drawMode === "calibrate") {
      if (state.drawPoints.length < 2) { setStatus("Нужны две точки."); return; }
      const [a, b] = state.drawPoints;
      const answer = window.prompt("Реальное расстояние между точками, м:", "10");
      const distance = Number(String(answer || "").replace(",", "."));
      if (!distance || distance <= 0) { setStatus("Расстояние не задано."); return; }
      try {
        const result = await api(`/api/floors/${state.floorId}/calibrate`, {
          method: "POST",
          body: JSON.stringify({ x1: a[0], y1: a[1], x2: b[0], y2: b[1], distance_m: distance }),
        });
        const floor = selectedFloor();
        if (floor) floor.real_width_m = result.real_width_m;
        resetWallDrawing();
        renderScaleGrid();
        setStatus(`Калибровка: ширина плана ${result.real_width_m} м.`);
      } catch (error) {
        setStatus(`Ошибка калибровки: ${error.message}`);
      }
      return;
    }
    if (state.drawMode === "zone-edit") {
      if (state.drawPoints.length < 3) { setStatus("Нужно минимум 3 точки."); return; }
      try {
        const zone = state.zones.find((item) => String(item.id) === String(state.editZoneId));
        const response = await api(`/api/zones/${state.editZoneId}`, {
          method: "PUT",
          body: JSON.stringify({ points: state.drawPoints }),
        });
        if (zone) zone.points = response.points || state.drawPoints;
        const zoneId = state.editZoneId;
        resetWallDrawing();
        renderZoneOptions();
        const select = $("#setupZoneSelect");
        if (select) select.value = String(zoneId);
        setStatus("Контур зоны обновлён.");
      } catch (error) {
        setStatus(`Ошибка зоны: ${error.message}`);
      }
      return;
    }
    if (state.drawMode === "zone") {
      if (state.drawPoints.length < 3) { setStatus("Нужно минимум 3 точки."); return; }
      const name = window.prompt("Название зоны:");
      if (!name) return;
      try {
        const zone = await api(`/api/floors/${state.floorId}/zones`, {
          method: "POST",
          body: JSON.stringify({ name, points: state.drawPoints }),
        });
        zone.points = state.drawPoints;
        zone.floor_id = state.floorId;
        state.zones.push(zone);
        resetWallDrawing();
        renderZoneOptions();
        setStatus(`Зона «${name}» создана.`);
      } catch (error) {
        setStatus(`Ошибка зоны: ${error.message}`);
      }
    }
  }

  const geoStage = $("#setupGeoStage");
  geoStage.addEventListener("dragover", (event) => {
    if (!state.draggingCamera || !isTerritory()) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    geoStage.classList.add("drop-target");
  });
  geoStage.addEventListener("dragleave", () => geoStage.classList.remove("drop-target"));
  geoStage.addEventListener("drop", async (event) => {
    event.preventDefault();
    geoStage.classList.remove("drop-target");
    const cameraId = event.dataTransfer.getData("text/plain") || state.draggingCamera;
    state.draggingCamera = null;
    if (!cameraId || !isTerritory() || !state.geoMap) return;
    const rect = geoStage.getBoundingClientRect();
    const point = state.geoMap.containerPointToLatLng([
      event.clientX - rect.left,
      event.clientY - rect.top,
    ]);
    try {
      await placeCameraGeo(cameraId, state.floorId, point.lat, point.lng);
      setStatus(`Камера установлена на территории: ${point.lat.toFixed(5)}, ${point.lng.toFixed(5)}.`);
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });

  $("#setupWallLine").addEventListener("click", () => {
    resetWallDrawing();
    state.drawMode = "line";
    $("#setupWallFinish").hidden = false;
    $("#setupWallCancel").hidden = false;
    $("#setupWallLine").classList.add("active");
    $("#setupStage").classList.add("wall-drawing");
    setStatus("Кликните начало и конец стены.");
  });
  $("#setupWallPolygon").addEventListener("click", () => {
    resetWallDrawing();
    state.drawMode = "polygon";
    $("#setupWallFinish").hidden = false;
    $("#setupWallCancel").hidden = false;
    $("#setupWallPolygon").classList.add("active");
    $("#setupStage").classList.add("wall-drawing");
    setStatus("Кликайте точки контура, затем «Завершить».");
  });
  $("#setupCalibrate")?.addEventListener("click", () => {
    resetWallDrawing();
    state.drawMode = "calibrate";
    state.drawPoints = [];
    $("#setupWallFinish").hidden = false;
    $("#setupWallCancel").hidden = false;
    $("#setupStage").classList.add("wall-drawing");
    renderWallLayer();
    setStatus("Кликните две точки отрезка известной длины, затем «Завершить».");
  });

  $("#setupZoneEdit")?.addEventListener("click", () => {
    const select = $("#setupZoneSelect");
    const zoneId = select?.value;
    if (!zoneId) { setStatus("Выберите зону в списке."); return; }
    const zone = state.zones.find((item) => String(item.id) === String(zoneId));
    if (!zone) { setStatus("Зона не найдена."); return; }
    resetWallDrawing();
    state.editZoneId = zone.id;
    state.editPreview = (zone.points || []).map((point) => [Number(point[0]), Number(point[1])]);
    state.drawMode = "zone-edit";
    state.drawPoints = [];
    $("#setupWallFinish").hidden = false;
    $("#setupWallCancel").hidden = false;
    $("#setupStage").classList.add("wall-drawing");
    $("#setupZoneEdit").classList.add("active");
    renderWallLayer();
    setStatus(`Обведите контур зоны «${zone.name}» заново (старый показан пунктиром).`);
  });

  $("#setupZoneDraw").addEventListener("click", () => {
    resetWallDrawing();
    state.drawMode = "zone";
    $("#setupWallFinish").hidden = false;
    $("#setupWallCancel").hidden = false;
    $("#setupZoneDraw").classList.add("active");
    $("#setupStage").classList.add("wall-drawing");
    setStatus("Кликайте точки контура зоны, затем «Завершить».");
  });
  $("#setupWallFinish").addEventListener("click", finishWallDrawing);
  $("#setupWallCancel").addEventListener("click", resetWallDrawing);
  $("#setupWallsClear").addEventListener("click", async () => {
    if (!state.floorId) return;
    try {
      await saveWalls([]);
      setStatus("Стены очищены.");
    } catch (error) { setStatus(`Ошибка: ${error.message}`); }
  });
  $("#setupStage").addEventListener("click", (event) => {
    if (!state.drawMode || event.target.closest(".setup-marker")) return;
    const point = stagePoint(event);
    state.drawPoints.push([point.x, point.y]);
    if (state.drawMode === "line" && state.drawPoints.length >= 2) {
      finishWallDrawing();
      return;
    }
    if (state.drawMode === "calibrate" && state.drawPoints.length >= 2) {
      finishWallDrawing();
      return;
    }
    renderWallLayer();
  });

  $("#setupSaveMap").addEventListener("click", async () => {
    if (!state.floorId) { setStatus("Выберите этаж."); return; }
    if (state.drawMode) { setStatus("Сначала завершите рисование."); return; }
    try {
      await saveWalls(wallsList());
      setStatus("Карта сохранена.");
    } catch (error) {
      setStatus(`Ошибка сохранения: ${error.message}`);
    }
  });

  $("#setupFloor").addEventListener("change", (event) => {
    const floorId = event.target.value;
    if (!floorId) return;
    window.location.href = "/map-setup?floor_id=" + encodeURIComponent(floorId);
  });

  $("#geoFootprintDraw").addEventListener("click", () => {
    state.footprintMode = true;
    state.footprintPoints = [];
    $("#geoFootprintFinish").hidden = false;
    $("#geoFootprintCancel").hidden = false;
    $("#geoFootprintDraw").classList.add("active");
    setStatus("Кликайте по карте контур здания, затем «Завершить».");
  });
  $("#geoFootprintCancel").addEventListener("click", () => {
    state.footprintMode = false;
    state.footprintPoints = [];
    $("#geoFootprintFinish").hidden = true;
    $("#geoFootprintCancel").hidden = true;
    $("#geoFootprintDraw").classList.remove("active");
    renderGeo();
  });
  $("#geoFootprintFinish").addEventListener("click", async () => {
    if (state.footprintPoints.length < 3) {
      setStatus("Нужно минимум 3 точки контура.");
      return;
    }
    const name = window.prompt(isTerritory() ? "Название границы территории:" : "Название здания:");
    if (!name) return;
    try {
      const footprint = await api(`/api/buildings/${state.buildingId}/footprints`, {
        method: "POST",
        body: JSON.stringify({ name, points: state.footprintPoints }),
      });
      footprint.territory_id = state.buildingId;
      state.footprints.push(footprint);
      state.footprintMode = false;
      state.footprintPoints = [];
      $("#geoFootprintFinish").hidden = true;
      $("#geoFootprintCancel").hidden = true;
      $("#geoFootprintDraw").classList.remove("active");
      renderGeo();
      setStatus(`Контур здания «${name}» сохранён.`);
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });
  $("#geoFootprintList").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-delete-footprint]");
    if (!button) return;
    try {
      await api(`/api/buildings/${state.buildingId}/footprints/${button.dataset.deleteFootprint}`, { method: "DELETE" });
      state.footprints = state.footprints.filter((item) => String(item.id) !== String(button.dataset.deleteFootprint));
      renderGeo();
      setStatus("Контур здания удалён.");
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });

  [["#floorAngle", "#floorAngleRange"], ["#floorFov", "#floorFovRange"], ["#floorRange", "#floorRangeRange"]].forEach(([numberId, rangeId]) => {
    $(numberId)?.addEventListener("input", () => {
      const range = $(rangeId);
      if (range) range.value = $(numberId).value;
      previewFloorCamera();
    });
    $(rangeId)?.addEventListener("input", () => {
      const number = $(numberId);
      if (number) number.value = $(rangeId).value;
      previewFloorCamera();
    });
  });
  $("#floorSaveView")?.addEventListener("click", async () => {
    const camera = state.floorSelected;
    if (!camera) return;
    previewFloorCamera();
    try {
      const result = await api(`/api/cameras/${camera.id}/position`, {
        method: "POST",
        body: JSON.stringify({
          x: Number(camera.x) || 50,
          y: Number(camera.y) || 50,
          angle: camera.angle,
          fov: camera.fov,
          view_range: camera.view_range,
        }),
      });
      renderMarkers();
      if (result && result.out_of_zone) {
        state.outOfZone.add(String(camera.id));
        setStatus("⚠ " + (result.warning || "Камера вышла из зоны."));
      } else {
        state.outOfZone.delete(String(camera.id));
        setStatus(`Направление камеры «${camera.name}» сохранено.`);
      }
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });

  [["#geoAzimuth", "#geoAzimuthRange"], ["#geoFov", "#geoFovRange"], ["#geoRange", "#geoRangeRange"]].forEach(([numberId, rangeId]) => {
    $(numberId)?.addEventListener("input", () => {
      const range = $(rangeId);
      if (range) range.value = $(numberId).value;
      previewGeoCamera();
    });
    $(rangeId)?.addEventListener("input", () => {
      const number = $(numberId);
      if (number) number.value = $(rangeId).value;
      previewGeoCamera();
    });
  });

  $("#geoSaveView").addEventListener("click", async () => {
    if (!state.geoSelected) return;
    const camera = state.geoSelected;
    const azimuth = Number($("#geoAzimuth").value) || 0;
    const fov = Number($("#geoFov").value) || 60;
    const range = Number($("#geoRange").value) || 80;
    try {
      await api(`/api/cameras/${camera.id}/geo-view`, {
        method: "POST",
        body: JSON.stringify({ azimuth, fov, range_m: range }),
      });
      camera.geo_azimuth = azimuth;
      camera.geo_fov = fov;
      camera.geo_range_m = range;
      renderGeo();
      selectGeoCamera(camera);
      setStatus(`Сектор камеры «${camera.name}» обновлён.`);
    } catch (error) {
      setStatus(`Ошибка: ${error.message}`);
    }
  });


  function currentFloor() {
    return (state.data?.floors || []).find((f) => String(f.id) === String(state.floorId));
  }

  function updateRangeMeters() {
    const label = $("#floorRangeMeters");
    const floor = currentFloor();
    if (!label) return;
    const meters = Number(floor?.real_width_m) || 0;
    const percent = Number($("#floorRange")?.value) || 0;
    label.textContent = meters
      ? "≈ " + (percent / 100 * meters).toFixed(1) + " м"
      : "масштаб не задан";
  }

  function renderScaleGrid() {
    const grid = $("#setupGrid"), img = $("#setupPlan");
    if (!grid || !img) return;
    const floor = currentFloor();
    const meters = Number(floor?.real_width_m) || 0;
    const width = $("#setupRealWidth");
    if (width) width.value = meters ? String(meters) : "";
    updateRangeMeters();
    if (!state.gridEnabled || !meters || img.hidden || !img.clientWidth) {
      grid.hidden = true;
      return;
    }
    const stage = $("#setupStage");
    const stageRect = stage.getBoundingClientRect();
    const imgRect = img.getBoundingClientRect();
    if (imgRect.width < 50) { setTimeout(renderScaleGrid, 250); return; }
    const widthPx = imgRect.width, heightPx = imgRect.height;
    let stepM = 0, stepPx = 0;
    const stepInput = $("#setupGridStep");
    let stepValue = Number(stepInput?.value) || 1;
    stepValue = Math.max(1, Math.min(50, stepValue));
    if (stepInput) stepInput.value = String(stepValue);
    stepM = stepValue;
    stepPx = widthPx * (stepM / meters);
    if (!stepPx) { grid.hidden = true; return; }
    grid.hidden = false;
    grid.style.zIndex = "5";
    grid.style.left = (imgRect.left - stageRect.left) + "px";
    grid.style.top = (imgRect.top - stageRect.top) + "px";
    grid.style.width = widthPx + "px";
    grid.style.height = heightPx + "px";
    grid.style.backgroundSize = stepPx + "px " + stepPx + "px";
    grid.title = "Сетка: шаг " + stepM + " м (ширина плана " + meters + " м)";
    const info = $("#setupScaleInfo");
    if (info) info.textContent = "1 клетка = " + stepM + " м · " + Math.round(stepM * stepM) + " м² · план " + meters + " м";
  }

  async function saveFloorScale() {
    const floor = currentFloor();
    const input = $("#setupRealWidth");
    if (!floor || !input) return;
    const value = Number(input.value) || 0;
    try {
      const response = await fetch(`/api/floors/${floor.id}/scale`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": window.CSRF_TOKEN },
        body: JSON.stringify({ real_width_m: value }),
      });
      if (!response.ok) throw new Error(await response.text());
      floor.real_width_m = value;
      renderScaleGrid();
      setStatus(value ? `Масштаб сохранён: ${value} м` : "Масштаб сброшен");
    } catch (error) {
      setStatus("Ошибка масштаба: " + error.message);
    }
  }


  function applyViewTransform() {
    const view = $("#setupViewport");
    if (!view) return;
    view.style.transform = `translate(${state.panX}px, ${state.panY}px) scale(${state.zoom})`;
    renderMinimap();
    const label = $("#setupZoomLabel");
    if (label) label.textContent = Math.round(state.zoom * 100) + "%";
    const stage = $("#setupStage");
    if (stage) stage.style.setProperty("--zoom", String(state.zoom));
  }

  function zoomAt(factor, clientX, clientY) {
    const stage = $("#setupStage");
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    const next = Math.max(1, Math.min(6, state.zoom * factor));
    if (Math.abs(next - state.zoom) < 0.001) return;
    const px = clientX !== undefined ? clientX - rect.left : rect.width / 2;
    const py = clientY !== undefined ? clientY - rect.top : rect.height / 2;
    const ratio = next / state.zoom;
    state.panX = px - (px - state.panX) * ratio;
    state.panY = py - (py - state.panY) * ratio;
    state.zoom = next;
    if (state.zoom === 1) { state.panX = 0; state.panY = 0; }
    clampPan();
    applyViewTransform();
    renderMinimap();
  }



  function renderGeoGrid() {
    if (!state.geoMap || !window.L) return;
    if (state.geoGrid) {
      state.geoMap.removeLayer(state.geoGrid);
      state.geoGrid = null;
    }
    if (!state.gridEnabled) return;
    const bounds = state.geoMap.getBounds();
    const center = state.geoMap.getCenter();
    const latSpan = bounds.getNorth() - bounds.getSouth();
    const lonSpan = bounds.getEast() - bounds.getWest();
    const stepInput = Number($("#setupGridStep")?.value) || 1;
    let stepMeters = Math.max(1, stepInput);
    const metersPerDegLat = 111320;
    const metersPerDegLon = 111320 * Math.cos(center.lat * Math.PI / 180);
    let stepLat = stepMeters / metersPerDegLat;
    let stepLon = stepMeters / metersPerDegLon;
    while (latSpan / stepLat > 40) { stepLat *= 2; stepLon *= 2; stepMeters *= 2; }
    const group = window.L.layerGroup();
    const startLat = Math.floor(bounds.getSouth() / stepLat) * stepLat;
    for (let lat = startLat; lat <= bounds.getNorth(); lat += stepLat) {
      group.addLayer(window.L.polyline(
        [[lat, bounds.getWest()], [lat, bounds.getEast()]],
        { color: "#49c6d4", weight: 0.6, opacity: 0.45, interactive: false }
      ));
    }
    const startLon = Math.floor(bounds.getWest() / stepLon) * stepLon;
    for (let lon = startLon; lon <= bounds.getEast(); lon += stepLon) {
      group.addLayer(window.L.polyline(
        [[bounds.getSouth(), lon], [bounds.getNorth(), lon]],
        { color: "#49c6d4", weight: 0.6, opacity: 0.45, interactive: false }
      ));
    }
    group.addTo(state.geoMap);
    state.geoGrid = group;
  }


  function bindGeoMeasure() {
    const button = $("#setupMeasure");
    if (!button) return;
    button.addEventListener("click", () => {
      state.measureMode = !state.measureMode;
      state.measurePoints = [];
      button.classList.toggle("active", state.measureMode);
      setStatus(state.measureMode
        ? "Кликните две точки на карте для измерения расстояния."
        : "Измерение выключено.");
      if (!state.measureMode && state.measureLine) {
        state.geoMap.removeLayer(state.measureLine);
        state.measureLine = null;
      }
    });
  }

  function handleGeoMeasureClick(event) {
    if (!state.measureMode) return false;
    state.measurePoints = state.measurePoints || [];
    state.measurePoints.push(event.latlng);
    if (state.measurePoints.length < 2) {
      setStatus("Первая точка. Кликните вторую.");
      return true;
    }
    const [a, b] = state.measurePoints;
    const meters = a.distanceTo(b);
    state.measureLine = window.L.polyline([a, b], { color: "#f0b429", weight: 3, dashArray: "8 6" }).addTo(state.geoMap);
    state.measureLine.bindPopup((meters >= 1000 ? (meters / 1000).toFixed(2) + " км" : Math.round(meters) + " м")).openPopup();
    const cellsInput = Number($("#setupCellsPerSegment")?.value) || 10;
    const cells = Math.max(1, Math.min(50, Math.round(cellsInput)));
    const cellRaw = meters / cells;
    const cell = Math.max(0.5, Math.round(cellRaw * 10) / 10);
    const stepInput = $("#setupGridStep");
    if (stepInput) stepInput.value = String(cell);
    state.gridEnabled = true;
    const toggle = $("#setupGridToggle");
    if (toggle) toggle.checked = true;
    localStorage.setItem("vhsGridEnabled", "1");
    renderGeoGrid();
    const info = $("#setupScaleInfo");
    const area = cell * cell;
    if (info) info.textContent = "1 клетка = " + cell + " м · " + (area >= 10000 ? (area / 10000).toFixed(2) + " га" : Math.round(area) + " м²");
    setStatus("Расстояние: " + (meters >= 1000 ? (meters / 1000).toFixed(2) + " км" : Math.round(meters) + " м") + ". Клетка = " + cell + " м (" + (area >= 10000 ? (area / 10000).toFixed(2) + " га" : Math.round(area) + " м²") + ").");
    state.measurePoints = [];
    return true;
  }

  function renderMinimap() {
    const map = $("#setupMinimap");
    const image = $("#setupMinimapImage");
    const view = $("#setupMinimapView");
    const plan = $("#setupPlan");
    if (!map || !image || !view || !plan || plan.hidden) { if (map) map.hidden = true; return; }
    if (state.zoom <= 1.05 || !plan.src) { map.hidden = true; return; }
    map.hidden = false;
    if (image.getAttribute("src") !== plan.getAttribute("src")) {
      image.setAttribute("src", plan.getAttribute("src"));
    }
    const stage = $("#setupStage");
    const stageW = stage.clientWidth || 1;
    const stageH = stage.clientHeight || 1;
    const visibleW = stageW / state.zoom;
    const visibleH = stageH / state.zoom;
    const visibleX = Math.max(0, Math.min(stageW - visibleW, -state.panX / state.zoom));
    const visibleY = Math.max(0, Math.min(stageH - visibleH, -state.panY / state.zoom));
    const mapW = map.clientWidth || 180;
    const mapH = map.clientHeight || 130;
    view.style.left = (visibleX / stageW * mapW) + "px";
    view.style.top = (visibleY / stageH * mapH) + "px";
    view.style.width = Math.max(8, visibleW / stageW * mapW) + "px";
    view.style.height = Math.max(8, visibleH / stageH * mapH) + "px";
  }

  function bindMinimap() {
    const map = $("#setupMinimap");
    if (!map) return;
    let dragging = false;
    function jump(event) {
      const rect = map.getBoundingClientRect();
      const fx = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
      const fy = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
      const stage = $("#setupStage");
      const stageW = stage.clientWidth || 1;
      const stageH = stage.clientHeight || 1;
      state.panX = stageW / 2 - state.zoom * fx * stageW;
      state.panY = stageH / 2 - state.zoom * fy * stageH;
      clampPan();
      applyViewTransform();
      renderMinimap();
    }
    map.addEventListener("pointerdown", (event) => {
      dragging = true;
      map.setPointerCapture(event.pointerId);
      jump(event);
    });
    map.addEventListener("pointermove", (event) => {
      if (dragging) jump(event);
    });
    map.addEventListener("pointerup", () => { dragging = false; });
  }

  function clampPan() {
    const stage = $("#setupStage");
    if (!stage) return;
    const stageW = stage.clientWidth || 1;
    const stageH = stage.clientHeight || 1;
    const minX = stageW - stageW * state.zoom;
    const minY = stageH - stageH * state.zoom;
    state.panX = Math.max(minX, Math.min(0, state.panX));
    state.panY = Math.max(minY, Math.min(0, state.panY));
  }

  function bindZoomControls() {
    $("#setupZoomIn")?.addEventListener("click", () => zoomAt(1.25));
    $("#setupZoomOut")?.addEventListener("click", () => zoomAt(0.8));
    $("#setupZoomReset")?.addEventListener("click", () => {
      state.zoom = 1; state.panX = 0; state.panY = 0; applyViewTransform();
    });
    $("#setupPanToggle")?.addEventListener("click", () => {
      state.panMode = !state.panMode;
      $("#setupStage")?.classList.toggle("panning", state.panMode);
      $("#setupPanToggle")?.classList.toggle("active", state.panMode);
      setStatus(state.panMode ? "Режим перемещения: тяните план мышью." : "Режим перемещения выключен.");
    });
    const stage = $("#setupStage");
    stage?.addEventListener("wheel", (event) => {
      if (!state.data) return;
      event.preventDefault();
      zoomAt(event.deltaY < 0 ? 1.15 : 0.87, event.clientX, event.clientY);
    }, { passive: false });

    let panStart = null;
    stage?.addEventListener("pointerdown", (event) => {
      if (!state.panMode || event.button !== 0) return;
      if (event.target.closest(".setup-marker")) return;
      panStart = { x: event.clientX - state.panX, y: event.clientY - state.panY };
      stage.classList.add("dragging");
      stage.setPointerCapture(event.pointerId);
    });
    stage?.addEventListener("pointermove", (event) => {
      if (!panStart) return;
      state.panX = event.clientX - panStart.x;
      state.panY = event.clientY - panStart.y;
      clampPan();
      applyViewTransform();
    });
    stage?.addEventListener("pointerup", (event) => {
      if (!panStart) return;
      panStart = null;
      stage.classList.remove("dragging");
    });
    applyViewTransform();
  }

  function bindScaleControls() {
    $("#setupSaveScale")?.addEventListener("click", saveFloorScale);
    $("#setupRealWidth")?.addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); saveFloorScale(); }
    });
    $("#setupGridToggle")?.addEventListener("change", (event) => {
      state.gridEnabled = event.target.checked;
      localStorage.setItem("vhsGridEnabled", state.gridEnabled ? "1" : "0");
      renderScaleGrid();
      renderGeoGrid();
    });
    if ($("#setupGridToggle")) $("#setupGridToggle").checked = state.gridEnabled;

    function nudgeGrid(delta) {
      const input = $("#setupGridStep");
      if (!input) return;
      const next = Math.max(1, Math.min(50, (Number(input.value) || 1) + delta));
      input.value = String(next);
      renderScaleGrid();
    }
    $("#setupGridStep")?.addEventListener("change", renderScaleGrid);
    $("#setupGridStep")?.addEventListener("input", renderScaleGrid);
    $("#gridPlus")?.addEventListener("click", () => nudgeGrid(1));
    $("#gridMinus")?.addEventListener("click", () => nudgeGrid(-1));
    $("#setupGridStep")?.addEventListener("wheel", (event) => {
      event.preventDefault();
      nudgeGrid(event.deltaY < 0 ? 1 : -1);
    }, { passive: false });
    $("#floorRange")?.addEventListener("input", updateRangeMeters);
    $("#floorRangeRange")?.addEventListener("input", updateRangeMeters);
    window.addEventListener("resize", renderScaleGrid);
  }

  async function load() {
    try {
      state.data = await api("/api/map-setup");
      state.zones = state.data.zones || [];
      state.footprints = state.data.footprints || [];
      const params = new URLSearchParams(window.location.search);
      const queryBuilding = Number(params.get("building_id"));
      const queryFloor = Number(params.get("floor_id") || params.get("floor"));
      if (queryBuilding) state.buildingId = queryBuilding;
      if (queryFloor) {
        state.floorId = queryFloor;
        const floorMatch = state.data.floors.find((f) => String(f.id) === String(queryFloor));
        if (floorMatch) state.buildingId = floorMatch.building_id;
      }
      if (!state.buildingId && setupBuildings().length) state.buildingId = setupBuildings()[0].id;
      if (!state.floorId) {
        const first = state.data.floors.find((f) => String(f.building_id) === String(state.buildingId));
        if (first) state.floorId = first.id;
      }
      renderAll();
      renderScaleGrid();
      if (!state.floorSelected && !state.geoSelected) {
        const floorCameras = (state.data.cameras || []).filter(
          (camera) => String(camera.floor_id) === String(state.floorId)
            && camera.x !== null && camera.y !== null
        );
        if (floorCameras.length === 1) selectFloorCamera(floorCameras[0]);
      }
    } catch (error) {
      setStatus(`Ошибка загрузки: ${error.message}`);
    }
  }

  bindScaleControls();
  bindZoomControls();
  bindGeoMeasure();
  bindMinimap();
  $("#setupPlan")?.addEventListener("load", renderScaleGrid);
  load().then(() => setTimeout(() => { syncPlanLayers(); renderScaleGrid(); }, 400));
  window.addEventListener('resize', () => { syncPlanLayers(); });
})();
