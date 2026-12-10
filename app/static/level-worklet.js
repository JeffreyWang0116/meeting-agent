// 即時聆聽的音量量測（AudioWorklet，跑在音訊執行緒）。每 20 毫秒回報一次 RMS，
// 給 js/segmenter.js 找說話的停頓。放在音訊執行緒而不是 requestAnimationFrame /
// setInterval：分頁切到背景時那些會被節流到一秒一次甚至更久，停頓就量不到了。
class LevelMeter extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = Math.round(sampleRate * 0.02);
    this.sum = 0;
    this.count = 0;
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) {
      for (let i = 0; i < channel.length; i++) this.sum += channel[i] * channel[i];
      this.count += channel.length;
    } else {
      this.count += 128;  // 沒有輸入（串流暫停）照樣算時間，當成無聲
    }
    if (this.count >= this.size) {
      this.port.postMessage(Math.sqrt(this.sum / this.count));
      this.sum = 0;
      this.count = 0;
    }
    return true;
  }
}

registerProcessor("level-meter", LevelMeter);
