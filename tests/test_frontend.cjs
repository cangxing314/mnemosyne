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
  click(event = { detail: 0 }) { if (!this.disabled) return this.events.get("click")?.(event); }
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
  const forgeRequests = [];
  const demoRequests = [];
  const voiceWithdrawals = [];
  const saveStorage = new Map([['laochen_session', 'test-session']]);
  const tabStorage = new Map();
  const storage = (values) => ({
    getItem: (key) => values.get(key) || null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  });
  let forgeFailure = false;
  let history = [];
  let caseState = {
    stage: 0, letter_status: "not_sent", commission_status: "unoffered",
    can_deliver: false, has_pendant: false, clues: [], ...options.investigation,
  };
  let journalState = { ...journal, ...options.journal };
  let courierFailure = false;
  const failDemoHistory = options.demoHistoryFailure;
  const cloudVoice = options.cloudVoice === true;
  const playbackBass = options.playbackBass;
  const decisions = options.decisions || [];
  const sources = options.sources || [];
  const context = vm.createContext({
    console, TextDecoder, TextEncoder, ReadableStream, URLSearchParams,
    window: { crypto: require('node:crypto').webcrypto, matchMedia: () => ({ matches: true, addEventListener() {} }),
      sessionStorage: storage(tabStorage), ...options.browserVoice },
    localStorage: storage(saveStorage),
    document: {
      getElementById: element,
      createElement: () => new Element(),
      createTextNode: (text) => ({ textContent: text }),
      querySelectorAll: () => [],
      querySelector: () => new Element(),
      addEventListener() {},
    },
    fetch: async (url, options) => {
      if (url === '/voice/config') return { ok: true, json: async () => ({ streaming: cloudVoice, playback_bass_db: playbackBass }) };
      if (url.startsWith('/history')) {
        const session = new URLSearchParams(url.split('?')[1]).get('session_id');
        if (failDemoHistory && session !== 'test-session') return { ok: false };
        return { ok: true, json: async () => history };
      }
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
      if (url.startsWith('/session/forge?')) return { ok: true, json: async () => journalState.forge ?? null };
      if (url === '/voice/withdraw') {
        voiceWithdrawals.push(JSON.parse(options.body));
        return { ok: true, json: async () => ({ ok: true }) };
      }
      if (url === '/session/forge-demo') {
        demoRequests.push(JSON.parse(options.body));
        return { ok: true, json: async () => ({ ok: true }) };
      }
      if (url === '/session/forge-confirm') {
        forgeRequests.push(JSON.parse(options.body));
        if (forgeFailure) {
          forgeFailure = false;
          throw new Error('connection interrupted');
        }
        const order = { id: 12, name: '修镰刀', status: 'queued', delivery_day: 0, price: 12 };
        const oldOrder = { ...journalState.forge.orders[0], status: 'paused' };
        journalState = { ...journalState, forge: { ...journalState.forge, pending_quote: null,
          available_iron: 0, orders: [oldOrder, order] } };
        return { ok: true, json: async () => ({ ok: true, order }) };
      }
      if (url.startsWith('/session/decisions')) return { ok: true, json: async () => decisions };
      if (url.startsWith('/session/memory')) return { ok: true, json: async () => ({ memories: sources }) };
      requests.push(JSON.parse(options.body));
      return { ok: true, body: new ReadableStream({ start(controller) { streams.push(controller); } }) };
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/voice.js'), 'utf8'), context);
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
    context, element, streams, requests, courier, forgeRequests, send, event, done,
    demoRequests, voiceWithdrawals, saveStorage, tabStorage,
    setHistory(value) { history = value; },
    setInvestigation(value) { caseState = { ...caseState, ...value }; },
    setJournal(value) { journalState = { ...journalState, ...value }; },
    failCourierOnce() { courierFailure = true; },
    failForgeOnce() { forgeFailure = true; },
  };
}

function fakeSpeech() {
  const recordings = [];
  const spoken = [];
  const timers = new Map();
  const microphones = [];
  let sequence = 0;
  let cancelled = 0;
  class Recognition {
    constructor() { recordings.push(this); this.aborts = 0; }
    start(track) { this.track = track; }
    abort() { this.aborts += 1; }
  }
  return {
    options: {
      webkitSpeechRecognition: Recognition,
      navigator: { mediaDevices: { async getUserMedia(constraints) {
        const track = {
          constraints, stopped: false, stop() { this.stopped = true; }, addEventListener() {},
        };
        microphones.push(track);
        return { getAudioTracks: () => [track] };
      } } },
      SpeechSynthesisUtterance: class Utterance { constructor(text) { this.text = text; } },
      speechSynthesis: {
        getVoices: () => [{ lang: "zh-CN", name: "中文" }],
        speak: (utterance) => spoken.push(utterance),
        cancel: () => { cancelled += 1; },
      },
      addEventListener() {},
      setTimeout(callback, delay) {
        const id = ++sequence;
        timers.set(id, { callback, delay });
        return id;
      },
      clearTimeout(id) { timers.delete(id); },
    },
    recordings, spoken, microphones,
    cancellationCount: () => cancelled,
    runTimers(delay) {
      for (const [id, timer] of [...timers]) {
        if (timer.delay === delay && timers.delete(id)) timer.callback();
      }
    },
  };
}

function speechResult(text, isFinal = true, history = []) {
  const final = (transcript) => Object.assign([{ transcript }], { isFinal: true });
  return { resultIndex: history.length,
    results: [...history.map(final), Object.assign([{ transcript: text }], { isFinal })] };
}

async function startVoice(p, speech) {
  await p.element('voiceRecord').click();
  const engine = speech.recordings.at(-1);
  engine.onstart();
  return engine;
}

test('live voice shows interim text, auto-sends once, and reads the first sentence before reply completion', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  p.element('box').value = '留下这份文字草稿。';
  const engine = await startVoice(p, speech);
  assert.equal(engine.lang, 'zh-CN');
  assert.equal(engine.continuous, true);
  assert.equal(engine.interimResults, true);
  assert.equal(engine.track.constraints.audio.echoCancellation, true);
  assert.equal(p.element('voiceChannel').hidden, false);
  assert.equal(p.element('voiceMic').textContent, '暂停麦克风');
  engine.onresult(speechResult('今晚修', false));
  assert.equal(p.element('voiceTranscript').textContent, '今晚修');
  assert.equal(p.requests.length, 0);
  const instruction = '今晚修镰刀，别用预留铁';
  engine.onresult(speechResult(instruction));
  engine.onresult(speechResult(instruction));
  assert.equal(p.requests.length, 0);
  speech.runTimers(650);
  await tick();
  assert.equal(p.requests.length, 1);
  assert.equal(p.requests[0].message, instruction);
  assert.equal(p.element('box').value, '留下这份文字草稿。');

  p.event(0, 'token', { text: '（老陈把锤子搁下。' });
  await tick();
  assert.equal(speech.spoken.length, 0);
  p.event(0, 'token', { text: '）“修镰刀要' });
  await tick();
  assert.equal(speech.spoken.length, 0);
  p.event(0, 'token', { text: '十二铜。' });
  await tick();
  assert.equal(speech.spoken[0].text, '修镰刀要十二铜。');
  p.event(0, 'reply_done', { reply: '（老陈把锤子搁下。）“修镰刀要十二铜。请核对工单。”' });
  p.done(0);
  await tick();
  speech.spoken[0].onend();
  await tick();
  assert.deepEqual(speech.spoken.map((item) => item.text), ['修镰刀要十二铜。', '请核对工单。']);
});

