"""停頓切段（app/static/js/segmenter.js）的行為測試。

即時聆聽要在說話的停頓處切段，一句話才不會被切成兩半；一直有人說話時也要在上限
時間硬切，畫面才不會一直不更新。這支模組只放判斷邏輯（餵音量、回報何時提早開下一顆
錄音器、何時切），不碰錄音器與 DOM，直接用 node 測；沒有 node 的環境跳過。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "segmenter.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 執行前端模組")

STEP = 0.02  # 每 20 毫秒一筆音量，與 level-worklet.js 一致


def run(body: str):
    script = f"""
import * as s from {json.dumps(MODULE.as_uri())};
process.stdout.write(JSON.stringify(await (async () => {{ {body} }})()));
"""
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# 音量產生器（JS 片段）：t 是秒數，回傳 RMS
SPEECH = "((t) => (t % 0.2) < 0.16 ? 0.15 : 0.05)"  # 說話：字與字之間有 40 毫秒的低谷
NOISY_SPEECH = "((t) => (t % 0.2) < 0.16 ? 0.18 : 0.08)"


def simulate(level_js: str, seconds: float, chunk_seconds: int = 45, first: bool = False,
             start: float = 0.0, warmup: str | None = None):
    """從 start 開始一段，回傳 [{type, t, at?, forced?}]；warmup 是開始前 20 秒的音量。"""
    warm = f"""
      for (let t = {start} - 20; t < {start}; t += {STEP}) seg.feed(t, ({warmup})(t));
    """ if warmup else ""
    return run(f"""
      const seg = s.createSegmenter();
      const level = {level_js};
      {warm}
      seg.begin({start}, s.segmentWindow({chunk_seconds}, {json.dumps(first)}));
      const out = [];
      for (let i = 0; i * {STEP} < {seconds}; i++) {{
        const t = {start} + i * {STEP};
        for (const e of seg.feed(t, level(t))) out.push({{ ...e, t }});
      }}
      return out;
    """)


def test_window_for_regular_and_first_segments():
    assert run("return s.segmentWindow(45, false);") == {"prestart": 37, "searchFrom": 40, "maxAt": 55}
    assert run("return s.segmentWindow(45, true);") == {"prestart": 5, "searchFrom": 8, "maxAt": 15}


def test_continuous_speech_is_cut_at_the_upper_bound():
    events = simulate(SPEECH, 70)
    assert [e["type"] for e in events] == ["prestart", "cut"]
    assert events[0]["t"] == pytest.approx(37, abs=0.05)
    assert events[1]["forced"] is True
    assert events[1]["at"] == pytest.approx(55, abs=0.05)


def test_cut_lands_in_the_first_pause_after_search_starts():
    level = f"((t) => (t >= 47 && t < 47.4) ? 0.01 : {SPEECH}(t))"
    events = simulate(level, 70)
    cut = events[-1]
    assert cut["type"] == "cut" and cut["forced"] is False
    assert cut["at"] == pytest.approx(47.1, abs=0.05)


def test_pause_before_search_window_does_not_cut_early():
    level = f"((t) => (t >= 20 && t < 21) ? 0.01 : {SPEECH}(t))"
    events = simulate(level, 70)
    assert events[-1]["forced"] is True


def test_short_gap_is_not_a_pause():
    level = f"((t) => (t >= 47 && t < 47.2) ? 0.01 : {SPEECH}(t))"
    assert simulate(level, 70)[-1]["forced"] is True


def test_pause_is_found_in_a_noisy_room():
    """背景噪音大：停頓時音量也有 0.06，比固定門檻高，但相對於說話仍然算安靜。"""
    level = f"((t) => (t >= 47 && t < 47.4) ? 0.06 : {NOISY_SPEECH}(t))"
    cut = simulate(level, 70)[-1]
    assert cut["forced"] is False
    assert cut["at"] == pytest.approx(47.1, abs=0.05)


def test_long_silence_cuts_as_soon_as_search_starts():
    """沒人講話（只有穩定的背景聲）：搜尋一開始就切，不必等到上限。"""
    cut = simulate("((t) => 0.02)", 70)[-1]
    assert cut["forced"] is False
    assert cut["at"] == pytest.approx(40, abs=0.05)


def test_first_segment_uses_the_short_window():
    events = simulate(SPEECH, 20, first=True)
    assert events[0]["t"] == pytest.approx(5, abs=0.05)
    assert events[-1]["at"] == pytest.approx(15, abs=0.05)


def test_window_is_measured_from_the_segment_start():
    """第二段從上一個切點（例如 47.1 秒）算起，而不是從整場開頭。"""
    events = simulate(SPEECH, 60, start=47.1, warmup=SPEECH)
    assert events[0]["t"] == pytest.approx(47.1 + 37, abs=0.05)
    assert events[-1]["at"] == pytest.approx(47.1 + 55, abs=0.05)


def test_events_fire_once_per_segment():
    events = simulate(SPEECH, 120)
    assert [e["type"] for e in events] == ["prestart", "cut"]


def test_tick_alone_still_prestarts_and_forces_the_cut():
    """量不到音量（AudioContext 被擋、沒有 AudioWorklet）：照時間切，不能整場不切段。"""
    events = run("""
      const seg = s.createSegmenter();
      seg.begin(0, s.segmentWindow(45, false));
      const out = [];
      for (let t = 0; t < 70; t += 0.5) for (const e of seg.tick(t)) out.push({ ...e, t });
      return out;
    """)
    assert [e["type"] for e in events] == ["prestart", "cut"]
    assert events[1]["forced"] is True
    assert events[1]["at"] == pytest.approx(55, abs=0.5)


def test_tick_does_not_cut_on_a_stale_pause():
    """音量中途斷了：停留在上一筆的「安靜」不能被 tick 當成停頓。"""
    events = run("""
      const seg = s.createSegmenter();
      seg.begin(0, s.segmentWindow(45, false));
      for (let t = 0; t < 30; t += 0.02) seg.feed(t, 0.01);
      const out = [];
      for (let t = 30; t < 70; t += 0.5) for (const e of seg.tick(t)) out.push({ ...e, t });
      return out;
    """)
    assert events[-1]["forced"] is True
