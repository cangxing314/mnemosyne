(() => {
  window.createForgeAudio = () => {
    const AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext) return null;
    let context, analyser, warmth, worklet, sound;
    let bassGain = 2;

    async function unlock() {
      if (!context) {
        context = new AudioContext();
        analyser = context.createAnalyser();
        analyser.fftSize = 1024;
        warmth = context.createBiquadFilter();
        warmth.type = "lowshelf";
        warmth.frequency.value = 180;
        warmth.gain.value = bassGain;
        warmth.connect(analyser);
        analyser.connect(context.destination);
      }
      if (context.state === "running") return;
      let timer;
      try {
        await Promise.race([context.resume(), new Promise((_, reject) => {
          timer = window.setTimeout(() => reject(new Error("audio context not running")), 2500);
        })]);
      } finally {
        window.clearTimeout(timer);
      }
    }

    async function monitor(track, onFrame) {
      await unlock();
      worklet ||= context.audioWorklet.addModule("/static/voice-pcm.js");
      try { await worklet; } catch (error) { worklet = null; throw error; }
      const source = context.createMediaStreamSource(new MediaStream([track]));
      const node = new AudioWorkletNode(context, "laochen-mic");
      node.port.onmessage = ({ data }) => onFrame(data);
      source.connect(node);
      node.connect(context.destination);
      return () => {
        node.port.onmessage = null;
        node.port.close();
        source.disconnect();
        node.disconnect();
      };
    }

    function stop() {
      if (!sound) return;
      sound.controller.abort();
      for (const node of sound.sources) node.stop();
      sound = null;
    }

    function prepare(text) {
      const controller = new AbortController();
      const reply = fetch("/voice/speech", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }), signal: controller.signal,
      }).catch(() => null);
      return { controller, reply };
    }

    async function speak(text, onStart, prepared) {
      stop();
      const play = { ...(prepared || prepare(text)), sources: new Set() };
      sound = play;
      let offset, remainder = null, first = true, finished;
      try {
        await unlock();
        const reply = await play.reply;
        if (sound !== play) return;
        if (!reply?.ok || !reply.body) throw new Error("speech unavailable");
        const reader = reply.body.getReader();
        try {
          while (sound === play) {
            const { value, done } = await reader.read();
            if (done || sound !== play) break;
            let bytes = value;
            if (remainder !== null) {
              bytes = new Uint8Array(value.length + 1);
              bytes[0] = remainder;
              bytes.set(value, 1);
            }
            remainder = bytes.length % 2 ? bytes.at(-1) : null;
            const frames = Math.floor(bytes.length / 2);
            if (!frames) continue;
            const pcm = new DataView(bytes.buffer, bytes.byteOffset, frames * 2);
            const buffer = context.createBuffer(1, frames, 24000);
            const channel = buffer.getChannelData(0);
            for (let i = 0; i < channel.length; i += 1) channel[i] = pcm.getInt16(i * 2, true) / 32768;
            const node = context.createBufferSource();
            node.buffer = buffer;
            node.connect(warmth);
            const now = context.currentTime;
            const start = offset >= now ? offset : now + 0.10;
            offset = start + buffer.duration;
            play.sources.add(node);
            finished = new Promise(resolve => {
              node.onended = () => { play.sources.delete(node); node.disconnect(); resolve(); };
            });
            node.start(start);
            if (first) {
              first = false;
              onStart(analyser);
            }
          }
        } finally {
          reader.releaseLock();
        }
        await finished;
        if (first || remainder !== null) throw new Error("incomplete PCM");
      } finally {
        if (sound === play) stop();
      }
    }

    function setBassGain(db) {
      bassGain = db;
      if (warmth) warmth.gain.value = db;
    }

    return { unlock, monitor, prepare, speak, stop, setBassGain };
  };
})();
