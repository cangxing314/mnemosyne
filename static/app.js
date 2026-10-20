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
  sendBtn.disabled = busy || !ready || !box.value.trim();
  box.disabled = !ready;
  $("inputCount").textContent = `${box.value.length} / 2000`;
  document.querySelectorAll("[data-prompt]").forEach((button) => {
    button.disabled = busy || !ready;
  });
  $("resetBtn").disabled = activeStreams > 0 || !ready;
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
    if (type === "error") throw new Error("本轮交谈中断");
    if (type === "token") onToken(JSON.parse(data).text);
    else if (type === "reply_done") onReplyDone(JSON.parse(data).reply);
    else if (type === "waiting") onWaiting();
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
  if (!text || busy || !ready) return;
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
  addMessage("user", text);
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
    }, finishReply, () => {
      if (latest()) setStatus("话已经送到，上一轮记忆保存后就会回应。");
    });
    if (!current()) return;
    // 兼容没有 reply_done 的旧服务。
    if (!replyDone) finishReply(received ? reply.body.textContent : "");
    savingCount = Math.max(0, savingCount - 1);
    if (latest()) setConnection("", "已连接");
    try { await syncJournal(); } catch { $("syncNote").textContent = "交谈已结束，手记暂未同步。"; }
    if (latest()) setStatus("这一轮交谈已结束。你还想问些什么？");
  } catch {
    if (!current()) return;
    if (replyDone) savingCount = Math.max(0, savingCount - 1);
    else reply.message.classList.add("interrupted");
    if (!received && !replyDone) reply.body.textContent = "这次没能听到老陈的回应。";
    const note = document.createElement("span");
    note.className = "message-note";
    note.textContent = replyDone ? "回复已完成 · 记忆保存暂未确认" : received ? "连接中断 · 这段回应可能尚未保存" : "发送未完成";
    reply.message.append(note);
    showNotice("交谈中断，本轮可能尚未保存。请先重新连接，核对记录后继续。", true);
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
loadHistory();
