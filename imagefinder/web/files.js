/* Tab "Tìm tệp" và khối "Cùng thư mục" (dùng chung với cột chi tiết ảnh). Nạp sau app.js. */
(() => {
  const { api, toast, switchTab, loadState } = window.YAIF;
  const $ = (s) => document.querySelector(s);
  const ROW = 30;
  const PAGE = 200;
  const MAX_ROWS = 400000; // trình duyệt giới hạn chiều cao phần tử khoảng 33 triệu px
  const COLORS = {
    pdf: "#c0392b", office: "#1e8449", cad: "#b9770e", "3d": "#2471a3", image: "#7d3c98",
    cnc: "#566573", archive: "#7e5109", media: "#117864", other: "#626567", folder: "#b7950b",
  };
  const THUMB_EXTS = new Set(["jpg", "jpeg", "png", "webp", "bmp", "gif", "tif", "tiff"]);
  const FIRST_CHIPS = 5;

  const st = {
    cat: null, sort: "mtime", desc: true, scope: "", scopeName: "",
    total: 0, words: [], folders: false, pages: new Map(), gen: 0,
    sel: null, selIndex: -1, abort: null, shown: false,
  };

  // ---------------- Tiện ích ----------------
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (n) => Number(n || 0).toLocaleString("vi");
  const base = (p) => String(p).replace(/\\+$/, "").split("\\").pop() || p;
  const size = (b) => (b >= 1073741824 ? `${(b / 1073741824).toFixed(1)} GB` : b >= 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.max(b ? 1 : 0, Math.round(b / 1024))} KB`);
  const date = (t) => {
    if (!t) return "";
    const d = new Date(t * 1000);
    const z = (x) => String(x).padStart(2, "0");
    return `${z(d.getDate())}/${z(d.getMonth() + 1)}/${d.getFullYear()} ${z(d.getHours())}:${z(d.getMinutes())}`;
  };
  const fold = (s) => s.toLowerCase().replace(/đ/g, "d").normalize("NFKD").replace(/[\u0300-\u036f]/g, "");
  const post = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  const color = (g) => COLORS[g] || COLORS.other;
  const tag = (i) => `<span class="ftag" style="background:${color(i.group)}">${esc(i.group === "folder" ? "mục" : (i.ext || "?"))}</span>`;

  /** Tô đậm các từ đang tìm; so trên bản bỏ dấu, từng ký tự một để vị trí không lệch. */
  function hi(text) {
    const chars = Array.from(String(text).normalize("NFC"));
    if (!st.words.length) return esc(chars.join(""));
    let f = "";
    const at = [];
    chars.forEach((c, i) => { for (const x of fold(c)) { f += x; at.push(i); } });
    const on = new Uint8Array(chars.length);
    for (const w of st.words) {
      for (let i = f.indexOf(w); i >= 0 && w; i = f.indexOf(w, i + 1)) for (let k = i; k < i + w.length; k++) on[at[k]] = 1;
    }
    let o = "";
    let cur = 0;
    chars.forEach((c, i) => {
      if (on[i] !== cur) { o += on[i] ? "<mark>" : "</mark>"; cur = on[i]; }
      o += esc(c);
    });
    return o + (cur ? "</mark>" : "");
  }

  // ---------------- Hành động ----------------
  async function openFile(i) {
    if (!i) return;
    if (i.group === "folder" || i.blocked) { await openFolder(i); return; }
    try { toast((await post("/api/action/open-file", { path: i.path })).message); } catch (e) { toast(e.message, "err"); }
  }
  async function openFolder(i) {
    if (!i) return;
    try { toast((await post("/api/action/open-folder", { path: i.path })).message); } catch (e) { toast(e.message, "err"); }
  }
  async function copyPath(i) {
    try { await navigator.clipboard.writeText(i.path); toast("Đã chép đường dẫn."); } catch { toast("Không chép được.", "err"); }
  }

  // ---------------- Tìm ----------------
  let stale = false; // câu tìm đã đổi mà kết quả chưa về: bảng đang hiện là của câu trước
  async function fetchPage(p, gen, signal, fresh) {
    const u = new URLSearchParams({ q: $("#fq").value, sort: st.sort, desc: st.desc, limit: PAGE, offset: p * PAGE, scope: st.scope });
    const r = await api(`/api/files/search?${u}`, { signal });
    if (gen !== st.gen) return null;
    if (fresh) st.pages = new Map();
    st.pages.set(p, r.items);
    return r;
  }

  let typing = null;
  /** keep: giữ chỗ đang cuộn và dòng đang chọn (danh mục vừa đổi), thay vì về đầu bảng. */
  async function run(keep = false) {
    const gen = ++st.gen;
    if (st.abort) st.abort.abort();
    st.abort = new AbortController();
    const list = $("#flist");
    const first = keep ? Math.floor(list.scrollTop / ROW / PAGE) : 0;
    stale = true;
    if (!keep) { st.selIndex = -1; clearTimeout(typing); typing = null; }
    try {
      const r = await fetchPage(first, gen, st.abort.signal, true);
      if (!r) return;
      stale = false;
      st.total = r.total;
      st.words = r.words || [];
      st.folders = r.folders;
      $("#ferr").classList.add("hidden");
      $("#frows").style.height = `${Math.min(st.total, MAX_ROWS) * ROW}px`;
      if (!keep) list.scrollTop = 0;
      else if (st.sel && st.selIndex >= 0) {
        const k = r.items.findIndex((i) => i.path === st.sel.path);
        st.selIndex = k >= 0 ? first * PAGE + k : Math.min(st.selIndex, Math.max(0, st.total - 1));
      }
    } catch (e) {
      if (e.name === "AbortError" || gen !== st.gen) return;
      // Câu đang gõ dở: giữ kết quả trước trên bảng, chỉ báo lỗi.
      $("#ferr").textContent = e.message;
      $("#ferr").classList.remove("hidden");
      return;
    }
    draw();
    renderStatus();
  }

  function draw() {
    if (stale) return;
    const list = $("#flist");
    const n = Math.min(st.total, MAX_ROWS);
    if (!n) {
      $("#frows").innerHTML = emptyHtml();
      return;
    }
    const a = Math.max(0, Math.floor(list.scrollTop / ROW) - 6);
    const z = Math.min(n, a + Math.ceil(list.clientHeight / ROW) + 14);
    let h = "";
    for (let i = a; i < z; i++) {
      const items = st.pages.get(Math.floor(i / PAGE));
      if (!items) { need(Math.floor(i / PAGE)); continue; }
      const f = items[i % PAGE];
      if (!f) continue;
      const where = [base(f.root), f.rel].filter(Boolean).join("\\").split("\\").join(" › ");
      h += `<div class="f-item${st.sel && f.path === st.sel.path ? " sel" : ""}" data-i="${i}" style="top:${i * ROW}px" title="${esc(f.path)}">`
        + `<div>${tag(f)}${hi(f.name)}</div><div class="p">${hi(where)}</div>`
        + `<div class="s">${f.group === "folder" ? "" : size(f.size)}</div><div class="d">${date(f.mtime)}</div></div>`;
    }
    $("#frows").innerHTML = h;
  }

  const waiting = new Set();
  async function need(p) {
    const k = `${st.gen}:${p}`;
    if (waiting.has(k)) return;
    waiting.add(k);
    try { if (await fetchPage(p, st.gen)) draw(); } catch { /* cuộn tới sẽ thử lại */ } finally { waiting.delete(k); }
  }

  function emptyHtml() {
    const c = st.cat || {};
    if (c.enabled === false) return '<div class="empty-state"><h3>Tìm tệp đang tắt</h3><p>Bật lên để app lập danh sách tên tệp trong các nguồn.</p><button class="btn-primary btn-sm" data-act="enable">Bật tìm tệp</button></div>';
    if (!c.root_count) return '<div class="empty-state"><h3>Chưa có thư mục nào để tìm</h3><p>Thêm thư mục trên máy hoặc ổ mạng NAS ở “Thư viện &amp; Nguồn”.</p><button class="btn-primary btn-sm" data-act="library">Mở Thư viện &amp; Nguồn</button></div>';
    const first = c.scan && !$("#fq").value;
    if (first) return '<div class="empty-state"><h3>Đang lập danh sách tệp lần đầu</h3><p>Kết quả hiện dần trong lúc quét. Có thể gõ tìm ngay.</p></div>';
    return '<div class="empty-state"><h3>Không có tệp nào khớp</h3><p>Thử bớt từ, hoặc bật thêm loại tệp ở hàng trên.</p></div>';
  }

  async function itemAt(i) {
    const p = Math.floor(i / PAGE);
    if (!st.pages.get(p)) { try { await fetchPage(p, st.gen); } catch { return null; } }
    return (st.pages.get(p) || [])[i % PAGE] || null;
  }

  async function choose(i) {
    if (stale) return;
    const gen = st.gen;
    const f = await itemAt(i);
    if (!f || gen !== st.gen) return;
    st.selIndex = i;
    st.sel = f;
    const l = $("#flist");
    if (i * ROW < l.scrollTop) l.scrollTop = i * ROW;
    if ((i + 1) * ROW > l.scrollTop + l.clientHeight) l.scrollTop = (i + 1) * ROW - l.clientHeight;
    draw();
    renderSide();
  }

  // ---------------- Hàng loại tệp, phạm vi, trạng thái ----------------
  let chipKey = "";
  function renderChips() {
    const c = st.cat;
    if (!c) return;
    const key = JSON.stringify([c.groups.map((g) => [g.id, g.on, g.count]), c.custom_exts, st.scope, st.sort, st.desc]);
    if (key === chipKey || document.querySelector(".f-ext")) return;
    chipKey = key;
    const chip = (g) => {
      const n = g.count ? `<span class="n">${num(g.count)}</span>` : "";
      const tip = `${g.on ? "Đang tìm" : "Bấm để tìm thêm"}: ${g.exts.length ? g.exts.map((e) => `.${e}`).join(" ") : "mọi đuôi chưa thuộc nhóm nào"}`;
      return `<button class="f-chip ${g.on ? "on" : "off"}" data-g="${esc(g.id)}" title="${esc(tip)}">${g.on ? "" : "+ "}${esc(g.name)}${n}</button>`;
    };
    $("#fchips").innerHTML = c.groups.slice(0, FIRST_CHIPS).map(chip).join("") + '<span class="f-sep"></span>'
      + c.groups.slice(FIRST_CHIPS).map(chip).join("")
      + c.custom_exts.map((e) => `<button class="f-chip on" data-x="${esc(e)}" title="Bấm để bỏ đuôi này">.${esc(e)} ✕</button>`).join("")
      + '<button class="f-chip off" data-act="ext" title="Thêm một đuôi tệp riêng">+ Đuôi khác…</button>';
    $("#fscope").classList.toggle("hidden", !st.scope);
    $("#fscope").innerHTML = st.scope
      ? `<span class="muted small">Chỉ trong:</span><button class="f-chip on" data-act="unscope" title="${esc(st.scope)}">${esc(st.scopeName)} ✕</button>` : "";
    document.querySelectorAll(".f-head button").forEach((b) => {
      const on = b.dataset.s === st.sort;
      b.classList.toggle("act", on);
      b.textContent = b.dataset.t + (on ? (st.desc ? " ▼" : " ▲") : "");
    });
  }

  function liveText(c) {
    const roots = c.roots || [];
    if (!c.enabled) return ["off", "Tìm tệp đang tắt"];
    if (c.error) return ["bad", c.error];
    if (c.scan) return ["busy", `Đang quét ${base(c.scan.root)}: ${num(c.scan.files)} tệp, ${num(c.scan.dirs)} thư mục`];
    const off = roots.filter((r) => r.state === "offline");
    if (off.length) return ["bad", `Mất kết nối ${off.map((r) => base(r.path)).join(", ")}, đang dùng danh sách cũ`];
    if (roots.some((r) => r.state === "scanning")) return ["busy", "Đang quét…"];
    if (!roots.length) return [c.root_count ? "busy" : "off", c.root_count ? "Đang khởi động…" : ""];
    if (roots.every((r) => r.state === "watching")) return ["ok", "Đang theo dõi thay đổi"];
    return ["ok", "Có nguồn không theo dõi được, tự quét lại mỗi 6 giờ"];
  }

  function renderStatus() {
    const c = st.cat;
    if (!c) return;
    $("#fcount").textContent = `${num(st.total)} ${st.folders ? "thư mục" : "tệp"}`;
    const [k, text] = liveText(c);
    $("#flive").innerHTML = text ? `<span class="fdot ${k}"></span>${esc(text)}` : "";
    $("#frescan").classList.toggle("hidden", !(c.enabled && c.running && !c.scan));
  }

  // ---------------- Khối "Cùng thư mục" ----------------
  /** Vẽ vào ``box`` các tệp quanh ``item``. ctx.pick(i): khi bấm một tệp. */
  function near(box, item, ctx) {
    const token = (box._token = (box._token || 0) + 1);
    const home = item.group === "folder" ? item.path : item.folder;
    async function load(folder, recursive) {
      let d;
      try {
        const u = new URLSearchParams({ path: item.path, folder, recursive });
        d = await api(`/api/files/siblings?${u}`);
      } catch (e) {
        if (box._token === token) box.innerHTML = `<div class="muted small">${esc(e.message)}</div>`;
        return;
      }
      if (box._token !== token) return;
      const cr = d.crumbs;
      const indexed = d.source === "catalog"; // "live": nguồn chưa có trong danh mục, server đọc thẳng một thư mục
      const up = indexed && cr.length > 1 ? cr[cr.length - 2] : null;
      // Đường dẫn đầy đủ của tệp vẫn hiện khi đang xem thư mục cha; phần đang xem được tô đậm.
      const full = box._full && box._full.length > cr.length ? box._full : (box._full = cr);
      let h = `<div class="crumbs">${full.map((c, i) => `<button class="${i === cr.length - 1 ? "cur" : ""}" data-lv="${i}" title="${esc(c.path)}">${esc(c.name)}</button>`).join("›")}</div>`
        + `<div class="near-head"><b>${recursive ? `Trong ${esc(cr[cr.length - 1].name)}` : "Cùng thư mục"}</b> <span class="muted small">(${num(d.count)} tệp)</span> ${indexed ? '<button class="btn-link" data-act="in">Tìm trong đây</button>' : ""}</div>`;
      const rows = [];
      for (const g of d.groups) {
        h += `<div class="sib-h">${esc(g.name)} · ${num(g.count)}</div>`;
        for (const i of g.items.slice(0, 6)) {
          rows.push(i);
          h += `<div class="sib" data-k="${rows.length - 1}" title="${esc(i.path)}">${tag(i)}<span class="sib-n">${esc(i.name)}</span>`
            + `<button data-act="open" title="${i.blocked ? "Mở thư mục chứa tệp" : "Mở tệp"}">${i.blocked ? "📂" : "Mở"}</button></div>`;
        }
        if (g.count > 6) h += indexed ? `<button class="btn-link small" data-act="in">và ${num(g.count - 6)} tệp nữa</button>` : `<div class="muted small">và ${num(g.count - 6)} tệp nữa</div>`;
      }
      if (!d.count) h += '<div class="muted small">Không có tệp nào khác thuộc các loại đang bật.</div>';
      if (up) h += '<button class="btn-secondary btn-sm near-up" data-act="up"></button>';
      box.innerHTML = h;
      if (up) {
        const btn = box.querySelector(".near-up");
        btn.textContent = `Xem cả ${up.name}`;
        api(`/api/files/siblings?${new URLSearchParams({ path: item.path, folder: up.path, recursive: true })}`)
          .then((x) => { if (box._token === token && btn.isConnected) btn.textContent = `Xem cả ${up.name} (${num(x.count)} tệp)`; }).catch(() => {});
      }
      box.onclick = (e) => {
        const act = e.target.dataset.act;
        const row = e.target.closest("[data-k]");
        if (act === "in") setScope(d.folder);
        else if (act === "up") load(up.path, true);
        else if (act === "open") openFile(rows[row.dataset.k]);
        else if (e.target.dataset.lv) { const c = full[e.target.dataset.lv]; load(c.path, c.path !== full[full.length - 1].path); }
        else if (row) ctx.pick(rows[row.dataset.k], row);
      };
      box.ondblclick = (e) => { const row = e.target.closest("[data-k]"); if (row && !e.target.dataset.act) openFile(rows[row.dataset.k]); };
    }
    box._full = null;
    load(home, false);
  }

  function setScope(folder) {
    st.scope = folder;
    st.scopeName = base(folder);
    switchTab("files");
    $("#fq").value = "";
    renderChips();
    run();
  }

  function renderSide() {
    const s = $("#fside");
    const f = st.sel;
    s.classList.toggle("empty", !f);
    if (!f) {
      s.innerHTML = '<div class="muted small">Chọn một tệp để xem chi tiết và các tệp cùng thư mục.</div>';
      return;
    }
    const pic = THUMB_EXTS.has(f.ext)
      ? `<div class="f-thumb"><img alt="" src="/api/thumb?path=${encodeURIComponent(f.path)}&mtime=${f.mtime}&size=${f.size}" /></div>`
      : `<div class="f-thumb" style="background:${color(f.group)}">${f.group === "folder" ? "Thư mục" : `.${esc(f.ext)}`}</div>`;
    const canOpen = f.group !== "folder" && !f.blocked;
    s.innerHTML = `<div class="f-side-top"><span class="muted small">Chi tiết</span><button class="btn-ghost btn-xs" data-do="close">✕</button></div>${pic}
      <div class="insp-name">${esc(f.name)}</div>
      ${f.group === "folder" ? "" : `<div class="muted small">${size(f.size)} · ${date(f.mtime)}</div>`}
      ${f.blocked ? '<div class="muted small">Tệp chạy được hoặc lối tắt: chỉ mở thư mục.</div>' : ""}
      <div class="btn-row">${canOpen ? '<button class="btn-primary btn-sm" data-do="open">Mở tệp</button>' : ""}
      <button class="btn-secondary btn-sm" data-do="folder">Mở thư mục</button><button class="btn-ghost btn-sm" data-do="copy">Chép đường dẫn</button></div>
      <div class="near"></div>`;
    const img = s.querySelector(".f-thumb img");
    if (img) img.onerror = () => { img.parentElement.style.background = color(f.group); img.replaceWith(`.${f.ext}`); };
    near(s.querySelector(".near"), f, {
      pick: (i) => { st.sel = i; st.selIndex = -1; draw(); renderSide(); },
    });
  }

  // ---------------- Nối với app.js ----------------
  function applyCatalog(c) {
    if (saves) return; // đang lưu nhóm: tin trạng thái này còn mang lựa chọn cũ
    const before = st.cat;
    st.cat = c;
    renderChips();
    renderStatus();
    renderRootStatus();
    if (st.shown && !st.total && (!before || before.enabled !== c.enabled || before.root_count !== c.root_count || !!before.scan !== !!c.scan)) draw();
  }

  /** Dòng trạng thái của từng nguồn ở "Thư viện & Nguồn". */
  function renderRootStatus() {
    const norm = (p) => String(p).replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
    document.querySelectorAll("[data-root-status]").forEach((el) => {
      const k = norm(el.dataset.rootStatus);
      const r = ((st.cat && st.cat.roots) || []).find((x) => k === norm(x.path) || k.startsWith(`${norm(x.path)}\\`));
      const names = { scanning: "đang quét", watching: "đang theo dõi", polling: "tự quét lại mỗi 6 giờ", offline: "mất kết nối", starting: "đang khởi động" };
      el.textContent = !r ? "" : norm(r.path) === k ? `${num(r.files)} tệp · ${names[r.state] || r.state}` : `nằm trong ${base(r.path)}`;
    });
  }

  let changedTimer = null;
  function catalogChanged() {
    if (changedTimer) return;
    changedTimer = setTimeout(() => { changedTimer = null; if (st.shown) run(true); else st.stale = true; }, 400);
  }

  document.addEventListener("yaif:tab", (e) => {
    st.shown = e.detail === "files";
    if (!st.shown) return;
    if (st.gen === 0 || st.stale) { st.stale = false; run(st.gen > 0); }
    $("#fq").focus();
  });

  $("#fq").addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(() => run(), 70); });
  let frame = 0;
  $("#flist").addEventListener("scroll", () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; draw(); }); });
  window.addEventListener("resize", () => { if (st.shown) draw(); });
  $("#frows").addEventListener("click", (e) => {
    const act = e.target.dataset.act;
    if (act === "library") switchTab("library");
    else if (act === "enable") post("/api/files/enable", { enabled: true }).then((c) => { applyCatalog(c); run(); }).catch((x) => toast(x.message, "err"));
    const r = e.target.closest("[data-i]");
    if (r) choose(Number(r.dataset.i));
  });
  $("#frows").addEventListener("dblclick", (e) => { if (e.target.closest("[data-i]")) openFile(st.sel); });
  $("#fside").addEventListener("click", (e) => {
    const a = e.target.dataset.do;
    if (a === "open") openFile(st.sel);
    else if (a === "folder") openFolder(st.sel);
    else if (a === "copy") copyPath(st.sel);
    else if (a === "close") { st.sel = null; st.selIndex = -1; draw(); renderSide(); }
  });
  $("#frescan").addEventListener("click", () => post("/api/files/rescan").then(() => toast("Đang quét lại.")).catch((x) => toast(x.message, "err")));
  document.querySelector(".f-head").addEventListener("click", (e) => {
    const k = e.target.dataset.s;
    if (!k) return;
    st.desc = k === st.sort ? !st.desc : !(k === "name" || k === "path");
    st.sort = k;
    renderChips();
    run();
  });
  $("#fscope").addEventListener("click", (e) => { if (e.target.dataset.act === "unscope") { st.scope = ""; renderChips(); run(); } });

  let saving = Promise.resolve();
  let saves = 0;
  function saveGroups(groups, exts) {
    st.cat = { ...st.cat, custom_exts: exts, groups: st.cat.groups.map((g) => ({ ...g, on: groups.includes(g.id) })) };
    renderChips();
    const mine = ++saves;
    saving = saving.then(async () => {
      if (mine !== saves) return; // đã có lần bấm sau, lần đó mang đủ thay đổi
      try {
        const c = await post("/api/files/groups", { groups, custom_exts: exts });
        if (mine !== saves) return;
        saves = 0;
        applyCatalog(c);
        run();
        if (st.sel) renderSide();
      } catch (e) { saves = 0; toast(e.message, "err"); loadState(); }
    });
  }
  $("#fchips").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || !st.cat) return;
    const on = st.cat.groups.filter((g) => g.on).map((g) => g.id);
    const exts = st.cat.custom_exts;
    if (b.dataset.g) saveGroups(on.includes(b.dataset.g) ? on.filter((g) => g !== b.dataset.g) : [...on, b.dataset.g], exts);
    else if (b.dataset.x) saveGroups(on, exts.filter((x) => x !== b.dataset.x));
    else if (b.dataset.act === "ext") {
      const inp = document.createElement("input");
      inp.className = "input f-ext";
      inp.placeholder = "vd: txt, lsp";
      b.replaceWith(inp);
      inp.focus();
      let done = false;
      const finish = (ok) => {
        if (done) return;
        done = true;
        const v = inp.value.trim();
        inp.remove();
        chipKey = "";
        const cat = st.cat;
        if (ok && v) saveGroups(cat.groups.filter((g) => g.on).map((g) => g.id), [...cat.custom_exts, v]); else renderChips();
      };
      inp.addEventListener("keydown", (k) => { k.stopPropagation(); if (k.key === "Enter") finish(true); else if (k.key === "Escape") finish(false); });
      inp.addEventListener("blur", () => finish(true));
    }
  });

  document.addEventListener("keydown", (e) => {
    if (!st.shown || e.ctrlKey || e.altKey || e.metaKey) return;
    const t = e.target;
    if (/^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(t.tagName) && t.id !== "fq") return;
    const step = Math.max(1, Math.floor($("#flist").clientHeight / ROW) - 1);
    const move = { ArrowDown: 1, ArrowUp: -1, PageDown: step, PageUp: -step }[e.key];
    if (move) {
      e.preventDefault();
      if (st.total) choose(Math.max(0, Math.min(Math.min(st.total, MAX_ROWS) - 1, st.selIndex < 0 ? 0 : st.selIndex + move)));
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (typing) run(); // gõ xong bấm Enter ngay: tìm luôn, chưa mở gì
      else if (!stale && st.sel && st.selIndex >= 0) openFile(st.sel);
      else if (st.total) choose(0);
    } else if (e.key === "Escape" && t.id === "fq") {
      t.value = "";
      run();
    }
  });

  window.YAIF.files = {
    applyCatalog, catalogChanged, renderRootStatus,
    /** Cột chi tiết ảnh: tệp cùng thư mục với ảnh đang chọn. */
    nearImage(hit) {
      const box = $("#insp-near");
      box.classList.toggle("hidden", !!hit.is_cloud);
      if (hit.is_cloud) return;
      near(box, { path: hit.path, folder: hit.path.replace(/\\[^\\]*$/, ""), group: "image" }, {
        pick: (_i, row) => { box.querySelectorAll(".sib.sel").forEach((x) => x.classList.remove("sel")); row.classList.add("sel"); },
      });
    },
  };
  renderSide();
  if (window.YAIF.state.data) applyCatalog(window.YAIF.state.data.catalog);
  void loadState;
})();
