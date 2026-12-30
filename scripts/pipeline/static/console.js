const GROUPS = [
  { key: "pending", label: "待处理" },
  { key: "running", label: "处理中" },
  { key: "review", label: "待审核" },
  { key: "archive", label: "待归档" },
  { key: "done", label: "已完成" },
  { key: "failed", label: "失败/人工" },
];
const TAB_KEYS = new Set(["pending", "running", "review", "archive", "done", "failed"]);

const state = { group: "all", query: "", watchRoot: "", view: "queue", service: null,
                queuePaused: false,
                promptCategory: "", publicBaseUrl: "", promptFieldLabels: {},
                promptTemplates: [], promptTemplate: "", promptTemplateLoaded: "",
                promptSuggestion: null };
let toastTimer = null;
let settingsDirty = false;
const jobWatchers = {};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

/* ---------------- 设置卡片：折叠状态与摘要 ---------------- */

const CARD_STATE_KEY = "console.settings.cards";

function readCardState() {
  try {
    return JSON.parse(localStorage.getItem(CARD_STATE_KEY) || "{}") || {};
  } catch (err) {
    return {};
  }
}

function saveCardState(map) {
  try {
    localStorage.setItem(CARD_STATE_KEY, JSON.stringify(map));
  } catch (err) { /* 隐私模式下写不进去也不影响使用 */ }
}

function setCardOpen(card, open, persist) {
  card.classList.toggle("open", open);
  const head = card.querySelector(".card-head");
  if (head) head.setAttribute("aria-expanded", String(open));
  if (persist) {
    const map = readCardState();
    map[card.dataset.card] = open;
    saveCardState(map);
  }
}

function setChips(id, items) {
  const box = document.getElementById(id);
  if (!box) return;
  box.innerHTML = (items || []).filter(Boolean)
    .map((it) => `<span class="chip ${it.tone || ""}">${esc(it.text)}</span>`).join("");
}

function setChatChip(chatId) {
  setChips("sum-group", [{
    text: chatId ? chatId : "未配置群 ID",
    tone: chatId ? "ok" : "warn"
  }]);
}

const SIDE_FOLD_KEY = "console.side.folded";

function setupSideFold() {
  const side = document.querySelector(".side");
  const btn = document.getElementById("side-fold");
  if (!side || !btn) return;
  const narrow = window.matchMedia("(max-width: 900px)");
  const recall = () => {
    try { return localStorage.getItem(SIDE_FOLD_KEY); } catch (err) { return null; }
  };
  const apply = (folded) => {
    side.classList.toggle("folded", folded);
    btn.setAttribute("aria-expanded", String(!folded));
  };
  const stored = recall();
  // 手机上第一次打开默认收起，桌面保持常驻
  apply(stored === null ? narrow.matches : stored === "1");
  btn.addEventListener("click", () => {
    const folded = !side.classList.contains("folded");
    apply(folded);
    try { localStorage.setItem(SIDE_FOLD_KEY, folded ? "1" : "0"); } catch (err) { /* 隐私模式忽略 */ }
  });
  // 没手动设置过时跟着视口走
  narrow.addEventListener("change", (event) => {
    if (recall() === null) apply(event.matches);
  });
}

function setupCards() {
  const cards = [...document.querySelectorAll("#view-settings .card[data-card]")];
  if (!cards.length) return;
  const saved = readCardState();
  for (const card of cards) {
    const stored = saved[card.dataset.card];
    setCardOpen(card, stored === undefined ? card.dataset.open === "true" : !!stored, false);
    const head = card.querySelector(".card-head");
    if (!head) continue;
    head.addEventListener("click", (event) => {
      // 账号胶囊自己负责展开完整账号，不触发整张卡片折叠
      if (event.target.closest(".pill[data-full]")) return;
      setCardOpen(card, !card.classList.contains("open"), true);
      if (card.dataset.card === "doubao" && card.classList.contains("open")) {
        loadDoubaoSessions();
      }
    });
  }
  const toggle = document.getElementById("cards-toggle");
  if (toggle) {
    toggle.addEventListener("click", () => {
      const anyOpen = cards.some((card) => card.classList.contains("open"));
      for (const card of cards) setCardOpen(card, !anyOpen, true);
    });
  }
}

function toast(text, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = text;
  el.className = "toast show" + (isError ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 2600);
}

function relative(ts) {
  if (!ts) return "—";
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return Math.round(seconds / 60) + " 分钟前";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return `今天 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return `${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function api(path, options) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
}

function bindOpen(root) {
  root.querySelectorAll(".open").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api("/api/open", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: btn.dataset.dir })
        });
      } catch (err) { toast(err.message, true); }
    });
  });
}

/* ---------------- 队列 ---------------- */

let runningStarted = 0;

function fmtElapsed(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function tickElapsed() {
  if (!runningStarted) return;
  document.getElementById("running-elapsed").textContent =
    fmtElapsed(Date.now() / 1000 - runningStarted);
}
setInterval(tickElapsed, 1000);

function renderRunning(p) {
  const box = document.getElementById("running");
  if (!p) {
    runningStarted = 0;
    box.hidden = true;
    return;
  }
  runningStarted = Number(p.started_at) || 0;
  box.hidden = false;

  document.getElementById("running-product").textContent = p.product || "—";
  document.getElementById("running-stage").textContent = p.stage_label || p.stage || "处理中";

  const total = Number(p.total) || 0;
  const done = total > 0 ? Math.min(Number(p.done) || 0, total) : 0;
  const indeterminate = total <= 0;
  box.classList.toggle("indeterminate", indeterminate);
  document.getElementById("running-fill").style.width =
    indeterminate ? "" : `${Math.round(done / total * 100)}%`;
  document.getElementById("running-count").textContent = total > 0 ? `${done}/${total}` : "—";
  document.getElementById("running-current").textContent =
    p.current ? `当前：${p.current}` : "";
  tickElapsed();
}

function renderTopService(svc, queuePaused) {
  const dot = document.getElementById("svc-dot");
  const text = document.getElementById("svc-text");
  const resume = document.getElementById("svc-resume");
  if (resume) resume.hidden = !queuePaused;
  if (queuePaused) {
    dot.className = "dot warn";
    text.textContent = `队列已暂停 · 待处理 ${svc.queue ?? 0}`;
  } else if (svc.running) {
    dot.className = "dot ok live";
    text.textContent = svc.stopping
      ? "正在停止（当前款完成后）"
      : `运行中 · 队列 ${svc.queue ?? 0}`;
  } else {
    dot.className = "dot warn";
    text.textContent = svc.paused ? "已停止" : "未运行";
  }
}

function renderSummary(data) {
  state.summary = data;
  state.watchRoot = data.watch_root || "";
  document.getElementById("watch-root").textContent = data.watch_root || "—";
  renderRunning(data.running_progress || null);

  const svc = data.service || {};
  const paused = !!data.queue_paused;
  state.queuePaused = paused;
  renderTopService(svc, paused);
  const pausedBox = document.getElementById("queue-paused");
  if (pausedBox) {
    pausedBox.hidden = !paused;
    if (paused) {
      const pausedText = document.getElementById("queue-paused-text");
      if (pausedText) pausedText.textContent =
        ` 连续失败后已自动暂停，${svc.queue ?? 0} 款待处理；恢复后会继续处理。`;
    }
  }

  const clearInvalid = document.getElementById("clear-invalid");
  if (clearInvalid) {
    const invalid = Number(data.invalid_count) || 0;
    clearInvalid.hidden = invalid <= 0;
    clearInvalid.disabled = invalid <= 0;
    clearInvalid.textContent = invalid > 0 ? `清除失效款 (${invalid})` : "清除失效款";
  }

  const counts = Object.fromEntries((data.groups || []).map((g) => [g.key, g.count]));
  const roll = document.getElementById("roll");
  roll.innerHTML = GROUPS.map((g) => `
    <button data-group="${g.key}" aria-pressed="${state.group === g.key}">
      <span class="count num">${counts[g.key] ?? 0}</span>
      <span class="label">${g.label}</span>
    </button>`).join("");
  roll.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.group = state.group === btn.dataset.group ? "all" : btn.dataset.group;
      loadTasks().catch((err) => toast(err.message, true));
    });
  });
}

function renderTasks(items) {
  const body = document.getElementById("rows");
  const empty = document.getElementById("empty");
  body.innerHTML = items.map((t) => {
    const tagClass = TAB_KEYS.has(t.group) ? t.group : "history";
    const reason = t.reason
      ? `<span class="reason" title="${esc(t.reason)}">${esc(t.reason)}</span>`
      : '<span style="color:#cbd2dc">—</span>';
    const invalidTip = t.invalid ? "款目录或原始资料已被删除，请点击「清除失效款」移除该记录" : "";
    const invalidAttr = t.invalid ? ` disabled title="${esc(invalidTip)}"` : "";
    const retry = t.retryable
      ? `<button class="btn btn-primary btn-mini retry" data-id="${esc(t.task_id)}"${invalidAttr}>重试</button>`
      : "";
    const runNow = (t.status === "queued" || t.status === "retrying")
      ? `<button class="btn btn-primary btn-mini run-now" data-id="${esc(t.task_id)}" data-mode="resume"${t.invalid ? invalidAttr : ' title="保留已生成的图，只补没做完的部分"'}>继续处理</button>
         <button class="btn btn-ghost btn-mini run-now" data-id="${esc(t.task_id)}" data-mode="fresh"${t.invalid ? invalidAttr : ' title="清空本款中间产物，全部重新生成"'}>重新处理</button>`
      : "";
    const rerun = t.rerunnable
      ? `<button class="btn btn-primary btn-mini run-now" data-id="${esc(t.task_id)}" data-mode="fresh" data-rerun="1"${t.invalid ? invalidAttr : ' title="整款从头重新处理"'}>重新处理</button>`
      : "";
    return `<tr>
      <td class="product">${esc(t.product)}</td>
      <td><span class="tag ${tagClass}">${esc(t.status_label)}</span></td>
      <td class="when" title="${new Date(t.updated_at * 1000).toLocaleString("zh-CN")}">${relative(t.updated_at)}</td>
      <td>${reason}</td>
      <td><div class="row-actions">
        ${runNow}
        ${rerun}
        ${retry}
        <button class="btn btn-ghost btn-mini open" data-dir="${esc(t.dir)}"${invalidAttr}>目录</button>
      </div></td>
    </tr>`;
  }).join("");

  empty.style.display = items.length ? "none" : "block";

  body.querySelectorAll(".retry").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(btn.dataset.id)}/retry`, { method: "POST" });
        toast("已重新排队并开始处理");
        await refresh();
      } catch (err) {
        toast(err.message, true);
        btn.disabled = false;
      }
    });
  });
  body.querySelectorAll(".run-now").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rerun = btn.dataset.rerun === "1";
      const mode = btn.dataset.mode === "fresh" ? "fresh" : "resume";
      if (mode === "fresh") {
        const prompt = rerun
          ? "重新处理会清空本款已有的成品与中间产物并从头生成（旧成品移入 04_存档/重新运行）。确定继续？"
          : "重新处理会清空本款的全部中间产物与已生成的图，从头生成。确定继续？";
        if (!confirm(prompt)) return;
      }
      btn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(btn.dataset.id)}/run-now`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode })
        });
        toast(mode === "fresh" ? "已请求重新处理" : "已请求继续处理");
        await refresh();
      } catch (err) {
        toast(err.message, true);
        btn.disabled = false;
      }
    });
  });
  bindOpen(body);
}

async function loadTasks() {
  const q = encodeURIComponent(state.query.trim());
  const g = encodeURIComponent(state.group);
  const [summary, tasks] = await Promise.all([
    api("/api/summary"), api(`/api/tasks?group=${g}&q=${q}`)
  ]);
  renderSummary(summary);
  renderTasks(tasks.items || []);
  document.getElementById("stamp").textContent =
    "更新于 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
}

