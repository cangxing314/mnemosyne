const $ = (id) => document.getElementById(id);
const box = $("box");
const sendBtn = $("sendBtn");
const log = $("log");
const scroll = $("chatScroll");
const emptyMemory = $("memoryList").firstElementChild.cloneNode(true);
let busy = false;
let ready = false;
let turns = 0;
let latestRequest = 0;
let activeStreams = 0;
let savingCount = 0;
let viewVersion = 0;
let memoryBusy = false;
let selectedMemory = null;
let managedMemories = [];
const pendingIndexes = new Set();

function newSessionId() {
  return window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

let sessionId;
try {
  sessionId = localStorage.getItem("laochen_session") || newSessionId();
  localStorage.setItem("laochen_session", sessionId);
} catch {
  sessionId = newSessionId();
}

function setConnection(state, text) {
  $("connection").className = `connection ${state}`;
  $("connectionText").textContent = text;
}

function setStatus(text) {
  $("requestText").textContent = text;
  $("requestStatus").classList.toggle("busy", busy);
}

function updateInput() {
  sendBtn.disabled = busy || memoryBusy || !ready || !box.value.trim();
  box.disabled = !ready;
  $("inputCount").textContent = `${box.value.length} / 2000`;
  document.querySelectorAll("[data-prompt]").forEach((button) => {
    button.disabled = busy || memoryBusy || !ready;
  });
  $("resetBtn").disabled = activeStreams > 0 || memoryBusy || !ready;
  $("manageMemoryBtn").disabled = activeStreams > 0 || memoryBusy || !ready;
  $("metricsBtn").disabled = !ready;
}

function updateSavingStatus() {
  if (savingCount > 0) $("syncNote").textContent = "正在保存这段交谈的记忆，你可以继续输入和提交。";
}

function showNotice(text, reconnect = false) {
  $("noticeText").textContent = text;
  $("reconnectBtn").hidden = !reconnect;
  $("notice").hidden = !text;
}

function scrollDown(force = false) {
  if (force || scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 150) {
    scroll.scrollTop = scroll.scrollHeight;
  }
}

function addMessage(who, text, pending = false) {
  const message = document.createElement("article");
  message.className = `message ${who}${pending ? " pending" : ""}`;
  const label = document.createElement("div");
  label.className = "message-label";
  if (who === "npc") {
    const avatar = document.createElement("span");
    avatar.className = "avatar-dot";
    avatar.textContent = "陈";
    label.append(avatar);
  }
  label.append(document.createTextNode(who === "user" ? "旅人 · 你" : "老陈"));
  const body = document.createElement("div");
  body.className = "message-body";
  body.textContent = pending ? "···" : text;
  message.append(label, body);
  log.append(message);
  return { message, body };
}

function setJournal(open) {
  $("journal").classList.toggle("open", open);
  $("journalBackdrop").hidden = !open;
  $("journalToggle").setAttribute("aria-expanded", String(open));
  if (open) $("journalClose").focus();
}

async function syncJournal() {
  const version = viewVersion;
  const response = await fetch(`/session/state?session_id=${encodeURIComponent(sessionId)}`, { cache: "no-store" });
  if (!response.ok) throw new Error("手记暂未同步");
  const data = await response.json();
  if (version === viewVersion) {
    renderJournal(data);
    updateSavingStatus();
  }
}

function renderJournal(data) {
  turns = Math.max(turns, data.turns);
  $("turnCount").textContent = turns;
  $("suggestions").hidden = turns > 0;
  const trust = Math.max(-10, Math.min(10, data.trust));
  $("trustValue").replaceChildren(document.createTextNode(trust > 0 ? `+${trust}` : String(trust)));
  const scale = document.createElement("span");
  scale.textContent = " / 10";
  $("trustValue").append(scale);
  $("trustTrack").setAttribute("aria-valuenow", trust);
  $("trustBar").style.left = `${trust < 0 ? 50 + trust * 5 : 50}%`;
  $("trustBar").style.width = `${Math.abs(trust) * 5}%`;
  $("trustBar").style.background = trust < 0 ? "#b78168" : "#be9b68";
  $("relationshipName").textContent = !data.started ? "初次见面" : trust >= 6 ? "颇为信任" : trust >= 2 ? "渐渐熟络" : trust < 0 ? "心有戒备" : "尚在相识";
  $("trustCaption").textContent = trust < 0 ? "他似乎多了几分戒心。" : trust >= 6 ? "言语之外，你已经赢得了他的信任。" : "交谈与行动，会慢慢改变他的态度。";

  $("memoryCount").textContent = data.memories.length;
  const kindNames = { semantic: "关于你", preference: "你的偏好", episodic: "共同经历", commitment: "一句约定", relationship: "相处点滴" };
  if (data.memories.length) {
    $("memoryList").replaceChildren();
    for (const memory of data.memories) {
      const card = document.createElement("div");
      card.className = "memory-card";
      const kind = document.createElement("span");
      kind.className = "memory-kind";
      kind.textContent = kindNames[memory.kind] || "记忆片段";
      const text = document.createElement("p");
      text.textContent = memory.text;
      card.append(kind, text);
      $("memoryList").append(card);
    }
  } else {
    $("memoryList").replaceChildren(emptyMemory.cloneNode(true));
  }
  $("itemList").replaceChildren();
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.className = "section-caption";
    empty.textContent = "你两手空空地走进了店里。";
    $("itemList").append(empty);
  }
  for (const item of data.items) {
    const row = document.createElement("div");
    row.className = "item-row";
    const name = document.createElement("span");
    name.textContent = item.name;
    const quantity = document.createElement("span");
    quantity.textContent = `× ${item.quantity}`;
    row.append(name, quantity);
    $("itemList").append(row);
  }
  $("syncNote").textContent = turns ? "已与这段交谈同步 · 仅展示当前生效的事实" : "交谈结束后，手记会自动更新。";
}

