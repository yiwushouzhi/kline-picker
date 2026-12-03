/* 手机版交互：筛选、结果、日K揭示、收藏夹。 */
(function () {
  const $ = (id) => document.getElementById(id);

  const DEFAULT_DSL = {
    name: "阳包阴",
    rules: [
      { offset: -1, expr: "close < open" },
      { offset: 0, expr: "close > open and close >= ref(open,-1) and open <= ref(close,-1)" },
    ],
  };

  const S = {
    meta: null,
    job: null,
    since: 0,
    matches: [],
    scan: null,
    polling: null,
    pattern: null,
    dateMode: "today",
    manageRes: false,
    selRes: new Set(),
    fav: { folders: [], items: [] },
    folder: "",
    manageFav: false,
    selFav: new Set(),
    current: null,
    chart: null,
    chartSeq: 0,
    lastFolder: "",
    modalResolve: null,
    toastTimer: null,
  };

  class AuthError extends Error {}

  async function api(path, opts, options) {
    const allow401 = options && options.allow401;
    const res = await fetch(path, Object.assign({}, opts, {
      headers: { "Content-Type": "application/json" },
    }));
    if (res.status === 401 && !allow401) {
      const wasOpen = !$("appView").classList.contains("hidden");
      showLogin(wasOpen ? "登录已过期，请重新输入密码" : "");
      throw new AuthError("unauthorized");
    }
    let body = {};
    try { body = await res.json(); } catch (e) { /* 忽略 */ }
    if (!res.ok) throw new Error(body.error || ("请求失败 " + res.status));
    return body;
  }

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(S.toastTimer);
    S.toastTimer = setTimeout(() => el.classList.add("hidden"), 2200);
  }

  function showLogin(msg) {
    $("appView").classList.add("hidden");
    $("loginView").classList.remove("hidden");
    $("chartSheet").classList.add("hidden");
    $("loginMsg").textContent = msg || "";
  }

  function showApp() {
    $("loginView").classList.add("hidden");
    $("appView").classList.remove("hidden");
  }

  // ---------------- 登录 ----------------
  async function doLogin() {
    const pwd = $("pwdInput").value;
    if (!pwd) return;
    $("loginBtn").disabled = true;
    $("loginMsg").textContent = "";
    try {
      await api("/api/login", {
        method: "POST",
        body: JSON.stringify({ password: pwd }),
      }, { allow401: true });
      $("pwdInput").value = "";
      await loadMeta();
      showApp();
    } catch (e) {
      if (!(e instanceof AuthError)) $("loginMsg").textContent = e.message;
    } finally {
      $("loginBtn").disabled = false;
    }
  }

  // ---------------- 元数据 ----------------
  async function loadMeta() {
    const meta = await api("/api/meta");
    S.meta = meta;
    fillPresets(meta.presets || {});
    S.fav.folders = meta.folders || [];
    $("dateStart").value = meta.today;
    $("dateEnd").value = meta.today;
    setDateMode(S.dateMode);
    renderFolderChips();
  }

  function fillPresets(presets) {
    const sel = $("presetSel");
    const cur = sel.value;
    sel.innerHTML = '<option value="">（不使用）</option>';
    Object.keys(presets).sort().forEach((name) => {
      const op = document.createElement("option");
      op.value = name;
      op.textContent = name;
      sel.appendChild(op);
    });
    if (cur && presets[cur]) sel.value = cur;
  }

  function setDateMode(mode) {
    S.dateMode = mode;
    document.querySelectorAll("#dateMode button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === mode);
    });
    const st = $("dateStart"), en = $("dateEnd"), to = $("dateTo");
    const today = (S.meta && S.meta.today) || "";
    if (mode === "today") {
      st.value = today;
      st.disabled = true;
      en.classList.add("hidden");
      to.classList.add("hidden");
    } else if (mode === "single") {
      st.disabled = false;
      en.classList.add("hidden");
      to.classList.add("hidden");
    } else {
      st.disabled = false;
      en.classList.remove("hidden");
      to.classList.remove("hidden");
      if (!en.value) en.value = today;
    }
  }

  // ---------------- 筛选 ----------------
  function readPattern() {
    let spec;
    try {
      spec = JSON.parse($("dslText").value);
    } catch (e) {
      toast("条件 JSON 格式错误");
      return null;
    }
    if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
      toast("条件必须是 JSON 对象");
      return null;
    }
    const name = $("condName").value.trim();
    if (name) spec.name = name;
    if (!spec.name) spec.name = "自定义条件";
    return spec;
  }

  function readPool() {
    if ($("poolSel").value === "custom") {
      const codes = $("codesInput").value
        .replace(/，/g, ",")
        .split(",")
        .map((s) => s.trim())
        .filter((s) => /^\d{6}$/.test(s));
      return { mode: "custom", codes };
    }
    const excl = {};
    ["st", "star", "chinext", "bse", "sh", "sz"].forEach((k) => {
      excl[k] = $("excl_" + k).checked;
    });
    return { mode: "all", exclude: excl };
  }

  async function startScreen() {
    if (S.polling) {
      stopScreen();
      return;
    }
    const spec = readPattern();
    if (!spec) return;
    const pool = readPool();
    if (pool.mode === "custom" && !pool.codes.length) {
      toast("请输入有效的6位股票代码");
      return;
    }
    let start, end;
    if (S.dateMode === "today") {
      start = end = S.meta.today;
    } else if (S.dateMode === "single") {
      start = end = $("dateStart").value;
    } else {
      start = $("dateStart").value;
      end = $("dateEnd").value;
    }
    if (!start || !end) { toast("请选择日期"); return; }
    if (end < start) { toast("结束日期不能早于开始日期"); return; }

    S.pattern = spec;
    S.matches = [];
    S.since = 0;
    S.selRes.clear();
    renderResults();
    $("btnScan").textContent = "停止";
    $("btnScan").disabled = false;
    $("scanBar").classList.remove("hidden");
    $("scanBarIn").style.width = "0%";
    $("scanStatus").textContent = "正在提交…";
    try {
      const r = await api("/api/screen", {
        method: "POST",
        body: JSON.stringify({ pattern: spec, start, end, pool, force: $("forceRefresh").checked }),
      });
      S.job = r.job;
      S.polling = setInterval(pollScreen, 800);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
      resetScanButton();
    }
  }

  function stopScreen() {
    if (!S.job) return;
    $("btnScan").disabled = true;
    $("scanStatus").textContent = "正在停止…";
    api("/api/screen/stop", {
      method: "POST",
      body: JSON.stringify({ job: S.job }),
    }).catch(() => {});
  }

  function resetScanButton() {
    $("btnScan").textContent = "开始筛选";
    $("btnScan").disabled = false;
    if (S.polling) { clearInterval(S.polling); S.polling = null; }
    S.job = null;
  }

  async function pollScreen() {
    if (!S.job || !S.polling) return;
    try {
      const r = await api("/api/screen?job=" + encodeURIComponent(S.job) + "&since=" + S.since);
      if (r.matches && r.matches.length) {
        S.matches.push(...r.matches);
        S.since += r.matches.length;
        renderResults();
      }
      S.scan = r;
      const pct = r.total ? Math.min(100, Math.round(r.done / r.total * 100)) : 0;
      $("scanBarIn").style.width = pct + "%";
      let txt = r.status || "";
      if (r.total) txt += `　${r.done}/${r.total}`;
      $("scanStatus").textContent = txt;
      if (!r.running) {
        clearInterval(S.polling);
        S.polling = null;
        $("btnScan").textContent = "开始筛选";
        $("btnScan").disabled = false;
        if (r.error) toast(r.error);
        else toast(`筛选完成，共 ${S.matches.length} 条命中`);
        $("scanBar").classList.add("hidden");
      }
    } catch (e) {
      resetScanButton();
      $("scanBar").classList.add("hidden");
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 结果列表 ----------------
  function renderResults() {
    const box = $("results");
    box.innerHTML = "";
    box.classList.toggle("manage", S.manageRes);
    $("resCount").textContent = S.matches.length;
    $("resActions").classList.toggle("hidden", !S.manageRes);
    $("btnManageRes").textContent = S.manageRes ? "完成" : "管理";
    if (!S.matches.length) {
      const d = document.createElement("div");
      d.className = "empty";
      d.textContent = S.polling ? "正在筛选…" : "设置条件后开始筛选";
      box.appendChild(d);
      return;
    }
    const frag = document.createDocumentFragment();
    S.matches.forEach((m, i) => {
      const row = document.createElement("div");
      row.className = "row";
      row.dataset.i = i;

      const pick = document.createElement("input");
      pick.type = "checkbox";
      pick.className = "pick";
      pick.checked = S.selRes.has(i);
      row.appendChild(pick);

      const main = document.createElement("div");
      main.className = "row-main";
      const b = document.createElement("b");
      b.textContent = m.name || m.code;
      const code = document.createElement("span");
      code.className = "code";
      code.textContent = m.code;
      main.appendChild(b);
      main.appendChild(code);
      row.appendChild(main);

      const date = document.createElement("span");
      date.className = "date";
      date.textContent = m.date;
      row.appendChild(date);

      const arrow = document.createElement("span");
      arrow.className = "arrow";
      arrow.textContent = "›";
      row.appendChild(arrow);

      row.addEventListener("click", () => {
        if (S.manageRes) {
          if (S.selRes.has(i)) S.selRes.delete(i); else S.selRes.add(i);
          pick.checked = S.selRes.has(i);
        } else {
          openChart({
            code: m.code, name: m.name, date: m.date,
            pattern_name: S.pattern ? S.pattern.name : "",
            pattern: S.pattern,
          });
        }
      });
      frag.appendChild(row);
    });
    box.appendChild(frag);
  }

  function toggleResManage() {
    S.manageRes = !S.manageRes;
    if (!S.manageRes) S.selRes.clear();
    renderResults();
  }

  async function favoriteSelected() {
    const idxs = [...S.selRes].sort((a, b) => a - b);
    if (!idxs.length) { toast("请先选择个股"); return; }
    const folder = await askFolder("收藏所选个股");
    if (!folder) return;
    const pname = S.pattern ? S.pattern.name : "自定义条件";
    let ok = 0, dup = 0;
    for (const i of idxs) {
      const m = S.matches[i];
      if (!m) continue;
      try {
        const r = await api("/api/favorites/add", {
          method: "POST",
          body: JSON.stringify({
            code: m.code, name: m.name, date: m.date,
            pattern_name: pname, pattern: S.pattern, folder,
          }),
        });
        if (r.duplicate) dup += 1; else ok += 1;
      } catch (e) {
        if (e instanceof AuthError) return;
      }
    }
    toast(`已收藏 ${ok} 条${dup ? `，${dup} 条已存在` : ""}`);
    await loadFavorites();
  }

  function removeSelectedResults() {
    const idxs = [...S.selRes].sort((a, b) => b - a);
    if (!idxs.length) { toast("请先选择个股"); return; }
    idxs.forEach((i) => S.matches.splice(i, 1));
    S.selRes.clear();
    renderResults();
    toast("已从结果中移除");
  }

  // ---------------- 收藏夹 ----------------
  async function loadFavorites() {
    const r = await api("/api/favorites");
    S.fav = { folders: r.folders || [], items: r.items || [] };
    if (S.meta) S.meta.folders = S.fav.folders;
    if (S.folder && !S.fav.folders.includes(S.folder)) S.folder = "";
    renderFolderChips();
    renderFavList();
  }

  function renderFolderChips() {
    const box = $("folderChips");
    box.innerHTML = "";
    const mk = (name, label) => {
      const b = document.createElement("button");
      b.className = "chip" + (S.folder === name ? " on" : "");
      b.textContent = label;
      b.addEventListener("click", () => {
        S.folder = name;
        S.selFav.clear();
        renderFolderChips();
        renderFavList();
      });
      box.appendChild(b);
    };
    const total = S.fav.items.length;
    mk("", `全部 ${total}`);
    S.fav.folders.forEach((f) => {
      const n = S.fav.items.filter((it) => it.folder === f).length;
      mk(f, `${f} ${n}`);
    });
  }

  function visibleFavItems() {
    const list = S.fav.items
      .map((it, i) => ({ it, i }))
      .filter(({ it }) => !S.folder || it.folder === S.folder);
    return list;
  }

  function renderFavList() {
    const box = $("favList");
    box.innerHTML = "";
    box.classList.toggle("manage", S.manageFav);
    $("favActions").classList.toggle("hidden", !S.manageFav);
    $("btnManageFav").textContent = S.manageFav ? "完成" : "管理";
    const list = visibleFavItems();
    if (!list.length) {
      const d = document.createElement("div");
      d.className = "empty";
      d.textContent = "还没有收藏";
      box.appendChild(d);
      return;
    }
    const frag = document.createDocumentFragment();
    list.forEach(({ it, i }) => {
      const row = document.createElement("div");
      row.className = "row";

      const pick = document.createElement("input");
      pick.type = "checkbox";
      pick.className = "pick";
      pick.checked = S.selFav.has(i);
      row.appendChild(pick);

      const main = document.createElement("div");
      main.className = "row-main";
      const b = document.createElement("b");
      b.textContent = it.name || it.code;
      const code = document.createElement("span");
      code.className = "code";
      code.textContent = it.code;
      main.appendChild(b);
      main.appendChild(code);

      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = it.pattern_name || "";
      if (it.pattern_name) main.appendChild(tag);

      row.appendChild(main);

      const date = document.createElement("span");
      date.className = "date";
      date.textContent = it.date;
      row.appendChild(date);

      row.addEventListener("click", () => {
        if (S.manageFav) {
          if (S.selFav.has(i)) S.selFav.delete(i); else S.selFav.add(i);
          pick.checked = S.selFav.has(i);
        } else {
          openChart({
            code: it.code, name: it.name, date: it.date,
            pattern_name: it.pattern_name, pattern: it.pattern || null,
          });
        }
      });
      frag.appendChild(row);
    });
    box.appendChild(frag);
  }

  function toggleFavManage() {
    S.manageFav = !S.manageFav;
    if (!S.manageFav) S.selFav.clear();
    renderFavList();
  }

  async function deleteSelectedFavorites() {
    const idxs = [...S.selFav];
    if (!idxs.length) { toast("请先选择收藏"); return; }
    if (!confirm(`删除选中的 ${idxs.length} 条收藏？`)) return;
    const keys = idxs.map((i) => {
      const it = S.fav.items[i];
      return {
        code: it.code, date: it.date,
        pattern_name: it.pattern_name || "", folder: it.folder || "",
      };
    });
    try {
      const r = await api("/api/favorites/delete", {
        method: "POST",
        body: JSON.stringify({ keys }),
      });
      S.selFav.clear();
      await loadFavorites();
      toast(`已删除 ${r.removed} 条`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 收藏夹选择弹层 ----------------
  function askFolder(title) {
    return new Promise((resolve) => {
      S.modalResolve = resolve;
      $("modalTitle").textContent = title;
      const sel = $("modalSelect");
      sel.innerHTML = "";
      const folders = (S.fav.folders && S.fav.folders.length)
        ? S.fav.folders
        : ((S.meta && S.meta.folders) || ["默认收藏夹"]);
      folders.forEach((f) => {
        const op = document.createElement("option");
        op.value = f;
        op.textContent = f;
        sel.appendChild(op);
      });
      sel.value = S.lastFolder && folders.includes(S.lastFolder)
        ? S.lastFolder : folders[0];
      $("modalNew").value = "";
      $("modal").classList.remove("hidden");
    });
  }

  function closeModal(value) {
    $("modal").classList.add("hidden");
    const fn = S.modalResolve;
    S.modalResolve = null;
    if (fn) fn(value);
  }

  async function confirmModal() {
    const name = $("modalNew").value.trim() || $("modalSelect").value;
    if (!name) { closeModal(null); return; }
    if ($("modalNew").value.trim()) {
      try {
        const r = await api("/api/favorites/folder", {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        S.fav.folders = r.folders || S.fav.folders;
        if (S.meta) S.meta.folders = S.fav.folders;
        renderFolderChips();
      } catch (e) {
        if (!(e instanceof AuthError)) toast(e.message);
        return;
      }
    }
    S.lastFolder = name;
    closeModal(name);
  }

  // ---------------- K线 ----------------
  function openChart(item) {
    S.current = item;
    $("chartName").textContent = item.name || item.code;
    $("chartCode").textContent = `${item.code} · ${item.date}`;
    $("chartSheet").classList.remove("hidden");
    $("ohlcBar").textContent = "正在加载K线…";
    $("revealInfo").textContent = "";
    const seq = ++S.chartSeq;
    if (!S.chart) S.chart = new KChart($("kline"), { onBar: updateOhlc });
    requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
    api("/api/kline?code=" + encodeURIComponent(item.code) +
        "&name=" + encodeURIComponent(item.name || "") +
        "&date=" + encodeURIComponent(item.date))
      .then((d) => {
        if (seq !== S.chartSeq) return;
        d.reveal_after = (S.meta && S.meta.reveal_after) || 5;
        S.chart.setData(d);
        updateRevealInfo();
      })
      .catch((e) => {
        if (seq !== S.chartSeq) return;
        if (!(e instanceof AuthError)) $("ohlcBar").textContent = "加载失败：" + e.message;
      });
  }

  function closeChart() {
    S.chartSeq += 1;
    $("chartSheet").classList.add("hidden");
    S.current = null;
  }

  function updateOhlc(d, idx) {
    const bar = $("ohlcBar");
    if (!d || idx == null || idx < 0 || idx >= d.dates.length) {
      bar.textContent = "单指拖动平移，双指缩放；点K线看明细";
      return;
    }
    const o = d.open[idx], h = d.high[idx], l = d.low[idx], c = d.close[idx];
    const pct = d.pct && d.pct[idx] != null ? d.pct[idx] : null;
    const cls = pct == null ? "" : (pct >= 0 ? "u" : "d");
    const sign = pct == null ? "" : (pct >= 0 ? "+" : "");
    const vol = d.volume[idx];
    bar.innerHTML =
      `<b>${d.dates[idx]}</b>　开 ${fmt(o)}　高 ${fmt(h)}　低 ${fmt(l)}　` +
      `收 <span class="${cls}">${fmt(c)}</span>` +
      (pct == null ? "" : `　<span class="${cls}">${sign}${pct.toFixed(2)}%</span>`) +
      `　量 ${KChartUtil.fmtVol(vol)}`;
  }

  function fmt(v) {
    if (v == null || isNaN(v)) return "—";
    return v.toFixed(2);
  }

  function updateRevealInfo() {
    if (!S.chart) return;
    const st = S.chart.state();
    if (!st) return;
    $("revealInfo").textContent =
      `命中日 ${st.matchDate} · 已揭示到 ${st.date} · ` +
      `命中后第 ${st.revealEnd - st.matchIdx} 根（共 ${st.last - st.matchIdx} 根）`;
    const prev = document.querySelector('.chart-actions [data-act="prev"]');
    const next = document.querySelector('.chart-actions [data-act="next"]');
    if (prev) prev.disabled = st.revealEnd <= st.matchIdx;
    if (next) next.disabled = st.revealEnd >= st.last;
  }

  async function favoriteCurrent() {
    const item = S.current;
    if (!item) return;
    const folder = await askFolder("收藏到");
    if (!folder) return;
    const pname = item.pattern_name
      || (S.pattern && S.pattern.name) || "自定义条件";
    try {
      const r = await api("/api/favorites/add", {
        method: "POST",
        body: JSON.stringify({
          code: item.code, name: item.name, date: item.date,
          pattern_name: pname, pattern: item.pattern || S.pattern || null,
          folder,
        }),
      });
      toast(r.duplicate ? "该条已在收藏夹中" : `已收藏到「${r.folder}」`);
      await loadFavorites();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 条件保存 ----------------
  async function saveCondition() {
    const spec = readPattern();
    if (!spec) return;
    const folder = (S.fav.folders && S.fav.folders[0]) || "默认收藏夹";
    try {
      const r = await api("/api/patterns/save", {
        method: "POST",
        body: JSON.stringify({
          name: spec.name, pattern: spec, fav_folder: folder,
          description: spec.description || "", interpret: spec.interpret || "",
        }),
      });
      fillPresets(r.presets || {});
      $("presetSel").value = spec.name;
      toast(`条件已保存：${spec.name}`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 视图切换 ----------------
  function switchTab(which) {
    const isScreen = which === "screen";
    $("viewScreen").classList.toggle("hidden", !isScreen);
    $("viewFav").classList.toggle("hidden", isScreen);
    $("tabScreen").classList.toggle("on", isScreen);
    $("tabFav").classList.toggle("on", !isScreen);
    if (!isScreen) loadFavorites().catch(() => {});
  }

  // ---------------- 绑定 ----------------
  function bind() {
    $("loginBtn").addEventListener("click", doLogin);
    $("pwdInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doLogin();
    });
    $("btnLogout").addEventListener("click", async () => {
      try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (e) { /* 忽略 */ }
      location.reload();
    });

    document.querySelectorAll("#dateMode button").forEach((b) => {
      b.addEventListener("click", () => setDateMode(b.dataset.mode));
    });
    $("poolSel").addEventListener("change", () => {
      const custom = $("poolSel").value === "custom";
      $("exclBox").classList.toggle("hidden", custom);
      $("codesInput").classList.toggle("hidden", !custom);
    });
    $("presetSel").addEventListener("change", () => {
      const name = $("presetSel").value;
      if (!name || !S.meta) return;
      const spec = (S.meta.presets || {})[name];
      if (!spec) return;
      $("condName").value = spec.name || name;
      $("dslText").value = JSON.stringify(spec, null, 2);
    });
    $("btnCondFold").addEventListener("click", () => {
      const body = $("condBody");
      const hidden = body.classList.toggle("hidden");
      $("btnCondFold").textContent = hidden ? "展开" : "收起";
    });
    $("btnSaveCond").addEventListener("click", saveCondition);
    $("btnScan").addEventListener("click", startScreen);

    $("btnManageRes").addEventListener("click", toggleResManage);
    $("resAll").addEventListener("change", () => {
      S.selRes.clear();
      if ($("resAll").checked) S.matches.forEach((_m, i) => S.selRes.add(i));
      renderResults();
    });
    $("btnFavSel").addEventListener("click", favoriteSelected);
    $("btnDelSel").addEventListener("click", removeSelectedResults);

    $("btnManageFav").addEventListener("click", toggleFavManage);
    $("favAll").addEventListener("change", () => {
      S.selFav.clear();
      if ($("favAll").checked) {
        visibleFavItems().forEach(({ i }) => S.selFav.add(i));
      }
      renderFavList();
    });
    $("btnFavDel").addEventListener("click", deleteSelectedFavorites);

    $("tabScreen").addEventListener("click", () => switchTab("screen"));
    $("tabFav").addEventListener("click", () => switchTab("fav"));

    $("chartBack").addEventListener("click", closeChart);
    $("chartFav").addEventListener("click", favoriteCurrent);
    document.querySelectorAll(".chart-actions button").forEach((b) => {
      b.addEventListener("click", () => {
        if (!S.chart) return;
        if (b.dataset.act === "prev") S.chart.prevDay();
        else if (b.dataset.act === "next") S.chart.nextDay();
        else S.chart.reset();
        updateRevealInfo();
      });
    });
    document.addEventListener("keydown", (e) => {
      if ($("chartSheet").classList.contains("hidden") || !S.chart) return;
      if (e.key === "ArrowLeft") { S.chart.prevDay(); updateRevealInfo(); }
      if (e.key === "ArrowRight") { S.chart.nextDay(); updateRevealInfo(); }
      if (e.key === "Escape") closeChart();
    });

    $("modalCancel").addEventListener("click", () => closeModal(null));
    $("modalOk").addEventListener("click", confirmModal);
    $("modal").addEventListener("click", (e) => {
      if (e.target === $("modal")) closeModal(null);
    });
    $("modalNew").addEventListener("keydown", (e) => {
      if (e.key === "Enter") confirmModal();
    });
  }

  async function init() {
    bind();
    $("dslText").value = JSON.stringify(DEFAULT_DSL, null, 2);
    $("condName").value = DEFAULT_DSL.name;
    try {
      await loadMeta();
      showApp();
    } catch (e) {
      if (!(e instanceof AuthError)) showLogin("无法连接服务端");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