async function refresh() {
  try {
    await loadTasks();
  } catch (err) {
    document.getElementById("svc-text").textContent = "连接失败";
    document.getElementById("svc-dot").className = "dot error";
    throw err;
  }
}

/* ---------------- 成品总览 ---------------- */

const galleryPhotos = new Map();
const galleryLightbox = { shots: [], index: -1 };

function showGalleryShot(index) {
  const total = galleryLightbox.shots.length;
  if (!total) return;
  galleryLightbox.index = ((index % total) + total) % total;
  const cur = galleryLightbox.shots[galleryLightbox.index];
  const img = document.getElementById("gallery-lightbox-img");
  img.src = cur.url;
  img.alt = cur.caption || "";
  const count = total > 1 ? `（${galleryLightbox.index + 1}/${total}）` : "";
  document.getElementById("gallery-lightbox-cap").textContent = (cur.caption || "") + count;
  const single = total < 2;
  document.getElementById("gallery-lightbox-prev").hidden = single;
  document.getElementById("gallery-lightbox-next").hidden = single;
}

function openGalleryLightbox(shots, index) {
  if (!shots.length) return;
  galleryLightbox.shots = shots;
  showGalleryShot(index);
  document.getElementById("gallery-lightbox").classList.add("open");
}

function stepGalleryLightbox(delta) {
  if (galleryLightbox.index < 0) return;
  showGalleryShot(galleryLightbox.index + delta);
}

function closeGalleryLightbox() {
  const box = document.getElementById("gallery-lightbox");
  if (!box) return;
  box.classList.remove("open");
  document.getElementById("gallery-lightbox-img").src = "";
  galleryLightbox.shots = [];
  galleryLightbox.index = -1;
}

function renderGallery(data) {
  document.getElementById("gal-meta").textContent = data.total_products
    ? `${data.total_products} 款 · ${data.total_images} 张成品 · 点击图片看原图`
    : "0 款 · 还没有成品";

  const grid = document.getElementById("gallery-grid");
  const empty = document.getElementById("gal-empty");
  galleryPhotos.clear();
  if (!data.products.length) {
    grid.innerHTML = "";
    empty.hidden = false;
    return;
  }
  empty.hidden = true;

  grid.innerHTML = data.products.map((p, productIndex) => {
    const shots = [];
    const groupsHtml = p.groups.filter((g) => g.images.length).map((g, index) => `
      <div class="grp${index === 0 ? " primary" : ""}">
        <span class="gname">${esc(g.name)}</span>
        <div class="gimgs">${g.images.map((img) => {
          const shotIndex = shots.length;
          shots.push({
            url: img.url,
            caption: `${p.product} · ${g.name} · ${img.file}`
          });
          return `
          <a href="${esc(img.url)}" target="_blank" rel="noopener"
             data-gallery-product="${productIndex}" data-gallery-shot="${shotIndex}"
             title="${esc(g.name + " · " + img.file)}">
            <img src="${esc(img.thumb)}" alt="${esc(p.product + " " + g.name + " " + img.name)}"
                 loading="lazy" decoding="async">
          </a>`;
        }).join("")}</div>
      </div>`).join("");
    galleryPhotos.set(productIndex, shots);
    return `<article class="look">
      <header class="look-head">
        <b>${esc(p.product)}</b>
        <span class="look-meta">${p.count} 张 · ${relative(p.updated_at)}</span>
        <button class="btn btn-ghost btn-mini open" data-dir="${esc(p.dir)}">目录</button>
      </header>
      <div class="look-body">${groupsHtml}</div>
    </article>`;
  }).join("");

  bindOpen(grid);
}

async function loadGallery() {
  const grid = document.getElementById("gallery-grid");
  grid.innerHTML = `<div class="gallery-loading">正在读取成品…</div>`;
  const data = await api("/api/gallery?q=" + encodeURIComponent(state.query.trim()));
  renderGallery(data);
}

/* ---------------- 环境健康 ---------------- */

const DEP_INSTALL = {
  python: "python scripts/install_all.py",
  workspace: "python scripts/bootstrap.py",
  doubao: "npm install -g @bytedance/doubao-cli --registry=https://registry.npmjs.org/",
  feishu: "npx @larksuite/cli@latest install",
  node: "winget install OpenJS.NodeJS.LTS",
};
const DEP_LOGIN = { doubao: "doubao auth login", feishu: "lark-cli auth login" };

function depCard(c, open = false) {
  const level = c.ok ? "" : (c.required ? "bad" : "warn");
  const dot = c.ok ? "ok" : (c.required ? "error" : "warn");
  const mods = c.modules || [];
  const state = mods.length
    ? `${mods.filter((m) => m.ok).length}/${mods.length} 可用`
    : (c.ok && c.account ? c.account : c.detail);
  const full = c.account_full && c.account_full !== c.account ? c.account_full : "";
  const rows = [];
  if (!(c.modules || []).length) {
    rows.push(`<div class="dep-row"><span class="dep-k">状态</span><span class="dep-v">${esc(c.detail || "—")}</span></div>`);
  }
  if (full) {
    rows.push(`<div class="dep-row"><span class="dep-k">账号</span><span class="dep-v">${esc(full)}</span></div>`);
  }
  if (!c.ok && c.hint) {
    rows.push(`<div class="dep-row"><span class="dep-k">提示</span><span class="dep-v">${esc(c.hint)}</span></div>`);
  }
  const install = DEP_INSTALL[c.key];
  if (install) {
    rows.push(`<div class="dep-row"><span class="dep-k">安装</span><span class="dep-v"><code>${esc(install)}</code></span></div>`);
  }
  const login = DEP_LOGIN[c.key];
  if (login && !c.ok) {
    rows.push(`<div class="dep-row"><span class="dep-k">登录</span><span class="dep-v"><code>${esc(login)}</code></span></div>`);
  }
  const button = install
    ? `<button class="dep-install" type="button" data-env-install="1">一键安装 / 修复</button>` : "";
  const modules = (c.modules || []).length
    ? `<div class="dep-mods">${c.modules.map((m) =>
        `<span class="dep-mod"><span class="dot ${m.ok ? "ok" : "error"}"></span>${esc(m.name)}</span>`
      ).join("")}</div>` : "";
  return `<details class="dep ${level}" data-key="${esc(c.key || "")}" ${open ? "open" : ""}>
    <summary class="dep-head" title="${esc([c.label, full || c.detail].filter(Boolean).join(" · "))}">
      <span class="dot ${dot}"></span>
      <span class="dep-name">${esc(c.label)}</span>
      <span class="dep-state">${esc(state || "—")}</span>
      <svg class="dep-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor"
           stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="m6 9 6 6 6-6"></path></svg>
    </summary>
    <div class="dep-body">${modules}${rows.join("")}${button}</div>
  </details>`;
}

function renderHealth(data) {
  const list = document.getElementById("health-list");
  const openKeys = new Set(
    [...list.querySelectorAll("details[open]")].map((el) => el.dataset.key));
  list.innerHTML = (data.checks || []).map((c) => depCard(c, openKeys.has(c.key))).join("")
    || `<div class="dep"><div class="dep-head"><span class="dot"></span>
        <span class="dep-name">未返回</span><span class="dep-state">检查项为空</span></div></div>`;

  renderEnvChecks(data);
  const state = document.getElementById("env-state");
  if (state) {
    const failed = (data.checks || []).filter((c) => c.required && !c.ok).length;
    const warned = (data.checks || []).filter((c) => !c.required && !c.ok).length;
    state.textContent = failed ? `${failed} 项需要处理`
      : warned ? `${warned} 项建议检查` : "全部正常";
    state.className = "pill " + (failed ? "err" : warned ? "warn" : "ok");
    const foldSum = document.getElementById("side-fold-sum");
    if (foldSum) {
      const checks = data.checks || [];
      const okCount = checks.filter((c) => c.ok).length;
      foldSum.textContent = failed ? `${failed} 项需要处理`
        : warned ? `${warned} 项建议检查` : `${okCount}/${checks.length} 正常`;
    }
    // 全部正常时胶囊已表达结论，摘要不再重复，只列出有问题的检查项
    const issues = (data.checks || []).filter((c) => !c.ok);
    setChips("sum-env", issues.map((c) => ({
      text: c.label || c.key, tone: c.required ? "err" : "warn"
    })));
  }
}

function renderEnvChecks(data) {
  const box = document.getElementById("env-checks");
  if (!box) return;
  box.innerHTML = (data.checks || []).map((c) => {
    const level = c.ok ? "" : (c.required ? "bad" : "warn");
    const dot = c.ok ? "ok" : (c.required ? "error" : "warn");
    const detail = c.ok && c.account ? `账号 ${c.account_full || c.account}` : c.detail;
    const fix = !c.ok && c.fix ? `<code class="fix">${esc(c.fix)}</code>` : "";
    const hint = !c.ok && c.hint ? `<span>${esc(c.hint)}</span>` : "";
    return `<div class="env-check ${level}">
      <span class="dot ${dot}"></span>
      <div class="ec-body">
        <b>${esc(c.label)}</b>
        <span>${esc(detail || "—")}</span>
        ${hint}${fix}
      </div>
    </div>`;
  }).join("") || `<div class="env-check"><div class="ec-body"><b>未返回</b><span>检查项为空</span></div></div>`;
}

async function loadHealth(force = false) {
  try {
    const data = await api("/api/health" + (force ? "?refresh=1" : ""));
    renderHealth(data);
    renderAccountStatus(data);
  } catch (err) {
    document.getElementById("health-list").innerHTML =
      `<div class="dep bad"><div class="dep-head"><span class="dot error"></span>
       <span class="dep-name">检测失败</span><span class="dep-state">${esc(err.message)}</span></div></div>`;
  }
}

/* ---------------- 执行器 ---------------- */

function renderService(s) {
  state.service = s;
  renderTopService(s, !!state.queuePaused);

  const editing = ["svc-auto", "svc-win-start", "svc-win-end", "svc-scan"]
    .includes(document.activeElement && document.activeElement.id);
  if (!editing && !settingsDirty) {
    document.getElementById("svc-auto").checked = !!s.auto_enabled;
    document.getElementById("svc-win-start").value = (s.run_window || [])[0] || "";
    document.getElementById("svc-win-end").value = (s.run_window || [])[1] || "";
    document.getElementById("svc-scan").value = s.scan_seconds ?? 5;
  }

  const bits = [];
  if (s.pid) bits.push("PID " + s.pid);
  // 心跳只对「正在运行」有意义；停止后文件还在，直接显示会造成误解
  if (s.running && s.heartbeat_age != null) bits.push("心跳 " + s.heartbeat_age + "s 前");
  if (s.current) bits.push("当前 " + s.current);
  if (s.queue != null) bits.push("队列 " + s.queue);
  if (!s.in_window) bits.push("窗口外");
  if (s.paused) bits.push("手动暂停");
  if (s.manual_run) bits.push("手动运行");
  if (!s.auto_enabled) bits.push("自动关闭");
  const svcState = document.getElementById("svc-state");
  svcState.textContent = s.running ? (s.stopping ? "正在停止" : "运行中")
    : (s.paused ? "已停止" : "未运行");
  svcState.className = "pill " + (s.running && !s.stopping ? "ok" : "warn");
  document.getElementById("svc-meta").textContent =
    bits.length ? bits.join(" · ") : "空闲";

  const win = (s.run_window || []).join("–");
  setChips("sum-service", [
    { text: `自动处理 ${s.auto_enabled ? "开" : "关"}`, tone: s.auto_enabled ? "ok" : "" },
    { text: win ? `窗口 ${win}` : "窗口未设置" }
  ]);

  let note = s.auto_enabled
    ? "自动处理已打开：仅在运行窗口内自动启动/保持执行器。"
    : "自动处理关闭：控制台常驻，但不会自动开始跑图。";
  if (s.manual_run && !s.in_window) {
    note = "执行器已手动启动；当前在运行窗口外，点「立即处理」可跑一轮。";
  }
  if (s.stopping) {
    note = "停止请求已发出：当前款处理完成后执行器退出，不会中途强杀。";
  }
  document.getElementById("svc-note").textContent = note;

  // 按钮跟着状态走，避免运行中还能点「启动」这类无意义操作
  document.getElementById("svc-start").disabled = !!s.running;
  document.getElementById("svc-stop").disabled = !s.running;
  document.getElementById("svc-restart").disabled = !s.running;
}

