"""即時聆聽 session 管理測試。"""
import threading
from pathlib import Path

import pytest

from app.transcription.live_session import LiveSessionManager, SessionNotFound


class FakeTranscriber:
    """依序回傳預先設定的文字，並記錄收到的檔案。"""

    def __init__(self, texts):
        self.texts = list(texts)
        self.received = []

    def transcribe(self, path, on_progress=None, user=None):
        self.received.append(path)
        return self.texts.pop(0)


@pytest.fixture
def manager(tmp_path):
    def make(texts):
        return LiveSessionManager(FakeTranscriber(texts), tmp_path)

    return make


def test_chunks_accumulate_transcript(manager):
    mgr = manager(["大家好", "今天討論 demo 的分工"])
    sid = mgr.start()

    r1 = mgr.add_chunk(sid, b"fake-audio-1")
    assert r1["text"] == "大家好"
    assert r1["transcript"] == "大家好"

    r2 = mgr.add_chunk(sid, b"fake-audio-2")
    assert r2["transcript"] == "大家好\n今天討論 demo 的分工"


def test_chunk_files_written_to_session_dir(manager, tmp_path):
    mgr = manager(["x"])
    sid = mgr.start()
    mgr.add_chunk(sid, b"\x1a\x45\xdf\xa3", suffix=".webm")

    session_dir = tmp_path / sid
    files = list(session_dir.glob("chunk_*.webm"))
    assert len(files) == 1
    assert files[0].read_bytes() == b"\x1a\x45\xdf\xa3"


def test_empty_transcription_not_appended(manager):
    mgr = manager(["", "有話了"])
    sid = mgr.start()
    assert mgr.add_chunk(sid, b"silence")["transcript"] == ""
    assert mgr.add_chunk(sid, b"speech")["transcript"] == "有話了"


def test_finish_closes_session(manager):
    mgr = manager(["內容"])
    sid = mgr.start()
    mgr.add_chunk(sid, b"a")

    assert mgr.finish(sid) == "內容"
    with pytest.raises(ValueError):
        mgr.add_chunk(sid, b"late-chunk")


def test_unknown_session_raises(manager):
    mgr = manager([])
    with pytest.raises(SessionNotFound):
        mgr.add_chunk("nope", b"a")
    with pytest.raises(SessionNotFound):
        mgr.finish("nope")


class FakeTranslator:
    def translate(self, text, target):
        return f"[{target}] {text}"


def test_chunk_translated_when_session_requests_it(tmp_path):
    mgr = LiveSessionManager(
        FakeTranscriber(["大家好"]), tmp_path, translator=FakeTranslator()
    )
    sid = mgr.start(translate_to="en")
    r = mgr.add_chunk(sid, b"a")
    assert r["text"] == "大家好"
    assert r["translation"] == "[en] 大家好"


def test_chunk_not_translated_by_default(tmp_path):
    mgr = LiveSessionManager(
        FakeTranscriber(["大家好"]), tmp_path, translator=FakeTranslator()
    )
    sid = mgr.start()
    assert mgr.add_chunk(sid, b"a")["translation"] is None


def test_translation_failure_does_not_break_transcription(tmp_path):
    class BrokenTranslator:
        def translate(self, text, target):
            raise RuntimeError("quota")

    mgr = LiveSessionManager(
        FakeTranscriber(["大家好"]), tmp_path, translator=BrokenTranslator()
    )
    sid = mgr.start(translate_to="en")
    r = mgr.add_chunk(sid, b"a")
    # 翻譯壞了逐字稿仍要照常運作
    assert r["text"] == "大家好"
    assert r["translation"] is None


def test_sessions_are_independent(manager, tmp_path):
    mgr = LiveSessionManager(FakeTranscriber(["s1 的話", "s2 的話"]), tmp_path)
    sid1, sid2 = mgr.start(), mgr.start()
    mgr.add_chunk(sid1, b"a")
    mgr.add_chunk(sid2, b"b")
    assert mgr.transcript(sid1) == "s1 的話"
    assert mgr.transcript(sid2) == "s2 的話"


# ---- 並發：段落順序＝錄音順序，而非「哪段先辨識完」 ----

class HintRecordingTranscriber:
    def __init__(self, texts):
        self.texts = list(texts)
        self.hints = []

    def transcribe(self, path, on_progress=None, hint=None, user=None):
        self.hints.append(hint)
        return self.texts.pop(0)


