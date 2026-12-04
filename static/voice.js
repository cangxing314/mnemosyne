(() => {
  const END_OF_TURN_MS = 650;
  const RECONNECT_MS = 250;
  const CONNECT_TIMEOUT_MS = 25000;
  const ECHO_TAIL_MS = 1900;
  const MAX_MESSAGE_LENGTH = 2000;
  const errors = {
    "not-allowed": "麦克风权限未开启。请在浏览器里允许使用麦克风。",
    "service-not-allowed": "浏览器的语音服务暂时不可用，可以继续用文字。",
    "audio-capture": "没有找到可用的麦克风。",
    network: "语音服务暂时连不上。可以重开实时语音，或继续用文字。",
    "language-not-supported": "浏览器的语音服务暂不支持普通话。",
  };
  const clock = () => window.performance?.now() ?? Date.now();
  const measure = (phase, start, end, detail) => {
    if (start != null && end >= start) window.performance?.measure?.(`laochen.voice.${phase}`, { start, end, detail });
  };
  const normalize = (text) => text.toLowerCase().replace(/[\p{P}\s]/gu, "");
  const brackets = { "（": "）", "(": ")" };
  const quotes = { "“": '”"', '"': '"”', "「": "」", "『": "』" };
  const actionLead = /^(?:(?:老陈|陈铁山|那铁匠|铁匠)\s*[，,]?\s*(?:先|这才|又|刚)?(?:把|放|抬|低|垂|举|搁|拿|停|笑|哼|擦|敲|打|转|回过|瞥|皱|叹|摇|点头|站|坐|沉默|没有抬头|头也没抬|看向|看了|望了|瞄|摆|眉|嘴|眼|说|顿|从炉|手上)|(?:他|老陈的眼神)\s*(?:抬了|低下|顿了|瞥了|皱了|沉了|沉默|放下|把锤|头也没抬)|炉火(?:噼啪|闪|映|跳|摇)|门外的风(?:刮|吹|呼啸)|[一片]*沉默[了片刻])/u;
  const speaker = /^(?:老陈|陈铁山|铁匠)\s*[：:]\s*/u;

  function dialogue(text) {
    text = text.replace(/(^|\n)\*(?!\*)([^*\n]+)\*(?=\s|[“"「『]|$)/gu, "$1");
    const closing = [];
    let clean = "";
    for (const char of text) {
      if (brackets[char]) closing.push(brackets[char]);
      else if (closing.length && char === closing.at(-1)) closing.pop();
      else if (!closing.length) clean += char;
    }
    clean = clean.trim().replace(speaker, "");
    const first = clean.search(/[“"「『]/u);
    const prefix = first > 0 ? clean.slice(0, first).trim() : "";
    if (first === 0 || (first > 0 && actionLead.test(prefix))) {
      let quoteEnd = "", lines = [], line = "";
      for (const char of clean.slice(first)) {
        if (!quoteEnd && quotes[char]) quoteEnd = quotes[char];
        else if (quoteEnd && quoteEnd.includes(char)) {
          lines.push(line.trim());
          line = quoteEnd = "";
        } else if (quoteEnd) line += char;
      }
      if (line) lines.push(line.trim());
      return { text: lines.filter(Boolean).join(" "), quoted: true };
    }
    const lines = clean.split(/(?<=[。！？!?；\n])/u).map(part => {
      const line = part.trim().replace(speaker, "");
      if (!actionLead.test(line)) return line;
      return /说\s*[：:]\s*(.+)$/u.exec(line)?.[1] || "";
    });
    return { text: lines.filter(Boolean).join(" "), quoted: false };
  }

  window.createLaochenVoice = ({
    record, autoRead, status, transcript, channel, faceCanvas,
    mic, interruptButton, device, level,
    canListen, canSend, sendTranscript, keepDraft, onPhrase, waiting,
  }) => {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    const synth = window.speechSynthesis;
    const Utterance = window.SpeechSynthesisUtterance;
    const audio = window.createForgeAudio?.();
    const face = window.createForgeFace?.(faceCanvas);
    const media = window.navigator?.mediaDevices;
    const settings = audio ? fetch("/voice/config").then(async response => {
      const config = await response.json();
      if (Number.isFinite(config.playback_bass_db)) audio.setBassGain?.(config.playback_bass_db);
      return config.streaming === true;
    }).catch(() => false) : Promise.resolve(false);
    const canRead = Boolean(synth && Utterance);
    if (!Recognition && !canRead && !audio) return null;

    let live = null;
    let response = null;
    let playback = null;
    let lastSpoken = "";
    let echoUntil = 0;
    let active = false;
    let auto = true;
    try { auto = localStorage.getItem("laochen_auto_read") !== "off"; } catch { /* 存储不可用时沿用默认值。 */ }
    let replayButton = null;
    let callNotice = "";
    let selectedDevice = "";
    const speechQueue = [];
    record.hidden = !Recognition && !audio;
    autoRead.hidden = !canRead && !audio;

    function setStatus(value) {
      if (status.textContent !== value) status.textContent = value;
      status.hidden = !value;
    }

    function sync() {
      record.disabled = (!Recognition && !audio) || (!active && !canListen());
      record.setAttribute("aria-pressed", String(active));
      record.setAttribute("aria-label", active ? "结束实时语音" : "实时语音");
      record.querySelector?.("span")?.replaceChildren(active ? "结束实时语音" : "实时语音");
      autoRead.setAttribute("aria-checked", String(auto));
      channel.setAttribute("data-active", String(active));
      channel.hidden = !active && !callNotice;
      if (mic) mic.textContent = live ? "暂停麦克风" : "开启麦克风";
      interruptButton.hidden = !playback && (!response || response.interrupted);
      channel.setAttribute("data-state", !live ? "paused" : !live.ready ? "connecting"
        : playback?.started ? "speaking" : live.voiced ? "input"
          : waiting?.() || playback ? "waiting" : "listening");
      transcript.textContent = live ? [live.pending, live.final, live.interim].filter(Boolean).join(" ") : "";
      transcript.hidden = !transcript.textContent;
      if (callNotice) setStatus(callNotice);
      else if (!live) setStatus(active ? "麦克风已暂停" : "");
      else if (!live.ready) setStatus(live.track ? "正在连接实时识别……" : "正在打开麦克风……");
      else if (live.pending) setStatus("这句已听见，正在等待发送。");
      else if (live.interim || live.final || live.voiced) setStatus("正在听你说话……");
      else if (playback?.started) setStatus("老陈正在说，开口可打断。");
      else if (waiting?.() || playback) setStatus("老陈正在回应……");
      else if (live.quiet) setStatus("麦克风已开启，暂未检测到声音。可以切换输入设备。");
      else setStatus("麦克风已开启。说完停一下，会自动发送。");
    }

    function clearReplay() {
      if (!replayButton) return;
      replayButton.textContent = "重听";
      replayButton.setAttribute("aria-label", "重听这条回复");
      replayButton = null;
    }

    function stopPlayback() {
      for (const part of speechQueue) part.prepared?.controller.abort();
      speechQueue.length = 0;
      clearReplay();
      if (!playback) return;
      const current = playback;
      if (current.started) {
        lastSpoken = current.text;
        echoUntil = Date.now() + ECHO_TAIL_MS;
      }
      playback = null;
      if (current.cloud) audio.stop();
      else synth?.cancel();
      if (active) face?.settle();
      else face?.hide();
      sync();
    }

    function interrupt() {
      if (response) response.interrupted = true;
      stopPlayback();
    }

    function prepareNext() {
      const next = speechQueue[0];
      if (playback?.cloud && playback.started && next && !next.prepared) {
        next.prepared = audio.prepare?.(next.text);
      }
    }

    function playNext() {
      if (playback || !speechQueue.length) return;
      const { text: line, turn, prepared } = speechQueue.shift();
      const current = { text: line };
      playback = current;
      face?.show();
      const started = (engine) => {
        current.started = true;
        const timing = turn?.timing;
        if (timing && !timing.reported) {
          timing.reported = true;
          const at = clock();
          measure("tts-start", timing.ttsAt, at, engine);
          measure("final-to-playback", timing.finalAt, at, engine);
        }
        prepareNext();
        sync();
      };
      const finish = (failed) => {
        if (playback !== current) return;
        playback = null;
        face?.settle();
        if (current.started) {
          lastSpoken = line;
          echoUntil = Date.now() + ECHO_TAIL_MS;
        }
        if (failed) callNotice = "这一段播报未完成，可以点这条回复的「重听」。";
        playNext();
        if (!playback) {
          clearReplay();
          if (!active) face?.hide();
        }
        sync();
      };
      const browser = () => {
        if (!canRead) { finish(true); return; }
        current.cloud = false;
        const utterance = new Utterance(line);
        utterance.lang = "zh-CN";
        const voices = synth.getVoices?.() || [];
        const mandarin = voices.filter(item => item.lang.toLowerCase().replace("_", "-") === "zh-cn");
        const chinese = mandarin.find(item => /康康|云希|云扬|Kangkang|Yunxi|Yunyang/i.test(item.name)) || mandarin[0];
        if (chinese) utterance.voice = chinese;
        utterance.rate = 0.94;
        utterance.pitch = 0.85;
        utterance.onstart = () => { if (playback === current) started("browser"); };
        utterance.onboundary = (event) => face?.boundary(line[event.charIndex] || "");
        utterance.onend = () => finish(false);
        utterance.onerror = () => finish(true);
        try { synth.speak(utterance); } catch { finish(true); }
      };
      void settings.then(useCloud => {
        if (playback !== current) return;
        if (!useCloud) { browser(); return; }
        current.cloud = true;
        void audio.speak(line, analyser => {
          face?.audio(analyser);
          started("cloud-pcm-scheduled");
        }, prepared).then(() => finish(false)).catch(() => {
          if (playback !== current) return;
          if (current.started) finish(true);
          else browser();
        });
      });
      sync();
    }

    function speak(text, turn) {
      const line = text.trim();
      if (!line || (!canRead && !audio)) return;
      const timing = turn?.timing;
      if (timing && timing.ttsAt == null) {
        timing.ttsAt = clock();
        measure("reply-to-first-line", timing.sentAt, timing.ttsAt);
      }
      for (const part of line.match(/[\s\S]{1,800}/gu) || []) speechQueue.push({ text: part, turn });
      prepareNext();
      playNext();
    }

    function isEcho(text) {
      const candidate = normalize(text);
      if (!candidate) return true;
      const playing = playback && normalize(playback.text);
      const recent = Date.now() < echoUntil && normalize(lastSpoken);
      const heard = [recent, playing].filter(Boolean).join("");
      if (heard.includes(candidate)) return true;
      if (candidate.length < 5 || candidate.length > 80) return false;
      // 转写外放回声时也会出现少量同音字。
      for (let start = 0; start <= heard.length - candidate.length; start += 1) {
        let errors = 0;
        for (let index = 0; index < candidate.length && errors <= 1; index += 1) {
          if (heard[start + index] !== candidate[index]) errors += 1;
        }
        if (errors <= 1) return true;
      }
      return false;
    }

    function interruptOnSpeech(text, final) {
      const words = normalize(text);
      if (final || words.length >= 3 || /^(等等|等下|停下|先停)/u.test(words)) interrupt();
    }

    function flushPending() {
      if (!live?.pending || live.interim || live.final || !canSend()) return;
      const message = live.pending;
      const timing = { finalAt: live.finalAt, sentAt: clock() };
      live.pending = "";
      sync();
      measure("dispatch", timing.finalAt, timing.sentAt);
      void sendTranscript(message, timing);
    }

    function endPhrase(run) {
      if (live !== run) return;
      window.clearTimeout(run.flush);
      const phrase = run.final;
      const collected = [run.pending, phrase].filter(Boolean).join(" ").trim();
      run.final = "";
      if (collected.length > MAX_MESSAGE_LENGTH) {
        run.pending = "";
        keepDraft(collected);
        sync();
        setStatus("这段话超过 2000 字，已按输入框容量保留，请分段发送。");
        return;
      }
      if (phrase) onPhrase?.(phrase);
      run.pending = collected;
      sync();
      flushPending();
    }

    function stopLive(message = "", retain = false, stopAudio = true) {
      if (!live) return;
      const run = live;
      live = null;
      window.clearTimeout(run.flush);
      window.clearTimeout(run.restart);
      window.clearTimeout(run.connect);
      try { run.engine?.abort(); } catch { /* 识别服务可能已经断开。 */ }
      run.socket?.close();
      run.stopMonitor?.();
      run.track?.stop();
      if (level) level.value = 0;
      if (stopAudio) interrupt();
      callNotice = message;
      if (retain) {
        const pending = [run.pending, run.final].filter(Boolean).join(" ");
        if (pending) keepDraft(pending);
      }
      sync();
    }

    function startRecognition(run) {
      if (live !== run) return;
      let engine;
      try { engine = new Recognition(); } catch {
        stopLive("暂时无法开启语音识别，请稍后再试。", true);
        return;
      }
      run.engine = engine;
      const current = () => live === run && run.engine === engine;
      let consumed = 0;
      engine.lang = "zh-CN";
      engine.continuous = true;
      engine.interimResults = true;
      engine.onstart = () => {
        if (!current()) return;
        window.clearTimeout(run.connect);
        run.ready = true;
        callNotice = "";
        sync();
      };
      engine.onspeechstart = () => {
        if (current()) window.clearTimeout(run.flush);
      };
      engine.onspeechend = () => {
        if (current() && run.final && !run.interim) {
          window.clearTimeout(run.flush);
          run.flush = window.setTimeout(() => endPhrase(run), END_OF_TURN_MS);
        }
      };
      engine.onresult = (event) => {
        if (!current()) return;
        let partial = "";
        for (let i = Math.max(event.resultIndex, consumed); i < event.results.length; i += 1) {
          const result = event.results[i];
          const text = result[0].transcript.trim();
          if (result.isFinal) consumed = i + 1;
          if (!canListen() || isEcho(text)) continue;
          interruptOnSpeech(text, result.isFinal);
          if (result.isFinal) {
            run.final = [run.final, text].filter(Boolean).join(" ");
            run.finalAt = clock();
          } else partial = [partial, text].filter(Boolean).join(" ");
        }
        run.interim = partial;
        window.clearTimeout(run.flush);
        if (run.final && !partial) run.flush = window.setTimeout(() => endPhrase(run), END_OF_TURN_MS);
        sync();
        flushPending();
      };
      engine.onerror = (event) => {
        if (!current() || event.error === "no-speech") return;
        stopLive(errors[event.error] || "语音识别中断了，可以再试一次。", true);
      };
      engine.onend = () => {
        if (!current()) return;
        window.clearTimeout(run.connect);
        run.engine = null;
        run.interim = "";
        endPhrase(run);
        run.restart = window.setTimeout(() => startRecognition(run), RECONNECT_MS);
      };
      run.connect = window.setTimeout(() => {
        if (current()) stopLive("连接语音识别超时，可以再试一次。", true);
      }, CONNECT_TIMEOUT_MS);
      try {
        if (run.track) engine.start(run.track);
        else engine.start();
      } catch {
        stopLive("暂时无法开启语音识别，请稍后再试。", true);
      }
    }

    function handleAudio(run, { pcm, level: rms }) {
      if (live !== run) return;
      if (level) level.value = Math.min(1, rms * 9);
      if (!playback && rms < 0.021) run.floor = run.floor * 0.97 + rms * 0.03;
      const threshold = Math.max(playback ? 0.016 : 0.012, run.floor * 3.3);
      run.loud = rms >= threshold ? run.loud + 1 : 0;
      if (run.loud >= 3) {
        run.lastSignal = Date.now();
        run.signalAt = clock();
        if (!run.voiced) {
          run.voiced = true;
          run.heardSound = true;
          run.quiet = false;
          sync();
        }
      } else if (run.voiced && Date.now() - run.lastSignal > 240) {
        run.voiced = false;
        sync();
      } else if (run.ready && !run.heardSound && !run.quiet && Date.now() - run.lastSignal > 5000) {
        run.quiet = true;
        sync();
      }
      if (run.socket?.readyState === 1 && run.ready && run.socket.bufferedAmount < 32000) {
        run.socket.send(pcm);
      }
    }

    function startCloud(run) {
      const scheme = location.protocol === "https:" ? "wss:" : "ws:";
      const socket = new WebSocket(scheme + "//" + location.host + "/voice/listen");
      run.socket = socket;
      run.connect = window.setTimeout(() => socket.close(), CONNECT_TIMEOUT_MS);
      socket.onmessage = ({ data }) => {
        if (live !== run || run.socket !== socket) return;
        const event = JSON.parse(data);
        if (event.type === "ready") {
          window.clearTimeout(run.connect);
          run.ready = true;
          sync();
        } else if (event.type === "transcript") {
          if (!canListen()) return;
          const text = event.text.trim();
          if (!isEcho(text)) {
            interruptOnSpeech(text, event.final);
            run.interim = event.final ? "" : text;
            if (event.final) {
              const at = clock();
              if (run.signalAt > (run.finalAt ?? -1)) measure("mic-to-final", run.signalAt, at);
              run.finalAt = at;
              run.final = text;
              endPhrase(run);
            }
          } else if (event.final) run.interim = "";
          sync();
          flushPending();
        } else if (event.type === "expired") {
          run.ready = false;
          run.socket = null;
          run.interim = "";
          socket.close();
          sync();
          run.restart = window.setTimeout(() => {
            if (live === run) startCloud(run);
          }, RECONNECT_MS);
        } else if (event.type === "error") socket.close();
      };
      socket.onclose = () => {
        if (live !== run || run.socket !== socket) return;
        window.clearTimeout(run.connect);
        run.socket = null;
        run.interim = "";
        if (Recognition) {
          callNotice = "实时转写服务断开，正在切换浏览器识别。";
          startRecognition(run);
        } else stopLive("实时转写暂不可用，可以重开麦克风。", true);
      };
    }

    async function syncDevices() {
      if (!device || !media?.enumerateDevices) return;
      const inputs = (await media.enumerateDevices()).filter(item => item.kind === "audioinput");
      const options = [new Option("系统默认麦克风", "")];
      for (const input of inputs) {
        if (input.deviceId && input.deviceId !== "default" && input.deviceId !== "communications") {
          options.push(new Option(input.label || "麦克风 " + options.length, input.deviceId));
        }
      }
      device.replaceChildren(...options);
      device.value = selectedDevice;
    }

    async function startLive() {
      if (live || (!Recognition && !audio) || !canListen()) return;
      const run = {
        ready: false, pending: "", final: "", interim: "",
        floor: 0.004, loud: 0, lastSignal: Date.now(),
      };
      live = run;
      callNotice = "";
      interrupt();
      sync();
      try {
        if (audio) await audio.unlock();
        const useCloud = await settings;
        if (media?.getUserMedia) {
          const stream = await media.getUserMedia({ audio: {
            echoCancellation: true, noiseSuppression: true, autoGainControl: true,
            ...(selectedDevice ? { deviceId: { exact: selectedDevice } } : {}),
          } });
          const [track] = stream.getAudioTracks();
          if (live !== run) { track?.stop(); return; }
          if (!track) { stopLive(errors["audio-capture"]); return; }
          run.track = track;
          track.addEventListener("ended", () => {
            if (live === run) stopLive("麦克风连接已断开。", true);
          });
          void syncDevices().catch(() => {});
          if (audio) {
            try {
              const release = await audio.monitor(track, data => handleAudio(run, data));
              if (live !== run) { release(); return; }
              run.stopMonitor = release;
            } catch {
              if (!Recognition) throw new Error("audio worklet unavailable");
            }
          }
        }
        if (live !== run) return;
        if (useCloud && run.stopMonitor) startCloud(run);
        else if (Recognition) startRecognition(run);
        else stopLive("当前环境未能启动音频转写。请检查麦克风权限。");
      } catch (error) {
        if (live !== run) return;
        stopLive(error.name === "NotAllowedError" ? errors["not-allowed"] : errors["audio-capture"]);
      }
    }

    function endLive(message = "") {
      active = false;
      stopLive(message, true);
      interrupt();
      face?.hide();
      callNotice = message;
      sync();
    }

    record.addEventListener("click", () => {
      if (active) { endLive(); return; }
      active = true;
      face?.show();
      return startLive();
    });
    mic?.addEventListener("click", () => live ? stopLive("麦克风已暂停。", true, false) : startLive());
    interruptButton?.addEventListener("click", () => {
      callNotice = "";
      interrupt();
      sync();
    });
    device?.addEventListener("change", () => {
      selectedDevice = device.value;
      stopLive("", true);
      void startLive();
    });
    autoRead.addEventListener("click", () => {
      auto = !auto;
      try { localStorage.setItem("laochen_auto_read", auto ? "on" : "off"); } catch { /* 存储不可用时，仅影响刷新后的状态。 */ }
      if (auto) void audio?.unlock().catch(() => {});
      else if (!active && !replayButton) interrupt();
      sync();
    });

    function reset() {
      stopLive();
      active = false;
      face?.hide();
      interrupt();
      response = null;
      lastSpoken = "";
      callNotice = "";
      echoUntil = 0;
      setStatus("");
      sync();
    }

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        endLive(active ? "网页已切到后台，麦克风已关闭。" : "");
      }
    });
    window.addEventListener("pagehide", reset);
    sync();
    function readNewText(turn, text, complete = false) {
      if (!text.startsWith(turn.read)) return;
      const rest = text.slice(turn.read.length);
      let boundary = complete ? rest.length : 0;
      if (!complete) {
        for (const match of rest.matchAll(/[。！？!?；\n]+/gu)) boundary = match.index + match[0].length;
      }
      if (!boundary) return;
      const phrase = rest.slice(0, boundary);
      turn.read += phrase;
      speak(phrase, turn);
    }

    return {
      get active() { return active; },
      reset, interrupt, stopLive,
      sync() { sync(); flushPending(); },
      canReplay(text) { return Boolean((canRead || audio) && dialogue(text).text); },
      replay(text, button) {
        if (replayButton === button) { interrupt(); return; }
        const line = dialogue(text).text;
        if (!line) return;
        interrupt();
        callNotice = "";
        void audio?.unlock().catch(() => {});
        replayButton = button;
        button.textContent = "停止";
        button.setAttribute("aria-label", "停止这条回复的播报");
        speak(line);
      },
      beginReply(timing) {
        callNotice = "";
        interrupt();
        response = (canRead || audio) && (active || auto)
          ? { raw: "", read: "", interrupted: false, timing } : null;
        if (response) void audio?.unlock().catch(() => {});
        return response;
      },
      addReplyToken(turn, token) {
        if (!turn || turn !== response || turn.interrupted) return;
        turn.raw += token;
        const line = dialogue(turn.raw);
        if (line.quoted) readNewText(turn, line.text);
      },
      announce(text) {
        if (response && !response.interrupted) speak(dialogue(text).text, response);
      },
      finishReply(turn, text) {
        if (turn && turn === response) {
          response = null;
          if (!turn.interrupted) readNewText(turn, dialogue(text).text, true);
        }
        sync();
      },
    };
  };
})();
