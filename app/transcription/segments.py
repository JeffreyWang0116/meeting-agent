"""把「分段獨立轉錄」的結果縫合成一份逐字稿的共用工具。

即時聆聽（每 45 秒一段）與長音檔上傳（切成數分鐘一段）都會遇到同樣的問題：
每段是獨立丟給模型轉錄的，所以

1. 時間戳都是「相對本段開頭」的（第二段的 [0:05] 其實是整場的 [4:05]）
2. 講者標籤每段都重新從「講者A」編號，同一個人在不同段會變成不同代號

這裡集中處理這兩件事，讓兩條路徑共用同一套規則（也與前端 js/transcript.js 的
TIME_RE / SPEAKER_RE 對齊）。
"""
from __future__ import annotations

import re

# 行首時間標記。模型不會乖乖照 [分:秒] 兩位數格式輸出，實測 gemini-flash-lite
# 會吐出「[00]」（漏掉「0:」）和「[0:1]」（秒數只有一位），所以各段一律放寬成
# 1~2 位、冒號段數 0~2。
#
# 認不得的代價是連鎖的：該行被當成「沒有時間標記」，分段平移時又補一個標記
# 變成「[4:00] [0:1] 內容」；講者擷取也會被時間戳裡的冒號截斷，把「[0」當成
# 講者名存進跨段清單，污染後續段的提示。
# 輸出一律經過 format_time 正規化成 [分:秒]，所以下游只會看到標準格式。
TIME_PREFIX_RE = re.compile(r"^\s*\[(\d{1,2}(?::\d{1,2}){0,2})\]\s*")
# 行首連續好幾個時間標記（模型偶爾吐「[3:51] [3:51] 講者B：。」）。只認第一個，其餘丟掉：
# 留著的話平移後變成「[15:31] [3:51] 講者B：。」，第二個標記被當成內文顯示，
# 裡面的數字還讓 _has_speech 誤判成有內容、空話因此濾不掉
REPEATED_TIME_RE = re.compile(r"^(?:\s*\[\d{1,2}(?::\d{1,2}){0,2}\]\s*)+")

# 行首的講者標註，例如「講者A：」。務必先用 strip_time_prefix 去掉時間戳再比對
# ——時間戳裡的冒號會讓行首比對誤抓成「[0」。
#
# 只認代號、不認名字，是刻意的：模型沒有跨段記憶，允許它「聽得出名字就用名字」
# 的話，同一個人在聽得到稱謂的段落標「王委員」、聽不到的段落標「講者A」，逐字稿
# 就會出現同一人兩種標籤。轉錄階段統一輸出代號，真實姓名交由事後對應處理。
#
# 這也修掉一個更隱蔽的問題：舊樣式是「開頭 12 字內有冒號就算講者」，而中文逐字稿
# 裡「我想請問部長：…」「重點：…」俯拾皆是。它們會把 speaker_label_ratio 灌水到
# 遠高於重試門檻（模型整段沒標也判定成功），並把句子碎片存進跨段講者清單汙染提示。
SPEAKER_RE = re.compile(
    r"^\s*(?P<prefix>講者|說話者|發言人|speaker)\s*(?P<code>[A-Za-z]|\d{1,2})\s*[：:]",
    re.IGNORECASE,
)


def format_time(seconds: float) -> str:
    """秒數 → "1:02"（未滿一小時）或 "1:00:10"（一小時以上）。"""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_time_label(label: str) -> int:
    """"1:02" / "1:02:03" → 秒數。"""
    seconds = 0
    for part in label.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def last_timestamp_seconds(text: str) -> int | None:
    """文字裡最後一個時間戳是第幾秒；一個都沒有回 None。

    串流轉錄時用來估進度：模型吐到第幾秒，就是聽到第幾秒。比「已經收到幾個字」
    可靠得多——講話密度差很多，字數與時間不成比例。
    """
    last = None
    for line in text.splitlines():
        matched = TIME_PREFIX_RE.match(line)
        if matched:
            last = parse_time_label(matched.group(1))
    return last


