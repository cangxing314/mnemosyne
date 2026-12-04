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
let pendingSend = null;
let activeVoiceTurn = null;
let pendingCourier = null;
let pendingForge = null;
let forge = null;
let worldBusy = false;
let journalReady = false;
let started = false;
let journalUpdate = 0;
let replayUpdate = 0;
const EMPTY_CASE = {
  stage: 0, letter_status: "not_sent", commission_status: "unoffered",
  introduced: false, can_deliver: false, has_pendant: false, clues: [],
};
let investigation = EMPTY_CASE;
let questAction = null;
let questExtra = null;

function newSessionId() {
  return window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

let sessionId = newSessionId();
let regularSessionId = sessionId;
let regularDraft = "";
let demoActive = false;
try {
  regularSessionId = localStorage.getItem("laochen_session") || regularSessionId;
  localStorage.setItem("laochen_session", regularSessionId);
  sessionId = window.sessionStorage?.getItem("laochen_forge_demo") || regularSessionId;
  demoActive = sessionId !== regularSessionId;
} catch { /* 当前页面仍可继续。 */ }

function setSession(token, demo = demoActive) {
  sessionId = token;
  demoActive = demo;
  pendingSend = null;
  activeVoiceTurn = null;
  pendingCourier = null;
  pendingForge = null;
  if (!demo) regularSessionId = token;
  try {
    if (demo) window.sessionStorage?.setItem("laochen_forge_demo", token);
    else {
      localStorage.setItem("laochen_session", token);
      window.sessionStorage?.removeItem("laochen_forge_demo");
    }
  } catch { /* 当前页面仍可继续。 */ }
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
  sendBtn.disabled = busy || worldBusy || !ready || !box.value.trim();
  box.disabled = !ready;
  $("inputCount").textContent = `${box.value.length} / 2000`;
  document.querySelectorAll("[data-prompt]").forEach((button) => {
    button.disabled = busy || worldBusy || !ready;
  });
  const sessionBusy = activeStreams > 0 || worldBusy;
  const gameBlocked = sessionBusy || !ready || !journalReady;
  $("resetBtn").disabled = sessionBusy || !ready;
  $("questAction").disabled = gameBlocked || !questAction;
  $("questPause").disabled = gameBlocked || !questExtra;
  $("followupBtn").disabled = gameBlocked || !started;
  $("courierAction").disabled = gameBlocked;
  $("courierClose").disabled = worldBusy;
  $("forgeEntry").disabled = gameBlocked;
  $("forgeClose").disabled = worldBusy;
  $("forgeConfirm").disabled = gameBlocked || !forge?.pending_quote;
  $("demoGuideEntry").disabled = gameBlocked;
  $("demoGuideClose").disabled = worldBusy;
  $("forgeReturn").disabled = sessionBusy;
  $("demoGuideReturn").disabled = sessionBusy;
  for (const id of ["forgeDemoSpare", "forgeDemoReserved",
    "demoInvestigation", "demoForgeSpare", "demoForgeReserved"]) $(id).disabled = gameBlocked;
  voice?.sync();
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
  let replay;
  if (who === "npc") {
    replay = document.createElement("button");
    replay.type = "button";
    replay.className = "message-replay";
    replay.textContent = "重听";
    replay.setAttribute("aria-label", "重听这条回复");
    replay.hidden = pending || !voice?.canReplay(text);
    replay.addEventListener("click", () => voice?.replay(body.textContent, replay));
    message.append(replay);
  }
  log.append(message);
  return { message, body, replay };
}

function setJournal(open) {
  $("journal").classList.toggle("open", open);
  $("journalBackdrop").hidden = !open;
  $("journalToggle").setAttribute("aria-expanded", String(open));
  if (open) $("journalClose").focus();
}

async function sessionJSON(path, token = sessionId, body) {
  const response = body === undefined
    ? await fetch(`${path}?session_id=${encodeURIComponent(token)}`, { cache: "no-store" })
    : await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: token, ...body }),
    });
  if (!response.ok) throw new Error("与铁匠铺同步失败");
  return response.json();
}