test('speaking during a reply stops further audio, ignores matching echo, and queues one next turn', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  const engine = await startVoice(p, speech);
  const first = '这副护手是谁的';
  engine.onresult(speechResult(first));
  speech.runTimers(650);
  await tick();
  p.event(0, 'token', { text: '“这副护手是阿福的。' });
  await tick();
  assert.equal(speech.spoken.length, 1);

  engine.onresult(speechResult('护手是阿福的', true, [first]));
  speech.runTimers(650);
  assert.equal(speech.cancellationCount(), 0);
  assert.equal(p.requests.length, 1);
  const next = '等一下，我想问他去哪了';
  engine.onresult(speechResult(next, false, [first, '护手是阿福的']));
  assert.equal(speech.cancellationCount(), 1);
  engine.onresult(speechResult(next, true, [first, '护手是阿福的']));
  speech.runTimers(650);
  await tick();
  assert.equal(p.requests.length, 1);
  assert.equal(p.voiceWithdrawals.length, 1);
  assert.equal(p.voiceWithdrawals[0].target_request_id, p.requests[0].request_id);
  p.event(0, 'token', { text: '他还没回来。' });
  p.event(0, 'reply_done', { reply: '“这副护手是阿福的。他还没回来。”' });
  await tick();
  assert.equal(speech.spoken.length, 1);
  assert.equal(p.requests.length, 1);
  p.done(0);
  await tick();
  assert.equal(p.requests.length, 2);
  assert.equal(p.requests[1].message, next);
  assert.equal(p.requests[1].session_id, p.requests[0].session_id);
  p.event(1, 'reply_done', { reply: '他出去送货了。' });
  p.done(1);
  await tick();
  assert.equal(speech.spoken[1].text, '他出去送货了。');
});