def first_timestamp_seconds(text: str) -> int | None:
    """文字裡第一個時間戳是第幾秒；一個都沒有回 None。"""
    for line in text.splitlines():
        matched = TIME_PREFIX_RE.match(line)
        if matched:
            return parse_time_label(matched.group(1))
    return None


def strip_time_prefix(line: str) -> str:
    return REPEATED_TIME_RE.sub("", line)


def speaker_of(line: str) -> str | None:
    """取出一行的講者代號（沒有就回 None）。會自動略過行首時間戳。

    回傳值一律正規化成無空白、代號大寫的形式，因此「講者 a」與「講者A」會被
    當成同一個人，不會在跨段講者清單裡佔兩格。
    """
    m = SPEAKER_RE.match(strip_time_prefix(line))
    if not m:
        return None
    prefix = m.group("prefix")
    # 中文前綴沒有大小寫問題；英文的 speaker/SPEAKER 統一成 Speaker，免得同一個人
    # 因為模型每段大小寫不同而在跨段清單裡佔好幾格
    if prefix.isascii():
        prefix = prefix.capitalize()
    return f"{prefix}{m.group('code').upper()}"


def _has_speech(line: str) -> bool:
    """這一行扣掉時間戳與講者標籤後，還有沒有實際說話內容。

    分辨三種退化行與真正的內容：
    - 「[10:09] 講者A：」        → 空標籤，模型放棄轉錄
    - 「[13:10] 。」「[13:07] .」 → 只剩標點的殘骸
    - 「[8:35] 講者A：你會不會？」→ 有字，是真的內容
    判準是「有沒有任何文字或數字字元」：中文字、英數都算數，純標點與空白不算。
    """
    rest = strip_time_prefix(line)
    m = SPEAKER_RE.match(rest)
    if m:
        rest = rest[m.end():]
    return any(ch.isalnum() for ch in rest)


def drop_empty_lines(text: str) -> str:
    """丟掉沒有實際說話內容的行——只有時間戳、空的「講者A：」標籤，或只剩標點。

    模型偶爾會整段放棄轉錄內容，只吐時間戳與空標籤或一個句號（實測台語質詢
    有一整個 chunk 這樣）。這種行沒資訊，還會灌爆畫面。標註率的修正已讓這種
    chunk 觸發重試；這裡再把重試後仍殘留的空行從最終逐字稿移除。
    沒有時間戳也沒有標籤但有文字的行（純貼上的逐字稿）一律保留。
    """
    return "\n".join(ln for ln in text.split("\n") if _has_speech(ln))


# 句子講完的標點；結尾不是這些就當作話還沒說完
_SENTENCE_END = "。！？!?…」』"
# 隔太久多半是另一個人接話（只是模型沒標出來）或換了話題
MERGE_MAX_GAP_SECONDS = 8
# 模型整段沒標點時，不能一路併成看不完的長行
MERGE_MAX_CHARS = 200


def merge_fragments(text: str) -> str:
    """把被拆成好幾行的同一句話併回一行，時間戳保留第一行的。

    只併「同一位講者（都沒標也算）、前一行沒講完、時間接得上」的行；
    沒有時間戳的行（貼上的逐字稿、續行）原樣保留，也不跨過它們合併。
    """
    out: list[str] = []
    current = None  # [時間戳前綴, 講者, 秒數, 內容]
    for line in text.split("\n"):
        m_time = TIME_PREFIX_RE.match(line)
        if not m_time:
            if current:
                out.append(current[0] + current[3])
                current = None
            out.append(line)
            continue
        rest = line[m_time.end():]
        m_speaker = SPEAKER_RE.match(rest)
        speaker = speaker_of(line)
        head = line[: m_time.end()] + (rest[: m_speaker.end()] if m_speaker else "")
        body = rest[m_speaker.end():].strip() if m_speaker else rest.strip()
        seconds = parse_time_label(m_time.group(1))
        if (
            current
            and current[1] == speaker
            and current[3]
            and not current[3].endswith(tuple(_SENTENCE_END))
            and seconds - current[2] <= MERGE_MAX_GAP_SECONDS
            and len(current[3]) + len(body) <= MERGE_MAX_CHARS
        ):
            gap = " " if current[3][-1].isascii() and body[:1].isascii() and body[:1].isalnum() else ""
            current[3] += gap + body
            current[2] = seconds
            continue
        if current:
            out.append(current[0] + current[3])
        current = [head, speaker, seconds, body]
    if current:
        out.append(current[0] + current[3])
    return "\n".join(out)