async function syncJournal() {
  const version = viewVersion;
  const update = ++journalUpdate;
  const token = sessionId;
  const [data, quest, forgeState] = await Promise.all([
    sessionJSON("/session/state", token),
    sessionJSON("/session/investigation", token),
    sessionJSON("/session/forge", token).catch(() => null),
  ]);
  if (version !== viewVersion || update !== journalUpdate) return;
  started = data.started;
  journalReady = true;
  investigation = quest;
  forge = forgeState;
  renderForge();
  renderJournal(data);
  renderQuest();
  updateSavingStatus();
  if ($("decisionLog").open) void refreshDecisions();
}

const QUEST_STAGES = ["等待线索", "追查线索", "已有方向", "已接下委托"];
const CLUE_KINDS = { rumor: "传闻", eyewitness: "玩家目击", letter: "孙六回信" };
const STEP_LABELS = {
  forge_quoted: "工单报价", forge_no_iron: "核对铁料", forge_no_slot: "核对排期",
  forge_over_budget: "核对预算", forge_unknown_order: "核对旧单", forge_already_scheduled: "工单已排期",
  offered: "提出委托", delivered: "交付铜牌", already_delivered: "已在背包",
  withdrawn: "暂缓交付", withdraw_after_delivery: "交付已完成",
  returned: "收回铜牌", already_returned: "已归还",
  no_direction: "追问线索", no_offer: "等待确认委托", no_pendant: "暂无可交付铜牌",
  remind_to_send: "提醒送信", ask_for_reply: "询问回信",
  reply_available: "准备核对回信", reply_verified: "已核对回信",
  letter_verified: "核对回信", letter_not_received: "尚未收到回信",
  clues_updated: "更新调查手记", overlapping_clues: "线索引文重叠", direction_not_in_quote: "核对去向",
  clue_recorded: "记录线索", duplicate_clue: "同一条线索", clue_retracted: "撤回线索",
  unclear_clue: "线索需要确认", unclear_correction: "确认要撤回的线索",
  quote_not_in_player_turn: "核对线索原话", no_matching_promise: "未找到有效送信约定",
};
const TOOL_LABELS = {
  tool_quote_forge_order: "核对铁匠工单", tool_get_world_state: "核对世界状态", tool_recall_memory: "查找记忆", tool_search_lore: "查询镇上消息",
  tool_transfer_item: "转移物品", tool_update_relationship: "调整信任", afu_commission: "核对委托条件",
};

function renderQuest() {
  const { stage, letter_status: letter, commission_status: commission, can_deliver: canDeliver,
    introduced, has_pendant: hasPendant, clues } = investigation;
  const discovered = introduced || stage > 0 || letter !== "not_sent" || canDeliver || hasPendant;
  const followup = (label, prompt) => ({ label, prompt });
  let hint;
  questAction = null;
  questExtra = null;
  if (commission === "returned") {
    hint = "铜牌已交还给老陈，委托记录留在手记里。";
  } else if (stage === 3 || hasPendant) {
    hint = hasPendant ? "学徒铜牌在你的随身物品里。见到阿福时，可以出示这块信物。" : "这次交付已记进手记。";
  } else if (stage === 2 && commission === "pending") {
    hint = "老陈想托你去王都时留意阿福。你可以接受，也可以先缓一缓。";
    questAction = followup("接受委托", "行，替你留意，我把牌子带上");
    questExtra = followup("先缓一缓", "等等，先别给我");
  } else if (stage === 2) {
    hint = "线索指向王都。告诉老陈你的行程，听听他想托你做什么。";
    questAction = followup("提起去王都", "我过阵子要去王都送货");
  } else if (letter === "received") {
    hint = "孙六的回信已经带回来了。请老陈核对，看看阿福往哪儿去了。";
    questAction = followup("把回信交给老陈看", "孙六的回信在这，你瞧一眼。");
  } else if (letter === "sent" || canDeliver) {
    hint = letter === "sent" ? "孙六已收到询问信。去街口取回信。" : "送信的约定已经记下。去街口找孙六。";
    questAction = { label: "去街口找孙六", street: true };
  } else if (!discovered) {
    hint = "炉边的木钉上挂着一副小号皮护手，掌心那层皮磨得发亮。";
    questAction = followup("问问这副护手", "炉边那副小号皮护手是谁留下的？");
  } else {
    hint = stage === 1 ? "老陈还在核对线索。可以请货郎孙六帮忙打听。"
      : "学徒阿福出门送货，三个月没回来。替老陈给货郎孙六捎封信，托他打听。";
    questAction = followup("答应给孙六送信", "我愿意替你给货郎孙六送信。");
  }

  $("questTitle").textContent = discovered ? "寻找阿福" : "炉边的线索";
  $("clueHeading").textContent = discovered ? "阿福的线索" : "调查线索";
  $("questStage").hidden = !discovered;
  $("questStage").textContent = commission === "returned" ? "铜牌已归还" : QUEST_STAGES[stage] || QUEST_STAGES[0];
  $("questStage").classList.toggle("complete", stage === 3);
  $("questHint").textContent = hint;
  $("questAction").hidden = !questAction;
  if (questAction) $("questAction").textContent = questAction.label;
  $("questPause").hidden = !questExtra;
  if (questExtra) $("questPause").textContent = questExtra.label;
  const list = $("clueList");
  list.replaceChildren();
  if (!clues.length) {
    const empty = document.createElement("li");
    empty.className = "section-caption";
    empty.textContent = "老陈还没记下线索。";
    list.append(empty);
  }
  for (const clue of clues) {
    const row = document.createElement("li");
    row.className = `clue-card${clue.correction_event_id ? " retracted" : ""}`;
    const label = document.createElement("span");
    label.textContent = CLUE_KINDS[clue.kind] || "线索";
    if (clue.correction_event_id) label.textContent += " · 已撤回";
    const quote = document.createElement("p");
    quote.textContent = clue.quote;
    row.append(label, quote);
    list.append(row);
  }
  if ($("courierDialog").open) renderCourier();
  updateInput();
}

