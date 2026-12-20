const $ = (id) => document.getElementById(id);

let currentSettings = null;
let settingsSynced = false;
let activeId = null;
let allLibraryItems = [];
let libFilter = "all";

let catalogLoadedOnce = false;
let catalogSource = "live";
let liveCategory = "latest";
let dailyKind = "all";
let wasDailySyncRunning = false;
let catalogPage = 1;
let catalogLastPage = 1;
let catalogLoading = false;
let aorusLocalBusy = false;
let currentView = "main";
let previewStreamActive = false;
let previewRetryTimer = null;
let lastSlideshowOn = null;
let lastSlideshowSegVal = null;
let scrollRafPending = false;
let catalogVideoToken = 0;
const BLANK_IMG = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

function setSelectNumeric(el, val) {
  if (!el || val == null || document.activeElement === el) return;
  const num = Number(val);
  const opt = Array.from(el.options).find((o) => Math.abs(Number(o.value) - num) < 0.01);
  if (opt) el.value = opt.value;
}

function setAorusBusy(busy) {
  const locked = !!(busy || aorusLocalBusy);
  ["btn-send-5090", "btn-aorus-push", "btn-aorus-recover", "aorus-gif-speed", "aorus-brightness"].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = locked;
  });
}

const RING_CIRC = 88; // 2 * pi * 14

async function apiJson(url, opts = {}) {
  const res = await fetch(url, opts);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function setRing(el, ratio) {
  const clamped = Math.max(0.03, Math.min(1, ratio));
  el.style.strokeDashoffset = String(RING_CIRC * (1 - clamped));
}

function setSegActive(groupId, val) {
  const grp = $(groupId);
  if (!grp) return;
  grp.querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b.dataset.val === String(val)));
}

function updateSlideshowButton(s) {
  const ss = (s && s.slideshow) || {};
  const on = !!ss.enabled;
  if (on !== lastSlideshowOn) {
    lastSlideshowOn = on;
    const btn = $("btn-pause");
    if (btn) {
      btn.classList.toggle("pinned", !on);
      btn.title = on
        ? "Нажми, чтобы закрепить текущие обои и остановить автосмену"
        : "Автосмена выключена (обои закреплены, живая картинка играет). Нажми, чтобы включить автосмену";
    }
    if ($("pause-lbl")) $("pause-lbl").textContent = on ? "Автосмена" : "Закреплено";
    if ($("icon-pause")) {
      $("icon-pause").innerHTML = on
        ? '<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>'
        : '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4" fill="none" stroke="currentColor" stroke-width="2"/>';
    }
  }
  const segVal = on ? (ss.interval_sec ?? 180) : 0;
  if (segVal !== lastSlideshowSegVal) {
    lastSlideshowSegVal = segVal;
    setSegActive("ss-interval-segs", segVal);
  }
}

function syncSettingsUI(s) {
  currentSettings = s;
  const prevActive = activeId;
  activeId = s.active_id;

  updateSlideshowButton(s);

  const liveMotionOn = s.live_motion !== false;
  if ($("live-motion-toggle")) $("live-motion-toggle").checked = liveMotionOn;
  if ($("set-live-motion")) $("set-live-motion").checked = liveMotionOn;

  const ao = s.aorus || {};
  if ($("aorus-sensor-feed")) $("aorus-sensor-feed").checked = !!ao.sensor_feed;
  setSelectNumeric($("aorus-gif-speed"), ao.gif_delay_ms ?? 200);
  setSelectNumeric($("aorus-brightness"), ao.brightness ?? 1.65);

  if (prevActive !== activeId && allLibraryItems.length) {
    renderLibrary();
  }

  if (settingsSynced) return;
  settingsSynced = true;

  $("ov-enabled").checked = !!s.overlay.enabled;
  $("ov-gpu").checked = !!s.overlay.show_gpu;
  $("ov-cpu").checked = !!s.overlay.show_cpu;
  $("ov-ram").checked = !!s.overlay.show_ram;
  $("ov-clock").checked = !!s.overlay.show_clock;

  const style = s.overlay.style || "gauges";
  document.querySelectorAll("#ov-style-cards .style-card").forEach((c) => {
    c.classList.toggle("active", c.dataset.style === style);
  });

  const pos = s.overlay.position || "bottom-center";
  document.querySelectorAll("#ov-pos-map .pos-dot").forEach((d) => {
    d.classList.toggle("active", d.dataset.pos === pos);
  });

  const ss = s.slideshow || {};
  setSegActive("ss-interval-segs", ss.enabled ? ss.interval_sec ?? 180 : 0);
  setSegActive("ss-mode-segs", ss.mode || "library");
  $("ss-cat").value = ss.category || "cyberpunk";

  setSegActive("set-res-segs", `${s.width}x${s.height}`);
  setSegActive("set-rot-segs", s.rotation ?? 0);
  setSegActive("set-fps-segs", s.fps ?? 24);

  const ds = s.daily_sync || {};
  if ($("daily-sync-enabled")) $("daily-sync-enabled").checked = ds.enabled !== false;

  const rgb = s.rgb_sync || {};
  const rgbMode = rgb.enabled === false ? "off" : rgb.mode || "wallpaper";
  setSegActive("rgb-mode-segs", rgbMode);
  if ($("rgb-brightness")) setSelectNumeric($("rgb-brightness"), rgb.brightness ?? 100);
  if ($("rgb-dram-profile")) $("rgb-dram-profile").value = rgb.dram_profile || "normal";
  if ($("rgb-color-picker") && document.activeElement !== $("rgb-color-picker")) {
    $("rgb-color-picker").value = rgb.static_color || "#22d3ee";
  }
  if ($("rgb-use-openrgb")) $("rgb-use-openrgb").checked = rgb.use_openrgb !== false;
  if ($("rgb-use-razer")) $("rgb-use-razer").checked = rgb.use_razer !== false;
}

