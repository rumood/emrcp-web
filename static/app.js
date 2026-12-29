/* emrcp-web 控制台前端逻辑 */

let CFG = { qb: {}, prefs: {}, sites: [] };
let toastTimer = null;
let selectedDups = new Set();

function headers(extra) {
  return Object.assign({ "Content-Type": "application/json" }, extra || {});
}
async function api(path, opts = {}) {
  opts.headers = headers(opts.headers);
  try {
    const r = await fetch(path, opts);
    const j = await r.json();
    if (r.status === 401) {
      if (j.need_setup) { location.href = "/setup"; return j; }
      if (j.need_token || j.need_login) { location.href = "/login"; return j; }
    }
    return j;
  } catch (e) { return { ok: false, msg: String(e) }; }
}
function post(path, data = {}) {
  return api(path, { method: "POST", body: JSON.stringify(data) });
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg; el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(function () { el.classList.remove("show"); }, 2400);
}
function setMsg(id, text, kind) {
  const el = document.getElementById(id);
  el.textContent = text || "";
  el.className = "inline-msg" + (kind ? " " + kind : "");
}
function siteById(id) { return (CFG.sites || []).find(function (s) { return s._id === id; }); }

function readChecks(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return "";
  return Array.prototype.slice.call(el.querySelectorAll("input[type=checkbox]:checked"))
    .map(function (c) { return c.value; }).join(",");
}
function clearChecks(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  Array.prototype.slice.call(el.querySelectorAll("input[type=checkbox]"))
    .forEach(function (c) { c.checked = false; });
}
function setChecks(containerId, value) {
  const el = document.getElementById(containerId);
  if (!el) return;
  const wanted = String(value || "").split(",").map(function (x) { return x.trim(); });
  Array.prototype.slice.call(el.querySelectorAll("input[type=checkbox]"))
    .forEach(function (c) { c.checked = wanted.indexOf(c.value) !== -1; });
}

function siteFields(prefix, s) {
  return {
    name: document.getElementById(prefix + "Name").value.trim(),
    keywords: document.getElementById(prefix + "Keywords").value.trim(),
    hostname: document.getElementById(prefix + "Host").value.trim(),
    passkey: document.getElementById(prefix + "Passkey").value.trim(),
    cookie: document.getElementById(prefix + "Cookie").value.trim(),
    savepath: document.getElementById(prefix + "Path").value.trim(),
    dir_pattern: document.getElementById(prefix + "Pattern").value.trim(),
    filter_include: document.getElementById(prefix + "FInc").value.trim(),
    filter_include_mode: document.getElementById(prefix + "FIncMode").value,
    filter_exclude: document.getElementById(prefix + "FExc").value.trim(),
    filter_exclude_mode: document.getElementById(prefix + "FExcMode").value,
    filter_size_min: document.getElementById(prefix + "FMin").value.trim(),
    filter_size_max: document.getElementById(prefix + "FMax").value.trim(),
    filter_resolution: readChecks(prefix + "FRes"),
  };
}

function toggleArchiveCustom() {
  const mode = document.getElementById("archiveMode").value;
  document.getElementById("archiveCustomRow").style.display = mode === "custom" ? "" : "none";
}

function qbBasicPayload() {
  return {
    address: document.getElementById("qbUrl").value.trim(),
    username: document.getElementById("qbUser").value.trim(),
    password: document.getElementById("qbPass").value.trim(),
    tmdb_api_key: document.getElementById("tmdbKey").value.trim(),
  };
}
function qbDirsPayload() {
  return {
    download_base_path: document.getElementById("downloadRoot").value.trim(),
    metadata_save_path: document.getElementById("metaRoot").value.trim(),
  };
}
function qbCallbackPayload() {
  const am = document.getElementById("archiveMode").value;
  return {
    bdmv_mode: document.getElementById("bdmvMode").value,
    archive_dir: am === "custom" ? document.getElementById("archiveCustom").value.trim() : am,
  };
}