async function loadService() {
  try {
    renderService(await api("/api/service"));
  } catch (err) {
    if (state.view === "settings") {
      const el = document.getElementById("svc-state");
      el.textContent = "服务状态不可用";
      el.className = "pill err";
      document.getElementById("svc-note").textContent = err.message;
    }
  }
}

async function serviceAction(path, body, okText) {
  try {
    const data = await api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    renderService(data);
    toast(okText || "已提交");
  } catch (err) {
    toast(err.message, true);
  }
}

async function resumeQueue() {
  try {
    await api("/api/service/resume-queue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    state.queuePaused = false;
    toast("队列已恢复");
    await Promise.all([refresh(), loadService()]);
  } catch (err) {
    toast(err.message, true);
  }
}

async function saveServiceSettings() {
  const start = document.getElementById("svc-win-start").value.trim();
  const end = document.getElementById("svc-win-end").value.trim();
  const scan = Number(document.getElementById("svc-scan").value);
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(start) || !/^([01]\d|2[0-3]):[0-5]\d$/.test(end)) {
    toast("运行窗口格式应为 HH:MM", true);
    return;
  }
  if (!Number.isInteger(scan) || scan < 1 || scan > 3600) {
    toast("扫描间隔应为 1–3600 秒", true);
    return;
  }
  try {
    const out = await api("/api/service/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        auto_enabled: document.getElementById("svc-auto").checked,
        run_window: [start, end],
        scan_seconds: scan
      })
    });
    toast(out.message || "已保存");
    settingsDirty = false;
    await loadService();
  } catch (err) {
    toast(err.message, true);
  }
}

/* ---------------- 账号与后台任务 ---------------- */

function renderAccountStatus(health) {
  const checks = Object.fromEntries((health.checks || []).map((c) => [c.key, c]));
  const entries = [["doubao", "doubao"], ["lark", "feishu"]];
  for (const [kind, key] of entries) {
    const el = document.getElementById(kind + "-status");
    if (!el) continue;
    const check = checks[key];
    if (!check) {
      el.textContent = "未检测";
      el.className = "pill";
      el.removeAttribute("data-full");
      el.removeAttribute("title");
      setChips("sum-" + kind, [{ text: "未检测" }]);
      continue;
    }
    const full = check.account_full || check.account || "";
    const account = check.account || "";
    const short = check.ok ? "已登录" : (check.detail || "未登录");
    const expanded = [check.ok ? "已登录" : "未登录", full ? `账号 ${full}` : ""]
      .filter(Boolean).join(" · ");
    const open = el.classList.contains("open");
    el.textContent = open && full ? expanded : short;
    el.dataset.short = short;
    el.className = "pill " + (check.ok ? "ok" : "err") + (open ? " open" : "");
    if (full) {
      el.dataset.full = expanded;
      el.title = `点击展开完整账号：${full}`;
    } else {
      el.removeAttribute("data-full");
      el.title = check.hint || check.detail || "";
    }
    setChips("sum-" + kind, [{
      text: check.ok ? (account ? "账号 " + account : "已登录")
        : (check.detail || "未登录"),
      tone: check.ok ? "ok" : "err"
    }]);
  }
}

function watchJob(jobId, out, done, qr) {
  if (jobWatchers[jobId]) clearInterval(jobWatchers[jobId]);
  const tick = async () => {
    try {
      const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
      out.textContent = job.output || "（暂无输出）";
      out.scrollTop = out.scrollHeight;
      if (qr) {
        if (job.qr) {
          qr.src = `/api/jobs/${encodeURIComponent(jobId)}/qr?t=${Date.now()}`;
          qr.parentElement.hidden = false;
        } else if (job.status !== "running") {
          qr.parentElement.hidden = true;
        }
      }
      if (job.status !== "running") {
        clearInterval(jobWatchers[jobId]);
        delete jobWatchers[jobId];
        toast(`后台任务${job.status === "succeeded" ? "完成" : "失败"}`,
              job.status !== "succeeded");
        if (done) done();
      }
    } catch (err) {
      clearInterval(jobWatchers[jobId]);
      delete jobWatchers[jobId];
      toast(err.message, true);
    }
  };
  tick();
  jobWatchers[jobId] = setInterval(tick, 1200);
}

async function runAccount(kind, action) {
  const out = document.getElementById(kind + "-output");
  const wrap = document.getElementById(kind + "-qr-wrap");
  const qr = document.getElementById(kind + "-qr");
  out.hidden = false;
  out.textContent = action === "login"
    ? "正在启动登录…若出现二维码，请用手机扫码。\n"
    : "正在启动…\n";
  if (wrap) wrap.hidden = true;
  try {
    const res = await api(`/api/accounts/${kind}/${action}`, { method: "POST" });
    // 飞书登录成功后会自动补建审核群并写回 chat_id，需要刷新设置才能看到
    const done = kind === "lark" && action === "login" ? loadSettings : () => loadHealth(true);
    watchJob(res.job_id, out, done, action === "login" ? qr : null);
  } catch (err) {
    out.textContent = err.message;
    toast(err.message, true);
  }
}

async function runEnvInstall(focus = true) {
  const out = document.getElementById("env-output");
  if (focus) {
    setView("settings");
    document.getElementById("card-env").scrollIntoView({ behavior: "smooth", block: "start" });
  }
  out.hidden = false;
  out.textContent = "正在安装依赖并补齐工作区…\n";
  try {
    const res = await api("/api/env/install", { method: "POST" });
    if (!focus) toast("已开始安装，进度见「系统设置 → 环境与依赖」");
    watchJob(res.job_id, out, () => loadHealth(true));
  } catch (err) {
    out.textContent = err.message;
    toast(err.message, true);
  }
}

function validChatId(value) {
  return /^oc_[A-Za-z0-9]{6,}$/.test(String(value || "").trim());
}

async function saveChatId() {
  const value = document.getElementById("chat-id").value.trim();
  const note = document.getElementById("chat-note");
  if (!validChatId(value)) {
    note.textContent = "chat_id 格式不对，应形如 oc_ 开头的群 ID";
    note.className = "hint err";
    return;
  }
  try {
    const out = await api("/api/settings/chat-id", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: value })
    });
    note.textContent = out.message || "已保存";
    note.className = "hint";
    setChatChip(value);
    toast(out.message || "已保存");
  } catch (err) {
    note.textContent = err.message;
    note.className = "hint err";
    toast(err.message, true);
  }
}

async function savePublicBase() {
  const input = document.getElementById("public-base-url");
  const value = input.value.trim();
  try {
    const out = await api("/api/settings/base-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ base_url: value })
    });
    input.value = value.replace(/\/+$/, "");
    state.publicBaseUrl = input.value;
    settingsDirty = false;
    toast(out.message || "已保存");
    await loadTunnel();
  } catch (err) {
    toast(err.message, true);
  }
}

async function testChatId() {
  const value = document.getElementById("chat-id").value.trim();
  const note = document.getElementById("chat-note");
  const out = document.getElementById("chat-output");
  if (!validChatId(value)) {
    note.textContent = "chat_id 格式不对，应形如 oc_ 开头的群 ID";
    note.className = "hint err";
    return;
  }
  out.hidden = false;
  out.textContent = "正在发送测试消息…\n";
  try {
    const res = await api("/api/settings/chat-id/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: value })
    });
    watchJob(res.job_id, out);
  } catch (err) {
    out.textContent = err.message;
    toast(err.message, true);
  }
}

/* ---------------- 逐图审核 ---------------- */

// 各分组的折叠状态：刷新列表时保持用户的选择，不把折叠的组又展开
const reviewCollapsed = { pending: false, archived: false, history: false };

const REVIEW_GROUPS = [
  { key: "pending", label: "待审核", note: "需人工通过或打回", test: (it) => !it.auto_archived },
  { key: "archived", label: "已完成·可复核", note: "成品已归档，有问题可打回", test: (it) => it.auto_archived },
];

function renderReviewGroup(key, label, note, items) {
  const collapsed = reviewCollapsed[key];
  const rows = items.map((it) => `
      <article class="review-item">
        <div class="rv-main">
          <b>${esc(it.product)}</b>
          <span>${esc(it.status_label)} · 第 ${it.round} 轮 · ${relative(it.updated_at)}</span>
        </div>
        <div class="rv-actions">
          ${it.pending && it.url
            ? `<button class="btn btn-ghost btn-mini rv-decide" data-id="${esc(it.task_id)}" data-act="retry" title="重试次数清零，只重跑未通过的图">继续重跑</button>
               <button class="btn btn-ghost btn-mini rv-decide" data-id="${esc(it.task_id)}" data-act="manual" title="转人工处理，不再自动重跑">人工接手</button>`
            : ""}
          ${it.url
            ? `<button class="btn btn-primary btn-mini rv-open" data-url="${esc(it.url)}" data-title="${esc(it.product)}">逐图审核</button>`
            : `<span class="muted">缺少审核链接</span>`}
        </div>
      </article>`).join("");
  return `<section class="review-group" aria-expanded="${!collapsed}">
    <button class="review-group-head" data-group="${key}" aria-expanded="${!collapsed}">
      <svg class="rv-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor"
           stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M9 6l6 6-6 6"></path>
      </svg>
      <b>${esc(label)}</b>
      <span class="rv-count num">${items.length} 款</span>
      <span class="rv-note">${esc(note)}</span>
    </button>
    <div class="review-group-body">${rows}</div>
  </section>`;
}

function renderReviewHistory(items) {
  const collapsed = reviewCollapsed.history;
  const rows = items.map((it) => `
      <article class="review-item">
        <div class="rv-main">
          <b>${esc(it.product)}</b>
          <span>${esc(it.decision_label)} · 第 ${it.round} 轮 · ${esc(it.status_label || "")} · ${relative(it.decided_at)}</span>
        </div>
        <div class="rv-actions">
          ${it.url
            ? `<button class="btn btn-ghost btn-mini rv-open" data-url="${esc(it.url)}" data-title="${esc(it.product)}">查看</button>`
            : `<span class="muted">缺少审核链接</span>`}
          ${it.can_reopen
            ? `<button class="btn btn-primary btn-mini rv-again" data-id="${esc(it.task_id)}" data-product="${esc(it.product)}">再次审核</button>`
            : ""}
        </div>
      </article>`).join("");
  return `<section class="review-group" aria-expanded="${!collapsed}">
    <button class="review-group-head" data-group="history" aria-expanded="${!collapsed}">
      <svg class="rv-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor"
           stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M9 6l6 6-6 6"></path>
      </svg>
      <b>审核历史</b>
      <span class="rv-count num">${items.length} 款</span>
      <span class="rv-note">已审核完成，可查看或再次审核</span>
    </button>
    <div class="review-group-body">${rows}</div>
  </section>`;
}