async function pollStatus() {
  if (document.hidden) return;
  try {
    const st = await apiJson("/api/status");
    const dot = $("usb-dot");
    const txt = $("usb-text");
    const banner = $("busy-banner");

    dot.className = "usb-dot";
    if (st.usb_state === "connected") {
      dot.classList.add("ok");
      txt.textContent = "Подключён";
      banner.classList.add("hidden");
    } else if (st.usb_state === "busy") {
      txt.textContent = "Занят TRCC";
      banner.classList.remove("hidden");
    } else {
      dot.classList.add("err");
      txt.textContent = st.usb_state === "connecting" ? "Подключение..." : "Отключён";
      banner.classList.add("hidden");
    }

    $("panel-id").textContent = st.panel ? st.panel.model_name : "";
    $("meta-res").textContent = `${st.settings.width}×${st.settings.height} • ${st.actual_fps || 0} FPS`;

    const sn = st.sensors || {};
    if (sn.gpu_temp != null) {
      $("s-gpu").textContent = `${Math.round(sn.gpu_temp)}°C`;
      setRing($("ring-gpu"), (sn.gpu_temp - 25) / 65);
    }
    if (sn.cpu_load != null) {
      $("s-cpu").textContent = `${Math.round(sn.cpu_load)}%`;
      setRing($("ring-cpu"), sn.cpu_load / 100);
    }
    if (sn.ram_used_gb != null) {
      $("s-ram").textContent = `${Math.round(sn.ram_used_gb)}G`;
      setRing($("ring-ram"), (sn.ram_percent || 0) / 100);
    }

    syncSettingsUI(st.settings);

    const aoSt = st.aorus || {};
    const aoUploading = !!aoSt.uploading;
    const au = st.autostart || {};
    const repBtn = $("btn-replace-trcc");
    if (repBtn && repBtn.dataset.busy !== "1") {
      if (au.wonderscreen_enabled && !au.trcc_enabled) {
        repBtn.classList.add("active-mode");
        repBtn.textContent = "Автозапуск: WonderScreen (TRCC выкл)";
        repBtn.dataset.replaced = "1";
      } else if (au.wonderscreen_enabled && au.trcc_enabled) {
        repBtn.classList.remove("active-mode");
        repBtn.textContent = "Отключить автозапуск TRCC";
        repBtn.dataset.replaced = "0";
      } else {
        repBtn.classList.remove("active-mode");
        repBtn.textContent = "Заменить автозапуск TRCC";
        repBtn.dataset.replaced = "0";
      }
    }
    if ($("btn-send-5090")) $("btn-send-5090").classList.toggle("hidden", !aoSt.connected);
    if ($("aorus-status-lbl")) {
      $("aorus-status-lbl").textContent = aoSt.connected
        ? aoUploading
          ? `Подключён • FW ${aoSt.fw_version || "?"} • Заливка на 5090...`
          : `Подключён • FW ${aoSt.fw_version || "?"} • ${aoSt.is_on ? "ВКЛ" : "ВЫКЛ"} (режим ${aoSt.mode ?? "?"})`
        : aoSt.error || "Не обнаружен (I2C 0x61)";
    }
    setAorusBusy(aoUploading);
    if ($("btn-aorus-mode-gif")) {
      $("btn-aorus-mode-gif").classList.toggle("active-mode", !!aoSt.connected && !!aoSt.is_on && aoSt.mode === 5);
    }
    if ($("btn-aorus-mode-stock")) {
      $("btn-aorus-mode-stock").classList.toggle("active-mode", !!aoSt.connected && !!aoSt.is_on && aoSt.mode === 0);
    }
    if ($("btn-aorus-power")) {
      $("btn-aorus-power").dataset.nextPower = aoSt.is_on ? "0" : "1";
      $("btn-aorus-power").textContent = aoSt.is_on ? "Выключить 5090" : "Включить 5090";
    }

    const rgb = st.rgb_sync || {};
    paletteEditor.update(rgb);
    const devs = rgb.devices || [];
    if ($("rgb-swatch")) {
      const pal = rgb.palette || [];
      if (!rgb.enabled || rgb.mode === "off") {
        $("rgb-swatch").style.background = "#18181b";
        $("rgb-swatch").style.boxShadow = "none";
      } else if (rgb.mode === "sides" && pal.length >= 3) {
        $("rgb-swatch").style.background = `linear-gradient(90deg, ${pal[0]} 50%, ${pal[2]} 50%)`;
        $("rgb-swatch").style.boxShadow = "none";
      } else if (rgb.mode === "gradient" && pal.length >= 3) {
        $("rgb-swatch").style.background = `linear-gradient(90deg, ${pal[0]}, ${pal[1]}, ${pal[2]})`;
        $("rgb-swatch").style.boxShadow = `0 0 10px ${pal[1]}66`;
      } else {
        const col = rgb.live_color || "#22d3ee";
        $("rgb-swatch").style.background = col;
        $("rgb-swatch").style.boxShadow = `0 0 10px ${col}66`;
      }
    }
    if ($("rgb-status-lbl")) {
      const parts = [];
      if (rgb.openrgb_connected) parts.push("OpenRGB OK");
      if (rgb.dram_rain) parts.push("ОЗУ · Дождь");
      if (rgb.razer_connected) parts.push("Chroma OK");
      if (!parts.length) {
        $("rgb-status-lbl").textContent = rgb.openrgb_installed
          ? "OpenRGB SDK выкл — нажми «Запустить OpenRGB»"
          : "Нет активных SDK (OpenRGB / Razer Chroma)";
      } else {
        const suffix = rgb.msi_conflict ? " • конфликт MSI Mystic Light" : "";
        $("rgb-status-lbl").textContent = `${parts.join(" • ")} • ${devs.length} устр.${suffix}`;
      }
    }
    if ($("btn-rgb-openrgb")) {
      $("btn-rgb-openrgb").classList.toggle("hidden", !(rgb.openrgb_installed && !rgb.openrgb_connected));
    }
    if ($("btn-rgb-stop-msi")) {
      $("btn-rgb-stop-msi").classList.toggle("hidden", !rgb.msi_conflict);
    }
    if ($("btn-rgb-restore-msi")) {
      $("btn-rgb-restore-msi").classList.toggle("hidden", !(!rgb.msi_conflict && rgb.msi_installed));
    }
    if ($("rgb-devices")) {
      const key = devs.map((d) => `${d.id}:${d.leds}`).join("|");
      if ($("rgb-devices").dataset.key !== key) {
        $("rgb-devices").dataset.key = key;
        $("rgb-devices").innerHTML = devs.length
          ? ""
          : '<span class="muted">Устройства появятся после подключения OpenRGB / Razer Chroma</span>';
        for (const d of devs) {
          const ch = document.createElement("span");
          ch.className = "rgb-chip";
          const b = document.createElement("b");
          b.textContent = d.type || "RGB";
          ch.append(b, document.createTextNode(`${d.name} (${d.leds} LED)`));
          $("rgb-devices").appendChild(ch);
        }
      }
    }

    const ds = (st.settings && st.settings.daily_sync) || {};
    const syncRunning = !!st.daily_sync_running;
    if ($("btn-daily-sync")) {
      $("btn-daily-sync").disabled = syncRunning;
      $("btn-daily-sync").textContent = syncRunning ? "Обновление..." : "Обновить базу";
    }
    if ($("btn-settings-sync")) {
      $("btn-settings-sync").disabled = syncRunning;
      $("btn-settings-sync").textContent = syncRunning ? "Обновление..." : "Обновить сейчас";
    }
    if ($("daily-sync-info")) {
      $("daily-sync-info").textContent = syncRunning
        ? st.daily_sync_note || "Синхронизация..."
        : ds.last_summary || (st.index_total ? `В автобазе: ${st.index_total} обоев` : "");
    }
    if (wasDailySyncRunning && !syncRunning) {
      loadLibrary();
      if (catalogSource === "daily") loadCatalog(true);
    }
    wasDailySyncRunning = syncRunning;
  } catch {
    // ignore
  }
}

