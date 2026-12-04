class LaochenMic extends AudioWorkletProcessor {
  constructor() {
    super();
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.energy = 0;
    this.position = 0;
    this.bytes = new ArrayBuffer(1024);
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    let samples = new DataView(this.bytes);
    for (const sample of channel) {
      this.sum += sample;
      this.count += 1;
      this.phase += 16000;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      const average = this.sum / this.count;
      samples.setInt16(this.position * 2, Math.max(-32768, Math.min(32767, average * 32768)), true);
      this.energy += average * average;
      this.sum = 0;
      this.count = 0;
      this.position += 1;
      if (this.position !== 512) continue;
      this.port.postMessage({ pcm: this.bytes, level: Math.sqrt(this.energy / this.position) }, [this.bytes]);
      this.bytes = new ArrayBuffer(1024);
      samples = new DataView(this.bytes);
      this.energy = 0;
      this.position = 0;
    }
    return true;
  }
}

registerProcessor("laochen-mic", LaochenMic);
