// 即時聆聽的停頓切段：純邏輯，不碰錄音器與 DOM（tests/test_segmenter_js.py 用 node 測）。
//
// 每段錄音不在固定秒數硬切，而是在說話的停頓處切，一句話才不會被切成兩半；一直有人
// 講話、找不到停頓時，到上限照樣切（forced），畫面不會一直不更新。切在句子中間的
// 那種情況由後端 segments.assemble 的接縫規則補救。
// 設計見 docs/plans/2026-12-10-pause-aware-segmentation.md

const FLOOR_SECONDS = 20;     // 用最近這麼久的音量判斷「多小聲算安靜」
const QUIET_FRACTION = 0.25;  // 低於「背景 + 說話與背景差距的 1/4」算安靜
const FLAT_RANGE = 0.005;     // 最近完全沒有起伏（沒人講話）：整段都算安靜
const SILENCE_RMS = 0.003;    // 再吵的房間，低於這個也一定是安靜
const MIN_PAUSE = 0.3;        // 安靜至少這麼久才算停頓；字與字之間的空隙比這短
const CUT_AFTER_QUIET = 0.1;  // 切在安靜開始後一點點，避開前一句的尾音
const PRESTART_LEAD = 3;      // 開始找停頓前幾秒先開下一顆錄音器（前導至少這麼長）

// 一段的時間安排（秒，從這段負責的起點算）。chunkSeconds 是伺服器設定的段長，
// 找停頓的範圍落在它前 5 秒到後 10 秒；第一段縮短，讓使用者很快看到第一句
function segmentWindow(chunkSeconds, first) {
  const searchFrom = first ? 8 : Math.max(8, chunkSeconds - 5);
  const maxAt = first ? 15 : searchFrom + 15;
  return { prestart: searchFrom - PRESTART_LEAD, searchFrom, maxAt };
}

function percentile(sorted, p) {
  if (!sorted.length) return 0;
  return sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * p))];
}

function createSegmenter() {
  const history = [];  // [t, rms]，只留最近 FLOOR_SECONDS
  let quietSince = null;
  let seg = null;      // { t0, win, prestarted, done }

  function isQuiet(rms) {
    if (rms <= SILENCE_RMS) return true;
    const values = history.map(h => h[1]).sort((a, b) => a - b);
    const low = percentile(values, 0.1), high = percentile(values, 0.9);
    // 會議室的背景噪音差很多，固定門檻在吵的地方永遠等不到停頓，所以看相對值
    if (high - low < FLAT_RANGE) return true;
    return rms < low + QUIET_FRACTION * (high - low);
  }

  // 時間到了該做的事；pauseOk＝這一刻剛量到音量，停頓判斷才算數
  function step(t, pauseOk) {
    if (!seg || seg.done) return [];
    const events = [];
    const rel = t - seg.t0;
    if (!seg.prestarted && rel >= seg.win.prestart) {
      seg.prestarted = true;
      events.push({ type: "prestart" });
    }
    if (pauseOk && rel >= seg.win.searchFrom && quietSince !== null && t - quietSince >= MIN_PAUSE) {
      seg.done = true;
      const at = Math.max(quietSince + CUT_AFTER_QUIET, seg.t0 + seg.win.searchFrom);
      events.push({ type: "cut", at, forced: false });
    } else if (rel >= seg.win.maxAt) {
      seg.done = true;
      events.push({ type: "cut", at: t, forced: true });
    }
    return events;
  }

  return {
    // 開始一段：t0 是這段負責的起點（與 feed 的 t 同一個時鐘）
    begin(t0, win) {
      seg = { t0, win, prestarted: false, done: false };
    },
    // 餵一筆音量，回傳這一刻該做的事：
    //   { type: "prestart" }：提早開下一顆錄音器
    //   { type: "cut", at, forced }：這段在 at 結束（at 之後的歸下一段）
    feed(t, rms) {
      history.push([t, rms]);
      while (history.length && history[0][0] < t - FLOOR_SECONDS) history.shift();
      if (isQuiet(rms)) {
        if (quietSince === null) quietSince = t;
      } else {
        quietSince = null;
      }
      return step(t, true);
    },
    // 只看時間：音量量不到（或量測停了）時的保底，只會提早開錄與到上限硬切
    tick(t) {
      return step(t, false);
    },
  };
}

export { createSegmenter, segmentWindow };