function updatePreviewStream() {
  const img = $("preview-img");
  if (!img) return;
  const want = !document.hidden && currentView === "main";
  if (want === previewStreamActive) return;
  previewStreamActive = want;
  if (previewRetryTimer) {
    clearTimeout(previewRetryTimer);
    previewRetryTimer = null;
  }
  if (want) {
    img.src = `/api/preview.mjpg?t=${Date.now()}`;
  } else {
    img.src = BLANK_IMG;
  }
}

function stopAllCatalogVideos() {
  catalogVideoToken += 1;
  document.querySelectorAll("#cat-grid video").forEach((v) => {
    try {
      v.pause();
      v.removeAttribute("src");
      v.load();
    } catch {}
    v.remove();
  });
  document.querySelectorAll("#cat-grid .cat-thumb-wrap img").forEach((img) => {
    img.classList.remove("hidden");
  });
  document.querySelectorAll("#cat-grid .cat-play-btn").forEach((btn) => {
    btn.disabled = false;
    btn.textContent = "▶";
  });
}

function renderLibrary() {
  const grid = $("lib-grid");
  grid.innerHTML = "";

  const filtered = allLibraryItems.filter((item) => {
    const isMoving = item.kind === "live" || item.kind === "video" || item.kind === "gif" || (item.frame_count || 0) > 1;
    if (libFilter === "live") return isMoving;
    if (libFilter === "media") return !isMoving;
    return true;
  });

  $("lib-count").textContent = `${filtered.length} шт.`;

  for (const item of filtered) {
    const el = document.createElement("div");
    el.className = "lib-item" + (item.id === activeId ? " active" : "");

    const thumb = document.createElement("img");
    thumb.loading = "lazy";
    thumb.decoding = "async";
    thumb.src = `/api/thumb/${encodeURIComponent(item.id)}?t=${Math.floor(item.created_at || 0)}`;
    thumb.alt = item.name;
    el.appendChild(thumb);

    if (item.kind === "live") {
      const pill = document.createElement("span");
      pill.className = "lib-live-dot";
      pill.textContent = "LIVE";
      el.appendChild(pill);
    } else {
      if (item.kind === "video" || item.kind === "gif" || (item.frame_count || 0) > 1) {
        const pill = document.createElement("span");
        pill.className = "lib-video-dot";
        pill.textContent = item.kind === "gif" ? "GIF" : "VIDEO";
        el.appendChild(pill);
      }
      const delBtn = document.createElement("button");
      delBtn.className = "lib-del";
      delBtn.textContent = "✕";
      delBtn.title = "Удалить";
      delBtn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        await fetch(`/api/library/${encodeURIComponent(item.id)}`, { method: "DELETE" });
        await pollStatus();
        await loadLibrary();
      });
      el.appendChild(delBtn);
    }

    const info = document.createElement("div");
    info.className = "lib-info";
    const name = document.createElement("div");
    name.className = "lib-name";
    name.textContent = item.name;
    const tag = document.createElement("div");
    tag.className = "lib-tag";
    const liveMotionOn = !(currentSettings && currentSettings.live_motion === false);
    tag.textContent = item.kind === "live" ? "24 fps" : item.frame_count > 1 ? `${item.fps} fps` : liveMotionOn ? "Фото • Движ." : "Фото";
    info.append(name, tag);

    el.appendChild(info);
    el.addEventListener("click", async () => {
      await apiJson("/api/play", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: item.id }),
      });
      activeId = item.id;
      renderLibrary();
    });
    grid.appendChild(el);
  }
}

async function loadLibrary() {
  const data = await apiJson("/api/library");
  allLibraryItems = data.items || [];
  renderLibrary();
}

async function saveSettings(patch) {
  const res = await apiJson("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  currentSettings = res.settings;
  updateSlideshowButton(currentSettings);
  if ("live_motion" in patch) {
    const liveMotionOn = currentSettings.live_motion !== false;
    if ($("live-motion-toggle")) $("live-motion-toggle").checked = liveMotionOn;
    if ($("set-live-motion")) $("set-live-motion").checked = liveMotionOn;
    renderLibrary();
  }
}

function showProgress(pct, label, sub = "") {
  $("progress-wrap").classList.remove("hidden");
  $("progress-pct").textContent = `${pct}%`;
  $("progress-fill").style.width = `${pct}%`;
  $("progress-label").textContent = label;
  $("progress-sub").textContent = sub;
}

function uploadFile(file) {
  const fps = $("up-fps").value;
  const fit = $("up-fit").value;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", `/api/upload?fps=${encodeURIComponent(fps)}&fit=${encodeURIComponent(fit)}`);
  xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));

  showProgress(1, file.name, "Отправка...");
  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) {
      const p = Math.max(1, Math.round((ev.loaded / ev.total) * 100));
      showProgress(p, file.name, `${(ev.loaded / 1048576).toFixed(1)} / ${(ev.total / 1048576).toFixed(1)} МБ`);
    }
  };
  xhr.onload = () => {
    if (xhr.status !== 200) {
      showProgress(0, "Ошибка загрузки", `HTTP ${xhr.status}`);
      return;
    }
    const { job_id } = JSON.parse(xhr.responseText);
    trackJob(job_id, file.name);
  };
  xhr.onerror = () => showProgress(0, "Ошибка сети", "Не удалось отправить файл");
  xhr.send(file);
}

async function trackJob(jobId, label) {
  while (true) {
    try {
      const job = await apiJson(`/api/job/${jobId}`);
      const sub = job.total_est ? `${job.frame || 0} / ~${job.total_est}` : "";
      showProgress(job.percent || 0, `${label}: ${job.message}`, sub);

      if (job.status === "done") {
        if (job.item_id) activeId = job.item_id;
        await loadLibrary();
        setTimeout(() => $("progress-wrap").classList.add("hidden"), 2200);
        return true;
      }
      if (job.status === "error") {
        setTimeout(() => $("progress-wrap").classList.add("hidden"), 6000);
        return false;
      }
    } catch {
      return false;
    }
    await new Promise((r) => setTimeout(r, 200));
  }
}