def replace_speaker(line: str, name: str) -> str:
    """把一行的講者代號換成真實姓名（沒有標籤就原樣回傳）。

    只動行首那個標籤：內文裡提到的代號（有人說「剛剛講者A講的」）必須保留，
    否則整份取代會把說話內容一起改掉。
    """
    m_time = TIME_PREFIX_RE.match(line)
    prefix, rest = (line[: m_time.end()], line[m_time.end():]) if m_time else ("", line)
    m = SPEAKER_RE.match(rest)
    if not m:
        return line
    return f"{prefix}{name}：{rest[m.end():].lstrip()}"


def speaker_label_ratio(text: str) -> float:
    """有講者標籤「且有內容」的行數佔比（0~1）。空字串回傳 1.0（沒東西可標）。

    用來偵測模型這一輪放棄轉錄——有兩種放棄法都要抓到：
    1. 放棄標講者：行有內容卻沒有「講者A：」前綴。
    2. 放棄轉內容：只吐時間戳與空的「講者A：」，後面沒有話（實測台語質詢
       有整個 chunk 這樣）。這種行「有標籤」，若只看標籤就會被誤算成標好了，
       標註率虛高、重試永不觸發——所以要求標籤與內容兼具才算數。
    """
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return 1.0
    return sum(1 for ln in lines if speaker_of(ln) and _has_speech(ln)) / len(lines)


def timed_speech_ratio(text: str) -> float:
    """有時間戳「且有內容」的行數佔比（0~1）。空字串回傳 1.0。

    有 pyannote 時的重試依據：講者會依時間戳整份重標，Gemini 標不標講者都無所謂，
    要防的只剩模型整段放棄——沒時間戳（重標對不上）或只剩空標籤、標點。
    """
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return 1.0
    return sum(1 for ln in lines if TIME_PREFIX_RE.match(ln) and _has_speech(ln)) / len(lines)


def collect_speakers(text: str, known: list[str]) -> None:
    """把 text 裡新出現的講者依出場序追加進 known（就地修改）。"""
    for line in text.split("\n"):
        name = speaker_of(line)
        if name and name not in known:
            known.append(name)


def pick_evidence_chunks(
    parts: list[str | None], max_chunks: int = 4
) -> list[int]:
    """挑出要當「聲紋比對證據」的段落 index。

    即時聆聽的 parts[i] 與 chunk_{i:03d} 音檔一一對應，所以只要選出段落編號，
    就同時拿到了「音訊」與「那段音訊裡誰是哪個代號」——不必依時間戳切片。

    每個代號挑它講最多行的那一段（話越多，模型越聽得出嗓音特徵），已被選中的
    段落涵蓋到的代號就不再多挑一段。超過 max_chunks 時依代號出場序取，先出現
    的通常是主席與主要發言者；上限存在是為了讓送進模型的音訊量有界，與會議
    長度脫鉤。

    None（還在辨識中）與沒有講者標籤的段落一律跳過——給不出對應關係的音訊
    當證據只會干擾判斷。
    """
    counts: dict[str, dict[int, int]] = {}
    order: list[str] = []
    for index, text in enumerate(parts):
        for line in (text or "").split("\n"):
            label = speaker_of(line)
            if not label:
                continue
            if label not in counts:
                counts[label] = {}
                order.append(label)
            counts[label][index] = counts[label].get(index, 0) + 1

    chosen: list[int] = []
    for label in order:
        if len(chosen) >= max_chunks:
            break
        if any(index in counts[label] for index in chosen):
            continue  # 已選的段落裡就有這個代號在講話，夠了
        # 同樣行數時取較早的段落：開場通常收音較穩、也還沒被打斷
        best = max(counts[label].items(), key=lambda kv: (kv[1], -kv[0]))[0]
        chosen.append(best)
    return sorted(chosen)


