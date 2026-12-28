/* Icon loại tệp: lấy của Windows trên máy này; đuôi Windows không biết thì dùng tờ giấy màu tự vẽ. Nạp trước files.js.
 * Mỗi đuôi là một luật CSS, nên HTML của bảng không đổi khi icon về và không phải vẽ lại. */
(() => {
  const { api } = window.YAIF;
  const FOLDER = "*folder"; // khớp với shellicons.FOLDER

  // ---------------- Icon tự vẽ ----------------
  // Không dùng logo của hãng nào: chỉ có màu, tên đuôi và hình minh hoạ chung.
  const L = 'fill="none" stroke="#fff" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"';
  const GLYPH = {
    cube: `<path ${L} d="m12 8.3 5.2 2.9v5.8L12 19.9 6.8 17v-5.8zM6.8 11.2l5.2 2.9 5.2-2.9M12 14.1v5.8"/>`,
    mesh: `<path ${L} d="M12 8.5 18 19.5H6zM9 14h6l-3 5.5z"/>`,
    ball: `<g ${L}><circle cx="12" cy="14.2" r="5.3"/><path d="M9.3 13a3 3 0 0 1 2-1.8"/></g>`,
    lamp: `<path ${L} d="M12 8v2.3M6.8 16a5.2 5.2 0 0 1 10.4 0zM9.2 18.5l-.7 1.5M14.8 18.5l.7 1.5"/>`,
    image: `<g ${L}><rect x="6" y="9.5" width="12" height="9.8" rx="1.3"/><path d="m6.5 17.5 3.3-3.2 2.4 2.4 1.9-1.9 3.4 3.2"/></g>`,
    drill: `<path ${L} d="M8.8 8h6.4v3.4H8.8zM10.2 11.4v5.3l1.8 3.2 1.8-3.2v-5.3M10.2 14.9l3.6-1.5"/>`,
    zip: `<g ${L}><path d="M12 7.5v.8M12 10.3v.8M12 13.1v.8"/><rect x="10" y="16" width="4" height="4" rx="1"/></g>`,
    play: '<path fill="#fff" d="M9 9.7v8.8a.7.7 0 0 0 1.1.6l6.8-4.4a.7.7 0 0 0 0-1.2l-6.8-4.4a.7.7 0 0 0-1.1.6z"/>',
    note: `<g ${L}><path d="M10.2 17.8V9.7l5.8-1.2v7.8"/><circle cx="8.5" cy="17.9" r="1.7"/><circle cx="14.3" cy="16.4" r="1.7"/></g>`,
    code: `<path ${L} d="m9.5 10.5-3.5 3.5 3.5 3.5M14.5 10.5l3.5 3.5-3.5 3.5"/>`,
    text: `<path ${L} d="M7 10.5h10M7 14.2h10M7 17.9h5.5"/>`,
  };
  /** Mỗi dòng: các đuôi, màu, rồi chữ hoặc hình (bỏ trống = ghi tên đuôi). */
  const TABLE = [
    ["pdf", "#b84a44"],
    ["doc docx docm dot dotx odt", "#3d6ba8", "DOC"], ["rtf", "#3d6ba8"], ["xls xlsx xlsm xlsb ods", "#2f8257", "XLS"], ["csv", "#2f8257"],
    ["ppt pptx pptm pps ppsx odp", "#bb5f3c", "PPT"], ["vsd vsdx", "#56699f", "VSD"],
    ["dwg dxf dwt dws dwf dwfx dgn", "#b04f60"], ["rvt rfa rte rft", "#4a78b8"], ["nwd nwc nwf", "#4a8a63"], ["ifc ifczip", "#5a7da2", "IFC"],
    ["pln", "#5668a6"], ["layout", "#ad5b55", "LAY"],
    ["max 3ds", "#2c8587"], ["skp skb", "#2d79a6"], ["3dm", "#6b7079"], ["blend", "#bd7238", "BLD"], ["c4d", "#5560a8"], ["ma mb", "#3a8790"],
    ["vrscene vrmat sbsar", "#8570a3", "@ball"], ["ies", "#a08336", "@lamp"],
    ["step stp stpz igs iges x_t x_b sat jt par psm", "#587592", "@cube"], ["fbx obj dae gltf glb usd usdz lxo", "#77689a", "@cube"], ["stl 3mf", "#77689a", "@mesh"],
    ["sldprt sldasm slddrw", "#a84b47", "SLD"], ["ipt iam idw ipn", "#a58135"], ["f3d f3z", "#b87433"], ["catpart catproduct catdrawing", "#3f6f9f", "CAT"], ["prt asm drw", "#5b8549"],
    ["psd psb", "#3a72a4"], ["ai eps", "#ad7a31"], ["indd", "#a34c6d", "IND"], ["cdr", "#558d55"], ["svg", "#ad7a31"], ["afdesign afphoto", "#587a9b", "AF"],
    ["mp3 wav m4a", "#3a8178", "@note"], ["txt md markdown rst log tex srt", "#66707c", "@text"],
  ];
  const BY_GROUP = {
    image: ["#7a649d", "@image"], cnc: ["#66707c", "@drill"], archive: ["#92713a", "@zip"], media: ["#3a8178", "@play"], code: ["#546c88", "@code"],
    "3d": ["#77689a", "@cube"], cad: ["#5a7da2"], office: ["#3d6ba8"],
  };
  const BY_EXT = new Map();
  TABLE.forEach(([exts, ...look]) => exts.split(" ").forEach((e) => BY_EXT.set(e, look)));

  const pen = document.createElement("canvas").getContext("2d");
  /** Cỡ chữ để tên đuôi (DWG, NWD...) nằm gọn trong tờ giấy rộng 19. */
  function fit(label) {
    pen.font = '700 100px "Segoe UI", Arial, sans-serif';
    return Math.min(8.8, 1650 / pen.measureText(label).width).toFixed(2);
  }
  const xml = (s) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
  function drawn(key, group) {
    let body;
    if (key === FOLDER) body = '<path fill="#b08d45" d="M2 6a2 2 0 0 1 2-2h5l2.2 2.4H20a2 2 0 0 1 2 2V10H2z"/><path fill="#cfab62" d="M2 9h20v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z"/>';
    else {
      const [color, look] = BY_EXT.get(key) || BY_GROUP[group] || ["#757c87"];
      const label = look && look[0] !== "@" ? look : Array.from(key).slice(0, Array.from(key).length > 4 ? 3 : 4).join("").toUpperCase();
      const mark = look && look[0] === "@" ? GLYPH[look.slice(1)]
        : `<text x="12" y="17.3" text-anchor="middle" font-family="Segoe UI, Arial, sans-serif" font-weight="700" font-size="${fit(label)}" fill="#fff">${xml(label)}</text>`;
      body = `<path fill="${color}" d="M4.5 1h10L21.5 8v13a2 2 0 0 1-2 2h-15a2 2 0 0 1-2-2V3a2 2 0 0 1 2-2z"/><path fill="#fff" fill-opacity=".4" d="M14.5 1l7 7h-5.5a1.5 1.5 0 0 1-1.5-1.5z"/>${mark}`;
    }
    return `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">${body}</svg>`)}`;
  }

  // ---------------- Hỏi Windows ----------------
  const sheet = document.head.appendChild(document.createElement("style")).sheet;
  const seen = new Set();
  const queue = new Map();
  let timer = null;

  function rule(key, url) {
    sheet.insertRule(`.fico[data-e="${CSS.escape(key)}"] { background-image: url("${url}"); }`, sheet.cssRules.length);
  }
  async function flush() {
    timer = null;
    const batch = [...queue].slice(0, 200);
    batch.forEach(([k]) => queue.delete(k));
    let got = {};
    try {
      got = (await api("/api/files/icons", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ keys: batch.map(([k]) => k) }) })).icons;
    } catch { /* không hỏi được Windows: dùng icon tự vẽ */ }
    batch.forEach(([k, group]) => rule(k, got[k] || drawn(k, group)));
    if (queue.size && !timer) timer = setTimeout(flush, 0);
  }

  /** HTML một icon; hình được nạp sau, mỗi đuôi chỉ hỏi một lần. */
  window.YAIF.icon = (item) => {
    const key = item.group === "folder" ? FOLDER : item.ext || "";
    if (!seen.has(key)) {
      seen.add(key);
      if (key) {
        queue.set(key, item.group);
        if (!timer) timer = setTimeout(flush, 0);
      } else rule(key, drawn(key, item.group));
    }
    return `<span class="fico" data-e="${xml(key)}" aria-hidden="true"></span>`;
  };
})();