function installedWallhavenIds() {
  return new Set(allLibraryItems.map((it) => it.wallhaven_id).filter(Boolean));
}

function installedMoewallsSlugs() {
  return new Set(allLibraryItems.map((it) => it.moewalls_slug).filter(Boolean));
}

function toggleCardVideoPreview(tw, img, playBtn, pageUrl) {
  const existing = tw.querySelector("video");
  if (existing) {
    try {
      existing.pause();
      existing.removeAttribute("src");
      existing.load();
    } catch {}
    existing.remove();
    img.classList.remove("hidden");
    playBtn.textContent = "▶";
    return;
  }
  const tok = catalogVideoToken;
  playBtn.disabled = true;
  playBtn.textContent = "...";
  apiJson(`/api/catalog/live-preview?page_url=${encodeURIComponent(pageUrl)}`)
    .then((res) => {
      if (tok !== catalogVideoToken || currentView !== "catalog" || !tw.isConnected) {
        playBtn.textContent = "▶";
        return;
      }
      if (!res.video_url) throw new Error("no video");
      const vid = document.createElement("video");
      vid.src = res.video_url;
      vid.autoplay = true;
      vid.loop = true;
      vid.muted = true;
      vid.playsInline = true;
      img.classList.add("hidden");
      tw.insertBefore(vid, tw.firstChild);
      playBtn.textContent = "■";
    })
    .catch(() => {
      playBtn.textContent = "▶";
    })
    .finally(() => {
      playBtn.disabled = false;
    });
}

function buildLiveCatalogCard(item, installed) {
  const card = document.createElement("div");
  card.className = "cat-card";

  const tw = document.createElement("div");
  tw.className = "cat-thumb-wrap";
  const img = document.createElement("img");
  img.src = item.thumb;
  img.referrerPolicy = "no-referrer";
  img.loading = "lazy";
  img.decoding = "async";
  const liveBadge = document.createElement("span");
  liveBadge.className = "cat-live-badge";
  liveBadge.textContent = "VIDEO";
  const resBadge = document.createElement("span");
  resBadge.className = "cat-res";
  resBadge.textContent = item.resolution;
  const playBtn = document.createElement("button");
  playBtn.className = "cat-play-btn";
  playBtn.title = "Предпросмотр видео";
  playBtn.textContent = "▶";
  playBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleCardVideoPreview(tw, img, playBtn, item.page_url);
  });
  tw.append(img, liveBadge, resBadge, playBtn);

  const foot = document.createElement("div");
  foot.className = "cat-foot";
  const meta = document.createElement("span");
  meta.className = "cat-meta";
  meta.textContent = item.title;
  meta.title = item.title;
  meta.style.overflow = "hidden";
  meta.style.textOverflow = "ellipsis";
  meta.style.whiteSpace = "nowrap";
  meta.style.maxWidth = "155px";

  const btn = document.createElement("button");
  const isHere = installed.has(item.slug);
  btn.className = "tool-btn " + (isHere ? "" : "primary");
  btn.textContent = isHere ? "В списке ✓" : "На экран";
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.textContent = "...";
    try {
      showProgress(4, item.title, "Загрузка живого видео...");
      const { job_id } = await apiJson("/api/catalog/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          page_url: item.page_url,
          name: item.title,
          source: "moewalls",
          moewalls_slug: item.slug,
          fps: 20,
        }),
      });
      const ok = await trackJob(job_id, item.title);
      btn.textContent = ok ? "На экране ✓" : "Ошибка";
      btn.className = "tool-btn";
    } catch {
      btn.textContent = "Ошибка";
    } finally {
      btn.disabled = false;
    }
  });

  foot.append(meta, btn);
  card.append(tw, foot);
  return card;
}

function buildPhotoCatalogCard(item, installed) {
  const whId = item.wallhaven_id || item.id;
  const card = document.createElement("div");
  card.className = "cat-card";

  const tw = document.createElement("div");
  tw.className = "cat-thumb-wrap";
  const img = document.createElement("img");
  img.src = item.thumb;
  img.referrerPolicy = "no-referrer";
  img.loading = "lazy";
  img.decoding = "async";
  const resBadge = document.createElement("span");
  resBadge.className = "cat-res";
  resBadge.textContent = item.resolution;
  tw.append(img, resBadge);

  const foot = document.createElement("div");
  foot.className = "cat-foot";
  const meta = document.createElement("span");
  meta.className = "cat-meta";
  const mb = item.file_size ? `${(item.file_size / 1048576).toFixed(1)} МБ` : item.category;
  meta.textContent = `#${whId} • ${mb}`;

  const btn = document.createElement("button");
  const isHere = installed.has(whId);
  btn.className = "tool-btn " + (isHere ? "" : "primary");
  btn.textContent = isHere ? "В списке ✓" : "На экран";
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.textContent = "...";
    try {
      showProgress(4, `Wallhaven #${whId}`, "Скачивание...");
      const { job_id } = await apiJson("/api/catalog/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: item.full_url,
          name: `Wallhaven #${whId}`,
          wallhaven_id: whId,
        }),
      });
      const ok = await trackJob(job_id, `#${whId}`);
      btn.textContent = ok ? "На экране ✓" : "Ошибка";
      btn.className = "tool-btn";
    } catch {
      btn.textContent = "Ошибка";
    } finally {
      btn.disabled = false;
    }
  });

  foot.append(meta, btn);
  card.append(tw, foot);
  return card;
}

function maybeLoadMoreCatalog() {
  if ($("view-catalog").classList.contains("hidden")) return;
  if (catalogLoading || catalogPage >= catalogLastPage) return;
  const sentinel = $("cat-sentinel");
  if (!sentinel) return;
  const rect = sentinel.getBoundingClientRect();
  if (rect.top <= window.innerHeight + 450) {
    catalogPage += 1;
    loadCatalog(false);
  }
}