def speaker_hint(speakers: list[str]) -> str | None:
    """給下一段轉錄的提示：沿用已出現過的講者標籤，別重新編號。"""
    if not speakers:
        return None
    names = "、".join(speakers)
    return (
        f"- 先前已出現的講者：{names}。請依嗓音沿用同一個代號，只有確定是新的聲音"
        "才用下一個代號（例如已用到講者B，新的人就用講者C）。\n"
    )


def transcript_tail(text: str, max_lines: int = 6, start: float | None = None) -> str:
    """取逐字稿結尾的幾行，當作下一段的對照樣本。

    start：下一段音檔在整場的起點。有給就只留那之後的行，時間換成從下一段
    0:00 起算——模型被要求照本段時間寫，給它整場時間它會接著寫下去。
    """
    if start is not None:
        text = own_lines(text, start, None)
        # 沒有任何時間戳就定不出它在本段的哪裡，寧可不給
        if not any(TIME_PREFIX_RE.match(ln) for ln in text.split("\n")):
            return ""
        text = shift_timestamps(text, -start)
    lines = [ln for ln in text.split("\n") if ln.strip()]
    return "\n".join(lines[-max_lines:])


def speaker_sample_span(
    text: str,
    code: str,
    max_seconds: float = 8.0,
    min_seconds: float = 2.0,
) -> tuple[float, float] | None:
    """在（本地時間戳的）逐字稿裡，替講者 code 挑一段有代表性的發言時間區間。

    回傳 (start, end) 秒，或 None（該代號沒有帶時間戳、有內容的發言，無從在
    音檔裡定位）。挑內容最長的一次發言——字多＝嗓音樣本較充足、跨段比對較準。
    end 取「下一個時間戳」與 start+max_seconds 的較小者（樣本不跨到別人講話），
    但不短於 min_seconds。續行（沒有自己時間戳）的內容併入前一個 turn 計長。
    """
    target = speaker_of(f"{code}：")
    if not target:
        return None
    turns: list[list] = []  # [start_sec, speaker, content_len]
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m:
            rest = strip_time_prefix(line)
            mm = SPEAKER_RE.match(rest)
            content = rest[mm.end():] if mm else rest
            turns.append(
                [parse_time_label(m.group(1)), speaker_of(line),
                 sum(ch.isalnum() for ch in content)]
            )
        elif turns:
            turns[-1][2] += sum(ch.isalnum() for ch in line)
    best = -1
    for i, (_, spk, clen) in enumerate(turns):
        if spk == target and clen > 0 and (best < 0 or clen > turns[best][2]):
            best = i
    if best < 0:
        return None
    start = float(turns[best][0])
    nxt = turns[best + 1][0] if best + 1 < len(turns) else None
    end = start + max_seconds if nxt is None else min(float(nxt), start + max_seconds)
    return (start, max(end, start + min_seconds))


def drop_lines_before(text: str, seconds: float) -> str:
    """丟掉時間戳早於 seconds 的行（時間戳須已平移成整場時間）。

    分段時每段會往前多抓一小段音訊當重疊，好讓模型聽得到前一段的聲音來對應
    講者。那段重疊會被轉錄兩次，這裡依絕對時間濾掉——比模糊比對文字可靠，
    因為兩次轉錄的用字不會完全一樣，但時間軸是同一條。
    沒有時間戳的行一律保留（無從判斷，寧可留著）。
    """
    kept = []
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m and parse_time_label(m.group(1)) < seconds:
            continue
        kept.append(line)
    return "\n".join(kept)