async function loadHistory() {
  const version = ++viewVersion;
  busy = false;
  savingCount = 0;
  ready = false;
  updateInput();
  setConnection("connecting", "正在连接");
  try {
    const response = await fetch(`/history?session_id=${encodeURIComponent(sessionId)}`, { cache: "no-store" });
    if (!response.ok) throw new Error("无法读取对话");
    const history = await response.json();
    if (version !== viewVersion) return;
    log.replaceChildren();
    for (const item of history) {
      if (item.who === "user" || item.who === "npc") addMessage(item.who, item.text);
    }
    if (!history.length) addMessage("npc", "（老陈在打铁，头也没抬）\n生面孔。有事说事。");
    $("prologue").open = history.length === 0;
    turns = history.filter((item) => item.who === "user").length;
    $("turnCount").textContent = turns;
    $("suggestions").hidden = turns > 0;
    ready = true;
    showNotice("");
    setConnection("", "已连接");
    setStatus(turns ? "炉火还暖着，接着聊吧。" : "炉火还暖着，想聊些什么？");
    try { await syncJournal(); } catch { $("syncNote").textContent = "手记暂未同步，下轮交谈后会重试。"; }
    scrollDown(true);
  } catch {
    setConnection("offline", "连接中断");
    setStatus("暂时没能连上铁匠铺。");
    showNotice("没能载入对话，请重新连接后再试。", true);
  } finally {
    updateInput();
  }
}

// 按完整 SSE 事件解析，字节和事件都可能跨网络分块。
async function readReply(response, onToken, onReplyDone, onWaiting) {
  if (!response.body) throw new Error("浏览器不支持流式读取");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let complete = false;
  function consume(event) {
    const lines = event.split("\n");
    const type = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
    const data = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).replace(/^ /, "")).join("\n");
    if (!data) return;
    if (data === "[DONE]") { complete = true; return; }
    if (type === "error") {
      const payload = JSON.parse(data);
      const failure = new Error(payload.message || "本轮交谈中断");
      failure.phase = payload.phase;
      failure.runId = payload.run_id;
      throw failure;
    }
    if (type === "token") onToken(JSON.parse(data).text);
    else if (type === "reply_done") onReplyDone(JSON.parse(data).reply);
    else if (type === "waiting") onWaiting(JSON.parse(data) || {});
    else if (!type) onToken(data);
  }
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      buffer = buffer.replace(/\r\n/g, "\n");
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        consume(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
      }
      if (done) break;
    }
    if (buffer.trim()) consume(buffer);
    if (!complete) throw new Error("本轮交谈未完成");
  } finally {
    reader.releaseLock();
  }
}