async function loadCatalog(reset = true) {
  if (catalogLoading) return;
  catalogLoading = true;
  let receivedCount = 0;
  const hint = $("cat-loading-hint");
  if (reset) {
    catalogPage = 1;
    stopAllCatalogVideos();
    $("cat-grid").innerHTML = "";
    $("cat-total").textContent = "Загрузка...";
    if (hint) hint.classList.add("hidden");
  } else if (hint) {
    hint.textContent = "Загружаю ещё...";
    hint.classList.remove("hidden");
  }
  const q = $("cat-q").value.trim();

  try {
    const grid = $("cat-grid");
    if (catalogSource === "live") {
      const data = await apiJson(
        `/api/catalog/live?q=${encodeURIComponent(q)}&cat=${encodeURIComponent(liveCategory)}&page=${catalogPage}`
      );
      catalogLastPage = data.last_page || 1;
      $("cat-total").textContent = `${Number(data.total || 0).toLocaleString("ru-RU")}+ живых видео`;
      const installed = installedMoewallsSlugs();
      const items = data.items || [];
      receivedCount = items.length;
      for (const item of items) {
        grid.appendChild(buildLiveCatalogCard(item, installed));
      }
      return;
    }

    if (catalogSource === "daily") {
      const data = await apiJson(
        `/api/catalog/daily?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(dailyKind)}&page=${catalogPage}`
      );
      catalogLastPage = data.last_page || 1;
      const upd = data.updated_date ? ` • обн. ${data.updated_date}` : "";
      $("cat-total").textContent = `${Number(data.total || 0).toLocaleString("ru-RU")} в базе${upd}`;
      const installedSlugs = installedMoewallsSlugs();
      const installedWh = installedWallhavenIds();
      const items = data.items || [];
      receivedCount = items.length;
      for (const item of items) {
        if (item.kind === "video") {
          grid.appendChild(buildLiveCatalogCard(item, installedSlugs));
        } else {
          grid.appendChild(buildPhotoCatalogCard(item, installedWh));
        }
      }
      return;
    }

    const sort = $("cat-sort").value;
    const cat = $("cat-type").value;
    const wide = $("cat-wide").checked ? "1" : "0";
    const data = await apiJson(
      `/api/catalog?q=${encodeURIComponent(q)}&cat=${encodeURIComponent(cat)}&sort=${encodeURIComponent(sort)}&wide=${wide}&page=${catalogPage}`
    );
    catalogLastPage = data.last_page || 1;
    $("cat-total").textContent = `${Number(data.total || 0).toLocaleString("ru-RU")} обоев`;

    const installed = installedWallhavenIds();
    const items = data.items || [];
    receivedCount = items.length;
    for (const item of items) {
      grid.appendChild(buildPhotoCatalogCard(item, installed));
    }
  } catch {
    $("cat-total").textContent = "Ошибка каталога";
  } finally {
    catalogLoading = false;
    if (hint) hint.classList.add("hidden");
    if (receivedCount > 0 && catalogPage < catalogLastPage) {
      setTimeout(maybeLoadMoreCatalog, 150);
    }
  }
}

function switchView(view) {
  currentView = view;
  ["main", "catalog", "settings"].forEach((v) => {
    $(`view-${v}`).classList.toggle("hidden", v !== view);
  });
  document.querySelectorAll("#main-nav .rail-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  if (view !== "catalog") {
    stopAllCatalogVideos();
  }
  updatePreviewStream();
  if (view === "catalog" && !catalogLoadedOnce) {
    catalogLoadedOnce = true;
    loadCatalog(true);
  }
}

function triggerUsbReset(btn) {
  if (btn) btn.disabled = true;
  $("usb-text").textContent = "Сброс USB...";
  apiJson("/api/usb-reset", { method: "POST" })
    .finally(() => {
      setTimeout(() => {
        if (btn) btn.disabled = false;
        pollStatus();
      }, 2800);
    });
}

