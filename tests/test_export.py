"""匯出（Markdown 會議報告）測試。"""
from app.export import meeting_report_md
from tests.test_models import make_valid_payload


def make_record():
    payload = make_valid_payload()
    return {"meeting": payload["meeting"], "decisions": payload["decisions"]}


def test_meeting_report_md_contains_summary():
    md = meeting_report_md(make_record(), tasks=[])
    assert "討論 7 月里程碑進度與分工。" in md


def test_meeting_report_md_handles_missing_summary():
    """summary 功能沒被使用（None）時，報告不能出現 Python 的 "None" 字樣。"""
    record = make_record()
    record["meeting"]["summary"] = None
    md = meeting_report_md(record, tasks=[])
    assert "None" not in md


def test_meeting_report_md_includes_highlights_with_time():
    record = make_record()
    record["highlights"] = make_valid_payload()["highlights"]
    md = meeting_report_md(record, tasks=[])
    assert "## 會議重點" in md
    assert "1. 決定後端採用 FastAPI（1:02）" in md


def test_meeting_report_md_omits_highlights_section_when_empty():
    md = meeting_report_md(make_record(), tasks=[])
    assert "會議重點" not in md


def test_report_includes_kind_specific_sections():
    """種類專屬區塊（BANT、事件時間軸…）也要進 Markdown 報告，
    不然下載下來的檔案跟畫面上看到的不一樣。"""
    record = {
        "id": "m1",
        "meeting": {"title": "客戶拜訪", "date": "2026-08-10", "attendees": [], "summary": None},
        "decisions": [],
        "pending_items": [],
        "sections": [
            {"label": "預算", "items": ["年度預算 50 萬"]},
            {"label": "時程", "items": []},
        ],
    }
    md = meeting_report_md(record, [])
    assert "## 預算" in md
    assert "- 年度預算 50 萬" in md
    assert "## 時程" in md
    assert "（本次未提及）" in md


def test_report_ends_with_the_transcript():
    """只有 AI 摘要的話，下載的人沒辦法回頭查證摘要寫得對不對。"""
    record = make_record()
    record["transcript"] = "[0:08] 講者A：開始吧\n[0:12] 講者B：好"
    md = meeting_report_md(record, tasks=[])
    assert md.rstrip().endswith("[0:12] 講者B：好")
    tail = md[md.index("## 逐字稿"):]
    # Markdown 會把相鄰的行併成一段，每句之間要空一行才不會黏成一大塊
    assert "[0:08] 講者A：開始吧\n\n[0:12] 講者B：好" in tail


def test_report_skips_blank_transcript_lines():
    record = make_record()
    record["transcript"] = "[0:08] 講者A：開始吧\n\n\n[0:12] 講者B：好\n"
    md = meeting_report_md(record, tasks=[])
    assert "開始吧\n\n[0:12]" in md


def test_report_omits_transcript_section_when_there_is_none():
    assert "逐字稿" not in meeting_report_md(make_record(), tasks=[])
    record = {**make_record(), "transcript": "  \n"}
    assert "逐字稿" not in meeting_report_md(record, tasks=[])


def test_report_says_which_model_transcribed_it():
    """錯字多寡跟用哪個模型很有關；拿到檔案的人要看得出來。"""
    record = {**make_record(), "transcribe_models": ["gemini-3.5-flash-lite", "gemini-3.6-flash"]}
    md = meeting_report_md(record, tasks=[])
    assert "- 轉錄模型：gemini-3.5-flash-lite、gemini-3.6-flash" in md


def test_report_omits_model_line_when_unknown():
    assert "轉錄模型" not in meeting_report_md(make_record(), tasks=[])


def test_report_marks_lines_where_several_people_spoke_at_once():
    record = make_record()
    record["transcript"] = "[0:03] 講者A：好\n[0:03] 講者B：請\n[0:08] 講者A：那就這樣\n續行沒有時間"
    record["speaker_overlaps"] = [{"time": "0:03", "with": ["講者A", "講者B"]}]
    md = meeting_report_md(record, tasks=[])
    # 同一秒的幾行共用一筆標記，各自扣掉自己
    assert "[0:03] 講者A：好（與講者B同時發言）" in md
    assert "[0:03] 講者B：請（與講者A同時發言）" in md
    assert "[0:08] 講者A：那就這樣\n" in md
    assert "續行沒有時間\n" in md


def test_report_without_overlap_marks_is_unchanged():
    record = make_record()
    record["transcript"] = "[0:08] 講者A：開始吧"
    record["speaker_overlaps"] = []
    assert meeting_report_md(record, tasks=[]).rstrip().endswith("[0:08] 講者A：開始吧")


def test_report_excludes_a_renamed_speaker_from_their_own_line():
    # 改名後講者欄是真名，不是「講者X」代號
    record = make_record()
    record["transcript"] = "[0:09] 講者A：好\n[0:09] 王小明：不過還有一個問題"
    record["speaker_overlaps"] = [{"time": "0:09", "with": ["講者A", "王小明"]}]
    md = meeting_report_md(record, tasks=[])
    assert "[0:09] 講者A：好（與王小明同時發言）" in md
    assert "[0:09] 王小明：不過還有一個問題（與講者A同時發言）" in md