def test_known_speakers_passed_as_hint_to_next_chunk(tmp_path):
    """跨段講者一致性：第二段轉錄要帶入前面已出現的講者，模型才能沿用標籤。"""
    tr = HintRecordingTranscriber(["講者A：大家好", "講者B：你好"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a")
    mgr.add_chunk(sid, b"b")
    assert "講者A" not in tr.hints[0]  # 第一段沒有先前講者可沿用
    assert tr.hints[1] and "講者A" in tr.hints[1]  # 第二段帶入已知講者


# ---- 本次專用詞彙：會前打的詞要進轉錄，不能只進分析 ----

def test_meeting_terms_reach_the_transcriber_from_the_first_chunk(tmp_path):
    """會前打的專案代號要在「聽」的當下就生效。

    只餵給分析的話，逐字稿裡已經是聽錯的字，分析階段再統一寫法也救不回來——
    使用者看到的逐字稿仍然是錯的。
    """
    tr = HintRecordingTranscriber(["講者A：大家好"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start(terms=[{"term": "Kessel 專案", "note": ""}])
    mgr.add_chunk(sid, b"a")
    assert tr.hints[0] and "Kessel 專案" in tr.hints[0]


def test_meeting_terms_and_speaker_hint_coexist(tmp_path):
    """兩種提示是不同面向（用字 vs 講者標籤），第二段起要同時帶上。"""
    tr = HintRecordingTranscriber(["講者A：大家好", "講者B：你好"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start(terms=[{"term": "Kessel 專案", "note": ""}])
    mgr.add_chunk(sid, b"a")
    mgr.add_chunk(sid, b"b")
    assert "講者A" in tr.hints[1] and "Kessel 專案" in tr.hints[1]


def test_terms_are_scoped_to_their_own_session(tmp_path):
    """詞彙跟著 session 走：A 的專案代號不可以混進 B 那場的轉錄提示。"""
    tr = HintRecordingTranscriber(["x", "y"])
    mgr = LiveSessionManager(tr, tmp_path)
    with_terms = mgr.start(terms=[{"term": "Kessel 專案", "note": ""}])
    without = mgr.start()
    mgr.add_chunk(without, b"a")
    assert "Kessel 專案" not in (tr.hints[0] or "")
    mgr.add_chunk(with_terms, b"b")
    assert "Kessel 專案" in tr.hints[1]


class GatedTranscriber:
    """轉錄結果＝檔案內容；每段先等對應的閘門開啟，好在測試裡控制完成順序。"""

    def __init__(self):
        self.gates = {}

    def transcribe(self, path, on_progress=None, hint=None, user=None):
        from pathlib import Path

        text = Path(path).read_bytes().decode()
        self.gates.setdefault(text, threading.Event()).wait(2)
        return text


def test_chunk_order_follows_submission_not_completion(tmp_path):
    tr = GatedTranscriber()
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    session_dir = tmp_path / sid

    def add(data):
        mgr.add_chunk(sid, data)

    t1 = threading.Thread(target=add, args=(b"first",))
    t1.start()
    _wait_for(session_dir / "chunk_000.webm")  # first 已配到 index 0
    t2 = threading.Thread(target=add, args=(b"second",))
    t2.start()
    _wait_for(session_dir / "chunk_001.webm")  # second 已配到 index 1

    # 讓第二段先辨識完，第一段後完成
    tr.gates.setdefault("second", threading.Event()).set()
    tr.gates.setdefault("first", threading.Event()).set()
    t1.join(2)
    t2.join(2)

    # 完成順序是 second→first，但最終逐字稿仍照錄音順序
    assert mgr.transcript(sid) == "first\nsecond"


def _wait_for(path, timeout=2.0):
    import time

    deadline = time.time() + timeout
    while not path.exists() and time.time() < deadline:
        time.sleep(0.01)


# ---- 時間戳平移：chunk 內相對時間 → 整場會議時間 ----

def test_chunk_timestamps_shifted_by_offset(tmp_path):
    """每段獨立轉錄時模型標的是段內相對時間，要加上段落開始秒數。"""
    mgr = LiveSessionManager(
        FakeTranscriber(["[0:03] 講者A：開始討論\n[0:41] 講者B：我補充一下"]),
        tmp_path,
    )
    sid = mgr.start()
    r = mgr.add_chunk(sid, b"a", offset_seconds=45)
    assert "[0:48] 講者A：開始討論" in r["text"]
    assert "[1:26] 講者B：我補充一下" in r["text"]
    # 講者掃描不受時間前綴影響
    assert mgr._sessions[sid].speakers == ["講者A", "講者B"]


def test_chunk_without_offset_strips_relative_timestamps(tmp_path):
    """舊前端沒傳 offset：段內相對時間是錯的，寧可剝掉也不誤導。"""
    mgr = LiveSessionManager(FakeTranscriber(["[0:03] 講者A：哈囉"]), tmp_path)
    sid = mgr.start()
    r = mgr.add_chunk(sid, b"a")
    assert r["text"] == "講者A：哈囉"


def test_chunk_without_markers_gets_offset_prefix(tmp_path):
    """轉錄後端沒標時間（模型偶爾整段不標）：段首補開始時間，保住段落級時間軸。"""
    mgr = LiveSessionManager(FakeTranscriber(["講者A：哈囉"]), tmp_path)
    sid = mgr.start()
    r = mgr.add_chunk(sid, b"a", offset_seconds=90)
    assert r["text"] == "[1:30] 講者A：哈囉"


def test_offset_over_an_hour_uses_hms(tmp_path):
    mgr = LiveSessionManager(FakeTranscriber(["[0:10] 講者A：收尾"]), tmp_path)
    sid = mgr.start()
    r = mgr.add_chunk(sid, b"a", offset_seconds=3600)
    assert r["text"].startswith("[1:00:10]")


def test_translation_receives_text_without_timestamps(tmp_path):
    captured = {}

    class SpyTranslator:
        def translate(self, text, target):
            captured["text"] = text
            return "hello"

    mgr = LiveSessionManager(
        FakeTranscriber(["[0:03] 講者A：哈囉"]), tmp_path, translator=SpyTranslator()
    )
    sid = mgr.start(translate_to="en")
    r = mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert captured["text"] == "講者A：哈囉"
    assert r["translation"] == "hello"


# ---- 閒置 session 的回收 ----
# MediaJobManager 有 _prune_locked 保留最近 100 筆，這裡原本沒有對等機制：
# _sessions 只增不減、使用者關掉分頁沒按結束的 session 音檔也永遠留在磁碟上。

def make_clocked_manager(tmp_path, texts, clock):
    return LiveSessionManager(FakeTranscriber(texts), tmp_path, now=lambda: clock["t"])


def test_idle_session_pruned_after_ttl(tmp_path):
    clock = {"t": 0.0}
    mgr = make_clocked_manager(tmp_path, ["a", "b"], clock)
    abandoned = mgr.start()
    mgr.add_chunk(abandoned, b"x")
    assert (tmp_path / abandoned).exists()

    clock["t"] = LiveSessionManager.SESSION_TTL_SECONDS + 1
    mgr.start()  # 任何一次操作都順手回收過期的

    assert not (tmp_path / abandoned).exists()  # 音檔不再佔磁碟
    with pytest.raises(SessionNotFound):
        mgr.transcript(abandoned)  # 記憶體也放掉了


def test_active_session_survives_long_meeting(tmp_path):
    """兩小時的會議：每段音訊都刷新活躍時間，不能被自己的 TTL 清掉。"""
    clock = {"t": 0.0}
    mgr = make_clocked_manager(tmp_path, ["一", "二", "三"], clock)
    sid = mgr.start()

    for text in ("一", "二", "三"):
        clock["t"] += LiveSessionManager.SESSION_TTL_SECONDS * 0.9
        assert mgr.add_chunk(sid, b"x")["text"] == text

    assert mgr.transcript(sid) == "一\n二\n三"


def test_finished_session_reports_closed_then_is_released(tmp_path):
    """剛結束時遲到的音訊段要拿到「已結束」的明確訊息（不是 404），
    TTL 過後才把整筆放掉。"""
    clock = {"t": 0.0}
    mgr = make_clocked_manager(tmp_path, ["內容"], clock)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a")
    mgr.finish(sid)

    with pytest.raises(ValueError):
        mgr.add_chunk(sid, b"late-chunk")

    clock["t"] += LiveSessionManager.SESSION_TTL_SECONDS + 1
    mgr.start()
    with pytest.raises(SessionNotFound):
        mgr.add_chunk(sid, b"much-later-chunk")


# ---- 預錄聲音辨識：會前每人錄一段樣本，結束時比對出誰是誰 ----

class FakeMatcher:
    def __init__(self, result=None, error=None):
        self.result = result or {}
        self.error = error
        self.calls = []

    def match(self, enrollments, evidence):
        self.calls.append((enrollments, evidence))
        if self.error:
            raise self.error
        return self.result


def _mgr_with_matcher(tmp_path, texts, matcher):
    # spawn 改成原地執行：提早比對平常跑在背景執行緒，測試要的是「比了幾次、
    # 比出什麼」，交給執行緒排程會讓斷言時有時無
    return LiveSessionManager(
        HintRecordingTranscriber(texts),
        tmp_path,
        voice_matcher=matcher,
        spawn=lambda fn: fn(),
    )


def test_enroll_writes_the_sample_and_counts_people(tmp_path):
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    sid = mgr.start()
    assert mgr.enroll(sid, "王小明", b"sample-1") == 1
    assert mgr.enroll(sid, "李美華", b"sample-2") == 2
    files = sorted((tmp_path / sid).glob("enroll_*"))
    assert [f.read_bytes() for f in files] == [b"sample-1", b"sample-2"]


def test_enroll_rejects_more_people_than_the_cap(tmp_path):
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    mgr.MAX_ENROLLMENTS = 2
    sid = mgr.start()
    mgr.enroll(sid, "甲", b"a")
    mgr.enroll(sid, "乙", b"b")
    with pytest.raises(ValueError):
        mgr.enroll(sid, "丙", b"c")


def test_enroll_rejects_unsafe_names(tmp_path):
    """姓名會被寫進逐字稿的講者欄，含冒號就會造出假標籤——擋在入口。"""
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    sid = mgr.start()
    with pytest.raises(ValueError):
        mgr.enroll(sid, "王小明：主席", b"a")
    with pytest.raises(ValueError):
        mgr.enroll(sid, "   ", b"a")


def test_enroll_belongs_to_its_owner(tmp_path):
    """別人的 session 一律當作不存在（與 add_chunk / finish 同一條規則）。"""
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    sid = mgr.start(user="alice")
    with pytest.raises(SessionNotFound):
        mgr.enroll(sid, "王小明", b"a", user="bob")


def test_voice_mapping_without_enrollments_never_calls_the_matcher(tmp_path):
    """沒開這個功能就不能有任何成本——連 API 都不該打。"""
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：大家好"], matcher)
    sid = mgr.start()
    mgr.add_chunk(sid, b"audio")
    assert mgr.voice_mapping(sid) == {}
    assert matcher.calls == []


def test_voice_mapping_passes_samples_and_labelled_evidence(tmp_path):
    """比對要同時拿到樣本音檔，以及「音訊＋那段的逐字稿」的證據。"""
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：大家好"], matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    mgr.add_chunk(sid, b"audio", offset_seconds=0)  # 前端一律帶偏移，時間戳才留得住

    assert mgr.voice_mapping(sid) == {"講者A": "王小明"}
    enrollments, evidence = matcher.calls[0]
    assert [e["name"] for e in enrollments] == ["王小明"]
    assert enrollments[0]["path"].read_bytes() == b"sample"
    assert evidence[0]["transcript"] == "[0:01] 講者A：大家好"
    assert evidence[0]["path"].read_bytes() == b"audio"


def test_voice_mapping_survives_a_matcher_failure(tmp_path):
    """比對是加分項，掛掉就回空對應，不能擋住一場已經開完的會議。"""
    matcher = FakeMatcher(error=RuntimeError("額度用完"))
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：大家好"], matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    mgr.add_chunk(sid, b"audio")
    assert mgr.voice_mapping(sid) == {}


def test_samples_are_deleted_with_the_session(tmp_path):
    """聲紋是生物特徵資料：跟著錄音段一起在 finish() 就刪掉，不留在磁碟。"""
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：大家好"], FakeMatcher())
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    mgr.add_chunk(sid, b"audio")
    assert list((tmp_path / sid).glob("enroll_*"))
    mgr.finish(sid)
    assert not (tmp_path / sid).exists()


def test_enroll_rejects_a_duplicate_name(tmp_path):
    """兩份樣本掛同一個名字，比對只會更混亂——而且下游遇到重複姓名會整批放棄。

    使用者多半是分不清哪一列還沒錄而重錄了同一個人，當場擋下來比事後失效好。
    """
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"a")
    with pytest.raises(ValueError):
        mgr.enroll(sid, "王小明", b"b")
    with pytest.raises(ValueError):
        mgr.enroll(sid, "  王小明  ", b"b")  # 前後空白不算不同的人


def test_voice_mapping_is_cached_so_retrying_the_analysis_keeps_the_names(tmp_path):
    """分析失敗後按「重試分析」，比對結果必須還在。

    finish() 會刪掉整個 session 目錄（樣本與錄音段都在裡面），但 session 物件
    本身留著等 TTL 回收。沒有快取的話，第二次 voice_mapping 會拿著已經不存在
    的檔案路徑去比對，例外被吞掉之後回空 dict——使用者看到的是第一次有姓名、
    重試後整份退回「講者A」，而且沒有任何訊息說明為什麼。
    """
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：大家好"], matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    mgr.add_chunk(sid, b"audio", offset_seconds=0)

    assert mgr.voice_mapping(sid) == {"講者A": "王小明"}
    mgr.finish(sid)

    assert mgr.voice_mapping(sid) == {"講者A": "王小明"}
    assert len(matcher.calls) == 1  # 音檔都沒了，不該再白打一次 API


def test_early_voice_match_runs_once_enough_chunks_are_in(tmp_path):
    """開完一小時才發現預錄沒生效已經來不及——前幾段就先比一次。

    比對結果隨當段回傳，前端才能當場顯示「已認出王小明」。
    """
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(
        tmp_path, ["[0:01] 講者A：大家好", "[0:50] 講者A：那我們開始"], matcher
    )
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")

    first = mgr.add_chunk(sid, b"audio-1", offset_seconds=0)
    assert first["names"] == {}  # 才一段，還不夠比
    assert matcher.calls == []

    second = mgr.add_chunk(sid, b"audio-2", offset_seconds=45)
    assert second["names"] == {"講者A": "王小明"}
    assert len(matcher.calls) == 1


def test_early_match_is_not_repeated_on_every_later_chunk(tmp_path):
    """比對用的是強模型，一場會議打太多次既慢又燒額度。"""
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(tmp_path, ["[0:01] 講者A：一"] * 4, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    for i in range(4):
        mgr.add_chunk(sid, b"audio", offset_seconds=i * 45)
    assert len(matcher.calls) == 1


def test_early_match_never_blocks_the_chunk_response(tmp_path):
    """比對是背景工作：轉錄結果要立刻回給前端，不能等比對跑完。"""
    started = threading.Event()
    release = threading.Event()

    class SlowMatcher(FakeMatcher):
        def match(self, enrollments, evidence):
            started.set()
            release.wait(2)
            return super().match(enrollments, evidence)

    matcher = SlowMatcher({"講者A": "王小明"})
    mgr = LiveSessionManager(  # 用預設的背景執行緒，不注入 inline spawn
        HintRecordingTranscriber(["[0:01] 講者A：一", "[0:50] 講者A：二"]),
        tmp_path,
        voice_matcher=matcher,
    )
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"sample")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45)  # 比對卡在 release 上也必須回得來

    assert started.wait(2)
    release.set()


def test_final_mapping_merges_what_the_early_match_already_found(tmp_path):
    """後半場才發言的人要補上，前半場認出來的不能被覆蓋掉。"""
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(
        tmp_path,
        ["[0:01] 講者A：一", "[0:50] 講者A：二", "[1:40] 講者B：我是後來才到的"],
        matcher,
    )
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"s1")
    mgr.enroll(sid, "李美華", b"s2")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45)  # 這裡提早比出講者A
    mgr.add_chunk(sid, b"c", offset_seconds=90)

    matcher.result = {"講者B": "李美華"}  # 最後一次比對只認出後來的人
    assert mgr.voice_mapping(sid) == {"講者A": "王小明", "講者B": "李美華"}


def test_merging_drops_a_name_that_would_land_on_two_labels(tmp_path):
    """同一個姓名掛在兩個代號上，下游 apply_speaker_names 會整批放棄。

    後一次比對看到的證據比較多，衝突時留新的、丟舊的，其他正確的對應才保得住。
    """
    matcher = FakeMatcher({"講者A": "王小明"})
    mgr = _mgr_with_matcher(
        tmp_path, ["[0:01] 講者A：一", "[0:50] 講者A：二", "[1:40] 講者B：三"], matcher
    )
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"s1")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45)
    mgr.add_chunk(sid, b"c", offset_seconds=90)

    matcher.result = {"講者B": "王小明"}
    assert mgr.voice_mapping(sid) == {"講者B": "王小明"}


