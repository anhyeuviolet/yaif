/* Yet Another Image Finder Studio — Client Logic */
(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    data: null,
    selectedDrives: null,
    queryBlob: null,
    queryImageUrl: null,
    queryImgObj: null,
    queryPath: "",
    detWidth: 0,
    detHeight: 0,
    detectedBoxes: [],
    selectedBoxIndex: null,
    cropNorm: null,
    hits: [],
    selectedHitIndex: -1,
    lbIndex: -1,
    selectedModel: null,
    yoloPresets: [],
    updateInfo: null,
    updateDismissed: false,
    cloudScheme: "gdrive", // "gdrive" | "onedrive"
    cloudAccount: null,
    cloudStack: [],        // [{ref, name}]
    cloudCurrent: null,
    quickSources: null,
  };

  // ---------------- Toast & API helpers ----------------
  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("#toast-stack").appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : {}; } catch { json = { detail: text }; }
    if (!res.ok) {
      throw new Error((json && (json.detail || json.message)) || `HTTP ${res.status}`);
    }
    return json;
  }

  function fmtSize(b) {
    if (!b) return "0 B";
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    let v = b;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(i ? 1 : 0)} ${u[i]}`;
  }

  // ---------------- Navigation & Theme ----------------
  function switchTab(name) {
    $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
    document.dispatchEvent(new CustomEvent("yaif:tab", { detail: name }));
  }

  $$(".nav-item").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  $("#btn-theme").addEventListener("click", async () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { await api("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ theme: next }) }); } catch {}
  });

  // ---------------- Load State & SSE ----------------
  async function loadState() {
    const data = await api("/api/state");
    state.data = data;
    applyState(data);
    if (window.YAIF.files) window.YAIF.files.applyCatalog(data.catalog);
  }

  function applyState(d) {
    $("#brand-ver").textContent = `v${d.version}`;
    const eng = d.engine || {};
    const cfg = d.config || {};
    document.documentElement.setAttribute("data-theme", cfg.theme || "dark");

    $("#sb-global").textContent = (eng.global_count || 0).toLocaleString();
    $("#sb-objects").textContent = (eng.objects_count || 0).toLocaleString();
    $("#sb-model").textContent = eng.model || cfg.clip_model || "ViT-B-32";

    const curM = (eng.model || cfg.clip_model || "").toLowerCase();
    const isVi = curM.includes("siglip") || curM.includes("xlm") || curM.includes("nllb");
    const badge = $("#lang-badge");
    badge.textContent = isVi ? "VI / EN" : "EN";
    badge.classList.toggle("vi", isVi);
    $("#txt-query").placeholder = isVi
      ? "vd: ghế bành gỗ, đèn thả trần, mặt tiền hiện đại..."
      : "vd: wooden armchair, pendant lamp, modern facade...";

    const modes = eng.modes || [];
    if (modes.length && !modes.includes(getActiveMode())) {
      $$("#mode-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === modes[0]));
    }

    // Search drives (live-synced!)
    const driveItems = eng.drive_items || (eng.drives || []).map((v) => ({ value: v, label: v, cloud: false }));
    const drives = driveItems.map((x) => x.value);
    if (state.selectedDrives === null) {
      state.selectedDrives = new Set(drives);
    } else {
      const prevKnown = new Set(state._knownDrives || []);
      for (const drv of drives) {
        if (!prevKnown.has(drv)) state.selectedDrives.add(drv);
      }
    }
    state._knownDrives = drives;

    const chipsWrap = $("#drive-chips");
    chipsWrap.innerHTML = "";
    if (!driveItems.length) {
      chipsWrap.innerHTML = '<span class="muted small">Chưa có index</span>';
    } else {
      for (const item of driveItems) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "drive-chip" + (state.selectedDrives.has(item.value) ? " active" : "");
        b.textContent = item.cloud ? `☁ ${item.label}` : item.label;
        b.title = item.value;
        b.addEventListener("click", () => {
          if (state.selectedDrives.has(item.value)) state.selectedDrives.delete(item.value);
          else state.selectedDrives.add(item.value);
          b.classList.toggle("active");
        });
        chipsWrap.appendChild(b);
      }
    }

    // Labels dropdown
    const lblSel = $("#flt-label");
    const prevLbl = lblSel.value;
    lblSel.innerHTML = '<option value="">Tất cả vật thể</option>';
    for (const lbl of eng.labels || []) {
      const opt = document.createElement("option");
      opt.value = lbl;
      opt.textContent = lbl;
      lblSel.appendChild(opt);
    }
    if (prevLbl) lblSel.value = prevLbl;

    // Library roots & Shards
    renderRoots(cfg.root_items || (cfg.image_roots || []).map((r) => ({ raw: r, display: r, kind: "local" })));
    renderShards(eng.shards || []);
    $("#lib-index-dir").value = cfg.index_directory || "";
    $("#lib-scan-mode").value = cfg.scan_mode || "both";

    // Maintenance stats
    $("#mnt-global").textContent = (eng.global_count || 0).toLocaleString();
    $("#mnt-objects").textContent = (eng.objects_count || 0).toLocaleString();
    $("#mnt-model").textContent = `${eng.model || "—"}`;
    const cache = d.cache || {};
    $("#mnt-cache").textContent = `${fmtSize(cache.size_bytes || 0)} (${cache.count || 0})`;

    // Settings
    state.selectedModel = { model: cfg.clip_model, pretrained: cfg.clip_pretrained };
    renderModels(d.model_presets || [], cfg, eng);
    state.yoloPresets = d.yolo_presets || [];
    renderYoloPresets(state.yoloPresets, cfg.yolo_model);
    $("#set-device").value = cfg.device || "auto";
    $("#set-batch").value = cfg.batch_size || 64;
    $("#set-workers").value = cfg.workers || 0;
    $("#set-conf").value = cfg.det_conf || 0.25;
    $("#set-imgsz").value = String(cfg.det_imgsz || 640);
    $("#set-port").value = cfg.port || 7860;
    $("#set-net-workers").value = cfg.network_workers || 4;
    $("#set-cloud-size").value = String(cfg.cloud_index_size || 1024);
    $("#set-thumb-cache-mb").value = cfg.thumb_cache_mb || 512;
    $("#set-download-cloud").checked = Boolean(cfg.download_cloud_files);

    const st = cfg.startup || {};
    $("#set-autostart").checked = Boolean(d.autostart && d.autostart.effective);
    $("#set-autostart").disabled = !(d.autostart && d.autostart.supported);
    $("#set-start-min").checked = Boolean(st.start_minimized);
    $("#set-auto-index").checked = Boolean(st.auto_index_on_start);
    $("#set-auto-new").checked = st.auto_index_new !== false;
    $("#set-min-tray").checked = Boolean(st.minimize_to_tray);
    $("#set-auto-update").checked = st.auto_check_updates !== false;
    updateAutoUpdateUI(d.update);
    const an = $("#autostart-note");
    if (d.autostart && d.autostart.disabled_by_user) {
      an.textContent = "⚠ Đang bị tắt trong Task Manager › Startup apps. Tích lại để bật.";
    } else if (d.autostart && d.autostart.enabled) {
      an.textContent = `✔ Đang bật (${d.autostart.method}).`;
    } else {
      an.textContent = "";
    }

    // Jobs & Logs
    updateJobUI(d.jobs && d.jobs.index);
    if (Array.isArray(d.logs) && !$("#log-console").textContent) {
      $("#log-console").textContent = d.logs.join("\n") + (d.logs.length ? "\n" : "");
      $("#log-console").scrollTop = $("#log-console").scrollHeight;
    }

    // Cloud status (Google Drive + OneDrive)
    const cl = d.cloud || {};
    const gd = cl.gdrive || {};
    const od = cl.onedrive || {};
    $("#gd-client-badge").textContent = gd.configured ? "Đã cấu hình" : "Chưa cấu hình";
    $("#od-client-badge").textContent = od.configured ? "Đã cấu hình" : "Chưa cấu hình";
    if (gd.client_id && !$("#gd-cid").value) $("#gd-cid").value = gd.client_id;
    if (od.client_id && !$("#od-cid").value) $("#od-cid").value = od.client_id;
    if (od.tenant) $("#od-tenant").value = od.tenant;
    renderCloudModalAccounts();
  }

  function normLocalPath(p) {
    return String(p || "").replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  }

  function renderQuickSources(rootItems) {
    const wrap = $("#quick-sources");
    const chips = $("#quick-chips");
    if (!wrap || !chips) return;
    const all = state.quickSources || [];
    const existing = new Set((rootItems || []).map((it) => normLocalPath(it.raw)));
    const avail = all.filter((item) => !existing.has(normLocalPath(item.path)));
    chips.innerHTML = "";
    if (!avail.length) {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");
    for (const item of avail) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "quick-chip";
      const icon = item.kind === "drive" ? "💽" : item.kind === "smb" ? "🌐" : (item.kind === "cloud_local" ? "☁" : "🖼");
      btn.textContent = `➕ ${icon} ${item.label}`;
      btn.title = item.path;
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const added = await api("/api/roots/add", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: item.path }),
          });
          toast(item.kind === "drive" ? `Đã thêm ${added.path} để tìm tệp. Không phân tích ảnh cả ổ.` : `Đã thêm: ${added.path}`);
          await loadState();
        } catch (e) {
          toast(e.message, "err");
          btn.disabled = false;
        }
      });
      chips.appendChild(btn);
    }
  }

  async function loadQuickSources() {
    try {
      const res = await api("/api/sources/quick");
      state.quickSources = Array.isArray(res.items) ? res.items : [];
    } catch {
      state.quickSources = [];
    }
    const cfg = (state.data && state.data.config) || {};
    const roots = cfg.root_items || (cfg.image_roots || []).map((r) => ({ raw: r, display: r, kind: "local" }));
    renderQuickSources(roots);
  }

  function renderRoots(rootItems) {
    const ul = $("#root-list");
    ul.innerHTML = "";
    if (!rootItems.length) {
      ul.innerHTML = '<li class="root-empty">Chưa có thư mục nào. Hãy bấm “➕ Thêm thư mục…” hoặc chọn nhanh gợi ý bên dưới.</li>';
    } else {
      for (const item of rootItems) {
        const li = document.createElement("li");
        li.className = "root-item";
        const badge = item.kind === "gdrive" ? "☁ Drive"
          : (item.kind === "onedrive" ? "☁ OneDrive"
            : (item.kind === "smb" ? "🌐 SMB" : "📁 Local"));
        li.innerHTML = `<div class="root-info"><span class="root-badge">${badge}</span><span class="root-path"></span></div>`;
        li.querySelector(".root-path").textContent = item.display || item.raw;
        const use = document.createElement("div");
        use.className = "root-use";
        for (const [key, label, tip] of [["images", "Ảnh", "Tạo index AI để tìm bằng hình và mô tả"], ["files", "Tệp", "Lập danh sách tên để tìm mọi loại tệp"]]) {
          if (key === "files" && !item.files_supported) continue;
          const lb = document.createElement("label");
          lb.title = tip;
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = Boolean(item[key]);
          cb.addEventListener("change", async () => {
            try {
              await api("/api/roots/use", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ path: item.raw, images: item.images, files: item.files, [key]: cb.checked }),
              });
            } catch (e) { toast(e.message, "err"); }
            await loadState();
          });
          lb.append(cb, ` ${label}`);
          use.appendChild(lb);
        }
        if (item.files) {
          const s = document.createElement("span");
          s.className = "muted small";
          s.dataset.rootStatus = item.raw;
          use.appendChild(s);
        }
        li.appendChild(use);
        const btn = document.createElement("button");
        btn.className = "btn-ghost btn-xs";
        btn.textContent = "Gỡ";
        btn.addEventListener("click", async () => {
          await api("/api/roots/remove", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: item.raw }) });
          await loadState();
        });
        li.appendChild(btn);
        ul.appendChild(li);
      }
    }
    if (state.quickSources === null) loadQuickSources();
    else renderQuickSources(rootItems);
  }

  function renderShards(shards) {
    const card = $("#shard-card");
    const ul = $("#shard-list");
    if (!card || !ul) return;
    if (!shards || !shards.length) {
      card.classList.add("hidden");
      ul.innerHTML = "";
      return;
    }
    card.classList.remove("hidden");
    ul.innerHTML = "";
    for (const s of shards) {
      const li = document.createElement("li");
      li.className = "root-item";
      const isLocalActive = Boolean(s.active_binding && !s.foreign_offline);
      const badgeCls = isLocalActive ? "local" : "foreign";
      const badgeTxt = isLocalActive ? "✔ Máy này" : (s.foreign_offline ? "🔒 Từ máy khác · Đang bảo toàn" : "🌐 Khác");
      const info = document.createElement("div");
      info.className = "root-info";
      info.innerHTML = `<span class="shard-badge ${badgeCls}">${badgeTxt}</span><div><div class="root-path"></div><div class="shard-meta"></div></div>`;
      info.querySelector(".root-path").textContent = s.display_label || s.resolved_root || s.shard_id;
      info.querySelector(".shard-meta").textContent = `${s.global_count || 0} toàn ảnh · ${s.objects_count || 0} vật thể · ${(s.machines || []).length} máy (${s.shard_id})`;
      const acts = document.createElement("div");
      acts.className = "shard-actions";

      const btnBind = document.createElement("button");
      btnBind.type = "button";
      btnBind.className = "btn-secondary btn-xs";
      btnBind.textContent = "🔗 Gắn thư mục…";
      btnBind.addEventListener("click", async () => {
        const picked = await api("/api/dialog/folder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title: `Gắn thư mục cho ${s.shard_id}` }),
        });
        if (!picked.path) return;
        try {
          const r = await api("/api/shards/bind", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ shard_id: s.shard_id, local_root: picked.path, add_to_roots: true }),
          });
          toast(`Đã gắn shard → ${r.resolved_root}`);
          await loadState();
        } catch (err) { toast(err.message, "err"); }
      });

      const btnDel = document.createElement("button");
      btnDel.type = "button";
      btnDel.className = "btn-ghost btn-xs";
      btnDel.textContent = "Xoá shard";
      btnDel.addEventListener("click", async () => {
        if (!confirm(`Xoá vĩnh viễn shard "${s.display_label || s.shard_id}" khỏi index?`)) return;
        try {
          await api(`/api/shards/${encodeURIComponent(s.shard_id)}`, { method: "DELETE" });
          toast(`Đã xoá shard ${s.shard_id}`);
          await loadState();
        } catch (err) { toast(err.message, "err"); }
      });

      acts.appendChild(btnBind);
      acts.appendChild(btnDel);
      li.appendChild(info);
      li.appendChild(acts);
      ul.appendChild(li);
    }
  }

  function renderModels(presets, cfg, eng) {
    const grid = $("#model-grid");
    grid.innerHTML = "";
    for (const p of presets) {
      const active = p.model === state.selectedModel.model && p.pretrained === state.selectedModel.pretrained;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "model-card" + (active ? " active" : "");
      btn.innerHTML = `
        <div class="model-card-title">${p.label}</div>
        <div class="model-card-desc">${p.desc}</div>
        <div class="model-tags">
          <span class="tag ${p.multilingual ? "vi" : ""}">${p.multilingual ? "Tiếng Việt + Đa ngôn ngữ" : "Tiếng Anh"}</span>
          <span class="tag">${p.dim}d</span>
        </div>`;
      btn.addEventListener("click", () => {
        state.selectedModel = { model: p.model, pretrained: p.pretrained };
        renderModels(presets, cfg, eng);
      });
      grid.appendChild(btn);
    }
    const hasIdx = (eng.global_count || 0) + (eng.objects_count || 0) > 0;
    const mismatch = hasIdx && (state.selectedModel.model !== eng.model || state.selectedModel.pretrained !== eng.pretrained);
    $("#model-mismatch-warn").classList.toggle("hidden", !mismatch);
    if (mismatch) {
      $("#mismatch-detail").textContent = `${eng.model}/${eng.pretrained}`;
    }
  }

  function renderYoloPresets(presets, current) {
    const sel = $("#set-yolo-model");
    if (!sel) return;
    sel.innerHTML = "";
    for (const p of presets) {
      const opt = document.createElement("option");
      opt.value = p.weights;
      opt.textContent = p.label;
      sel.appendChild(opt);
    }
    if (current) sel.value = current;
    const picked = presets.find((x) => x.weights === sel.value) || presets[0];
    $("#yolo-model-desc").textContent = picked ? picked.desc : "";
  }

  function updateAutoUpdateUI(u) {
    if (!u) return;
    state.updateInfo = u;
    const stEl = $("#update-settings-status");
    if (stEl) {
      if (u.available) {
        stEl.textContent = `★ Có bản mới v${u.latest_version} (đang dùng v${u.current_version}).`;
      } else if (u.error) {
        stEl.textContent = `⚠ ${u.error} (đang dùng v${u.current_version})`;
      } else if (u.message) {
        stEl.textContent = u.message;
      } else {
        stEl.textContent = `Phiên bản hiện tại: v${u.current_version}`;
      }
    }

    const banner = $("#update-banner");
    const showBanner = Boolean(u.available && !state.updateDismissed);
    banner.classList.toggle("hidden", !showBanner);
    if (showBanner) {
      $("#update-banner-text").textContent = u.state === "downloading"
        ? (u.message || `Đang tải v${u.latest_version}…`)
        : (u.state === "ready"
          ? `✔ Đã tải xong v${u.latest_version} — sẵn sàng cài đặt!`
          : `★ Đã có phiên bản mới v${u.latest_version} (hiện tại v${u.current_version})`);
      $("#btn-banner-update").textContent = u.state === "ready" ? "🚀 Cài đặt ngay" : "Xem & Cập nhật";
    }

    $("#upd-title").textContent = u.available
      ? `Có bản cập nhật mới: v${u.latest_version}`
      : `Kiểm tra cập nhật (v${u.current_version})`;
    $("#upd-summary").textContent = u.available
      ? `Phiên bản hiện tại: v${u.current_version} → Phiên bản mới: v${u.latest_version}` + (u.installer_size ? ` (${fmtSize(u.installer_size)})` : "")
      : (u.message || `Bạn đang dùng phiên bản mới nhất v${u.current_version}.`);

    const notesEl = $("#upd-notes");
    if (u.release_notes) {
      notesEl.textContent = u.release_notes;
      notesEl.classList.remove("hidden");
    } else {
      notesEl.classList.add("hidden");
    }

    const shaEl = $("#upd-sha");
    if (u.sha256) {
      shaEl.textContent = `SHA-256: ${u.sha256}`;
      shaEl.classList.remove("hidden");
    } else {
      shaEl.classList.add("hidden");
    }

    const isDl = u.state === "downloading";
    const isReady = u.state === "ready";
    $("#upd-prog").classList.toggle("hidden", !isDl && !isReady);
    $("#upd-prog-fill").style.width = `${u.progress || 0}%`;
    $("#upd-prog-msg").textContent = u.message || "";
    $("#upd-source-hint").classList.toggle("hidden", !u.available || Boolean(u.frozen));
    $("#upd-msg").textContent = u.error || "";

    const webBtn = $("#btn-upd-web");
    if (u.release_url) {
      webBtn.href = u.release_url;
      webBtn.classList.remove("hidden");
    } else {
      webBtn.classList.add("hidden");
    }
    $("#btn-upd-cancel").classList.toggle("hidden", !isDl);
    $("#btn-upd-download").classList.toggle("hidden", !(u.available && u.can_auto_install && !isDl && !isReady));
    $("#btn-upd-install").classList.toggle("hidden", !isReady);
  }

  function updateJobUI(job) {
    if (!job) return;
    const running = Boolean(job.running);
    $("#job-bar").classList.toggle("hidden", !running);
    $("#btn-start-index").classList.toggle("hidden", running);
    $("#btn-stop-index").classList.toggle("hidden", !running);
    if (running) {
      $("#job-bar-msg").textContent = job.message || "Đang xử lý…";
      const pct = job.total > 0 ? Math.min(100, Math.round((job.done / job.total) * 100)) : 20;
      $("#job-bar-fill").style.width = `${pct}%`;
    }
  }

  function connectSSE() {
    const es = new EventSource("/api/events");
    es.addEventListener("log", (e) => {
      const d = JSON.parse(e.data);
      const pre = $("#log-console");
      pre.textContent += (d.line || d.text) + "\n";
      if (pre.textContent.length > 200000) {
        pre.textContent = pre.textContent.slice(-150000);
      }
      pre.scrollTop = pre.scrollHeight;
    });
    es.addEventListener("index_progress", (e) => updateJobUI(JSON.parse(e.data)));
    es.addEventListener("update_status", (e) => updateAutoUpdateUI(JSON.parse(e.data)));
    es.addEventListener("state_changed", () => loadState());
    es.addEventListener("catalog_status", (e) => window.YAIF.files && window.YAIF.files.applyCatalog(JSON.parse(e.data)));
    es.addEventListener("catalog_changed", () => window.YAIF.files && window.YAIF.files.catalogChanged());
    es.onerror = () => {
      es.close();
      setTimeout(connectSSE, 3000);
    };
  }

  // ---------------- Query Image Canvas & Large Cropper ----------------
  const canvas = $("#query-canvas");
  const modalCanvas = $("#crop-modal-canvas");

  function normBoxOf(b) {
    if (b && Array.isArray(b.norm) && b.norm.length === 4) {
      return b.norm;
    }
    const dw = state.detWidth || (state.queryImgObj && (state.queryImgObj.naturalWidth || state.queryImgObj.width)) || 1;
    const dh = state.detHeight || (state.queryImgObj && (state.queryImgObj.naturalHeight || state.queryImgObj.height)) || 1;
    const [x1, y1, x2, y2] = (b && b.box) || [0, 0, 0, 0];
    return [x1 / dw, y1 / dh, x2 / dw, y2 / dh];
  }

  function handleCenters(rectPx) {
    const [x1, y1, x2, y2] = rectPx;
    const mx = (x1 + x2) / 2;
    const my = (y1 + y2) / 2;
    return [
      { id: "nw", x: x1, y: y1, cursor: "nwse-resize" },
      { id: "n", x: mx, y: y1, cursor: "ns-resize" },
      { id: "ne", x: x2, y: y1, cursor: "nesw-resize" },
      { id: "e", x: x2, y: my, cursor: "ew-resize" },
      { id: "se", x: x2, y: y2, cursor: "nwse-resize" },
      { id: "s", x: mx, y: y2, cursor: "ns-resize" },
      { id: "sw", x: x1, y: y2, cursor: "nesw-resize" },
      { id: "w", x: x1, y: my, cursor: "ew-resize" },
    ];
  }

  function drawCropCanvas(targetCanvas, previewNorm = null) {
    const im = state.queryImgObj;
    if (!im || !targetCanvas) return;
    const cctx = targetCanvas.getContext("2d");
    const w = im.naturalWidth || im.width;
    const h = im.naturalHeight || im.height;
    targetCanvas.width = w;
    targetCanvas.height = h;
    cctx.clearRect(0, 0, w, h);
    cctx.drawImage(im, 0, 0, w, h);

    state.detectedBoxes.forEach((b, idx) => {
      const [nx1, ny1, nx2, ny2] = normBoxOf(b);
      const x1 = nx1 * w;
      const y1 = ny1 * h;
      const x2 = nx2 * w;
      const y2 = ny2 * h;
      const isSel = !state.cropNorm && !previewNorm && state.selectedBoxIndex === idx;
      cctx.save();
      cctx.strokeStyle = isSel ? "#f59e0b" : "rgba(56, 189, 248, 0.85)";
      cctx.lineWidth = Math.max(2, Math.round(w / 240));
      if (!isSel) cctx.setLineDash([6, 4]);
      cctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      cctx.fillStyle = isSel ? "#f59e0b" : "rgba(56, 189, 248, 0.92)";
      cctx.font = `bold ${Math.max(12, Math.round(w / 34))}px sans-serif`;
      const tag = `${b.label} ${Math.round(b.conf * 100)}%`;
      const tw = cctx.measureText(tag).width + 8;
      const th = Math.max(18, Math.round(w / 24));
      cctx.fillRect(x1, Math.max(0, y1 - th), tw, th);
      cctx.fillStyle = "#0b0e13";
      cctx.fillText(tag, x1 + 4, Math.max(th - 4, y1 - 4));
      cctx.restore();
    });

    const activeNorm = previewNorm || state.cropNorm;
    if (activeNorm) {
      const rect = [activeNorm[0] * w, activeNorm[1] * h, activeNorm[2] * w, activeNorm[3] * h];
      if (rect[2] - rect[0] > 4 && rect[3] - rect[1] > 4) {
        cctx.save();
        cctx.fillStyle = "rgba(0,0,0,0.48)";
        cctx.fillRect(0, 0, w, h);
        cctx.clearRect(rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]);
        cctx.drawImage(
          im,
          rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1],
          rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1],
        );
        cctx.strokeStyle = "#f59e0b";
        cctx.lineWidth = Math.max(2, Math.round(w / 220));
        cctx.strokeRect(rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]);

        const hs = Math.max(8, Math.round(Math.min(w, h) / 48));
        cctx.fillStyle = "#f59e0b";
        cctx.strokeStyle = "#0b0e13";
        cctx.lineWidth = Math.max(1.5, Math.round(w / 450));
        for (const hd of handleCenters(rect)) {
          cctx.fillRect(hd.x - hs / 2, hd.y - hs / 2, hs, hs);
          cctx.strokeRect(hd.x - hs / 2, hd.y - hs / 2, hs, hs);
        }
        cctx.restore();
      }
    }
  }

  function updateCropStatusUI() {
    const im = state.queryImgObj;
    const hasSel = Boolean(state.cropNorm || state.selectedBoxIndex !== null);
    $("#btn-clear-crop").classList.toggle("hidden", !hasSel);
    $("#btn-modal-clear-crop").classList.toggle("hidden", !hasSel);
    $("#btn-box-to-crop").classList.toggle("hidden", state.selectedBoxIndex === null || Boolean(state.cropNorm));

    const badge = $("#crop-dims-badge");
    const modalDims = $("#crop-modal-dims");
    if (!im) {
      badge.classList.add("hidden");
      modalDims.textContent = "Toàn bộ ảnh";
      return;
    }
    const w = im.naturalWidth || im.width;
    const h = im.naturalHeight || im.height;
    if (state.cropNorm) {
      const cw = Math.round((state.cropNorm[2] - state.cropNorm[0]) * w);
      const ch = Math.round((state.cropNorm[3] - state.cropNorm[1]) * h);
      const pct = Math.round(((cw * ch) / Math.max(1, w * h)) * 100);
      const txt = `${cw}×${ch}px (${pct}%)`;
      badge.textContent = txt;
      badge.classList.remove("hidden");
      modalDims.textContent = `Ảnh gốc: ${w}×${h}px · Vùng khoanh: ${txt}`;
    } else if (state.selectedBoxIndex !== null && state.detectedBoxes[state.selectedBoxIndex]) {
      const b = state.detectedBoxes[state.selectedBoxIndex];
      const txt = `Vật thể: ${b.label} (${Math.round(b.conf * 100)}%)`;
      badge.textContent = txt;
      badge.classList.remove("hidden");
      modalDims.textContent = `Ảnh gốc: ${w}×${h}px · ${txt}`;
    } else {
      badge.textContent = `Toàn ảnh ${w}×${h}px`;
      badge.classList.remove("hidden");
      modalDims.textContent = `Ảnh gốc: ${w}×${h}px · Đang tìm toàn ảnh`;
    }
  }

  function renderDetectedChipsInto(wrap) {
    if (!wrap) return;
    wrap.innerHTML = "";
    state.detectedBoxes.forEach((b, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "det-chip" + (!state.cropNorm && state.selectedBoxIndex === idx ? " active" : "");
      btn.textContent = `${b.label} (${Math.round(b.conf * 100)}%)`;
      btn.addEventListener("click", () => {
        state.cropNorm = null;
        state.selectedBoxIndex = idx;
        syncAllCropViews();
      });
      wrap.appendChild(btn);
    });
  }

  function syncAllCropViews(previewNorm = null) {
    drawCropCanvas(canvas, previewNorm);
    if (!$("#modal-crop").classList.contains("hidden")) {
      drawCropCanvas(modalCanvas, previewNorm);
    }
    renderDetectedChipsInto($("#detected-chips"));
    renderDetectedChipsInto($("#crop-modal-chips"));
    updateCropStatusUI();
  }

  function bindCropCanvas(el) {
    let op = null; // { mode: "draw"|"move"|"resize", handle, downClientX, downClientY, startNorm, origCrop, curNorm }

    function normCoords(e) {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) return { x: 0, y: 0, r };
      return {
        x: Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)),
        y: Math.max(0, Math.min(1, (e.clientY - r.top) / r.height)),
        r,
      };
    }

    function hitHandleClient(e, r) {
      if (!state.cropNorm) return null;
      const rectClient = [
        r.left + state.cropNorm[0] * r.width,
        r.top + state.cropNorm[1] * r.height,
        r.left + state.cropNorm[2] * r.width,
        r.top + state.cropNorm[3] * r.height,
      ];
      for (const hd of handleCenters(rectClient)) {
        if (Math.abs(e.clientX - hd.x) <= 10 && Math.abs(e.clientY - hd.y) <= 10) {
          return hd;
        }
      }
      return null;
    }

    el.addEventListener("mousedown", (e) => {
      if (!state.queryImgObj || e.button !== 0) return;
      const pt = normCoords(e);
      const hd = hitHandleClient(e, pt.r);
      if (hd) {
        op = {
          mode: "resize",
          handle: hd.id,
          downClientX: e.clientX,
          downClientY: e.clientY,
          startNorm: pt,
          origCrop: [...state.cropNorm],
          curNorm: [...state.cropNorm],
        };
        return;
      }
      if (
        state.cropNorm
        && pt.x >= state.cropNorm[0] && pt.x <= state.cropNorm[2]
        && pt.y >= state.cropNorm[1] && pt.y <= state.cropNorm[3]
      ) {
        op = {
          mode: "move",
          downClientX: e.clientX,
          downClientY: e.clientY,
          startNorm: pt,
          origCrop: [...state.cropNorm],
          curNorm: [...state.cropNorm],
        };
        return;
      }
      op = {
        mode: "draw",
        downClientX: e.clientX,
        downClientY: e.clientY,
        startNorm: pt,
        origCrop: null,
        curNorm: null,
      };
    });

    window.addEventListener("mousemove", (e) => {
      if (!op) {
        if (e.target === el && state.queryImgObj) {
          const pt = normCoords(e);
          const hd = hitHandleClient(e, pt.r);
          if (hd) {
            el.style.cursor = hd.cursor;
          } else if (
            state.cropNorm
            && pt.x >= state.cropNorm[0] && pt.x <= state.cropNorm[2]
            && pt.y >= state.cropNorm[1] && pt.y <= state.cropNorm[3]
          ) {
            el.style.cursor = "move";
          } else {
            el.style.cursor = "crosshair";
          }
        }
        return;
      }
      const pt = normCoords(e);
      const im = state.queryImgObj;
      const minW = Math.max(0.01, 16 / Math.max(1, (im && (im.naturalWidth || im.width)) || 1000));
      const minH = Math.max(0.01, 16 / Math.max(1, (im && (im.naturalHeight || im.height)) || 1000));

      if (op.mode === "move") {
        const dx = pt.x - op.startNorm.x;
        const dy = pt.y - op.startNorm.y;
        const bw = op.origCrop[2] - op.origCrop[0];
        const bh = op.origCrop[3] - op.origCrop[1];
        const nx1 = Math.max(0, Math.min(1 - bw, op.origCrop[0] + dx));
        const ny1 = Math.max(0, Math.min(1 - bh, op.origCrop[1] + dy));
        op.curNorm = [nx1, ny1, nx1 + bw, ny1 + bh];
        syncAllCropViews(op.curNorm);
        return;
      }

      if (op.mode === "resize") {
        let [x1, y1, x2, y2] = op.origCrop;
        const h = op.handle;
        if (h.includes("w")) x1 = Math.max(0, Math.min(x2 - minW, pt.x));
        if (h.includes("e")) x2 = Math.min(1, Math.max(x1 + minW, pt.x));
        if (h.includes("n")) y1 = Math.max(0, Math.min(y2 - minH, pt.y));
        if (h.includes("s")) y2 = Math.min(1, Math.max(y1 + minH, pt.y));
        op.curNorm = [x1, y1, x2, y2];
        syncAllCropViews(op.curNorm);
        return;
      }

      const dCssX = Math.abs(e.clientX - op.downClientX);
      const dCssY = Math.abs(e.clientY - op.downClientY);
      if (dCssX >= 8 && dCssY >= 8) {
        op.curNorm = [
          Math.min(op.startNorm.x, pt.x),
          Math.min(op.startNorm.y, pt.y),
          Math.max(op.startNorm.x, pt.x),
          Math.max(op.startNorm.y, pt.y),
        ];
        syncAllCropViews(op.curNorm);
      }
    });

    window.addEventListener("mouseup", (e) => {
      if (!op) return;
      const curOp = op;
      op = null;
      if (curOp.mode === "move" || curOp.mode === "resize") {
        if (curOp.curNorm) {
          state.cropNorm = curOp.curNorm;
          state.selectedBoxIndex = null;
          syncAllCropViews();
        }
        return;
      }
      const dCssX = Math.abs(e.clientX - curOp.downClientX);
      const dCssY = Math.abs(e.clientY - curOp.downClientY);
      if (dCssX >= 8 && dCssY >= 8 && curOp.curNorm) {
        state.cropNorm = curOp.curNorm;
        state.selectedBoxIndex = null;
        syncAllCropViews();
      } else if (state.detectedBoxes.length) {
        const pt = normCoords(e);
        const hitIdx = state.detectedBoxes.findIndex((b) => {
          const [nx1, ny1, nx2, ny2] = normBoxOf(b);
          return pt.x >= nx1 && pt.x <= nx2 && pt.y >= ny1 && pt.y <= ny2;
        });
        if (hitIdx >= 0) {
          state.cropNorm = null;
          state.selectedBoxIndex = hitIdx;
          syncAllCropViews();
        }
      }
    });
  }

  bindCropCanvas(canvas);
  bindCropCanvas(modalCanvas);

  function openCropModal() {
    if (!state.queryImgObj) return;
    $("#modal-crop").classList.remove("hidden");
    syncAllCropViews();
  }
  canvas.addEventListener("dblclick", openCropModal);
  $("#btn-expand-crop").addEventListener("click", (e) => { e.stopPropagation(); openCropModal(); });
  $("#btn-box-to-crop").addEventListener("click", () => {
    if (state.selectedBoxIndex === null || !state.detectedBoxes[state.selectedBoxIndex]) return;
    state.cropNorm = [...normBoxOf(state.detectedBoxes[state.selectedBoxIndex])];
    state.selectedBoxIndex = null;
    syncAllCropViews();
  });
  $("#btn-modal-clear-crop").addEventListener("click", () => {
    state.cropNorm = null;
    state.selectedBoxIndex = null;
    syncAllCropViews();
  });
  $("#btn-modal-apply").addEventListener("click", () => {
    $("#modal-crop").classList.add("hidden");
    syncAllCropViews();
  });
  $("#btn-modal-search").addEventListener("click", () => {
    $("#modal-crop").classList.add("hidden");
    syncAllCropViews();
    runSearch();
  });
  window.addEventListener("keydown", (e) => {
    if ($("#modal-crop").classList.contains("hidden")) return;
    if (e.key === "Escape") $("#modal-crop").classList.add("hidden");
    else if (e.key === "Enter") {
      e.preventDefault();
      $("#btn-modal-search").click();
    }
  });

  async function setQueryImage(blob, pathFallback = "") {
    state.queryBlob = blob;
    state.queryPath = pathFallback;
    state.cropNorm = null;
    state.selectedBoxIndex = null;
    state.detectedBoxes = [];
    state.detWidth = 0;
    state.detHeight = 0;
    if (state.queryImageUrl) URL.revokeObjectURL(state.queryImageUrl);

    const url = blob ? URL.createObjectURL(blob) : `/api/image?path=${encodeURIComponent(pathFallback)}`;
    if (blob) state.queryImageUrl = url;

    const im = new Image();
    im.onload = async () => {
      state.queryImgObj = im;
      $("#dropzone").classList.add("has-image");
      $("#dropzone-empty").classList.add("hidden");
      $("#query-canvas-wrap").classList.remove("hidden");
      syncAllCropViews();
      updateWeightVisibility();
      try {
        const fd = new FormData();
        if (blob) fd.append("image", blob, "query.jpg");
        else fd.append("image_path", pathFallback);
        const det = await api("/api/detect_query", { method: "POST", body: fd });
        state.detWidth = det.width || 0;
        state.detHeight = det.height || 0;
        state.detectedBoxes = det.boxes || [];
        syncAllCropViews();
      } catch {}
    };
    im.src = url;
  }

  function clearQueryImage() {
    state.queryBlob = null;
    state.queryPath = "";
    state.queryImgObj = null;
    state.detectedBoxes = [];
    state.detWidth = 0;
    state.detHeight = 0;
    state.cropNorm = null;
    state.selectedBoxIndex = null;
    $("#dropzone").classList.remove("has-image");
    $("#query-canvas-wrap").classList.add("hidden");
    $("#dropzone-empty").classList.remove("hidden");
    $("#detected-chips").innerHTML = "";
    $("#crop-dims-badge").classList.add("hidden");
    updateWeightVisibility();
  }

  function updateWeightVisibility() {
    const hasImg = Boolean(state.queryBlob || state.queryPath);
    const hasTxt = Boolean($("#txt-query").value.trim());
    $("#weight-group").classList.toggle("hidden", !(hasImg && hasTxt));
  }

  $("#txt-query").addEventListener("input", updateWeightVisibility);
  $("#btn-remove-img").addEventListener("click", (e) => { e.stopPropagation(); clearQueryImage(); });
  $("#btn-clear-crop").addEventListener("click", (e) => {
    e.stopPropagation();
    state.cropNorm = null;
    state.selectedBoxIndex = null;
    syncAllCropViews();
  });
  $("#btn-clear-query").addEventListener("click", () => {
    clearQueryImage();
    $("#txt-query").value = "";
    $("#txt-negative").value = "";
    $("#flt-folder").value = "";
    $("#flt-label").value = "";
  });

  // Dropzone & Paste
  const dz = $("#dropzone");
  dz.addEventListener("click", (e) => {
    if (!state.queryImgObj && (e.target === dz || e.target.closest(".dropzone-empty"))) $("#file-input").click();
  });
  $("#file-input").addEventListener("change", (e) => {
    const f = e.target.files[0];
    if (f) setQueryImage(f);
    e.target.value = "";
  });
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f && f.type.startsWith("image/")) setQueryImage(f);
  });
  window.addEventListener("paste", (e) => {
    const items = (e.clipboardData && e.clipboardData.items) || [];
    for (const it of items) {
      if (it.type && it.type.startsWith("image/")) {
        const blob = it.getAsFile();
        if (blob) { setQueryImage(blob); switchTab("search"); }
        break;
      }
    }
  });

  function getActiveMode() {
    const b = $("#mode-seg .seg-btn.active");
    return b ? b.dataset.mode : "Toàn ảnh";
  }
  $$("#mode-seg .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      $$("#mode-seg .seg-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
    });
  });

  $("#rng-weight").addEventListener("input", (e) => $("#val-weight").textContent = `${Math.round(e.target.value * 100)}%`);
  $("#rng-minscore").addEventListener("input", (e) => $("#val-minscore").textContent = `${Math.round(e.target.value * 100)}%`);
  $("#rng-topk").addEventListener("input", (e) => $("#val-topk").textContent = e.target.value);
  $("#rng-thr").addEventListener("input", (e) => $("#val-thr").textContent = e.target.value);
  $("#btn-all-drives").addEventListener("click", () => {
    const drives = (state.data && state.data.engine && state.data.engine.drives) || [];
    state.selectedDrives = new Set(drives);
    $$(".drive-chip").forEach((c) => c.classList.add("active"));
  });

  $$(".dens-btn").forEach((b) => {
    b.addEventListener("click", () => {
      $$(".dens-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      const g = $("#results-grid");
      g.classList.remove("size-sm", "size-md", "size-lg");
      g.classList.add(`size-${b.dataset.size}`);
    });
  });
  $("#chk-show-boxes").addEventListener("change", () => renderHits());

  // ---------------- Search Execution ----------------
  async function runSearch() {
    const btn = $("#btn-search");
    btn.disabled = true;
    btn.textContent = "Đang tìm…";
    try {
      const fd = new FormData();
      if (state.queryBlob) fd.append("image", state.queryBlob, "query.jpg");
      else if (state.queryPath) fd.append("image_path", state.queryPath);
      fd.append("text", $("#txt-query").value);
      fd.append("negative_text", $("#txt-negative").value);
      fd.append("mode", getActiveMode());
      fd.append("drives", JSON.stringify(Array.from(state.selectedDrives || [])));
      fd.append("topk", $("#rng-topk").value);
      fd.append("dedupe", $("#chk-dedupe").checked ? "true" : "false");
      fd.append("thr", $("#rng-thr").value);
      fd.append("text_weight", $("#rng-weight").value);
      fd.append("folder_prefix", $("#flt-folder").value);
      fd.append("label_filter", $("#flt-label").value);
      fd.append("min_score", $("#rng-minscore").value);
      if (state.cropNorm) fd.append("crop_box", JSON.stringify(state.cropNorm));
      fd.append("box_index", state.selectedBoxIndex !== null ? String(state.selectedBoxIndex) : "-1");

      const res = await api("/api/search", { method: "POST", body: fd });
      state.hits = res.hits || [];
      state.selectedHitIndex = state.hits.length ? 0 : -1;
      $("#search-status").textContent = `${res.message} · ${res.elapsed_ms} ms`;
      renderHits();
      const sc = $("#results-scroll");
      if (sc) sc.scrollTop = 0;
      if (state.hits.length) {
        if (window.innerWidth > 1180) selectHit(0);
        else $("#inspector").classList.add("hidden");
      } else {
        $("#inspector").classList.add("hidden");
      }
    } catch (e) {
      toast(e.message, "err");
      $("#search-status").textContent = `❌ ${e.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = "⌕ Tìm ảnh";
    }
  }

  $("#btn-search").addEventListener("click", runSearch);
  $("#txt-query").addEventListener("keydown", (e) => { if (e.key === "Enter") runSearch(); });
  $("#txt-negative").addEventListener("keydown", (e) => { if (e.key === "Enter") runSearch(); });
  $("#flt-folder").addEventListener("keydown", (e) => { if (e.key === "Enter") runSearch(); });

  function cloudLabel(provider) {
    return provider === "onedrive" ? "☁ OneDrive" : "☁ Drive";
  }

  function renderHits() {
    const grid = $("#results-grid");
    grid.innerHTML = "";
    if (!state.hits.length) {
      grid.innerHTML = `<div class="empty-state"><div class="empty-art">∅</div><h3>Không có kết quả phù hợp</h3><p>Thử nới lỏng bộ lọc thư mục, giảm độ khớp tối thiểu hoặc đổi từ khoá mô tả.</p></div>`;
      return;
    }
    const showBoxes = $("#chk-show-boxes").checked;
    state.hits.forEach((h, idx) => {
      const card = document.createElement("div");
      card.className = "hit-card" + (idx === state.selectedHitIndex ? " selected" : "");
      const thumbUrl = `/api/thumb?path=${encodeURIComponent(h.path)}&mtime=${h.mtime}&size=${h.size}`;
      const srcBadge = h.is_cloud ? cloudLabel(h.provider) : (h.drive.startsWith("\\\\") ? "🌐 NAS" : h.drive);
      card.innerHTML = `
        <div class="hit-thumb">
          <img loading="lazy" src="${thumbUrl}" alt="" />
          <span class="hit-score">${Math.round(h.score * 100)}%</span>
          <span class="hit-src ${h.is_cloud ? "gdrive" : ""}">${srcBadge}</span>
        </div>
        <div class="hit-meta">
          <div class="hit-name"></div>
          <div class="hit-sub"></div>
        </div>`;
      card.querySelector(".hit-name").textContent = h.name || h.path;
      card.querySelector(".hit-sub").textContent = (h.label ? `[${h.label}] · ` : "") + (h.folder || "");
      if (showBoxes && h.box_norm) {
        const [x1, y1, x2, y2] = h.box_norm;
        const boxEl = document.createElement("div");
        boxEl.className = "box-overlay";
        boxEl.style.left = `${x1 * 100}%`;
        boxEl.style.top = `${y1 * 100}%`;
        boxEl.style.width = `${(x2 - x1) * 100}%`;
        boxEl.style.height = `${(y2 - y1) * 100}%`;
        card.querySelector(".hit-thumb").appendChild(boxEl);
      }
      card.addEventListener("click", () => selectHit(idx));
      card.addEventListener("dblclick", () => openLightbox(idx));
      grid.appendChild(card);
    });
  }

  function selectHit(idx) {
    state.selectedHitIndex = idx;
    $$(".hit-card").forEach((c, i) => c.classList.toggle("selected", i === idx));
    const h = state.hits[idx];
    if (!h) return;
    $("#inspector").classList.remove("hidden");
    $("#insp-img").src = `/api/thumb?path=${encodeURIComponent(h.path)}&mtime=${h.mtime}&size=${h.size}`;
    $("#insp-name").textContent = h.name || h.path;
    $("#insp-score").textContent = `Độ khớp: ${(h.score * 100).toFixed(1)}% (${h.score.toFixed(3)})`;
    $("#insp-drive").textContent = h.drive;
    $("#insp-folder").textContent = h.folder || "—";
    $("#insp-path").textContent = h.path;
    $("#insp-label-row").classList.toggle("hidden", !h.label);
    $("#insp-label").textContent = h.label ? `${h.label} (${Math.round((h.conf || 0) * 100)}%)` : "";

    const boxEl = $("#insp-box");
    if (h.box_norm) {
      const [x1, y1, x2, y2] = h.box_norm;
      boxEl.classList.remove("hidden");
      boxEl.style.left = `${x1 * 100}%`;
      boxEl.style.top = `${y1 * 100}%`;
      boxEl.style.width = `${(x2 - x1) * 100}%`;
      boxEl.style.height = `${(y2 - y1) * 100}%`;
    } else {
      boxEl.classList.add("hidden");
    }

    const pname = h.provider === "onedrive" ? "OneDrive" : "Google Drive";
    $("#btn-insp-open").textContent = h.is_cloud ? `☁ Mở trên ${pname}` : "🖼 Mở ảnh";
    $("#btn-insp-folder").textContent = h.is_cloud ? "🌐 Mở thư mục Web" : "📂 Mở thư mục";
    $("#btn-insp-folder").disabled = false;
    window.YAIF.files.nearImage(h);
  }

  $("#btn-close-inspector").addEventListener("click", () => $("#inspector").classList.add("hidden"));
  $("#insp-preview-wrap").addEventListener("click", () => { if (state.selectedHitIndex >= 0) openLightbox(state.selectedHitIndex); });

  async function actOpenHit(h) {
    if (!h) return;
    if (h.is_cloud) {
      const r = await api("/api/action/open-cloud", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: h.path, folder: false, url: h.web_url }) });
      if (r.message) toast(r.message);
      return;
    }
    const r = await api("/api/action/open-file", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: h.path }) });
    toast(r.message);
  }
  async function actFolderHit(h) {
    if (!h) return;
    if (h.is_cloud) {
      const r = await api("/api/action/open-cloud", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: h.path, folder: true, url: h.parent_url || h.web_url }) });
      if (r.message) toast(r.message);
      return;
    }
    const r = await api("/api/action/open-folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: h.path }) });
    toast(r.message);
  }
  async function actSimilarHit(h) {
    if (!h) return;
    $("#lightbox").classList.add("hidden");
    await setQueryImage(null, h.path);
    setTimeout(runSearch, 250);
  }

  $("#btn-insp-open").addEventListener("click", () => actOpenHit(state.hits[state.selectedHitIndex]));
  $("#btn-insp-folder").addEventListener("click", () => actFolderHit(state.hits[state.selectedHitIndex]));
  $("#btn-insp-similar").addEventListener("click", () => actSimilarHit(state.hits[state.selectedHitIndex]));
  $("#btn-insp-zoom").addEventListener("click", () => openLightbox(state.selectedHitIndex));
  $("#btn-insp-copy").addEventListener("click", async () => {
    const h = state.hits[state.selectedHitIndex];
    if (!h) return;
    await navigator.clipboard.writeText(h.is_cloud ? (h.web_url || h.path) : h.path);
    toast("Đã copy đường dẫn.");
  });

  // Lightbox
  function openLightbox(idx) {
    if (idx < 0 || idx >= state.hits.length) return;
    state.lbIndex = idx;
    const h = state.hits[idx];
    $("#lb-img").src = `/api/image?path=${encodeURIComponent(h.path)}`;
    $("#lb-caption").textContent = `${h.name} · ${(h.score * 100).toFixed(1)}% · ${h.path}`;
    const pname = h.provider === "onedrive" ? "OneDrive" : "Google Drive";
    $("#lb-open").textContent = h.is_cloud ? `☁ Mở trên ${pname}` : "🖼 Mở ảnh";
    $("#lb-folder").textContent = h.is_cloud ? "🌐 Thư mục Web" : "📂 Mở thư mục";
    $("#lightbox").classList.remove("hidden");
  }
  $("#lb-close").addEventListener("click", () => $("#lightbox").classList.add("hidden"));
  $("#lb-prev").addEventListener("click", () => openLightbox((state.lbIndex - 1 + state.hits.length) % state.hits.length));
  $("#lb-next").addEventListener("click", () => openLightbox((state.lbIndex + 1) % state.hits.length));
  $("#lb-open").addEventListener("click", () => actOpenHit(state.hits[state.lbIndex]));
  $("#lb-folder").addEventListener("click", () => actFolderHit(state.hits[state.lbIndex]));
  $("#lb-similar").addEventListener("click", () => actSimilarHit(state.hits[state.lbIndex]));
  window.addEventListener("keydown", (e) => {
    if ($("#lightbox").classList.contains("hidden")) return;
    if (e.key === "Escape") $("#lightbox").classList.add("hidden");
    else if (e.key === "ArrowLeft") $("#lb-prev").click();
    else if (e.key === "ArrowRight") $("#lb-next").click();
  });

  // ---------------- Library & Sources ----------------
  $("#btn-add-folder").addEventListener("click", async () => {
    const r = await api("/api/dialog/folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: "Chọn thư mục ảnh" }) });
    if (!r.path) return;
    const added = await api("/api/roots/add", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: r.path }) });
    toast(`Đã thêm: ${added.path}`);
    if (added.remap_suggested && confirm(`Index cũ có ảnh trên ${added.remap_suggested.from}. Đổi sang ${added.remap_suggested.to} để khỏi index lại?`)) {
      await api("/api/doctor/remap", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(added.remap_suggested) });
    }
    await loadState();
  });

  $("#btn-pick-index-dir").addEventListener("click", async () => {
    const r = await api("/api/dialog/folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: "Chọn thư mục lưu index" }) });
    if (r.path) {
      $("#lib-index-dir").value = r.path;
      await api("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ index_directory: r.path }) });
      await loadState();
      toast("Đã đổi thư mục index.");
    }
  });

  $("#lib-scan-mode").addEventListener("change", async (e) => {
    await api("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ scan_mode: e.target.value }) });
  });

  $("#btn-start-index").addEventListener("click", async () => {
    try {
      await api("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ index_directory: $("#lib-index-dir").value, scan_mode: $("#lib-scan-mode").value }),
      });
      await api("/api/index/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prune: $("#lib-prune").checked }) });
    } catch (e) { toast(e.message, "err"); }
  });
  $("#btn-stop-index").addEventListener("click", () => api("/api/index/stop", { method: "POST" }));
  $("#btn-job-stop").addEventListener("click", () => api("/api/index/stop", { method: "POST" }));

  // Local Cloud Folders
  $("#btn-add-cloud-local").addEventListener("click", async () => {
    const panel = $("#local-cloud-panel");
    panel.classList.remove("hidden");
    const list = $("#local-cloud-list");
    list.textContent = "Đang dò thư mục đồng bộ…";
    try {
      const res = await api("/api/cloud/local");
      list.innerHTML = "";
      if (!res.folders.length) {
        list.innerHTML = '<span class="muted small">Không tìm thấy OneDrive / Google Drive for desktop / Dropbox trên máy.</span>';
        return;
      }
      for (const f of res.folders) {
        const row = document.createElement("div");
        row.className = "cloud-item";
        const info = document.createElement("div");
        const title = document.createElement("b");
        title.textContent = f.label;
        const sub = document.createElement("div");
        sub.className = "mono-small";
        sub.textContent = f.path;
        info.appendChild(title);
        info.appendChild(sub);

        const actions = document.createElement("div");
        actions.className = "cloud-item-actions";

        const btnNow = document.createElement("button");
        btnNow.className = "btn-primary btn-xs";
        btnNow.textContent = "➕ Thêm ngay";
        btnNow.addEventListener("click", async () => {
          await api("/api/roots/add", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: f.path }) });
          toast(`Đã thêm ${f.path}`);
          await loadState();
        });

        const btnSub = document.createElement("button");
        btnSub.className = "btn-secondary btn-xs";
        btnSub.textContent = "📂 Chọn thư mục con…";
        btnSub.addEventListener("click", async () => {
          const picked = await api("/api/dialog/folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: f.label, initialdir: f.path }) });
          if (!picked.path) return;
          await api("/api/roots/add", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: picked.path }) });
          toast(`Đã thêm ${picked.path}`);
          await loadState();
        });

        actions.appendChild(btnNow);
        actions.appendChild(btnSub);
        row.appendChild(info);
        row.appendChild(actions);
        list.appendChild(row);
      }
    } catch (e) { list.textContent = e.message; }
  });
  $("#btn-close-local-cloud").addEventListener("click", () => $("#local-cloud-panel").classList.add("hidden"));

  $$(".modal-close").forEach((b) => b.addEventListener("click", () => b.closest(".modal-backdrop").classList.add("hidden")));

  // SMB Modal
  async function openSmbModal() {
    $("#smb-msg").textContent = "";
    $("#modal-smb").classList.remove("hidden");
    const res = await api("/api/network/mapped");
    const sel = $("#smb-mapped");
    sel.innerHTML = '<option value="">-- Nhập thủ công bên dưới --</option>';
    for (const m of res.mapped || []) {
      const o = document.createElement("option");
      o.value = m.remote;
      o.textContent = `${m.letter} → ${m.remote}`;
      sel.appendChild(o);
    }
    const wrap = $("#smb-saved-wrap");
    wrap.innerHTML = "";
    for (const s of res.saved_shares || []) {
      const row = document.createElement("div");
      row.className = "saved-share-row";
      row.innerHTML = `<span>${s.share} ${s.user ? `(${s.user})` : ""}</span>`;
      const del = document.createElement("button");
      del.className = "btn-danger btn-xs";
      del.textContent = "Ngắt & xoá mật khẩu";
      del.addEventListener("click", async () => {
        await api(`/api/network/share?share=${encodeURIComponent(s.share)}`, { method: "DELETE" });
        toast("Đã xoá thông tin share.");
        openSmbModal();
        loadState();
      });
      row.appendChild(del);
      wrap.appendChild(row);
    }
  }
  $("#btn-add-smb").addEventListener("click", openSmbModal);
  $("#smb-mapped").addEventListener("change", (e) => { if (e.target.value) $("#smb-share").value = e.target.value; });
  $("#btn-smb-connect").addEventListener("click", async () => {
    const btn = $("#btn-smb-connect");
    btn.disabled = true;
    $("#smb-msg").textContent = "Đang kết nối…";
    try {
      const r = await api("/api/network/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          share: $("#smb-share").value,
          user: $("#smb-user").value,
          password: $("#smb-pass").value,
          save_credential: $("#smb-save-cred").checked,
        }),
      });
      toast(`Đã kết nối ${r.folder}`);
      $("#modal-smb").classList.add("hidden");
      await loadState();
    } catch (e) {
      $("#smb-msg").textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  });

  // ---------------- Unified Cloud API Modal (Google Drive + OneDrive) ----------------
  function switchCloudTab(scheme) {
    state.cloudScheme = scheme;
    state.cloudAccount = null;
    state.cloudStack = [];
    state.cloudCurrent = null;
    $$(".cloud-tab").forEach((b) => b.classList.toggle("active", b.dataset.scheme === scheme));
    $("#gd-client-details").classList.toggle("hidden", scheme !== "gdrive");
    $("#od-client-details").classList.toggle("hidden", scheme !== "onedrive");
    const cl = (state.data && state.data.cloud) || {};
    if (scheme === "gdrive") {
      $("#gd-client-details").open = !(cl.gdrive && cl.gdrive.configured);
    } else {
      $("#od-client-details").open = !(cl.onedrive && cl.onedrive.configured);
    }
    $("#cloud-msg").textContent = "";
    renderCloudModalAccounts();
  }

  $$(".cloud-tab").forEach((b) => b.addEventListener("click", () => switchCloudTab(b.dataset.scheme)));

  function renderCloudModalAccounts() {
    const cl = (state.data && state.data.cloud) || {};
    const info = cl[state.cloudScheme] || {};
    const accounts = info.accounts || [];
    const wrap = $("#cloud-acct-list");
    wrap.innerHTML = "";
    if (!accounts.length) {
      wrap.innerHTML = '<span class="muted small">Chưa có tài khoản nào.</span>';
      $("#cloud-browser").classList.add("hidden");
      $("#btn-cloud-add-folder").classList.add("hidden");
      return;
    }
    for (const acct of accounts) {
      const pill = document.createElement("div");
      pill.className = "gd-acct-pill" + (state.cloudAccount === acct ? " active" : "");
      pill.innerHTML = `<span>${acct}</span>`;
      const x = document.createElement("button");
      x.className = "btn-ghost btn-xs";
      x.textContent = "✕";
      x.title = "Đăng xuất";
      x.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        await api(`/api/cloud/${state.cloudScheme}/accounts/${encodeURIComponent(acct)}`, { method: "DELETE" });
        if (state.cloudAccount === acct) state.cloudAccount = null;
        await loadState();
      });
      pill.addEventListener("click", () => browseCloud(state.cloudScheme, acct, "", state.cloudScheme === "gdrive" ? "Google Drive" : "OneDrive"));
      pill.appendChild(x);
      wrap.appendChild(pill);
    }
    if (!state.cloudAccount && accounts.length) {
      browseCloud(state.cloudScheme, accounts[0], "", state.cloudScheme === "gdrive" ? "Google Drive" : "OneDrive");
    }
  }

  async function browseCloud(scheme, account, parentRef, label) {
    state.cloudAccount = account;
    if (!parentRef) {
      state.cloudStack = [{ ref: "", name: label }];
    } else {
      const idx = state.cloudStack.findIndex((x) => x.ref === parentRef);
      if (idx >= 0) state.cloudStack = state.cloudStack.slice(0, idx + 1);
      else state.cloudStack.push({ ref: parentRef, name: label });
    }
    state.cloudCurrent = state.cloudStack[state.cloudStack.length - 1];
    $$("#cloud-acct-list .gd-acct-pill").forEach((p) => {
      p.classList.toggle("active", p.firstChild && p.firstChild.textContent === account);
    });

    $("#cloud-browser").classList.remove("hidden");
    $("#btn-cloud-add-folder").classList.toggle("hidden", !state.cloudCurrent.ref);

    const bc = $("#cloud-breadcrumb");
    bc.innerHTML = "";
    state.cloudStack.forEach((item, idx) => {
      if (idx > 0) bc.append(" / ");
      const b = document.createElement("button");
      b.className = "btn-link";
      b.textContent = item.name;
      b.addEventListener("click", () => browseCloud(scheme, account, item.ref, item.name));
      bc.appendChild(b);
    });

    const list = $("#cloud-folder-list");
    list.innerHTML = '<span class="muted small">Đang tải thư mục…</span>';
    $("#cloud-msg").textContent = "";
    try {
      const res = await api(`/api/cloud/${scheme}/folders?account=${encodeURIComponent(account)}&parent_ref=${encodeURIComponent(parentRef)}`);
      list.innerHTML = "";
      const folders = res.folders || [];
      if (!folders.length) {
        list.innerHTML = '<span class="muted small">Không có thư mục con nào.</span>';
        return;
      }
      for (const f of folders) {
        const row = document.createElement("div");
        row.className = "gd-folder-row";
        row.innerHTML = `<span>📁 ${f.name}</span><span class="muted small">Mở ›</span>`;
        row.addEventListener("click", () => browseCloud(scheme, account, f.ref, f.path || f.name));
        list.appendChild(row);
      }
    } catch (e) {
      list.innerHTML = "";
      $("#cloud-msg").textContent = e.message;
    }
  }

  $("#btn-open-cloud-api").addEventListener("click", () => {
    $("#cloud-msg").textContent = "";
    $("#modal-cloud-api").classList.remove("hidden");
    switchCloudTab(state.cloudScheme || "gdrive");
  });

  $("#btn-gd-upload-json").addEventListener("click", () => $("#gd-json-file").click());
  $("#gd-json-file").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const fd = new FormData();
    fd.append("client_json", f);
    try {
      await api("/api/cloud/google/client", { method: "POST", body: fd });
      toast("Đã nhập Google OAuth client từ JSON.");
      $("#gd-client-details").open = false;
      await loadState();
    } catch (err) { $("#cloud-msg").textContent = err.message; }
    e.target.value = "";
  });
  $("#btn-gd-save-client").addEventListener("click", async () => {
    const fd = new FormData();
    fd.append("client_id", $("#gd-cid").value);
    fd.append("client_secret", $("#gd-csec").value);
    try {
      await api("/api/cloud/google/client", { method: "POST", body: fd });
      toast("Đã lưu Google OAuth Client.");
      $("#gd-client-details").open = false;
      await loadState();
    } catch (err) { $("#cloud-msg").textContent = err.message; }
  });
  $("#btn-od-save-client").addEventListener("click", async () => {
    try {
      await api("/api/cloud/microsoft/client", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ client_id: $("#od-cid").value, tenant: $("#od-tenant").value }),
      });
      toast("Đã lưu Microsoft Entra Client.");
      $("#od-client-details").open = false;
      await loadState();
    } catch (err) { $("#cloud-msg").textContent = err.message; }
  });
  $("#btn-cloud-login").addEventListener("click", async () => {
    const btn = $("#btn-cloud-login");
    btn.disabled = true;
    const scheme = state.cloudScheme;
    $("#cloud-msg").textContent = "Đang mở trình duyệt để đăng nhập…";
    try {
      const r = await api(`/api/cloud/${scheme}/login`, { method: "POST" });
      toast(`Đã kết nối ${r.account}`);
      $("#cloud-msg").textContent = "";
      state.cloudAccount = r.account;
      await loadState();
      browseCloud(scheme, r.account, "", scheme === "gdrive" ? "Google Drive" : "OneDrive");
    } catch (e) {
      $("#cloud-msg").textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  });
  $("#btn-cloud-add-folder").addEventListener("click", async () => {
    if (!state.cloudAccount || !state.cloudCurrent || !state.cloudCurrent.ref) return;
    const label = state.cloudStack.slice(1).map((x) => x.name.split(" › ").pop()).join(" › ") || state.cloudCurrent.name;
    const uri = `${state.cloudScheme}://${state.cloudAccount}/${state.cloudCurrent.ref}`;
    const res = await api("/api/roots/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: uri, label }),
    });
    if (res.nested_warning) toast(`⚠ ${res.nested_warning}`, "err");
    else toast(`Đã thêm thư mục: ${label}`);
    $("#modal-cloud-api").classList.add("hidden");
    await loadState();
  });

  // Legacy Import Modal
  $("#btn-open-legacy").addEventListener("click", () => {
    $("#leg-msg").textContent = "";
    $("#modal-legacy").classList.remove("hidden");
  });
  $("#btn-leg-pick").addEventListener("click", async () => {
    const r = await api("/api/dialog/folder", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: "Chọn thư mục bản portable cũ" }) });
    if (!r.path) return;
    $("#leg-folder").value = r.path;
    try {
      const info = await api("/api/legacy/detect", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ folder: r.path }) });
      let txt = info.summary;
      if (info.warnings && info.warnings.length) txt += "\n\n⚠ " + info.warnings.join("\n⚠ ");
      $("#leg-summary").textContent = txt;
      $("#leg-summary").classList.remove("hidden");
      $("#leg-opts").classList.remove("hidden");
      $("#btn-leg-import").classList.remove("hidden");
      $("#leg-msg").textContent = "";
    } catch (e) {
      $("#leg-summary").classList.add("hidden");
      $("#leg-opts").classList.add("hidden");
      $("#btn-leg-import").classList.add("hidden");
      $("#leg-msg").textContent = e.message;
    }
  });
  $("#btn-leg-import").addEventListener("click", async () => {
    const mode = document.querySelector('input[name="leg-mode"]:checked').value;
    try {
      await api("/api/legacy/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          folder: $("#leg-folder").value,
          copy: mode === "copy",
          settings: $("#leg-settings").checked,
        }),
      });
      toast("Đã nhập bản portable cũ.");
      $("#modal-legacy").classList.add("hidden");
      await loadState();
    } catch (e) { $("#leg-msg").textContent = e.message; }
  });

  // ---------------- Merge / Sync Modal ----------------
  function openMergeModal() {
    $("#merge-msg").textContent = "";
    $("#merge-preview").classList.add("hidden");
    $("#btn-merge-run").classList.add("hidden");
    $("#modal-merge").classList.remove("hidden");
  }
  $("#btn-open-merge-lib").addEventListener("click", openMergeModal);
  $("#btn-open-merge-maint").addEventListener("click", openMergeModal);
  $("#btn-merge-pick").addEventListener("click", async () => {
    const r = await api("/api/dialog/folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: "Chọn thư mục index nguồn để gộp / đồng bộ" }),
    });
    if (!r.path) return;
    $("#merge-folder").value = r.path;
    $("#merge-msg").textContent = "";
    try {
      const info = await api("/api/index/merge/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ other_dir: r.path }),
      });
      const lines = [
        `Model máy này: ${info.local_model} | Nguồn: ${info.other_model}`,
        `Shard chung: ${info.common_shards} | Riêng máy này: ${info.only_local_shards} | Riêng nguồn: ${info.only_other_shards}`,
        `Sẽ nhận thêm: +${info.new_segments_in} segment (${info.new_vectors_in} vector)`,
        `Sẽ gửi ngược (nếu bật 2 chiều): +${info.new_segments_out} segment (${info.new_vectors_out} vector)`,
      ];
      $("#merge-preview").textContent = lines.join("\n");
      $("#merge-preview").classList.remove("hidden");
      if (info.compatible) {
        $("#btn-merge-run").classList.remove("hidden");
      } else {
        $("#btn-merge-run").classList.add("hidden");
        $("#merge-msg").textContent = info.error || "Model không tương thích.";
      }
    } catch (e) {
      $("#merge-preview").classList.add("hidden");
      $("#btn-merge-run").classList.add("hidden");
      $("#merge-msg").textContent = e.message;
    }
  });
  $("#btn-merge-run").addEventListener("click", async () => {
    const btn = $("#btn-merge-run");
    btn.disabled = true;
    $("#merge-msg").textContent = "Đang đồng bộ…";
    try {
      const res = await api("/api/index/merge/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          other_dir: $("#merge-folder").value,
          two_way: $("#merge-two-way").checked,
        }),
      });
      toast(`Đã gộp xong: +${res.segments_copied_in} segment mới.`);
      $("#modal-merge").classList.add("hidden");
      await loadState();
    } catch (e) {
      $("#merge-msg").textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  });

  // ---------------- Maintenance ----------------
  $("#btn-doc-check").addEventListener("click", () => api("/api/doctor/check", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).then(() => toast("Đang kiểm tra…")).catch((e) => toast(e.message, "err")));
  $("#btn-doc-repair").addEventListener("click", () => api("/api/doctor/repair", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prune_missing: $("#chk-prune-repair").checked }) }).then(() => toast("Đang sửa index…")).catch((e) => toast(e.message, "err")));
  $("#btn-doc-verify").addEventListener("click", () => {
    if (confirm("Kiểm tra sâu sẽ nạp model và embed lại vài chục ảnh mẫu. Nếu phát hiện lệch sẽ sao lưu rồi cắt phần lệch. Tiếp tục?")) {
      api("/api/doctor/verify", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).then(() => toast("Đang kiểm tra sâu…")).catch((e) => toast(e.message, "err"));
    }
  });
  $("#btn-doc-remap").addEventListener("click", () => api("/api/doctor/remap", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ from: $("#remap-from").value, to: $("#remap-to").value }),
  }).then(() => toast("Đang đổi đường dẫn…")).catch((e) => toast(e.message, "err")));
  $("#btn-clear-cache").addEventListener("click", async () => {
    const r = await api("/api/cache/clear", { method: "POST" });
    toast(`Đã dọn ${r.removed} file cache.`);
    await loadState();
  });
  $("#btn-open-index-dir").addEventListener("click", () => api("/api/action/open-data-dir", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: $("#lib-index-dir").value }),
  }));

  // ---------------- Settings ----------------
  $("#btn-save-settings").addEventListener("click", async () => {
    try {
      await api("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          clip_model: state.selectedModel.model,
          clip_pretrained: state.selectedModel.pretrained,
          yolo_model: $("#set-yolo-model").value,
          device: $("#set-device").value,
          batch_size: Number($("#set-batch").value),
          workers: Number($("#set-workers").value),
          det_conf: Number($("#set-conf").value),
          det_imgsz: Number($("#set-imgsz").value),
          port: Number($("#set-port").value),
          network_workers: Number($("#set-net-workers").value),
          cloud_index_size: Number($("#set-cloud-size").value),
          thumb_cache_mb: Number($("#set-thumb-cache-mb").value),
          download_cloud_files: $("#set-download-cloud").checked,
          startup: {
            start_minimized: $("#set-start-min").checked,
            auto_index_on_start: $("#set-auto-index").checked,
            auto_index_new: $("#set-auto-new").checked,
            minimize_to_tray: $("#set-min-tray").checked,
            auto_check_updates: $("#set-auto-update").checked,
          },
        }),
      });
      toast("Đã lưu cài đặt.");
      await loadState();
    } catch (e) { toast(e.message, "err"); }
  });
  $("#set-yolo-model").addEventListener("change", (e) => {
    const picked = (state.yoloPresets || []).find((x) => x.weights === e.target.value);
    $("#yolo-model-desc").textContent = picked ? picked.desc : "";
  });
  $("#btn-gpu-retry").addEventListener("click", async () => {
    try { await api("/api/gpu/retry", { method: "POST" }); toast("Sẽ kiểm tra lại card ở lần index tới."); } catch (e) { toast(e.message, "err"); }
  });
  $("#btn-check-update").addEventListener("click", async () => {
    const btn = $("#btn-check-update");
    btn.disabled = true;
    try {
      const u = await api("/api/update/check", { method: "POST" });
      state.updateDismissed = false;
      updateAutoUpdateUI(u);
      $("#modal-update").classList.remove("hidden");
    } catch (e) { toast(e.message, "err"); }
    finally { btn.disabled = false; }
  });
  $("#btn-banner-update").addEventListener("click", () => $("#modal-update").classList.remove("hidden"));
  $("#btn-banner-dismiss").addEventListener("click", () => {
    state.updateDismissed = true;
    $("#update-banner").classList.add("hidden");
  });
  $("#btn-upd-download").addEventListener("click", async () => {
    try {
      const u = await api("/api/update/download", { method: "POST" });
      updateAutoUpdateUI(u);
    } catch (e) { $("#upd-msg").textContent = e.message; }
  });
  $("#btn-upd-cancel").addEventListener("click", async () => {
    const u = await api("/api/update/cancel", { method: "POST" });
    updateAutoUpdateUI(u);
  });
  $("#btn-upd-install").addEventListener("click", async () => {
    const btn = $("#btn-upd-install");
    btn.disabled = true;
    try {
      await api("/api/update/install", { method: "POST" });
      toast("Đang khởi chạy bộ cài cập nhật…");
    } catch (e) {
      $("#upd-msg").textContent = e.message;
      btn.disabled = false;
    }
  });
  $("#btn-reset-settings").addEventListener("click", async () => {
    if (!confirm("Đưa cài đặt về mặc định? (Thư mục ảnh và index được giữ nguyên)")) return;
    await api("/api/settings/reset", { method: "POST" });
    toast("Đã khôi phục mặc định.");
    await loadState();
  });
  $("#set-autostart").addEventListener("change", async (e) => {
    try {
      await api("/api/autostart/toggle", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: e.target.checked }) });
      await loadState();
    } catch (err) { toast(err.message, "err"); e.target.checked = !e.target.checked; }
  });
  $("#btn-open-data-dir").addEventListener("click", () => api("/api/action/open-data-dir", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }));
  $("#btn-open-startup-apps").addEventListener("click", () => api("/api/action/open-startup-apps", { method: "POST" }));

  // Logs
  $("#btn-clear-logs").addEventListener("click", async () => {
    await api("/api/logs/clear", { method: "POST" });
    $("#log-console").textContent = "";
  });
  $("#btn-copy-logs").addEventListener("click", async () => {
    await navigator.clipboard.writeText($("#log-console").textContent);
    toast("Đã copy nhật ký.");
  });

  // Dùng chung với files.js
  window.YAIF = { api, toast, switchTab, loadState, state };

  // Boot
  loadState().catch((e) => toast(e.message, "err"));
  connectSSE();
})();
