"use strict";
const el = (id) => document.getElementById(id);
const apiRoot = "/api/v1";
const pathId = encodeURIComponent;
const views = ["work", "admin", "review"];
const ruleOptions = [["allow", "告警后继续"], ["pause", "暂停"]];
const coverageLabels = {recording: "有录像写入", offline: "已确认停录", unknown: "待核实"};
const jobLabels = {active: "进行中", open: "进行中", running: "进行中", paused: "已暂停", closed: "已结束", finished: "已结束"};
const tierLabels = {hot: "在线", online: "在线", archive: "归档", archived: "归档", cold: "冷归档"};
const viewRoles = {primary: "主视角", auxiliary: "辅助视角"};
const clock = new Intl.DateTimeFormat("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
let user = null;
let sessionVersion = 0;
let stations = [];
let selectedStation = "";
let workView = "";
let connected = false;
let stationStatusReadable = false;
let stationRequest = 0;
let searchVersion = 0;
let evidence = null;
let adminSources = [];
let drainingFor = null;
let switching = false;
let polling = false;
const liveEvents = new Set();
const tabId = eventId();

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined && text !== null) item.textContent = String(text);
  if (className) item.className = className;
  return item;
}
function button(label, action) {
  const item = node("button", label);
  item.type = "button";
  item.addEventListener("click", () => action(item));
  return item;
}
function report(id, text = "", tone = "") {
  const target = el(id);
  target.textContent = text;
  target.hidden = !text;
  target.dataset.tone = tone;
}
function has(permission) {
  return !!user && user.permissions.includes(permission);
}
function setOptions(select, items, value) {
  const existing = Array.from(select.options);
  if (existing.length !== items.length || items.some(([key, caption], i) => existing[i].value !== key || existing[i].textContent !== caption)) {
    select.replaceChildren(...items.map(([key, caption]) => new Option(caption, key)));
  }
  if (items.some(([key]) => key === value)) select.value = value;
}
function stamp(value) {
  return Number.isFinite(value) ? clock.format(new Date(value)) : "待确认";
}
function localMinute(date) {
  const local = new Date(date.valueOf() - date.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 16);
}
function apiError(message, status = 0) {
  const error = new Error(message);
  error.status = status;
  return error;
}
async function api(path, method = "GET", data) {
  const version = sessionVersion;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const options = {method, credentials: "same-origin", cache: "no-store", headers: {Accept: "application/json"}, signal: controller.signal};
    if (data !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(data);
    }
    const response = await fetch(apiRoot + path, options);
    const body = await response.json().catch(() => ({}));
    if (version !== sessionVersion) throw apiError("会话已切换", -1);
    connected = true;
    if (!response.ok) {
      const message = body.error || "请求失败（HTTP " + response.status + "）";
      if (response.status === 401 && user) signOut("登录已过期，请重新登录。");
      throw apiError(message, response.status);
    }
    return body;
  } catch (error) {
    if (error.status !== undefined) throw error;
    if (version !== sessionVersion) throw apiError("会话已切换", -1);
    connected = false;
    throw apiError("未收到服务端回复，请检查连接。");
  } finally {
    clearTimeout(timer);
  }
}
function canView(name) {
  if (name === "admin") return has("admin");
  if (name === "work") return has("work");
  return name === "review" && (has("order") || has("history"));
}
function signOut(message = "") {
  sessionVersion++;
  searchVersion++;
  stationRequest++;
  user = null;
  stations = [];
  selectedStation = "";
  adminSources = [];
  workView = "";
  evidence = null;
  connected = false;
  stationStatusReadable = false;
  liveEvents.clear();
  for (const id of [...views, "navigation", "account", "evidence", "media-view"]) el(id).hidden = true;
  for (const id of ["media-content", "jobs", "segments", "source-list", "queue-list", "job-events", "finding-rows",
    "work-order", "work-sources", "work-message", "queue-title", "evidence-title", "evidence-facts", "finding-note",
    "media-title", "account-name", "work-station", "review-station",
    "admin-station", "transfer-target"]) el(id).replaceChildren();
  for (const id of ["scan-order","query-order","case-note","source-uri","source-camera","source-name","source-id",
    "station-name","station-id","password"]) el(id).value = "";
  delete el("admin-station").dataset.loaded;
  for (const id of ["global-message", "admin-message", "review-message", "evidence-state", "index-status"]) report(id);
  el("login").hidden = false;
  report("login-message", message, "warning");
  el("username").focus();
}
async function enter() {
  const info = await api("/me");
  user = {username: info.username, permissions: info.permissions || []};
  el("login").hidden = true;
  el("account").hidden = false;
  el("navigation").hidden = false;
  el("account-name").textContent = user.username;
  for (const view of views) el("nav-" + view).hidden = !canView(view);
  report("global-message");
  await navigate();
}
async function navigate() {
  if (!user) return;
  const requested = location.hash.slice(1);
  const name = canView(requested) ? requested : views.find(canView);
  if (!name) { report("global-message", "当前账号没有可用工作入口。", "warning"); return; }
  if (name !== requested) history.replaceState(null, "", "#" + name);
  for (const view of views) {
    el(view).hidden = view !== name;
    if (view === name) el("nav-" + view).setAttribute("aria-current", "page");
    else el("nav-" + view).removeAttribute("aria-current");
  }
  if (workView === "review" && name !== "review") { closeMedia(); searchVersion++; }
  const changed = workView !== name;
  workView = name;
  try {
    if (name === "work") {
      if (changed) report("work-message", "等待扫码。");
      await loadStations();
      if (workView === "work") {
        el("scan-order").focus();
        await drainQueue();
      }
    } else if (name === "admin") {
      await refreshAdmin();
    } else {
      setSearchMode(has("order") ? "order" : "time");
      if (has("history")) await loadStations();
    }
  } catch (error) { showError(error, "global-message"); }
}
function showError(error, id) {
  if (error.status === -1 || (error.status === 401 && !user && id !== "login-message")) return;
  report(id, error.message, "error");
}
async function perform(control, statusId, task) {
  if (control.disabled) return;
  control.disabled = true;
  try { await task(); }
  catch (error) { showError(error, statusId); }
  finally { control.disabled = false; }
}
function stationById(id = selectedStation) { return stations.find((s) => s.id === id); }
async function loadStations() {
  const token = ++stationRequest;
  let result;
  try { result = await api("/stations"); }
  catch (error) {
    if (user && token === stationRequest) {
      stationStatusReadable = false;
      if (workView === "work") renderWork();
    }
    throw error;
  }
  if (token !== stationRequest || !user) return;
  stations = result.stations || [];
  stationStatusReadable = true;
  const options = stations.map((s) => [s.id, s.name + " · " + s.id]);
  if (!stationById()) selectedStation = stations[0]?.id || "";
  setOptions(el("work-station"), options, selectedStation);
  setOptions(el("review-station"), options, el("review-station").value || selectedStation);
  if (workView === "admin") {
    setOptions(el("admin-station"), [...options, ["", "＋ 新建工位"]], el("admin-station").dataset.loaded ? el("admin-station").value : selectedStation);
    el("admin-station").dataset.loaded = "yes";
    el("link-hold").value = String(!!result.link_hold);
  }
  if (workView === "work") renderWork();
}
function renderWork() {
  const station = stationById();
  const current = station?.current;
  const currentHealth = connected && stationStatusReadable;
  const coverage = currentHealth ? station?.coverage || "unknown" : "unknown";
  el("work-order").textContent = current?.order_no || "等待扫码";
  el("work-state").textContent = !station ? "无可用工位" : current ? (jobLabels[current.status] || current.status) : "待接单";
  let title = coverage === "unknown" ? "录像待核实" : coverageLabels[coverage] || "录像待核实";
  if (!station) title = "请先配置工位";
  if (!currentHealth) title = "状态未更新 · 录像待核实";
  el("work-coverage").textContent = title;
  el("work-coverage").parentElement.dataset.state = coverage;
  el("work-sources").textContent = !currentHealth ? "当前单号为上次已知状态。" : (station?.sources || []).map((s) => (s.name || s.id) + " · " + (coverageLabels[s.state] || "待核实")).join("　/　");
  el("work-station").disabled = switching;
  el("scan-order").disabled = !station;
  el("scan-submit").disabled = !station || switching;
  el("finish").disabled = !connected || !current || switching;
  el("resume").hidden = current?.status !== "paused";
  el("resume").disabled = !currentHealth || coverage !== "recording" || switching;
  for (const action of ["finish", "resume"]) {
    el(action).dataset.jobId = current?.id || "";
    el(action).dataset.stationId = station?.id || "";
  }
  const paused = current?.status === "paused";
  el("transfer-panel").hidden = !paused;
  if (paused) {
    const targets = stations.filter((s) => s.id !== selectedStation && s.coverage === "recording" && !s.current);
    setOptions(el("transfer-target"), targets.length ? targets.map((s) => [s.id, s.name + " · " + s.id]) : [["", "暂无可用目标工位"]], el("transfer-target").value);
    el("transfer").disabled = !currentHealth || !targets.length || switching;
  } else {
    el("transfer-panel").open = false;
  }
  renderQueue();
}
function eventId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
function queuePrefix() {
  return "packpilot.scan.v1/" + pathId(user.username) + "/";
}
function queued() {
  if (!user) return [];
  const prefix = queuePrefix();
  const pending = [];
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    if (key && key.startsWith(prefix)) {
      const item = JSON.parse(localStorage.getItem(key));
      if (item) pending.push({key, ...item});
    }
  }
  return pending.sort((a, b) => a.occurred_ms - b.occurred_ms || a.key.localeCompare(b.key));
}
function renderQueue() {
  try {
    const records = queued().filter((r) => r.station_id === selectedStation);
    el("queue-title").textContent = "本机待同步扫码（" + records.length + "）";
    el("queue-list").replaceChildren(...records.map((r) => node("li", r.order_no + " · " + stamp(r.occurred_ms) + (r.issue ? " · " + r.issue : " · 待同步"))));
    el("sync").disabled = !records.length || !!drainingFor;
  } catch {
    el("queue-title").textContent = "本机待同步记录当前不可读";
    el("sync").disabled = true;
  }
}
async function drainQueue(retryIssues = false) {
  if (!user || !has("work") || drainingFor === user || !navigator.onLine) return;
  const owner = user;
  drainingFor = owner;
  try {
    const list = queued();
    for (const record of list) {
      if (owner !== user || !stationById(record.station_id)) continue;
      if (record.issue && !retryIssues) continue;
      // Give the originating tab time to receive its live acknowledgement.
      if (record.sender && record.sender !== tabId && Date.now() - record.occurred_ms < 20000) continue;
      const live = liveEvents.delete(record.event_id);
      const fields = {order_no: record.order_no, event_id: record.event_id, occurred_ms: record.occurred_ms, offline: !live};
      try {
        const result = await api("/stations/" + pathId(record.station_id) + "/scan", "POST", fields);
        if (owner !== user) break;
        localStorage.removeItem(record.key);
        if (selectedStation === record.station_id) {
          const fallback = result.accepted ? "已受理" : result.pending ? "服务器已保存，待核实" : "未受理";
          report("work-message", record.order_no + " · " + (result.message || fallback), result.accepted ? "ok" : "warning");
        }
      } catch (error) {
        if (owner !== user || error.status === 401 || error.status === -1) break;
        if (!error.status || error.status >= 500 || error.status === 429) {
          liveEvents.clear();
          report("work-message", "扫码已保存到本机，接单结果待核实。连接恢复后重试。", "warning");
          break;
        }
        const saved = JSON.parse(localStorage.getItem(record.key));
        if (saved) localStorage.setItem(record.key, JSON.stringify({...saved, issue: error.message}));
        if (selectedStation === record.station_id) report("work-message", "扫码未获确认 · " + error.message, "warning");
      }
    }
    if (list.length && owner === user && connected) await loadStations();
  } catch (error) {
    if (user === owner) showError(error, "work-message");
  } finally {
    if (drainingFor === owner) drainingFor = null;
    if (user === owner && workView === "work") renderWork();
  }
}
async function submitScan(event) {
  event.preventDefault();
  if (!user || !has("work") || !stationById()) return;
  const stationId = selectedStation;
  const order = el("scan-order").value.trim();
  if (!order) return;
  let entry;
  try {
    const id = eventId();
    const live = connected && navigator.onLine;
    entry = {event_id: id, station_id: stationId, order_no: order, occurred_ms: Date.now(), sender: live ? tabId : null};
    localStorage.setItem(queuePrefix() + id, JSON.stringify(entry));
    if (live) liveEvents.add(id);
  } catch {
    report("work-message", "本机写入失败，扫码未提交。请保留单号后重试。", "error");
    return;
  }
  el("scan-order").value = "";
  el("scan-order").focus();
  report("work-message", "扫码已保存到本机，等待受理结果。", "warning");
  renderQueue();
  await drainQueue();
}
async function jobAction(action, jobId, stationId) {
  if (!user || !jobId || !stationId || switching) return;
  if (selectedStation !== stationId || stationById()?.current?.id !== jobId) {
    report("work-message", "工位或当前单号已变化，请核对后再操作。", "warning");
    return;
  }
  switching = true;
  renderWork();
  try {
    const result = await api("/stations/" + pathId(stationId) + "/" + action, "POST", {job_id: jobId});
    report("work-message", result.message || (action === "finish" ? "本单已结束。" : "原作业已恢复。"), "ok");
    await loadStations();
  } catch (error) { showError(error, "work-message"); }
  finally {
    switching = false;
    if (user) { renderWork(); el("scan-order").focus(); }
  }
}
async function transferJob(event) {
  event.preventDefault();
  const job = stationById()?.current;
  const target = el("transfer-target").value;
  if (!job || job.status !== "paused" || !target || switching) return;
  switching = true;
  renderWork();
  try {
    const result = await api("/jobs/" + pathId(job.id) + "/transfer", "POST", {station_id: target});
    selectedStation = target;
    await loadStations();
    report("work-message", result.message || "已转工位，继续原作业。", "ok");
  } catch (error) { showError(error, "work-message"); }
  finally {
    switching = false;
    if (user) { renderWork(); el("scan-order").focus(); }
  }
}
function fillStationForm() {
  const station = stationById(el("admin-station").value);
  el("station-id").value = station?.id || "";
  el("station-id").readOnly = !!station;
  el("station-name").value = station?.name || "";
  for (const key of ["stopped", "unknown", "during"]) {
    const options = [["", "请选择规则"], ...ruleOptions];
    setOptions(el("rule-" + key), options, station?.[key] || "");
  }
  renderSources();
}
async function refreshAdmin() {
  await loadStations();
  if (workView !== "admin") return;
  const result = await api("/sources");
  if (workView !== "admin") return;
  adminSources = result.sources || [];
  fillStationForm();
}
function renderSources() {
  const station = stationById(el("admin-station").value);
  const bound = new Set((station?.sources || []).map((s) => s.id));
  const list = adminSources.map((src) => {
    const li = node("li");
    li.append(node("div", (src.name || src.id) + " · " + src.id, "item-heading"));
    const state = src.enabled ? coverageLabels[src.state] || "待核实" : "已停用";
    const updated = src.updated_ms ? " · 上次上报 " + stamp(src.updated_ms) : "";
    const camera = src.camera_id && src.camera_id !== src.id ? " · 物理镜头 " + src.camera_id : "";
    li.append(node("p", state + updated + camera + (src.detail ? " · " + src.detail : ""), "item-detail"));
    const controls = node("div", null, "actions");
    controls.append(button(src.enabled ? "停用录制" : "启用录制", (btn) => perform(btn, "admin-message", async () => {
      await api("/sources/" + pathId(src.id), "PATCH", {enabled: !src.enabled});
      report("admin-message", "来源设置已保存。写盘结果以录像状态为准。", "ok");
      await refreshAdmin();
    })));
    if (station) {
      const attached = bound.has(src.id);
      let role;
      if (!attached) {
        role = node("select");
        role.setAttribute("aria-label", (src.name || src.id) + "的工位视角");
        setOptions(role, Object.entries(viewRoles), "primary");
        controls.append(role);
      }
      controls.append(button(attached ? "解除本工位绑定" : "绑定当前工位", (btn) => perform(btn, "admin-message", async () => {
        const url = "/stations/" + pathId(station.id) + "/bindings";
        if (attached) await api(url + "/" + pathId(src.id), "PUT", {bound: false});
        else await api(url, "POST", {source_id: src.id, role: role.value});
        report("admin-message", (src.name || src.id) + (attached ? " · 已解除绑定" : " · 已绑定到 " + station.name), "ok");
        await refreshAdmin();
      })));
    }
    li.append(controls);
    return li;
  });
  el("source-list").replaceChildren(...(list.length ? list : [node("li", "尚未配置录像来源。", "help")]));
  el("source-form").querySelector("button").disabled = !station;
}
function setSearchMode(mode) {
  searchVersion++;
  el("by-order").hidden = !has("order");
  el("by-time").hidden = !has("history");
  el("by-order").setAttribute("aria-pressed", String(mode === "order"));
  el("by-time").setAttribute("aria-pressed", String(mode === "time"));
  el("job-search").hidden = mode !== "order";
  el("time-search").hidden = mode !== "time";
  resetSearch();
}
function closeMedia() {
  el("media-content").replaceChildren();
  el("media-view").hidden = true;
}
function clearEvidence() {
  evidence = null;
  el("evidence").hidden = true;
  el("case-note").value = "";
  closeMedia();
}
function resetSearch() {
  clearEvidence();
  el("jobs").replaceChildren();
  report("review-message");
}
async function searchJobs() {
  const order = el("query-order").value.trim();
  if (!order) return;
  const seq = ++searchVersion;
  resetSearch();
  try {
    const result = await api("/jobs?" + new URLSearchParams({order_no: order}));
    if (seq !== searchVersion) return;
    const jobs = result.jobs || [];
    if (!jobs.length) { report("review-message", "未查到此单号的已受理作业。", "warning"); return; }
    for (const job of jobs) {
      const li = node("li");
      const select = button((job.order_no || order) + " · " + (jobLabels[job.status] || job.status || "作业"), () => inspectJob(job));
      li.append(select, node("p", job.station_id + " · " + stamp(job.start_ms) + " 至 " + (job.end_ms ? stamp(job.end_ms) : "进行中"), "item-detail"));
      el("jobs").append(li);
    }
    if (jobs.length === 1) await inspectJob(jobs[0]);
  } catch (error) { if (seq === searchVersion) showError(error, "review-message"); }
}
async function inspectJob(job) {
  const seq = ++searchVersion;
  clearEvidence();
  try {
    const result = await api("/jobs/" + pathId(job.id) + "/segments");
    if (seq !== searchVersion) return;
    showEvidence({job: result.job || job, station: job.station_id, result});
  } catch (error) { if (seq === searchVersion) showError(error, "review-message"); }
}
async function inspectTime() {
  const station = el("review-station").value;
  const start = new Date(el("time-start").value).getTime();
  const end = new Date(el("time-end").value).getTime();
  const seq = ++searchVersion;
  resetSearch();
  if (!station || !(end > start)) {
    report("review-message", "请选择工位，结束时间须晚于开始时间。", "warning");
    return;
  }
  try {
    const result = await api("/stations/" + pathId(station) + "/segments?" + new URLSearchParams({start_ms: start, end_ms: end}));
    if (seq !== searchVersion) return;
    showEvidence({station, start, end, result});
  } catch (error) { if (seq === searchVersion) showError(error, "review-message"); }
}
function mediaUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value, location.origin);
    if (url.origin === location.origin && !url.username && !url.password && url.pathname.startsWith(apiRoot + "/")) return url.href;
  } catch { return null; }
  return null;
}
function openMedia(segment) {
  const url = mediaUrl(segment.media_url);
  if (!url) { report("review-message", "片段暂未提供可用的读取入口。", "warning"); return; }
  closeMedia();
  const image = (segment.mime || "").startsWith("image/");
  const media = document.createElement(image ? "img" : "video");
  if (image) media.alt = "录像片段 · " + segment.source_id;
  else { media.controls = true; media.preload = "metadata"; media.playsInline = true; }
  media.addEventListener("error", () => report("review-message", "当前片段暂时无法读取，请核对播放权限和存储状态。", "warning"), {once: true});
  el("media-title").textContent = sourceLabel(segment) + " · " + stamp(segment.from_ms) + " 至 " + stamp(segment.to_ms);
  el("media-content").append(media);
  el("media-view").hidden = false;
  media.src = url;
  el("media-view").scrollIntoView({block: "nearest"});
}
function sourceLabel(record) {
  const parts = [record.station_id, record.source_id];
  if (record.camera_id && record.camera_id !== record.source_id) parts.push("镜头 " + record.camera_id);
  if (record.role) parts.push(viewRoles[record.role] || record.role);
  return parts.filter(Boolean).join(" / ") || "工位";
}
function renderDecisions(selected) {
  if (!selected.job) return;
  const {result} = selected;
  const fixState = result.fixed ? "已固定" : result.fixed === false ? "未固定" : "待核实";
  const heldIds = new Set(result.held_segment_ids || []);
  const currentIds = new Set((result.segments || []).filter((segment) => segment.visibility !== "restricted").map((segment) => segment.id));
  const allProtected = currentIds.size > 0 && [...currentIds].every((id) => heldIds.has(id));
  const holdState = result.held ? "已保全 " + heldIds.size + " 个片段" : result.held === false ? "未保全" : "待核实";
  report("evidence-state", "查证结果 · " + fixState + "　　原片 · " + holdState);
  el("fix").hidden = !has("fix");
  el("hold").hidden = !has("hold");
  const recovering = result.index_state === "recovering";
  el("fix").disabled = recovering || !!result.fixed;
  el("hold").disabled = recovering || allProtected || !currentIds.size;
  el("case-note").parentElement.hidden = !has("fix") || !!result.fixed;
  el("finding").hidden = !result.finding;
  if (result.finding) {
    const {snapshot, note, at_ms} = result.finding;
    el("finding-note").textContent = stamp(at_ms) + " · " + (note || "未填写人工说明");
    const historical = [];
    for (const s of snapshot?.segments || []) historical.push(node("li", sourceLabel(s) + " · " + stamp(s.from_ms) + " 至 " + stamp(s.to_ms) + " · 当次引用"));
    for (const gap of snapshot?.gaps || []) historical.push(node("li", sourceLabel(gap) + " · " + stamp(gap.from_ms) + " 至 " + stamp(gap.to_ms) + " · 当时目录缺口"));
    el("finding-rows").replaceChildren(...historical);
  }
}
function showEvidence(selected) {
  evidence = selected;
  const {result, job, station} = selected;
  el("evidence").hidden = false;
  const recovering = result.index_state === "recovering";
  report("index-status", recovering ? "录像索引正在恢复，请稍后重试。" : "", "warning");
  el("evidence-title").textContent = job ? (job.order_no + " · 录像时间线") : station + " · 工位录像";
  const startState = coverageLabels[job?.start_state] || job?.start_state || "待核实";
  const path = job?.legs?.map((leg) => leg.station_id).join(" → ") || station;
  el("evidence-facts").textContent = job
    ? path + " · " + stamp(job.start_ms) + " 至 " + (job.end_ms ? stamp(job.end_ms) : "当前") + " · 接单时状态 · " + startState
    : stamp(selected.start) + " 至 " + stamp(selected.end);
  const eventLabels = {started: "接单", coverage: "录像状态变化", paused: "原作业暂停", resumed: "原作业续作", transferred: "转移工位", finished: "结束"};
  el("job-log").hidden = !job;
  el("job-events").replaceChildren(...(result.events || []).map((e) =>
    node("li", stamp(e.at_ms) + " · " + (eventLabels[e.kind] || e.kind) + (e.detail ? " · " + (coverageLabels[e.detail] || e.detail) : ""))
  ));
  const gaps = recovering ? [] : result.gaps || [];
  const rows = [...(result.segments || []).map((record) => ({record, gap: false})), ...gaps.map((record) => ({record, gap: true}))];
  rows.sort((a, b) => a.record.from_ms - b.record.from_ms || String(a.record.source_id).localeCompare(String(b.record.source_id)));
  el("segments").replaceChildren(...rows.map(({record, gap}) => {
    const li = node("li", null, gap ? "gap" : "segment");
    li.append(node("div", stamp(record.from_ms) + " – " + stamp(record.to_ms), "item-heading"));
    const source = sourceLabel(record);
    let availability = gap ? "目录缺口 · 此区间无已登记片段" : tierLabels[record.tier] || record.tier || "已登记";
    if (record.visibility === "restricted") availability += " · 此共享视角需要额外授权";
    li.append(node("div", source + " · " + availability, "item-detail"));
    if (!gap && record.visibility !== "restricted") {
      const controls = node("div", null, "actions");
      if (mediaUrl(record.media_url)) controls.append(button("查看片段", () => openMedia(record)));
      if (has("admin") && record.tier === "hot") {
        controls.append(button("迁入归档", (btn) => perform(btn, "review-message", async () => {
          await api("/segments/" + pathId(record.id) + "/archive", "POST", {});
          if (evidence === selected) {
            report("review-message", "片段已迁入归档。", "ok");
            if (job) await inspectJob(job); else await inspectTime();
          }
        })));
      }
      li.append(controls);
    }
    return li;
  }));
  if (!rows.length && !recovering) el("segments").append(node("li", "这个范围内没有可列出的录像记录。", "help"));
  el("evidence-actions").hidden = !job;
  renderDecisions(selected);
}
async function caseAction(kind) {
  const selected = evidence;
  if (!selected?.job || selected.result.index_state === "recovering") return;
  await perform(el(kind), "review-message", async () => {
    const body = kind === "fix" ? {note: el("case-note").value.trim()} : {};
    const result = await api("/jobs/" + pathId(selected.job.id) + "/" + kind, "POST", body);
    if (evidence !== selected) return;
    Object.assign(selected.result, result);
    report("review-message", result.message || "操作结果已更新。", "ok");
  });
  if (evidence === selected) renderDecisions(selected);
}
el("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(el("login-form").querySelector("button"), "login-message", async () => {
    const username = el("username").value.trim();
    const password = el("password").value;
    await api("/login", "POST", {username, password});
    el("password").value = "";
    report("login-message");
    await enter();
  });
});
el("logout").addEventListener("click", () => perform(el("logout"), "global-message", async () => {
  await api("/logout", "POST", {});
  signOut();
}));
el("work-station").addEventListener("change", () => {
  selectedStation = el("work-station").value;
  el("scan-order").value = "";
  report("work-message", "工位已切换，等待扫码。");
  renderWork();
  el("scan-order").focus();
});
el("scan-form").addEventListener("submit", submitScan);
for (const action of ["finish", "resume"]) {
  const control = el(action);
  let intent;
  function rememberJob() {
    intent = {jobId: control.dataset.jobId, stationId: control.dataset.stationId};
  }
  control.addEventListener("pointerdown", rememberJob);
  control.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") rememberJob();
  });
  control.addEventListener("blur", () => { intent = null; });
  control.addEventListener("click", () => {
    const {jobId, stationId} = intent || control.dataset;
    intent = null;
    jobAction(action, jobId, stationId);
  });
}
el("transfer-form").addEventListener("submit", transferJob);
el("sync").addEventListener("click", () => drainQueue(true));
el("admin-station").addEventListener("change", fillStationForm);
el("admin-refresh").addEventListener("click", () => perform(el("admin-refresh"), "admin-message", async () => {
  await refreshAdmin();
  report("admin-message", "状态已刷新。", "ok");
}));
el("station-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const id = el("station-id").value.trim();
  perform(el("station-form").querySelector("button"), "admin-message", async () => {
    const fields = {name: el("station-name").value.trim()};
    for (const key of ["stopped", "unknown", "during"]) fields[key] = el("rule-" + key).value;
    await api("/stations/" + pathId(id), "PUT", fields);
    report("admin-message", "已保存工位规则。", "ok");
    await refreshAdmin();
    el("admin-station").value = id;
    fillStationForm();
  });
});
el("source-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const station = stationById(el("admin-station").value);
  if (!station) return;
  perform(el("source-form").querySelector("button"), "admin-message", async () => {
    const fields = {
      id: el("source-id").value.trim(), name: el("source-name").value.trim(),
      uri: el("source-uri").value.trim(), station_id: station.id, role: el("source-role").value, enabled: true
    };
    const camera = el("source-camera").value.trim();
    if (camera) fields.camera_id = camera;
    await api("/sources", "POST", fields);
    el("source-form").reset();
    report("admin-message", "录像来源已添加并绑定。", "ok");
    await refreshAdmin();
  });
});
el("settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  perform(el("settings-form").querySelector("button"), "admin-message", async () => {
    await api("/settings", "PUT", {link_hold: el("link-hold").value === "true"});
    report("admin-message", "仓库查证与保全规则已保存。", "ok");
  });
});
el("by-order").addEventListener("click", () => setSearchMode("order"));
el("by-time").addEventListener("click", () => setSearchMode("time"));
el("job-search").addEventListener("submit", (event) => { event.preventDefault(); searchJobs(); });
el("time-search").addEventListener("submit", (event) => { event.preventDefault(); inspectTime(); });
el("query-order").addEventListener("input", () => { searchVersion++; resetSearch(); });
el("close-media").addEventListener("click", closeMedia);
el("fix").addEventListener("click", () => caseAction("fix"));
el("hold").addEventListener("click", () => caseAction("hold"));
window.addEventListener("hashchange", navigate);
window.addEventListener("storage", () => { if (workView === "work") renderQueue(); });
function syncWork() {
  if (workView === "work" && user && !document.hidden && !switching && !polling) {
    polling = true;
    loadStations().then(() => drainQueue()).catch((error) => {
      if (error.status === 403) showError(error, "work-message");
    }).finally(() => { polling = false; });
  }
}
window.addEventListener("online", syncWork);
window.addEventListener("offline", () => {
  connected = false;
  liveEvents.clear();
  if (workView === "work") renderWork();
});
document.addEventListener("visibilitychange", syncWork);
setInterval(syncWork, 4000);
el("time-end").value = localMinute(new Date(Date.now() + 60000));
el("time-start").value = localMinute(new Date(Date.now() - 3600000));
enter().catch((error) => signOut(error.status === 401 ? "" : error.message));