function renderCourier() {
  const status = investigation.letter_status;
  const action = $("courierAction");
  action.hidden = status === "received" || status === "verified";
  action.textContent = status === "sent" ? "取回孙六的回信" : "把信交给孙六";
  $("courierText").textContent = status === "sent" ? "询问信已经交给孙六。他翻出往王都去的那本货簿，替你写好了回信。"
    : action.hidden ? "孙六把回信交给了你。带回铁匠铺，请老陈核对。"
      : "货郎孙六正在街口理货。把询问信交给他，请他帮忙打听阿福。";
}

function meetCourier() {
  renderCourier();
  $("courierError").hidden = true;
  $("courierDialog").showModal();
}

async function handleCourier() {
  if (worldBusy || !journalReady || activeStreams > 0) return;
  const operation = investigation.letter_status === "sent" ? "bring_back" : "deliver";
  const version = viewVersion;
  const token = sessionId;
  const requestId = pendingCourier?.operation === operation ? pendingCourier.id : newSessionId();
  pendingCourier = { operation, id: requestId };
  worldBusy = true;
  updateInput();
  const error = $("courierError");
  error.hidden = true;
  try {
    const result = await sessionJSON("/session/afu-letter", token, { operation, request_id: requestId });
    if (version !== viewVersion) return;
    pendingCourier = null;
    if (result.letter_status) {
      investigation = { ...investigation, letter_status: result.letter_status,
        can_deliver: result.letter_status === "not_sent" && investigation.can_deliver };
      renderQuest();
    }
    try { await syncJournal(); } catch { $("syncNote").textContent = "手记暂未同步。"; }
    if (!result.ok) {
      error.textContent = result.code === "no_matching_promise"
        ? "孙六还没见到这份约定，先回去和老陈说一声。"
        : result.code === "already_sent" ? "孙六已经收到信了，可以取回信。"
          : "孙六这会儿没有信可交给你。请核对手记里的进度。";
      error.hidden = false;
    }
  } catch {
    if (version !== viewVersion) return;
    error.textContent = "暂时没能确认。再点一次会沿用刚才的请求。";
    error.hidden = false;
  } finally {
    worldBusy = false;
    updateInput();
  }
}