async function send() {
  const text = box.value.trim();
  if (!text || busy || memoryBusy || !ready) return;
  const requestId = ++latestRequest;
  const version = viewVersion;
  const current = () => version === viewVersion;
  const latest = () => current() && requestId === latestRequest;
  activeStreams += 1;
  busy = true;
  box.value = "";
  updateInput();
  showNotice("");
  $("suggestions").hidden = true;
  const userMessage = addMessage("user", text);
  const reply = addMessage("npc", "", true);
  let received = false;
  let replyDone = false;
  function finishReply(finalText) {
    if (!current() || replyDone) return;
    replyDone = true;
    reply.body.textContent = finalText || "（老陈沉默了一会儿，没有回答。）";
    reply.message.classList.remove("pending");
    turns += 1;
    $("turnCount").textContent = turns;
    savingCount += 1;
    updateSavingStatus();
    if (latest()) {
      busy = false;
      setStatus("老陈说完了，可以接着聊。");
      updateInput();
    }
    scrollDown();
  }
  scrollDown(true);
  setStatus("老陈正在想你的话……");
  try {
    const response = await fetch("/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text, session_id: sessionId }),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    await readReply(response, (token) => {
      if (!current()) return;
      if (!received) {
        reply.body.textContent = "";
        reply.message.classList.remove("pending");
        received = true;
        if (latest()) setStatus("老陈正在回应，你可以先写下一句。");
      }
      reply.body.textContent += token;
      scrollDown();
    }, finishReply, ({ ahead } = {}) => {
      if (latest()) setStatus(ahead ? `前面还有 ${ahead} 轮，正在排队……` : "话已经送到，上一轮记忆保存后就会回应。");
    });
    if (!current()) return;
    // 兼容没有 reply_done 的旧服务。
    if (!replyDone) finishReply(received ? reply.body.textContent : "");
    savingCount = Math.max(0, savingCount - 1);
    if (latest()) setConnection("", "已连接");
    try { await syncJournal(); } catch { $("syncNote").textContent = "交谈已结束，手记暂未同步。"; }
    if (latest()) setStatus("这一轮交谈已结束。你还想问些什么？");
  } catch (error) {
    if (!current()) return;
    const waitPhase = error && (error.phase === "busy" || error.phase === "queue");
    if (waitPhase) {
      // 这一轮没真正开始：撤掉两条气泡，把话还回输入框，等空位再发
      userMessage.message.remove();
      reply.message.remove();
      box.value = text;
      showNotice(error.message || "店里正忙，稍后再发。", false);
      setConnection("", "已连接");
      if (latest()) setStatus("等前面这轮说完，再发一次。");
      return;
    }
    if (replyDone) savingCount = Math.max(0, savingCount - 1);
    else reply.message.classList.add("interrupted");
    if (!received && !replyDone) reply.body.textContent = "这次没能听到老陈的回应。";
    const note = document.createElement("span");
    note.className = "message-note";
    note.textContent = replyDone ? "回复已完成 · 记忆保存暂未确认" : received ? "连接中断 · 这段回应可能尚未保存" : "发送未完成";
    reply.message.append(note);
    const detail = error && (error.phase === "reply" || error.phase === "saving") ? error.message : "";
    showNotice(detail || "交谈中断，本轮可能尚未保存。请先重新连接，核对记录后继续。", true);
    setConnection("offline", "交谈中断");
    if (latest()) setStatus("重新连接后，可以继续交谈。");
    ready = false;
  } finally {
    reply.message.classList.remove("pending");
    activeStreams -= 1;
    if (current()) {
      if (latest()) {
        busy = false;
        $("requestStatus").classList.remove("busy");
      }
      updateInput();
      updateSavingStatus();
      scrollDown();
    }
  }
}