def test_enrolled_names_are_reported_for_the_finish_summary(tmp_path):
    """要能告訴使用者「預錄的 4 位認出了哪 2 位」，就得拿得到完整名單。"""
    mgr = _mgr_with_matcher(tmp_path, [], FakeMatcher())
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"a")
    mgr.enroll(sid, "李美華", b"b")
    assert mgr.enrolled_names(sid) == ["王小明", "李美華"]


# ---- 分段重疊：不讓一句話被 45 秒的硬切點剁成兩半 ----

def test_overlapping_seconds_are_dropped_from_the_next_chunk(tmp_path):
    """重疊那幾秒會被轉錄兩次，依絕對時間濾掉重複的行。"""
    tr = HintRecordingTranscriber(
        ["[0:00] 講者A：大家好", "[0:00] 講者A：大家好\n[0:05] 講者A：今天要談排程"]
    )
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    # 第二段的音訊從 42 秒開始（往前多抓 3 秒），新內容從 45 秒起
    second = mgr.add_chunk(sid, b"b", offset_seconds=42, overlap_seconds=3)
    assert second["text"] == "[0:47] 講者A：今天要談排程"
    assert "[0:42]" not in second["transcript"]


def test_chunk_hint_carries_the_previous_segments_tail(tmp_path):
    """只給講者名單，模型沒聽過前一段，無從知道「講者B」是哪個嗓音。

    附上重疊處的逐字稿當對照樣本，它才對得回既有標籤（與長檔分段同一招）。
    """
    tr = HintRecordingTranscriber(["[0:40] 講者A：我是主席", "[0:50] 講者B：收到"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, own_end=47)
    # 第二段從 37 秒開錄：40 秒那句落在它的前導裡，時間換成本段的 [0:03]
    mgr.add_chunk(sid, b"b", offset_seconds=37, own_start=47)
    assert "[0:03] 講者A：我是主席" in tr.hints[1]


def test_first_chunk_is_told_to_label_even_a_single_speaker(tmp_path):
    """開場常是主席一個人講；模型省略標註的話，第一段就沒有任何標籤，
    後續段也拿不到可沿用的講者清單，跨段一致性整條失效。"""
    tr = HintRecordingTranscriber(["[0:01] 講者A：大家好"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert tr.hints[0] and "標註講者" in tr.hints[0]


# ---- pyannote 講者分離：結束時整場重標 ----

class FakeLiveDiarizer:
    def __init__(self, text="[0:00] 講者B：pyannote 重標", prior=None, error=None, overlaps=None):
        self.calls = []
        self.overlaps = overlaps or []
        self.text = text
        self.prior = prior if prior is not None else {}
        self.error = error

    def relabel_session(self, transcript, pieces, enrollments):
        self.calls.append((transcript, pieces, enrollments))
        if self.error:
            raise self.error
        return self.text, dict(self.prior), list(self.overlaps)


def _diarized_mgr(tmp_path, texts, diarizer, matcher=None):
    return LiveSessionManager(
        FakeTranscriber(texts), tmp_path, diarizer=diarizer, voice_matcher=matcher,
        spawn=lambda fn: fn(),
    )


def test_diarize_session_without_diarizer_returns_none(tmp_path):
    mgr = LiveSessionManager(FakeTranscriber(["[0:01] 講者A：嗨"]), tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.diarize_session(sid) is None


def test_diarize_session_passes_chunks_with_overlap_and_session_start(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一", "[0:05] 講者A：二"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", suffix=".webm", offset_seconds=0)
    mgr.add_chunk(sid, b"b", suffix=".webm", offset_seconds=45, overlap_seconds=3)

    mgr.diarize_session(sid)

    (transcript, pieces, enrollments), = diarizer.calls
    assert transcript == "[0:01] 講者A：一\n[0:50] 講者A：二"
    assert pieces == [
        {"path": tmp_path / sid / "chunk_000.webm", "skip": 0.0, "start": 0.0},
        {"path": tmp_path / sid / "chunk_001.webm", "skip": 3.0, "start": 48.0},
    ]
    assert enrollments == []


def test_speaker_overlaps_are_kept_after_diarizing(tmp_path):
    marks = [{"time": "0:00", "with": ["講者A"]}]
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], FakeLiveDiarizer(overlaps=marks))
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.speaker_overlaps(sid) == []  # 還沒重標
    mgr.diarize_session(sid)
    mgr.finish(sid)
    # finish 刪掉音檔之後「重試分析」還要拿得到
    assert mgr.speaker_overlaps(sid) == marks


def test_speaker_overlaps_empty_when_diarizing_fails(tmp_path):
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], FakeLiveDiarizer(error=RuntimeError("x")))
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.diarize_session(sid)
    assert mgr.speaker_overlaps(sid) == []