async function loadReviews() {
  const list = document.getElementById("review-list");
  const empty = document.getElementById("review-empty");
  const pick = document.getElementById("review-day");
  const day = pick.value;  // 空 = 最近 24 小时
  try {
    const data = await api(`/api/reviews${day ? `?day=${encodeURIComponent(day)}` : ""}`);
    const items = data.items || [];
    const history = data.history || [];
    // 日期下拉：最近 24 小时 + 每个还有待审核或审核历史款的批次（新日期在前）
    pick.innerHTML = `<option value="">最近 24 小时</option>` + (data.days || [])
      .map((d) => `<option value="${esc(d.date)}">${esc(d.date)}（${d.count} 款）</option>`)
      .join("");
    if (day && !Array.from(pick.options).some((o) => o.value === day)) {
      // 这一批已经全部决策完了，仍然保留选中项，免得下拉自己跳走
      pick.insertAdjacentHTML("beforeend",
        `<option value="${esc(day)}">${esc(day)}（无待决策）</option>`);
    }
    pick.value = day;
    const groups = REVIEW_GROUPS.filter((group) => items.some(group.test));
    list.innerHTML = groups
      .map((group) => renderReviewGroup(group.key, group.label, group.note,
                                         items.filter(group.test)))
      .join("") + (history.length ? renderReviewHistory(history) : "");
    // 打开逐图审核 iframe 时列表与空状态必须保持隐藏：提交后刷新列表不会把
    // 「没有待审核的款」叠到 iframe 上方，返回列表时再统一显示。
    const frameOpen = !document.getElementById("review-frame-wrap").hidden;
    list.hidden = frameOpen;
    empty.hidden = frameOpen || items.length + history.length > 0;
    list.querySelectorAll(".review-group-head").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.group;
        reviewCollapsed[key] = !reviewCollapsed[key];
        const expanded = String(!reviewCollapsed[key]);
        btn.setAttribute("aria-expanded", expanded);
        btn.closest(".review-group").setAttribute("aria-expanded", expanded);
      });
    });
    list.querySelectorAll(".rv-open").forEach((btn) => {
      btn.addEventListener("click", () => openReview(btn.dataset.url, btn.dataset.title));
    });
    list.querySelectorAll(".rv-again").forEach((btn) => {
      btn.addEventListener("click", () => reviewAgain(btn));
    });
    list.querySelectorAll(".rv-decide").forEach((btn) => {
      btn.addEventListener("click", () => reviewDecision(btn));
    });
  } catch (err) {
    list.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    list.hidden = !document.getElementById("review-frame-wrap").hidden;
    empty.hidden = true;
  }
}

