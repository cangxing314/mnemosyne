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
  addEventListener() {}
  setAttribute() {}
  focus() {}
}

const tick = () => new Promise((resolve) => setImmediate(resolve));
const journal = { started: false, turns: 0, trust: 0, memories: [], items: [] };

async function page() {
  const nodes = new Map();
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  element('memoryList').firstElementChild = new Element();
  const streams = [];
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
    fetch: async (url) => {
      if (url.startsWith('/history')) return { ok: true, json: async () => [] };
      if (url.startsWith('/session/state')) return { ok: true, json: async () => journal };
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
  return { context, element, streams, send, event, done };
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
