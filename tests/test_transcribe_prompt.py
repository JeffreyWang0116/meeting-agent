"""轉錄 prompt 的結構（設計見 docs/plans/2026-12-10-pause-aware-segmentation.md 附錄 B）。

固定規則放系統指示、每次不同的「本段資訊」放音檔之前、簡短任務句放音檔之後；
分段時附給模型的前一段結尾要換算成本段的相對時間，與「從 0:00 起算」一致。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.transcription.gemini_transcriber import (
    _TRANSCRIBE_PROMPT,
    TASK_LINE,
    GeminiTranscriber,
)
from app.transcription.live_session import LiveSessionManager
from app.transcription.segments import transcript_tail


class FakeClient:
    def __init__(self):
        self.calls = []
        self.files = SimpleNamespace(
            upload=lambda file: SimpleNamespace(name=f"files/{file}", state="ACTIVE"),
            delete=lambda name: None,
        )
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **args):
        self.calls.append(args)
        return SimpleNamespace(text="[0:01] 講者A：好")


def _send(transcriber, tmp_path, hint=None):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")
    client = FakeClient()
    transcriber._client = lambda key: client
    transcriber._transcribe_with_key("k", audio, hint=hint)
    (args,) = client.calls
    return args


def test_fixed_rules_go_to_the_system_instruction(tmp_path):
    args = _send(GeminiTranscriber(api_key="k"), tmp_path)
    assert args["config"].system_instruction == _TRANSCRIBE_PROMPT
    assert _TRANSCRIBE_PROMPT not in [c for c in args["contents"] if isinstance(c, str)]


def test_segment_info_before_audio_and_task_line_after(tmp_path):
    t = GeminiTranscriber(api_key="k", glossary=lambda user=None: [{"term": "林佳蓉", "note": "人名"}])
    args = _send(t, tmp_path, hint="- 先前已出現的講者：講者A。\n")
    *_, info, audio, task = args["contents"]
    assert info.startswith("# 本段資訊")
    assert "林佳蓉（人名）" in info and "先前已出現的講者：講者A" in info
    assert getattr(audio, "name", "").startswith("files/")
    assert task == TASK_LINE


def test_without_segment_info_only_audio_and_task_line(tmp_path):
    args = _send(GeminiTranscriber(api_key="k"), tmp_path)
    assert len(args["contents"]) == 2
    assert args["contents"][-1] == TASK_LINE


def test_system_instruction_states_the_time_base_example_and_silence_rule():
    assert "從 0:00 起算" in _TRANSCRIBE_PROMPT
    assert "換人說話也一定換新的一行" in _TRANSCRIBE_PROMPT
    assert "靜音" in _TRANSCRIBE_PROMPT
    # 完整範例：三行都照輸出格式
    assert "[0:03] 講者A：" in _TRANSCRIBE_PROMPT and "[0:15] 講者A：" in _TRANSCRIBE_PROMPT


def test_one_speaker_talking_long_still_gets_one_line_per_sentence():
    """「換人就換行」被讀成「沒換人就不換行」：實測一個人講一分鐘，整段寫成一行、
    只有一個時間戳，重點跳轉與時間軸就沒有用了。要明講每句各自一行。"""
    assert "每句各自一行、各自標時間" in _TRANSCRIBE_PROMPT


def test_transcript_tail_is_converted_to_the_segment_time_base():
    text = "[3:30] 講者A：太早的\n[3:45] 講者B：重疊裡的\n續行\n[3:55] 講者A：最後一句"
    assert transcript_tail(text, start=220) == "[0:05] 講者B：重疊裡的\n續行\n[0:15] 講者A：最後一句"
    assert transcript_tail(text) == text  # 沒給起點維持原樣


class HintRecorder:
    def __init__(self, texts):
        self.texts = list(texts)
        self.hints = []

    def transcribe(self, path, on_progress=None, hint=None, user=None):
        self.hints.append(hint)
        return self.texts.pop(0)


def test_live_previous_tail_uses_recording_order_and_relative_time(tmp_path):
    """第三段比第二段先到：第二段的提示要拿錄音順序上的前一段（第一段），時間換成相對。"""
    tr = HintRecorder(["[0:40] 講者A：我是主席", "[0:10] 講者B：晚到之後的", "[0:05] 講者A：中間"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, own_end=47, seq=0)
    mgr.add_chunk(sid, b"c", offset_seconds=84, own_start=94, seq=2)
    mgr.add_chunk(sid, b"b", offset_seconds=37, own_start=47, own_end=94, seq=1)
    second_hint = tr.hints[2]
    assert "[0:03] 講者A：我是主席" in second_hint
    assert "晚到之後的" not in second_hint
