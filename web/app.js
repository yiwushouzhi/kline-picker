/* 手机版交互：筛选、AI、结果、日K/分钟/分时、收藏夹、统计、设置。 */
(function () {
  const $ = (id) => document.getElementById(id);

  const DEFAULT_DSL = {
    name: "阳包阴",
    rules: [
      { offset: -1, expr: "close < open" },
      { offset: 0, expr: "close > open and close >= ref(open,-1) and open <= ref(close,-1)" },
    ],
  };

  const THEME_BG = { dark: "#0f1115", light: "#ffffff", eye: "#f4f9f0" };
  const ACCENTS = ["#e5484d", "#e8890c", "#3b82f6", "#0ea5a5", "#22a55e", "#8b5cf6"];
  const GRADES = ["A", "B", "C", "D", "E", "F"];
  const AI_PRESETS = {
    "DeepSeek": ["https://api.deepseek.com/chat/completions", "deepseek-chat"],
    "OpenAI": ["https://api.openai.com/v1/chat/completions", "gpt-4o-mini"],
    "通义千问（兼容模式）": ["https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen-plus"],
    "智谱 GLM": ["https://open.bigmodel.cn/api/paas/v4/chat/completions", "glm-4-flash"],
    "月之暗面 Kimi": ["https://api.moonshot.cn/v1/chat/completions", "moonshot-v1-8k"],
    "自定义": ["", ""],
  };

  const S = {
    meta: null,
    app: null,
    job: null,
    lastJob: null,
    since: 0,
    matches: [],
    renderLimit: 120,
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
    chartMode: "day",
    overlay: null,
    boardsLoaded: false,
    lastFolder: "",
    modalResolve: null,
    rules: { content: "", loaded: false, editing: false, pendingStart: false },
    intra: null,          // 五分钟训练状态（首次进入时初始化）
    toastTimer: null,
    stats: { job: null, polling: null, sources: [], samples: [] },
    dateSeq: 0,
    dateTimer: null,
    criteria: { tags: {}, current: "" },
    favView: "free",
    favRenderLimit: 120,
    ratings: {},
    grades: {},
    folderGrades: {},
    ratingFilter: "",
    plans: {
      folder_labels: {}, stock_labels: {},
      folder_plan: null, stock_plan: null, progress: {}, editing: null,
    },
    landscape: false,
    klineCache: new Map(),
    train: {
      active: false,        // 当前图表是否处于训练模式
      session: null,        // 当前训练会话（含 stats/trades）
      chart: null,          // 当前训练图表数据（脱敏，含 close 数组）
      holding: false,
      rounds: [],
      ending: false,
      needLevels: false,
      busy: false,          // 「下一日」请求进行中，忽略连点
      levelEditing: false,
      levelMode: null,
      pendingTrade: null,
      order: null,          // 当前挂着的条件单 {action, type, price}
      orderEditing: false,
      orderAction: "buy",   // buy 空仓挂买入单 / sell 持仓挂卖出单
      orderType: "breakout",
      orderPrice: 0,
      metaEdit: false,      // 建仓记录表单是否打开
      metaMode: "",         // buy 直接买入 / order 挂条件单
      metaDraft: null,      // 上次填写内容，方便复用
      configLoaded: false,  // 已保存的训练配置是否已填回表单
      curve: null,          // 最近一次资金曲线数据
      curveSel: "",
      meta: {},
    },
  };
  const KLINE_CACHE_MAX = 30;
  const MAX_RENDER_ROWS = 600;   // 列表单次最多渲染行数，防止结果/收藏过多时重建 DOM 卡顿

  class AuthError extends Error {}

  async function api(path, opts, options) {
    const allow401 = options && options.allow401;
    const timeoutMs = (options && options.timeoutMs) || 60000;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    let res;
    try {
      res = await fetch(path, Object.assign({}, opts, {
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
      }));
    } catch (e) {
      throw new Error(e && e.name === "AbortError"
        ? "服务器响应超时，请重试" : "网络连接中断，请重试");
    } finally {
      clearTimeout(timer);
    }
    if (res.status === 401 && !allow401) {
      const wasOpen = !$("appView").classList.contains("hidden");
      showLogin(wasOpen ? "登录已过期，请重新输入密码" : "");
      throw new AuthError("unauthorized");
    }
    let body = {};
    try { body = await res.json(); } catch (e) { /* 忽略 */ }
    if (!res.ok) {
      const err = new Error(body.error || ("请求失败 " + res.status));
      err.status = res.status;
      err.data = body;
      throw err;
    }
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
    $("rulesView").classList.add("hidden");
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
      // 登录后不再强制弹规则，改为点「开始训练」时再显示
      showApp();
    } catch (e) {
      if (!(e instanceof AuthError)) $("loginMsg").textContent = e.message;
    } finally {
      $("loginBtn").disabled = false;
    }
  }

  // ---------------- 元数据 / 外观 ----------------
  const DEFAULT_APP = {
    theme: "dark", accent: "#e5484d", density: "normal", font_size: 15,
    chart_bg: "", up: "#e2575f", down: "#2fa88a",
    ma_periods: [5, 10, 20, 30, 120, 250],
    ma_colors: ["#e6c07b", "#6cb6ff", "#c58fd6", "#59b8c4",
      "#e08a5f", "#8fbf6f"], ma_width: 1.2,
  };

  function normalizeApp(a) {
    return Object.assign({}, DEFAULT_APP, a || {});
  }

  async function loadMeta() {
    const meta = await api("/api/meta");
    S.meta = meta;
    S.app = normalizeApp(meta.appearance);
    S.criteria = meta.criteria || { tags: {}, current: "" };
    S.ratings = meta.ratings || {};
    S.grades = meta.grades || {};
    S.folderGrades = meta.folder_grades || {};
    applyAppearance();
    fillPresets(meta.presets || {});
    S.fav.folders = meta.folders || [];
    fillCondFolders();
    fillAiForm(meta.ai || {});
    fillCriteria();
    fillIndices(meta.indices || []);
    $("dateStart").value = meta.today;
    $("dateEnd").value = meta.today;
    setDateMode(S.dateMode);
    renderFolderChips();
    fillGradePatterns();
    updateDateNote();
  }

  function hexToRgba(hex, alpha) {
    const m = /^#?([0-9a-f]{6})$/i.exec(hex || "");
    if (!m) return "rgba(229,72,77," + alpha + ")";
    const n = parseInt(m[1], 16);
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," +
      (n & 255) + "," + alpha + ")";
  }

  function applyAppearance() {
    const a = S.app;
    if (!a) return;
    document.body.className = "theme-" + a.theme + " density-" + a.density;
    const root = document.documentElement.style;
    root.setProperty("--accent", a.accent);
    root.setProperty("--accent-dim", hexToRgba(a.accent, 0.16));
    root.setProperty("--up", a.up);
    root.setProperty("--down", a.down);
    root.setProperty("--match", a.up);
    root.setProperty("--font-size", (Number(a.font_size) || 15) + "px");
    if (S.chart) S.chart.setOptions(chartOptions());
  }

  function bgIsLight(hex) {
    const m = /^#?([0-9a-f]{6})$/i.exec(hex || "");
    if (!m) return false;
    const n = parseInt(m[1], 16);
    return (0.299 * ((n >> 16) & 255) + 0.587 * ((n >> 8) & 255) +
      0.114 * (n & 255)) > 127;
  }

  function chartOptions() {
    const a = S.app || normalizeApp({});
    const bg = S.landscape ? "#ffffff"
      : (a.chart_bg || THEME_BG[a.theme] || "");
    return {
      light: bgIsLight(bg),
      chartBg: bg,
      up: a.up, down: a.down,
      maPeriods: a.ma_periods, maColors: a.ma_colors,
      maWidth: Number(a.ma_width) || 1.2,
      onBar: updateOhlc,
    };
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

  function fillCondFolders() {
    const sel = $("condFolder");
    const folders = (S.fav.folders && S.fav.folders.length)
      ? S.fav.folders : ((S.meta && S.meta.folders) || ["默认收藏夹"]);
    const cur = sel.value;
    sel.innerHTML = "";
    folders.forEach((f) => {
      const op = document.createElement("option");
      op.value = f;
      op.textContent = f;
      sel.appendChild(op);
    });
    if (cur && folders.includes(cur)) sel.value = cur;
  }

  function fillIndices(indices) {
    S.boardsLoaded = false;
    const sel = $("chartOverlay");
    sel.innerHTML = '<option value="">不叠加</option>';
    (indices || []).forEach((it) => {
      const op = document.createElement("option");
      op.value = "index|" + it.code + "|" + it.name + "|" + it.secid;
      op.textContent = "指数：" + it.name;
      sel.appendChild(op);
    });
    const op = document.createElement("option");
    op.value = "__boards__";
    op.textContent = "板块：加载列表…";
    sel.appendChild(op);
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
    updateDateNote();
  }

  function updateDateNote() {
    clearTimeout(S.dateTimer);
    S.dateTimer = setTimeout(doDateNote, 350);
  }

  async function doDateNote() {
    const box = $("dateNote");
    if (!S.meta) { box.textContent = ""; return; }
    let list;
    if (S.dateMode === "today") {
      list = [S.meta.today];
    } else {
      list = [ $("dateStart").value ];
      if (S.dateMode === "range") list.push($("dateEnd").value);
    }
    const dates = [...new Set(list.filter(Boolean))];
    if (!dates.length) { box.textContent = ""; return; }
    const seq = ++S.dateSeq;
    const parts = [];
    for (const d of dates) {
      try {
        const r = await api("/api/trade?date=" + encodeURIComponent(d));
        if (seq !== S.dateSeq) return;
        if (r.open === false) parts.push(d + " " + (r.reason || "休市"));
      } catch (e) {
        if (e instanceof AuthError) return;
      }
    }
    if (seq !== S.dateSeq) return;
    box.textContent = parts.length ? (parts.join("　") + "，筛选结果可能为空") : "";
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

  async function startScreen(noFix) {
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
    S.renderLimit = 120;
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
      S.lastJob = r.job;
      S.polling = setInterval(pollScreen, 800);
    } catch (e) {
      if (!(e instanceof AuthError)) {
        if (e.data && e.data.job) {
          S.job = e.data.job;
          S.lastJob = e.data.job;
          S.polling = setInterval(pollScreen, 800);
          $("btnScan").textContent = "停止";
          $("btnScan").disabled = false;
          $("scanBar").classList.remove("hidden");
          toast("已接入正在进行的筛选");
          return;
        }
        const canFix = !noFix && S.meta && S.meta.ai && S.meta.ai.key &&
          /条件|JSON|expr|rule|语法/i.test(e.message);
        if (canFix && confirm("条件有误：" + e.message + "\n\n是否让 AI 自动纠错？")) {
          const ok = await aiFix(spec, e.message);
          if (ok) {
            resetScanButton();
            updateDateNote();
            return;
          }
        }
        toast(e.message);
      }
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
        // 图表打开时结果列表被遮罩盖住，只更新计数；否则每 800ms 重建大量 DOM 会让界面卡顿
        if ($("chartSheet").classList.contains("hidden")) renderResults();
        else $("resCount").textContent = S.matches.length;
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
    const total = S.matches.length;
    const limit = Math.min(total, S.renderLimit || 120, MAX_RENDER_ROWS);
    if (!S.matches.length) {
      const d = document.createElement("div");
      d.className = "empty";
      d.textContent = S.polling ? "正在筛选…" : "设置条件后开始筛选";
      box.appendChild(d);
      return;
    }
    const frag = document.createDocumentFragment();
    for (let i = 0; i < limit; i++) {
      const m = S.matches[i];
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
          openChartEntry({
            item: {
              code: m.code, name: m.name, date: m.date,
              pattern_name: S.pattern ? S.pattern.name : "",
              pattern: S.pattern,
            },
            source: "results",
            folder: linkedFolder(S.pattern) || "",
            originalIndex: i,
            pos: i,
          });
        }
      });
      frag.appendChild(row);
    }
    box.appendChild(frag);
    if (total > limit) {
      const more = document.createElement("button");
      more.className = "more-row";
      more.textContent = `显示更多（已显示 ${limit} / ${total} 条）`;
      more.addEventListener("click", () => {
        S.renderLimit = Math.min(total, limit + 200, MAX_RENDER_ROWS);
        renderResults();
      });
      box.appendChild(more);
    }
  }

  function toggleResManage() {
    S.manageRes = !S.manageRes;
    if (!S.manageRes) S.selRes.clear();
    renderResults();
  }

  function linkedFolder(spec) {
    const f = spec && spec.fav_folder;
    const folders = (S.fav.folders && S.fav.folders.length)
      ? S.fav.folders : ((S.meta && S.meta.folders) || []);
    return f && folders.includes(f) ? f : "";
  }

  async function favoriteAllResults() {
    if (S.polling) { toast("筛选还没结束，请等结果出来再加收藏"); return; }
    const job = S.job || S.lastJob || "";
    if (!job && !S.matches.length) { toast("还没有筛选结果"); return; }
    let folder = linkedFolder(S.pattern);
    if (!folder) folder = await askFolder("全部加入收藏夹");
    if (!folder) return;
    const pname = S.pattern ? S.pattern.name : "自定义条件";
    try {
      const r = await api("/api/favorites/add_bulk", {
        method: "POST",
        body: JSON.stringify({
          folder, pattern_name: pname, pattern: S.pattern, job,
          items: S.matches.map((m) => ({
            code: m.code, name: m.name, date: m.date,
          })),
        }),
      });
      toast(`已处理 ${r.total ?? S.matches.length} 条结果 →「${r.folder}」：` +
        `新增 ${r.added} 条` + (r.duplicate ? `，重复 ${r.duplicate} 条` : ""));
      await loadFavorites();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function favoriteSelected() {
    const idxs = [...S.selRes].sort((a, b) => a - b);
    if (!idxs.length) { toast("请先选择个股"); return; }
    let folder = linkedFolder(S.pattern);
    if (!folder) folder = await askFolder("收藏所选个股");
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

  // ---------------- 条件管理 ----------------
  async function saveCondition() {
    const spec = readPattern();
    if (!spec) return;
    const folder = $("condFolder").value || "默认收藏夹";
    try {
      const r = await api("/api/patterns/save", {
        method: "POST",
        body: JSON.stringify({
          name: spec.name, pattern: spec, fav_folder: folder,
          description: $("edDesc").value.trim(),
          interpret: $("edInterpret").value.trim(),
        }),
      });
      if (S.meta) S.meta.presets = r.presets || {};
      fillPresets(r.presets || {});
      $("presetSel").value = spec.name;
      toast(`条件已保存：${spec.name}`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function deleteCondition() {
    const name = $("presetSel").value;
    if (!name) { toast("请先选择已存条件"); return; }
    if (!confirm(`删除已存条件「${name}」？`)) return;
    try {
      const r = await api("/api/patterns/delete", {
        method: "POST", body: JSON.stringify({ name }),
      });
      if (S.meta) S.meta.presets = r.presets || {};
      fillPresets(r.presets || {});
      toast(`已删除条件：${name}`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function onPresetSelected() {
    const name = $("presetSel").value;
    if (!name || !S.meta) return;
    const spec = (S.meta.presets || {})[name];
    if (!spec) return;
    $("condName").value = spec.name || name;
    $("dslText").value = JSON.stringify(spec, null, 2);
    $("edDesc").value = spec.description || "";
    $("edInterpret").value = spec.interpret || "";
    $("btnGenerate").disabled = !$("edDesc").value.trim() && !$("edInterpret").value.trim();
    if (spec.fav_folder && [...$("condFolder").options].some((o) => o.value === spec.fav_folder)) {
      $("condFolder").value = spec.fav_folder;
    }
  }

  // ---------------- AI ----------------
  async function onInterpret() {
    const desc = $("edDesc").value.trim();
    if (!desc) { toast("请先输入形态描述"); return; }
    if (!S.meta || !S.meta.ai || !S.meta.ai.key) {
      toast("请先在设置里填写 AI API Key");
      switchTab("settings");
      return;
    }
    $("btnInterpret").disabled = true;
    $("btnInterpret").textContent = "梳理中…";
    try {
      const r = await api("/api/ai/interpret", {
        method: "POST",
        body: JSON.stringify({
          description: desc,
          folder: $("condFolder").value || "默认收藏夹",
        }),
      });
      $("edInterpret").value = r.text || "";
      $("btnGenerate").disabled = !$("edInterpret").value.trim();
      toast("条件已梳理，可修改后生成公式");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    } finally {
      $("btnInterpret").disabled = false;
      $("btnInterpret").textContent = "① 条件梳理（AI）";
    }
  }

  function currentCriteria() {
    const tags = S.criteria.tags || {};
    const cur = S.criteria.current;
    if (cur && tags[cur] != null) return tags[cur];
    const first = Object.keys(tags)[0];
    return first ? tags[first] : "";
  }

  async function onGenerate() {
    const desc = $("edDesc").value.trim();
    const confirmed = $("edInterpret").value.trim();
    if (!desc && !confirmed) { toast("请先输入形态描述或梳理条件"); return; }
    if (!S.meta || !S.meta.ai || !S.meta.ai.key) {
      toast("请先在设置里填写 AI API Key");
      switchTab("settings");
      return;
    }
    $("btnGenerate").disabled = true;
    $("btnGenerate").textContent = "生成中…";
    try {
      const r = await api("/api/ai/generate", {
        method: "POST",
        body: JSON.stringify({
          description: desc, confirmed, criteria: currentCriteria(),
          folder: $("condFolder").value || "默认收藏夹",
        }),
      });
      if (r.pattern) {
        if (!r.pattern.name && $("condName").value.trim()) r.pattern.name = $("condName").value.trim();
        $("dslText").value = JSON.stringify(r.pattern, null, 2);
        if (r.pattern.name) $("condName").value = r.pattern.name;
        toast(r.warning || (r.auto_fixed ? "已生成并自动纠错，可保存" : "公式已生成，可保存"));
      }
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    } finally {
      $("btnGenerate").disabled = false;
      $("btnGenerate").textContent = "② 生成公式";
    }
  }

  async function aiFix(spec, error) {
    if (!S.meta || !S.meta.ai || !S.meta.ai.key) return false;
    try {
      const r = await api("/api/ai/fix", {
        method: "POST",
        body: JSON.stringify({
          description: $("edDesc").value.trim(),
          bad: JSON.stringify(spec, null, 2),
          error,
          criteria: currentCriteria(),
          folder: $("condFolder").value || "默认收藏夹",
        }),
      });
      if (r.pattern) {
        $("dslText").value = JSON.stringify(r.pattern, null, 2);
        if (r.pattern.name) $("condName").value = r.pattern.name;
        toast("AI 纠错完成，请重新点「开始筛选」");
        return true;
      }
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
    return false;
  }

  // ---------------- 收藏夹 ----------------
  async function loadFavorites() {
    const r = await api("/api/favorites");
    S.fav = { folders: r.folders || [], items: r.items || [] };
    if (r.ratings) S.ratings = r.ratings;
    if (r.folder_grades) S.folderGrades = r.folder_grades;
    S.favRenderLimit = 120;
    if (S.meta) S.meta.folders = S.fav.folders;
    if (S.folder && !S.fav.folders.includes(S.folder)) S.folder = "";
    fillCondFolders();
    renderFolderChips();
    fillGradePatterns();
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
        S.favRenderLimit = 120;
        renderFolderChips();
        if (name) {
          loadPlansProgress(name).then(() => renderFavList())
            .catch(() => renderFavList());
        } else {
          renderFavList();
        }
      });
      box.appendChild(b);
    };
    const total = S.fav.items.length;
    mk("", `全部 ${total}`);
    S.fav.folders.forEach((f) => {
      const n = S.fav.items.filter((it) => it.folder === f).length;
      mk(f, `${f} ${n}`);
    });
    renderRatingChips();
    renderFolderGrade();
  }

  function renderRatingChips() {
    const box = $("ratingChips");
    if (!box) return;
    box.innerHTML = "";
    const mk = (grade, label) => {
      const b = document.createElement("button");
      b.className = "chip" + (S.ratingFilter === grade ? " on" : "");
      b.textContent = label;
      b.addEventListener("click", () => {
        S.ratingFilter = grade;
        S.favRenderLimit = 120;
        renderRatingChips();
        renderFavList();
      });
      box.appendChild(b);
    };
    mk("", "全部评级");
    GRADES.forEach((g) => mk(g, g));
  }

  function visibleFavItems() {
    return S.fav.items
      .map((it, i) => ({ it, i }))
      .filter(({ it }) => (!S.folder || it.folder === S.folder) &&
        (!S.ratingFilter || (S.ratings[it.uid] || "") === S.ratingFilter));
  }

  function renderFavList() {
    const box = $("favList");
    box.innerHTML = "";
    box.classList.toggle("manage", S.manageFav);
    $("favActions").classList.toggle("hidden", !S.manageFav);
    $("btnManageFav").textContent = S.manageFav ? "完成" : "批量";
    updateSeqStatus();
    const list = visibleFavItems();
    if (!list.length) {
      const d = document.createElement("div");
      d.className = "empty";
      d.textContent = "还没有收藏";
      box.appendChild(d);
      return;
    }
    const total = list.length;
    const limit = Math.min(total, S.favRenderLimit || 120, MAX_RENDER_ROWS);
    const frag = document.createDocumentFragment();
    for (let pos = 0; pos < limit; pos++) {
      const { it, i } = list[pos];
      const row = document.createElement("div");
      row.className = "row";

      if (S.favView === "seq" && S.current && S.current.source === "fav" &&
          S.current.listIndex === i && S.current.code === it.code) {
        const dot = document.createElement("span");
        dot.className = "seq-dot";
        row.appendChild(dot);
      }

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
      if (it.uid) {
        const uid = document.createElement("span");
        uid.className = "uid";
        uid.textContent = it.uid;
        main.appendChild(uid);
      }

      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = it.pattern_name || "";
      if (it.pattern_name) main.appendChild(tag);
      const grade = S.ratings[it.uid];
      if (grade) {
        const g = document.createElement("span");
        g.className = "grade";
        g.textContent = grade;
        main.appendChild(g);
      }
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
          openChartEntry({
            item: {
              code: it.code, name: it.name, date: it.date,
              pattern_name: it.pattern_name, pattern: it.pattern || null,
              uid: it.uid || "",
            },
            source: "fav",
            folder: it.folder || S.folder || "",
            originalIndex: i,
            pos,
          });
        }
      });
      frag.appendChild(row);
    }
    box.appendChild(frag);
    if (total > limit) {
      const more = document.createElement("button");
      more.className = "more-row";
      more.textContent = `显示更多（已显示 ${limit} / ${total} 条）`;
      more.addEventListener("click", () => {
        S.favRenderLimit = Math.min(total, limit + 200, MAX_RENDER_ROWS);
        renderFavList();
      });
      box.appendChild(more);
    }
  }

  function toggleFavManage() {
    S.manageFav = !S.manageFav;
    if (!S.manageFav) S.selFav.clear();
    renderFavList();
  }

  function invertResSelection() {
    S.matches.forEach((_, i) => {
      if (S.selRes.has(i)) S.selRes.delete(i); else S.selRes.add(i);
    });
    renderResults();
  }

  function invertFavSelection() {
    visibleFavItems().forEach(({ i }) => {
      if (S.selFav.has(i)) S.selFav.delete(i); else S.selFav.add(i);
    });
    renderFavList();
  }

  async function copySelectedFavorites() {
    const idxs = [...S.selFav];
    if (!idxs.length) { toast("请先选择收藏"); return; }
    const folder = await askFolder("复制到收藏夹");
    if (!folder) return;
    let ok = 0, dup = 0;
    for (const i of idxs) {
      const it = S.fav.items[i];
      if (!it) continue;
      try {
        const r = await api("/api/favorites/add", {
          method: "POST",
          body: JSON.stringify({
            code: it.code, name: it.name, date: it.date,
            pattern_name: it.pattern_name || "", pattern: it.pattern || null,
            folder,
          }),
        });
        if (r.duplicate) dup += 1; else ok += 1;
      } catch (e) {
        if (e instanceof AuthError) return;
      }
    }
    toast(`已复制 ${ok} 条${dup ? `，${dup} 条已存在` : ""}`);
    await loadFavorites();
  }

  function setFavView(mode) {
    S.favView = mode === "seq" ? "seq" : "free";
    document.querySelectorAll("#favViewMode button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === S.favView);
    });
    renderFavList();
    if (S.favView === "seq") openSeqProgress();
  }

  function updateSeqStatus() {
    const el = $("seqStatus");
    if (!el) return;
    if (S.favView !== "seq" || !S.folder) {
      el.textContent = S.favView === "seq" ? "请选择一个收藏夹后开始顺序查看" : "";
      return;
    }
    const list = visibleFavItems();
    const p = S.plans.progress[S.folder] || {};
    let pos = list.findIndex(({ it }) => it.code === p.code && it.date === p.date);
    if (pos < 0) pos = Math.min(list.length - 1, Math.max(0, parseInt(p.index, 10) || 0));
    if (!list.length) { el.textContent = "当前收藏夹为空"; return; }
    const cur = list[pos];
    el.textContent = `顺序查看：第 ${pos + 1}/${list.length} 只 · ${cur.it.name || cur.it.code} ${cur.it.code}`;
  }

  function openSeqProgress() {
    if (!S.folder) { toast("请先选择收藏夹"); setFavView("free"); return; }
    loadPlansProgress(S.folder).then(() => {
      const list = visibleFavItems();
      if (!list.length) { renderFavList(); return; }
      const p = S.plans.progress[S.folder] || {};
      let pos = list.findIndex(({ it }) => it.code === p.code && it.date === p.date);
      if (pos < 0) pos = Math.min(list.length - 1, Math.max(0, parseInt(p.index, 10) || 0));
      const { it, i } = list[pos];
      openChartEntry({
        item: {
          code: it.code, name: it.name, date: it.date,
          pattern_name: it.pattern_name, pattern: it.pattern || null,
        },
        source: "fav", folder: it.folder || S.folder || "", originalIndex: i, pos,
      });
    }).catch((e) => { if (!(e instanceof AuthError)) toast(e.message); });
  }

  async function loadPlansProgress(folder) {
    if (!folder) return;
    const r = await api("/api/plans?folder=" + encodeURIComponent(folder));
    S.plans.folder_labels = r.folder_labels || {};
    S.plans.stock_labels = r.stock_labels || {};
    S.plans.folder_plan = r.folder_plan || {};
    S.plans.stock_plan = r.stock_plan || null;
    S.plans.progress = S.plans.progress || {};
    S.plans.progress[folder] = r.progress || {};
  }

  async function newFolder() {
    const name = (prompt("新建收藏夹名称") || "").trim();
    if (!name) return;
    try {
      await api("/api/favorites/folder", {
        method: "POST", body: JSON.stringify({ name }),
      });
      S.folder = name;
      await loadFavorites();
      toast(`已新建收藏夹「${name}」`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function renameFolder() {
    if (!S.folder) { toast("请先选择一个收藏夹"); return; }
    const name = (prompt("新名称", S.folder) || "").trim();
    if (!name || name === S.folder) return;
    try {
      await api("/api/favorites/folder/rename", {
        method: "POST", body: JSON.stringify({ old: S.folder, new: name }),
      });
      S.folder = name;
      await loadFavorites();
      toast(`已重命名为「${name}」`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function deleteFolder() {
    if (!S.folder) { toast("请先选择一个收藏夹"); return; }
    const n = S.fav.items.filter((it) => it.folder === S.folder).length;
    if (!confirm(`删除收藏夹「${S.folder}」及其中 ${n} 条收藏？`)) return;
    try {
      const r = await api("/api/favorites/folder/delete", {
        method: "POST", body: JSON.stringify({ name: S.folder }),
      });
      S.folder = "";
      await loadFavorites();
      toast(`已删除收藏夹，移除 ${r.removed} 条`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function moveSelectedFavorites() {
    const idxs = [...S.selFav];
    if (!idxs.length) { toast("请先选择收藏"); return; }
    const folder = await askFolder("移动到收藏夹");
    if (!folder) return;
    const keys = idxs.map((i) => {
      const it = S.fav.items[i];
      return {
        code: it.code, date: it.date,
        pattern_name: it.pattern_name || "", folder: it.folder || "",
      };
    });
    try {
      const r = await api("/api/favorites/move", {
        method: "POST", body: JSON.stringify({ keys, folder }),
      });
      S.selFav.clear();
      await loadFavorites();
      toast(`已移动 ${r.moved} 条到「${folder}」`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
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
        fillCondFolders();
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
  function currentSourceEntries() {
    if (S.current && S.current.source === "fav") {
      return visibleFavItems().map(({ it, i }, pos) => ({
        item: Object.assign({}, it, {
          source: "fav", folder: it.folder || S.folder || "",
          listIndex: i,
        }),
        originalIndex: i, pos,
      }));
    }
    return S.matches.map((m, pos) => ({
      item: Object.assign({}, m, {
        source: "results", folder: linkedFolder(S.pattern) || "",
        listIndex: pos,
      }),
      originalIndex: pos, pos,
    }));
  }

  function currentPos(list) {
    const it = S.current;
    if (!it) return -1;
    // 优先用打开时记录的位置，避免同代码同日期重复时定位到别处
    if (it.seqPos != null && it.seqPos >= 0 && it.seqPos < list.length) {
      const cand = list[it.seqPos];
      if (cand && cand.item.code === it.code && cand.item.date === it.date) {
        return it.seqPos;
      }
    }
    let pos = list.findIndex((x) => x.item.code === it.code && x.item.date === it.date);
    if (pos < 0) pos = list.findIndex((x) => x.originalIndex === it.listIndex);
    return pos;
  }

  function openChartEntry(entry) {
    const item = Object.assign({}, entry.item || {}, {
      source: entry.source || (entry.item && entry.item.source) || "results",
      folder: entry.folder || (entry.item && entry.item.folder) || "",
      listIndex: entry.originalIndex != null ? entry.originalIndex : entry.listIndex,
      seqPos: entry.pos,
    });
    openChart(item);
    if (item.source === "fav" && S.favView === "seq" && item.folder) {
      saveViewProgress(item.folder, item.listIndex, item).catch(() => {});
    }
    // 列表在图表打开时被遮罩盖住，只为更新当前项高亮做一次轻量重渲染即可。
    // 注意：不要再为了“跟到当前项”扩大渲染上限，否则浏览越多每次重渲染的行数越多，
    // 会越来越卡。上一条/下一条走的是完整数据（currentSourceEntries），本来就跨页。
    renderFavList();
    setTimeout(() => prefetchUpcomingCharts(10), 250);
  }

  async function saveViewProgress(folder, index, item) {
    if (!folder) return;
    const r = await api("/api/plans/progress", {
      method: "POST",
      body: JSON.stringify({
        folder, index, code: item.code, date: item.date,
      }),
    });
    S.plans.progress = S.plans.progress || {};
    S.plans.progress[folder] = r.progress || {};
    updateSeqStatus();
  }

  function openNextFromList() {
    if (S.train.round) { openTrainRoundNav(1); return; }
    if (!S.current) return;
    const list = currentSourceEntries();
    const pos = currentPos(list);
    if (pos < 0) return;
    const next = list[pos + 1];
    if (!next) { toast("已经是最后一条"); return; }
    openChartEntry(next);
  }

  function openPrevFromList() {
    if (S.train.round) { openTrainRoundNav(-1); return; }
    if (!S.current) return;
    const list = currentSourceEntries();
    const pos = currentPos(list);
    if (pos <= 0) { toast("已经是第一条"); return; }
    openChartEntry(list[pos - 1]);
  }

  function dayCacheKey(item, masStr) {
    return "day|" + item.code + "|" + item.date + "|" + masStr;
  }

  function trimKlineCache() {
    while (S.klineCache.size > KLINE_CACHE_MAX) {
      const first = S.klineCache.keys().next().value;
      S.klineCache.delete(first);
    }
  }

  function prefetchUpcomingCharts(count) {
    if (!S.current || S.chartMode !== "day") return;
    if (S.overlay && S.overlay.secid) return;
    if ($("chartSheet").classList.contains("hidden")) return;
    const list = currentSourceEntries();
    const pos = currentPos(list);
    if (pos < 0) return;
    const masStr = (S.app.ma_periods || []).join(",");
    const targets = list.slice(pos + 1, pos + 1 + count).map((x) => x.item);
    let idx = 0;
    const worker = async () => {
      while (idx < targets.length) {
        const it = targets[idx++];
        const key = dayCacheKey(it, masStr);
        if (S.klineCache.has(key)) continue;
        if ($("chartSheet").classList.contains("hidden")) return;
        try {
          const res = await fetch("/api/kline?code=" + encodeURIComponent(it.code) +
            "&name=" + encodeURIComponent(it.name || "") +
            "&date=" + encodeURIComponent(it.date) +
            "&mas=" + encodeURIComponent(masStr),
            { credentials: "same-origin" });
          if (!res.ok) continue;
          const d = await res.json();
          S.klineCache.set(key, d);
          trimKlineCache();
        } catch (e) { /* 预加载失败忽略 */ }
      }
    };
    worker();
    worker();
  }

  // 图表内的确认框：用自绘弹层代替原生 confirm，避免横屏全屏时被系统弹窗打断
  function ensureChartConfirm() {
    let box = $("chartConfirm");
    if (box) return box;
    // 兼容旧缓存页面：若 HTML 里没有确认框，动态补一个到 K 线层内部
    const sheet = $("chartSheet") || document.body;
    box = document.createElement("div");
    box.id = "chartConfirm";
    box.className = "chart-confirm hidden";
    box.innerHTML =
      '<div class="chart-confirm-card">' +
      '<p id="chartConfirmText"></p>' +
      '<div class="chart-confirm-actions">' +
      '<button id="chartConfirmCancel" type="button" class="link">取消</button>' +
      '<button id="chartConfirmOk" type="button" class="primary">确定</button>' +
      '</div></div>';
    sheet.appendChild(box);
    return box;
  }

  function chartConfirm(message, okText) {
    return new Promise((resolve) => {
      const box = ensureChartConfirm();
      $("chartConfirmText").textContent = message;
      $("chartConfirmOk").textContent = okText || "确定";
      box.classList.remove("hidden");
      const done = (val) => {
        box.classList.add("hidden");
        $("chartConfirmOk").removeEventListener("click", onOk);
        $("chartConfirmCancel").removeEventListener("click", onCancel);
        box.removeEventListener("click", onBackdrop);
        resolve(val);
      };
      const onOk = () => done(true);
      const onCancel = () => done(false);
      const onBackdrop = (e) => { if (e.target === box) done(false); };
      $("chartConfirmOk").addEventListener("click", onOk);
      $("chartConfirmCancel").addEventListener("click", onCancel);
      box.addEventListener("click", onBackdrop);
    });
  }

  async function deleteCurrentFromSource() {
    const item = S.current;
    if (!item) return;
    const list = currentSourceEntries();
    const pos = currentPos(list);
    const next = list[pos + 1] || list[pos - 1] || null;
    if (item.source === "fav") {
      if (!(await chartConfirm("从当前收藏夹删除这只个股？", "删除"))) return;
      api("/api/favorites/delete", {
        method: "POST",
        body: JSON.stringify({ keys: [{
          code: item.code, date: item.date,
          pattern_name: item.pattern_name || "", folder: item.folder || "",
        }] }),
      }).then(() => loadFavorites()).catch((e) => {
        if (!(e instanceof AuthError)) toast(e.message);
      });
    } else {
      if (!(await chartConfirm("从当前筛选结果列表移除这只个股？", "删除"))) return;
      const idx = item.listIndex;
      S.matches.splice(idx, 1);
      S.selRes = new Set([...S.selRes].filter((i) => i !== idx)
        .map((i) => i > idx ? i - 1 : i));
      renderResults();
    }
    if (next) openChartEntry(next); else closeChart();
  }

  function renderRatingBar() {
    const box = $("ratingBar");
    if (!box) return;
    const hint = $("ratingHint");
    const item = S.current;
    box.innerHTML = "";
    if (hint) {
      hint.textContent = "";
      hint.classList.add("hidden");
    }
    if (!item) return;
    if (!item.uid) {
      const label = document.createElement("span");
      label.className = "label";
      label.textContent = "收藏后可评级";
      box.appendChild(label);
      return;
    }
    const std = (item.folder && S.folderGrades[item.folder]) || "";
    let scheme = std ? (S.grades[std] || null) : null;
    if (!scheme && item.pattern_name) {
      scheme = S.grades[item.pattern_name] || null;
    }
    const cur = S.ratings[item.uid] || "";
    const label = document.createElement("span");
    label.className = "label";
    label.textContent = (scheme && scheme.name) || "评级";
    box.appendChild(label);
    GRADES.forEach((g) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "rate" + (cur === g ? " on" : "");
      b.textContent = g;
      b.addEventListener("click", () => setRating(item.uid, cur === g ? "" : g));
      box.appendChild(b);
    });
    if (hint && cur && scheme && scheme.reqs && scheme.reqs[cur]) {
      hint.textContent = `${cur}：${scheme.reqs[cur]}`;
      hint.classList.remove("hidden");
    }
  }

  async function setRating(uid, grade) {
    try {
      const r = await api("/api/ratings", {
        method: "POST",
        body: JSON.stringify({ uid, grade }),
      });
      if (r.ratings) S.ratings = r.ratings;
      renderRatingBar();
      renderFavList();
      toast(grade ? `已评级 ${grade}` : "已清除评级");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 双盲训练 ----------------
  function syncTrainPoolUI() {
    const custom = $("trainPoolSel").value === "custom";
    $("trainExclBox").classList.toggle("hidden", custom);
    $("trainCodes").classList.toggle("hidden", !custom);
  }

  function trainReadPool() {
    if ($("trainPoolSel").value === "custom") {
      const codes = ($("trainCodes").value || "")
        .replace(/，/g, ",").split(",").map((s) => s.trim())
        .filter((s) => /^\d{6}$/.test(s));
      return { mode: "custom", codes };
    }
    const excl = {};
    ["st", "star", "chinext", "bse"].forEach((k) => {
      excl[k] = $("trainExcl_" + k).checked;
    });
    return { mode: "all", exclude: excl };
  }

  // 当前表单 → 配置对象（保存与开始训练共用）
  function trainCollectConfig() {
    return {
      pool: trainReadPool(),
      date_start: $("trainDateStart").value.trim(),
      date_end: $("trainDateEnd").value.trim(),
      pre_bars: +$("trainPreBars").value || 60,
      forward_days: +$("trainFwd").value || 120,
      base: +$("trainBase").value || 100000,
    };
  }

  // 把已保存的配置填回表单（只填有值的项，其余保留默认）
  function trainApplyConfig(cfg) {
    if (!cfg || typeof cfg !== "object") return;
    const pool = cfg.pool || {};
    if (pool.mode === "custom" || pool.mode === "all") {
      $("trainPoolSel").value = pool.mode;
      if (pool.mode === "custom") {
        $("trainCodes").value = (pool.codes || []).join(",");
      } else if (pool.exclude) {
        ["st", "star", "chinext", "bse"].forEach((k) => {
          if (k in pool.exclude) $("trainExcl_" + k).checked = !!pool.exclude[k];
        });
      }
      syncTrainPoolUI();
    }
    if (cfg.date_start) $("trainDateStart").value = cfg.date_start;
    if (cfg.date_end) $("trainDateEnd").value = cfg.date_end;
    if (cfg.pre_bars) $("trainPreBars").value = cfg.pre_bars;
    if (cfg.forward_days) $("trainFwd").value = cfg.forward_days;
    if (cfg.base) $("trainBase").value = cfg.base;
  }

  async function saveTrainConfig(showToast) {
    try {
      await api("/api/train/config", {
        method: "POST",
        body: JSON.stringify({ config: trainCollectConfig() }),
      });
      if (showToast) toast("训练配置已保存，下次自动带出");
    } catch (e) {
      if (showToast && !(e instanceof AuthError)) toast(e.message || "保存失败");
    }
  }

  // 建仓记录候选：用户未设置时的默认打底值
  const META_FALLBACK = {
    type: ["突破", "回调", "均线支撑", "放量阳线", "缩量回踩", "箱体突破", "缺口回补"],
    trend: ["上升趋势", "下降趋势", "横盘整理", "加速上涨", "破位下跌", "底部盘整"],
    risk: ["大盘走弱", "高位放量", "利空未消化", "流动性差", "破位下行"],
    rr: ["2", "2.5", "3"],
    winrate: ["50", "60", "70"],
  };
  const META_LIMIT = 8;

  // 建仓五项是否必填：未设置时全部必填（与电脑端一致）
  const META_REQ_KEYS = ["type", "trend", "risk", "rr", "winrate"];
  function normalizeMetaReq(req) {
    const out = {};
    META_REQ_KEYS.forEach((k) => { out[k] = !(req && req[k] === false); });
    return out;
  }

  // 不必填的项直接隐藏，训练时不再出现
  function applyMetaReq(req) {
    const r = normalizeMetaReq(req);
    S.train.metaReq = r;
    ["type", "trend", "risk"].forEach((k) => {
      const id = "metaRow" + k.charAt(0).toUpperCase() + k.slice(1);
      const el = $(id);
      if (el) el.classList.toggle("hidden", !r[k]);
    });
    [["rr", "metaRRLabel"], ["rr", "metaRREdit"],
     ["winrate", "metaWRLabel"], ["winrate", "metaWREdit"],
     ["winrate", "metaWRUnit"]].forEach(([k, id]) => {
      const el = $(id);
      if (el) el.classList.toggle("hidden", !r[k]);
    });
  }

  function fillMetaOptions(historyOpts, userOpts) {
    const hist = historyOpts || {};
    const user = userOpts || {};
    // 信号K / 走势类型 / 风险：只能从用户设置的候选里选，不可手填
    const selTargets = { type: "metaType", trend: "metaTrend", risk: "metaRisk" };
    Object.keys(selTargets).forEach((k) => {
      const sel = $(selTargets[k]);
      if (!sel) return;
      const cur = sel.value;
      const items = (user[k] && user[k].length) ? user[k] : (META_FALLBACK[k] || []);
      sel.innerHTML = "";
      const ph = document.createElement("option");
      ph.value = "";
      ph.textContent = "请选择";
      sel.appendChild(ph);
      items.forEach((v) => {
        const s = String(v == null ? "" : v).trim();
        if (!s) return;
        const op = document.createElement("option");
        op.value = s;
        op.textContent = s;
        sel.appendChild(op);
      });
      sel.value = cur;  // 回填草稿；不存在则回到“请选择”
    });
    // 盈亏比 / 胜率：仍可手填，候选来自历史最常用（iOS 用右缘原生下拉）
    const pickTargets = { rr: "metaRRPick", winrate: "metaWRPick" };
    Object.keys(pickTargets).forEach((k) => {
      const box = $(pickTargets[k]);
      if (!box) return;
      const list = [];
      const push = (v) => {
        const s = String(v == null ? "" : v).trim();
        if (s && !list.includes(s) && list.length < META_LIMIT) list.push(s);
      };
      const h = hist[k] || [];
      // 有历史记录就只给历史里最常用的 8 条；一次都没有时才用常用值打底
      (h.length ? h : (META_FALLBACK[k] || [])).forEach(push);
      box.innerHTML = "";
      const ph = document.createElement("option");
      ph.value = "";
      ph.textContent = "选择历史…";
      box.appendChild(ph);
      list.forEach((v) => {
        const op = document.createElement("option");
        op.value = v;
        op.textContent = v;
        box.appendChild(op);
      });
      box.value = "";
    });
  }

  // 选中历史候选后回填到输入框，仍可继续手打新内容
  function bindMetaPickers() {
    document.querySelectorAll("select.meta-pick").forEach((sel) => {
      sel.addEventListener("change", () => {
        const inp = $(sel.dataset.for);
        if (sel.value && inp) inp.value = sel.value;
        sel.value = "";
      });
    });
  }

  // 建仓设置：五项是否必填 + 信号K / 走势类型 / 风险候选
  async function openMetaOpts() {
    try {
      const resp = await api("/api/train/meta_opts");
      const mo = resp.meta_opts || {};
      $("metaOptType").value = (mo.type || []).join("\n");
      $("metaOptTrend").value = (mo.trend || []).join("\n");
      $("metaOptRisk").value = (mo.risk || []).join("\n");
      const rq = normalizeMetaReq(resp.meta_req);
      $("metaReqType").checked = rq.type;
      $("metaReqTrend").checked = rq.trend;
      $("metaReqRisk").checked = rq.risk;
      $("metaReqRR").checked = rq.rr;
      $("metaReqWR").checked = rq.winrate;
      $("metaOptsModal").classList.remove("hidden");
    } catch (e) {
      toast("加载建仓设置失败");
    }
  }

  function parseMetaOptText(id) {
    const list = [];
    ($(id).value || "").split("\n").forEach((line) => {
      const s = line.trim();
      if (s && !list.includes(s)) list.push(s.slice(0, 24));
    });
    return list.slice(0, 40);
  }

  async function saveMetaOpts() {
    const body = {
      type: parseMetaOptText("metaOptType"),
      trend: parseMetaOptText("metaOptTrend"),
      risk: parseMetaOptText("metaOptRisk"),
      req: {
        type: $("metaReqType").checked,
        trend: $("metaReqTrend").checked,
        risk: $("metaReqRisk").checked,
        rr: $("metaReqRR").checked,
        winrate: $("metaReqWR").checked,
      },
    };
    try {
      const resp = await api("/api/train/meta_opts", {
        method: "POST", body: JSON.stringify(body),
      });
      S.train.metaOpts = resp.meta_opts || {};
      fillMetaOptions(S.train.historyOpts || {}, S.train.metaOpts);
      applyMetaReq(resp.meta_req || body.req);
      $("metaOptsModal").classList.add("hidden");
      toast("已保存建仓设置");
    } catch (e) {
      toast("保存建仓设置失败");
    }
  }

  function trainCloseOf(chart, date) {
    const i = chart.dates.indexOf(date);
    if (i < 0) return null;
    const c = chart.close[i];
    return c == null || isNaN(c) ? null : +c;
  }

  // 与后端 _train_stats 一致，未平仓按当前揭示日收盘价估值
  function trainComputeStats(chart, trades, base, currentIdx) {
    const close = chart.close || [];
    let cash = +base, shares = 0, openPos = null;
    const closed = [];
    const sorted = (trades || []).slice().sort((a, b) =>
      (a.date || "").localeCompare(b.date || "") || (a.ts || 0) - (b.ts || 0));
    for (const t of sorted) {
      let price = t.price;
      if (price == null || isNaN(price)) price = trainCloseOf(chart, t.date);
      if (!price || price <= 0) continue;
      if (t.action === "buy") {
        if (shares <= 0 && cash > 0) {
          shares = cash / price;
          openPos = { date: t.date, price, cost: cash, id: t.id };
          cash = 0;
        }
      } else if (t.action === "sell") {
        if (shares > 0) {
          const proceeds = shares * price;
          if (openPos) {
            const pnl = proceeds - openPos.cost;
            const ret = openPos.cost ? pnl / openPos.cost : 0;
            closed.push({ buy_id: openPos.id, buy_date: openPos.date,
              sell_date: t.date, buy_price: openPos.price, sell_price: price,
              pnl, ret, win: pnl > 0 });
          }
          cash = proceeds; shares = 0; openPos = null;
        }
      }
    }
    let lastClose = null;
    if (currentIdx != null && currentIdx >= 0 && currentIdx < close.length) lastClose = close[currentIdx];
    else if (close.length) lastClose = close[close.length - 1];
    const equity = shares > 0 && lastClose != null ? cash + shares * lastClose : cash;
    const profit = equity - base;
    const retTotal = base ? profit / base : 0;
    const wins = closed.filter((c) => c.win).length;
    return {
      base: +base, equity: Math.round(equity * 100) / 100,
      profit: Math.round(profit * 100) / 100,
      return: Math.round(retTotal * 1000) / 10,
      holding: shares > 0,
      open_position: openPos ? { id: openPos.id, date: openPos.date, price: openPos.price } : null,
      trades: sorted.length, closed: closed.length, wins,
      winrate: closed.length ? Math.round(wins / closed.length * 1000) / 10 : 0,
      rounds: closed,
    };
  }

  function trainFmtMoney(v) {
    const n = Math.abs(v);
    let s;
    if (n >= 1e8) s = (v / 1e8).toFixed(2) + "亿";
    else if (n >= 1e4) s = (v / 1e4).toFixed(2) + "万";
    else s = (v | 0).toString();
    return (v >= 0 ? "+" : "") + s;
  }
  function trainFmtPct(v) { return (v >= 0 ? "+" : "") + v.toFixed(2) + "%"; }

  function orderText(order) {
    if (!order) return "";
    const side = order.action === "sell" ? "卖出" : "买入";
    return `${side}条件单 ${order.type === "breakout" ? "突破" : "回调"} ` +
      `${(+order.price).toFixed(2)}`;
  }
  // 建仓记录（信号K/走势类型/风险/盈亏比/胜率）拼成一行
  function buyMetaText(m) {
    if (!m) return "";
    const parts = [];
    if (m.type) parts.push(m.type);
    if (m.trend) parts.push(m.trend);
    if (m.rr != null && m.rr !== "") parts.push("盈亏比 " + m.rr);
    if (m.winrate != null && m.winrate !== "") parts.push("胜率 " + m.winrate + "%");
    if (m.risk) parts.push("风险 " + m.risk);
    return parts.join(" · ");
  }
  // 历史回放 K 线视图：简洁展示信号K / 走势类型 / 风险 / 盈亏比 / 胜率
  function roundMetaLine(m) {
    if (!m) return "";
    const cell = (label, val) =>
      (val == null || val === "") ? "" : `<span class="rm">${label}</span>${val}`;
    const parts = [];
    if (m.type) parts.push(cell("信号K ", m.type));
    if (m.trend) parts.push(cell("走势 ", m.trend));
    if (m.risk) parts.push(cell("风险 ", m.risk));
    if (m.rr != null && m.rr !== "") parts.push(cell("盈亏比 ", m.rr));
    if (m.winrate != null && m.winrate !== "") parts.push(cell("胜率 ", m.winrate + "%"));
    return parts.join("　");
  }
  // 历史回放时在 K 线视图显示 / 隐藏五项摘要
  function renderRoundMeta() {
    const box = $("trainRoundMeta");
    if (!box) return;
    const row = S.train.round;
    const html = row && row.meta ? roundMetaLine(row.meta) : "";
    if (html) {
      box.innerHTML = html;
      box.classList.remove("hidden");
    } else {
      box.innerHTML = "";
      box.classList.add("hidden");
    }
  }
  // 资金总量不带正负号
  function trainFmtCapital(v) {
    const x = v || 0;
    const n = Math.abs(x);
    if (n >= 1e8) return (x / 1e8).toFixed(2) + "亿";
    if (n >= 1e4) return (x / 1e4).toFixed(2) + "万";
    return (Math.round(x * 100) / 100).toString();
  }

  function trainRecomputeLive() {
    if (!S.train.active || !S.train.session || !S.train.chart) return;
    const st = S.chart && S.chart.state();
    const idx = st && !st.intraday ? st.revealEnd : null;
    const s = trainComputeStats(S.train.chart, S.train.session.trades || [],
      S.train.session.base, idx);
    S.train.holding = s.holding;
    const buyBtn = $("trainBuy"), sellBtn = $("trainSell");
    if (buyBtn) buyBtn.disabled = s.holding || S.train.metaEdit;
    // T+1：买入当天（含条件单成交当日）不能卖出，禁用卖出按钮
    const curDate = idx != null && S.train.chart.dates
      ? S.train.chart.dates[idx] : null;
    const buyToday = !!(s.open_position && curDate
      && s.open_position.date === curDate);
    if (sellBtn) {
      sellBtn.disabled = !s.holding || buyToday;
      sellBtn.title = buyToday ? "买入当天不能卖出（T+1）" : "";
    }
    const hud = $("trainHud");
    hud.className = "train-hud " + (s.profit >= 0 ? "pos" : "neg");
    const pos = s.open_position;
    const buy = (S.train.session.trades || []).filter((t) => t.action === "buy").pop();
    const lv = buy && buy.take_profit
      ? `止盈${buy.take_profit} 止损${buy.stop_loss}`
      : (pos ? "未设止盈止损" : "");
    const editBtn = $("btnLevelEdit");
    if (editBtn) {
      editBtn.classList.toggle("hidden",
        !(s.holding && buy && buy.take_profit != null && !S.train.levelEditing));
    }
    S.train.order = (S.train.session && S.train.session.order) || null;
    const ordBtn = $("btnOrder");
    if (ordBtn) {
      // 空仓挂买入条件单，持仓（T+1 之后）挂卖出条件单
      ordBtn.classList.toggle("hidden", s.holding && buyToday);
      ordBtn.textContent = s.holding ? "卖出挂单" : "条件单";
      ordBtn.disabled = !!(S.train.levelEditing || S.train.orderEditing || S.train.metaEdit);
    }
    syncOrderLine();
    const bm = (buy && buy.meta) || null;
    hud.innerHTML =
      `<span class="thu-ret">${trainFmtPct(s.return)}</span>` +
      `<span class="thu-pnl">${trainFmtMoney(s.profit)}</span>` +
      `<span class="thu-eq">资金 ${trainFmtCapital(s.equity)}</span>` +
      `<span class="thu-st">已平${s.closed}笔·胜率${s.winrate.toFixed(1)}%</span>` +
      (pos ? `<span class="thu-pos">建仓 ${pos.date} @${pos.price} ${lv}</span>`
        : `<span class="thu-pos">${S.train.order ? orderText(S.train.order) : "空仓"}</span>`) +
      (pos && bm ? `<span class="thu-meta">${buyMetaText(bm)}</span>` : "");
    hud.classList.remove("hidden");
    $("trainStatsCard").classList.remove("hidden");
    const winRate = s.closed ? s.winrate.toFixed(1) + "%" : "—";
    $("trainStats").innerHTML =
      `<div class="ts-cell"><b>${trainFmtCapital(s.equity)}</b><span>当前资金</span></div>` +
      `<div class="ts-cell"><b>${trainFmtPct(s.return)}</b><span>收益率</span></div>` +
      `<div class="ts-cell"><b>${trainFmtMoney(s.profit)}</b><span>收益额</span></div>` +
      `<div class="ts-cell"><b>${winRate}</b><span>建仓胜率</span></div>` +
      `<div class="ts-cell"><b>${s.closed}</b><span>已平仓</span></div>` +
      `<div class="ts-cell"><b>${s.holding ? "持仓中" : "空仓"}</b><span>当前状态</span></div>` +
      `<div class="ts-cell"><b>${s.trades}</b><span>操作次数</span></div>`;
  }

  async function loadTrainHistory() {
    if (!$("trainDateStart").value) {
      const t = S.meta && S.meta.today ? new Date(S.meta.today + "T00:00:00") : new Date();
      $("trainDateEnd").value = t.getFullYear() + "-" + String(t.getMonth() + 1).padStart(2, "0") +
        "-" + String(t.getDate()).padStart(2, "0");
      $("trainDateStart").value = (t.getFullYear() - 3) + "-01-01";
    }
    try {
      const resp = await api("/api/train/sessions");
      S.train.rounds = resp.rounds || [];
      S.train.capital = resp.capital;
      S.train.sessions = resp.sessions || [];
      renderTrainAccount();
      if (!$("trainPreBars").value) $("trainPreBars").value = resp.pre_bars_default || 60;
      if (!$("trainFwd").value) $("trainFwd").value = resp.forward_default || 120;
      if (!$("trainBase").value) $("trainBase").value = resp.base_default || 100000;
      if (!S.train.configLoaded) {
        S.train.configLoaded = true;
        if (resp.config) trainApplyConfig(resp.config);
      }
      S.train.metaOpts = resp.meta_opts || {};
      S.train.historyOpts = resp.meta_options || {};
      fillMetaOptions(S.train.historyOpts, S.train.metaOpts);
      applyMetaReq(resp.meta_req);
      renderTrainHistory();
      loadTrainCurve().catch(() => {});
      $("trainStatus").textContent = "";
    } catch (e) {
      if (!(e instanceof AuthError)) $("trainStatus").textContent = "加载失败：" + e.message;
    }
  }

  const TRAIN_HIST_PAGE = 10;   // 训练历史每页条数

  function renderTrainHistory() {
    const list = $("trainHistory");
    const items = S.train.rounds || [];
    $("trainHistCount").textContent = items.length;
    renderTrainOverall(items);
    const pages = Math.max(1, Math.ceil(items.length / TRAIN_HIST_PAGE));
    let page = S.train.histPage || 1;
    if (page > pages) page = pages;
    if (page < 1) page = 1;
    S.train.histPage = page;
    $("trainHistPager").classList.toggle("hidden", items.length <= TRAIN_HIST_PAGE);
    $("histPageInfo").textContent = `${page} / ${pages}`;
    $("histPrev").disabled = page <= 1;
    $("histNext").disabled = page >= pages;
    if (!items.length) {
      list.innerHTML = '<div class="row"><div class="muted">还没有建仓记录，配置好参数后点"开始训练"。</div></div>';
      return;
    }
    const slice = items.slice((page - 1) * TRAIN_HIST_PAGE, page * TRAIN_HIST_PAGE);
    list.innerHTML = slice.map((r) => {
      const holding = r.status === "holding";
      const rc = (r.ret || 0) >= 0 ? "pos" : "neg";
      const tag = r.name ? `${r.name} ${r.code || ""}`.trim() : "未揭晓";
      const buy = `买 ${r.buy_date} @${r.buy_price}`;
      const sell = holding ? "持仓中" : `卖 ${r.sell_date} @${r.sell_price}`;
      const metaTxt = buyMetaText(r.meta);
      return `<div class="row train-row" data-rid="${r.id}">
        <div class="row-body">
          <div class="row-title">
            <span class="rc">${r.id}</span>
            <span class="badge${holding ? "" : " over"}">${holding ? "持仓中" : "已平仓"}</span>
            ${r.note ? '<span class="badge">有笔记</span>' : ""}
          </div>
          <div class="row-sub"><span>${tag}</span><span>· ${buy}</span><span>· ${sell}</span></div>
          ${metaTxt ? `<div class="row-sub muted small"><span>${metaTxt}</span></div>` : ""}
        </div>
        <div class="row-end">
          <span class="${rc}">${trainFmtPct(r.ret || 0)}</span>
          <span class="muted small">${trainFmtMoney(r.pnl || 0)}</span>
        </div>
      </div>`;
    }).join("");
  }

  // 账户总资金 + 每局资金结转列表
  function renderTrainAccount() {
    const cap = $("trainCapital");
    if (!cap) return;
    const list = S.train.sessions || [];
    const capital = S.train.capital;
    cap.textContent = capital == null ? "—" : trainFmtCapital(capital);
    const active = list.find((s) => s.status === "active");
    $("trainCapitalSub").textContent = active
      ? `进行中 ${active.id} · 当前 ${trainFmtCapital(active.equity)}，结束后结转`
      : `共 ${list.length} 局 · 每局盈亏自动结转到下一局`;
  }

  async function resetTrainCapital() {
    const base = Math.max(1000, Number($("trainBase").value) || 100000);
    if (!confirm(`把账户总资金重置为 ${trainFmtCapital(base)}？\n历史记录保留，资金曲线从这次重置重新开始。`)) return;
    try {
      const r = await api("/api/train/reset", { method: "POST", body: JSON.stringify({ base }) });
      S.train.capital = r.capital;
      S.train.curve = null;
      S.train.curveSel = "account";
      renderTrainAccount();
      await loadTrainCurve();
      toast("已重置，资金曲线和下一局本金都从 " + trainFmtCapital(r.capital) + " 开始");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "重置失败");
    }
  }

  // 全部训练的总战绩（跨局汇总每一笔建仓）
  function renderTrainOverall(items) {
    const box = $("trainOverall");
    if (!box) return;
    if (!items.length) { box.innerHTML = ""; return; }
    const sessions = new Set(items.map((r) => r.session_id)).size;
    const closed = items.filter((r) => r.status !== "holding");
    const wins = closed.filter((r) => (r.pnl || 0) > 0).length;
    const pnl = items.reduce((a, r) => a + (r.pnl || 0), 0);
    const winrate = closed.length ? wins / closed.length * 100 : 0;
    const avgRet = items.reduce((a, r) => a + (r.ret || 0), 0) / items.length;
    box.innerHTML =
      `<div class="ts-cell"><b>${sessions}</b><span>局数</span></div>` +
      `<div class="ts-cell"><b>${items.length}</b><span>总笔数</span></div>` +
      `<div class="ts-cell"><b>${closed.length}</b><span>已平仓</span></div>` +
      `<div class="ts-cell"><b>${winrate.toFixed(1)}%</b><span>建仓胜率</span></div>` +
      `<div class="ts-cell"><b class="${pnl >= 0 ? "pos" : "neg"}">${trainFmtMoney(pnl)}</b><span>累计盈亏</span></div>` +
      `<div class="ts-cell"><b class="${avgRet >= 0 ? "pos" : "neg"}">${trainFmtPct(avgRet)}</b><span>平均每笔</span></div>`;
  }

  // ---- 资金成长曲线（每笔交易一个点） ----
  async function loadTrainCurve() {
    const sel = $("curveSel");
    if (!sel) return;
    const sessions = S.train.sessions || [];
    sel.innerHTML = "";
    const acc = document.createElement("option");
    acc.value = "account";
    acc.textContent = `全部交易 · 账户总资金`;
    sel.appendChild(acc);
    sessions.forEach((s) => {
      const op = document.createElement("option");
      op.value = s.id;
      const tag = s.status === "active" ? "进行中"
        : ((`${s.name || ""} ${s.code || ""}`).trim() || "已结束");
      op.textContent = `${s.id} ${s.start_date} ${tag} ${trainFmtPct(s.return || 0)}`;
      sel.appendChild(op);
    });
    let pick = S.train.curveSel || "account";
    if (pick !== "account" && !sessions.some((s) => s.id === pick)) pick = "account";
    S.train.curveSel = pick;
    sel.value = pick;
    if ($("viewTrain").classList.contains("hidden")) return;
    try {
      const r = await api("/api/train/curve?id=" + encodeURIComponent(pick));
      if (S.train.curveSel !== r.id) return;
      const n = r.trades != null ? r.trades : Math.max(0, (r.values || []).length - 1);
      if (r.id === "account") {
        const nSess = r.sessions != null ? r.sessions : sessions.length;
        $("curveMode").textContent =
          `全部 ${nSess} 局 · 共 ${n} 笔交易，按训练顺序累计`;
      } else {
        $("curveMode").textContent = r.status === "active"
          ? `本局 ${n} 笔交易（进行中，含浮动盈亏）` : `本局 ${n} 笔交易`;
      }
      S.train.curve = r;
      drawTrainCurve(r);
      renderCurveInfo(r);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "曲线加载失败");
    }
  }

  function drawTrainCurve(c) {
    const cv = $("curveCanvas");
    if (!cv) return;
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth || (cv.parentElement ? cv.parentElement.clientWidth : 0) || 320;
    const h = 150;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    cv.style.height = h + "px";
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const vals = (c && c.values) || [];
    if (vals.length < 2) {
      ctx.fillStyle = "#8a94a6";
      ctx.font = "12px -apple-system, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("完成一笔交易后显示资金曲线", w / 2, h / 2);
      return;
    }
    const base = +c.base || vals[0];
    let hi = Math.max.apply(null, vals.concat([base]));
    let lo = Math.min.apply(null, vals.concat([base]));
    if (hi === lo) { hi += 1; lo -= 1; }
    const padY = (hi - lo) * 0.14;
    hi += padY;
    lo -= padY;
    const padL = 8, padR = 8, padT = 10, padB = 12;
    const pw = w - padL - padR;
    const ph = h - padT - padB;
    const x = (i) => padL + (i / (vals.length - 1)) * pw;
    const y = (v) => padT + (hi - v) / (hi - lo) * ph;
    // 本金基准线
    ctx.save();
    ctx.setLineDash([4, 3]);
    ctx.strokeStyle = "rgba(138,148,166,.6)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y(base) + 0.5);
    ctx.lineTo(padL + pw, y(base) + 0.5);
    ctx.stroke();
    ctx.restore();
    const cs = getComputedStyle(document.documentElement);
    const up = (cs.getPropertyValue("--up") || "#e2575f").trim() || "#e2575f";
    const down = (cs.getPropertyValue("--down") || "#2fa88a").trim() || "#2fa88a";
    const color = vals[vals.length - 1] >= base ? up : down;
    // 面积
    ctx.beginPath();
    ctx.moveTo(x(0), y(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(x(i), y(vals[i]));
    ctx.lineTo(x(vals.length - 1), padT + ph);
    ctx.lineTo(x(0), padT + ph);
    ctx.closePath();
    ctx.fillStyle = hexToRgba(color, 0.16);
    ctx.fill();
    // 曲线
    ctx.beginPath();
    ctx.moveTo(x(0), y(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(x(i), y(vals[i]));
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.lineJoin = "round";
    ctx.stroke();
    // 每笔交易点（点少时标出来，方便看单笔波动）
    if (vals.length <= 60) {
      ctx.fillStyle = color;
      for (let i = 0; i < vals.length; i++) {
        ctx.beginPath();
        ctx.arc(x(i), y(vals[i]), i === vals.length - 1 ? 3 : 1.8, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    // 末端点
    ctx.beginPath();
    ctx.arc(x(vals.length - 1), y(vals[vals.length - 1]), 3, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
  }

  function renderCurveInfo(r) {
    const vals = (r && r.values) || [];
    if (!vals.length) { $("curveInfo").innerHTML = ""; return; }
    const base = +r.base || vals[0];
    const last = vals[vals.length - 1];
    const peak = Math.max.apply(null, vals);
    const ret = base ? (last / base - 1) * 100 : 0;
    let top = -Infinity, mdd = 0;
    vals.forEach((v) => {
      if (v > top) top = v;
      const dd = top > 0 ? (top - v) / top * 100 : 0;
      if (dd > mdd) mdd = dd;
    });
    $("curveInfo").innerHTML =
      `<div class="ts-cell"><b>${trainFmtCapital(base)}</b><span>期初</span></div>` +
      `<div class="ts-cell"><b>${trainFmtCapital(last)}</b><span>最新</span></div>` +
      `<div class="ts-cell"><b class="${ret >= 0 ? "pos" : "neg"}">${trainFmtPct(ret)}</b><span>收益率</span></div>` +
      `<div class="ts-cell"><b>${trainFmtCapital(peak)}</b><span>最高</span></div>` +
      `<div class="ts-cell"><b>${mdd.toFixed(1)}%</b><span>最大回撤</span></div>` +
      `<div class="ts-cell"><b>${r.trades != null ? r.trades : Math.max(0, vals.length - 1)}</b><span>交易笔数</span></div>`;
  }

  // 点「开始训练」先显示训练规则，点「已阅读」后真正开始
  function requestStartTraining() {
    S.rules.pendingStart = true;
    openRules();
  }

  async function startTraining() {
    const dateStart = $("trainDateStart").value.trim();
    const dateEnd = $("trainDateEnd").value.trim();
    if (!dateStart || !dateEnd) { toast("请选择起点日期范围"); return; }
    if (dateEnd < dateStart) { toast("结束日期不能早于开始日期"); return; }
    $("btnTrainStart").disabled = true;
    $("trainStatus").textContent = "正在抽取样本…";
    try {
      const resp = await api("/api/train/start", {
        method: "POST",
        body: JSON.stringify({
          pool: trainReadPool(),
          date_start: dateStart, date_end: dateEnd,
          pre_bars: +$("trainPreBars").value || 60,
          forward_bars: +$("trainFwd").value || 120,
          base: +$("trainBase").value || 100000,
        }),
      });
      saveTrainConfig(false);   // 开始训练即记住这套配置
      openTrainChart(resp);
      await loadTrainHistory();
    } catch (e) {
      $("trainStatus").textContent = e.message || "开始失败";
      if (!(e instanceof AuthError)) toast(e.message || "开始训练失败");
    } finally {
      $("btnTrainStart").disabled = false;
    }
  }

  // 触感反馈：必须在点击事件里同步调用（等 await 后调用会丢失用户手势，
  // 浏览器会忽略震动）。iPhone Safari 没有震动 API，用短促提示音兜底。
  let _audioCtx = null;

  function tickSound() {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!_audioCtx) _audioCtx = new AC();
      if (_audioCtx.state === "suspended") _audioCtx.resume();
      const t0 = _audioCtx.currentTime;
      [0, 0.07].forEach((gap, i) => {
        const t = t0 + gap;
        const o = _audioCtx.createOscillator();
        const g = _audioCtx.createGain();
        o.type = "square";
        o.frequency.setValueAtTime(i === 0 ? 1180 : 820, t);
        g.gain.setValueAtTime(0.22, t);
        g.gain.exponentialRampToValueAtTime(0.0001, t + 0.055);
        o.connect(g);
        g.connect(_audioCtx.destination);
        o.start(t);
        o.stop(t + 0.06);
      });
    } catch (e) { /* 忽略 */ }
  }

  // 视觉震动：按钮闪一下，任何机型都能看到
  function flash(el) {
    if (!el) return;
    el.classList.add("hit");
    setTimeout(() => el.classList.remove("hit"), 160);
  }

  function vib(pattern, el) {
    flash(el);
    let ok = false;
    try {
      if (navigator.vibrate) ok = navigator.vibrate(pattern);
    } catch (e) { ok = false; }
    if (!ok) tickSound();
  }

  // 把成交流水映射成图上标记
  function trainMarkers(chart, trades) {
    const dates = (chart && chart.dates) || [];
    const out = [];
    for (const t of trades || []) {
      const i = dates.indexOf(t.date);
      if (i >= 0) out.push({ idx: i, price: t.price, type: t.action });
    }
    return out;
  }

  function openTrainChart(resp) {
    const sess = resp.session;
    const chart = resp.chart;
    S.train.active = true;
    $("btnTrainEnd").textContent = "结束并揭晓";
    S.train.session = sess;
    S.train.chart = chart;
    S.train.round = null;
    S.train.holding = false;
    S.train.needLevels = false;
    S.train.levelEditing = false;
    S.train.levelMode = null;
    S.train.pendingTrade = null;
    S.train.order = sess.order || null;
    S.train.orderEditing = false;
    S.train.metaEdit = false;
    S.train.metaMode = "";
    $("buyMetaBar").classList.add("hidden");
    $("trainNoteBox").classList.add("hidden");
    $("orderBar").classList.add("hidden");
    $("levelCancel").classList.add("hidden");
    $("takeMinus").disabled = false;
    $("stopMinus").disabled = false;
    S.current = { code: "", name: "双盲训练", date: chart.match_date, source: "train" };
    S.chartMode = "day";
    $("chartName").textContent = "双盲训练";
    $("chartCode").textContent = `${sess.id} · 起点 ${chart.match_date}`;
    $("chartSheet").classList.remove("hidden");
    $("ohlcBar").textContent = "仅显示已揭示K线；点下一日逐步揭示";
    $("revealInfo").textContent = "";
    $("chartLandscape").textContent = "横屏";
    if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
    S.chart.setOptions(chartOptions());
    S.chart.setData(chart);
    S.chart.setMarkers([]);
    S.chart.setLevels(null);
    $("levelBar").classList.add("hidden");
    renderLegend(chart.mas, chart.overlay);
    document.getElementById("ratingBar")?.classList.add("hidden");
    document.getElementById("chartModes")?.classList.add("hidden");
    $("chartActions")?.classList.remove("hidden");
    requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
    if (S.overlay && S.overlay.secid) applyTrainOverlay();
    updateRevealInfo();
  }

  async function trainNext() {
    vib(18, $("trainNext"));
    if (!S.train.active || !S.chart) return;
    // 上一次推进还在同步时忽略连点，否则会连跳多根K线才弹止盈止损
    if (S.train.busy) return;
    if (S.train.needLevels) { toast("请先设置止盈止损"); return; }
    if (S.train.levelEditing) { toast("请先确认或取消止盈止损调整"); return; }
    if (S.train.metaEdit) { toast("请先选择信号K等信息"); return; }
    if (S.train.orderEditing) cancelOrderEdit();
    const prevReveal = S.chart.state().revealEnd;
    S.train.busy = true;
    S.chart.nextDay();
    updateRevealInfo();
    // 同步揭示进度；若盘中触及止盈/止损，服务端会自动成交
    const r = await syncTrainReveal();
    if (r && r.need_levels) {
      // 服务端拦住：持仓还没设止盈止损，把本地刚推进的那根收回去
      if (r.session) S.train.session = r.session;
      if (S.chart.setReveal) S.chart.setReveal(prevReveal);
      S.train.needLevels = true;
      updateRevealInfo();
      const buys = (S.train.session.trades || []).filter((t) => t.action === "buy");
      if (buys.length) startLevelEdit(buys[buys.length - 1]);
      S.train.busy = false;
      toast("请先设置止盈止损");
      return;
    }
    if (r && r.executed) {
      const ex = r.executed;
      if (r.session) S.train.session = r.session;
      const idx = (S.train.chart.dates || []).indexOf(ex.date);
      if (idx >= 0 && S.chart.setReveal) S.chart.setReveal(idx);
      S.chart.setLevels(null);
      S.chart.setMarkers(trainMarkers(S.train.chart, S.train.session.trades || []));
      closeLevelEdit();
      trainRecomputeLive();
      updateRevealInfo();
      await loadTrainHistory();
      vib([30, 40, 30]);
      const why = ex.kind === "take" ? "触及止盈"
        : ex.kind === "stop" ? "触及止损" : "卖出单成交";
      toast(`${why} ${ex.price}，已自动卖出`);
    } else if (r && r.bought) {
      // 条件单触发：自动建仓，停在成交当日等用户设止盈止损
      const b = r.bought;
      if (r.session) S.train.session = r.session;
      const idx = (S.train.chart.dates || []).indexOf(b.date);
      if (idx >= 0 && S.chart.setReveal) S.chart.setReveal(idx);
      S.chart.setMarkers(trainMarkers(S.train.chart, S.train.session.trades || []));
      closeLevelEdit();
      trainRecomputeLive();
      updateRevealInfo();
      await loadTrainHistory();
      vib([30, 40, 30]);
      toast(`条件单成交 ${b.price}，请设置止盈止损`);
      const buys = (S.train.session.trades || []).filter((t) => t.action === "buy");
      if (buys.length) startLevelEdit(buys[buys.length - 1]);
    }
    const st = S.chart.state();
    S.train.busy = false;
    // 走到最后一根即本局结束，弹窗让用户选择复盘/结束/下一局
    if (st && st.revealEnd >= st.last) trainEnd();
  }
  function trainBuy() { vib(30, $("trainBuy")); openBuyMeta("buy"); }
  function trainSell() { vib([20, 40, 20], $("trainSell")); trainTrade("sell"); }

  // ---- 建仓记录：信号K / 走势类型 / 风险 / 盈亏比 / 胜率，买入和挂条件单都要先填 ----
  function openBuyMeta(mode) {
    if (!S.train.active || !S.train.session || !S.chart) return;
    if (S.train.needLevels || S.train.levelEditing) { toast("请先完成止盈止损设置"); return; }
    S.train.metaMode = mode;
    S.train.metaEdit = true;
    const d = S.train.metaDraft || {};
    $("metaType").value = d.type || "";
    $("metaTrend").value = d.trend || "";
    $("metaRR").value = d.rr || "";
    $("metaWR").value = d.wr || "";
    $("metaRisk").value = d.risk || "";
    $("metaOk").textContent = mode === "order" ? "挂单" : "确认买入";
    $("buyMetaBar").classList.remove("hidden");
    updateRevealInfo();
    setTimeout(() => {
      ["metaType", "metaTrend", "metaRisk", "metaRR", "metaWR"].some((id) => {
        const el = $(id);
        if (!el || el.closest(".hidden")) return false;
        try { el.focus(); } catch (err) { /* 忽略 */ }
        return true;
      });
    }, 60);
  }

  function closeBuyMeta() {
    S.train.metaEdit = false;
    S.train.metaMode = "";
    $("buyMetaBar").classList.add("hidden");
    updateRevealInfo();
  }

  function readBuyMeta() {
    const r = S.train.metaReq || normalizeMetaReq(null);
    const out = {};
    const draft = {};
    if (r.type) {
      const type = ($("metaType").value || "").trim();
      if (!type) { toast("请先选择信号K"); return null; }
      out.type = draft.type = type;
    }
    if (r.trend) {
      const trend = ($("metaTrend").value || "").trim();
      if (!trend) { toast("请先选择走势类型"); return null; }
      out.trend = draft.trend = trend;
    }
    if (r.rr) {
      const rrRaw = $("metaRR").value;
      const rr = Number(rrRaw);
      if (rrRaw === "" || !(rr > 0)) { toast("请填写盈亏比，例如 3"); return null; }
      out.rr = rr;
      draft.rr = String(rr);
    }
    if (r.winrate) {
      const wrRaw = $("metaWR").value;
      const wr = Number(wrRaw);
      if (wrRaw === "" || !(wr >= 0 && wr <= 100)) { toast("请填写胜率 0-100"); return null; }
      out.winrate = wr;
      draft.wr = String(wr);
    }
    if (r.risk) {
      const risk = ($("metaRisk").value || "").trim();
      if (!risk) { toast("请先选择风险"); return null; }
      out.risk = draft.risk = risk;
    }
    S.train.metaDraft = draft;
    return out;
  }

  async function confirmBuyMeta() {
    if (!S.train.metaEdit) return;
    if (S.train.metaMode === "order" && !S.train.orderEditing) { closeBuyMeta(); return; }
    const meta = readBuyMeta();
    if (!meta) return;
    const mode = S.train.metaMode;
    $("metaOk").disabled = true;
    try {
      if (mode === "order") await doPlaceOrder(meta);
      else await trainTrade("buy", meta);
    } finally {
      $("metaOk").disabled = false;
    }
  }

  async function trainTrade(action, meta) {
    if (!S.train.active || !S.train.session || !S.chart) return;
    const st = S.chart.state();
    if (!st || st.intraday) return;
    const btn = action === "buy" ? $("trainBuy") : $("trainSell");
    if (btn) btn.disabled = true;
    try {
      if (action === "sell") {
        // T+1：买入当天（含条件单成交当日）不能卖出
        const live = trainComputeStats(S.train.chart,
          S.train.session.trades || [], S.train.session.base, st.revealEnd);
        if (live.open_position && live.open_position.date === st.date) {
          toast("买入当天不能卖出，请下一日再操作");
          return;
        }
      }
      const resp = await api("/api/train/trade", {
        method: "POST",
        body: JSON.stringify({ session_id: S.train.session.id, action, date: st.date,
          reveal_end: st.revealEnd, meta: meta || null }),
      });
      S.train.session = resp.session;
      S.chart.setMarkers(trainMarkers(S.train.chart, S.train.session.trades));
      trainRecomputeLive();
      await loadTrainHistory();
      if (action === "buy") {
        if (S.train.session) S.train.session.order = null;
        syncOrderLine();
        closeBuyMeta();
        const buys = (S.train.session.trades || []).filter((t) => t.action === "buy");
        const last = buys[buys.length - 1];
        startLevelEdit(last);
      } else {
        if (S.chart && S.chart.setLevels) S.chart.setLevels(null);
        closeLevelEdit();
        if (S.train.session) S.train.session.order = null;
        syncOrderLine();
        trainRecomputeLive();
        toast(`已平仓 @ ${st.date}`);
      }
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "操作失败");
    } finally {
      if (btn) btn.disabled = false;
      trainRecomputeLive();
    }
  }

  // 建仓后进入划线模式：拖动图中两条横线设定止盈/止损，确认后才能「下一日」
  function startLevelEdit(trade) {
    if (!trade || !S.chart) return;
    const price = +trade.price;
    S.train.needLevels = true;
    S.train.levelEditing = true;
    S.train.levelMode = "new";
    S.train.pendingTrade = trade;
    $("takeMinus").disabled = false;
    $("stopMinus").disabled = false;
    $("levelCancel").classList.add("hidden");
    S.chart.setLevels({
      buy: price,
      take: +(price * 1.1).toFixed(2),
      stop: +(price * 0.95).toFixed(2),
      editable: false,
    });
    $("levelBar").classList.remove("hidden");
    updateLevelHint();
    updateRevealInfo();
  }

  // 持仓中随走势调整：两个价位都只能上移，不能下移
  function openTrailEdit() {
    const buy = (S.train.session && (S.train.session.trades || [])
      .filter((t) => t.action === "buy").pop());
    if (!buy || buy.take_profit == null || !S.chart) return;
    if (!S.train.holding) { toast("当前空仓，无需调整"); return; }
    S.train.pendingTrade = buy;
    S.train.levelMode = "trail";
    S.train.levelEditing = true;
    S.train.needLevels = false;
    $("takeMinus").disabled = true;   // 只能上移
    $("stopMinus").disabled = true;
    $("levelCancel").classList.remove("hidden");
    S.chart.setLevels({ buy: +buy.price, take: +buy.take_profit,
      stop: +buy.stop_loss, editable: false });
    $("levelBar").classList.remove("hidden");
    updateLevelHint();
    updateRevealInfo();
    toast("只能上移，不能下移");
  }

  function closeLevelEdit() {
    S.train.levelEditing = false;
    S.train.needLevels = false;
    S.train.levelMode = null;
    S.train.pendingTrade = null;
    $("levelBar").classList.add("hidden");
    $("levelCancel").classList.add("hidden");
    $("takeMinus").disabled = false;
    $("stopMinus").disabled = false;
    updateRevealInfo();
  }

  function cancelLevelEdit() {
    // 放弃未确认的调整，恢复图上原价位
    const tr = S.train.pendingTrade;
    if (tr && tr.take_profit != null && S.chart) {
      S.chart.setLevels({ buy: +tr.price, take: +tr.take_profit,
        stop: +tr.stop_loss, editable: false });
    }
    closeLevelEdit();
  }

  // ---- 条件单：预设触发价，每走一日由服务端逐根检查自动买入 ----
  function trainLastClose() {
    const st = S.chart && S.chart.state && S.chart.state();
    const c = S.train.chart && S.train.chart.close;
    if (!st || st.intraday || !c) return null;
    const v = c[st.revealEnd];
    return v == null || isNaN(v) ? null : +v;
  }

  // 图上画条件单触发线（编辑中画临时价位）
  function syncOrderLine() {
    if (!S.chart || !S.chart.setOrder) return;
    if (S.train.orderEditing) {
      S.chart.setOrder({ price: +S.train.orderPrice, type: S.train.orderType });
      return;
    }
    const od = S.train.order;
    S.chart.setOrder(od ? { price: +od.price, type: od.type } : null);
  }

  function updateOrderVal() {
    const el = $("ordVal");
    if (el) el.textContent = (+S.train.orderPrice).toFixed(2);
  }

  function openOrderEdit() {
    if (!S.train.active || !S.train.session) return;
    const last = trainLastClose();
    if (!last) { toast("暂无可用价格"); return; }
    const cur = S.train.session.order;
    // 空仓挂买入单，持仓挂卖出单；卖出单当天没成交，次日开盘按开盘价卖
    S.train.orderAction = S.train.holding ? "sell" : "buy";
    S.train.orderType = cur ? cur.type : "breakout";
    S.train.orderPrice = cur ? +cur.price
      : +(last * (S.train.orderType === "breakout" ? 1.02 : 0.98)).toFixed(2);
    S.train.orderEditing = true;
    document.querySelectorAll("#orderType button").forEach((b) => {
      b.classList.toggle("on", b.dataset.type === S.train.orderType);
      b.textContent = (b.dataset.type === "breakout" ? "突破" : "回调")
        + (S.train.orderAction === "sell" ? "卖出" : "买入");
    });
    $("ordDrop").classList.toggle("hidden", !cur);
    $("orderBar").classList.remove("hidden");
    updateOrderVal();
    syncOrderLine();
    updateRevealInfo();
  }

  function setOrderType(type) {
    if (!S.train.orderEditing) return;
    S.train.orderType = type;
    document.querySelectorAll("#orderType button").forEach((b) =>
      b.classList.toggle("on", b.dataset.type === type));    // 换方向时把触发价挪到现价的另一侧，避免一挂就成交或价格越界
    const last = trainLastClose() || 0;
    if (last) {
      if (type === "breakout" && S.train.orderPrice <= last) {
        S.train.orderPrice = +(last * 1.02).toFixed(2);
      } else if (type === "pullback" && S.train.orderPrice >= last) {
        S.train.orderPrice = +(last * 0.98).toFixed(2);
      }
    }
    updateOrderVal();
    syncOrderLine();
  }

  function adjustOrder(dir) {
    if (!S.train.orderEditing) return;
    const last = trainLastClose() || 0;
    const step = Math.max(0.01, +(last * 0.002).toFixed(2));
    let p = +(S.train.orderPrice + dir * step).toFixed(2);
    if (S.train.orderType === "breakout") {
      p = last ? Math.max(+(last * 1.002).toFixed(2), p) : Math.max(0.01, p);
    } else {
      p = Math.max(0.01, last ? Math.min(+(last * 0.998).toFixed(2), p) : p);
    }
    S.train.orderPrice = p;
    updateOrderVal();
    syncOrderLine();
    vib(8);
  }

  function closeOrderEdit() {
    S.train.orderEditing = false;
    $("orderBar").classList.add("hidden");
    if (S.train.metaEdit && S.train.metaMode === "order") {
      S.train.metaEdit = false;
      S.train.metaMode = "";
      $("buyMetaBar").classList.add("hidden");
    }
    syncOrderLine();
  }

  function cancelOrderEdit() {
    closeOrderEdit();
    updateRevealInfo();
  }

  // 条件单挂单前也要先填建仓记录；卖出单直接提交
  function confirmOrder() {
    if (!S.train.session || !S.train.orderEditing) return;
    if (S.train.orderAction === "sell") { doPlaceOrder(null); return; }
    openBuyMeta("order");
  }

  async function doPlaceOrder(meta) {
    if (!S.train.session) return;
    $("ordOk").disabled = true;
    try {
      const r = await api("/api/train/order", {
        method: "POST",
        body: JSON.stringify({
          session_id: S.train.session.id,
          action: S.train.orderAction === "sell" ? "sell" : "buy",
          type: S.train.orderType,
          price: +(+S.train.orderPrice).toFixed(2),
          meta: meta || null,
          reveal_end: ((S.chart && S.chart.state()) || {}).revealEnd,
        }),
      });
      S.train.session.order = r.order;
      closeBuyMeta();
      closeOrderEdit();
      updateRevealInfo();
      toast("已挂" + orderText(r.order));
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "挂单失败");
    } finally {
      $("ordOk").disabled = false;
    }
  }

  async function dropOrder() {
    if (!S.train.session) return;
    try {
      await api("/api/train/order", {
        method: "POST",
        body: JSON.stringify({ session_id: S.train.session.id, clear: true }),
      });
      S.train.session.order = null;
      closeOrderEdit();
      updateRevealInfo();
      toast("已撤销条件单");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "撤单失败");
    }
  }

  function updateLevelHint() {
    const lv = S.chart && S.chart.levels;
    if (!lv) return;
    $("takeVal").textContent = (+lv.take).toFixed(2);
    $("stopVal").textContent = (+lv.stop).toFixed(2);
  }

  // 用加减按钮调价：每点一次按买入价的 0.2% 步进，可长按连续调整
  function adjustLevel(which, dir) {
    const lv = S.chart && S.chart.levels;
    if (!lv || !S.train.levelEditing) return;
    const trail = S.train.levelMode === "trail";
    if (trail && dir < 0) return;          // 只能上移
    const buy = +lv.buy || 0;
    const step = Math.max(0.01, +(buy * 0.002).toFixed(2));
    const cur = which === "take" ? +lv.take : +lv.stop;
    let next = +(cur + dir * step).toFixed(2);
    if (which === "take") {
      if (!trail) next = Math.max(+(buy * 1.005).toFixed(2), next);
      lv.take = next;
    } else {
      // 止损不限制在买入价下方：保本、移动止损都可以拉到买价上方
      if (!trail) next = Math.max(0.01, next);
      lv.stop = next;
    }
    S.chart.setLevels(lv);
    updateLevelHint();
    vib(8);
  }

  function bindStepper(id, fn) {
    const el = $(id);
    if (!el) return;
    let timer = null, rep = null;
    const clear = () => {
      if (timer) clearTimeout(timer);
      if (rep) clearInterval(rep);
      timer = rep = null;
    };
    el.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      fn();
      timer = setTimeout(() => { rep = setInterval(fn, 90); }, 380);
    });
    ["pointerup", "pointercancel", "pointerleave"].forEach((ev) =>
      el.addEventListener(ev, clear));
  }

  async function confirmLevels() {
    const tr = S.train.pendingTrade;
    const lv = S.chart && S.chart.levels;
    if (!tr || !lv || !S.train.session) return;
    const price = +tr.price;
    const take = +lv.take;
    const stop = +lv.stop;
    const trail = S.train.levelMode === "trail";
    if (trail) {
      if (tr.take_profit != null && take < +tr.take_profit) { toast("止盈位只能上移，不能下移"); return; }
      if (tr.stop_loss != null && stop < +tr.stop_loss) { toast("止损位只能上移，不能下移"); return; }
    } else {
      if (!(take > price)) { toast("止盈线必须在买入价上方"); return; }
    }
    if (stop >= take) { toast("止损价必须低于止盈价"); return; }
    $("levelConfirm").disabled = true;
    try {
      await api("/api/train/levels", {
        method: "POST",
        body: JSON.stringify({ session_id: S.train.session.id, trade_id: tr.id,
          take_profit: +take.toFixed(2), stop_loss: +stop.toFixed(2) }),
      });
      tr.take_profit = +take.toFixed(2);
      tr.stop_loss = +stop.toFixed(2);
      lv.take = tr.take_profit;
      lv.stop = tr.stop_loss;
      lv.editable = false;
      S.chart.setLevels(lv);
      closeLevelEdit();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "设置失败");
    } finally {
      $("levelConfirm").disabled = false;
    }
  }

  async function trainEnd() {
    if (!S.train.session || S.train.ending) return;
    // 已结束的局：不再调接口，直接重开本局结算弹窗
    if (S.train.session.status === "ended") {
      showTrainResult(S.train.session);
      return;
    }
    S.train.ending = true;
    try {
      const resp = await api("/api/train/end", {
        method: "POST", body: JSON.stringify({ session_id: S.train.session.id }),
      });
      const sess = resp.session;
      S.train.session = sess;
      S.train.active = false;
      S.current = { code: sess.code || "", name: sess.name || sess.id,
        date: sess.start_date, source: "train" };
      $("chartName").textContent = sess.name || "双盲训练";
      $("chartCode").textContent = `${sess.code || ""} · 起点 ${sess.start_date}`;
      if (resp.chart && S.chart) {
        S.train.chart = resp.chart;
        S.chart.setData(resp.chart);
        S.chart.setMarkers(trainMarkers(resp.chart, sess.trades));
        renderLegend(resp.chart.mas);
      }
      $("trainBar").classList.add("hidden");
      $("levelBar").classList.add("hidden");
      $("orderBar").classList.add("hidden");
      $("buyMetaBar").classList.add("hidden");
      S.train.metaEdit = false;
      S.train.metaMode = "";
      S.train.order = null;
      S.train.orderEditing = false;
      $("trainHud").classList.add("hidden");
      $("chartActions").classList.remove("hidden");
      document.getElementById("chartModes")?.classList.remove("hidden");
      updateRevealInfo();
      await loadTrainHistory();
      $("btnTrainEnd").textContent = "本局战绩";
      showTrainResult(sess);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "结束失败");
    } finally {
      S.train.ending = false;
    }
  }

  // 本局结束弹窗：复盘 / 结束 / 下一局
  function showTrainResult(sess) {
    const s = (sess && sess.stats) || {};
    const winRate = s.closed ? (s.winrate || 0).toFixed(1) + "%" : "—";
    $("trTitle").textContent = "本局结束";
    $("trStats").innerHTML =
      `<div class="ts-cell"><b>${trainFmtCapital(s.equity != null ? s.equity : (s.base || 0) + (s.profit || 0))}</b><span>当前资金</span></div>` +
      `<div class="ts-cell"><b>${trainFmtPct(s.return || 0)}</b><span>收益率</span></div>` +
      `<div class="ts-cell"><b>${trainFmtMoney(s.profit || 0)}</b><span>收益额</span></div>` +
      `<div class="ts-cell"><b>${winRate}</b><span>建仓胜率</span></div>` +
      `<div class="ts-cell"><b>${s.closed || 0}</b><span>已平仓</span></div>` +
      `<div class="ts-cell"><b>${s.trades || 0}</b><span>操作次数</span></div>` +
      `<div class="ts-cell"><b>${s.holding ? "持仓中" : "空仓"}</b><span>结束状态</span></div>`;
    const settle = ((sess && sess.trades) || []).find(
      (t) => t.action === "sell" && t.auto === "settle");
    $("trNote").textContent = settle
      ? `K线已到底，按 ${settle.date} 收盘价 ${(+settle.price).toFixed(2)} 结算`
      : (sess && sess.name
        ? `已揭晓：${sess.name} ${sess.code || ""}`
        : "复盘可查看已揭晓的全部K线");
    $("trainResult").classList.remove("hidden");
  }

  function hideTrainResult() {
    $("trainResult").classList.add("hidden");
  }

  // 复盘：保留/重开图表，已揭晓全部K线，可缩放查看
  function trainReview() {
    hideTrainResult();
    const chart = S.train.chart;
    if (!chart || !S.chart) return;
    if ($("chartSheet").classList.contains("hidden")) {
      S.current = { code: S.train.session && S.train.session.code || "",
        name: (S.train.session && S.train.session.name) || "双盲训练",
        date: chart.match_date, source: "train" };
      $("chartSheet").classList.remove("hidden");
      $("chartName").textContent = (S.train.session && S.train.session.name) || "双盲训练";
      $("chartCode").textContent = S.train.session
        ? `${S.train.session.code || ""} · 起点 ${S.train.session.start_date}` : "";
      $("ohlcBar").textContent = "训练复盘";
      $("chartLandscape").textContent = "横屏";
      S.chart.setData(chart);
      S.chart.setMarkers((S.train.session && trainMarkers(chart, S.train.session.trades)) || []);
      requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
    }
    S.chart.fitAll();
    updateRevealInfo();
    toast("已揭晓全部K线，可缩放复盘");
  }

  // 结束：关闭图表回到训练页
  function trainQuit() {
    hideTrainResult();
    closeChart();
  }

  // 下一局：沿用当前配置，直接开新的一局
  async function trainNextRound() {
    hideTrainResult();
    closeChart();
    await startTraining();
  }

  async function openTrainRound(rid) {
    try {
      const resp = await api("/api/train/round?id=" + encodeURIComponent(rid));
      const sess = resp.session || {};
      const chart = resp.chart || {};
      const row = resp.round || {};
      S.train.active = false;
      S.train.session = sess;
      S.train.chart = chart;
      S.train.round = row;
      $("btnTrainEnd").textContent = sess.status === "ended" ? "本局战绩" : "结束并揭晓";
      S.current = { code: sess.code || "", name: sess.name || "双盲训练",
        date: row.buy_date || chart.match_date, source: "train" };
      S.chartMode = "day";
      $("chartName").textContent = sess.name || "双盲训练";
      const tail = row.status === "holding"
        ? `买 ${row.buy_date} · 持仓中`
        : `买 ${row.buy_date} · 卖 ${row.sell_date}`;
      $("chartCode").textContent = `${rid} · ${tail}`;
      $("chartSheet").classList.remove("hidden");
      $("ohlcBar").textContent = chart.markers && chart.markers.length > 1
        ? "已标出建仓与卖出K线，可缩放查看细节"
        : "已标出建仓K线，可缩放查看细节";
      $("revealInfo").textContent = "";
      $("chartLandscape").textContent = "横屏";
      if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
      S.chart.setOptions(chartOptions());
      S.chart.setData(chart);
      // 历史回放：用虚线标出该笔的买入 / 卖出价位
      const lv = {};
      if (row.buy_price != null) lv.buy = row.buy_price;
      if (row.sell_price != null) lv.sell = row.sell_price;
      S.chart.setLevels(Object.keys(lv).length ? lv : null);
      renderLegend(chart.mas);
      document.getElementById("ratingBar")?.classList.add("hidden");
      document.getElementById("chartModes")?.classList.remove("hidden");
      $("trainBar").classList.add("hidden");
      $("trainHud").classList.add("hidden");
      $("chartActions").classList.remove("hidden");
      $("trainNote").value = row.note || "";
      $("trainNoteState").textContent = row.note ? "已保存" : "最多 2000 字";
      $("trainNoteBox").classList.remove("hidden");
      requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
      updateRevealInfo();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "加载失败");
    }
  }

  async function saveTrainNote() {
    const row = S.train.round;
    if (!row) return;
    const note = $("trainNote").value.trim();
    if (note.length > 2000) { toast("笔记最多 2000 字"); return; }
    const btn = $("trainNoteSave");
    btn.disabled = true;
    try {
      const resp = await api("/api/train/note", {
        method: "POST",
        body: JSON.stringify({ id: row.id, note }),
      });
      row.note = resp.note;
      const item = (S.train.rounds || []).find((r) => r.id === row.id);
      if (item) item.note = resp.note;
      $("trainNoteState").textContent = "已保存";
      renderTrainHistory();
      toast(resp.note ? "笔记已保存" : "笔记已清空");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "保存失败");
    } finally {
      btn.disabled = false;
    }
  }

  function openChart(item) {
    S.train.round = null;
    renderRoundMeta();
    $("trainNoteBox").classList.add("hidden");
    S.current = item;
    $("chartName").textContent = item.name || item.code;
    $("chartCode").textContent = `${item.code} · ${item.date}`;
    $("chartSheet").classList.remove("hidden");
    $("ohlcBar").textContent = "正在加载K线…";
    $("revealInfo").textContent = "";
    S.chartMode = "day";
    $("chartLandscape").textContent = "横屏";
    renderRatingBar();
    syncChartModeButtons();
    if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
    requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
    if (!S.boardsLoaded) loadBoards();
    renderLegend();
    loadChart();
  }

  // 同步揭示进度，让持仓浮盈与图上一致；若触及止盈止损会返回自动成交结果
  function syncTrainReveal() {
    try {
      if (!S.train.active || !S.train.session || !S.chart) return null;
      const st = S.chart.state();
      return api("/api/train/reveal", {
        method: "POST",
        body: JSON.stringify({ session_id: S.train.session.id, reveal_end: st.revealEnd }),
      }).catch(() => {});
    } catch (e) {
      return null;
    }
  }

  function closeChart() {
    const wasTraining = S.train.active;
    const syncing = wasTraining ? syncTrainReveal() : null;
    // 关掉五分钟训练界面时停掉自动播放，局本身留在服务端可继续
    if (S.intra && S.intra.timer) {
      clearInterval(S.intra.timer);
      S.intra.timer = null;
      $("intraAuto").textContent = "自动";
      $("intraAuto").classList.remove("on");
    }
    S.chartSeq += 1;
    if (S.landscape) {
      S.landscape = false;
      document.body.classList.remove("chart-landscape");
      $("chartLandscape").textContent = "横屏";
      if (S.chart) S.chart.setOptions(chartOptions());
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    }
    $("chartSheet").classList.add("hidden");
    $("intraBar")?.classList.add("hidden");
    $("intraHud")?.classList.add("hidden");
    $("intraPreviewBar")?.classList.add("hidden");
    $("intraPreviewInfo")?.classList.add("hidden");
    $("intraOrderBar")?.classList.add("hidden");
    S.current = null;
    S.train.round = null;
    renderRoundMeta();
    $("trainNoteBox").classList.add("hidden");
    $("trainNote").value = "";
    $("trainResult").classList.add("hidden");
    $("levelBar").classList.add("hidden");
    $("orderBar").classList.add("hidden");
    $("buyMetaBar").classList.add("hidden");
    S.train.needLevels = false;
    S.train.orderEditing = false;
    S.train.metaEdit = false;
    S.train.metaMode = "";
    if (S.chart) { S.chart.setMarkers([]); S.chart.setLevels(null); S.chart.setOrder(null); }
    if (S.train.active) {
      S.train.active = false;
      $("trainBar").classList.add("hidden");
      $("levelBar").classList.add("hidden");
      $("trainHud").classList.add("hidden");
      document.getElementById("chartModes")?.classList.remove("hidden");
    }
    renderFavList();
    renderResults();
    if (syncing) syncing.finally(() => loadTrainHistory());
  }

  function syncChartModeButtons() {
    document.querySelectorAll("#chartModes button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === S.chartMode);
    });
    $("chartActions").classList.toggle("hidden", S.chartMode !== "day");
  }

  function applyDayChart(d) {
    d.reveal_after = (S.meta && S.meta.reveal_after) || 5;
    S.chart.setOptions(chartOptions());
    S.chart.setData(d);
    renderLegend(d.mas, d.overlay);
    if (d.overlay_error) toast(`叠加 ${d.overlay_error} 数据获取失败`);
    updateRevealInfo();
  }

  function loadChart() {
    const item = S.current;
    if (!item) return;
    const seq = ++S.chartSeq;
    const base = "code=" + encodeURIComponent(item.code) +
      "&name=" + encodeURIComponent(item.name || "") +
      "&date=" + encodeURIComponent(item.date);
    const masStr = (S.app.ma_periods || []).join(",");
    const useOverlay = !!(S.overlay && S.overlay.secid);
    let url;
    if (S.chartMode === "day") {
      if (!useOverlay) {
        const hit = S.klineCache.get(dayCacheKey(item, masStr));
        if (hit) {
          $("ohlcBar").textContent = "单指拖动平移，双指缩放；点K线看明细";
          applyDayChart(hit);
          setTimeout(() => prefetchUpcomingCharts(10), 120);
          return;
        }
      }
      url = "/api/kline?" + base +
        "&mas=" + encodeURIComponent(masStr);
      if (useOverlay) {
        url += "&overlay_secid=" + encodeURIComponent(S.overlay.secid) +
          "&overlay_code=" + encodeURIComponent(S.overlay.code) +
          "&overlay_name=" + encodeURIComponent(S.overlay.name) +
          "&overlay_kind=" + encodeURIComponent(S.overlay.kind);
      }
    } else if (S.chartMode === "trend") {
      url = "/api/kline/min?" + base + "&klt=trend";
    } else {
      url = "/api/kline/min?" + base + "&klt=" + encodeURIComponent(S.chartMode);
    }
    api(url).then((d) => {
      if (seq !== S.chartSeq) return;
      if (S.chartMode === "day") {
        if (!useOverlay) {
          S.klineCache.set(dayCacheKey(item, masStr), d);
          trimKlineCache();
        }
        applyDayChart(d);
      } else {
        if (d.mode && d.mode !== "trend") {
          const want = d.mode === "min5" ? "5" : "1";
          if (want !== S.chartMode) {
            S.chartMode = want;
            syncChartModeButtons();
          }
        }
        S.chart.setOptions(chartOptions());
        S.chart.setIntraday(d);
        renderLegend([], null);
        if (d.note) toast(d.note);
      }
      updateRevealInfo();
    }).catch((e) => {
      if (seq !== S.chartSeq) return;
      if (!(e instanceof AuthError)) $("ohlcBar").textContent = "加载失败：" + e.message;
    });
  }

  function renderLegend(mas, overlay) {
    const box = $("chartLegend");
    box.innerHTML = "";
    if (S.chartMode === "day") {
      const periods = mas && mas.length ? mas : (S.app.ma_periods || []);
      periods.forEach((p, i) => {
        const sp = document.createElement("span");
        const color = (S.app.ma_colors || [])[i] || "#9aa4b2";
        sp.style.color = color;
        sp.innerHTML = `<i></i>MA${p}`;
        box.appendChild(sp);
      });
      if (overlay && overlay.name) {
        const sp = document.createElement("span");
        sp.style.color = "#ffb300";
        sp.textContent = "叠加 " + overlay.name;
        box.appendChild(sp);
      }
    } else if (S.chartMode === "trend") {
      const a = document.createElement("span");
      a.style.color = "#6cb6ff";
      a.textContent = "价格";
      const b = document.createElement("span");
      b.style.color = "#e6c07b";
      b.textContent = "均价";
      box.appendChild(a);
      box.appendChild(b);
    } else {
      const a = document.createElement("span");
      a.style.color = S.app.up;
      a.textContent = (S.chartMode === "1" ? "1分钟" : "5分钟") + "K";
      box.appendChild(a);
    }
  }

  async function loadBoards() {
    try {
      const r = await api("/api/boards");
      const sel = $("chartOverlay");
      const old = sel.querySelector('option[value="__boards__"]');
      if (old) old.remove();
      (r.boards || []).forEach((b) => {
        const op = document.createElement("option");
        op.value = "board|" + b.code + "|" + b.name + "|90." + b.code;
        op.textContent = "板块：" + b.name;
        sel.appendChild(op);
      });
      S.boardsLoaded = true;
    } catch (e) {
      if (!(e instanceof AuthError)) toast("板块列表加载失败");
    }
  }

  function onOverlayChanged() {
    const v = $("chartOverlay").value;
    if (v === "__boards__") {
      $("chartOverlay").value = "";
      S.overlay = null;
      loadBoards().then(() => {
        toast("板块列表已加载，请再选择板块");
      });
      return;
    }
    if (!v) {
      S.overlay = null;
    } else {
      const p = v.split("|");
      S.overlay = { kind: p[0], code: p[1], name: p[2], secid: p[3] };
    }
    if (S.chartMode !== "day") {
      if (S.overlay) toast("叠加仅用于日K，已保存选择");
      return;
    }
    if (S.train.active) {
      applyTrainOverlay();
      return;
    }
    loadChart();
  }

  // 训练图上的指数叠加：只画已揭示部分，不会泄露未来K线
  async function applyTrainOverlay() {
    if (!S.train.active || !S.train.session || !S.chart) return;
    const ov = S.overlay;
    if (!ov) {
      if (S.train.chart) delete S.train.chart.overlay;
      if (S.chart.data) delete S.chart.data.overlay;
      renderLegend((S.train.chart || {}).mas, null);
      S.chart.draw();
      return;
    }
    try {
      const q = new URLSearchParams({
        id: S.train.session.id, secid: ov.secid,
        code: ov.code, name: ov.name, kind: ov.kind,
      });
      const r = await api("/api/train/overlay?" + q.toString());
      if (r.overlay) {
        S.train.chart.overlay = r.overlay;
        if (S.chart.data) S.chart.data.overlay = r.overlay;
        renderLegend(S.train.chart.mas, r.overlay);
        toast("已叠加 " + (r.overlay.name || ov.name));
      } else {
        if (S.chart.data) delete S.chart.data.overlay;
        renderLegend((S.train.chart || {}).mas, null);
        toast(`叠加 ${r.overlay_error || ov.name} 数据获取失败`);
      }
      S.chart.draw();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "叠加失败");
    }
  }

  function onChartMode(mode) {
    if (S.chartMode === mode) return;
    S.chartMode = mode;
    syncChartModeButtons();
    renderLegend();
    loadChart();
  }

  function updateOhlc(d, idx) {
    const bar = $("ohlcBar");
    if (!d || idx == null || idx < 0 || idx >= d.dates.length) {
      bar.textContent = "单指拖动平移，双指缩放；点K线看明细";
      return;
    }
    if (d.mode === "trend") {
      const c = d.close[idx];
      const prev = d.prev_close;
      const pct = (c != null && prev) ? (c / prev - 1) * 100 : null;
      const cls = pct == null ? "" : (pct >= 0 ? "u" : "d");
      const sign = pct == null ? "" : (pct >= 0 ? "+" : "");
      bar.innerHTML =
        `<b>${d.dates[idx]}</b>　价 <span class="${cls}">${fmt(c)}</span>` +
        (d.avg && d.avg[idx] != null ? `　均 ${fmt(d.avg[idx])}` : "") +
        (pct == null ? "" : `　<span class="${cls}">${sign}${pct.toFixed(2)}%</span>`);
      return;
    }
    const o = d.open[idx], h = d.high[idx], l = d.low[idx], c = d.close[idx];
    let pct = d.pct && d.pct[idx] != null ? d.pct[idx] : null;
    if (pct == null && idx > 0 && d.close[idx - 1]) {
      pct = (c / d.close[idx - 1] - 1) * 100;
    }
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
    renderRoundMeta();  // 历史回放时显示五项摘要，其余场景隐藏
    if (S.train.active) {
      $("chartActions").classList.add("hidden");
      $("trainBar").classList.remove("hidden");
      $("revealInfo").textContent =
        `训练 · 起点 ${st.matchDate} · 已揭示到 ${st.date} · ` +
        `第 ${st.revealEnd - st.matchIdx} / ${st.last - st.matchIdx} 日` +
        (S.train.needLevels ? " · 请先设置止盈止损" :
          (S.train.levelEditing ? " · 调整中：只能上移" :
            (S.train.metaEdit ? " · 填写建仓记录" : "")));
      const tn = $("trainNext");
      if (tn) tn.disabled = st.revealEnd >= st.last || S.train.needLevels ||
        S.train.levelEditing || S.train.metaEdit;
      trainRecomputeLive();
      return;
    }
    $("trainBar").classList.add("hidden");
    $("trainHud").classList.add("hidden");
    if (st.intraday) {
      const name = st.mode === "trend" ? "分时" : (st.mode === "min1" ? "1分钟" : "5分钟");
      $("revealInfo").textContent = `${name} · 共 ${st.count} 根 · 右缘 ${st.date}` +
        (st.note ? ` · ${st.note}` : "");
      $("chartActions").classList.add("hidden");
      return;
    }
    $("chartActions").classList.remove("hidden");
    if (S.current && S.current.source === "train") {
      $("revealInfo").textContent =
        `建仓日 ${st.matchDate} · 已揭示到 ${st.date} · ` +
        `第 ${st.revealEnd - st.matchIdx} / ${st.last - st.matchIdx} 根`;
    } else {
      $("revealInfo").textContent =
        `命中日 ${st.matchDate} · 已揭示到 ${st.date} · ` +
        `命中后第 ${st.revealEnd - st.matchIdx} 根（共 ${st.last - st.matchIdx} 根）`;
    }
    const prev = document.querySelector('.chart-actions [data-act="prev"]');
    const next = document.querySelector('.chart-actions [data-act="next"]');
    if (prev) prev.disabled = st.revealEnd <= st.matchIdx;
    const list = currentSourceEntries();
    const pos = currentPos(list);
    if (next) next.disabled = st.revealEnd >= st.last;
    const prevStock = document.querySelector('.chart-actions [data-act="prevstock"]');
    const nextStock = document.querySelector('.chart-actions [data-act="nextstock"]');
    if (S.train.round) {
      // 训练历史单笔回放：上一条/下一条在历史记录里翻页
      const rlist = S.train.rounds || [];
      const rpos = rlist.findIndex((r) => r.id === S.train.round.id);
      if (prevStock) prevStock.disabled = rpos <= 0;
      if (nextStock) nextStock.disabled = rpos < 0 || rpos >= rlist.length - 1;
    } else {
      if (prevStock) prevStock.disabled = pos <= 0;
      if (nextStock) nextStock.disabled = pos < 0 || pos >= list.length - 1;
    }
  }

  function openTrainRoundNav(dir) {
    const list = S.train.rounds || [];
    const cur = S.train.round && S.train.round.id;
    const pos = list.findIndex((r) => r.id === cur);
    if (pos < 0) return;
    const target = list[pos + dir];
    if (!target) { toast(dir < 0 ? "已经是第一条" : "已经是最后一条"); return; }
    openTrainRound(target.id);
  }

  async function favoriteCurrent() {
    const item = S.current;
    if (!item) return;
    let folder = linkedFolder(item.pattern);
    if (!folder) folder = await askFolder("收藏到");
    if (!folder) return;
    const pname = item.pattern_name
      || (item.pattern && item.pattern.name) || "自定义条件";
    try {
      const r = await api("/api/favorites/add", {
        method: "POST",
        body: JSON.stringify({
          code: item.code, name: item.name, date: item.date,
          pattern_name: pname, pattern: item.pattern || null,
          folder,
        }),
      });
      toast(r.duplicate ? "该条已在收藏夹中" : `已收藏到「${r.folder}」`);
      await loadFavorites();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function usePattern(spec) {
    if (!spec) { toast("该条没有保存条件"); return; }
    $("condName").value = spec.name || "";
    $("dslText").value = JSON.stringify(spec, null, 2);
    $("edDesc").value = spec.description || "";
    $("edInterpret").value = spec.interpret || "";
    $("btnGenerate").disabled = !$("edDesc").value.trim() && !$("edInterpret").value.trim();
    if (spec.fav_folder) {
      const has = [...$("condFolder").options].some((o) => o.value === spec.fav_folder);
      if (has) $("condFolder").value = spec.fav_folder;
    }
    closeChart();
    switchTab("screen");
    toast(`已载入条件「${spec.name || ""}」，可直接开始筛选`);
  }

  // ---------------- 操作系统 / 个股操作 ----------------
  function renderPlanFields(plan, labels) {
    const box = $("planFields");
    box.innerHTML = "";
    Object.keys(labels || {}).forEach((key) => {
      const wrap = document.createElement("div");
      wrap.className = "plan-field";
      const label = document.createElement("label");
      label.textContent = labels[key];
      const ta = document.createElement("textarea");
      ta.dataset.key = key;
      ta.value = (plan && plan[key]) || "";
      wrap.appendChild(label);
      wrap.appendChild(ta);
      box.appendChild(wrap);
    });
  }

  function planFormValues() {
    const out = {};
    document.querySelectorAll("#planFields textarea").forEach((ta) => {
      out[ta.dataset.key] = ta.value;
    });
    return out;
  }

  function currentPlanMeta() {
    const e = S.plans.editing || {};
    if (e.kind === "stock") {
      const labels = S.plans.stock_labels || {};
      const title = `个股操作 · ${e.name || e.code || ""} ${e.code || ""}`;
      return { kind: "stock", title, labels };
    }
    const labels = S.plans.folder_labels || {};
    const title = `操作系统 · ${e.folder || ""}`;
    return { kind: "folder", title, labels };
  }

  function planText() {
    const meta = currentPlanMeta();
    const values = planFormValues();
    const lines = [meta.title, ""];
    Object.keys(meta.labels).forEach((k) => {
      lines.push(`${meta.labels[k]}：${(values[k] || "").trim() || "（未填写）"}`);
    });
    return lines.join("\n");
  }

  async function openFolderPlan() {
    if (!S.folder) { toast("请先选择收藏夹"); return; }
    try {
      const r = await api("/api/plans?folder=" + encodeURIComponent(S.folder));
      S.plans.folder_labels = r.folder_labels || {};
      S.plans.stock_labels = r.stock_labels || {};
      S.plans.folder_plan = r.folder_plan || {};
      S.plans.editing = { kind: "folder", folder: S.folder };
      $("planTitle").textContent = `操作系统 · ${S.folder}`;
      renderPlanFields(r.folder_plan || {}, r.folder_labels || {});
      $("planModal").classList.remove("hidden");
    } catch (e) { if (!(e instanceof AuthError)) toast(e.message); }
  }

  async function openStockPlan() {
    if (!S.current) { toast("请先打开个股K线"); return; }
    const folder = S.current.folder || linkedFolder(S.current.pattern) || "默认收藏夹";
    const code = S.current.code;
    try {
      const r = await api("/api/plans?folder=" + encodeURIComponent(folder) +
        "&code=" + encodeURIComponent(code));
      S.plans.folder_labels = r.folder_labels || {};
      S.plans.stock_labels = r.stock_labels || {};
      S.plans.folder_plan = r.folder_plan || {};
      S.plans.stock_plan = r.stock_plan || {};
      S.plans.editing = { kind: "stock", folder, code, name: S.current.name || "" };
      $("planTitle").textContent = `个股操作 · ${S.current.name || code} ${code}`;
      renderPlanFields(r.stock_plan || {}, r.stock_labels || {});
      $("planModal").classList.remove("hidden");
    } catch (e) { if (!(e instanceof AuthError)) toast(e.message); }
  }

  function closePlanModal() { $("planModal").classList.add("hidden"); }

  async function savePlanModal() {
    const e = S.plans.editing || {};
    const values = planFormValues();
    try {
      if (e.kind === "stock") {
        await api("/api/plans/stock", {
          method: "POST",
          body: JSON.stringify(Object.assign({ folder: e.folder, code: e.code }, values)),
        });
        S.plans.stock_plan = values;
      } else {
        const r = await api("/api/plans/folder", {
          method: "POST",
          body: JSON.stringify(Object.assign({ folder: e.folder }, values)),
        });
        S.plans.folder_plan = r.folder_plan || values;
      }
      toast("已保存");
    } catch (err) { if (!(err instanceof AuthError)) toast(err.message); }
  }

  async function copyPlanText() {
    const text = planText();
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制到剪贴板");
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); toast("已复制到剪贴板"); }
      catch (_) { toast("复制失败，请长按文本手动复制"); }
      ta.remove();
    }
  }

  async function sharePlanText() {
    const text = planText();
    const meta = currentPlanMeta();
    try {
      if (navigator.share) {
        await navigator.share({ title: meta.title, text });
      } else {
        await copyPlanText();
      }
    } catch (e) { /* 用户取消分享，忽略 */ }
  }

  function downloadPlanJson() {
    const e = S.plans.editing || {};
    const values = planFormValues();
    const payload = e.kind === "stock"
      ? { kind: "stock", folder: e.folder, code: e.code, name: e.name, stock_plan: values }
      : { kind: "folder", folder: e.folder, folder_plan: values };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = (e.kind === "stock"
      ? `个股操作_${e.code || "stock"}.json`
      : `操作系统_${e.folder || "folder"}.json`);
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function toggleChartLandscape() {
    if ($("chartSheet").classList.contains("hidden")) return;
    S.landscape = !S.landscape;
    document.body.classList.toggle("chart-landscape", S.landscape);
    $("chartLandscape").textContent = S.landscape ? "竖屏" : "横屏";
    if (S.chart) S.chart.setOptions(chartOptions());
    const el = $("chartSheet");
    const done = () => setTimeout(() => { if (S.chart) S.chart.resize(); }, 120);
    if (S.landscape && el.requestFullscreen) {
      el.requestFullscreen().then(() => {
        const so = screen.orientation;
        if (so && so.lock) so.lock("landscape").catch(() => {});
      }).catch(() => {}).finally(done);
    } else {
      if (!S.landscape && document.fullscreenElement) document.exitFullscreen().catch(() => {});
      done();
    }
  }

  // ---------------- AI 统计 ----------------
  async function refreshStatsSources() {
    try {
      await loadFavorites();
    } catch (e) {
      if (e instanceof AuthError) return;
    }
    const sources = [];
    const resSamples = S.matches.map((m) => ({
      code: m.code, name: m.name, date: m.date,
      folder: linkedFolder(S.pattern) || "",
    }));
    sources.push({ key: "results", label: `筛选结果（${resSamples.length}）`, samples: resSamples });
    S.fav.folders.forEach((f) => {
      const samples = S.fav.items
        .filter((it) => it.folder === f)
        .map((it) => ({ code: it.code, name: it.name, date: it.date, folder: f }));
      sources.push({ key: "fav:" + f, label: `收藏夹：${f}（${samples.length}）`, samples });
    });
    S.stats.sources = sources;
    const sel = $("statsSource");
    const prev = sel.value;
    sel.innerHTML = "";
    sources.forEach((s) => {
      const op = document.createElement("option");
      op.value = s.key;
      op.textContent = s.label;
      sel.appendChild(op);
    });
    let idx = sources.findIndex((s) => s.key === prev);
    if (idx < 0) idx = sources.findIndex((s) => s.samples.length);
    sel.selectedIndex = idx < 0 ? 0 : idx;
    updateStatsSample();
  }

  function currentStatsSource() {
    const key = $("statsSource").value;
    return S.stats.sources.find((s) => s.key === key) || null;
  }

  function updateStatsSample() {
    const src = currentStatsSource();
    const n = src ? src.samples.length : 0;
    const cap = (S.meta && S.meta.stats_max) || 80;
    $("statsSample").textContent = n > cap
      ? `已选 ${n} 只样本（统计时取前 ${cap} 只）`
      : `已选 ${n} 只样本`;
  }

  function setStatsBusy(busy) {
    $("btnStatsOrganize").disabled = busy;
    $("btnStatsRun").disabled = busy;
    $("btnStatsOrganize").textContent = busy ? "处理中…" : "整理要求";
    $("btnStatsRun").textContent = busy ? "统计中…" : "开始统计";
  }

  async function startStats(mode) {
    if (S.stats.polling) return;
    const src = currentStatsSource();
    const samples = src ? src.samples : [];
    if (!samples.length) { toast("请选择有样本的来源"); return; }
    if (!S.meta || !S.meta.ai || !S.meta.ai.key) {
      toast("请先在设置里填写 AI API Key");
      switchTab("settings");
      return;
    }
    const req = $("statsReq").value.trim();
    const organized = $("statsOrganized").value.trim();
    if (mode === "organize" && !req) { toast("请先填写统计要求"); return; }
    if (mode === "run" && !req && !organized) { toast("请先填写统计要求或让 AI 整理"); return; }
    setStatsBusy(true);
    $("statsStatus").textContent = "正在提交…";
    $("statsBar").classList.remove("hidden");
    $("statsBarIn").style.width = "0%";
    if (mode === "run") $("statsConclusion").value = "";
    try {
      const r = await api(mode === "organize" ? "/api/stats/organize" : "/api/stats/run", {
        method: "POST",
        body: JSON.stringify({ requirement: req, organized, samples }),
      });
      S.stats.job = r.job;
      S.stats.polling = setInterval(pollStats, 800);
    } catch (e) {
      setStatsBusy(false);
      $("statsBar").classList.add("hidden");
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function pollStats() {
    if (!S.stats.job || !S.stats.polling) return;
    try {
      const r = await api("/api/stats?job=" + encodeURIComponent(S.stats.job));
      const pct = r.total ? Math.min(100, Math.round(r.done / r.total * 100)) : 0;
      $("statsBarIn").style.width = pct + "%";
      let txt = r.status || "";
      if (r.total) txt += `　${r.done}/${r.total}`;
      $("statsStatus").textContent = txt;
      if (r.text) {
        if (r.mode === "organize") $("statsOrganized").value = r.text;
        else $("statsConclusion").value = r.text;
      }
      if (!r.running) {
        clearInterval(S.stats.polling);
        S.stats.polling = null;
        S.stats.job = null;
        setStatsBusy(false);
        $("statsBar").classList.add("hidden");
        if (r.error) toast(r.error);
        else toast(r.mode === "organize" ? "统计要求已整理" : "统计完成");
      }
    } catch (e) {
      clearInterval(S.stats.polling);
      S.stats.polling = null;
      S.stats.job = null;
      setStatsBusy(false);
      $("statsBar").classList.add("hidden");
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  // ---------------- 设置 ----------------
  function fillAiForm(conf) {
    const sel = $("aiProvider");
    sel.innerHTML = "";
    Object.keys(AI_PRESETS).forEach((name) => {
      const op = document.createElement("option");
      op.value = name;
      op.textContent = name;
      sel.appendChild(op);
    });
    const provider = conf.provider && AI_PRESETS[conf.provider] ? conf.provider : "DeepSeek";
    sel.value = provider;
    $("aiBaseUrl").value = conf.base_url || AI_PRESETS[provider][0];
    $("aiModel").value = conf.model || AI_PRESETS[provider][1];
    $("aiKey").value = conf.key || "";
  }

  async function saveAi() {
    const body = {
      ai: {
        provider: $("aiProvider").value,
        base_url: $("aiBaseUrl").value.trim(),
        model: $("aiModel").value.trim(),
        key: $("aiKey").value.trim(),
      },
    };
    try {
      const r = await api("/api/settings", { method: "POST", body: JSON.stringify(body) });
      if (S.meta) S.meta.ai = r.ai;
      toast("AI 设置已保存");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function onAiProvider() {
    const p = $("aiProvider").value;
    const pre = AI_PRESETS[p];
    if (!pre || p === "自定义") return;
    $("aiBaseUrl").value = pre[0];
    $("aiModel").value = pre[1];
  }

  // ---------------- 等级管理 ----------------
  function gradePatternOptions() {
    const set = new Set();
    Object.keys(S.grades || {}).forEach((k) => set.add(k));
    Object.keys((S.meta && S.meta.presets) || {}).forEach((k) => set.add(k));
    (S.fav.items || []).forEach((it) => {
      if (it.pattern_name) set.add(it.pattern_name);
    });
    set.add("自定义条件");
    return [...set];
  }

  function buildGradeReqs() {
    const box = $("gradeReqs");
    if (!box || box.childElementCount) return;
    GRADES.forEach((g) => {
      const row = document.createElement("div");
      row.className = "grade-req";
      const label = document.createElement("label");
      label.textContent = g;
      const input = document.createElement("input");
      input.dataset.g = g;
      input.placeholder = `${g} 级的评级依据`;
      row.appendChild(label);
      row.appendChild(input);
      box.appendChild(row);
    });
  }

  function fillGradeForm(pat) {
    buildGradeReqs();
    const scheme = (pat && S.grades[pat]) || null;
    $("gradeName").value = scheme ? (scheme.name || "")
      : (pat ? pat + "等级" : "");
    document.querySelectorAll("#gradeReqs input").forEach((inp) => {
      inp.value = (scheme && scheme.reqs && scheme.reqs[inp.dataset.g]) || "";
    });
  }

  function currentGradePattern() {
    const sel = $("gradePattern");
    if (!sel) return "";
    if (sel.value === "__new__") return ($("gradeNewPattern")?.value || "").trim();
    return sel.value;
  }

  function syncGradeNewRow() {
    const isNew = $("gradePattern") && $("gradePattern").value === "__new__";
    $("gradeNewRow")?.classList.toggle("hidden", !isNew);
  }

  function fillGradePatterns() {
    const sel = $("gradePattern");
    if (!sel) return;
    const list = gradePatternOptions();
    const cur = sel.value;
    sel.innerHTML = "";
    list.forEach((p) => {
      const op = document.createElement("option");
      op.value = p;
      const scheme = S.grades[p];
      op.textContent = scheme && scheme.name ? `${p}（${scheme.name}）` : p;
      sel.appendChild(op);
    });
    const nw = document.createElement("option");
    nw.value = "__new__";
    nw.textContent = "＋ 新增选股条件…";
    sel.appendChild(nw);
    if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
    syncGradeNewRow();
    const pat = currentGradePattern();
    if (pat) fillGradeForm(pat);
  }

  function renderFolderGrade() {
    const sel = $("folderGrade");
    if (!sel) return;
    sel.innerHTML = "";
    const follow = document.createElement("option");
    follow.value = "";
    follow.textContent = "跟随选股条件";
    sel.appendChild(follow);
    Object.keys(S.grades || {}).forEach((pat) => {
      const op = document.createElement("option");
      op.value = pat;
      const nm = S.grades[pat] && S.grades[pat].name;
      op.textContent = nm ? `${nm}（${pat}）` : pat;
      sel.appendChild(op);
    });
    const cur = (S.folder && S.folderGrades[S.folder]) || "";
    sel.value = [...sel.options].some((o) => o.value === cur) ? cur : "";
    sel.disabled = !S.folder;
  }

  async function saveFolderGrade() {
    const sel = $("folderGrade");
    if (!S.folder) { toast("请先选择收藏夹"); return; }
    try {
      const r = await api("/api/grades/folder", {
        method: "POST",
        body: JSON.stringify({ folder: S.folder, pattern_name: sel.value }),
      });
      S.folderGrades = r.folder_grades || S.folderGrades;
      renderFolderGrade();
      toast(sel.value ? "已设置该收藏夹的评价标准" : "已改为跟随选股条件");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  async function saveGrade(remove) {
    const pat = currentGradePattern();
    if (!pat) { toast("请先填写选股条件名称"); return; }
    const reqs = {};
    document.querySelectorAll("#gradeReqs input").forEach((inp) => {
      reqs[inp.dataset.g] = inp.value.trim();
    });
    try {
      const r = await api("/api/grades", {
        method: "POST",
        body: JSON.stringify({
          pattern_name: pat,
          name: $("gradeName").value.trim(),
          reqs,
          delete: !!remove,
        }),
      });
      S.grades = r.grades || {};
      if (r.folder_grades) S.folderGrades = r.folder_grades;
      fillGradePatterns();
      const sel = $("gradePattern");
      if (sel && [...sel.options].some((o) => o.value === pat)) {
        sel.value = pat;
        syncGradeNewRow();
        fillGradeForm(pat);
      }
      renderFolderGrade();
      renderRatingBar();
      toast(remove ? "已删除该条件的等级标准" : "等级标准已保存");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function fillCriteria() {
    const sel = $("critSel");
    sel.innerHTML = "";
    Object.keys(S.criteria.tags || {}).forEach((name) => {
      const op = document.createElement("option");
      op.value = name;
      op.textContent = name;
      sel.appendChild(op);
    });
    if (S.criteria.current && [...sel.options].some((o) => o.value === S.criteria.current)) {
      sel.value = S.criteria.current;
    }
    $("critText").value = (S.criteria.tags || {})[sel.value] || "";
  }

  function onCritSelected() {
    $("critText").value = (S.criteria.tags || {})[$("critSel").value] || "";
  }

  async function saveCriteria(tags, current) {
    try {
      const r = await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({ criteria: { tags, current } }),
      });
      S.criteria = r.criteria || { tags: tags, current: current };
      fillCriteria();
      toast("选图标准已保存");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function addCriteriaTag() {
    const name = $("critNew").value.trim();
    if (!name) { toast("请输入标签名称"); return; }
    const tags = Object.assign({}, S.criteria.tags || {});
    tags[name] = $("critText").value.trim();
    $("critNew").value = "";
    saveCriteria(tags, name);
  }

  function delCriteriaTag() {
    const name = $("critSel").value;
    if (!name) return;
    const tags = Object.assign({}, S.criteria.tags || {});
    delete tags[name];
    const current = Object.keys(tags)[0] || "";
    saveCriteria(tags, current);
  }

  function saveCriteriaCurrent() {
    const name = $("critSel").value;
    const tags = Object.assign({}, S.criteria.tags || {});
    if (!name) {
      if (!Object.keys(tags).length) { toast("请先新增标签"); return; }
    }
    tags[name] = $("critText").value.trim();
    saveCriteria(tags, name);
  }

  function renderAccentChips() {
    const box = $("accentChips");
    box.innerHTML = "";
    ACCENTS.forEach((color) => {
      const b = document.createElement("button");
      b.className = "accent-chip" + (S.app.accent === color ? " on" : "");
      b.style.background = color;
      b.title = color;
      b.addEventListener("click", () => {
        S.app.accent = color;
        renderAccentChips();
        applyAppearance();
      });
      box.appendChild(b);
    });
  }

  function fillAppearanceForm() {
    const a = S.app;
    $("themeSel").value = a.theme;
    $("densitySel").value = a.density;
    $("fontSize").value = a.font_size || 15;
    $("chartBg").value = a.chart_bg || "";
    $("upColor").value = a.up;
    $("downColor").value = a.down;
    $("maPeriods").value = (a.ma_periods || []).join(",");
    $("maColors").value = (a.ma_colors || []).join(",");
    $("maWidth").value = a.ma_width;
    renderAccentChips();
  }

  async function saveAppearance() {
    const periods = ($("maPeriods").value || "")
      .split(/[,\s，]+/).map((x) => parseInt(x, 10))
      .filter((x) => x > 0).slice(0, 6);
    const colors = ($("maColors").value || "")
      .split(/[,\s，]+/).filter(Boolean);
    const ps = periods.length ? periods : [5, 10, 20, 30];
    while (colors.length < ps.length) colors.push("#9aa4b2");
    const width = parseFloat($("maWidth").value) || 1.2;
    const body = {
      appearance: {
        theme: $("themeSel").value,
        accent: S.app.accent,
        density: $("densitySel").value,
        font_size: parseInt($("fontSize").value, 10) || 15,
        chart_bg: $("chartBg").value.trim(),
        up: $("upColor").value.trim() || "#e2575f",
        down: $("downColor").value.trim() || "#2fa88a",
        ma_periods: ps,
        ma_colors: colors.slice(0, ps.length),
        ma_width: Math.min(5, Math.max(0.5, width)),
      },
    };
    try {
      const r = await api("/api/settings", { method: "POST", body: JSON.stringify(body) });
      S.app = normalizeApp(r.appearance);
      applyAppearance();
      fillAppearanceForm();
      if (S.current) loadChart();
      toast("外观已保存");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message);
    }
  }

  function resetAppearance() {
    S.app = normalizeApp({});
    fillAppearanceForm();
    applyAppearance();
    saveAppearance();
  }

  function exportData() {
    window.location.href = "/api/data/export";
  }

  function importData() {
    $("importFile").value = "";
    $("importFile").click();
  }

  async function onImportFile() {
    const file = $("importFile").files && $("importFile").files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const data = JSON.parse(text);
      const r = await api("/api/data/import", {
        method: "POST", body: JSON.stringify({ data }),
      });
      await loadMeta();
      await loadFavorites();
      refreshStatsSources();
      toast(`导入完成：收藏 ${r.imported.favorites} 条，条件 ${r.imported.patterns} 个`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast("导入失败：" + e.message);
    }
  }

  // ---------------- 视图切换 ----------------
  function switchTab(which) {
    const tabs = ["screen", "fav", "train", "stats", "settings"];
    tabs.forEach((t) => {
      const view = $("view" + t.charAt(0).toUpperCase() + t.slice(1));
      if (view) view.classList.toggle("hidden", t !== which);
      const btn = $("tab" + t.charAt(0).toUpperCase() + t.slice(1));
      if (btn) btn.classList.toggle("on", t === which);
    });
    if (which === "fav") loadFavorites().catch(() => {});
    if (which === "train") loadTrainHistory().catch(() => {});
    if (which === "stats") refreshStatsSources().catch(() => {});
    if (which === "settings") {
      fillAiForm((S.meta && S.meta.ai) || {});
      fillCriteria();
      fillAppearanceForm();
    }
  }

  // ---------------- 五分钟训练 ----------------
  function intraState() {
    if (!S.intra) {
      S.intra = {
        mode: "day", date: "", days: [], stocks: [], session: null,
        preview: null, timer: null, orderEditing: false,
        orderAction: "buy", orderType: "breakout", orderPrice: 0,
        watch: [], scanJob: "", scanTimer: null, scanning: false,
        source: "stocks", index: -1, viewMode: "day", busy: false,
      };
    }
    return S.intra;
  }

  function setTrainMode(mode) {
    const st = intraState();
    st.mode = mode;
    document.querySelectorAll("#trainMode button").forEach((b) =>
      b.classList.toggle("on", b.dataset.mode === mode));
    $("trainDayPanel").classList.toggle("hidden", mode !== "day");
    $("trainMinPanel").classList.toggle("hidden", mode !== "min5");
    if (mode === "min5") {
      loadIntraDays();
      loadIntraWatch();
      loadIntraHistory();
    }
  }

  async function loadIntraDays() {
    try {
      const r = await api("/api/intra/days");
      if (!$("intraDate").value && r.to) $("intraDate").value = r.to;
      $("intraRangeNote").textContent =
        "选历史交易日，列表按当日成交额排序；无5分钟数据时可先看日K";
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "日期加载失败");
    }
  }

  function intraPoolConf() {
    const mode = $("intraPool").value;
    const exclude = {};
    ["st", "star", "chinext", "bse"].forEach((k) => {
      exclude[k] = $("intraExcl_" + k).checked;
    });
    if (mode === "custom") {
      return { mode, codes: $("intraCodes").value.trim()
        .split(/[,，\s]+/).filter(Boolean) };
    }
    return { mode, n: 100, exclude };
  }

  function fmtAmount(v) {
    if (v == null || isNaN(v)) return "—";
    if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
    if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
    return String(Math.round(v));
  }

  async function loadIntraStocks() {
    const st = intraState();
    const date = $("intraDate").value.trim();
    if (!date) { toast("请先选择交易日期"); return; }
    const pool = intraPoolConf();
    if (pool.mode === "custom" && !pool.codes.length) {
      toast("请输入股票代码"); return;
    }
    if (st.scanning) return;
    st.date = date;
    st.scanning = true;
    $("intraListBtn").disabled = true;
    $("intraStatus").textContent = "正在按当日成交额统计…";
    $("intraStocks").innerHTML = "";
    st.stocks = [];
    renderIntraStocks();
    try {
      const r = await api("/api/intra/scan", {
        method: "POST",
        body: JSON.stringify({ date, pool }),
      }, { timeoutMs: 120000 });
      st.scanJob = r.job;
      if (st.scanTimer) clearInterval(st.scanTimer);
      st.scanTimer = setInterval(pollIntraScan, 900);
      pollIntraScan();
    } catch (e) {
      st.scanning = false;
      $("intraListBtn").disabled = false;
      $("intraStatus").textContent = e.message || "获取失败";
      if (!(e instanceof AuthError)) toast(e.message || "获取失败");
    }
  }

  async function pollIntraScan() {
    const st = intraState();
    if (!st.scanJob) return;
    try {
      const r = await api(`/api/intra/scan?job=${st.scanJob}`,
        null, { timeoutMs: 30000 });
      st.stocks = r.items || [];
      renderIntraStocks();
      const total = r.total || 0;
      $("intraStatus").textContent = r.finished
        ? (r.error ? r.error
          : `共 ${total} 只，按 ${st.date} 成交额降序` +
            (r.shown < total ? `，显示前 ${r.shown} 只` : "") +
            "，点个股看K线")
        : `已统计 ${r.done}/${total || "…"} 只，可随时点个股预览`;
      if (r.finished) {
        clearInterval(st.scanTimer);
        st.scanTimer = null;
        st.scanning = false;
        $("intraListBtn").disabled = false;
      }
    } catch (e) {
      if (e instanceof AuthError) {
        clearInterval(st.scanTimer);
        st.scanTimer = null;
        st.scanning = false;
        $("intraListBtn").disabled = false;
      }
      // 单次状态失败忽略，下一轮继续
    }
  }

  function renderIntraStocks() {
    const st = intraState();
    const kw = ($("intraFilter").value || "").trim().toLowerCase();
    const items = kw ? st.stocks.filter((s) =>
      s.code.includes(kw) || (s.name || "").toLowerCase().includes(kw))
      : st.stocks;
    $("intraCount").textContent = items.length;
    const rows = items.slice(0, 400).map((s) => {
      const i = st.stocks.indexOf(s);
      const pct = s.pct == null ? "" :
        `<span class="tag ${s.pct >= 0 ? "up" : "down"}">${
          s.pct >= 0 ? "+" : ""}${s.pct}%</span>`;
      return `<div class="row intra-stock" data-code="${s.code}"
        data-name="${s.name}" data-idx="${i}">
        <div class="row-main"><b>${s.name}</b>
          <span class="code">${s.code}</span>
          ${s.day && s.day !== st.date ?
            `<span class="code">${s.day.slice(5)}</span>` : ""}</div>
        <span class="date">${s.amount == null ? "—" :
          (s.est ? "约" : "") + fmtAmount(s.amount)}</span>${pct}
      </div>`;
    }).join("");
    $("intraStocks").innerHTML = rows ||
      '<div class="empty muted">暂无数据，先点「列出股票」</div>';
  }

  async function loadIntraWatch() {
    const st = intraState();
    try {
      const r = await api("/api/intra/watch");
      st.watch = r.items || [];
      renderIntraWatch();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "自选加载失败");
    }
  }

  function renderIntraWatch() {
    const st = intraState();
    $("intraWatchCount").textContent = st.watch.length;
    $("intraWatch").innerHTML = st.watch.length ? st.watch.map((s, i) => `
      <div class="row intra-watch" data-code="${s.code}"
        data-name="${s.name}" data-idx="${i}">
        <div class="row-main"><b>${s.name}</b>
          <span class="code">${s.code}</span></div>
        <span class="date">${s.date || ""}</span>
        <button class="link intra-watch-del" data-code="${s.code}"
          type="button">移除</button>
      </div>`).join("") : '<div class="empty muted">还没有自选，打开个股后点「加自选」</div>';
  }

  async function intraWatchDel(code) {
    const st = intraState();
    try {
      const r = await api("/api/intra/watch", {
        method: "POST", body: JSON.stringify({ action: "del", code }),
      });
      st.watch = r.items || [];
      renderIntraWatch();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "移除失败");
    }
  }

  function intraList(st) {
    return st.source === "watch" ? st.watch : st.stocks;
  }

  async function intraPreview(code, name, source, index) {
    const st = intraState();
    if (source) st.source = source;
    if (index != null && index >= 0) st.index = index;
    let date = $("intraDate").value.trim();
    if (st.source === "watch" && st.watch[st.index] &&
        st.watch[st.index].date) {
      date = st.watch[st.index].date;   // 自选按各自保存的日期看K线
    }
    if (!date) { toast("请先选择交易日期"); return; }
    st.viewMode = "day";
    st.session = null;
    try {
      const p = await api(`/api/intra/preview?code=${code}&date=${date}`);
      // 名称接口偶尔只回代码，这时沿用列表里的中文名
      const disp = (p.name && p.name !== code) ? p.name : (name || p.name);
      st.preview = { code, name: disp, date, payload: p };
      openIntraSheet(p, disp, date);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "预览加载失败");
    }
  }

  function intraNavStock(step) {
    const st = intraState();
    const list = intraList(st);
    if (!list.length) { toast("列表为空"); return; }
    const i = st.index + step;
    if (i < 0 || i >= list.length) {
      toast(step > 0 ? "已经是最后一只" : "已经是第一只");
      return;
    }
    const s = list[i];
    intraPreview(s.code, s.name, st.source, i);
  }

  function intraPreviewBar() {
    const st = intraState();
    const list = intraList(st);
    $("intraPrevStock").disabled = st.index <= 0;
    $("intraNextStock").disabled = st.index < 0 || st.index >= list.length - 1;
    const inWatch = st.preview &&
      st.watch.some((w) => w.code === st.preview.code);
    $("intraWatchAdd").textContent = inWatch ? "已自选" : "加自选";
    $("intraWatchAdd").disabled = !!inWatch;
    document.querySelectorAll("#intraViewMode button").forEach((b) =>
      b.classList.toggle("on", b.dataset.vm === st.viewMode));
    $("intraPreviewInfo").textContent =
      `${st.viewMode === "day" ? "日K（截至所选日期）" : "五分钟历史K线"} · ${
        st.index >= 0 ? `${st.index + 1}/${list.length}` : "未在列表中"}`;
  }

  async function intraSetView(vm) {
    const st = intraState();
    if (!st.preview || st.viewMode === vm) return;
    st.viewMode = vm;
    intraPreviewBar();
    $("ohlcBar").textContent = vm === "min5" ? "正在取五分钟K线…" : "正在取日K…";
    try {
      const p = await api(`/api/intra/kline?code=${st.preview.code}&mode=${vm
        }&date=${st.preview.date}`);
      st.preview.payload = p;
      S.chartMode = vm === "min5" ? "min5" : "day";
      if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
      S.chart.setOptions(chartOptions());
      if (vm === "min5") {
        S.chart.setIntraday(p);
        renderLegend([], null);
        $("ohlcBar").textContent = "五分钟历史K线（只读），点「开盘训练」开始交易";
      } else {
        S.chart.setData(p);
        renderLegend(p.mas || [], null);
        $("ohlcBar").textContent = "日K预览：点「开盘训练」开始五分钟交易";
      }
      S.chart.setMarkers([]);
      S.chart.setLevels(null);
    } catch (e) {
      st.viewMode = vm === "min5" ? "day" : "min5";
      intraPreviewBar();
      $("ohlcBar").textContent = e.message || "K线加载失败";
      if (!(e instanceof AuthError)) toast(e.message || "K线加载失败");
    }
  }

  async function intraWatchAdd() {
    const st = intraState();
    if (!st.preview) return;
    try {
      const r = await api("/api/intra/watch", {
        method: "POST",
        body: JSON.stringify({ action: "add", code: st.preview.code,
          name: st.preview.name, date: st.preview.date }),
      });
      st.watch = r.items || [];
      renderIntraWatch();
      intraPreviewBar();
      toast("已加入自选");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "加自选失败");
    }
  }

  function openIntraSheet(payload, name, date) {
    const st = intraState();
    $("chartSheet").classList.remove("hidden");
    S.current = { code: payload.code, name, date, source: "intra" };
    S.chartMode = "day";
    $("chartName").textContent = name;
    $("chartCode").textContent = `${payload.code} · ${date}`;
    $("ohlcBar").textContent = "日K预览：点「开盘训练」开始五分钟交易";
    $("revealInfo").textContent = "";
    if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
    S.chart.setOptions(chartOptions());
    S.chart.setData(payload);
    S.chart.setMarkers([]);
    S.chart.setLevels(null);
    renderLegend(payload.mas || [], null);
    document.getElementById("ratingBar")?.classList.add("hidden");
    document.getElementById("chartModes")?.classList.add("hidden");
    $("chartActions")?.classList.add("hidden");
    $("trainBar")?.classList.add("hidden");
    $("trainHud")?.classList.add("hidden");
    $("intraHud").classList.add("hidden");
    $("intraBar").classList.add("hidden");
    $("intraOrderBar").classList.add("hidden");
    $("intraPreviewBar").classList.remove("hidden");
    $("intraPreviewInfo").classList.remove("hidden");
    intraPreviewBar();
    requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
  }

  async function intraOpen() {
    const st = intraState();
    if (!st.preview) return;
    $("intraPreviewInfo").textContent = "正在开盘…";
    try {
      const r = await api("/api/intra/open", {
        method: "POST",
        body: JSON.stringify({
          code: st.preview.code, name: st.preview.name,
          date: st.preview.date,
        }),
      });
      st.session = r;
      $("intraPreviewBar").classList.add("hidden");
      $("intraPreviewInfo").classList.add("hidden");
      $("intraHud").classList.remove("hidden");
      intraRender();
      toast(`开盘 ${r.bars.length ? r.bars[0].t.slice(11) : ""}`);
    } catch (e) {
      $("intraPreviewInfo").textContent = e.message || "开盘失败，请换一只股票";
      if (!(e instanceof AuthError)) toast(e.message || "开盘失败");
    }
  }

  function intraPayload(sess) {
    const bars = sess.bars || [];
    return {
      mode: "min5", code: sess.code, name: sess.name,
      dates: bars.map((b) => b.t),
      open: bars.map((b) => b.o), high: bars.map((b) => b.h),
      low: bars.map((b) => b.l), close: bars.map((b) => b.c),
      volume: bars.map((b) => b.v),
      anchor_idx: bars.length - 1,
    };
  }

  function intraRender() {
    const st = intraState();
    const sess = st.session;
    if (!sess) return;
    const f = sess.figures || {};
    S.chartMode = "min5";
    if (!S.chart) S.chart = new KChart($("kline"), chartOptions());
    S.chart.setOptions(chartOptions());
    S.chart.setIntraday(intraPayload(sess));
    renderLegend([], null);
    const idxOf = {};
    (sess.bars || []).forEach((b, i) => { idxOf[b.t] = i; });
    const markers = (sess.trades || []).map((t) => (
      idxOf[t.t] == null ? null
        : { idx: idxOf[t.t], price: t.price, type: t.action }
    )).filter(Boolean);
    S.chart.setMarkers(markers);

    $("chartName").textContent = sess.name;
    $("chartCode").textContent = `${sess.code} · ${sess.date}`;
    const hold = f.holding
      ? `持仓 ${f.shares} 股 @${(f.pos || {}).price}`
      : "空仓";
    const pl = `${f.profit >= 0 ? "+" : ""}${f.profit}`;
    const ord = sess.order
      ? ` · ${sess.order.action === "sell" ? "卖出" : "买入"}挂单 ${
        sess.order.kind === "breakout" ? "突破" : "回调"} ${
        (+sess.order.price).toFixed(2)}`
      : "";
    $("intraHud").innerHTML =
      `<div class="th-row"><span>${f.day} ${f.time}</span>
        <span>${sess.status === "active" ? "进行中" : "已结束"}</span></div>
       <div class="th-row"><span>总资金 ${f.equity}</span>
        <span class="${f.profit >= 0 ? "up" : "down"}">${pl}</span></div>
       <div class="th-row"><span>${hold}</span>
        <span class="muted small">${f.reveal + 1}/${f.total}${ord}</span></div>`;

    $("intraBar").classList.toggle("hidden", sess.status !== "active");
    $("intraBuy").disabled = !!f.holding;
    $("intraSell").disabled = !f.holding || !f.can_sell;
    $("intraNext").disabled = sess.status !== "active";
    if (sess.status !== "active") {
      $("intraHud").classList.remove("hidden");
      $("ohlcBar").textContent = "本局已结束";
    } else {
      $("ohlcBar").textContent = f.can_sell
        ? "可卖出（T+1 已过）" : "买入当天不能卖，下一交易日可卖";
    }
    requestAnimationFrame(() => { if (S.chart) S.chart.resize(); });
  }

  async function intraStep(n = 1) {
    const st = intraState();
    if (!st.session || st.session.status !== "active") return;
    try {
      const r = await api("/api/intra/step", {
        method: "POST",
        body: JSON.stringify({ session_id: st.session.id, n }),
      });
      st.session = r.session;
      intraRender();
      (r.events || []).forEach((ev) => {
        toast(`${ev.note || "挂单成交"} @${ev.price}`);
      });
      if (st.session.status !== "active") intraFinish();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "推进失败");
    }
  }

  function intraAutoToggle() {
    const st = intraState();
    if (st.timer) {
      clearInterval(st.timer);
      st.timer = null;
      $("intraAuto").textContent = "自动";
      $("intraAuto").classList.remove("on");
      return;
    }
    $("intraAuto").textContent = "暂停";
    $("intraAuto").classList.add("on");
    st.busy = false;
    st.timer = setInterval(async () => {
      if (!st.session || st.session.status !== "active") {
        intraAutoToggle();
        return;
      }
      if (st.busy) return;       // 上一根还没回来，避免请求堆积
      st.busy = true;
      try {
        await intraStep(1);
      } finally {
        st.busy = false;
      }
    }, 900);
  }

  async function intraTrade(action) {
    const st = intraState();
    if (!st.session || st.session.status !== "active") return;
    try {
      const r = await api("/api/intra/trade", {
        method: "POST",
        body: JSON.stringify({ session_id: st.session.id, action }),
      });
      st.session = r.session;
      intraRender();
      toast(action === "buy"
        ? `买入 ${r.trade.price}，满仓`
        : `卖出 ${r.trade.price}，盈亏 ${r.trade.pnl}`);
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "交易失败");
    }
  }

  function intraOrderOpen() {
    const st = intraState();
    if (!st.session || st.session.status !== "active") return;
    const f = st.session.figures || {};
    st.orderEditing = true;
    st.orderAction = f.holding ? "sell" : "buy";
    st.orderType = "breakout";
    const last = +f.last || 0;
    st.orderPrice = +(last * (st.orderAction === "sell" ? 1.01 : 0.99)).toFixed(2);
    document.querySelectorAll("#intraOrderAction button").forEach((b) =>
      b.classList.toggle("on", b.dataset.act === st.orderAction));
    document.querySelectorAll("#intraOrderType button").forEach((b) =>
      b.classList.toggle("on", b.dataset.type === st.orderType));
    $("intraOrderDrop").classList.toggle("hidden", !st.session.order);
    $("intraOrderBar").classList.remove("hidden");
    intraOrderVal();
  }

  function intraOrderVal() {
    const st = intraState();
    $("intraOrderPrice").textContent = (+st.orderPrice).toFixed(2);
  }

  function intraOrderNudge(step) {
    const st = intraState();
    st.orderPrice = Math.max(0.01, +(+st.orderPrice + step).toFixed(2));
    intraOrderVal();
  }

  async function intraOrderSubmit() {
    const st = intraState();
    if (!st.session) return;
    try {
      const r = await api("/api/intra/order", {
        method: "POST",
        body: JSON.stringify({
          session_id: st.session.id, action: st.orderAction,
          type: st.orderType, price: +st.orderPrice,
        }),
      });
      st.session = r.session;
      st.orderEditing = false;
      $("intraOrderBar").classList.add("hidden");
      intraRender();
      toast("已挂单");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "挂单失败");
    }
  }

  async function intraOrderDrop() {
    const st = intraState();
    if (!st.session) return;
    try {
      const r = await api("/api/intra/order", {
        method: "POST",
        body: JSON.stringify({ session_id: st.session.id, clear: true }),
      });
      st.session = r.session;
      st.orderEditing = false;
      $("intraOrderBar").classList.add("hidden");
      intraRender();
      toast("已撤单");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "撤单失败");
    }
  }

  async function intraFinish() {
    const st = intraState();
    if (!st.session) return;
    if (st.timer) {
      clearInterval(st.timer);
      st.timer = null;
      $("intraAuto").textContent = "自动";
      $("intraAuto").classList.remove("on");
    }
    try {
      const r = await api("/api/intra/close", {
        method: "POST",
        body: JSON.stringify({ session_id: st.session.id }),
      });
      st.session = r.session;
      intraRender();
      const res = r.result || {};
      toast(`本局结束：${res.profit >= 0 ? "+" : ""}${res.profit}，` +
        `资金 ${res.equity}`);
      loadIntraHistory();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "结算失败");
    }
  }

  async function loadIntraHistory() {
    try {
      const r = await api("/api/intra/sessions?n=20");
      const items = r.items || [];
      $("intraHistory").innerHTML = items.length ? items.map((s) => {
        const res = s.result || {};
        const f = s.figures || {};
        return `<div class="list-item intra-hist" data-id="${s.id}">
          <div class="li-main"><b>${s.name}</b>
            <span class="muted small">${s.code} · ${s.date}</span></div>
          <div class="li-side muted small">${
            s.status === "active" ? "进行中" :
            `${res.profit >= 0 ? "+" : ""}${res.profit}`}</div>
        </div>`;
      }).join("") : '<div class="empty muted">还没有记录</div>';
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "记录加载失败");
    }
  }

  async function intraResume(sid) {
    try {
      const r = await api(`/api/intra/session?id=${sid}`);
      const st = intraState();
      st.session = r;
      st.preview = { code: r.code, name: r.name, date: r.date };
      $("chartSheet").classList.remove("hidden");
      S.current = { code: r.code, name: r.name, date: r.date, source: "intra" };
      document.getElementById("chartModes")?.classList.add("hidden");
      $("chartActions")?.classList.add("hidden");
      $("trainBar")?.classList.add("hidden");
      $("trainHud")?.classList.add("hidden");
      $("intraPreviewBar").classList.add("hidden");
      $("intraPreviewInfo").classList.add("hidden");
      $("intraHud").classList.remove("hidden");
      intraRender();
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "打开失败");
    }
  }


  // ---------------- 训练规则 ----------------
  function renderRules() {
    const editing = S.rules.editing;
    const loaded = S.rules.loaded;
    $("rulesText").textContent = S.rules.content || "";
    $("rulesText").classList.toggle("hidden", editing);
    $("rulesEdit").classList.toggle("hidden", !editing);
    $("btnRulesEdit").classList.toggle("hidden", editing || !loaded);
    $("btnRulesRetry").classList.toggle("hidden", editing || loaded);
    $("btnRulesCancel").classList.toggle("hidden", !editing);
    $("btnRulesSave").classList.toggle("hidden", !editing);
    $("btnRulesRead").classList.toggle("hidden", editing || !loaded);
    $("rulesMsg").textContent = editing
      ? "改完点保存，取消则放弃修改"
      : (loaded ? "阅读完请点击已阅读进入" : "规则加载失败，请重新加载");
  }

  async function openRules() {
    $("rulesView").classList.remove("hidden");
    S.rules.editing = false;
    try {
      const r = await api("/api/rules");
      S.rules.content = r.content || "";
      S.rules.loaded = true;
    } catch (e) {
      if (e instanceof AuthError) return;
      S.rules.loaded = false;
      S.rules.content = "";
    }
    $("rulesEdit").value = S.rules.content;
    renderRules();
  }

  async function saveRules() {
    const content = $("rulesEdit").value.trim();
    if (!content) { toast("规则内容不能为空"); return; }
    if (content.length > 20000) { toast("规则最多 20000 字"); return; }
    const btn = $("btnRulesSave");
    btn.disabled = true;
    try {
      const r = await api("/api/rules", {
        method: "POST",
        body: JSON.stringify({ content }),
      });
      S.rules.content = r.content || "";
      S.rules.loaded = true;
      S.rules.editing = false;
      renderRules();
      toast("规则已保存");
    } catch (e) {
      if (!(e instanceof AuthError)) toast(e.message || "保存失败");
    } finally {
      btn.disabled = false;
    }
  }

  function startEditRules() {
    S.rules.editing = true;
    $("rulesEdit").value = S.rules.content;
    renderRules();
    $("rulesEdit").focus();
  }

  function cancelEditRules() {
    S.rules.editing = false;
    renderRules();
  }

  function ackRules() {
    if (!S.rules.loaded) return;
    $("rulesView").classList.add("hidden");
    if ($("appView").classList.contains("hidden")) showApp();
    if (S.rules.pendingStart) {
      S.rules.pendingStart = false;
      startTraining();
    }
  }

  // ---------------- 绑定 ----------------
  function bind() {
    // 先绑导航，保证后续任何绑定异常都不会让底部标签失效
    [["tabScreen", "screen"], ["tabFav", "fav"], ["tabTrain", "train"],
     ["tabStats", "stats"], ["tabSettings", "settings"]].forEach(([id, name]) => {
      $(id)?.addEventListener("click", () => switchTab(name));
    });
    $("loginBtn").addEventListener("click", doLogin);
    $("pwdInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doLogin();
    });
    $("btnLogout").addEventListener("click", async () => {
      try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (e) { /* 忽略 */ }
      location.reload();
    });
    $("btnRulesOpen").addEventListener("click", () => {
      // 从设置等处打开只是查看规则，不触发开始训练
      S.rules.pendingStart = false;
      openRules();
    });
    $("btnRulesEdit").addEventListener("click", startEditRules);
    $("btnRulesSave").addEventListener("click", saveRules);
    $("btnRulesCancel").addEventListener("click", cancelEditRules);
    $("btnRulesRead").addEventListener("click", ackRules);
    $("btnRulesRetry").addEventListener("click", () => openRules());

    document.querySelectorAll("#dateMode button").forEach((b) => {
      b.addEventListener("click", () => setDateMode(b.dataset.mode));
    });
    $("dateStart").addEventListener("change", updateDateNote);
    $("dateEnd").addEventListener("change", updateDateNote);
    ["dateStart", "dateEnd"].forEach((id) => {
      const el = $(id);
      el.addEventListener("click", () => openDatePicker(el));
      el.addEventListener("focus", () => openDatePicker(el));
    });
    $("dpYear").addEventListener("change", (e) => { S.dp.viewY = +e.target.value; dpRenderGrid(); });
    $("dpMonth").addEventListener("change", (e) => { S.dp.viewM = +e.target.value; dpRenderGrid(); });
    $("dpGrid").addEventListener("click", (e) => {
      const c = e.target.closest(".dp-cell[data-d]");
      if (!c) return;
      S.dp.selY = S.dp.viewY; S.dp.selM = S.dp.viewM; S.dp.selD = +c.dataset.d;
      dpRenderGrid();
    });
    $("dpConfirm").addEventListener("click", dpConfirm);
    $("dpCancel").addEventListener("click", closeDatePicker);
    $("dpToday").addEventListener("click", dpToday);
    $("datePicker").addEventListener("click", (e) => {
      if (e.target === $("datePicker")) closeDatePicker();
    });
    $("poolSel").addEventListener("change", () => {
      const custom = $("poolSel").value === "custom";
      $("exclBox").classList.toggle("hidden", custom);
      $("codesInput").classList.toggle("hidden", !custom);
    });

    // ---- 双盲训练 ----
    $("trainPoolSel").addEventListener("change", syncTrainPoolUI);
    ["trainDateStart", "trainDateEnd"].forEach((id) => {
      const el = $(id);
      el.addEventListener("click", () => openDatePicker(el));
      el.addEventListener("focus", () => openDatePicker(el));
    });
    $("btnTrainStart").addEventListener("click", requestStartTraining);

    // ---- 五分钟训练 ----
    document.querySelectorAll("#trainMode button").forEach((b) => {
      b.addEventListener("click", () => setTrainMode(b.dataset.mode));
    });
    $("intraDate").addEventListener("click", () => openDatePicker($("intraDate")));
    $("intraDate").addEventListener("focus", () => openDatePicker($("intraDate")));
    $("intraPool").addEventListener("change", () => {
      const custom = $("intraPool").value === "custom";
      $("intraCodes").classList.toggle("hidden", !custom);
      $("intraExclBox").classList.toggle("hidden", custom);
    });
    $("intraListBtn").addEventListener("click", loadIntraStocks);
    $("intraFilter").addEventListener("input", renderIntraStocks);
    $("intraRefresh").addEventListener("click", async () => {
      await loadIntraDays();
      await loadIntraWatch();
      await loadIntraHistory();
    });
    $("intraWatchRefresh").addEventListener("click", loadIntraWatch);
    $("intraStocks").addEventListener("click", (e) => {
      const row = e.target.closest(".intra-stock");
      if (row) intraPreview(row.dataset.code, row.dataset.name,
        "stocks", Number(row.dataset.idx));
    });
    $("intraWatch").addEventListener("click", (e) => {
      const del = e.target.closest(".intra-watch-del");
      if (del) { intraWatchDel(del.dataset.code); return; }
      const row = e.target.closest(".intra-watch");
      if (row) intraPreview(row.dataset.code, row.dataset.name,
        "watch", Number(row.dataset.idx));
    });
    document.querySelectorAll("#intraViewMode button").forEach((b) => {
      b.addEventListener("click", () => intraSetView(b.dataset.vm));
    });
    $("intraWatchAdd").addEventListener("click", intraWatchAdd);
    $("intraPrevStock").addEventListener("click", () => intraNavStock(-1));
    $("intraNextStock").addEventListener("click", () => intraNavStock(1));
    $("intraHistory").addEventListener("click", (e) => {
      const row = e.target.closest(".intra-hist");
      if (row) intraResume(row.dataset.id);
    });
    $("intraOpen").addEventListener("click", intraOpen);
    $("intraBuy").addEventListener("click", () => intraTrade("buy"));
    $("intraSell").addEventListener("click", () => intraTrade("sell"));
    $("intraNext").addEventListener("click", () => intraStep(1));
    $("intraAuto").addEventListener("click", intraAutoToggle);
    $("intraOrderBtn").addEventListener("click", intraOrderOpen);
    $("intraOrderMinus").addEventListener("click", () => intraOrderNudge(-0.01));
    $("intraOrderPlus").addEventListener("click", () => intraOrderNudge(0.01));
    $("intraOrderPrice").addEventListener("click", () => {
      const st = intraState();
      const v = window.prompt("挂单价", (+st.orderPrice).toFixed(2));
      if (v == null) return;
      const n = Number(v);
      if (!(n > 0)) { toast("挂单价需大于 0"); return; }
      st.orderPrice = +n.toFixed(2);
      intraOrderVal();
    });
    $("intraOrderOk").addEventListener("click", intraOrderSubmit);
    $("intraOrderDrop").addEventListener("click", intraOrderDrop);
    $("intraOrderCancel").addEventListener("click", () => {
      intraState().orderEditing = false;
      $("intraOrderBar").classList.add("hidden");
    });
    document.querySelectorAll("#intraOrderAction button").forEach((b) => {
      b.addEventListener("click", () => {
        const st = intraState();
        st.orderAction = b.dataset.act;
        document.querySelectorAll("#intraOrderAction button").forEach((x) =>
          x.classList.toggle("on", x === b));
      });
    });
    document.querySelectorAll("#intraOrderType button").forEach((b) => {
      b.addEventListener("click", () => {
        const st = intraState();
        st.orderType = b.dataset.type;
        document.querySelectorAll("#intraOrderType button").forEach((x) =>
          x.classList.toggle("on", x === b));
      });
    });
    $("btnTrainCfgSave").addEventListener("click", () => saveTrainConfig(true));
    $("btnTrainCfgFold").addEventListener("click", () => {
      const hidden = $("trainCfgBody").classList.toggle("hidden");
      $("btnTrainCfgFold").textContent = hidden ? "展开" : "收起";
    });
    $("btnMetaOpts").addEventListener("click", openMetaOpts);
    $("metaOptsSave").addEventListener("click", saveMetaOpts);
    $("metaOptsCancel").addEventListener("click",
      () => $("metaOptsModal").classList.add("hidden"));
    $("btnCurveFold").addEventListener("click", () => {
      const hidden = $("curveBody").classList.toggle("hidden");
      $("btnCurveFold").textContent = hidden ? "展开" : "收起";
      if (!hidden) {
        if (S.train.curve) requestAnimationFrame(() => drawTrainCurve(S.train.curve));
        else loadTrainCurve().catch(() => {});
      }
    });
    $("btnTrainRefresh").addEventListener("click", () => loadTrainHistory().catch(() => {}));
    $("btnTrainReset").addEventListener("click", resetTrainCapital);
    $("histPrev").addEventListener("click", () => {
      S.train.histPage = (S.train.histPage || 1) - 1;
      renderTrainHistory();
    });
    $("histNext").addEventListener("click", () => {
      S.train.histPage = (S.train.histPage || 1) + 1;
      renderTrainHistory();
    });
    $("btnTrainEnd").addEventListener("click", trainEnd);
    $("trainBuy").addEventListener("click", trainBuy);
    $("trainSell").addEventListener("click", trainSell);
    $("trainNext").addEventListener("click", trainNext);
    $("trReview").addEventListener("click", trainReview);
    $("trQuit").addEventListener("click", trainQuit);
    $("trNext").addEventListener("click", trainNextRound);
    $("levelConfirm").addEventListener("click", () => { vib(20, $("levelConfirm")); confirmLevels(); });
    $("levelCancel").addEventListener("click", cancelLevelEdit);
    $("btnLevelEdit").addEventListener("click", openTrailEdit);
    $("btnOrder").addEventListener("click", () => { vib(12, $("btnOrder")); openOrderEdit(); });
    document.querySelectorAll("#orderType button").forEach((b) => {
      b.addEventListener("click", () => setOrderType(b.dataset.type));
    });
    $("ordCancel").addEventListener("click", cancelOrderEdit);
    $("ordDrop").addEventListener("click", dropOrder);
    $("ordOk").addEventListener("click", () => { vib(20, $("ordOk")); confirmOrder(); });
    $("metaOk").addEventListener("click", () => { vib(20, $("metaOk")); confirmBuyMeta(); });
    $("metaCancel").addEventListener("click", () => { vib(8, $("metaCancel")); closeBuyMeta(); });
    bindStepper("ordMinus", () => adjustOrder(-1));
    bindStepper("ordPlus", () => adjustOrder(1));
    $("curveSel").addEventListener("change", (e) => {
      S.train.curveSel = e.target.value;
      loadTrainCurve().catch(() => {});
    });
    window.addEventListener("resize", () => {
      if (S.train.curve) drawTrainCurve(S.train.curve);
    });
    bindStepper("takeMinus", () => adjustLevel("take", -1));
    bindStepper("takePlus", () => adjustLevel("take", 1));
    bindStepper("stopMinus", () => adjustLevel("stop", -1));
    bindStepper("stopPlus", () => adjustLevel("stop", 1));
    $("trainHistory").addEventListener("click", (e) => {
      const row = e.target.closest(".row[data-rid]");
      if (row) openTrainRound(row.dataset.rid);
    });
    $("trainNoteSave").addEventListener("click", saveTrainNote);
    $("trainNote").addEventListener("input", () => {
      const row = S.train.round;
      if (!row) return;
      const same = $("trainNote").value.trim() === (row.note || "");
      $("trainNoteState").textContent = same
        ? (row.note ? "已保存" : "最多 2000 字") : "未保存";
    });

    $("presetSel").addEventListener("change", onPresetSelected);
    $("btnAiFold").addEventListener("click", () => {
      const body = $("aiBody");
      const hidden = body.classList.toggle("hidden");
      $("btnAiFold").textContent = hidden ? "展开" : "收起";
    });
    $("btnCondFold").addEventListener("click", () => {
      const body = $("condBody");
      const hidden = body.classList.toggle("hidden");
      $("btnCondFold").textContent = hidden ? "展开" : "收起";
    });
    $("btnInterpret").addEventListener("click", onInterpret);
    $("btnGenerate").addEventListener("click", onGenerate);
    $("edDesc").addEventListener("input", () => {
      $("btnGenerate").disabled = !$("edDesc").value.trim() && !$("edInterpret").value.trim();
    });
    $("btnSaveCond").addEventListener("click", saveCondition);
    $("btnDelCond").addEventListener("click", deleteCondition);
    $("btnScan").addEventListener("click", () => startScreen(false));

    // 兼容旧页面：老版本 HTML 里这个按钮叫“批量”，新版叫“加收藏”，两者都指向全部收藏
    const favAllBtn = $("btnFavAll") || $("btnManageRes");
    if (favAllBtn) {
      favAllBtn.textContent = "加收藏";
      favAllBtn.addEventListener("click", favoriteAllResults);
    }
    $("resAll")?.addEventListener("change", () => {
      S.selRes.clear();
      if ($("resAll").checked) S.matches.forEach((_m, i) => S.selRes.add(i));
      renderResults();
    });
    $("btnFavSel")?.addEventListener("click", favoriteSelected);
    $("btnDelSel")?.addEventListener("click", removeSelectedResults);
    $("btnResInvert")?.addEventListener("click", invertResSelection);

    $("btnManageFav").addEventListener("click", toggleFavManage);
    document.querySelectorAll("#favViewMode button").forEach((b) => {
      b.addEventListener("click", () => setFavView(b.dataset.mode));
    });
    $("btnFolderPlan").addEventListener("click", openFolderPlan);
    $("btnNewFolder").addEventListener("click", newFolder);
    $("btnRenameFolder").addEventListener("click", renameFolder);
    $("btnDelFolder").addEventListener("click", deleteFolder);
    $("favAll").addEventListener("change", () => {
      S.selFav.clear();
      if ($("favAll").checked) {
        visibleFavItems().forEach(({ i }) => S.selFav.add(i));
      }
      renderFavList();
    });
    $("btnFavInvert").addEventListener("click", invertFavSelection);
    $("btnFavCopy").addEventListener("click", copySelectedFavorites);
    $("btnFavMove").addEventListener("click", moveSelectedFavorites);
    $("btnFavDel").addEventListener("click", deleteSelectedFavorites);

    $("btnStatsRefresh").addEventListener("click", refreshStatsSources);
    $("statsSource").addEventListener("change", updateStatsSample);
    $("btnStatsOrganize").addEventListener("click", () => startStats("organize"));
    $("btnStatsRun").addEventListener("click", () => startStats("run"));

    $("aiProvider").addEventListener("change", onAiProvider);
    $("btnSaveAi").addEventListener("click", saveAi);
    $("gradePattern")?.addEventListener("change", () => {
      syncGradeNewRow();
      const pat = currentGradePattern();
      if (pat) fillGradeForm(pat);
      else {
        $("gradeName").value = "";
        document.querySelectorAll("#gradeReqs input").forEach((inp) => {
          inp.value = "";
        });
        $("gradeNewPattern")?.focus();
      }
    });
    $("btnGradeSave")?.addEventListener("click", () => saveGrade(false));
    $("btnGradeDel")?.addEventListener("click", () => saveGrade(true));
    $("folderGrade")?.addEventListener("change", saveFolderGrade);
    $("critSel").addEventListener("change", onCritSelected);
    $("btnSaveCrit").addEventListener("click", saveCriteriaCurrent);
    $("btnCritAdd").addEventListener("click", addCriteriaTag);
    $("btnCritDel").addEventListener("click", delCriteriaTag);
    $("btnSaveApp").addEventListener("click", saveAppearance);
    $("btnResetApp").addEventListener("click", resetAppearance);
    $("btnExport").addEventListener("click", exportData);
    $("btnImport").addEventListener("click", importData);
    $("importFile").addEventListener("change", onImportFile);

    $("chartBack").addEventListener("click", closeChart);
    $("chartFav").addEventListener("click", favoriteCurrent);
    $("chartCond").addEventListener("click", () => usePattern(S.current && S.current.pattern));
    $("chartFit").addEventListener("click", () => {
      if (!S.chart) return;
      S.chart.fitAll();
      updateRevealInfo();
    });
    $("chartOverlay").addEventListener("change", onOverlayChanged);
    document.querySelectorAll("#chartModes button").forEach((b) => {
      b.addEventListener("click", () => onChartMode(b.dataset.mode));
    });
    // 兼容旧缓存页面：早期版本把“下一日”按钮误标成了 prev
    document.querySelectorAll('.chart-actions button[data-act="prev"]').forEach((b) => {
      if (b.textContent.trim() === "下一日") b.dataset.act = "next";
    });
    document.querySelectorAll(".chart-actions button[data-act]").forEach((b) => {
      b.addEventListener("click", () => {
        if (!S.chart) return;
        const act = b.dataset.act;
        if (act === "prev") { S.chart.prevDay(); updateRevealInfo(); }
        else if (act === "next") { S.chart.nextDay(); updateRevealInfo(); }
        else if (act === "prevstock") openPrevFromList();
        else if (act === "nextstock") openNextFromList();
        else { S.chart.reset(); updateRevealInfo(); }
      });
    });
    $("chartLandscape").addEventListener("click", toggleChartLandscape);
    $("chartPlan").addEventListener("click", openStockPlan);
    $("chartDelete").addEventListener("click", deleteCurrentFromSource);
    document.addEventListener("keydown", (e) => {
      if ($("chartSheet").classList.contains("hidden") || !S.chart) return;
      if (!$("chartConfirm").classList.contains("hidden")) {
        if (e.key === "Escape") $("chartConfirmCancel").click();
        return;
      }
      if (e.key === "ArrowLeft") { S.chart.prevDay(); updateRevealInfo(); }
      if (e.key === "ArrowRight") { S.chart.nextDay(); updateRevealInfo(); }
      if (e.key === "Escape") {
        if (S.chartMode !== "day") onChartMode("day");
        else closeChart();
      }
    });

    $("modalCancel").addEventListener("click", () => closeModal(null));
    $("modalOk").addEventListener("click", confirmModal);
    $("modal").addEventListener("click", (e) => {
      if (e.target === $("modal")) closeModal(null);
    });
    $("modalNew").addEventListener("keydown", (e) => {
      if (e.key === "Enter") confirmModal();
    });

    $("planClose").addEventListener("click", closePlanModal);
    $("planSave").addEventListener("click", savePlanModal);
    $("planCopy").addEventListener("click", copyPlanText);
    $("planShare").addEventListener("click", sharePlanText);
    $("planJson").addEventListener("click", downloadPlanJson);
    $("planModal").addEventListener("click", (e) => {
      if (e.target === $("planModal")) closePlanModal();
    });
    window.addEventListener("resize", () => { if (S.chart) S.chart.resize(); });
    window.addEventListener("orientationchange", () => {
      setTimeout(() => { if (S.chart) S.chart.resize(); }, 220);
    });
  }

  // ---------- 自定义日期选择器（手机原生控件改年要翻12个月，这里直接给年份下拉） ----------
  S.dp = { input: null, viewY: 0, viewM: 0, selY: 0, selM: 0, selD: 0 };

  function dpParse(v) {
    const m = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(v || "");
    if (m) return { y: +m[1], mo: +m[2], d: +m[3] };
    const t = S.meta && S.meta.today ? dpParse(S.meta.today) : null;
    if (t) return t;
    const n = new Date();
    return { y: n.getFullYear(), mo: n.getMonth() + 1, d: n.getDate() };
  }
  function dpFmt(y, mo, d) {
    return y + "-" + String(mo).padStart(2, "0") + "-" + String(d).padStart(2, "0");
  }
  function dpDaysInMonth(y, mo) { return new Date(y, mo, 0).getDate(); }

  function openDatePicker(input) {
    if (!$("datePicker").classList.contains("hidden") && S.dp.input === input) return;
    if (input.disabled) return;
    S.dp.input = input;
    const v = dpParse(input.value);
    S.dp.selY = v.y; S.dp.selM = v.mo; S.dp.selD = v.d;
    S.dp.viewY = v.y; S.dp.viewM = v.mo;
    const ys = $("dpYear"), ms = $("dpMonth");
    const nowY = new Date().getFullYear();
    ys.innerHTML = "";
    for (let y = nowY - 10; y <= nowY + 1; y++) {
      const o = document.createElement("option"); o.value = y; o.textContent = y + "年";
      if (y === S.dp.viewY) o.selected = true;
      ys.appendChild(o);
    }
    ms.innerHTML = "";
    for (let mo = 1; mo <= 12; mo++) {
      const o = document.createElement("option"); o.value = mo; o.textContent = mo + "月";
      if (mo === S.dp.viewM) o.selected = true;
      ms.appendChild(o);
    }
    $("dpTitle").textContent = input.id === "dateEnd" ? "选择结束日期" : "选择开始日期";
    dpRenderGrid();
    $("datePicker").classList.remove("hidden");
  }
  function closeDatePicker() { $("datePicker").classList.add("hidden"); S.dp.input = null; }
  function dpRenderGrid() {
    const { viewY, viewM, selY, selM, selD } = S.dp;
    const firstDow = new Date(viewY, viewM - 1, 1).getDay();
    const days = dpDaysInMonth(viewY, viewM);
    const now = new Date();
    const isToday = (d) => now.getFullYear() === viewY && now.getMonth() + 1 === viewM && now.getDate() === d;
    const isSel = (d) => viewY === selY && viewM === selM && d === selD;
    let html = "";
    for (let i = 0; i < firstDow; i++) html += '<span class="dp-cell empty"></span>';
    for (let d = 1; d <= days; d++) {
      const cls = ["dp-cell"];
      if (isSel(d)) cls.push("sel");
      else if (isToday(d)) cls.push("today");
      html += `<span class="${cls.join(" ")}" data-d="${d}">${d}</span>`;
    }
    $("dpGrid").innerHTML = html;
  }
  function dpConfirm() {
    const d = S.dp;
    if (d.input) {
      d.input.value = dpFmt(d.selY, d.selM, d.selD);
      d.input.dispatchEvent(new Event("change", { bubbles: true }));
    }
    closeDatePicker();
  }
  function dpToday() {
    const n = new Date();
    S.dp.selY = n.getFullYear(); S.dp.selM = n.getMonth() + 1; S.dp.selD = n.getDate();
    S.dp.viewY = S.dp.selY; S.dp.viewM = S.dp.selM;
    $("dpYear").value = S.dp.viewY; $("dpMonth").value = S.dp.viewM;
    dpRenderGrid();
  }

  async function init() {
    installBackGuard();
    bind();
    bindMetaPickers();
    $("dslText").value = JSON.stringify(DEFAULT_DSL, null, 2);
    $("condName").value = DEFAULT_DSL.name;
    try {
      await loadMeta();
      // 已登录直接进主页，规则在点「开始训练」时才显示
      showApp();
    } catch (e) {
      if (!(e instanceof AuthError)) showLogin("无法连接服务端");
    }
  }

  // ---- 返回键保护：误触返回 / 屏幕边缘侧滑不再直接退出到浏览器首页 ----
  let backArmedAt = 0;

  function closeOneOverlay() {
    // 有弹窗/浮层时，返回只关掉最上面那个
    const steps = [
      ["modal", () => closeModal(null)],
      ["planModal", () => closePlanModal()],
      ["datePicker", () => closeDatePicker()],
      ["metaOptsModal", () => $("metaOptsModal").classList.add("hidden")],
      ["trainResult", () => hideTrainResult()],
      ["chartConfirm", () => $("chartConfirmCancel").click()],
    ];
    for (const [id, close] of steps) {
      const el = $(id);
      if (!el || el.classList.contains("hidden")) continue;
      try { close(); } catch (e) { /* 忽略 */ }
      return true;
    }
    return false;
  }

  function pushBackGuard() {
    try { history.pushState({ klineGuard: 1 }, ""); } catch (e) { /* 忽略 */ }
  }

  function installBackGuard() {
    if (!window.history || !history.pushState) return;
    pushBackGuard();
    window.addEventListener("popstate", () => {
      if (closeOneOverlay()) { pushBackGuard(); return; }
      const now = Date.now();
      // 2 秒内连按两次返回才真正退出，避免滑动图表时误触直接离开
      if (now - backArmedAt < 2000) { backArmedAt = 0; return; }
      backArmedAt = now;
      pushBackGuard();
      toast("再按一次返回退出");
    });
  }

  window.addEventListener("error", (e) => {
    try { toast("脚本错误：" + (e.message || "未知错误")); } catch (_) { /* 忽略 */ }
  });

  document.addEventListener("DOMContentLoaded", init);

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
})();