def test_diarize_session_passes_enrollments(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"voice")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.diarize_session(sid)
    (_, _, enrollments), = diarizer.calls
    assert [e["name"] for e in enrollments] == ["王小明"]


def test_finish_returns_the_relabelled_transcript_and_prior_is_cached(tmp_path):
    diarizer = FakeLiveDiarizer(prior={"講者B": "王小明"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)

    assert mgr.diarize_session(sid) == {"講者B": "王小明"}
    assert mgr.finish(sid) == "[0:00] 講者B：pyannote 重標"
    # 「重試分析」：音檔已經刪了，不能重打 API，姓名與重標結果都要還在
    assert mgr.diarize_session(sid) == {"講者B": "王小明"}
    assert mgr.finish(sid) == "[0:00] 講者B：pyannote 重標"
    assert len(diarizer.calls) == 1


def test_diarized_names_replace_the_gemini_voice_cache(tmp_path):
    """pyannote 重編過代號，Gemini 提早比對快取裡的「講者A」已經對不上新逐字稿。"""
    diarizer = FakeLiveDiarizer(prior={"講者B": "王小明"})
    matcher = FakeMatcher({"講者A": "李大華"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一", "[0:50] 講者A：二"], diarizer, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"v1")
    mgr.enroll(sid, "李大華", b"v2")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45)  # 第 2 段觸發 Gemini 提早比對（照舊）
    assert matcher.calls  # 提早比對這個既有功能沒有被動到

    mgr.diarize_session(sid)
    mgr.finish(sid)
    assert mgr.voice_mapping(sid) == {"講者B": "王小明"}


def test_diarize_session_gives_up_without_offsets(tmp_path):
    # 舊版前端沒帶 offset：逐字稿的時間戳已經被剝掉，分群結果對不回任何一行
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a")
    assert mgr.diarize_session(sid) is None
    assert diarizer.calls == []


def test_diarize_session_failure_falls_back_to_gemini_transcript(tmp_path):
    diarizer = FakeLiveDiarizer(error=RuntimeError("pyannote down"))
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.diarize_session(sid) is None
    assert mgr.finish(sid) == "[0:01] 講者A：一"


def test_diarize_session_skips_chunks_missing_on_disk(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一", "[0:05] 講者A：二"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45)
    (tmp_path / sid / "chunk_000.webm").unlink()
    mgr.diarize_session(sid)
    (_, pieces, _), = diarizer.calls
    assert [p["path"].name for p in pieces] == ["chunk_001.webm"]


def test_diarize_session_without_any_speech_returns_none(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, [""], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.diarize_session(sid) is None
    assert diarizer.calls == []


def test_voice_mapping_after_diarization_does_not_mix_in_gemini_labels(tmp_path):
    """重標之後代號已換成 pyannote 那套；背景的 Gemini 比對再寫回舊代號，
    姓名就會掛到錯的人身上。"""
    diarizer = FakeLiveDiarizer(prior={"講者B": "王小明"})
    matcher = FakeMatcher({"講者A": "李大華"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"v1")
    mgr.add_chunk(sid, b"a", offset_seconds=0)

    mgr.diarize_session(sid)
    assert mgr.voice_mapping(sid) == {"講者B": "王小明"}  # 音檔還在，也不再用 Gemini 比
    assert matcher.calls == []


class GatedLiveDiarizer(FakeLiveDiarizer):
    """relabel_session 卡在閘門上，模擬長會議串接＋上傳＋比對要跑好幾分鐘。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.entered = threading.Event()
        self.gate = threading.Event()

    def relabel_session(self, transcript, pieces, enrollments):
        self.entered.set()
        assert self.gate.wait(5), "測試閘門逾時"
        return super().relabel_session(transcript, pieces, enrollments)


def test_concurrent_finish_retry_does_not_diarize_twice(tmp_path):
    """長會議結束要跑好幾分鐘；網路斷線後按「重試分析」，第二個請求不能再建一次
    voiceprint（按個計費），也不能跟第一個搶寫同一份暫存音檔。"""
    diarizer = GatedLiveDiarizer(prior={"講者B": "王小明"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)

    results = {}
    first = threading.Thread(target=lambda: results.setdefault("first", mgr.diarize_session(sid)))
    first.start()
    assert diarizer.entered.wait(5)
    second = threading.Thread(target=lambda: results.setdefault("second", mgr.diarize_session(sid)))
    second.start()
    second.join(0.2)
    assert second.is_alive()  # 第二個請求在等第一個，而不是自己再跑一次

    diarizer.gate.set()
    first.join(5)
    second.join(5)
    assert len(diarizer.calls) == 1
    assert results == {"first": {"講者B": "王小明"}, "second": {"講者B": "王小明"}}


def test_waiting_retry_falls_back_when_the_first_attempt_fails(tmp_path):
    diarizer = GatedLiveDiarizer(error=RuntimeError("pyannote down"))
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)

    results = {}
    first = threading.Thread(target=lambda: results.setdefault("first", mgr.diarize_session(sid)))
    first.start()
    assert diarizer.entered.wait(5)
    second = threading.Thread(target=lambda: results.setdefault("second", mgr.diarize_session(sid)))
    second.start()
    diarizer.gate.set()
    first.join(5)
    second.join(5)
    assert len(diarizer.calls) == 1
    assert results == {"first": None, "second": None}


# ---- voiceprint 停用（PYANNOTE_VOICEPRINT_ENABLED 預設關）----

def test_session_without_enrollments_still_uses_pyannote_when_voiceprints_are_disabled(tmp_path):
    diarizer = FakeLiveDiarizer()
    diarizer.voiceprints_enabled = False
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.diarize_session(sid) == {}
    assert len(diarizer.calls) == 1


# ---- voiceprint 停用時：pyannote 重標後，再用 Gemini 聲紋比對把姓名對上新代號 ----

RELABELLED = "[0:01] 講者A：主席開場\n[0:50] 講者B：委員發言"


def test_enrolled_session_is_relabelled_then_names_matched_on_new_labels(tmp_path):
    """voiceprint 按個計費、先停用。預錄的姓名改由 Gemini 聲紋比對，但比對的是 pyannote
    重標後的代號——聆聽中 Gemini 提早認出的名字掛在它自己的代號上，重標後就對不上了。"""
    diarizer = FakeLiveDiarizer(text=RELABELLED, prior={"講者Z": "不該出現"})
    diarizer.voiceprints_enabled = False
    matcher = FakeMatcher({"講者B": "王小明"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：主席開場", "[0:50] 講者A：委員發言"], diarizer, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"voice")
    mgr.add_chunk(sid, b"a", suffix=".webm", offset_seconds=0)
    mgr.add_chunk(sid, b"b", suffix=".webm", offset_seconds=45, overlap_seconds=3)
    matcher.calls.clear()  # 聆聽中第 2 段的提早比對（Gemini 舊代號）不算

    prior = mgr.diarize_session(sid)

    (_, _, enrollments_sent), = diarizer.calls
    assert enrollments_sent == []  # 不建任何 voiceprint
    (enrollments, evidence), = matcher.calls
    assert [e["name"] for e in enrollments] == ["王小明"]
    # 證據是「重標後」各段的逐字稿，搭配該段的錄音檔
    assert {(Path(e["path"]).name, e["transcript"]) for e in evidence} == {
        ("chunk_000.webm", "[0:01] 講者A：主席開場"),
        ("chunk_001.webm", "[0:50] 講者B：委員發言"),
    }
    assert prior == {"講者B": "王小明"}
    assert mgr.finish(sid) == RELABELLED
    assert mgr.voice_mapping(sid) == {"講者B": "王小明"}  # 重試分析沿用


def test_name_matching_failure_keeps_the_relabelled_transcript(tmp_path):
    diarizer = FakeLiveDiarizer(text=RELABELLED)
    diarizer.voiceprints_enabled = False
    matcher = FakeMatcher(error=RuntimeError("gemini 503"))
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：主席開場"], diarizer, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"voice")
    mgr.add_chunk(sid, b"a", offset_seconds=0)

    assert mgr.diarize_session(sid) == {}
    assert mgr.finish(sid) == RELABELLED


def test_voiceprint_enabled_path_does_not_call_gemini_matcher(tmp_path):
    diarizer = FakeLiveDiarizer(text=RELABELLED, prior={"講者B": "王小明"})
    matcher = FakeMatcher({"講者B": "李大華"})
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：主席開場"], diarizer, matcher)
    sid = mgr.start()
    mgr.enroll(sid, "王小明", b"voice")
    mgr.add_chunk(sid, b"a", offset_seconds=0)
    assert mgr.diarize_session(sid) == {"講者B": "王小明"}
    assert matcher.calls == []


def test_active_count_skips_finished_and_idle_sessions(tmp_path):
    """health 用它判斷「現在部署會不會打斷誰」。結束的不算；十分鐘沒收到音訊段
    的多半是關掉分頁沒按結束，也不算——否則它會擋住部署整整兩小時。"""
    clock = {"t": 0.0}
    mgr = make_clocked_manager(tmp_path, ["a", "b"], clock)
    done = mgr.start()
    mgr.finish(done)
    mgr.start()
    assert mgr.active_count() == 1

    clock["t"] = LiveSessionManager.ACTIVE_WINDOW_SECONDS + 1
    assert mgr.active_count() == 0


# ---- 重送的段：同一段不轉兩次、遲到的段照錄音順序歸位 ----
# 實際踩到：某段的回應在網路上掉了（伺服器其實已轉好），前端當成失敗、結束時補送，
# 後端又依「到達順序」配了最後一格——逐字稿結尾多出一份前面時間段的內容。

class FlakyTranscriber(FakeTranscriber):
    """第一次呼叫丟例外，之後照常。"""

    def __init__(self, texts):
        super().__init__(texts)
        self.failed = False

    def transcribe(self, path, on_progress=None, user=None):
        if not self.failed:
            self.failed = True
            raise RuntimeError("Gemini 503")
        return super().transcribe(path)


def test_resent_chunk_is_not_transcribed_twice(tmp_path):
    tr = FakeTranscriber(["[0:01] 講者A：一", "[0:02] 講者B：二", "[0:02] 講者B：二（重轉）"])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, seq=0)
    mgr.add_chunk(sid, b"b", offset_seconds=45, seq=1)

    again = mgr.add_chunk(sid, b"b", offset_seconds=45, seq=1)

    assert len(tr.received) == 2
    assert mgr.transcript(sid) == "[0:01] 講者A：一\n[0:47] 講者B：二"
    # 前端重送多半是沒收到第一次的回應：把那段的字幕補給它
    assert again["text"] == "[0:47] 講者B：二"
    assert len(list((tmp_path / sid).glob("chunk_*"))) == 2


def test_late_chunk_takes_its_recording_position(tmp_path):
    mgr = LiveSessionManager(
        FakeTranscriber(["[0:01] 講者A：一", "[0:01] 講者A：三", "[0:01] 講者A：二"]), tmp_path
    )
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, seq=0)
    mgr.add_chunk(sid, b"c", offset_seconds=90, seq=2)
    mgr.add_chunk(sid, b"b", offset_seconds=45, seq=1)  # 失敗後結束時才補送成功

    assert mgr.transcript(sid) == "[0:01] 講者A：一\n[0:46] 講者A：二\n[1:31] 講者A：三"


def test_failed_chunk_can_be_resent_and_is_kept_once(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = LiveSessionManager(
        FlakyTranscriber(["[0:01] 講者A：一"]), tmp_path, diarizer=diarizer, spawn=lambda fn: fn()
    )
    sid = mgr.start()
    with pytest.raises(RuntimeError):
        mgr.add_chunk(sid, b"a", offset_seconds=0, seq=0)

    assert mgr.add_chunk(sid, b"a", offset_seconds=0, seq=0)["text"] == "[0:01] 講者A：一"
    mgr.diarize_session(sid)

    # 失敗那次的音檔不能留著：整場重標會把同一段聲音串接兩次
    (_, pieces, _), = diarizer.calls
    assert len(pieces) == 1


def test_diarize_pieces_follow_recording_order(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一", "[0:01] 講者A：三", "[0:01] 講者A：二"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, seq=0)
    mgr.add_chunk(sid, b"c", offset_seconds=90, seq=2)
    mgr.add_chunk(sid, b"b", offset_seconds=45, seq=1)

    mgr.diarize_session(sid)

    (_, pieces, _), = diarizer.calls
    assert [p["start"] for p in pieces] == [0.0, 45.0, 90.0]


# ---- 停頓切段：負責範圍（own_start / own_end）與接縫 ----

def test_sentence_spanning_forced_cut_is_not_lost(tmp_path):
    """一句話從 50 秒講到 58 秒，強制切段在 55 秒：整句都要留下。"""
    tr = FakeTranscriber([
        "[0:30] 講者A：先講結論\n[0:50] 講者A：我們下週三前",
        # 第二段從 37 秒開錄（時間相對於本段開頭）
        "[0:13] 講者A：我們下週三前把報告交出去\n[0:25] 講者B：好，收到",
    ])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", offset_seconds=0, own_end=55, forced=True, seq=0)
    r = mgr.add_chunk(sid, b"b", offset_seconds=37, own_start=55, seq=1)
    assert r["transcript"] == (
        "[0:30] 講者A：先講結論\n[0:50] 講者A：我們下週三前把報告交出去\n[1:02] 講者B：好，收到"
    )


def test_tail_lines_belong_to_the_next_chunk(tmp_path):
    tr = FakeTranscriber([
        "[0:40] 講者A：先講結論\n[0:48] 講者B：好",
        "[0:03] 講者A：先講結論\n[0:11] 講者B：好\n[0:33] 講者B：收到",
    ])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    first = mgr.add_chunk(sid, b"a", offset_seconds=0, own_end=47.1, seq=0)
    assert first["text"] == "[0:40] 講者A：先講結論"  # 尾巴裡的「好」交給下一段
    r = mgr.add_chunk(sid, b"b", offset_seconds=37, own_start=47.1, seq=1)
    assert r["text"] == "[0:48] 講者B：好\n[1:10] 講者B：收到"
    assert r["transcript"] == "[0:40] 講者A：先講結論\n[0:48] 講者B：好\n[1:10] 講者B：收到"


def test_late_previous_chunk_assembles_the_same_transcript(tmp_path):
    """前一段重送晚到：組出來的逐字稿與照順序到達時相同。"""
    tr = FakeTranscriber([
        "[0:13] 講者A：我們下週三前把報告交出去\n[0:25] 講者B：好，收到",
        "[0:30] 講者A：先講結論\n[0:50] 講者A：我們下週三前",
    ])
    mgr = LiveSessionManager(tr, tmp_path)
    sid = mgr.start()
    mgr.add_chunk(sid, b"b", offset_seconds=37, own_start=55, seq=1)
    r = mgr.add_chunk(sid, b"a", offset_seconds=0, own_end=55, forced=True, seq=0)
    assert r["transcript"] == (
        "[0:30] 講者A：先講結論\n[0:50] 講者A：我們下週三前把報告交出去\n[1:02] 講者B：好，收到"
    )


def test_diarize_session_uses_owned_ranges(tmp_path):
    diarizer = FakeLiveDiarizer()
    mgr = _diarized_mgr(tmp_path, ["[0:01] 講者A：一", "[0:15] 講者A：二"], diarizer)
    sid = mgr.start()
    mgr.add_chunk(sid, b"a", suffix=".webm", offset_seconds=0, own_end=47.5, seq=0)
    mgr.add_chunk(sid, b"b", suffix=".webm", offset_seconds=37.2, own_start=47.5, seq=1)

    mgr.diarize_session(sid)

    (_, pieces, _), = diarizer.calls
    assert pieces == [
        {"path": tmp_path / sid / "chunk_000.webm", "skip": 0.0, "start": 0.0, "length": 47.5},
        {"path": tmp_path / sid / "chunk_001.webm", "skip": pytest.approx(10.3), "start": 47.5},
    ]