test('microphone denial preserves drafts, and switching views releases the track and discards late speech', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  p.element('box').value = '保留文字草稿';
  const first = await startVoice(p, speech);
  first.onerror({ error: 'not-allowed' });
  assert.match(p.element('voiceStatus').textContent, /麦克风权限/);
  assert.equal(speech.microphones[0].stopped, true);
  assert.equal(p.element('voiceRecord').disabled, false);

  await p.element('voiceMic').click();
  const second = speech.recordings.at(-1);
  second.onstart();
  second.onresult(speechResult('还没发送的语音'));
  await vm.runInContext('loadHistory()', p.context);
  assert.equal(second.aborts, 1);
  assert.equal(speech.microphones[1].stopped, true);
  second.onresult(speechResult('旧存档的迟到语音'));
  second.onend();
  speech.runTimers(650);
  assert.equal(p.element('box').value, '保留文字草稿');
  assert.equal(p.requests.length, 0);
});

test('live recognition restarts on a clean disconnect and manual stop retains only final unsent text', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  const first = await startVoice(p, speech);
  first.onerror({ error: 'no-speech' });
  first.onend();
  speech.runTimers(250);
  const second = speech.recordings[1];
  second.onstart();
  assert.equal(second.track, first.track);
  p.element('box').value = '原来的字';
  second.onresult(speechResult('已识别的字'));
  await p.element('voiceMic').click();
  second.onresult(speechResult('不应保留的字'));
  speech.runTimers(650);
  assert.equal(p.element('box').value, '原来的字\n已识别的字');
  assert.equal(p.requests.length, 0);
  assert.equal(speech.microphones[0].stopped, true);
});

test('speaker volume and an echoed transcription do not silence successive live turns', async () => {
  const speech = fakeSpeech();
  let samples;
  speech.options.createForgeAudio = () => ({
    async unlock() {},
    async monitor(_track, receive) { samples = receive; return () => {}; },
  });
  const p = await page({ browserVoice: speech.options });
  const engine = await startVoice(p, speech);
  const echoHistory = [];
  for (let turn = 0; turn < 6; turn += 1) {
    const sent = p.send("接着说镇上的事。" + turn);
    await tick();
    const spoken = "过了镇口，还能看见一排老梧桐。";
    p.event(turn, 'token', { text: '“' + spoken });
    await tick();
    const utterance = speech.spoken.at(-1);
    assert.equal(utterance.text, spoken);
    utterance.onstart();
    for (let i = 0; i < 4; i += 1) samples({ level: 0.12 });
    const echo = spoken.replace('梧桐', '梧同');
    engine.onresult(speechResult(echo, true, echoHistory));
    echoHistory.push(echo);
    speech.runTimers(650);
    assert.equal(speech.cancellationCount(), 0);
    assert.equal(p.requests.length, turn + 1);
    p.event(turn, 'reply_done', { reply: '“' + spoken + '剩下的事改天再聊。”' });
    p.done(turn);
    await sent;
    utterance.onend();
    await tick();
    assert.equal(speech.spoken.at(-1).text, '剩下的事改天再聊。');
    speech.spoken.at(-1).onend();
  }
});