function wireEvents() {
  const prevImg = $("preview-img");
  if (prevImg) {
    prevImg.addEventListener("error", () => {
      if (previewStreamActive && !document.hidden && currentView === "main") {
        previewStreamActive = false;
        previewRetryTimer = setTimeout(updatePreviewStream, 1500);
      }
    });
  }
  document.addEventListener("visibilitychange", updatePreviewStream);

  $("main-nav").addEventListener("click", (e) => {
    const btn = e.target.closest(".rail-btn");
    if (btn) switchView(btn.dataset.view);
  });

  $("btn-reconnect").addEventListener("click", () => {
    apiJson("/api/reconnect", { method: "POST" }).then(pollStatus);
  });

  $("btn-usb-reset").addEventListener("click", () => triggerUsbReset($("btn-usb-reset")));
  $("btn-panel-reset").addEventListener("click", () => triggerUsbReset($("btn-panel-reset")));
  $("btn-panel-reconnect").addEventListener("click", () => {
    apiJson("/api/reconnect", { method: "POST" }).then(pollStatus);
  });
  if ($("btn-takeover-trcc")) {
    $("btn-takeover-trcc").addEventListener("click", async () => {
      const btn = $("btn-takeover-trcc");
      btn.disabled = true;
      try {
        await apiJson("/api/trcc/takeover", { method: "POST" });
        setTimeout(pollStatus, 1500);
      } finally {
        btn.disabled = false;
      }
    });
  }
  if ($("btn-replace-trcc")) {
    $("btn-replace-trcc").addEventListener("click", async () => {
      const btn = $("btn-replace-trcc");
      const restore = btn.dataset.replaced === "1";
      btn.dataset.busy = "1";
      btn.disabled = true;
      btn.textContent = restore ? "Возвращаю TRCC..." : "Заменяю TRCC...";
      try {
        await apiJson(restore ? "/api/autostart/restore-trcc" : "/api/autostart/replace-trcc", { method: "POST" });
      } finally {
        btn.dataset.busy = "0";
        btn.disabled = false;
        await pollStatus();
      }
    });
  }

  async function pushTo5090() {
    aorusLocalBusy = true;
    setAorusBusy(true);
    try {
      showProgress(5, "RTX 5090 LCD", "Подготовка 320×170...");
      const { job_id } = await apiJson("/api/aorus/push", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: activeId || "" }),
      });
      await trackJob(job_id, "RTX 5090");
    } finally {
      aorusLocalBusy = false;
      setAorusBusy(false);
      pollStatus();
    }
  }
  async function applyAorusSetting(patch, statusText) {
    aorusLocalBusy = true;
    setAorusBusy(true);
    try {
      showProgress(5, "RTX 5090 LCD", statusText);
      const res = await apiJson("/api/aorus/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...patch, apply: true }),
      });
      if (res && res.job_id) {
        await trackJob(res.job_id, "RTX 5090");
      } else {
        $("progress-wrap").classList.add("hidden");
      }
      await pollStatus();
    } catch {
      showProgress(0, "RTX 5090 LCD", "Ошибка применения настройки");
    } finally {
      aorusLocalBusy = false;
      setAorusBusy(false);
    }
  }
  if ($("btn-send-5090")) $("btn-send-5090").addEventListener("click", () => pushTo5090());
  if ($("btn-aorus-push")) $("btn-aorus-push").addEventListener("click", () => pushTo5090());
  if ($("btn-aorus-probe")) {
    $("btn-aorus-probe").addEventListener("click", () => {
      apiJson("/api/aorus/probe", { method: "POST" }).then(pollStatus);
    });
  }
  if ($("btn-aorus-recover")) {
    $("btn-aorus-recover").addEventListener("click", async () => {
      aorusLocalBusy = true;
      setAorusBusy(true);
      try {
        showProgress(5, "Сброс RTX 5090", "Перезапуск экранчика...");
        const { job_id } = await apiJson("/api/aorus/recover", { method: "POST" });
        await trackJob(job_id, "RTX 5090");
        pollStatus();
      } finally {
        aorusLocalBusy = false;
        setAorusBusy(false);
      }
    });
  }
  if ($("btn-aorus-power")) {
    $("btn-aorus-power").addEventListener("click", () => {
      const nextOn = $("btn-aorus-power").dataset.nextPower !== "0";
      apiJson("/api/aorus/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ power: nextOn }),
      }).then(pollStatus);
    });
  }
  if ($("progress-wrap")) {
    $("progress-wrap").addEventListener("click", () => $("progress-wrap").classList.add("hidden"));
  }
  if ($("btn-aorus-mode-gif")) {
    $("btn-aorus-mode-gif").addEventListener("click", () => {
      apiJson("/api/aorus/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: 5, overlay_mask: 0, sensor_feed: false }),
      }).then(pollStatus);
    });
  }
  if ($("btn-aorus-mode-stock")) {
    $("btn-aorus-mode-stock").addEventListener("click", () => {
      apiJson("/api/aorus/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: 0, overlay_mask: 0xff, sensor_feed: true }),
      }).then(pollStatus);
    });
  }
  if ($("aorus-sensor-feed")) {
    $("aorus-sensor-feed").addEventListener("change", () => {
      const on = $("aorus-sensor-feed").checked;
      apiJson("/api/aorus/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sensor_feed: on, overlay_mask: on ? 5 : 0 }),
      }).then(pollStatus);
    });
  }
  if ($("aorus-gif-speed")) {
    $("aorus-gif-speed").addEventListener("change", () => {
      applyAorusSetting(
        { gif_delay_ms: Number($("aorus-gif-speed").value) },
        "Применяю скорость на 5090..."
      );
    });
  }
  if ($("aorus-brightness")) {
    $("aorus-brightness").addEventListener("change", () => {
      applyAorusSetting(
        { brightness: Number($("aorus-brightness").value) },
        "Применяю яркость на 5090..."
      );
    });
  }

  function sendRgbPatch(patch) {
    apiJson("/api/rgb/control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    }).then(pollStatus);
  }
  if ($("rgb-mode-segs")) {
    $("rgb-mode-segs").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg");
      if (!btn) return;
      const mode = btn.dataset.val;
      setSegActive("rgb-mode-segs", mode);
      sendRgbPatch({ enabled: mode !== "off", mode });
    });
  }
  if ($("rgb-color-picker")) {
    $("rgb-color-picker").addEventListener("input", () => {
      setSegActive("rgb-mode-segs", "static");
      sendRgbPatch({ enabled: true, mode: "static", static_color: $("rgb-color-picker").value });
    });
  }
  if ($("rgb-brightness")) {
    $("rgb-brightness").addEventListener("change", () => {
      sendRgbPatch({ brightness: Number($("rgb-brightness").value) });
    });
  }
  if ($("rgb-dram-profile")) {
    $("rgb-dram-profile").addEventListener("change", () => {
      sendRgbPatch({ dram_profile: $("rgb-dram-profile").value });
    });
  }
  if ($("rgb-use-openrgb")) {
    $("rgb-use-openrgb").addEventListener("change", () => {
      sendRgbPatch({ use_openrgb: $("rgb-use-openrgb").checked });
    });
  }
  if ($("rgb-use-razer")) {
    $("rgb-use-razer").addEventListener("change", () => {
      sendRgbPatch({ use_razer: $("rgb-use-razer").checked });
    });
  }
  if ($("btn-rgb-probe")) {
    $("btn-rgb-probe").addEventListener("click", () => {
      apiJson("/api/rgb/probe", { method: "POST" }).then(pollStatus);
    });
  }
  if ($("btn-rgb-openrgb")) {
    $("btn-rgb-openrgb").addEventListener("click", async () => {
      const btn = $("btn-rgb-openrgb");
      btn.disabled = true;
      btn.textContent = "Запуск OpenRGB...";
      try {
        await apiJson("/api/rgb/launch-openrgb", { method: "POST" });
      } finally {
        btn.disabled = false;
        btn.textContent = "Запустить OpenRGB";
        pollStatus();
      }
    });
  }
  if ($("btn-rgb-stop-msi")) {
    $("btn-rgb-stop-msi").addEventListener("click", async () => {
      const btn = $("btn-rgb-stop-msi");
      btn.disabled = true;
      btn.textContent = "Останавливаю MSI...";
      try {
        await apiJson("/api/rgb/stop-msi", { method: "POST" });
      } finally {
        setTimeout(() => {
          btn.disabled = false;
          btn.textContent = "Забрать RGB у MSI";
          pollStatus();
        }, 2500);
      }
    });
  }
  if ($("btn-rgb-restore-msi")) {
    $("btn-rgb-restore-msi").addEventListener("click", async () => {
      const btn = $("btn-rgb-restore-msi");
      btn.disabled = true;
      btn.textContent = "Возвращаю MSI...";
      try {
        await apiJson("/api/rgb/restore-msi", { method: "POST" });
      } finally {
        setTimeout(() => {
          btn.disabled = false;
          btn.textContent = "Вернуть MSI RGB";
          pollStatus();
        }, 2200);
      }
    });
  }

  $("btn-open-catalog").addEventListener("click", () => switchView("catalog"));

  $("live-motion-toggle").addEventListener("change", () => {
    saveSettings({ live_motion: $("live-motion-toggle").checked });
  });
  $("set-live-motion").addEventListener("change", () => {
    saveSettings({ live_motion: $("set-live-motion").checked });
  });

  $("btn-pause").addEventListener("click", () => {
    const ssOn = !!(currentSettings && currentSettings.slideshow && currentSettings.slideshow.enabled);
    saveSettings({ slideshow: { enabled: !ssOn } });
  });

  $("btn-next").addEventListener("click", async () => {
    const res = await apiJson("/api/next", { method: "POST" });
    activeId = res.active_id;
    renderLibrary();
  });

  $("lib-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    libFilter = btn.dataset.filter;
    document.querySelectorAll("#lib-tabs .seg").forEach((t) => t.classList.toggle("active", t === btn));
    renderLibrary();
  });

  const dz = $("drop-zone");
  const fi = $("file-input");
  $("btn-pick-file").addEventListener("click", () => fi.click());
  fi.addEventListener("change", () => {
    if (fi.files && fi.files[0]) uploadFile(fi.files[0]);
    fi.value = "";
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer.files && e.dataTransfer.files[0]) uploadFile(e.dataTransfer.files[0]);
  });

  $("btn-url-install").addEventListener("click", async () => {
    const url = $("url-input").value.trim();
    if (!url) return;
    const btn = $("btn-url-install");
    btn.disabled = true;
    try {
      showProgress(4, "По ссылке", url.slice(0, 50));
      const { job_id } = await apiJson("/api/catalog/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, fps: Number($("up-fps").value), fit: $("up-fit").value }),
      });
      const ok = await trackJob(job_id, "По ссылке");
      if (ok) $("url-input").value = "";
    } catch {
      showProgress(0, "Ошибка", "Нужна прямая ссылка http(s)://");
    } finally {
      btn.disabled = false;
    }
  });

  // Catalog
  $("cat-source-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    catalogSource = btn.dataset.source || "live";
    document.querySelectorAll("#cat-source-tabs .seg").forEach((b) => b.classList.toggle("active", b === btn));
    $("cat-live-presets").classList.toggle("hidden", catalogSource !== "live");
    $("cat-daily-filters").classList.toggle("hidden", catalogSource !== "daily");
    $("cat-presets").classList.toggle("hidden", catalogSource !== "photo");
    $("cat-wallhaven-filters").classList.toggle("hidden", catalogSource !== "photo");
    $("cat-q").placeholder =
      catalogSource === "daily"
        ? "Фильтр по накопленной базе (на русском или англ.)..."
        : "Поиск на русском или англ. (киберпанк, самурай, порше, аниме, космос, дождь, волк)...";
    loadCatalog(true);
  });
  $("btn-daily-sync").addEventListener("click", async () => {
    $("btn-daily-sync").disabled = true;
    $("btn-daily-sync").textContent = "Обновление...";
    await apiJson("/api/daily-sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: true }),
    });
    wasDailySyncRunning = true;
    setTimeout(pollStatus, 600);
  });
  $("btn-settings-sync").addEventListener("click", () => $("btn-daily-sync").click());
  $("daily-sync-enabled").addEventListener("change", () => {
    saveSettings({ daily_sync: { enabled: $("daily-sync-enabled").checked } });
  });
  $("btn-cat-search").addEventListener("click", () => loadCatalog(true));
  $("cat-q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") loadCatalog(true);
  });
  $("cat-live-presets").addEventListener("click", (e) => {
    const btn = e.target.closest(".chip-btn");
    if (!btn) return;
    document.querySelectorAll("#cat-live-presets .chip-btn").forEach((b) => b.classList.toggle("active", b === btn));
    if (btn.dataset.q !== undefined) {
      $("cat-q").value = btn.dataset.q;
    } else {
      liveCategory = btn.dataset.cat || "latest";
      $("cat-q").value = "";
    }
    loadCatalog(true);
  });
  $("cat-daily-filters").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    dailyKind = btn.dataset.kind || "all";
    document.querySelectorAll("#cat-daily-filters .seg").forEach((b) => b.classList.toggle("active", b === btn));
    loadCatalog(true);
  });
  $("cat-presets").addEventListener("click", (e) => {
    const btn = e.target.closest(".chip-btn");
    if (!btn) return;
    document.querySelectorAll("#cat-presets .chip-btn").forEach((b) => b.classList.toggle("active", b === btn));
    $("cat-q").value = btn.dataset.q || "";
    loadCatalog(true);
  });
  ["cat-sort", "cat-type", "cat-wide"].forEach((id) => $(id).addEventListener("change", () => loadCatalog(true)));
  if ("IntersectionObserver" in window && $("cat-sentinel")) {
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) maybeLoadMoreCatalog();
      },
      { rootMargin: "450px 0px" }
    );
    obs.observe($("cat-sentinel"));
  }
  window.addEventListener("scroll", () => {
    if (currentView !== "catalog" || scrollRafPending) return;
    scrollRafPending = true;
    requestAnimationFrame(() => {
      scrollRafPending = false;
      maybeLoadMoreCatalog();
    });
  }, { passive: true });

  // Settings — HUD style cards
  $("ov-style-cards").addEventListener("click", (e) => {
    const card = e.target.closest(".style-card");
    if (!card) return;
    document.querySelectorAll("#ov-style-cards .style-card").forEach((c) => c.classList.toggle("active", c === card));
    saveSettings({ overlay: { style: card.dataset.style } });
  });

  // Settings — 5-point visual position map
  $("ov-pos-map").addEventListener("click", (e) => {
    const dot = e.target.closest(".pos-dot");
    if (!dot) return;
    document.querySelectorAll("#ov-pos-map .pos-dot").forEach((d) => d.classList.toggle("active", d === dot));
    saveSettings({ overlay: { position: dot.dataset.pos } });
  });

  ["ov-enabled", "ov-gpu", "ov-cpu", "ov-ram", "ov-clock"].forEach((id) =>
    $(id).addEventListener("change", () =>
      saveSettings({
        overlay: {
          enabled: $("ov-enabled").checked,
          show_gpu: $("ov-gpu").checked,
          show_cpu: $("ov-cpu").checked,
          show_ram: $("ov-ram").checked,
          show_clock: $("ov-clock").checked,
        },
      })
    )
  );

  // Settings — segmented controls
  $("ss-interval-segs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    const val = Number(btn.dataset.val);
    setSegActive("ss-interval-segs", val);
    saveSettings({ slideshow: val === 0 ? { enabled: false } : { enabled: true, interval_sec: val } });
  });

  $("ss-mode-segs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    setSegActive("ss-mode-segs", btn.dataset.val);
    saveSettings({ slideshow: { mode: btn.dataset.val } });
  });

  $("ss-cat").addEventListener("change", () => {
    saveSettings({ slideshow: { category: $("ss-cat").value } });
  });

  $("btn-fetch").addEventListener("click", async () => {
    const btn = $("btn-fetch");
    btn.disabled = true;
    try {
      showProgress(5, "Wallhaven HD", "Подготовка...");
      const { job_id } = await apiJson("/api/wallpapers/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category: $("ss-cat").value, count: 4 }),
      });
      await trackJob(job_id, "Wallhaven HD");
    } finally {
      btn.disabled = false;
    }
  });

  $("set-res-segs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    setSegActive("set-res-segs", btn.dataset.val);
    const [w, h] = btn.dataset.val.split("x").map(Number);
    saveSettings({ width: w, height: h, auto_resolution: false });
  });

  $("set-rot-segs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    setSegActive("set-rot-segs", btn.dataset.val);
    saveSettings({ rotation: Number(btn.dataset.val), rotation_locked: true });
  });

  $("set-fps-segs").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg");
    if (!btn) return;
    setSegActive("set-fps-segs", btn.dataset.val);
    saveSettings({ fps: Number(btn.dataset.val) });
  });
}