async function refreshDecisions() {
  const token = sessionId;
  const version = viewVersion;
  const update = ++replayUpdate;
  const box = $("decisionList");
  try {
    const [rows, memories] = await Promise.all([
      sessionJSON("/session/decisions", token),
      sessionJSON("/session/memory", token),
    ]);
    if (version !== viewVersion || update !== replayUpdate) return;
    box.replaceChildren();
    const notes = new Map(memories.memories.map((memory) => [memory.id, memory]));
    const clues = new Map(investigation.clues.map((clue) => [clue.id, clue]));
    const recent = rows.filter((row) => row.steps.length).slice(0, 8);
    if (!recent.length) {
      const empty = document.createElement("p");
      empty.className = "section-caption";
      empty.textContent = "还没有工具回执。和老陈聊聊阿福，或带回孙六的信。";
      box.append(empty);
    }
    for (const turn of recent) {
      const card = document.createElement("article");
      card.className = "decision-turn";
      const message = document.createElement("p");
      message.textContent = turn.message || STEP_LABELS[turn.outcome] || "手记";
      const steps = document.createElement("ul");
      steps.className = "decision-steps";
      const shownClues = new Set();
      for (const step of turn.steps) {
        const row = document.createElement("li");
        const label = document.createElement("span");
        label.textContent = STEP_LABELS[step.code] || TOOL_LABELS[step.tool] || "工具回执";
        const evidence = document.createElement("p");
        const parts = [];
        if (step.memory_id) {
          const note = notes.get(step.memory_id);
          const quote = note?.source?.quote || note?.text;
          parts.push(`引用第 ${step.memory_version} 版约定${quote ? `「${quote}」` : ""}`);
        }
        for (const id of [step.id, ...(step.clue_ids || [])]) {
          const clue = clues.get(id);
          if (!clue || shownClues.has(id)) continue;
          shownClues.add(id);
          const kind = CLUE_KINDS[clue.kind] || "线索";
          const withdrawn = step.retracted_clue_ids?.includes(id);
          parts.push(`${withdrawn ? "撤回" : ""}${kind}「${clue.quote}」`);
        }
        if (step.holder) {
          const item = step.item_key === "apprentice_pendant" || step.tool === "afu_commission" ? "铜牌" : "物品";
          parts.push(`${item}${step.holder === "npc" ? "归老陈" : "在旅人背包"}`);
        }
        if (step.action_id) parts.push("动作已留档");
        row.append(label);
        if (parts.length) {
          evidence.textContent = parts.join(" · ");
          row.append(evidence);
        }
        steps.append(row);
      }
      card.append(message, steps);
      box.append(card);
    }
  } catch {
    if (version !== viewVersion || update !== replayUpdate) return;
    const error = document.createElement("p");
    error.className = "section-caption";
    error.textContent = "暂时无法读到决策记录。合上后再展开试试。";
    box.replaceChildren(error);
  }
}

const FORGE_DAYS = ["今日", "明日"];

function setForgeStatus(text) {
  $("forgeStatus").textContent = text;
  $("forgeStatus").hidden = !text;
}

function renderForge() {
  const quote = forge?.pending_quote;
  $("forgeEntry").textContent = quote ? "工单待确认" : "铁匠工单";
  $("forgeReturn").hidden = !demoActive;
  $("demoGuideReturn").hidden = !demoActive;
  $("forgeQuote").hidden = !quote;
  $("forgeStock").textContent = forge
    ? `可用普通铁料 ${forge.available_iron} 份 · 猎户预留 ${forge.reserved_iron} 份`
    : "暂时无法读取工单和铁料。";
  $("forgeCatalog").textContent = forge ? Object.values(forge.catalog).map(work => `${work.name} ${work.price} 铜`).join(" · ") : "";
  const orders = $("forgeOrders");
  orders.replaceChildren();
  if (forge && !forge.orders.length) {
    const empty = document.createElement("li");
    empty.textContent = "你还没有工单。";
    orders.append(empty);
  }
  for (const order of forge?.orders ?? []) {
    const row = document.createElement("li");
    const status = order.status === "paused" ? "已暂停" : `${FORGE_DAYS[order.delivery_day]}交货`;
    row.textContent = `#${order.id} ${order.name} · ${status} · ${order.price} 铜`;
    orders.append(row);
  }
  if (quote) {
    const pause = quote.pause_order ? `。同时暂停 #${quote.pause_order.id} ${quote.pause_order.name}` : "";
    $("forgeQuoteText").textContent = `${quote.name} · ${quote.price} 铜 · ${FORGE_DAYS[quote.delivery_day]}交货 · 用 ${quote.iron} 份普通铁料${pause}。`;
  }
}