test('cloud audio prepares one next sentence while speaking and cancels unused audio when interrupted', async () => {
  const speech = fakeSpeech();
  const synthesis = [];
  const started = [];
  const bassGains = [];
  const audio = {
    async unlock() {},
    setBassGain(value) { bassGains.push(value); },
    prepare(text) {
      const pending = { text, controller: new AbortController() };
      synthesis.push(pending);
      return pending;
    },
    speak(text, onStart, pending = this.prepare(text)) {
      return new Promise(resolve => {
        started.push({ pending, resolve });
        onStart(null);
      });
    },
    stop() { started.at(-1).pending.controller.abort(); },
  };
  speech.options.createForgeAudio = () => audio;
  const p = await page({ browserVoice: speech.options, cloudVoice: true, playbackBass: 0 });
  assert.deepEqual(bassGains, [0]);
  const sent = p.send('说说铁溪镇。');
  await tick();
  p.event(0, 'token', { text: '“铁溪镇就一条街。' });
  await tick();
  p.event(0, 'token', { text: '这铺子在街尾。' });
  await tick();
  p.event(0, 'token', { text: '门口就能看见炉火。' });
  await tick();
  assert.deepEqual(synthesis.map(item => item.text), ['铁溪镇就一条街。', '这铺子在街尾。']);
  assert.equal(started.length, 1);
  started[0].resolve();
  await tick();
  assert.equal(started[1].pending, synthesis[1]);
  assert.equal(synthesis[2].text, '门口就能看见炉火。');
  await p.element('voiceInterrupt').click();
  assert.equal(synthesis[1].controller.signal.aborted, true);
  assert.equal(synthesis[2].controller.signal.aborted, true);
  started[1].resolve();
  p.event(0, 'reply_done', { reply: '“铁溪镇就一条街。这铺子在街尾。门口就能看见炉火。”' });
  p.done(0);
  await sent;
  assert.equal(started.length, 2);
});

test('an overlong voice turn stays in the draft instead of sending a truncated instruction', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  const engine = await startVoice(p, speech);
  engine.onresult(speechResult('修'.repeat(2001)));
  speech.runTimers(650);
  assert.equal(p.element('box').value.length, 2000);
  assert.match(p.element('voiceStatus').textContent, /超过 2000 字/);
  assert.equal(p.requests.length, 0);
});

test('each saved reply replays its own spoken lines and leaves text and microphone alone', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  const older = '老陈把铁钳放下，低声说：“炉火正旺。”老陈头也没抬。';
  const newer = '（他喝了口水。）你手上的图纸给我看看。（老陈擦了擦手。）';
  p.setHistory([
    { who: 'npc', text: older },
    { who: 'user', text: '我有张图纸。' },
    { who: 'npc', text: newer },
    { who: 'npc', text: '（老陈沉默了一会儿。）' },
  ]);
  await vm.runInContext('loadHistory()', p.context);
  const [first, player, second, silent] = p.element('log').children;
  assert.equal(player.children.length, 2);
  assert.equal(silent.children[2].hidden, true);
  first.children[2].click();
  await tick();
  assert.equal(speech.spoken[0].text, '炉火正旺。');
  assert.equal(first.children[1].textContent, older);
  assert.equal(first.children[2].textContent, '停止');
  second.children[2].click();
  await tick();
  assert.equal(speech.spoken[1].text, '你手上的图纸给我看看。');
  assert.equal(first.children[2].textContent, '重听');
  second.children[2].click();
  assert.equal(second.children[2].textContent, '重听');
  assert.equal(p.requests.length, 0);
  assert.equal(speech.recordings.length, 0);
});