async function reviewAgain(btn) {
  const product = btn.dataset.product || "";
  if (!confirm(`确定对「${product}」开启新一轮审核？`)) return;
  btn.disabled = true;
  try {
    const res = await api(`/api/tasks/${encodeURIComponent(btn.dataset.id)}/review-again`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    toast("已开启新一轮审核");
    openReview(res.url, product);
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
  }
}

async function reviewDecision(btn) {
  const act = btn.dataset.act;
  const what = act === "retry" ? "继续重跑" : "转人工接手";
  if (!confirm(`确定对这款执行「${what}」？`)) return;
  btn.disabled = true;
  try {
    await api(`/api/tasks/${encodeURIComponent(btn.dataset.id)}/review-decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: act })
    });
    toast(act === "retry" ? "已继续重跑" : "已转人工接手");
    await loadReviews();
    if (state.view === "queue") refresh().catch(() => {});
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
  }
}

function openReview(url, title) {
  document.getElementById("review-frame-wrap").hidden = false;
  document.getElementById("review-frame").src = url;
  document.getElementById("review-frame-title").textContent = title || "";
  document.getElementById("review-open").href = url;
  document.getElementById("review-list").hidden = true;
  document.getElementById("review-empty").hidden = true;
}

function closeReview() {
  document.getElementById("review-frame-wrap").hidden = true;
  document.getElementById("review-frame").src = "about:blank";
  document.getElementById("review-list").hidden = false;
  loadReviews();
}

/* ---------------- 豆包会话记录 ---------------- */

function fmtBytes(bytes) {
  let value = Number(bytes) || 0;
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  return `${i ? value.toFixed(1) : Math.round(value)} ${units[i]}`;
}

function renderDoubaoSessions(data) {
  const items = data.items || [];
  document.getElementById("doubao-session-count").textContent = data.count || 0;
  document.getElementById("doubao-session-size").textContent = fmtBytes(data.bytes || 0);
  const clear = document.getElementById("doubao-sessions-clear");
  if (clear) clear.disabled = !items.some((it) => !it.active);
  const list = document.getElementById("doubao-session-list");
  if (!items.length) {
    list.innerHTML = '<div class="session-empty">还没有记录；每处理一款会自动记录该款的豆包会话。</div>';
    return;
  }
  list.innerHTML = items.map((it) => `
    <div class="session-row">
      <span class="session-name">${esc(it.product || it.task_id)}</span>
      <span class="session-meta">${esc(it.status_label)} · ${it.count} 条 · ${fmtBytes(it.bytes)}</span>
      <button class="mini" data-session-clear="${esc(it.task_id)}"${it.active ? ' disabled title="执行器正在处理这款，结束后再清理"' : ""}>清理</button>
    </div>`).join("");
}

async function loadDoubaoSessions() {
  try {
    renderDoubaoSessions(await api("/api/doubao/sessions"));
  } catch (err) {
    const list = document.getElementById("doubao-session-list");
    if (list) list.innerHTML = `<div class="session-empty">读取失败：${esc(err.message)}</div>`;
  }
}

async function clearDoubaoSessions(payload) {
  const out = await api("/api/doubao/sessions/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });
  renderDoubaoSessions(out);
  toast(`已清理 ${out.deleted} 条会话`);
}

document.getElementById("doubao-sessions-refresh")?.addEventListener("click", () => {
  loadDoubaoSessions();
});
document.getElementById("doubao-sessions-clear")?.addEventListener("click", async () => {
  if (!confirm("清理全部已结束款的豆包会话？运行中的款不会动。")) return;
  try {
    await clearDoubaoSessions({ all: true });
  } catch (err) {
    toast(err.message, true);
  }
});
document.getElementById("doubao-session-list")?.addEventListener("click", async (event) => {
  const btn = event.target.closest("[data-session-clear]");
  if (!btn) return;
  if (!confirm("清理这一款的豆包会话记录？")) return;
  try {
    await clearDoubaoSessions({ task_id: btn.dataset.sessionClear });
  } catch (err) {
    toast(err.message, true);
  }
});

function renderTunnel(data) {
  const pill = document.getElementById("tunnel-state");
  const link = document.getElementById("tunnel-url");
  const note = document.getElementById("tunnel-note");
  const output = document.getElementById("tunnel-output");
  const shareUrl = data.access_url || "";
  const fixed = state.publicBaseUrl;
  // 固定域名已在上面输入框展示，隧道行只放临时隧道的分享链接
  const tunnelLink = fixed ? "" : shareUrl;
  if (data.running && data.url && (fixed || shareUrl)) {
    pill.textContent = "运行中";
    note.textContent = fixed
      ? "已配置固定域名；临时隧道仍在运行，可停止以免占用"
      : "临时隧道运行中；链接已带访问口令，可直接发给远程审核人";
  } else if (data.running) {
    // 后端还没给出带口令的链接（刚启动，或控制台进程还是旧代码）：先别把裸地址当分享链接
    pill.textContent = "启动中…";
    note.textContent = "正在获取公网地址；若一直停在这里，重启控制台后重试";
  } else if (!data.enabled) {
    pill.textContent = "已关闭";
    note.textContent = fixed
      ? "已配置固定域名，链接直接可用，不依赖临时隧道"
      : "推荐先填写固定域名；临时隧道仅作兜底，地址会变";
  } else {
    pill.textContent = "已停止";
    note.textContent = fixed
      ? "已配置固定域名，链接直接可用，不依赖临时隧道"
      : (data.detail || "未配置固定域名时可点「启动临时隧道」兜底");
  }
  link.hidden = !tunnelLink;
  link.closest(".row-ctl").hidden = !tunnelLink;
  if (tunnelLink) {
    link.href = tunnelLink;
    link.textContent = tunnelLink;
  }
  output.textContent = data.detail || "";
  output.hidden = !data.detail;

  setChips("sum-tunnel", [
    { text: fixed ? "固定域名 " + fixed : (shareUrl ? "临时隧道地址已生成" : "未配置固定域名"),
      tone: fixed ? "ok" : "" }
  ]);

  // 运行中不必再「启动」，停止后才需要「启动」
  document.getElementById("tunnel-start").disabled = !!data.running;
  document.getElementById("tunnel-stop").disabled = !data.running;
}

async function loadTunnel() {
  try {
    renderTunnel(await api("/api/tunnel"));
  } catch (err) {
    document.getElementById("tunnel-state").textContent = "不可用";
  }
}

function pollTunnel(left) {
  if (left <= 0) return;
  setTimeout(async () => {
    await loadTunnel();
    pollTunnel(left - 1);
  }, 2000);
}

async function tunnelAction(path, okText) {
  try {
    await api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    });
    toast(okText);
    await loadTunnel();
    pollTunnel(8);
  } catch (err) {
    toast(err.message, true);
  }
}

async function loadSettings() {
  try {
    const settings = await api("/api/settings");
    settingsDirty = false;
    document.getElementById("chat-id").value = settings.chat_id || "";
    state.publicBaseUrl = settings.public_base_url || "";
    document.getElementById("public-base-url").value = state.publicBaseUrl;
    setChatChip(settings.chat_id || "");
    await loadService();
    await loadTunnel();
    await loadHealth();
    fontOptions = Array.isArray(settings.watermark_fonts) ? settings.watermark_fonts : [];
    applyWatermark(settings.watermark || {});
    applySizeFont((settings.fonts || {}).size_chart || "");
    applyDetail(settings.detail || {});
    applyBrands(settings.brands || {});
    await loadPrompts(state.promptCategory);
    if (document.getElementById("card-doubao")?.classList.contains("open")) {
      await loadDoubaoSessions();
    }
    loadUpdateStatus().catch(() => {});
  } catch (err) {
    const el = document.getElementById("svc-state");
    el.textContent = "设置不可用";
    el.className = "pill err";
    toast(err.message, true);
  }
}

/* ---------------- 提示词 ---------------- */

const PROMPT_PLACEHOLDERS = {
  texture: "例：针织线圈走向与密度、罗纹宽度、菱格图案间距原样保留，不要磨平。",
  parts: "例：领型、门襟宽度、纽扣数量与位置、口袋位置保持不变。",
  shape: "例：肩线平直，左右袖长一致，下摆水平；宽松款保留松弛感。",
  forbid: "例：禁止改变领型与衣长；禁止增减印花、口袋。",
  extra: "其他补充要求，例如不要补画看不到的内衬。"
};

async function loadPrompts(category) {
  const query = category ? `?category=${encodeURIComponent(category)}` : "";
  applyPrompts(await api("/api/prompts" + query));
}

function applyPrompts(data) {
  state.promptCategory = data.category;
  const select = document.getElementById("prompt-category");
  select.innerHTML = (data.categories || [])
    .map((item) => `<option value="${esc(item.key)}">${esc(item.label)}</option>`).join("");
  select.value = data.category;

  const fields = data.fields || {};
  document.getElementById("prompt-fields").innerHTML = (data.field_labels || [])
    .map((field) => `
      <label class="prompt-field">
        <span>${esc(field.label)}</span>
        <textarea data-field="${esc(field.key)}" rows="3"
          placeholder="${esc(PROMPT_PLACEHOLDERS[field.key] || "")}">${esc(fields[field.key] || "")}</textarea>
      </label>`).join("");

  document.getElementById("prompt-preview").textContent = data.preview || "";
  state.promptFieldLabels = Object.fromEntries(
    (data.field_labels || []).map((field) => [field.key, field.label]));
  renderPromptReasons(data.reasons || []);
  renderPromptVersions(data.versions || []);
  renderPromptTemplates(data.templates || []);
  resetPromptSuggestion();
  const filled = (data.field_labels || [])
    .filter((field) => (fields[field.key] || "").trim()).length;
  setChips("sum-prompts", [{ text: `已填 ${filled}/5 段`, tone: filled ? "ok" : "warn" }]);
  const pill = document.getElementById("prompts-state");
  pill.textContent = "可编辑";
  pill.className = "pill ok";
  document.getElementById("prompt-note").textContent = "文件位置：" + (data.root || "");
}

function renderPromptReasons(items) {
  const box = document.getElementById("prompt-reasons");
  const list = document.getElementById("prompt-reason-list");
  if (!items.length) {
    box.hidden = true;
    list.innerHTML = "";
    return;
  }
  box.hidden = false;
  list.innerHTML = items.map((item) => `
    <div class="version-row">
      <div class="row-main"><span class="reason-text">${esc(item.reason)}</span></div>
      <span class="reason-count">${item.count} 次</span>
      <button class="btn btn-ghost btn-mini" data-reason="${esc(item.reason)}">写入</button>
    </div>`).join("");
}

function addReasonToExtra(reason) {
  const extra = document.querySelector('#prompt-fields [data-field="extra"]');
  if (!extra) return;
  const line = `- 避免出现：${reason}`;
  if (extra.value.includes(line)) {
    toast("补充说明里已经有这条");
    return;
  }
  const current = extra.value.trim();
  extra.value = current ? `${current}\n${line}` : line;
  extra.focus();
  toast("已写入补充说明，记得保存");
}

function renderPromptVersions(items) {
  const box = document.getElementById("prompt-versions");
  if (!items.length) {
    box.innerHTML = `<p class="hint">还没有历史版本；每次保存会自动留档，最多保留 6 份。</p>`;
    return;
  }
  box.innerHTML = `<h3>最近版本（最多 6 份）</h3>` + items.map((item) => `
    <div class="version-row">
      <div class="row-main">
        <b>${esc(item.label || "快照")}</b>
        <small>${esc(item.created_at || item.id)}</small>
      </div>
      <button class="btn btn-ghost btn-mini" data-restore="${esc(item.id)}">回滚</button>
    </div>`).join("");
}

async function savePrompts() {
  const fields = {};
  document.querySelectorAll("#prompt-fields [data-field]").forEach((el) => {
    fields[el.dataset.field] = el.value;
  });
  const category = document.getElementById("prompt-category").value;
  const btn = document.getElementById("prompt-save");
  btn.disabled = true;
  try {
    const out = await api("/api/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category, fields })
    });
    applyPrompts(out);
    toast(out.message || "提示词已保存");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function restorePrompt(version) {
  const category = document.getElementById("prompt-category").value;
  if (!confirm("回滚到这个版本？当前内容会先自动留档，之后还能回到现在这一版。")) return;
  try {
    const out = await api("/api/prompts/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version, category })
    });
    applyPrompts(out);
    toast(out.message || "已回滚");
  } catch (err) {
    toast(err.message, true);
  }
}

function renderPromptTemplates(items) {
  state.promptTemplates = items;
  const select = document.getElementById("prompt-template");
  const names = items.map((item) => item.name);
  const current = names.includes(state.promptTemplate) ? state.promptTemplate : (names[0] || "");
  select.innerHTML = items.map((item) =>
    `<option value="${esc(item.name)}">${esc(item.name)}（${esc(item.state_label)}）</option>`).join("");
  select.value = current;
  if (!current) {
    document.getElementById("prompt-template-state").textContent = "没有可管理的模板";
    return;
  }
  if (state.promptTemplateLoaded !== current) {
    loadPromptTemplate(current).catch((err) => toast(err.message, true));
  }
}

async function loadPromptTemplate(name) {
  if (!name) return;
  state.promptTemplate = name;
  const data = await api("/api/prompts/template?name=" + encodeURIComponent(name));
  state.promptTemplateLoaded = data.name;
  renderPromptTemplate(data);
}

function renderPromptTemplate(data) {
  document.getElementById("prompt-template").value = data.name;
  const stateEl = document.getElementById("prompt-template-state");
  stateEl.textContent = `${data.state_label}${data.baseline_known ? "" : "（旧工作区无基线）"}`;
  const diff = data.diff || "";
  document.getElementById("prompt-template-diff").textContent = diff || "与官方默认完全一致";
  document.getElementById("prompt-template-edit").value = data.local || "";
  const mergeBtn = document.getElementById("prompt-template-merge");
  mergeBtn.disabled = !data.merge_available || !(data.official_changed || data.state === "update");
  document.getElementById("prompt-template-restore").disabled = data.state === "same";
}

async function savePromptTemplate(action) {
  const name = document.getElementById("prompt-template").value;
  if (!name) return;
  const payload = { name, action, category: document.getElementById("prompt-category").value };
  if (action === "save") payload.content = document.getElementById("prompt-template-edit").value;
  if (action === "restore_official") {
    if (!confirm(`恢复 ${name} 为官方默认？本地内容会先自动留档。`)) return;
  }
  if (action === "merge") {
    if (!confirm(`把官方更新合并到 ${name}？本地修改会保留，操作前会自动留档。`)) return;
  }
  try {
    const out = await api("/api/prompts/template", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    applyPrompts(out);
    if (out.template) renderPromptTemplate(out.template);
    state.promptTemplateLoaded = name;
    toast(out.message || "已保存");
  } catch (err) {
    toast(err.message, true);
  }
}

function resetPromptSuggestion() {
  state.promptSuggestion = null;
  const box = document.getElementById("prompt-suggestion");
  if (box) box.hidden = true;
}

async function suggestPrompts() {
  const category = document.getElementById("prompt-category").value;
  const btn = document.getElementById("prompt-suggest");
  btn.disabled = true;
  try {
    const out = await api("/api/prompts/suggest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category })
    });
    state.promptSuggestion = out;
    const box = document.getElementById("prompt-suggestion");
    const fieldsBox = document.getElementById("prompt-suggestion-fields");
    document.getElementById("prompt-suggestion-summary").textContent = out.summary || "";
    const labels = state.promptFieldLabels || {};
    const entries = Object.entries(out.fields || {});
    fieldsBox.innerHTML = entries.map(([key, text]) => `
      <div class="suggestion-field">
        <b>${esc(labels[key] || key)}</b>
        <div>${esc(text)}</div>
      </div>`).join("");
    document.getElementById("prompt-suggestion-adopt").hidden = !out.suggested || !entries.length;
    box.hidden = false;
    if (!out.suggested) toast(out.summary || "暂无建议");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

function adoptSuggestion() {
  const fields = (state.promptSuggestion || {}).fields || {};
  const entries = Object.entries(fields);
  if (!entries.length) return;
  entries.forEach(([key, text]) => {
    const el = document.querySelector(`#prompt-fields [data-field="${key}"]`);
    if (el) el.value = text;
  });
  toast("已填入表单，请检查后点「保存提示词」");
}

/* ---------------- 水印与字体 ---------------- */

let fontOptions = [];
let detailSettings = { background: "#EFEFEF", padding_top: 10, padding_bottom: 10 };
let watermarkSettings = { text: "", font: "msyh.ttc" };
let sizeFontValue = "";

function fontLabel(value) {
  const found = fontOptions.find((item) => item.value === value);
  return found ? found.label : (value || "默认（系统字体）");
}

function renderDetailCardSummary() {
  const detail = detailSettings || {};
  const wmText = String((watermarkSettings || {}).text || "").trim();
  const bg = /^#[0-9a-fA-F]{6}$/.test(detail.background || "")
    ? detail.background.toUpperCase() : "#EFEFEF";
  const top = Number.isFinite(Number(detail.padding_top)) ? Number(detail.padding_top) : 10;
  const bottom = Number.isFinite(Number(detail.padding_bottom)) ? Number(detail.padding_bottom) : 10;
  setChips("sum-detail", [
    { text: wmText ? `水印：${wmText}` : "水印未启用", tone: wmText ? "ok" : "warn" },
    { text: `尺码图字体：${fontLabel(sizeFontValue)}`, tone: "ok" },
    { text: `背景 ${bg} · 留白 ${top}/${bottom}px`, tone: "ok" }
  ]);
  const pill = document.getElementById("dt-state");
  pill.textContent = "已保存";
  pill.className = "pill ok";
}

function renderWmFontSelect(font) {
  const value = String(font || "msyh.ttc");
  const select = document.getElementById("wm-font");
  const known = fontOptions.some((item) => item.value === value);
  select.innerHTML = fontOptions.map((item) =>
    `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join("") +
    (known ? "" : `<option value="__custom__">自定义字体…</option>`);
  select.value = known ? value : "__custom__";
  const custom = document.getElementById("wm-font-custom");
  custom.hidden = known;
  custom.value = known ? "" : value;
}

function renderSizeFontSelect(font) {
  sizeFontValue = String(font || "");
  const select = document.getElementById("size-font");
  const known = fontOptions.some((item) => item.value === sizeFontValue);
  select.innerHTML = `<option value="">默认（系统字体）</option>` +
    fontOptions.map((item) =>
      `<option value="${esc(item.value)}">${esc(item.label)}</option>`).join("") +
    (sizeFontValue && !known
      ? `<option value="${esc(sizeFontValue)}">${esc(sizeFontValue)}</option>` : "");
  select.value = sizeFontValue;
}

function applyDetail(dt) {
  dt = dt || {};
  const bg = /^#[0-9a-fA-F]{6}$/.test(dt.background || "")
    ? dt.background.toLowerCase() : "#efefef";
  const top = Number.isFinite(Number(dt.padding_top)) ? Number(dt.padding_top) : 10;
  const bottom = Number.isFinite(Number(dt.padding_bottom)) ? Number(dt.padding_bottom) : 10;
  detailSettings = { background: bg.toUpperCase(), padding_top: top, padding_bottom: bottom };

  document.getElementById("dt-bg").value = bg;
  document.getElementById("dt-pad-top").value = top;
  document.getElementById("dt-pad-bottom").value = bottom;
  renderDetailCardSummary();
}

function applyWatermark(wm) {
  wm = wm || {};
  const text = wm.text || "";
  const font = wm.font || "msyh.ttc";
  const size = Number.isFinite(Number(wm.size)) ? Number(wm.size) : 68;
  const color = /^#[0-9a-fA-F]{6}$/.test(wm.color || "") ? wm.color.toLowerCase() : "#ffffff";
  const percent = Math.max(0, Math.min(100, Math.round(
    (Number.isFinite(Number(wm.position_y)) ? Number(wm.position_y) : 0.5) * 100)));
  watermarkSettings = { ...wm, text, font, size, color, position_y: percent / 100 };

  document.getElementById("wm-text").value = text;
  document.getElementById("wm-size").value = size;
  document.getElementById("wm-color").value = color;
  document.getElementById("wm-position").value = percent;
  document.getElementById("wm-position-value").textContent = percent + "%";
  renderWmFontSelect(font);
  renderDetailCardSummary();
}

function applySizeFont(font) {
  renderSizeFontSelect(font);
  renderDetailCardSummary();
}

async function saveDetail() {
  const btn = document.getElementById("dt-save");
  btn.disabled = true;
  try {
    const out = await api("/api/settings/detail", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        background: document.getElementById("dt-bg").value,
        padding_top: document.getElementById("dt-pad-top").value.trim(),
        padding_bottom: document.getElementById("dt-pad-bottom").value.trim()
      })
    });
    settingsDirty = false;
    applyDetail(out.detail || {});
    toast(out.message || "细节图设置已保存");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function saveWatermark() {
  const select = document.getElementById("wm-font");
  const font = select.value === "__custom__"
    ? document.getElementById("wm-font-custom").value.trim()
    : select.value;
  const btn = document.getElementById("wm-save");
  btn.disabled = true;
  try {
    const out = await api("/api/settings/watermark", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: document.getElementById("wm-text").value,
        font,
        size: Number(document.getElementById("wm-size").value),
        color: document.getElementById("wm-color").value,
        position_y: Number(document.getElementById("wm-position").value) / 100
      })
    });
    settingsDirty = false;
    if (Array.isArray(out.watermark_fonts)) fontOptions = out.watermark_fonts;
    applyWatermark(out.watermark || {});
    toast(out.message || "水印设置已保存");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function saveSizeFont() {
  const btn = document.getElementById("size-font-save");
  btn.disabled = true;
  try {
    const out = await api("/api/settings/size-font", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ font: document.getElementById("size-font").value })
    });
    settingsDirty = false;
    applySizeFont(out.size_chart || "");
    toast(out.message || "尺码图字体已保存");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

function readFileAsDataURL(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取字体文件失败"));
    reader.readAsDataURL(file);
  });
}

async function uploadFont(file, target) {
  if (!file) return;
  const btn = document.getElementById(target === "wm-font" ? "wm-font-upload" : "size-font-upload");
  btn.disabled = true;
  try {
    const data = await readFileAsDataURL(file);
    const out = await api("/api/settings/fonts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: file.name, data })
    });
    if (Array.isArray(out.watermark_fonts)) fontOptions = out.watermark_fonts;
    if (target === "wm-font") {
      renderWmFontSelect((out.font || {}).value || "");
    } else {
      renderSizeFontSelect((out.font || {}).value || "");
    }
    settingsDirty = true;
    toast(`${out.message || "已添加字体"}，${target === "wm-font" ? "请点击保存水印设置" : "请点击保存尺码图字体"}`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- 品牌与商标 ---------------- */

let brandItems = [];
let brandDir = "";
let brandMaxLogos = 3;
let brandNewFiles = [];
let brandPending = null;

function brandLogoCount(item) {
  return Array.isArray(item.images) ? item.images.length : (item.has_image ? 1 : 0);
}

function applyBrands(data) {
  brandItems = Array.isArray(data.items) ? data.items : [];
  brandDir = data.dir || "";
  brandMaxLogos = Number(data.max_images) || 3;
  renderBrands();
  const withImage = brandItems.filter((item) => item.has_image).length;
  const totalLogos = brandItems.reduce((sum, item) => sum + brandLogoCount(item), 0);
  const chips = [
    { text: `${brandItems.length} 个品牌`, tone: brandItems.length ? "ok" : "warn" },
    { text: `${totalLogos} 张商标`, tone: totalLogos ? "ok" : "warn" }
  ];
  if (withImage < brandItems.length) {
    chips.push({ text: `${brandItems.length - withImage} 个待上传商标`, tone: "warn" });
  }
  setChips("sum-brands", chips);
  const pill = document.getElementById("brands-state");
  if (pill) {
    pill.textContent = "下一款生效";
    pill.className = "pill ok";
  }
  const dirLine = document.getElementById("brands-dir");
  if (dirLine) {
    dirLine.textContent = brandDir
      ? `商标库保存在工作区：${brandDir}；每个品牌最多 ${brandMaxLogos} 张商标，上传或替换后下一款自动生效，无需重启`
      : "";
  }
}

function renderBrands() {
  const list = document.getElementById("brand-list");
  if (!list) return;
  if (!brandItems.length) {
    list.innerHTML = '<p class="hint">暂无品牌，可在下方新增</p>';
    return;
  }
  list.innerHTML = brandItems.map((item) => {
    const existing = Array.isArray(item.images) ? item.images : [];
    const slots = [];
    for (let slot = 0; slot < brandMaxLogos; slot += 1) {
      const info = existing[slot];
      const hasImage = Boolean(info && info.has_image);
      const preview = hasImage
        ? `<img src="${esc(info.image_url)}" alt="${esc(item.name)} 商标 ${slot + 1}" loading="lazy">`
        : `<span class="brand-logo-empty">${slot === 0 ? "无商标" : "空位"}</span>`;
      slots.push(`
        <div class="brand-logo">
          <div class="brand-logo-frame">${preview}</div>
          <button class="brand-logo-btn" type="button"
                  data-brand-id="${esc(item.id)}" data-brand-slot="${slot}">${hasImage ? "替换" : "上传"}</button>
        </div>`);
    }
    const parts = [item.id];
    if (Array.isArray(item.aliases) && item.aliases.length) {
      parts.push(item.aliases.join("、"));
    }
    if (item.builtin) parts.push("内置");
    parts.push(`${existing.length}/${brandMaxLogos} 张商标`);
    if (!item.has_image) parts.push("暂按名称识别");
    return `
      <div class="brand-item">
        <div class="brand-logos">${slots.join("")}</div>
        <div class="brand-meta">
          <b>${esc(item.name)}</b>
          <small>${esc(parts.join(" · "))}</small>
        </div>
        <button class="btn btn-ghost btn-mini brand-delete" type="button"
                data-brand-delete="${esc(item.id)}">删除</button>
      </div>`;
  }).join("");
}

async function deleteBrand(brandId) {
  const item = brandItems.find((entry) => entry.id === brandId);
  const name = item ? item.name : brandId;
  if (!confirm(`确定删除品牌「${name}」及其全部商标图片？删除后下一款生效。`)) return;
  try {
    const out = await api("/api/settings/brands", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "delete", id: brandId })
    });
    applyBrands(out.brands || {});
    toast(out.message || "已删除品牌");
  } catch (err) {
    toast(err.message, true);
  }
}

function resetBrandForm() {
  brandNewFiles = [];
  const name = document.getElementById("brand-new-name");
  if (name) name.value = "";
  const file = document.getElementById("brand-new-file");
  if (file) file.value = "";
  const label = document.getElementById("brand-new-file-name");
  if (label) label.textContent = "未选择";
}

async function saveBrand() {
  const btn = document.getElementById("brand-add");
  const nameInput = document.getElementById("brand-new-name");
  const name = nameInput ? nameInput.value.trim() : "";
  if (!name) {
    toast("请填写品牌名称", true);
    if (nameInput) nameInput.focus();
    return;
  }
  btn.disabled = true;
  try {
    const body = { action: "add", name };
    const files = brandNewFiles.slice(0, brandMaxLogos);
    if (brandNewFiles.length > brandMaxLogos) {
      throw new Error(`每个品牌最多上传 ${brandMaxLogos} 张商标图片`);
    }
    if (files.length) {
      for (const file of files) {
        if (file.size > 8 * 1024 * 1024) {
          throw new Error("商标图片不能超过 8MB");
        }
      }
      body.images = await Promise.all(files.map((file) => readFileAsDataURL(file)));
    }
    const out = await api("/api/settings/brands", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    applyBrands(out.brands || {});
    resetBrandForm();
    toast(out.message || "已新增品牌");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function replaceBrandLogo(file, brandId, slot) {
  if (!file || !brandId) return;
  if (file.size > 8 * 1024 * 1024) {
    toast("商标图片不能超过 8MB", true);
    return;
  }
  try {
    const data = await readFileAsDataURL(file);
    const out = await api("/api/settings/brands", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "replace", id: brandId, slot, data })
    });
    applyBrands(out.brands || {});
    toast(out.message || "已保存商标图片");
  } catch (err) {
    toast(err.message, true);
  }
}

/* ---------------- 版本与更新 ---------------- */

const UPDATE_WORKING_PHASES = new Set(["downloading", "waiting", "applying", "restarting"]);
const UPDATE_PHASE_LABELS = {
  idle: "空闲", downloading: "下载中", waiting: "等待中",
  applying: "安装中", restarting: "重启中", failed: "失败"
};
const UPDATE_IDLE_MESSAGE =
  "更新会在当前款处理完成后自动重启；若更新失败会自动回滚。仅在通过启动控制台入口运行时可用。";
const UPDATE_AUTO_INTERVAL = 5 * 60 * 1000;
const UPDATE_AUTO_STAMP_KEY = "console.update.autoCheckAt";
const UPDATE_NOTIFIED_KEY = "console.update.notified";
const UPDATE_DISMISS_KEY = "console.update.dismissed";
let updatePollTimer = null;
let updateLatestInfo = null;
let updateInstallFlow = null;
let updateLastPhase = "";
let updateStatusDown = false;
let updateCurrentVersion = "";
let updateRepoUrl = "";
let updateAutoChecking = false;

function readStored(key) {
  try { return localStorage.getItem(key) || ""; } catch (err) { return ""; }
}

function writeStored(key, value) {
  try { localStorage.setItem(key, value); } catch (err) { /* 隐私模式忽略 */ }
}

function stopUpdatePoll() {
  if (updatePollTimer) {
    clearTimeout(updatePollTimer);
    updatePollTimer = null;
  }
}

function scheduleUpdatePoll(fn, delay = 1000) {
  stopUpdatePoll();
  updatePollTimer = setTimeout(fn, delay);
}

function fmtUpdateSize(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function fmtUpdateDate(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function setUpdateMessage(text, isError = false) {
  const el = document.getElementById("update-message");
  if (!el) return;
  el.textContent = text || "";
  el.className = "hint" + (isError ? " err" : "");
}

function renderUpdateButtons(phase) {
  const busy = UPDATE_WORKING_PHASES.has(phase) || !!updateInstallFlow;
  const check = document.getElementById("update-check");
  const install = document.getElementById("update-install");
  if (check) check.disabled = busy;
  if (install) {
    const available = !!(updateLatestInfo && updateLatestInfo.available && updateLatestInfo.latest);
    install.disabled = busy || !available;
    const label = document.getElementById("update-install-label");
    if (label) {
      label.textContent = available ? `更新到 v${updateLatestInfo.latest}` : "更新到新版本";
    }
  }
}

function summaryUpdate(current) {
  if (updateLatestInfo && updateLatestInfo.available && updateLatestInfo.latest) {
    setChips("sum-update", [{ text: `有新版本 v${updateLatestInfo.latest}`, tone: "warn" }]);
  } else {
    setChips("sum-update", current ? [{ text: `v${current}`, tone: "ok" }] : []);
  }
}

function renderUpdateRepo(repo, url) {
  updateRepoUrl = url || "";
  const link = document.getElementById("update-repo");
  const empty = document.getElementById("update-repo-empty");
  const top = document.getElementById("github-link");
  if (link) {
    link.hidden = !updateRepoUrl;
    if (updateRepoUrl) {
      link.href = updateRepoUrl;
      link.textContent = repo || updateRepoUrl;
    } else {
      link.removeAttribute("href");
    }
  }
  if (empty) empty.hidden = !!updateRepoUrl;
  if (top) {
    top.hidden = !updateRepoUrl;
    if (updateRepoUrl) {
      top.href = updateRepoUrl;
      top.title = repo ? `GitHub 仓库：${repo}` : "打开 GitHub 仓库";
    } else {
      top.removeAttribute("href");
    }
  }
}

function updateReleaseUrl(info) {
  if (!updateRepoUrl) return "";
  if (info && info.tag) {
    return `${updateRepoUrl}/releases/tag/${encodeURIComponent(info.tag)}`;
  }
  return `${updateRepoUrl}/releases`;
}

function renderUpdateBanner(info) {
  const banner = document.getElementById("update-banner");
  if (!banner) return;
  if (updateInstallFlow || !(info && info.available && info.latest)) {
    banner.hidden = true;
    return;
  }
  const version = info.latest;
  if (readStored(UPDATE_DISMISS_KEY) === version) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  const title = document.getElementById("update-banner-title");
  if (title) title.textContent = `发现新版本 v${version}`;
  const meta = [];
  const published = fmtUpdateDate(info.published_at);
  if (published) meta.push(`发布于 ${published}`);
  const size = fmtUpdateSize(info.size);
  if (size) meta.push(size);
  const text = document.getElementById("update-banner-text");
  if (text) {
    const current = updateCurrentVersion ? `当前 v${updateCurrentVersion}` : "";
    const detail = [current, ...meta].filter(Boolean).join("，");
    text.textContent = (detail ? `${detail}；` : "") + "可前往「系统设置 → 版本与更新」更新。";
  }
  const repoBtn = document.getElementById("update-banner-repo");
  if (repoBtn) {
    const url = updateReleaseUrl(info);
    repoBtn.hidden = !url;
    if (url) repoBtn.href = url;
  }
}

function updateAvailableMessage(info) {
  const metaParts = [];
  const published = fmtUpdateDate(info.published_at);
  if (published) metaParts.push(`发布于 ${published}`);
  const size = fmtUpdateSize(info.size);
  if (size) metaParts.push(size);
  const meta = metaParts.length ? `（${metaParts.join("，")}）` : "";
  return `发现新版本 v${info.latest}${meta}，点击「更新到 v${info.latest}」开始下载。`;
}

function applyUpdateLatest(info) {
  updateLatestInfo = info || null;
  const notes = document.getElementById("update-notes");
  if (notes) {
    const text = (info && info.notes) || "";
    notes.textContent = text;
    notes.hidden = !text;
  }
  if (info && info.current) updateCurrentVersion = info.current;
  const currentEl = document.getElementById("update-current");
  if (currentEl && updateCurrentVersion) currentEl.textContent = `当前 v${updateCurrentVersion}`;
  summaryUpdate(updateCurrentVersion);
  renderUpdateButtons(updateLastPhase || "idle");
  renderUpdateBanner(info);
}

function maybeNotifyUpdate(info) {
  if (!(info && info.available && info.latest)) return;
  if (readStored(UPDATE_NOTIFIED_KEY) === info.latest) return;
  writeStored(UPDATE_NOTIFIED_KEY, info.latest);
  toast(`发现新版本 v${info.latest}，可在「系统设置 → 版本与更新」更新`);
}

function renderUpdateLastResult(last) {
  if (!last || typeof last !== "object") {
    setUpdateMessage(UPDATE_IDLE_MESSAGE);
    return;
  }
  const version = last.version ? ` v${last.version}` : "";
  if (last.status === "failed") {
    if (last.rollback_ok === false) {
      const backup = last.backup ? `；请从备份恢复：${last.backup}` : "";
      const why = last.rollback_error ? `（${last.rollback_error}）` : "";
      setUpdateMessage(`上次更新${version} 失败：${last.error || "未知错误"}；自动回滚未完成${why}${backup}`, true);
    } else {
      setUpdateMessage(`上次更新${version} 失败：${last.error || "未知错误"}（已自动回滚）`, true);
    }
  } else {
    setUpdateMessage(`上次更新${version} 成功`);
  }
}

async function loadUpdateStatus() {
  let data;
  try {
    data = await api("/api/update/status");
  } catch (err) {
    if (updateInstallFlow) {
      updateInstallFlow.sawDown = true;
      setUpdateMessage("控制台正在重启更新…");
      scheduleUpdatePoll(() => watchUpdateRestart(updateInstallFlow), 1000);
      return;
    }
    if (UPDATE_WORKING_PHASES.has(updateLastPhase)) {
      updateStatusDown = true;
      setUpdateMessage("控制台正在重启更新…");
      scheduleUpdatePoll(loadUpdateStatus, 1000);
      return;
    }
    setUpdateMessage("读取更新状态失败：" + err.message, true);
    return;
  }

  const st = data.state || { phase: "idle" };
  const phase = st.phase || "idle";
  updateLastPhase = phase;
  const current = data.current_version || "";
  updateCurrentVersion = current;
  const currentEl = document.getElementById("update-current");
  if (currentEl) currentEl.textContent = current ? `当前 v${current}` : "未知";
  renderUpdateRepo(data.repo || "", data.repo_url || "");
  if (data.latest) {
    applyUpdateLatest(data.latest);
  } else {
    updateLatestInfo = null;
    const notes = document.getElementById("update-notes");
    if (notes) notes.hidden = true;
    renderUpdateBanner(null);
    summaryUpdate(current);
  }

  const pill = document.getElementById("update-state");
  if (pill) {
    pill.textContent = UPDATE_PHASE_LABELS[phase] || phase;
    pill.className = "pill " + (phase === "failed" ? "err"
      : (UPDATE_WORKING_PHASES.has(phase) ? "warn" : "ok"));
  }
  renderUpdateButtons(phase);

  if (updateInstallFlow) {
    if (phase === "restarting") {
      setUpdateMessage("控制台正在重启更新…");
      scheduleUpdatePoll(() => watchUpdateRestart(updateInstallFlow), 1000);
      return;
    }
    if (UPDATE_WORKING_PHASES.has(phase)) {
      setUpdateMessage(st.message || "正在更新…");
      scheduleUpdatePoll(loadUpdateStatus, 1000);
      return;
    }
    if (phase === "failed") {
      updateInstallFlow = null;
      stopUpdatePoll();
      renderUpdateButtons(phase);
      setUpdateMessage(st.message || `更新失败：${st.error || "未知错误"}`, true);
      return;
    }
    // 轮询跨过控制台重启，新实例已是空闲状态：刷新页面加载新版本资源
    updateInstallFlow = null;
    updateStatusDown = false;
    stopUpdatePoll();
    setUpdateMessage("更新完成，正在刷新页面…");
    location.reload();
    return;
  }

  if (updateStatusDown) {
    updateStatusDown = false;
    stopUpdatePoll();
    setUpdateMessage("控制台已恢复，正在刷新页面…");
    location.reload();
    return;
  }

  if (UPDATE_WORKING_PHASES.has(phase)) {
    setUpdateMessage(st.message || "正在更新…");
    scheduleUpdatePoll(loadUpdateStatus, 1000);
    return;
  }
  stopUpdatePoll();
  if (phase === "failed") {
    setUpdateMessage(st.message || `更新失败：${st.error || "未知错误"}`, true);
    return;
  }
  if (updateLatestInfo && updateLatestInfo.available && updateLatestInfo.latest) {
    setUpdateMessage(updateAvailableMessage(updateLatestInfo));
  } else {
    renderUpdateLastResult(data.last_result);
  }
}

async function watchUpdateRestart(flow) {
  if (!flow || updateInstallFlow !== flow) return;
  try {
    const info = await api("/api/console/info");
    if (!flow.oldBootId && !flow.sawDown && info.boot_id) {
      flow.oldBootId = info.boot_id;
    }
    const bootChanged = !!(flow.oldBootId && info.boot_id && info.boot_id !== flow.oldBootId);
    if (bootChanged || (!flow.oldBootId && flow.sawDown)) {
      updateInstallFlow = null;
      updateStatusDown = false;
      stopUpdatePoll();
      setUpdateMessage("更新完成，正在刷新页面…");
      location.reload();
      return;
    }
    if (flow.sawDown) {
      // 旧实例仍能响应（同一 boot_id），只是请求瞬时失败：回到更新状态轮询。
      flow.sawDown = false;
      loadUpdateStatus().catch(() => {});
      return;
    }
    scheduleUpdatePoll(() => watchUpdateRestart(flow), 1000);
  } catch (err) {
    flow.sawDown = true;
    scheduleUpdatePoll(() => watchUpdateRestart(flow), 1000);
  }
}

async function checkUpdate() {
  const btn = document.getElementById("update-check");
  if (btn) btn.disabled = true;
  setUpdateMessage("正在检查更新…");
  try {
    const out = await api("/api/update/check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    applyUpdateLatest(out);
    if (out.available) {
      writeStored(UPDATE_NOTIFIED_KEY, out.latest || "");
      setUpdateMessage(updateAvailableMessage(out));
      toast(`发现新版本 v${out.latest}`);
    } else {
      setUpdateMessage(`已是最新版本 v${out.latest || out.current || ""}`);
      toast("当前已是最新版本");
    }
  } catch (err) {
    applyUpdateLatest(null);
    setUpdateMessage("检查更新失败：" + err.message, true);
    toast(err.message, true);
  }
}

async function autoCheckUpdate() {
  if (updateAutoChecking || updateInstallFlow || UPDATE_WORKING_PHASES.has(updateLastPhase)) return;
  if (document.hidden) return;
  const now = Date.now();
  const last = Number(readStored(UPDATE_AUTO_STAMP_KEY) || 0);
  if (Number.isFinite(last) && now - last < UPDATE_AUTO_INTERVAL) return;
  updateAutoChecking = true;
  writeStored(UPDATE_AUTO_STAMP_KEY, String(now));
  try {
    const out = await api("/api/update/check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    applyUpdateLatest(out);
    if (out.available && out.latest) {
      maybeNotifyUpdate(out);
      setUpdateMessage(updateAvailableMessage(out));
    }
  } catch (err) {
    // 自动检查失败保持静默，避免网络不佳时反复打扰；手动点「检查更新」会显示错误。
  } finally {
    updateAutoChecking = false;
  }
}

async function installUpdate() {
  const info = updateLatestInfo;
  if (!info || !info.available || !info.latest) {
    toast("请先检查更新", true);
    return;
  }
  const version = info.latest;
  if (!confirm(`更新到 v${version}？会在当前款处理完成后自动重启控制台。`)) return;
  let oldBootId = "";
  try {
    const consoleInfo = await api("/api/console/info");
    oldBootId = consoleInfo.boot_id || "";
  } catch (err) { /* 记录不到旧 boot_id 时按恢复响应判断 */ }
  updateInstallFlow = { oldBootId, sawDown: false };
  const banner = document.getElementById("update-banner");
  if (banner) banner.hidden = true;
  renderUpdateButtons(updateLastPhase || "downloading");
  stopUpdatePoll();
  setUpdateMessage("正在开始下载更新…");
  try {
    const out = await api("/api/update/install", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version })
    });
    setUpdateMessage(out.message || "开始下载更新…");
    updateLastPhase = "downloading";
    renderUpdateButtons("downloading");
    scheduleUpdatePoll(loadUpdateStatus, 1000);
  } catch (err) {
    updateInstallFlow = null;
    updateStatusDown = false;
    renderUpdateButtons(updateLastPhase || "idle");
    renderUpdateBanner(updateLatestInfo);
    setUpdateMessage("无法开始更新：" + err.message, true);
    toast(err.message, true);
  }
}

/* ---------------- 交互 ---------------- */

function setView(view) {
  if (view !== "gallery") closeGalleryLightbox();
  state.view = view;
  for (const key of ["queue", "gallery", "review", "settings"]) {
    document.getElementById("view-" + key).hidden = view !== key;
    document.getElementById("view-" + key + "-btn")
      .setAttribute("aria-pressed", String(view === key));
  }
  if (view === "gallery") {
    loadGallery().catch((err) => toast(err.message, true));
  } else if (view === "review") {
    loadReviews();
  } else if (view === "settings") {
    loadSettings();
  } else {
    refresh().catch(() => {});
  }
}

async function refreshCurrent() {
  const btn = document.getElementById("refresh");
  const label = document.getElementById("refresh-text");
  if (btn.disabled) return;
  btn.disabled = true;
  label.textContent = "扫描中…";
  try {
    const res = await api("/api/scan", { method: "POST" });
    const parts = [];
    if (res.queued) parts.push(`新登记 ${res.queued} 款`);
    if (res.pending) parts.push(`${res.pending} 款资料还在写入`);
    if (res.failed) parts.push(`${res.failed} 款登记失败`);
    toast(parts.length ? parts.join("，") : "没有发现新商品");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    label.textContent = "刷新";
  }
  let task;
  if (state.view === "gallery") task = loadGallery();
  else if (state.view === "review") task = loadReviews();
  else if (state.view === "settings") task = loadSettings();
  else task = refresh();
  Promise.resolve(task).catch((err) => toast(err.message, true));
}

function onQuery(value) {
  state.query = value;
  const queueInput = document.getElementById("query");
  const galInput = document.getElementById("gal-query");
  if (queueInput.value !== value) queueInput.value = value;
  if (galInput.value !== value) galInput.value = value;
  if (state.view === "gallery") loadGallery().catch(() => {});
  else if (state.view === "queue") loadTasks().catch(() => {});
}

document.getElementById("view-queue-btn").addEventListener("click", () => setView("queue"));
document.getElementById("view-gallery-btn").addEventListener("click", () => setView("gallery"));
document.getElementById("view-review-btn").addEventListener("click", () => setView("review"));
document.getElementById("view-settings-btn").addEventListener("click", () => setView("settings"));
document.getElementById("refresh").addEventListener("click", refreshCurrent);
document.getElementById("clear-invalid")?.addEventListener("click", async (event) => {
  const btn = event.currentTarget;
  if (!confirm("将移除所有款目录或原始资料已被删除的失效款记录（只清理控制台记录，不会删除磁盘文件）。确定继续？")) return;
  btn.disabled = true;
  try {
    const res = await api("/api/tasks/clear-invalid", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    toast(`已清除 ${res.count || 0} 个失效款`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
  }
});
document.getElementById("health-refresh").addEventListener("click", () => loadHealth(true));
document.getElementById("query").addEventListener("input", (e) => onQuery(e.target.value));
document.getElementById("gal-query").addEventListener("input", (e) => onQuery(e.target.value));
document.getElementById("gallery-grid").addEventListener("click", (event) => {
  const link = event.target.closest("a[data-gallery-shot]");
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const shots = galleryPhotos.get(Number(link.dataset.galleryProduct)) || [];
  openGalleryLightbox(shots, Number(link.dataset.galleryShot));
});
document.getElementById("gallery-lightbox-close").addEventListener("click", closeGalleryLightbox);
document.getElementById("gallery-lightbox-prev").addEventListener("click", (event) => {
  event.stopPropagation();
  stepGalleryLightbox(-1);
});
document.getElementById("gallery-lightbox-next").addEventListener("click", (event) => {
  event.stopPropagation();
  stepGalleryLightbox(1);
});
document.getElementById("gallery-lightbox").addEventListener("click", (event) => {
  if (event.target.id === "gallery-lightbox") closeGalleryLightbox();
});
document.addEventListener("keydown", (event) => {
  if (!document.getElementById("gallery-lightbox").classList.contains("open")) return;
  if (event.key === "Escape") {
    closeGalleryLightbox();
    return;
  }
  if (event.key === "ArrowLeft") {
    event.preventDefault();
    stepGalleryLightbox(-1);
  } else if (event.key === "ArrowRight") {
    event.preventDefault();
    stepGalleryLightbox(1);
  }
});
document.getElementById("open-watch").addEventListener("click", async () => {
  try {
    await api("/api/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.watchRoot })
    });
  } catch (err) { toast(err.message, true); }
});

document.getElementById("review-refresh").addEventListener("click", () => loadReviews());
document.getElementById("review-day").addEventListener("change", () => loadReviews());
document.getElementById("review-back").addEventListener("click", closeReview);

document.getElementById("svc-save").addEventListener("click", saveServiceSettings);
document.getElementById("base-url-save").addEventListener("click", savePublicBase);
["svc-auto", "svc-win-start", "svc-win-end", "svc-scan", "public-base-url"].forEach((id) => {
  document.getElementById(id).addEventListener("input", () => { settingsDirty = true; });
  document.getElementById(id).addEventListener("change", () => { settingsDirty = true; });
});
document.getElementById("svc-start").addEventListener("click", () =>
  serviceAction("/api/service/start", {}, "已请求启动执行器"));
document.getElementById("svc-stop").addEventListener("click", () => {
  if (!confirm("停止执行器？当前款会处理完成后再退出。")) return;
  serviceAction("/api/service/stop", {}, "已请求停止（当前款完成后）");
});
document.getElementById("svc-restart").addEventListener("click", () => {
  if (!confirm("重启执行器？当前款会处理完成后再重启。")) return;
  serviceAction("/api/service/restart", {}, "已请求重启（当前款完成后）");
});
document.getElementById("svc-run-now").addEventListener("click", openRunNowModal);
document.getElementById("svc-resume").addEventListener("click", resumeQueue);
document.getElementById("queue-resume").addEventListener("click", resumeQueue);
document.getElementById("tunnel-start").addEventListener("click", () =>
  tunnelAction("/api/tunnel/start", "已请求启动临时隧道（兜底）"));
document.getElementById("tunnel-stop").addEventListener("click", () => {
  if (!confirm("停止临时隧道？当前临时公网地址会立即失效。")) return;
  tunnelAction("/api/tunnel/stop", "已请求停止临时隧道");
});
document.getElementById("run-now-cancel").addEventListener("click", closeRunNowModal);
document.getElementById("run-now-modal").addEventListener("click", (event) => {
  if (event.target.id === "run-now-modal") closeRunNowModal();
});
document.getElementById("run-now-confirm").addEventListener("click", confirmRunNow);

function openRunNowModal() {
  const items = (state.summary && state.summary.open_tasks) || [];
  const select = document.getElementById("run-now-select");
  select.innerHTML =
    `<option value="__all__">全部未完成（${items.length} 款）</option>` +
    items.map((it) => `<option value="${esc(it.task_id)}">${esc(it.product)} · ${esc(it.status_label)}</option>`).join("");
  document.getElementById("run-now-modal").classList.add("open");
}

function closeRunNowModal() {
  document.getElementById("run-now-modal").classList.remove("open");
}

async function confirmRunNow() {
  const value = document.getElementById("run-now-select").value;
  const btn = document.getElementById("run-now-confirm");
  btn.disabled = true;
  try {
    if (value === "__all__") {
      const out = await api("/api/tasks/run-all", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
      });
      toast(`已排队 ${out.count || 0} 款，执行器会依次处理`);
    } else {
      await api(`/api/tasks/${encodeURIComponent(value)}/run-now`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "resume" })
      });
      toast("已请求立即处理该款");
    }
    closeRunNowModal();
    loadTasks().catch((err) => toast(err.message, true));
  } catch (err) {
    toast(err.message || "请求失败", true);
  } finally {
    btn.disabled = false;
  }
}
document.getElementById("svc-force").addEventListener("click", () => {
  if (!confirm("强制停止会立即中断正在处理的款，可能留下未完成的暂存文件。确定继续？")) return;
  serviceAction("/api/service/stop", { force: true }, "已强制停止执行器");
});

document.querySelectorAll("[data-account]").forEach((btn) => {
  btn.addEventListener("click", () => runAccount(btn.dataset.account, btn.dataset.action));
});
document.addEventListener("click", (event) => {
  const pill = event.target.closest(".pill[data-full]");
  if (!pill) return;
  const open = pill.classList.toggle("open");
  pill.textContent = open ? pill.dataset.full : pill.dataset.short;
});
document.getElementById("chat-save").addEventListener("click", saveChatId);
document.getElementById("chat-test").addEventListener("click", testChatId);
document.getElementById("prompt-category").addEventListener("change", (event) => {
  loadPrompts(event.target.value).catch((err) => toast(err.message, true));
});
document.getElementById("prompt-save").addEventListener("click", savePrompts);
document.getElementById("prompt-reason-list").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-reason]");
  if (btn) addReasonToExtra(btn.dataset.reason);
});
document.getElementById("prompt-versions").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-restore]");
  if (btn) restorePrompt(btn.dataset.restore);
});
document.getElementById("prompt-template").addEventListener("change", (event) => {
  state.promptTemplate = event.target.value;
  loadPromptTemplate(event.target.value).catch((err) => toast(err.message, true));
});
document.getElementById("prompt-template-save").addEventListener("click", () => savePromptTemplate("save"));
document.getElementById("prompt-template-merge").addEventListener("click", () => savePromptTemplate("merge"));
document.getElementById("prompt-template-restore").addEventListener("click", () => savePromptTemplate("restore_official"));
document.getElementById("prompt-suggest").addEventListener("click", suggestPrompts);
document.getElementById("prompt-suggestion-adopt").addEventListener("click", adoptSuggestion);
document.getElementById("dt-save").addEventListener("click", saveDetail);
["dt-bg", "dt-pad-top", "dt-pad-bottom"].forEach((id) => {
  document.getElementById(id).addEventListener("input", () => { settingsDirty = true; });
  document.getElementById(id).addEventListener("change", () => { settingsDirty = true; });
});
document.getElementById("wm-save").addEventListener("click", saveWatermark);
document.getElementById("size-font-save").addEventListener("click", saveSizeFont);
["wm-text", "wm-size", "wm-color", "wm-font-custom"].forEach((id) => {
  document.getElementById(id).addEventListener("input", () => { settingsDirty = true; });
  document.getElementById(id).addEventListener("change", () => { settingsDirty = true; });
});
document.getElementById("wm-font").addEventListener("change", (event) => {
  const custom = document.getElementById("wm-font-custom");
  const isCustom = event.target.value === "__custom__";
  custom.hidden = !isCustom;
  if (isCustom) custom.focus();
  settingsDirty = true;
});
document.getElementById("wm-font-upload").addEventListener("click", () => {
  document.getElementById("wm-font-file").click();
});
document.getElementById("wm-font-file").addEventListener("change", (event) => {
  const file = event.target.files && event.target.files[0];
  uploadFont(file, "wm-font").finally(() => { event.target.value = ""; });
});
document.getElementById("size-font-upload").addEventListener("click", () => {
  document.getElementById("size-font-file").click();
});
document.getElementById("size-font-file").addEventListener("change", (event) => {
  const file = event.target.files && event.target.files[0];
  uploadFont(file, "size-font").finally(() => { event.target.value = ""; });
});
document.getElementById("size-font").addEventListener("change", () => { settingsDirty = true; });
document.getElementById("brand-new-pick").addEventListener("click", () => {
  document.getElementById("brand-new-file").click();
});
document.getElementById("brand-new-file").addEventListener("change", (event) => {
  let files = Array.from(event.target.files || []);
  if (files.length > brandMaxLogos) {
    toast(`每个品牌最多上传 ${brandMaxLogos} 张商标图片，已取前 ${brandMaxLogos} 张`, true);
    files = files.slice(0, brandMaxLogos);
  }
  brandNewFiles = files;
  const label = document.getElementById("brand-new-file-name");
  if (label) {
    label.textContent = files.length
      ? (files.length === 1 ? files[0].name : `已选 ${files.length} 张`)
      : "未选择";
  }
  event.target.value = "";
});
document.getElementById("brand-add").addEventListener("click", saveBrand);
document.getElementById("brand-list").addEventListener("click", (event) => {
  const del = event.target.closest("[data-brand-delete]");
  if (del) {
    deleteBrand(del.dataset.brandDelete || "");
    return;
  }
  const btn = event.target.closest("[data-brand-id][data-brand-slot]");
  if (!btn) return;
  brandPending = { id: btn.dataset.brandId || "", slot: Number(btn.dataset.brandSlot) || 0 };
  document.getElementById("brand-replace-file").click();
});
document.getElementById("brand-replace-file").addEventListener("change", (event) => {
  const file = event.target.files && event.target.files[0];
  const pending = brandPending;
  brandPending = null;
  if (!pending || !file) {
    event.target.value = "";
    return;
  }
  replaceBrandLogo(file, pending.id, pending.slot).finally(() => {
    event.target.value = "";
  });
});
document.getElementById("wm-position").addEventListener("input", (event) => {
  document.getElementById("wm-position-value").textContent = event.target.value + "%";
  settingsDirty = true;
});
document.getElementById("update-check").addEventListener("click", checkUpdate);
document.getElementById("update-install").addEventListener("click", installUpdate);
document.getElementById("update-banner-go").addEventListener("click", () => {
  setView("settings");
  const card = document.getElementById("card-update");
  if (card) {
    setCardOpen(card, true, true);
    card.scrollIntoView({ behavior: "smooth", block: "start" });
  }
});
document.getElementById("update-banner-dismiss").addEventListener("click", () => {
  if (updateLatestInfo && updateLatestInfo.latest) {
    writeStored(UPDATE_DISMISS_KEY, updateLatestInfo.latest);
  }
  renderUpdateBanner(updateLatestInfo);
});
document.getElementById("env-install").addEventListener("click", runEnvInstall);
document.getElementById("health-list").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-env-install]");
  if (btn) {
    event.preventDefault();
    runEnvInstall(false);
  }
});

setupSideFold();
setupCards();
refresh().catch(() => {});
loadHealth();
loadService();
loadUpdateStatus().catch(() => {});
autoCheckUpdate();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) autoCheckUpdate();
});
setInterval(() => { if (state.view === "queue") refresh().catch(() => {}); }, 3000);
setInterval(loadHealth, 30000);
setInterval(() => { loadService().catch(() => {}); }, 5000);
setInterval(autoCheckUpdate, 60 * 1000);