async function confirmForgeOrder() {
  const quote = forge?.pending_quote;
  if (!quote || worldBusy || activeStreams || !journalReady) return;
  if (pendingForge?.quoteId !== quote.quote_id) {
    pendingForge = { quoteId: quote.quote_id, requestId: newSessionId() };
  }
  worldBusy = true;
  updateInput();
  setForgeStatus("");
  try {
    const result = await sessionJSON("/session/forge-confirm", sessionId, {
      quote_id: quote.quote_id, request_id: pendingForge.requestId,
    });
    pendingForge = null;
    if (result.ok) {
      setForgeStatus(`工单 #${result.order.id} 已保存。`);
    } else {
      setForgeStatus("这份报价已失效。回到交谈，请老陈重新报价。");
    }
    forge = { ...forge, pending_quote: null };
    renderForge();
    try { await syncJournal(); } catch { setForgeStatus("操作已返回，暂时无法同步工单。刷新后可核对。"); }
  } catch {
    setForgeStatus("暂时没能确认。可以再点一次确认排期。");
  } finally {
    worldBusy = false;
    updateInput();
  }
}

async function startDemo(preset = null) {
  if (worldBusy || activeStreams || !journalReady) return;
  const guide = $("demoGuide");
  const fromGuide = guide.open;
  const status = fromGuide ? setDemoGuideStatus : setForgeStatus;
  worldBusy = true;
  updateInput();
  status("");
  try {
    const token = newSessionId();
    if (preset) await sessionJSON("/session/forge-demo", token, { preset });
    if (!demoActive) regularDraft = box.value;
    box.value = "";
    setSession(token, true);
    await loadHistory();
    if (!ready || !journalReady) {
      status("对话暂时没连上。回到聊天后可以重新连接。");
    } else if (fromGuide) {
      guide.close();
      setStatus(preset ? "工单试玩已开始。向老陈说明你想怎样改单。" : "调查试玩已开始。先问问炉边的护手。");
    } else {
      setForgeStatus("对照存档已打开。关闭工单面板，就能向老陈提出改单。");
    }
  } catch {
    status("暂时没能开始试玩，请再试一次。");
  } finally {
    worldBusy = false;
    updateInput();
  }
}

function setDemoGuideStatus(text) {
  $("demoGuideStatus").textContent = text;
  $("demoGuideStatus").hidden = !text;
}

function returnToRegularSession(dialog) {
  box.value = regularDraft;
  regularDraft = "";
  setSession(regularSessionId, false);
  dialog.close();
  void loadHistory();
}

async function followupConversation() {
  if (!started || worldBusy || !journalReady || activeStreams > 0) return;
  worldBusy = true;
  updateInput();
  try {
    const result = await sessionJSON("/session/followup", sessionId, {});
    setSession(result.session_id);
    setJournal(false);
    await loadHistory();
  } catch {
    showNotice("暂时没能另开对话，请稍后再试。");
  } finally {
    worldBusy = false;
    updateInput();
  }
}

function chooseQuest(action) {
  if (!action || worldBusy || !journalReady || activeStreams > 0 || !ready) return;
  if (action.street) meetCourier();
  else void send(action.prompt);
}