async function loadConfig() {
  CFG = await api("/api/config");
  document.getElementById("qbUrl").value = CFG.qb.address || "";
  document.getElementById("qbUser").value = CFG.qb.username || "";
  document.getElementById("qbPass").value = CFG.qb.password || "";
  document.getElementById("tmdbKey").value = CFG.qb.tmdb_api_key || "";
  document.getElementById("downloadRoot").value = CFG.qb.download_base_path || "";
  document.getElementById("metaRoot").value = CFG.qb.metadata_save_path || "";
  document.getElementById("bdmvMode").value = CFG.qb.bdmv_mode || "skip";
  const ad = CFG.qb.archive_dir || "";
  const am = document.getElementById("archiveMode");
  if (ad === "/home/boxbox/finish" || ad === "/home/boxbox/welldone") {
    am.value = ad;
  } else if (ad) {
    am.value = "custom";
    document.getElementById("archiveCustom").value = ad;
  } else {
    am.value = "";
  }
  toggleArchiveCustom();
  document.getElementById("intervalSec").value =
    (CFG.prefs && CFG.prefs.interval_sec !== undefined ? CFG.prefs.interval_sec : 5);
  renderSites();
  await refreshStatus();
}

function renderSites() {
  const grid = document.getElementById("siteGrid");
  const sites = CFG.sites || [];
  if (!sites.length) {
    grid.innerHTML = '<div class="empty">还没有配置站点，请在下方添加</div>';
    return;
  }
  grid.innerHTML = sites.map(function (s) {
    const filters = [];
    if (s.filter_include) filters.push("含:" + esc(s.filter_include) +
      "(" + (s.filter_include_mode === "and" ? "与" : "或") + ")");
    if (s.filter_exclude) filters.push("排:" + esc(s.filter_exclude) +
      "(" + (s.filter_exclude_mode === "and" ? "与" : "或") + ")");
    if (s.filter_size_min) filters.push("≥" + esc(s.filter_size_min) + "GB");
    if (s.filter_size_max) filters.push("≤" + esc(s.filter_size_max) + "GB");
    if (s.filter_resolution) filters.push("分辨率:" + esc(s.filter_resolution));
    const path = s.dir_pattern
      ? '命名模板 <b>' + esc(s.dir_pattern) + '</b>'
      : ((s.savepath || CFG.qb.download_base_path || "下载根目录") + '/{站点}_{ID}_{IMDb}');
    return '<div class="group-card">' +
      '<div class="group-head"><div class="group-name">' + esc(s.name) +
        ' <span class="site-domains">关键词: ' + esc(s.keywords) + '</span></div></div>' +
      '<div class="group-body">' +
        '<div class="rss-path">→ ' + path + '</div>' +
        (s.hostname ? '<div class="rss-tags"><span class="tag blue">hostname: ' + esc(s.hostname) + '</span></div>' : "") +
        (s.passkey ? '<div class="rss-tags"><span class="tag green">已配置 passkey</span></div>' : "") +
        (s.cookie
          ? '<div class="rss-tags"><span class="tag green">已配置详情页凭证</span></div>'
          : '<div class="rss-tags"><span class="tag gray">无凭证 · 可能被 Cloudflare 拦截</span></div>') +
        (filters.length ? '<div class="rss-tags"><span class="tag blue">过滤: ' + filters.join(" · ") + '</span></div>' : "") +
        '<div class="rss-actions">' +
          '<button class="btn btn-ghost btn-sm" onclick="openEdit(\'' + esc(s._id) + '\')">编辑</button>' +
          '<button class="btn btn-danger btn-sm" onclick="delSite(\'' + esc(s._id) + '\')">删除</button>' +
        '</div>' +
      '</div></div>';
  }).join("");
}

window.delSite = async function (sid) {
  if (!confirm("确定删除这个站点?")) return;
  await api("/api/site/" + sid, { method: "DELETE" });
  await loadConfig();
  toast("已删除站点");
};

window.openEdit = function (sid) {
  const s = siteById(sid);
  if (!s) return;
  document.getElementById("editSid").value = sid;
  document.getElementById("editName").value = s.name || "";
  document.getElementById("editKeywords").value = s.keywords || "";
  document.getElementById("editHost").value = s.hostname || "";
  document.getElementById("editPasskey").value = s.passkey || "";
  document.getElementById("editCookie").value = s.cookie || "";
  document.getElementById("editPath").value = s.savepath || "";
  document.getElementById("editPattern").value = s.dir_pattern || "";
  document.getElementById("editFInc").value = s.filter_include || "";
  document.getElementById("editFIncMode").value = s.filter_include_mode || "or";
  document.getElementById("editFExc").value = s.filter_exclude || "";
  document.getElementById("editFExcMode").value = s.filter_exclude_mode || "or";
  document.getElementById("editFMin").value = s.filter_size_min || "";
  document.getElementById("editFMax").value = s.filter_size_max || "";
  setChecks("editFRes", s.filter_resolution || "");
  document.getElementById("editMsg").textContent = "";
  document.getElementById("modal").style.display = "flex";
};
function closeModal() { document.getElementById("modal").style.display = "none"; }

