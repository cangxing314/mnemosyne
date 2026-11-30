const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 只模拟页面用到的 DOM 接口；发送、事件解析和状态逻辑直接执行 app.js。
class Element {
  constructor() {
    this.value = '';
    this.textContent = '';
    this.children = [];
    this.style = {};
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.events = new Map();
    this.classes = new Set();
    this.classList = {
      add: (name) => this.classes.add(name),
      remove: (name) => this.classes.delete(name),
      contains: (name) => this.classes.has(name),
      toggle: (name, value) => value ? this.classes.add(name) : this.classes.delete(name),
    };
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  cloneNode() { return new Element(); }
  addEventListener(name, listener) { this.events.set(name, listener); }
  showModal() { this.open = true; }
  close() { this.open = false; }
  click() { if (!this.disabled) return this.events.get("click")?.(); }
  setAttribute() {}
  focus() {}
}

const tick = () => new Promise((resolve) => setImmediate(resolve));
const journal = { started: false, turns: 0, trust: 0, memories: [], items: [] };

async function page(options = {}) {
  const nodes = new Map();
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  element('memoryList').firstElementChild = new Element();
  const streams = [];
  const requests = [];
  const courier = [];
  let history = [];
  let caseState = {
    stage: 0, letter_status: "not_sent", commission_status: "unoffered",
    can_deliver: false, has_pendant: false, clues: [], ...options.investigation,
  };
  let journalState = { ...journal, ...options.journal };
  let courierFailure = false;
  const decisions = options.decisions || [];
  const sources = options.sources || [];
  const context = vm.createContext({
    console, TextDecoder, TextEncoder, ReadableStream,
    window: { crypto: require('node:crypto').webcrypto, matchMedia: () => ({ matches: true, addEventListener() {} }) },
    localStorage: { getItem: () => 'test-session', setItem() {} },
    document: {
      getElementById: element,
      createElement: () => new Element(),
      createTextNode: (text) => ({ textContent: text }),
      querySelectorAll: () => [],
      querySelector: () => new Element(),
      addEventListener() {},
    },
    fetch: async (url, options) => {
      if (url.startsWith('/history')) return { ok: true, json: async () => history };
      if (url.startsWith('/session/state')) return { ok: true, json: async () => journalState };
      if (url.startsWith('/session/investigation')) return { ok: true, json: async () => caseState };
      if (url === '/session/afu-letter') {
        courier.push(JSON.parse(options.body));
        if (courierFailure) {
          courierFailure = false;
          throw new Error('connection interrupted');
        }
        const letterStatus = courier.at(-1).operation === 'deliver' ? 'sent' : 'received';
        caseState = { ...caseState, letter_status: letterStatus, can_deliver: false };
        return { ok: true, json: async () => ({ ok: true, letter_status: letterStatus }) };
      }
      if (url.startsWith('/session/decisions')) return { ok: true, json: async () => decisions };
      if (url.startsWith('/session/memory')) return { ok: true, json: async () => ({ memories: sources }) };
      requests.push(JSON.parse(options.body));
      return { ok: true, body: new ReadableStream({ start(controller) { streams.push(controller); } }) };
    },
  });
  const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
  vm.runInContext(source, context);
  await tick();
  function send(text) {
    element('box').value = text;
    return vm.runInContext('send()', context);
  }
  function event(index, type, data) {
    streams[index].enqueue(new TextEncoder().encode(`event: ${type}\ndata: ${JSON.stringify(data)}\n\n`));
  }
  function done(index) {
    streams[index].enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
    streams[index].close();
  }
  return {
    context, element, streams, requests, courier, send, event, done,
    setHistory(value) { history = value; },
    setInvestigation(value) { caseState = { ...caseState, ...value }; },
    setJournal(value) { journalState = { ...journalState, ...value }; },
    failCourierOnce() { courierFailure = true; },
  };
}

test('draft remains editable while the NPC is replying', async () => {
  const p = await page();
  const sending = p.send('你好');
  await tick();
  assert.equal(p.element('box').disabled, false);
  p.element('box').value = '先写下一句';
  vm.runInContext('updateInput()', p.context);
  assert.equal(p.element('sendBtn').disabled, true);
  p.event(0, 'reply_done', { reply: '听见了。' });
  await tick();
  assert.equal(p.element('sendBtn').disabled, false);
  assert.equal(p.element('box').value, '先写下一句');
  assert.equal(p.element('requestText').textContent, '老陈说完了，可以接着聊。');
  assert.match(p.element('syncNote').textContent, /正在保存/);
  p.done(0);
  await sending;
});

test('finishing an older save cannot unlock a new reply or erase its draft', async () => {
  const p = await page();
  const first = p.send('第一句');
  await tick();
  p.event(0, 'reply_done', { reply: '第一句回复' });
  await tick();
  const second = p.send('第二句');
  await tick();
  assert.equal(p.streams.length, 2);
  p.event(1, 'waiting', {});
  await tick();
  p.element('box').value = '第三句草稿';
  vm.runInContext('updateInput()', p.context);
  p.done(0);
  await first;
  assert.equal(p.element('box').value, '第三句草稿');
  assert.equal(p.element('sendBtn').disabled, true);
  assert.match(p.element('requestText').textContent, /上一轮记忆保存后/);
  p.event(1, 'reply_done', { reply: '第二句回复' });
  await tick();
  assert.equal(p.element('sendBtn').disabled, false);
  p.done(1);
  await second;
  assert.equal(Number(p.element('turnCount').textContent), 2);
});

test('a save failure keeps the completed reply visible', async () => {
  const p = await page();
  const sending = p.send('你好');
  await tick();
  p.event(0, 'reply_done', { reply: '听见了。' });
  await tick();
  p.event(0, 'error', { phase: 'saving', message: '保存失败' });
  p.streams[0].close();
  await sending;
  const reply = p.element('log').children.at(-1);
  assert.equal(reply.children[1].textContent, '听见了。');
  assert.equal(reply.classes.has('interrupted'), false);
  assert.match(reply.children.at(-1).textContent, /记忆保存暂未确认/);
  assert.equal(p.element('notice').hidden, false);
});

test('the visible opening clue survives unrelated small talk', async () => {
  const p = await page({ journal: { started: true, turns: 1 } });
  assert.equal(p.element('questTitle').textContent, '炉边的线索');
  assert.match(p.element('questHint').textContent, /小号皮护手/);
  assert.equal(p.element('questAction').textContent, '问问这副护手');
  assert.equal(p.element('questAction').disabled, false);
  p.element('questAction').click();
  await tick();
  assert.match(p.requests[0].message, /护手是谁留下的/);
  p.setInvestigation({ introduced: true });
  p.event(0, 'reply_done', { reply: '是我徒弟阿福的。' });
  p.done(0);
  await tick();
  assert.equal(p.element('questTitle').textContent, '寻找阿福');
  assert.equal(p.element('questAction').textContent, '答应给孙六送信');
  assert.equal(p.element('questPause').hidden, true);
});

test('courier retries reuse the action id and expose the next real quest action', async () => {
  const p = await page({ investigation: { can_deliver: true }, journal: { started: true } });
  assert.equal(p.element('questAction').textContent, '去街口找孙六');
  p.element('questAction').click();
  assert.equal(p.element('courierDialog').open, true);
  p.failCourierOnce();
  await p.element('courierAction').click();
  assert.equal(p.element('courierError').hidden, false);
  await p.element('courierAction').click();
  assert.equal(p.courier[0].request_id, p.courier[1].request_id);
  assert.equal(p.element('courierAction').textContent, '取回孙六的回信');

  await p.element('courierAction').click();
  assert.equal(p.courier[2].operation, 'bring_back');
  assert.equal(p.element('questAction').textContent, '把回信交给老陈看');
  p.element('courierClose').click();
  p.element('box').value = '这是一条还没发的草稿';
  p.element('questAction').click();
  await tick();
  assert.match(p.requests[0].message, /孙六的回信/);
  assert.equal(p.element('box').value, '这是一条还没发的草稿');
  p.setInvestigation({ stage: 2, letter_status: 'verified', commission_status: 'pending' });
  p.event(0, 'reply_done', { reply: '替我留意阿福。' });
  p.done(0);
  await tick();
  assert.equal(p.element('questStage').textContent, '已有方向');
  assert.equal(p.element('questAction').textContent, '接受委托');

  p.element('questAction').click();
  await tick();
  assert.match(p.requests[1].message, /把牌子带上/);
  p.setInvestigation({ stage: 3, commission_status: 'delivered', has_pendant: true });
  p.setJournal({ items: [{ name: '学徒铜牌', quantity: 1 }] });
  p.event(1, 'reply_done', { reply: '铜牌给你了。' });
  p.done(1);
  await tick();
  assert.equal(p.element('questStage').textContent, '已接下委托');
  assert.equal(p.element('questAction').hidden, true);
  assert.equal(p.element('itemList').children[0].children[0].textContent, '学徒铜牌');
});

test('decision replay shows the cited source instead of every recalled memory', async () => {
  const quote = '我改帮你把信送给孙六';
  const p = await page({
    decisions: [{
      message: '把铜牌给我', outcome: 'remind_to_send',
      memory_candidates: [{ id: 3 }, { id: 4 }],
      steps: [{ code: 'remind_to_send', memory_id: 4, memory_version: 2 }],
    }],
    sources: [{ id: 3, text: '一条无关记忆' }, { id: 4, source: { quote } }],
  });
  await vm.runInContext('refreshDecisions()', p.context);
  const card = p.element('decisionList').children[0];
  assert.equal(card.children[0].textContent, '把铜牌给我');
  assert.match(card.children[1].children[0].children[1].textContent, new RegExp(`第 2 版约定.*${quote}`));
  assert.doesNotMatch(card.children[1].children[0].children[1].textContent, /一条无关记忆/);
});

test('resending the same interrupted message reuses its request id', async () => {
  const p = await page();
  const message = '行，替你留意，我把牌子带上';
  const first = p.send(message);
  await tick();
  p.streams[0].close();
  await first;
  assert.equal(p.element('box').value, message);

  p.setHistory([
    { who: 'user', text: message },
    { who: 'npc', text: '铜牌给你了。' },
  ]);
  await vm.runInContext('loadHistory()', p.context);
  const retry = p.send(message);
  await tick();
  assert.equal(p.requests[1].request_id, p.requests[0].request_id);
  p.event(1, 'reply_done', { reply: '铜牌给你了。', replayed: true });
  p.done(1);
  await retry;
  assert.equal(Number(p.element('turnCount').textContent), 1);
});