function renderJournal(data) {
  turns = Math.max(turns, data.turns);
  $("turnCount").textContent = turns;
  $("suggestions").hidden = started || turns > 0;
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
  voice?.reset();
  started = false;
  journalReady = false;
  investigation = EMPTY_CASE;
  forge = null;
  renderForge();
  $("decisionList").replaceChildren();
  renderQuest();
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
    turns = history.filter((item) => item.who === "user").length;
    $("turnCount").textContent = turns;
    $("suggestions").hidden = turns > 0;
    ready = true;
    showNotice("");
    setConnection("", "已连接");
    setStatus(turns ? "炉火还暖着，接着聊吧。" : "炉火还暖着，想聊些什么？");
    try { await syncJournal(); } catch { $("syncNote").textContent = "手记暂未同步，下轮交谈后会重试。"; }
    if (version !== viewVersion) return;
    if (!history.length && !log.children.length) {
      addMessage("npc", started ? "（老陈把锤子搁下。）回来了？接着说。"
        : "（老陈在打铁，头也没抬）\n生面孔。有事说事。");
    }
    $("prologue").open = !started && !history.length;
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
async function readReply(response, onToken, onReplyDone, onWaiting, onActionPending) {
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
    else if (type === "reply_done") {
      const payload = JSON.parse(data);
      onReplyDone(payload.reply, payload.replayed === true);
    }
    else if (type === "waiting") onWaiting(JSON.parse(data) || {});
    else if (type === "action_pending") onActionPending(JSON.parse(data).message);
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

async function send(prompt, { voiceInput = false, timing } = {}) {
  const fromComposer = !voiceInput && (typeof prompt !== "string" || box.value.trim() === prompt);
  const text = typeof prompt === "string" ? prompt : box.value.trim();
  if (!text || busy || worldBusy || !ready) return;
  const spokenReply = voice?.beginReply(timing);
  const requestId = ++latestRequest;
  const turnId = pendingSend?.text === text ? pendingSend.id : newSessionId();
  pendingSend = { text, id: turnId };
  if (voiceInput) activeVoiceTurn = turnId;
  const version = viewVersion;
  const current = () => version === viewVersion;
  const latest = () => current() && requestId === latestRequest;
  activeStreams += 1;
  busy = true;
  if (fromComposer) box.value = "";
  updateInput();
  showNotice("");
  $("suggestions").hidden = true;
  const userMessage = addMessage("user", text);
  const reply = addMessage("npc", "", true);
  let received = false;
  let replyDone = false;
  let replayed = false;
  function finishReply(finalText, wasReplayed = false) {
    if (!current() || replyDone) return;
    replayed = wasReplayed;
    replyDone = true;
    if (pendingSend?.id === turnId) pendingSend = null;
    reply.body.textContent = finalText || "（老陈沉默了一会儿，没有回答。）";
    reply.replay.hidden = !voice?.canReplay(finalText || "");
    reply.message.classList.remove("pending");
    turns += 1;
    $("turnCount").textContent = turns;
    savingCount += 1;
    updateSavingStatus();
    if (latest() && !replayed) {
      busy = false;
      voice?.finishReply(spokenReply, finalText || "");
      setStatus(voice?.active ? "文字回复已收到。" : "老陈说完了，可以接着聊。");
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
      body: JSON.stringify({ message: text, session_id: sessionId, request_id: turnId,
        ...(voiceInput ? { voice: true } : {}) }),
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
      if (latest()) voice?.addReplyToken(spokenReply, token);
      scrollDown();
    }, finishReply, ({ ahead } = {}) => {
      if (latest()) setStatus(ahead ? `前面还有 ${ahead} 轮，正在排队……` : "话已经送到，上一轮记忆保存后就会回应。");
    }, (message) => {
      if (!latest()) return;
      setStatus("老陈准备交付铜牌，可以在交付前改口。");
      voice?.announce(message);
    });
    if (!current()) return;
    if (replayed) {
      await loadHistory();
      return;
    }
    // 兼容没有 reply_done 的旧服务。
    if (!replyDone) finishReply(received ? reply.body.textContent : "");
    savingCount = Math.max(0, savingCount - 1);
    if (latest()) setConnection("", "已连接");
    try { await syncJournal(); } catch { $("syncNote").textContent = "交谈已结束，手记暂未同步。"; }
    if (latest()) setStatus(voice?.active ? "这一轮已保存。" : "这一轮交谈已结束。你还想问些什么？");
  } catch (error) {
    if (!current()) return;
    if (latest() && !replyDone) voice?.interrupt();
    const waitPhase = error && (error.phase === "busy" || error.phase === "queue");
    if (waitPhase) {
      // 这一轮没真正开始：撤掉两条气泡，把话还回输入框，等空位再发
      userMessage.message.remove();
      reply.message.remove();
      if (voiceInput) keepVoiceDraft(text);
      else if (!box.value.trim()) box.value = text;
      showNotice(error.message || "店里正忙，稍后再发。", false);
      setConnection("", "已连接");
      if (latest()) setStatus("等前面这轮说完，再发一次。");
      return;
    }
    if (replyDone) savingCount = Math.max(0, savingCount - 1);
    else {
      reply.message.classList.add("interrupted");
      if (latest()) {
        if (voiceInput) keepVoiceDraft(text);
        else if (!box.value.trim()) box.value = text;
      }
    }
    if (error?.phase === "conflict" && pendingSend?.id === turnId) pendingSend = null;
    if (!received && !replyDone) reply.body.textContent = "这次没能听到老陈的回应。";
    const note = document.createElement("span");
    note.className = "message-note";
    note.textContent = replyDone ? "回复已完成 · 记忆保存暂未确认" : received ? "连接中断 · 这段回应可能尚未保存" : "发送未完成";
    reply.message.append(note);
    const detail = ["reply", "saving", "conflict"].includes(error?.phase) ? error.message : "";
    showNotice(detail || "交谈中断，本轮可能尚未保存。请先重新连接，核对记录后继续。", true);
    setConnection("offline", "交谈中断");
    if (latest()) setStatus("重新连接后，可以继续交谈。");
    ready = false;
    voice?.stopLive("交谈中断，麦克风已关闭。", true);
  } finally {
    reply.message.classList.remove("pending");
    activeStreams -= 1;
    if (activeVoiceTurn === turnId) activeVoiceTurn = null;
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
$("questAction").addEventListener("click", () => chooseQuest(questAction));
$("questPause").addEventListener("click", () => chooseQuest(questExtra));
$("questJournal").addEventListener("click", () => {
  if (!window.matchMedia("(min-width: 1181px)").matches) setJournal(true);
  $("clueHeading").focus();
});
$("forgeEntry").addEventListener("click", () => {
  setForgeStatus("");
  renderForge();
  $("forgeDialog").showModal();
});
$("forgeClose").addEventListener("click", () => $("forgeDialog").close());
$("forgeDialog").addEventListener("cancel", event => { if (worldBusy) event.preventDefault(); });
$("forgeConfirm").addEventListener("click", confirmForgeOrder);
$("forgeDemoSpare").addEventListener("click", () => startDemo("spare"));
$("forgeDemoReserved").addEventListener("click", () => startDemo("reserved_only"));
$("forgeReturn").addEventListener("click", () => returnToRegularSession($("forgeDialog")));
$("demoGuideEntry").addEventListener("click", () => {
  setDemoGuideStatus("");
  $("demoGuide").showModal();
});
$("demoGuideClose").addEventListener("click", () => $("demoGuide").close());
$("demoGuide").addEventListener("cancel", (event) => { if (worldBusy) event.preventDefault(); });
$("demoInvestigation").addEventListener("click", () => startDemo());
$("demoForgeSpare").addEventListener("click", () => startDemo("spare"));
$("demoForgeReserved").addEventListener("click", () => startDemo("reserved_only"));
$("demoGuideReturn").addEventListener("click", () => returnToRegularSession($("demoGuide")));
$("decisionLog").addEventListener("toggle", () => {
  if ($("decisionLog").open) void refreshDecisions();
});
$("followupBtn").addEventListener("click", followupConversation);
$("courierAction").addEventListener("click", handleCourier);
$("courierClose").addEventListener("click", () => $("courierDialog").close());
$("courierDialog").addEventListener("cancel", (event) => {
  if (worldBusy) event.preventDefault();
});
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
  setSession(newSessionId(), false);
  $("resetDialog").close();
  turns = 0;
  renderJournal({ started: false, turns: 0, trust: 0, memories: [], items: [] });
  loadHistory();
});

function keepVoiceDraft(text) {
  const separator = box.value && !box.value.endsWith("\n") ? "\n" : "";
  box.value = (box.value + separator + text).slice(0, 2000);
  updateInput();
}

function canTalk() {
  return ready && !worldBusy && !["demoGuide", "forgeDialog", "courierDialog", "resetDialog"].some((id) => $(id).open);
}

function noteVoicePhrase(message) {
  if (!activeVoiceTurn) return;
  void sessionJSON("/voice/withdraw", sessionId, { target_request_id: activeVoiceTurn, message }).catch(() => {});
}

const voice = window.createLaochenVoice?.({
  record: $("voiceRecord"), autoRead: $("voiceAutoRead"),
  status: $("voiceStatus"), transcript: $("voiceTranscript"), channel: $("voiceChannel"),
  faceCanvas: $("voiceFace"), mic: $("voiceMic"), interruptButton: $("voiceInterrupt"),
  device: $("voiceDevice"), level: $("voiceLevel"), onPhrase: noteVoicePhrase,
  waiting: () => busy || activeStreams > 0,
  canListen: canTalk,
  canSend: () => canTalk() && !busy && activeStreams === 0,
  sendTranscript: (text, timing) => send(text, { voiceInput: true, timing }),
  keepDraft: keepVoiceDraft,
});
document.addEventListener("close", updateInput, true);
loadHistory();
