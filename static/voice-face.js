(() => {
  const files = ["base", "narrow", "open", "round",
    "jaw-narrow", "jaw-open", "jaw-round", "eye-L", "eye-R"];

  window.createForgeFace = (canvas) => {
    const ctx = canvas.getContext("2d");
    const assets = {};
    let load, animation, analyser, browserAudio, frameAt = 0;
    const waveform = new Float32Array(1024);
    const spectrum = new Uint8Array(512);
    let blinkAt = 0, lastCel = "closed", blink = false;

    let paintedCel, paintedBlink;

    function restore(x, y, width, height) {
      ctx.clearRect(x, y, width, height);
      ctx.drawImage(assets.base, x, y, width, height, x, y, width, height);
    }

    function render(cel, blinking, initial = false) {
      if (!assets.base) return;
      if (initial) ctx.drawImage(assets.base, 0, 0);
      if (!initial && paintedCel !== cel) {
        restore(474, 381, 104, 40);
        restore(451, 399, 155, 125);
        if (cel !== "closed") {
          ctx.drawImage(assets["jaw-" + cel], 451, 399);
          ctx.drawImage(assets[cel], 474, 381);
        }
      }
      if (!initial && paintedBlink !== blinking) {
        restore(536, 256, assets["eye-L"].width, assets["eye-L"].height);
        restore(429, 259, assets["eye-R"].width, assets["eye-R"].height);
        if (blinking) {
          ctx.drawImage(assets["eye-L"], 536, 256);
          ctx.drawImage(assets["eye-R"], 429, 259);
        }
      }
      paintedCel = cel;
      paintedBlink = blinking;
      canvas.setAttribute("data-mouth", cel);
    }

    function tick(now) {
      animation = requestAnimationFrame(tick);
      if (now - frameAt < 1000 / 12) return;
      frameAt = now;
      let cel = "closed";
      if (now >= blinkAt + 150) blinkAt = now + 3600 + Math.random() * 2200;
      const blinking = now >= blinkAt && now < blinkAt + 150;
      if (analyser) {
        analyser.getFloatTimeDomainData(waveform);
        let energy = 0;
        for (const sample of waveform) energy += sample * sample;
        const rms = Math.sqrt(energy / waveform.length);
        if (rms > 0.009) {
          analyser.getByteFrequencyData(spectrum);
          const hz = analyser.context.sampleRate / analyser.fftSize;
          let low = 0, high = 0;
          for (let i = Math.ceil(250 / hz); i < Math.ceil(2300 / hz); i += 1) {
            if (i * hz < 870) low += spectrum[i];
            else high += spectrum[i];
          }
          cel = rms < 0.031 ? "narrow" : low * 1.8 > high ? "round" : "open";
        }
      } else if (browserAudio && now < browserAudio.until) {
        cel = browserAudio.cel;
      }
      if (lastCel !== cel || blink !== blinking) render(cel, blinking);
      lastCel = cel;
      blink = blinking;
    }

    return {
      show() {
        load ||= Promise.all(files.map(name => new Promise((resolve, reject) => {
          const image = new Image();
          image.onload = () => resolve([name, image]);
          image.onerror = reject;
          image.src = "/img/laochen-live/" + name + ".png";
        }))).then(images => {
          Object.assign(assets, Object.fromEntries(images));
          canvas.width = assets.base.width;
          canvas.height = assets.base.height;
          render("closed", false, true);
          canvas.classList.add("ready");
        }).catch(() => { load = null; });
        if (!animation) {
          blinkAt = performance.now() + 3600;
          animation = requestAnimationFrame(tick);
        }
      },
      hide() {
        cancelAnimationFrame(animation);
        animation = null;
        analyser = browserAudio = null;
        lastCel = "closed";
        render("closed", false);
      },
      audio(node) { analyser = node; browserAudio = null; },
      boundary(character) {
        browserAudio = { cel: /[哦喔我窝罗若哦乌屋不]/u.test(character) ? "round"
          : /[他啊大打吧好啦来]/u.test(character) ? "open" : "narrow", until: performance.now() + 190 };
      },
      settle() {
        analyser = browserAudio = null;
        lastCel = "closed";
        render("closed", blink);
      },
    };
  };
})();