def replace_term_in_range(
    text: str,
    old: str,
    new: str,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> tuple[str, int]:
    """把 old 換成 new，但只在時間戳落在 [start, end]（含端點）的行內替換。

    用於「只改某個時間段的詞」，避免把其他時段裡本來就正確的同字也換掉。
    兩個界線可各自省略（None＝該側不設限）；都省略時＝整份替換。逐字稿慣例是
    只在換人講時標時間戳，續行沒有自己的時間戳——續行沿用上一個看到的時間；
    第一個時間戳之前的行視為 0 秒（會議開頭）。回傳（替換後全文, 實際替換次數）。
    """
    if not old:
        return text, 0
    lo = float("-inf") if start_seconds is None else start_seconds
    hi = float("inf") if end_seconds is None else end_seconds
    current = 0  # 第一個時間戳之前當作會議開頭 0 秒
    out, count = [], 0
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m:
            current = parse_time_label(m.group(1))
        if lo <= current <= hi and old in line:
            count += line.count(old)
            line = line.replace(old, new)
        out.append(line)
    return "\n".join(out), count


def chunk_hint(speakers: list[str], previous_tail: str = "") -> str:
    """長音檔分段轉錄時，每一段都要帶的提示。

    「即使只有一位講者也要標註」在主 prompt 已經要求過，這裡再講一次是因為
    分段模式下的代價特別高：開場那段常是主席單人宣讀，模型一旦省略標註，
    第一段就沒有任何標籤，後續段也拿不到可沿用的講者清單，跨段一致性整條失效。

    previous_tail：前一段結尾的逐字稿（本段開頭的重疊音訊就是這些內容）。
    只給講者名單沒有用——模型沒聽過前一段，無從知道「講者C」是哪個嗓音，
    只能從自己這段重新編號，同一個人就會換標籤。附上重疊處的對照樣本，
    模型才有辦法把聲音對回既有標籤。
    """
    text = (
        "- 這是一段長錄音切出來的片段，前後還有其他片段。即使本片段從頭到尾只有"
        "一位講者，也務必在每一句開頭標註講者，不可省略。\n"
    )
    text += speaker_hint(speakers) or ""
    if previous_tail:
        sample = "\n".join("  " + ln for ln in previous_tail.split("\n"))
        text += (
            "- 本段開頭與前一段重疊。重疊部分在前一段被轉錄成下面這樣（時間已改成"
            "從本段 0:00 起算），請比對聲音把同一個人對應回同一個代號、不要重新編號，"
            f"重疊部分也要照樣轉錄：\n{sample}\n"
        )
    return text


def normalize_timestamps(text: str) -> str:
    """把行首時間標記統一成 [分:秒] 格式，不改動時間值。

    整份轉錄（不分段）不會經過 shift_timestamps，模型吐出的「[00]」就會原封
    不動送到前端，而前端只認得含冒號的格式 → 那行看起來就沒有時間。
    """
    lines = []
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m:
            line = f"[{format_time(parse_time_label(m.group(1)))}] {strip_time_prefix(line[m.end():])}"
        lines.append(line)
    return "\n".join(lines)


def shift_timestamps(text: str, offset_seconds: float | None) -> str:
    """把段內的相對時間戳平移成整場時間。

    offset_seconds 是本段在整場錄音中的開始秒數。傳 None 代表呼叫端不知道
    偏移量（例如舊版前端沒帶），這時寧可把相對時間剝掉，也不要顯示錯的時間。
    模型完全沒標時間時，在段首補一個 offset 標記，至少維持段落級的時間軸。
    """
    lines = []
    any_marker = False
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if not m:
            lines.append(line)
            continue
        any_marker = True
        rest = strip_time_prefix(line[m.end():])
        if offset_seconds is None:
            lines.append(rest)
        else:
            t = format_time(parse_time_label(m.group(1)) + offset_seconds)
            lines.append(f"[{t}] {rest}")
    if not any_marker and offset_seconds is not None and lines:
        lines[0] = f"[{format_time(offset_seconds)}] {lines[0]}"
    return "\n".join(lines)


# ---- 分段的歸屬規則與接縫 ----
# 每段錄音都比它「負責」的範圍前後多錄一些：前導讓模型聽得到前一位講者，尾巴
# 讓切點前開始的句子講得完。相鄰兩段的負責範圍首尾相接，一行歸給「行首時間落在
# 負責範圍內」的那一段。設計見 docs/plans/2026-12-10-pause-aware-segmentation.md

# 兩次轉錄對同一句標的時間可能差這麼多秒（Gemini 時間戳只到秒）
SEAM_TOLERANCE_SECONDS = 1.0


def own_lines(text: str, own_start: float | None, own_end: float | None) -> str:
    """只留行首時間落在 [own_start, own_end) 的行；None 代表那一側不設限。

    沒有時間戳的續行跟著它上面那一行走；整段開頭就沒有時間戳的行一律保留
    （無從判斷，寧可留著）。
    """
    kept, keep = [], True
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m:
            t = parse_time_label(m.group(1))
            keep = (own_start is None or t >= own_start) and (own_end is None or t < own_end)
        if keep:
            kept.append(line)
    return "\n".join(kept).strip()


def _last_timed_line(text: str) -> tuple[int, int] | None:
    """(該行在 split 後的位置, 行首秒數)；沒有任何時間戳回 None。"""
    lines = text.split("\n")
    for index in range(len(lines) - 1, -1, -1):
        m = TIME_PREFIX_RE.match(lines[index])
        if m:
            return index, parse_time_label(m.group(1))
    return None


def _has_line_near(text: str, seconds: float) -> bool:
    """下一段有沒有一行與這個時間對得上——沒有就是模型漏轉，換過去整句就沒了。"""
    for line in text.split("\n"):
        m = TIME_PREFIX_RE.match(line)
        if m and abs(parse_time_label(m.group(1)) - seconds) <= SEAM_TOLERANCE_SECONDS:
            return True
    return False


def assemble(pieces: list[dict]) -> str:
    """把依錄音順序排好的各段組成整場逐字稿。

    piece：{"text": 已平移成整場時間、還沒去重的轉錄（None＝辨識中）,
            "audio_start": 這段錄音在整場的起點, "own_start", "own_end": 負責範圍,
            "forced": own_end 這個切點是不是找不到停頓、硬切的}

    強制切段可能切在一句話中間：前一段只聽到切點加尾巴，句子被截斷；下一段早在
    切點前就開錄了，通常聽到整句。所以前一段的最後一行若在下一段開錄之後才開始，
    改用下一段的版本（下一段要真的有一行對得上這個時間，模型漏轉的話維持前一段
    的）。在停頓處切的不做這件事——不會有句子跨過停頓。
    """
    owned: list[str] = []
    lowered: dict[int, float] = {}  # 下一段的 own_start 因接縫往前挪到哪裡
    for index, piece in enumerate(pieces):
        text = piece.get("text") or ""
        if not text.strip():
            owned.append("")
            continue
        start = lowered.get(index, piece.get("own_start"))
        kept = own_lines(text, start, piece.get("own_end"))
        nxt = pieces[index + 1] if index + 1 < len(pieces) else None
        if piece.get("forced") and nxt and (nxt.get("text") or "").strip():
            last = _last_timed_line(kept)
            audio_start = nxt.get("audio_start")
            if last and audio_start is not None and (
                last[1] >= audio_start + SEAM_TOLERANCE_SECONDS
            ) and _has_line_near(nxt["text"], last[1]):
                kept = "\n".join(kept.split("\n")[: last[0]]).strip()
                lowered[index + 1] = last[1] - SEAM_TOLERANCE_SECONDS
        owned.append(kept)
    return "\n".join(t for t in owned if t)
