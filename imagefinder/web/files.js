/* Tab "Tìm tệp" và khối "Cùng thư mục" (dùng chung với cột chi tiết ảnh). Nạp sau app.js. */
(() => {
  const { api, toast, switchTab, loadState } = window.YAIF;
  const $ = (s) => document.querySelector(s);
  const ROW = 30;
  const PAGE = 200;
  const MAX_ROWS = 400000; // trình duyệt giới hạn chiều cao phần tử khoảng 33 triệu px
  const COLORS = {
    pdf: "#c0392b", office: "#1e8449", cad: "#b9770e", "3d": "#2471a3", image: "#7d3c98",
    cnc: "#566573", code: "#2e4053", archive: "#7e5109", media: "#117864", other: "#626567", folder: "#b7950b",
  };
  const THUMB_EXTS = new Set(["jpg", "jpeg", "png", "webp", "bmp", "gif", "tif", "tiff"]);
  const FIRST_CHIPS = 5;

  const st = {
    cat: null, sort: "mtime", desc: true, scope: "", scopeName: "",
    total: 0, words: [], folders: false, pages: new Map(), gen: 0,
    sel: null, selIndex: -1, abort: null, shown: false,
    picked: new Map(), anchor: -1, folderTotal: 0, trail: [],
    mixed: localStorage.getItem("yaif.files.mixed") !== "0", // thư mục nằm chung kết quả với tệp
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
    if (i.group === "folder") {
      try { toast((await post("/api/action/open-folder", { path: i.path, enter: true })).message); } catch (e) { toast(e.message, "err"); }
      return;
    }
    if (i.blocked) { await openFolder(i); return; }
    try { toast((await post("/api/action/open-file", { path: i.path })).message); } catch (e) { toast(e.message, "err"); }
  }
  async function openFolder(i) {
    if (!i) return;
    try { toast((await post("/api/action/open-folder", { path: i.path })).message); } catch (e) { toast(e.message, "err"); }
  }
  async function copyPaths(items) {
    const all = items.map((i) => i.path);
    try { await navigator.clipboard.writeText(all.join("\r\n")); toast(all.length > 1 ? `Đã chép ${num(all.length)} đường dẫn.` : "Đã chép đường dẫn."); } catch { toast("Không chép được.", "err"); }
  }

  /** Hộp hỏi nhỏ. input: chữ có sẵn trong ô nhập (null = chỉ hỏi có / không). Trả về null nếu bỏ qua. */
  function ask({ title, text = "", input = null, ok = "Đồng ý", danger = false, stem = false }) {
    return new Promise((done) => {
      const m = document.createElement("div");
      m.className = "modal-backdrop f-ask";
      m.innerHTML = `<div class="modal" role="dialog"><div class="modal-head"><h3>${esc(title)}</h3></div><div class="modal-body">${text ? `<div class="f-ask-text">${esc(text)}</div>` : ""}${input === null ? "" : '<input class="input" spellcheck="false" maxlength="255" />'}</div>`
        + `<div class="modal-foot"><button class="btn-secondary btn-sm" data-a="no">Bỏ qua</button><button class="${danger ? "btn-danger" : "btn-primary"} btn-sm" data-a="yes">${esc(ok)}</button></div></div>`;
      document.body.appendChild(m);
      const box = m.querySelector("input");
      const end = (v) => { m.remove(); $("#flist").focus({ preventScroll: true }); done(v); };
      if (box) {
        box.value = input;
        box.focus();
        const dot = stem ? input.lastIndexOf(".") : -1;
        box.setSelectionRange(0, dot > 0 ? dot : input.length);
      } else m.querySelector('[data-a="no"]').focus(); // bấm Enter nhầm thì không xoá gì
      m.addEventListener("click", (e) => { if (e.target === m || e.target.dataset.a === "no") end(null); else if (e.target.dataset.a === "yes") end(box ? box.value : true); });
      m.addEventListener("keydown", (e) => {
        e.stopPropagation();
        if (e.key === "Escape") end(null);
        else if (e.key === "Enter" && box && e.target === box) end(box.value);
      });
    });
  }

  const chosen = () => (st.picked.size ? [...st.picked.values()] : st.sel ? [st.sel] : []);
  /** items được chốt ngay lúc bấm: bảng có thể tự làm mới trong lúc hộp hỏi đang mở. */
  async function act(op, items = chosen()) {
    const one = items[0];
    if (!one) return;
    const what = items.length > 1 ? `${num(items.length)} mục` : `“${one.name}”`;
    const body = { op, paths: items.map((i) => i.path) };
    if (op === "rename") {
      if (items.length > 1) { toast("Mỗi lần chỉ đổi tên được một mục.", "err"); return; }
      const name = await ask({ title: "Đổi tên", input: one.name, ok: "Đổi tên", stem: one.group !== "folder" });
      if (name === null || name.trim() === one.name) return;
      body.name = name;
      const ext = (n) => { const k = n.lastIndexOf("."); return k > 0 ? n.slice(k).toLowerCase() : ""; };
      if (one.group !== "folder" && ext(name.trim()) !== ext(one.name)
        && !(await ask({ title: "Đổi cả đuôi tệp?", text: `Đuôi đổi từ “${ext(one.name) || "không có"}” thành “${ext(name.trim()) || "không có"}”. Tệp có thể không mở được bằng phần mềm cũ.`, ok: "Vẫn đổi" }))) return;
    } else if (op === "delete") {
      let gone;
      try { gone = (await post("/api/action/files", { op: "delete_check", paths: body.paths })).permanent; } catch (e) { toast(e.message, "err"); return; }
      const list = (a) => a.slice(0, 6).map((i) => `• ${i.name}${i.group === "folder" ? " (thư mục và mọi thứ bên trong)" : ""}`).join("\n") + (a.length > 6 ? `\n… và ${num(a.length - 6)} mục nữa` : "");
      const lost = new Set(gone);
      const net = items.filter((i) => lost.has(i.path));
      const bin = items.filter((i) => !lost.has(i.path));
      const text = [net.length && `XOÁ HẲN, không lấy lại được (ổ mạng hoặc ổ rời không có Thùng rác):\n${list(net)}`, bin.length && `Chuyển vào Thùng rác:\n${list(bin)}`].filter(Boolean).join("\n\n");
      if (!(await ask({ title: net.length ? `Xoá hẳn ${num(net.length)} mục?` : `Chuyển ${items.length > 1 ? what : "mục này"} vào Thùng rác?`, text, ok: net.length ? "Xoá hẳn" : "Xoá", danger: true }))) return;
      body.permanent = net.map((i) => i.path);
    }
    try {
      const r = await post("/api/action/files", body);
      toast(r.message);
      if (op === "rename" || op === "delete") {
        if (st.sel && items.some((i) => i.path === st.sel.path)) { st.sel = null; st.selIndex = -1; }
        st.picked.clear();
        draw();
        renderStatus();
        renderSide();
        setTimeout(() => { if (st.shown) renderSide(); else if (imageHit) window.YAIF.files.nearImage(imageHit); }, 1500); // khi danh mục đã cập nhật
      }
    } catch (e) { toast(e.message, "err"); }
  }

  async function skipFolder(path) {
    if (!(await ask({ title: "Bỏ qua thư mục này?", text: `${path}\nTên tệp bên trong sẽ không còn hiện khi tìm. Tệp trên đĩa giữ nguyên. Sửa lại ở “Thư viện & Nguồn”.`, ok: "Bỏ qua thư mục" }))) return;
    try { applyCatalog(await post("/api/files/excludes", { add: [path] })); toast("Đã thêm vào danh sách bỏ qua."); } catch (e) { toast(e.message, "err"); }
  }

  let menu = null;
  function closeMenu() { if (menu) { menu.remove(); menu = null; } }
  function openMenu(x, y, items) {
    closeMenu();
    const one = items.length === 1 ? items[0] : null;
    const rows = [
      one && (one.group === "folder" || !one.blocked) && ["Mở", "Enter", () => openFile(one)],
      one && one.group !== "folder" && !one.blocked && ["Mở bằng…", "", () => act("open_with", items)],
      one && ["Mở thư mục chứa nó", "", () => openFolder(one)],
      one && one.group === "folder" && ["Tìm trong thư mục này", "", () => setScope(one.path)],
      null,
      ["Chép", "Ctrl+C", () => act("copy", items)],
      ["Cắt", "Ctrl+X", () => act("cut", items)],
      ["Chép đường dẫn", "", () => copyPaths(items)],
      null,
      one && ["Đổi tên", "F2", () => act("rename", items)],
      ["Xoá", "Delete", () => act("delete", items)],
      one && one.group === "folder" && ["Bỏ qua thư mục này khi quét", "", () => skipFolder(one.path)],
      one && null,
      one && ["Thuộc tính", "", () => act("properties", items)],
    ].filter((r) => r !== false && r !== undefined);
    menu = document.createElement("div");
    menu.className = "f-menu";
    rows.forEach((r) => {
      const el = document.createElement(r ? "button" : "hr");
      if (r) {
        el.innerHTML = `<span>${esc(r[0])}</span><kbd>${esc(r[1])}</kbd>`;
        el.addEventListener("click", () => { closeMenu(); r[2](); });
      }
      menu.appendChild(el);
    });
    document.body.appendChild(menu);
    const b = menu.getBoundingClientRect();
    menu.style.left = `${Math.max(4, Math.min(x, innerWidth - b.width - 4))}px`;
    menu.style.top = `${Math.max(4, Math.min(y, innerHeight - b.height - 4))}px`;
  }
  document.addEventListener("mousedown", (e) => { if (menu && !menu.contains(e.target)) closeMenu(); }, true);
  window.addEventListener("blur", closeMenu);
  window.addEventListener("resize", closeMenu);

  // ---------------- Tìm ----------------
  let stale = false; // câu tìm đã đổi mà kết quả chưa về: bảng đang hiện là của câu trước
  async function fetchPage(p, gen, signal, fresh) {
    const u = new URLSearchParams({ q: $("#fq").value, sort: st.sort, desc: st.desc, limit: PAGE, offset: p * PAGE, scope: st.scope, mixed: st.mixed });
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
    // Danh mục vừa đổi thì bảng cũ vẫn đúng là của câu này: cứ cho bấm. Câu mới thì phải chờ kết quả.
    if (!keep) stale = true;
    if (!keep) { st.selIndex = -1; clearTimeout(typing); typing = null; st.picked.clear(); st.anchor = -1; }
    try {
      const r = await fetchPage(first, gen, st.abort.signal, true);
      if (!r) return;
      stale = false;
      st.total = r.total;
      st.words = r.words || [];
      st.folders = r.folders;
      st.folderTotal = r.folder_total || 0;
      st.anchor = -1; // thứ tự dòng có thể đã khác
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
      drawn = "";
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
      h += `<div draggable="true" class="f-item${st.sel && f.path === st.sel.path ? " sel" : ""}${st.picked.has(f.path) ? " pick" : ""}" data-i="${i}" style="top:${i * ROW}px" title="${esc(f.path)}">`
        + `<div>${tag(f)}${hi(f.name)}</div><div class="p">${hi(where)}</div>`
        + `<div class="s">${f.group === "folder" ? "" : size(f.size)}</div><div class="d">${date(f.mtime)}</div></div>`;
    }
    if (h !== drawn || !$("#frows").firstChild) $("#frows").innerHTML = drawn = h; // không đổi thì để yên, kẻo mất cú bấm hay cú kéo đang dở
    document.querySelector(".f-head").style.paddingRight = `${16 + list.offsetWidth - list.clientWidth}px`; // chừa đúng bằng thanh cuộn
  }
  let drawn = "";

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

  const MAX_PICK = 2000;
  /** how: "" chọn một; "add" thêm / bớt (Ctrl); "range" chọn cả đoạn (Shift). */
  async function choose(i, how = "") {
    if (stale) return false;
    const gen = st.gen;
    const f = await itemAt(i);
    if (!f || gen !== st.gen) return false;
    if (how === "range") {
      const from = st.anchor >= 0 ? st.anchor : st.selIndex >= 0 ? st.selIndex : i;
      const [a, z] = from < i ? [from, i] : [i, from];
      if (z - a >= MAX_PICK) { toast(`Chỉ chọn được tối đa ${num(MAX_PICK)} mục.`, "err"); return false; }
      const got = [];
      for (let k = a; k <= z; k++) { const x = await itemAt(k); if (x) got.push(x); }
      if (gen !== st.gen) return false;
      st.picked = new Map(got.map((x) => [x.path, x]));
      st.anchor = from;
    } else if (how === "add") {
      if (!st.picked.size && st.sel) st.picked.set(st.sel.path, st.sel);
      if (st.picked.has(f.path)) st.picked.delete(f.path); else if (st.picked.size < MAX_PICK) st.picked.set(f.path, f);
      st.anchor = i;
    } else { st.picked.clear(); st.anchor = i; }
    st.selIndex = i;
    // Ctrl + bấm để bỏ: mục vừa bỏ không được còn là mục đang chọn.
    st.sel = how === "add" && !st.picked.has(f.path) ? [...st.picked.values()].pop() || null : f;
    const l = $("#flist");
    if (i * ROW < l.scrollTop) l.scrollTop = i * ROW;
    if ((i + 1) * ROW > l.scrollTop + l.clientHeight) l.scrollTop = (i + 1) * ROW - l.clientHeight;
    draw();
    renderStatus();
    renderSide();
    return true;
  }

  // ---------------- Hàng loại tệp, phạm vi, trạng thái ----------------
  let chipKey = "";
  function renderChips() {
    const c = st.cat;
    if (!c) return;
    const key = JSON.stringify([c.groups.map((g) => [g.id, g.on, g.count]), c.custom_exts, st.scope, st.trail.length, st.sort, st.desc, st.mixed]);
    if (key === chipKey || document.querySelector(".f-ext")) return;
    chipKey = key;
    const chip = (g) => {
      const n = g.count ? `<span class="n">${num(g.count)}</span>` : "";
      const tip = `${g.on ? "Đang tìm" : "Bấm để tìm thêm"}: ${g.exts.length ? g.exts.map((e) => `.${e}`).join(" ") : "mọi đuôi chưa thuộc nhóm nào"}`;
      return `<button class="f-chip ${g.on ? "on" : "off"}" data-g="${esc(g.id)}" title="${esc(tip)}">${g.on ? "" : "+ "}${esc(g.name)}${n}</button>`;
    };
    $("#fchips").innerHTML = `<button class="f-chip ${st.mixed ? "on" : "off"}" data-act="mixed" title="Hiện cả thư mục có tên khớp">${st.mixed ? "" : "+ "}Thư mục</button>` + c.groups.slice(0, FIRST_CHIPS).map(chip).join("") + '<span class="f-sep"></span>'
      + c.groups.slice(FIRST_CHIPS).map(chip).join("")
      + c.custom_exts.map((e) => `<button class="f-chip on" data-x="${esc(e)}" title="Bấm để bỏ đuôi này">.${esc(e)} ✕</button>`).join("")
      + '<button class="f-chip off" data-act="ext" title="Thêm một đuôi tệp riêng">+ Đuôi khác…</button>';
    $("#fscope").classList.toggle("hidden", !st.scope);
    $("#fscope").innerHTML = st.scope
      ? `${st.trail.length ? '<button class="btn-secondary btn-xs" data-act="back">← Quay lại</button>' : ""}<span class="muted small">Đang xem trong thư mục</span><button class="f-chip on" data-act="unscope" title="${esc(st.scope)}\nBấm để tìm lại ở mọi nguồn">📁 ${esc(st.scopeName)} ✕</button>` : "";
    document.querySelectorAll(".f-head button").forEach((b) => {
      const on = b.dataset.s === st.sort;
      b.classList.toggle("act", on);
      b.textContent = b.dataset.t + (on ? (st.desc ? " ▼" : " ▲") : "");
    });
  }

  function liveText(c) {
    const roots = c.roots || [];
    const slow = roots.some((r) => r.state === "polling");
    if (!c.enabled) return ["off", "Tìm tệp đang tắt"];
    if (c.error) return ["bad", c.error];
    if (c.scan) return ["busy", `Đang quét ${base(c.scan.root)}: ${num(c.scan.files)} tệp, ${num(c.scan.dirs)} thư mục`];
    const off = roots.filter((r) => r.state === "offline");
    if (off.length) return ["bad", `Mất kết nối ${off.map((r) => base(r.path)).join(", ")}, đang dùng danh sách cũ`];
    if (roots.some((r) => r.state === "scanning")) return ["busy", "Đang quét…"];
    if (!roots.length) return [c.root_count ? "busy" : "off", c.root_count ? "Đang khởi động…" : ""];
    if (!slow) return ["ok", "Đang theo dõi thay đổi"];
    return ["ok", "Có nguồn không theo dõi được, tự quét lại mỗi 6 giờ"];
  }

  function renderStatus() {
    const c = st.cat;
    if (!c) return;
    const nf = st.total - st.folderTotal;
    $("#fcount").textContent = (st.folders ? `${num(st.total)} thư mục` : `${num(nf)} tệp${st.folderTotal ? `, ${num(st.folderTotal)} thư mục` : ""}`)
      + (st.picked.size > 1 ? ` · đang chọn ${num(st.picked.size)}` : "");
    const [k, text] = liveText(c);
    $("#flive").innerHTML = text ? `<span class="fdot ${k}"></span>${esc(text)}` : "";
    $("#frescan").classList.toggle("hidden", !(c.enabled && c.running && !c.scan));
  }

  // ---------------- Khối "Cùng thư mục" ----------------
  /** Vẽ vào ``box`` các tệp cùng thư mục với ``item``. ctx.pick(i): khi bấm một tệp.
   *  Muốn xem thư mục cha hay cả danh sách thì mở ở bảng chính, không đổ thêm vào cột hẹp này. */
  async function near(box, item, ctx) {
    const token = (box._token = (box._token || 0) + 1);
    const home = item.group === "folder" ? item.path : item.folder;
    let d;
    try {
      d = await api(`/api/files/siblings?${new URLSearchParams({ path: item.path, folder: home, recursive: false })}`);
    } catch (e) {
      if (box._token === token) box.innerHTML = `<div class="muted small">${esc(e.message)}</div>`;
      return;
    }
    if (box._token !== token) return;
    const cr = d.crumbs;
    const indexed = d.source === "catalog"; // "live": nguồn chưa có trong danh mục, server đọc thẳng một thư mục
    const here = indexed ? cr[cr.length - 1] : null; // thư mục cha thì bấm trên dòng đường dẫn
    let h = `<div class="crumbs">${cr.map((c, i) => `<button class="${i === cr.length - 1 ? "cur" : ""}" data-lv="${i}" ${indexed ? "" : "disabled"} title="Xem danh sách trong thư mục ${esc(c.name)}">${esc(c.name)}</button>`).join("›")}</div>`
      + `<div class="near-head"><b>${item.group === "folder" ? "Trong thư mục này" : "Cùng thư mục"}</b> <span class="muted small">(${num(d.count)} tệp${item.group === "folder" ? "" : " khác"})</span></div>`;
    const rows = [];
    for (const g of d.groups) {
      h += `<div class="sib-h">${esc(g.name)} · ${num(g.count)}</div>`;
      for (const i of g.items.slice(0, 6)) {
        rows.push(i);
        h += `<div class="sib" draggable="true" data-k="${rows.length - 1}" title="${esc(i.path)}">${tag(i)}<span class="sib-n">${esc(i.name)}</span>`
          + `<button data-act="open" title="${i.blocked ? "Mở thư mục chứa tệp" : "Mở tệp"}">${i.blocked ? "📂" : "Mở"}</button></div>`;
      }
      if (g.count > 6) h += `<div class="muted small">và ${num(g.count - 6)} tệp nữa</div>`;
    }
    if (!d.count) h += '<div class="muted small">Không có tệp nào khác thuộc các loại đang bật.</div>';
    if (here) {
      h += `<button class="near-list" title="Mở danh sách ở bảng chính: ${esc(here.path)}"><span class="nl-do">Xem danh sách trong thư mục</span>`
        + `<span class="nl-dir"><span class="nl-ico" aria-hidden="true">📁</span><b>${esc(here.name)}</b><span class="nl-n"></span></span></button>`;
    }
    box.innerHTML = h;
    if (here) {
      api(`/api/files/search?${new URLSearchParams({ q: "", scope: here.path, limit: 1 })}`)
        .then((x) => { if (box._token === token) box.querySelector(".nl-n").textContent = `${num(x.total)} tệp`; }).catch(() => {});
    }
    const rowOf = (e) => { const r = e.target.closest("[data-k]"); return r && rows[r.dataset.k]; };
    box.onclick = (e) => {
      const t = e.target;
      const f = rowOf(e);
      if (t.closest(".near-list")) setScope(here.path);
      else if (t.dataset.lv && indexed) setScope(cr[t.dataset.lv].path);
      else if (t.dataset.act === "open") openFile(f);
      else if (f) ctx.pick(f, t.closest("[data-k]"));
    };
    box.ondblclick = (e) => { if (rowOf(e) && !e.target.dataset.act) openFile(rowOf(e)); };
    box.oncontextmenu = (e) => { if (rowOf(e)) { e.preventDefault(); openMenu(e.clientX, e.clientY, [rowOf(e)]); } };
    box.ondragstart = (e) => { if (rowOf(e)) dragOut(e, [rowOf(e)]); };
  }

  /** Mở danh sách của một thư mục ở bảng chính; nhớ chỗ đang đứng để quay lại. */
  function setScope(folder) {
    if (!st.shown || st.scope !== folder || $("#fq").value) st.trail.push(st.shown ? { q: $("#fq").value, scope: st.scope, name: st.scopeName } : { tab: true });
    st.scope = folder;
    st.scopeName = base(folder);
    $("#fq").value = "";
    if (st.shown) { renderChips(); run(); } else { st.stale = false; st.gen++; switchTab("files"); renderChips(); run(); }
  }
  function goBack() {
    const t = st.trail.pop();
    if (!t) return;
    st.scope = t.scope || "";
    st.scopeName = t.name || "";
    $("#fq").value = t.q || "";
    renderChips();
    if (t.tab) { st.stale = true; switchTab("search"); } else run();
  }

  /** Kéo tệp ra Explorer, email... Trình duyệt không tự làm được với đường dẫn thật nên nhờ cửa sổ app. */
  function dragOut(e, items) {
    e.preventDefault();
    post("/api/action/files", { op: "drag", paths: items.map((i) => i.path) }).catch((x) => toast(x.message, "err"));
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
      <div class="muted small">${f.group === "folder" ? "" : `${size(f.size)} · `}${date(f.mtime)}</div>
      ${f.blocked ? '<div class="muted small">Tệp chạy được hoặc lối tắt: chỉ mở thư mục.</div>' : ""}
      <div class="btn-row">${canOpen ? '<button class="btn-primary btn-sm" data-do="open">Mở tệp</button>' : f.group === "folder" ? '<button class="btn-primary btn-sm" data-do="open">Mở</button>' : ""}
      <button class="btn-secondary btn-sm" data-do="folder">Mở thư mục</button><button class="btn-secondary btn-sm" data-do="menu" title="Chép, cắt, đổi tên, xoá… (hoặc bấm chuột phải vào tệp)">Thao tác khác ▾</button></div>
      <div class="near"></div>`;
    const img = s.querySelector(".f-thumb img");
    if (img) img.onerror = () => { img.parentElement.style.background = color(f.group); img.replaceWith(`.${f.ext}`); };
    near(s.querySelector(".near"), f, {
      pick: (i) => { st.sel = i; st.selIndex = -1; st.picked.clear(); draw(); renderSide(); renderStatus(); },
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
    renderExcludes();
    if (st.shown && !st.total && (!before || before.enabled !== c.enabled || before.root_count !== c.root_count || !!before.scan !== !!c.scan)) draw();
  }

  /** Dòng trạng thái của từng nguồn ở "Thư viện & Nguồn". */
  function renderRootStatus() {
    const norm = (p) => String(p).replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
    document.querySelectorAll("[data-root-status]").forEach((el) => {
      const k = norm(el.dataset.rootStatus);
      const r = ((st.cat && st.cat.roots) || []).filter((x) => k === norm(x.path) || k.startsWith(`${norm(x.path)}\\`))
        .sort((a, b) => b.path.length - a.path.length)[0]; // nguồn sát nhất
      const names = { scanning: "đang quét", watching: "đang theo dõi", polling: "tự quét lại mỗi 6 giờ", offline: "mất kết nối", starting: "đang khởi động" };
      el.textContent = !r ? "" : norm(r.path) === k ? `${num(r.files)} tệp · ${names[r.state] || r.state}` : `nằm trong ${base(r.path)}`;
    });
  }

  // ---------------- Thư mục bỏ qua ----------------
  const box = $("#ex-rules");
  let exKey = null;
  function renderExcludes() {
    const rules = (st.cat && st.cat.excludes) || [];
    const key = rules.join("\n");
    if (key === exKey) return;
    if (exKey === null || box.value === exKey) box.value = key; // đang sửa dở thì không đè lên
    exKey = key;
    exDirty();
  }
  function exDirty() { $("#btn-ex-save").disabled = box.value.trim() === (exKey || "").trim(); }
  async function saveExcludes(body, msg) {
    try {
      const c = await post("/api/files/excludes", body);
      exKey = null;
      applyCatalog(c);
      toast(msg);
    } catch (e) { toast(e.message, "err"); }
  }
  box.addEventListener("input", exDirty);
  $("#btn-ex-save").addEventListener("click", () => saveExcludes({ rules: box.value.split("\n") }, "Đã lưu. Danh sách tệp đang được cập nhật."));
  $("#btn-ex-default").addEventListener("click", () => saveExcludes({ rules: null }, "Đã dùng lại danh sách mặc định."));
  let changedTimer = null;
  let cost = 0;
  let again = false;
  function catalogChanged() {
    again = true;
    if (changedTimer) return;
    // Theo dõi cả ổ đĩa thì tin đến liên tục: kho càng lớn (tìm càng lâu) càng làm mới thưa hơn.
    changedTimer = setTimeout(async () => {
      again = false;
      if (st.shown) { const t = performance.now(); await run(true); cost = performance.now() - t; } else st.stale = true;
      changedTimer = null;
      if (again) catalogChanged(); // có tin mới trong lúc đang nạp
    }, Math.max(400, Math.min(4000, cost * 8)));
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
    if (r) choose(Number(r.dataset.i), e.shiftKey ? "range" : e.ctrlKey ? "add" : "");
  });
  $("#frows").addEventListener("contextmenu", async (e) => {
    const r = e.target.closest("[data-i]");
    if (!r) return;
    e.preventDefault();
    const f = rowItem(r);
    if (!f || stale) return;
    // Menu chỉ được nói về đúng dòng vừa bấm, hoặc về nhóm đang chọn có chứa dòng đó.
    if (st.picked.has(f.path)) openMenu(e.clientX, e.clientY, [...st.picked.values()]);
    else if (await choose(Number(r.dataset.i)) && st.sel && st.sel.path === f.path) openMenu(e.clientX, e.clientY, [f]);
  });
  $("#frows").addEventListener("dragstart", (e) => {
    const r = e.target.closest && e.target.closest("[data-i]");
    const f = r && !stale && rowItem(r);
    if (f) dragOut(e, st.picked.has(f.path) ? [...st.picked.values()] : [f]); else e.preventDefault();
  });
  /** Mục của dòng đang hiện trên bảng; null nếu bảng đã được vẽ lại bằng dữ liệu khác. */
  function rowItem(r) {
    const f = (st.pages.get(Math.floor(r.dataset.i / PAGE)) || [])[r.dataset.i % PAGE];
    return f && f.path === r.title ? f : null;
  }
  $("#frows").addEventListener("dblclick", (e) => {
    const r = e.target.closest("[data-i]");
    const f = r && !stale && !e.ctrlKey && !e.shiftKey && rowItem(r);
    if (f) openFile(f);
  });
  $("#fside").addEventListener("click", (e) => {
    const a = e.target.dataset.do;
    if (a === "open") openFile(st.sel);
    else if (a === "folder") openFolder(st.sel);
    else if (a === "menu") { const b = e.target.getBoundingClientRect(); openMenu(b.left, b.bottom + 4, [st.sel]); }
    else if (a === "close") { st.sel = null; st.selIndex = -1; st.picked.clear(); draw(); renderSide(); renderStatus(); }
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
  $("#fscope").addEventListener("click", (e) => { const a = e.target.dataset.act; if (a === "back") goBack(); else if (a === "unscope") { st.scope = ""; st.trail = []; renderChips(); run(); } });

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
    else if (b.dataset.act === "mixed") {
      st.mixed = !st.mixed;
      localStorage.setItem("yaif.files.mixed", st.mixed ? "1" : "0");
      renderChips();
      run();
    } else if (b.dataset.act === "ext") {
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
    if (!st.shown || document.querySelector(".modal-backdrop:not(.hidden)")) return;
    const t = e.target;
    if (menu) { if (e.key === "Escape") { closeMenu(); e.preventDefault(); return; } closeMenu(); }
    const inBox = t.id === "fq";
    const other = /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) && !inBox;
    if (e.ctrlKey && !e.altKey && !e.metaKey && !e.shiftKey && !other) {
      const k = e.key.toLowerCase();
      const marked = inBox ? t.selectionStart !== t.selectionEnd : String(getSelection());
      if ((k === "c" || k === "x") && !marked && chosen().length) { e.preventDefault(); act(k === "c" ? "copy" : "cut"); }
      else if (k === "a" && !inBox && st.total) {
        e.preventDefault();
        if (st.total > MAX_PICK) toast(`Có ${num(st.total)} mục, chỉ chọn được tối đa ${num(MAX_PICK)}.`, "err");
        else { st.anchor = 0; choose(st.total - 1, "range"); }
      }
      return;
    }
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (!other && e.key === "F2" && chosen().length) { e.preventDefault(); act("rename"); return; }
    if (!other && !inBox && e.key === "Delete" && chosen().length) { e.preventDefault(); act("delete"); return; }
    if (/^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(t.tagName) && t.id !== "fq") return;
    const step = Math.max(1, Math.floor($("#flist").clientHeight / ROW) - 1);
    const move = { ArrowDown: 1, ArrowUp: -1, PageDown: step, PageUp: -step }[e.key];
    if (move) {
      e.preventDefault();
      if (st.total) choose(Math.max(0, Math.min(Math.min(st.total, MAX_ROWS) - 1, st.selIndex < 0 ? 0 : st.selIndex + move)), e.shiftKey ? "range" : "");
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

  let imageHit = null;
  window.YAIF.files = {
    applyCatalog, catalogChanged, renderRootStatus,
    /** Cột chi tiết ảnh: tệp cùng thư mục với ảnh đang chọn. */
    nearImage(hit) {
      imageHit = hit;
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