function updateUrlCount() {
  const n = document.getElementById("urlText").value.split("\n")
    .filter(function (x) { const t = x.trim(); return t && t.toLowerCase().indexOf("http") === 0; }).length;
  document.getElementById("urlCount").textContent = n + " 个地址";
}

function renderFailedLinks(rs) {
  const card = document.getElementById("failedCard");
  const box = document.getElementById("failedText");
  const cnt = document.getElementById("failedCount");
  const failed = (rs || []).filter(function (r) { return r.status === "fail"; })
    .map(function (r) { return r.url; });
  const next = failed.join("\n");
  if (box.value !== next) {
    box.value = next;
    document.getElementById("failedMsg").textContent = "";
  }
  cnt.textContent = failed.length ? failed.length + " 个失败" : "";
  card.style.display = failed.length ? "" : "none";
}

async function refreshFailedArchive() {
  const d = await api("/api/failed");
  const urls = d.urls || [];
  document.getElementById("failedArchiveText").value = d.text || "";
  document.getElementById("failedArchiveCount").textContent = urls.length ? urls.length + " 条" : "";
}

async function refreshResults() {
  refreshFailedArchive();
  const d = await api("/api/results");
  const box = document.getElementById("resultBox");
  const rs = d.results || [];
  if (!rs.length) {
    selectedDups.clear();
    box.innerHTML = '<div class="muted">' + (d.submitting ? "处理中..." : "还没有提交记录") + '</div>';
    document.getElementById("resultSummary").textContent = "";
    renderFailedLinks([]);
    return;
  }
  selectedDups.clear();
  Array.prototype.slice.call(document.querySelectorAll(".dup-chk:checked"))
    .forEach(function (c) { selectedDups.add(c.value); });
  const labelMap = { ok: "成功", fail: "失败", skip: "跳过", filter: "过滤" };
  box.innerHTML = rs.map(function (r) {
    const st = (labelMap[r.status] || r.status);
    const isDup = r.status === "skip" && String(r.detail || "").indexOf("已推送过") !== -1;
    const meta = [r.imdb ? "IMDb: " + r.imdb : "", r.tags ? "tag: " + r.tags : "",
                  r.savepath ? r.savepath : ""].filter(Boolean).join(" · ");
    return '<div class="result-row">' +
      '<span class="result-tag ' + esc(r.status) + '">' + esc(st) + '</span>' +
      '<div class="result-main">' +
        (r.title ? '<div class="result-title">' + esc(r.title) + '</div>' : "") +
        (meta ? '<div class="result-meta">' + esc(meta) + '</div>' : "") +
        '<div class="result-detail">' + esc(r.detail) + '</div>' +
        '<div class="result-url">' + esc(r.url) + (r.site ? ' · ' + esc(r.site) : '') + '</div>' +
        (isDup ? '<label style="display:inline-flex;align-items:center;gap:4px;margin-top:4px;font-size:11px;color:var(--primary);cursor:pointer"><input type="checkbox" class="dup-chk" value="' + esc(r.url) + '"' + (selectedDups.has(r.url) ? " checked" : "") + '> 选中解除去重</label>' : '') +
      '</div></div>';
  }).join("");
  const ok = rs.filter(function (r) { return r.status === "ok"; }).length;
  document.getElementById("resultSummary").textContent =
    (d.submitting ? "处理中... " : "") + "成功 " + ok + "/" + rs.length;
  renderFailedLinks(rs);
}

async function refreshStatus() {
  const s = await api("/api/status");
  const badge = document.getElementById("statusBadge");
  if (s.submitting) {
    badge.textContent = "提交中"; badge.className = "badge busy";
  } else if (s.msg === "访问口令错误") {
    badge.textContent = "需要口令"; badge.className = "badge err";
  } else {
    badge.textContent = "就绪"; badge.className = "badge ok";
  }
  document.getElementById("statusMeta").textContent =
    (s.site_count || 0) + " 个站点 · 已推送 " + (s.seen_count || 0) + " 条";
  await refreshResults();
}

