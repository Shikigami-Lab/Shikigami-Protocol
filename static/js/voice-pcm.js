// AudioWorklet runs at the capture context's 16 kHz sample rate.
class VoiceFrames extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Int16Array(512);
    this.offset = 0;
  }
  process(inputs) {
    for (const value of inputs[0]?.[0] || []) {
      this.samples[this.offset++] = Math.max(-32768, Math.min(32767, value * 32768));
      if (this.offset === 512) {
        this.port.postMessage(this.samples.buffer, [this.samples.buffer]);
        this.samples = new Int16Array(512);
        this.offset = 0;
      }
    }
    return true;
  }
}
registerProcessor('voice-frames', VoiceFrames);