const paletteEditor = (() => {
  const target = $("pal-target"), count = $("pal-count"), style = $("pal-style");
  const state = $("pal-state"), preview = $("pal-preview"), fields = $("pal-colors");
  const board = "MSI MYSTIC LIGHT / IO Shield";
  const defaults = ["#ff304d", "#ffffff", "#2774ff", "#10d39f", "#ffa724", "#b68cff", "#22d3ee", "#ff80bd"];
  const labels = {
    [board]: "Материнская плата · IO Shield",
    "MSI MYSTIC LIGHT / JARGB 1": "Вентиляторы · JARGB 1",
    "MSI MYSTIC LIGHT / JARGB 2": "Подсветка · JARGB 2",
    "MSI MYSTIC LIGHT / JARGB 3": "СЖО · JARGB 3",
  };
  let rgb = {}, colors = [], signature = "", dirty = false, busy = false;
  const find = () => (rgb.palettes || []).find(p => p.target === target.value);
  const info = () => (rgb.palette_targets || []).find(t => t.id === target.value);
  function paint() {
    const bands = colors.map((c,i) => c+" "+100*i/colors.length+"% "+100*(i+1)/colors.length+"%");
    preview.style.background = colors.length === 1 ? colors[0] :
      "linear-gradient(90deg,"+(style.value === "bands" ? bands : colors).join(",")+")";
    style.disabled = colors.length === 1;
    $("pal-reverse").disabled = colors.length === 1;
    $("pal-save").disabled = busy || !info() || !!fields.querySelector(":invalid");
    $("pal-reset").disabled = busy || (!find() && !dirty);
    if (dirty) state.textContent = "Не сохранено";
  }
  function render() {
    fields.replaceChildren();
    count.value = String(colors.length);
    colors.forEach((value,i) => {
      const item = document.createElement("div"), input = document.createElement("input"), hex = document.createElement("input");
      input.type = "color"; input.value = value;
      hex.type = "text"; hex.value = value.toUpperCase(); hex.maxLength = 7;
      hex.pattern = "#?[0-9A-Fa-f]{6}"; hex.required = true; hex.spellcheck = false;
      input.setAttribute("aria-label","Цвет "+(i+1)); hex.setAttribute("aria-label","HEX "+(i+1));
      input.oninput = () => { colors[i] = input.value; hex.value = input.value.toUpperCase(); dirty = true; paint(); };
      hex.oninput = () => {
        if (hex.validity.valid) colors[i] = input.value = "#"+hex.value.replace("#","").toLowerCase();
        dirty = true; paint();
      };
      item.append(input,hex); fields.append(item);
    });
    paint();
  }
  function load() {
    const saved = find(), max = Math.min(8, info()?.count || saved?.colors.length || 1);
    count.replaceChildren();
    for(let i=1;i<=max;i++) count.add(new Option(String(i),String(i)));
    colors = (saved?.colors || defaults.slice(0,2)).slice(0,max);
    style.value = saved?.style || "bands";
    dirty = false;
    state.textContent = saved ? "Своя палитра" : "Общий режим";
    render();
  }
  function update(next) {
    if (busy) return;
    rgb = next;
    const ids = new Set([...(rgb.palette_targets || []).map(t=>t.id), ...(rgb.palettes || []).map(p=>p.target)]);
    const key = JSON.stringify([rgb.palette_targets, rgb.palettes]);
    if (key !== signature && !dirty) {
      signature = key;
      const prior = target.value;
      target.replaceChildren();
      for (const id of ids) {
        const saved = (rgb.palettes || []).some(p=>p.target===id);
        target.add(new Option((saved ? "● " : "")+(labels[id] || id),id));
      }
      if (ids.has(prior)) target.value = prior;
      else if (ids.has(board)) target.value = board;
      load();
    }
    $("pal-hint").textContent = !rgb.use_openrgb || !rgb.openrgb_connected ? "Включите OpenRGB и обновите устройства." :
      !info() ? "Устройство не подключено." :
      !rgb.enabled || rgb.mode === "off" ? "Подсветка выключена. Выберите общий режим вверху, чтобы увидеть цвета." :
      "Своя палитра сохраняется при смене обоев. «Общий режим» возвращает синхронизацию." +
      (/dram|fury/i.test(target.value) ? " Ручные цвета отключают дождь на ОЗУ." :
       target.value.includes("JARGB") ? " Вентиляторы на одном разветвителе могут повторять рисунок." : "");
    $("pal-save").disabled = !info() || !!fields.querySelector(":invalid");
  }
  async function save(reset) {
    if (busy || !target.value) return;
    const palettes = (rgb.palettes || []).filter(p=>p.target!==target.value);
    if (!reset) palettes.push({target:target.value,style:style.value,colors:[...colors]});
    busy = true;
    $("palette-editor").inert = true;
    try {
      const reply = await apiJson("/api/rgb/control", {method:"POST", headers:{"Content-Type":"application/json"},body:JSON.stringify({palettes})});
      busy = false; dirty = false; signature = "";
      update(reply.rgb_sync);
      state.textContent = reset ? "Общий режим" : "Сохранено";
    } catch {
      state.textContent = "Не удалось сохранить. Повторите попытку.";
    } finally { busy = false; $("palette-editor").inert = false; }
  }
  target.onchange = () => { load(); update(rgb); };
  count.onchange = () => {
    const n = Number(count.value);
    colors = colors.slice(0,n);
    while(colors.length<n) colors.push(defaults[colors.length]);
    dirty = true; render();
  };
  style.onchange = () => { dirty = true; paint(); };
  $("pal-reverse").onclick = () => { colors.reverse(); dirty = true; render(); };
  $("pal-white").onclick = () => { colors = [target.value === board ? "#ffbf80" : "#ffffff"]; dirty = true; render(); };
  $("pal-off").onclick = () => { colors = ["#000000"]; dirty = true; render(); };
  $("pal-save").onclick = () => save(false);
  $("pal-reset").onclick = () => save(true);
  return {update};
})();

wireEvents();
pollStatus().then(loadLibrary);
setInterval(pollStatus, 1000);
updatePreviewStream();