async function refreshLogs() {
  const d = await api("/api/logs");
  const box = document.getElementById("logBox");
  const logs = d.logs || [];
  if (!logs.length) { box.innerHTML = '<div class="muted">暂无日志</div>'; return; }
  box.innerHTML = logs.map(function (l) {
    return '<div class="log-row log-' + esc(l.level) + '">' +
      '<span class="log-time">' + esc(l.time) + '</span>' +
      '<span class="log-level">' + esc(l.level) + '</span>' +
      '<span class="log-msg">' + esc(l.msg) + '</span></div>';
  }).join("");
  box.scrollTop = box.scrollHeight;
}

window.addEventListener("DOMContentLoaded", async function () {
  document.querySelectorAll(".tab").forEach(function (btn) {
    btn.onclick = function () {
      document.querySelectorAll(".tab").forEach(function (b) { b.classList.remove("active"); });
      document.querySelectorAll(".panel").forEach(function (p) { p.classList.remove("active"); });
      btn.classList.add("active");
      document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
      if (btn.dataset.tab === "logs") refreshLogs();
      if (btn.dataset.tab === "submit") refreshResults();
    };
  });

  const txt = document.getElementById("urlText");
  txt.addEventListener("input", updateUrlCount);

  document.getElementById("btnClearText").onclick = function () {
    txt.value = ""; updateUrlCount();
  };
  document.getElementById("btnLoadLinks").onclick = async function () {
    const r = await api("/api/links-file");
    if (!r.ok) { setMsg("submitMsg", r.msg || "读取失败", "err"); return; }
    txt.value = r.text || ""; updateUrlCount();
    setMsg("submitMsg", "已导入 links.txt", "ok");
  };

  document.getElementById("btnCopyFailed").onclick = async function () {
    const v = document.getElementById("failedText").value;
    if (!v) return;
    try { await navigator.clipboard.writeText(v); }
    catch (e) {
      const box = document.getElementById("failedText");
      box.focus(); box.select(); document.execCommand("copy");
    }
    setMsg("failedMsg", "已复制", "ok");
  };
  document.getElementById("btnRefillFailed").onclick = function () {
    const v = document.getElementById("failedText").value;
    if (!v) return;
    txt.value = v; updateUrlCount();
    setMsg("failedMsg", "已填回地址框", "ok");
  };
  document.getElementById("btnCopyFailedArchive").onclick = async function () {
    const box = document.getElementById("failedArchiveText");
    const v = box.value;
    if (!v) return;
    try { await navigator.clipboard.writeText(v); }
    catch (e) { box.focus(); box.select(); document.execCommand("copy"); }
    setMsg("failedArchiveMsg", "已复制", "ok");
  };
  document.getElementById("btnRefillFailedArchive").onclick = function () {
    const v = document.getElementById("failedArchiveText").value;
    if (!v) return;
    txt.value = v; updateUrlCount();
    setMsg("failedArchiveMsg", "已填回地址框", "ok");
  };
  document.getElementById("btnClearFailedArchive").onclick = async function () {
    if (!confirm("确定清空失败链接归档?\n归档存于 emrcp_web_failed.txt，清空后不可恢复。")) return;
    const r = await post("/api/failed/clear");
    if (r.ok) { await refreshFailedArchive(); await refreshStatus(); }
    setMsg("failedArchiveMsg", r.ok ? "已清空归档" : "清空失败", r.ok ? "ok" : "err");
  };
  async function removeSelectedDups() {
    const urls = Array.prototype.slice.call(document.querySelectorAll(".dup-chk:checked"))
      .map(function (c) { return c.value; });
    if (!urls.length) { setMsg("seenMsg", "请先在结果中勾选重复条目", "err"); return null; }
    const r = await post("/api/seen/remove", { urls: urls });
    if (!r.ok) { setMsg("seenMsg", "操作失败", "err"); return null; }
    urls.forEach(function (u) { selectedDups.delete(u); });
    return { urls: urls, removed: r.removed };
  }
  document.getElementById("btnRemoveSelectedDup").onclick = async function () {
    const d = await removeSelectedDups();
    if (!d) return;
    setMsg("seenMsg", "已解除 " + d.removed + " 条去重", "ok");
    await refreshStatus();
  };
  document.getElementById("btnRemoveDupRefill").onclick = async function () {
    const d = await removeSelectedDups();
    if (!d) return;
    txt.value = d.urls.join("\n"); updateUrlCount();
    setMsg("seenMsg", "已解除 " + d.removed + " 条并填回地址框", "ok");
    await refreshStatus();
  };

  document.getElementById("btnSubmit").onclick = async function () {
    const btn = this;
    btn.disabled = true; btn.textContent = "提交中...";
    setMsg("submitMsg", "", "");
    const r = await post("/api/submit", { text: txt.value });
    if (!r.ok) {
      setMsg("submitMsg", r.msg || "提交失败", "err");
      btn.disabled = false; btn.textContent = "开始提交";
      return;
    }
    toast("已开始提交");
    selectedDups.clear();
    setTimeout(async function () {
      btn.disabled = false; btn.textContent = "开始提交";
      await refreshResults(); await refreshStatus(); await refreshLogs();
    }, 2500);
  };

  document.getElementById("btnAddSite").onclick = async function () {
    const d = siteFields("s");
    if (!d.name || !d.keywords) { setMsg("siteMsg", "站点名称与关键词必填", "err"); return; }
    const r = await post("/api/site", d);
    if (r.ok) {
      ["sName", "sKeywords", "sHost", "sPasskey", "sCookie", "sPath", "sPattern",
       "sFInc", "sFExc", "sFMin", "sFMax"].forEach(function (id) { document.getElementById(id).value = ""; });
      clearChecks("sFRes");
      setMsg("siteMsg", "", "");
      await loadConfig();
      toast("站点已添加");
    } else {
      setMsg("siteMsg", r.msg || "添加失败", "err");
    }
  };

  document.getElementById("modalClose").onclick = closeModal;
  document.getElementById("modalCancel").onclick = closeModal;
  document.getElementById("modalSave").onclick = async function () {
    const sid = document.getElementById("editSid").value;
    const data = siteFields("edit");
    if (!data.name || !data.keywords) {
      setMsg("editMsg", "站点名称与关键词必填", "err");
      return;
    }
    const r = await post("/api/site/" + sid, data);
    if (r.ok) { closeModal(); await loadConfig(); toast("已保存修改"); }
    else { setMsg("editMsg", r.msg || "保存失败", "err"); }
  };

  document.getElementById("btnSaveQb").onclick = async function () {
    const r = await post("/api/config/qb", qbBasicPayload());
    setMsg("qbTestResult", r.ok ? "已保存到 box_qb_config.json" : "保存失败", r.ok ? "ok" : "err");
  };
  document.getElementById("btnSaveCallback").onclick = async function () {
    const r = await post("/api/config/qb", qbCallbackPayload());
    setMsg("callbackMsg", r.ok ? "已保存到 box_qb_config.json" : "保存失败", r.ok ? "ok" : "err");
  };
  document.getElementById("archiveMode").onchange = toggleArchiveCustom;
  document.getElementById("btnTestQb").onclick = async function () {
    setMsg("qbTestResult", "测试中...", "");
    const r = await post("/api/test/qb");
    setMsg("qbTestResult", r.msg, r.ok ? "ok" : "err");
  };
  document.getElementById("btnSaveSettings").onclick = async function () {
    const r1 = await post("/api/config/qb", qbDirsPayload());
    const r2 = await post("/api/config/interval", {
      interval_sec: document.getElementById("intervalSec").value.trim(),
    });
    setMsg("settingsMsg", r1.ok && r2.ok ? "已保存" : "保存失败", r1.ok && r2.ok ? "ok" : "err");
  };
  document.getElementById("btnClearSeen").onclick = async function () {
    if (!confirm("确定清空去重记录?\n已提交过的地址在下一批会被再次推送!")) return;
    await post("/api/seen/clear");
    selectedDups.clear();
    toast("已清空去重记录"); await refreshStatus();
  };
  document.getElementById("btnChangePass").onclick = async function () {
    const r = await post("/api/auth/password", {
      old_password: document.getElementById("oldPass").value,
      new_password: document.getElementById("newPass").value
    });
    if (r.ok) {
      document.getElementById("oldPass").value = "";
      document.getElementById("newPass").value = "";
    }
    setMsg("passMsg", r.ok ? "密码已修改" : (r.msg || "修改失败"), r.ok ? "ok" : "err");
  };
  document.getElementById("btnRefreshLogs").onclick = refreshLogs;

  await loadConfig();
  await refreshLogs();
  setInterval(refreshStatus, 8000);
  setInterval(function () {
    const active = document.querySelector(".tab.active");
    if (active && active.dataset.tab === "logs") refreshLogs();
  }, 3000);
});