$("chatForm").addEventListener("submit", (event) => { event.preventDefault(); send(); });
box.addEventListener("input", updateInput);
box.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    send();
  }
});
document.querySelectorAll("[data-prompt]").forEach((button) => button.addEventListener("click", () => {
  box.value = button.dataset.prompt;
  updateInput();
  box.focus();
}));
$("prologue").addEventListener("toggle", () => {
  document.querySelector(".prologue-toggle").textContent = $("prologue").open ? "收起" : "展开";
});
$("reconnectBtn").addEventListener("click", loadHistory);
$("journalToggle").addEventListener("click", () => setJournal(!$("journal").classList.contains("open")));
$("journalClose").addEventListener("click", () => { setJournal(false); $("journalToggle").focus(); });
$("journalBackdrop").addEventListener("click", () => setJournal(false));
window.matchMedia("(min-width: 1181px)").addEventListener("change", (event) => {
  if (event.matches) setJournal(false);
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape") setJournal(false); });
$("resetBtn").addEventListener("click", () => $("resetDialog").showModal());
$("cancelReset").addEventListener("click", () => $("resetDialog").close());
$("confirmReset").addEventListener("click", () => {
  sessionId = newSessionId();
  try { localStorage.setItem("laochen_session", sessionId); } catch { /* 当前页面仍可使用新会话。 */ }
  $("resetDialog").close();
  turns = 0;
  renderJournal({ started: false, turns: 0, trust: 0, memories: [], items: [] });
  loadHistory();
});

async function requestJson(url, options) {
  const response = await fetch(url, { cache: "no-store", ...options });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail?.message || "操作未完成，请稍后重试。");
  return data;
}

function closeMemoryForms() {
  selectedMemory = null;
  $("memoryEditForm").hidden = true;
  $("memoryDisableConfirm").hidden = true;
}

function renderManagedMemories() {
  $("managedMemories").replaceChildren();
  if (!managedMemories.length) {
    const empty = document.createElement("p");
    empty.className = "work-caption";
    empty.textContent = "还没有可以修正的事实。交谈并完成记忆保存后再来看看。";
    $("managedMemories").append(empty);
  }
  for (const memory of managedMemories) {
    const row = document.createElement("article");
    row.className = "managed-memory";
    const label = document.createElement("small");
    label.textContent = `${memory.key} · 第 ${memory.version} 版`;
    const text = document.createElement("p");
    text.textContent = memory.text;
    const actions = document.createElement("div");
    actions.className = "memory-row-actions";
    for (const [name, action] of [["修正", "edit"], ["停用", "disable"], ...(pendingIndexes.has(memory.id) ? [["重试向量同步", "reindex"]] : [])]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "quiet-button";
      button.textContent = name;
      button.disabled = memoryBusy || activeStreams > 0;
      button.addEventListener("click", () => {
        closeMemoryForms();
        selectedMemory = memory;
        if (action === "edit") {
          $("memoryText").value = memory.text;
          $("memoryEditForm").hidden = false;
          $("memoryText").focus();
        } else if (action === "disable") {
          $("memoryDisableConfirm").hidden = false;
          $("confirmMemoryDisable").focus();
        } else changeManagedMemory("reindex");
      });
      actions.append(button);
    }
    row.append(label, text, actions);
    $("managedMemories").append(row);
  }
}

async function loadManagedMemories() {
  const version = viewVersion;
  const data = await requestJson(`/session/memories?session_id=${encodeURIComponent(sessionId)}`);
  if (version !== viewVersion) return;
  managedMemories = data;
  renderManagedMemories();
}

async function changeManagedMemory(action) {
  if (!selectedMemory || memoryBusy || activeStreams > 0) return;
  const target = selectedMemory;
  const text = $("memoryText").value.trim();
  if (action === "edit" && !text) {
    $("memoryStatus").textContent = "请写下修正后的事实。";
    return;
  }
  memoryBusy = true;
  updateInput();
  renderManagedMemories();
  $("saveMemoryBtn").disabled = true;
  $("confirmMemoryDisable").disabled = true;
  $("memoryStatus").textContent = action === "reindex" ? "正在同步向量……" : "正在保存，原聊天记录会保留……";
  try {
    const url = `/session/memories/${target.id}`;
    const data = await requestJson(action === "disable" ? `${url}?session_id=${encodeURIComponent(sessionId)}` : action === "reindex" ? `${url}/reindex` : url, {
      method: action === "disable" ? "DELETE" : action === "reindex" ? "POST" : "PATCH",
      headers: { "Content-Type": "application/json" },
      ...(action === "disable" ? {} : { body: JSON.stringify({ session_id: sessionId, ...(action === "edit" ? { text } : {}) }) }),
    });
    pendingIndexes.delete(target.id);
    if (data.index_status === "pending") pendingIndexes.add(data.id);
    closeMemoryForms();
    $("memoryStatus").textContent = data.index_status === "pending"
      ? "事实已保存，向量尚未同步。可点击“重试向量同步”；本次没有后台自动重试。"
      : action === "disable" ? "记忆已停用，原聊天记录保留。后续交谈会从新的上下文开始。"
      : action === "reindex" ? "向量已同步。" : "事实已修正，相关旧摘要已停用。后续交谈会使用新的上下文。";
    await loadManagedMemories();
    try { await syncJournal(); } catch { $("syncNote").textContent = "操作已保存，手记暂未同步。"; }
  } catch (error) {
    $("memoryStatus").textContent = error.message || "操作未确认，请重新打开核对后再试。";
  } finally {
    memoryBusy = false;
    $("saveMemoryBtn").disabled = false;
    $("confirmMemoryDisable").disabled = false;
    renderManagedMemories();
    updateInput();
  }
}

function metricNumber(value, ms = false) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "暂无";
  return ms ? `${(Number(value) / 1000).toFixed(2)} 秒` : Number(value).toLocaleString("zh-CN");
}

function metricCard(title, value, detail) {
  const card = document.createElement("div");
  card.className = "metric-card";
  for (const [tag, content] of [["small", title], ["strong", value], ["span", detail]]) {
    const node = document.createElement(tag);
    node.textContent = content;
    card.append(node);
  }
  return card;
}