test('typing reads dialogue by default and the auto-read switch saves the opt-out without opening a microphone', async () => {
  const speech = fakeSpeech();
  const p = await page({ browserVoice: speech.options });
  const first = p.send('你在忙什么？');
  await tick();
  p.event(0, 'reply_done', { reply: '老陈低声说：锤这块铁。门外的风刮得紧。' });
  p.done(0);
  await first;
  assert.equal(speech.spoken[0].text, '锤这块铁。');
  p.element('voiceAutoRead').click();
  assert.equal(p.saveStorage.get('laochen_auto_read'), 'off');
  const second = p.send('今天风大？');
  await tick();
  p.event(1, 'reply_done', { reply: '老陈低声说：风有点大。门外的风刮得紧。' });
  p.done(1);
  await second;
  assert.equal(speech.spoken.length, 1);
  assert.equal(speech.recordings.length, 0);
});

test('forge confirmation reuses its request and shows saved stock and both orders', async () => {
  const oldOrder = { id: 9, name: '打一把铁匕首', status: 'queued', delivery_day: 0, price: 30 };
  const quote = { quote_id: 'quote-10', name: '修镰刀', delivery_day: 0, price: 12, iron: 1, pause_order: oldOrder };
  const p = await page({ journal: { started: true, forge: {
    catalog: {}, available_iron: 1, reserved_iron: 1, pending_quote: quote, orders: [oldOrder],
  } } });
  p.element('forgeEntry').click();
  assert.match(p.element('forgeQuoteText').textContent, /12 铜.*暂停 #9/);
  assert.match(p.element('forgeOrders').children[0].textContent, /今日交货/);
  p.failForgeOnce();
  await p.element('forgeConfirm').click();
  assert.match(p.element('forgeStatus').textContent, /再点一次/);
  await p.element('forgeConfirm').click();
  assert.equal(p.forgeRequests[0].request_id, p.forgeRequests[1].request_id);
  assert.equal(p.forgeRequests[1].quote_id, 'quote-10');
  assert.equal(p.element('forgeQuote').hidden, true);
  assert.match(p.element('forgeStock').textContent, /铁料 0 份.*预留 1 份/);
  assert.match(p.element('forgeOrders').children[0].textContent, /已暂停/);
  assert.match(p.element('forgeOrders').children[1].textContent, /修镰刀.*今日交货/);
});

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

test('the guide opens fresh demo saves and restores the regular save and its draft', async () => {
  const p = await page();
  const entry = p.element('demoGuideEntry');
  const guide = p.element('demoGuide');
  const box = p.element('box');
  box.value = '回到存档后再问老陈。';
  entry.click();
  assert.equal(guide.open, true);
  await p.element('demoInvestigation').click();
  assert.equal(guide.open, false);
  assert.equal(box.value, '');
  const investigationSave = p.tabStorage.get('laochen_forge_demo');
  assert.ok(investigationSave);
  assert.equal(p.demoRequests.length, 0);
  assert.equal(p.element('demoGuideReturn').hidden, false);

  box.value = '这句只属于试玩存档。';
  entry.click();
  await p.element('demoForgeReserved').click();
  const forgeSave = p.tabStorage.get('laochen_forge_demo');
  assert.notEqual(forgeSave, investigationSave);
  assert.deepEqual(p.demoRequests, [{ session_id: forgeSave, preset: 'reserved_only' }]);
  assert.equal(box.value, '');
  assert.equal(p.saveStorage.get('laochen_session'), 'test-session');

  entry.click();
  p.element('demoGuideReturn').click();
  await tick();
  assert.equal(guide.open, false);
  assert.equal(p.tabStorage.has('laochen_forge_demo'), false);
  assert.equal(p.element('demoGuideReturn').hidden, true);
  assert.equal(box.value, '回到存档后再问老陈。');
});

test('the player can return to their regular save when demo history fails to load', async () => {
  const p = await page({ demoHistoryFailure: true });
  p.element('box').value = '正常存档草稿';
  p.element('demoGuideEntry').click();
  await p.element('demoInvestigation').click();
  assert.equal(p.element('demoGuide').open, true);
  assert.match(p.element('demoGuideStatus').textContent, /没连上/);
  assert.equal(p.element('demoGuideReturn').disabled, false);

  p.element('demoGuideReturn').click();
  await tick();
  assert.equal(p.element('demoGuide').open, false);
  assert.equal(p.tabStorage.has('laochen_forge_demo'), false);
  assert.equal(p.element('box').value, '正常存档草稿');
});