function renderMetrics(data) {
  $("metricsContent").replaceChildren();
  if (!data.started) {
    $("metricsStatus").textContent = "这段交谈尚未开始，完成第一轮后再查看。";
    return;
  }
  const turns = data.turns || {};
  const runs = data.runs || {};
  const metrics = runs.metrics || {};
  const grid = document.createElement("div");
  grid.className = "metric-grid";
  grid.append(
    metricCard("已落库轮次", metricNumber(turns.recorded_turns), "来自当前玩家的轮次日志"),
    metricCard("近期运行记录", metricNumber(runs.record_count), "从全局最近 200 条中筛选"),
    metricCard("回复／保存失败", metricNumber(runs.failure_count), `另有拒绝／超时 ${runs.admission_rejected_count ?? 0}，取消 ${runs.cancelled_count ?? 0}`),
    metricCard("首片段耗时 · 中位数", metricNumber(metrics.first_token_ms?.p50, true), `服务端采集，样本 ${metrics.first_token_ms?.n ?? 0}`),
    metricCard("回复完成 · 中位数", metricNumber(metrics.reply_ms?.p50, true), `包含排队，样本 ${metrics.reply_ms?.n ?? 0}`),
    metricCard("回复后保存 · 中位数", metricNumber(metrics.save_ms?.p50, true), `样本 ${metrics.save_ms?.n ?? 0}，缺失不记作 0`),
  );
  $("metricsContent").append(grid);
  const title = document.createElement("h3");
  title.className = "metric-section-title";
  title.textContent = "各阶段耗时";
  const table = document.createElement("table");
  table.className = "metric-table";
  const heading = document.createElement("tr");
  for (const value of ["阶段", "样本", "中位数", "p95"]) {
    const th = document.createElement("th"); th.textContent = value; heading.append(th);
  }
  table.append(heading);
  const rows = [["排队", metrics.queue_ms], ["运行总时长", metrics.duration_ms], ...Object.entries(runs.nodes || {})];
  for (const [name, stats] of rows) {
    const row = document.createElement("tr");
    for (const value of [name, stats?.n ?? 0, metricNumber(stats?.p50, true), metricNumber(stats?.p95, true)]) {
      const cell = document.createElement("td"); cell.textContent = value; row.append(cell);
    }
    table.append(row);
  }
  const note = document.createElement("p");
  note.className = "work-caption";
  note.textContent = `已落库轮次的 token 记录值合计：${metricNumber(turns.tokens?.total)}。不含未落库失败，旧代码可能将缺失用量记为 0，不能作为完整账单；未配置价格，不计算金额。小样本 p95 仅供排查，不是服务承诺。旧记录未采集的分段耗时显示为暂无。`;
  $("metricsContent").append(title, table, note);
  $("metricsStatus").textContent = "已更新 · 运行记录是有限窗口，轮次日志只包含成功写入的记录。";
}

async function loadMetrics() {
  const version = viewVersion;
  $("refreshMetricsBtn").disabled = true;
  $("metricsStatus").textContent = "正在读取统计……";
  try {
    const data = await requestJson(`/session/metrics?session_id=${encodeURIComponent(sessionId)}`);
    if (version === viewVersion) renderMetrics(data);
  } catch {
    $("metricsStatus").textContent = "统计暂时无法读取，请稍后刷新。";
  } finally { $("refreshMetricsBtn").disabled = false; }
}

$("manageMemoryBtn").addEventListener("click", async () => {
  closeMemoryForms();
  $("memoryDialog").showModal();
  $("memoryStatus").textContent = "正在读取当前生效的事实……";
  try { await loadManagedMemories(); $("memoryStatus").textContent = "只展示当前旅人的生效事实。"; }
  catch { $("memoryStatus").textContent = "暂时无法读取，请关闭后重试。"; }
});
$("closeMemoryBtn").addEventListener("click", () => $("memoryDialog").close());
$("cancelMemoryEdit").addEventListener("click", closeMemoryForms);
$("cancelMemoryDisable").addEventListener("click", closeMemoryForms);
$("memoryEditForm").addEventListener("submit", (event) => { event.preventDefault(); changeManagedMemory("edit"); });
$("confirmMemoryDisable").addEventListener("click", () => changeManagedMemory("disable"));
$("metricsBtn").addEventListener("click", () => { $("metricsDialog").showModal(); loadMetrics(); });
$("closeMetricsBtn").addEventListener("click", () => $("metricsDialog").close());
$("refreshMetricsBtn").addEventListener("click", loadMetrics);
loadHistory();
