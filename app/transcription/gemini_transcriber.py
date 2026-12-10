"""用 Gemini 直接聽音訊產生逐字稿（唯一的轉錄後端）。

流程：把任何輸入（影片、m4a、webm 錄音段）先正規化成 Gemini 支援的音訊格式
（必要時用 ffmpeg 轉 wav），上傳 Files API，再請模型逐字轉錄。
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from app.gemini_keys import KeyPool, call_with_model_fallback
from app.glossary import terms_hint_line
from app.stores.base import DEFAULT_USER
from app.transcription import media
from app.transcription.segments import (
    chunk_hint,
    collect_speakers,
    assemble,
    drop_empty_lines,
    first_timestamp_seconds,
    format_time,
    last_timestamp_seconds,
    merge_fragments,
    normalize_timestamps,
    own_lines,
    shift_timestamps,
    speaker_label_ratio,
    speaker_sample_span,
    timed_speech_ratio,
    transcript_tail,
)
from app.transcription.voice_match import wait_until_active

logger = logging.getLogger(__name__)

# Gemini 原生支援的音訊副檔名，這些不需要再轉檔
_SAFE_AUDIO_EXTS = media.GEMINI_AUDIO_EXTS

# 超過這個長度就分段轉錄。實測 gemini-flash-lite 餵整份 17 分鐘的質詢錄音時，
# 講者標註會整份消失、時間戳也會漂到比實際長度多 3 分鐘；同一支影片只取前 3
# 分鐘則講者分得又快又準。模型在長音訊上顯然會放棄逐句標註，只能靠分段迴避。
DEFAULT_CHUNK_THRESHOLD_SECONDS = 360  # 6 分鐘
# 上傳分段時每段在切點後多錄的秒數：切點前開始的句子要講得完。附近有停頓的
# 切點用不到，硬切（附近 20 秒都沒停頓）時最長的一句也大多在這之內
UPLOAD_TAIL_SECONDS = 10

# 一段裡有講者標籤的行數低於這個比例，就當作「模型這輪放棄標講者」而重試。
# 實測同一段快速交鋒的質詢音訊、同一個模型（當時還設著 temperature=0，Gemini 3.6 起
# 這個參數已被忽略、之後移除），標註率可能是 26%
# 也可能是 95%——是執行間的變異，不是音訊太難，所以重跑一次通常就正常了。
#
# 訂在 0.8 而非 0.5：prompt 要求每一行都標講者，一半沒標就是模型沒照做。
# 舊值 0.5 是配合當時會灌水的標註率計算訂的——句中冒號（「重點：…」）被誤判
# 成講者，真實標註率再低都能衝過 0.5，重試等於從來沒有真正生效過。
MIN_SPEAKER_LABEL_RATIO = 0.8
# relabeled_later=True（有 pyannote 重標講者）時改看「有時間戳且有內容」的比例，
# 門檻沿用同一個值：prompt 要求每一行都帶時間戳，兩成以上沒有就是模型沒照做
# 分段接縫前後兩行隔超過這麼久就記警告（見 _check_seam）
SEAM_GAP_WARN_SECONDS = 30
# 聲紋樣本短於這個秒數就不值得剪：太短的音訊比對不出嗓音，還要多付一次上傳
_MIN_VOICE_SAMPLE_SECONDS = 1.0

# 轉錄 prompt：務必強力要求分辨講者。實測 gemini-flash-lite 在「弱提示」下
# 幾乎不標講者（多人對話被併成一段，使用者只看到講者A/B 甚至沒標），把要求
# 講清楚後，連 lite 模型也能穩定標出講者A/B/C。
#
# 標籤一律用代號，不准用名字：模型沒有跨段記憶，「聽得出名字就用名字」這種
# 條件式指示會讓同一個人在聽得到稱謂的段落標「王委員」、聽不到的段落標
# 「講者A」，整份逐字稿混雜兩種標籤。姓名改由事後對應階段統一填回。
#
# 也不留「可以不標註」的例外：那個例外與分段模式的 chunk_hint 直接矛盾，
# 而不分段的路徑沒有 chunk_hint 抵銷，模型就整份放棄標註。
#
# 口音與選字：實際錯字多半是音聽對了、字選錯——同一個音檔轉兩次，錯的字還不一樣。
# 例子都取自真實出錯的詞；規則 10 擋住「順手潤飾」，那會讓逐字稿不再是原話。
#
# 這些固定規則走 system_instruction；每次不同的詞彙、講者清單、前一段結尾由
# build_prompt 組成「本段資訊」放在音檔之前（設計見 docs/plans/2026-12-10-
# pause-aware-segmentation.md 附錄 B）。
_TRANSCRIBE_PROMPT = """\
# 角色
你是會議錄音的逐字轉錄員。你的輸出會直接交給程式解析，格式必須完全符合規定。

# 輸出格式
每一行是一句話，格式固定為：
[分:秒] 講者X：這句話的內容

- 時間：這句話在「這段音檔」裡開始的時間，從 0:00 起算；超過一小時寫成 [時:分:秒]。
- 講者：一律用代號「講者A」「講者B」「講者C」…，依出場順序編號。
- 只輸出逐字稿本身：不要標題、說明、摘要、markdown 或程式碼圍欄。

範例：
[0:03] 講者A：那我們開始吧，先看上週的進度。
[0:09] 講者B：報告寫完了，下禮拜三前會交出去。
[0:15] 講者A：好，那就這樣。

# 規則一：分辨講者
1. 不同人輪流發言就分開標註；即使聲音、口音或語速相近，也不要把兩個人的話併在同一行。
2. 同一個聲音在整段都用同一個代號。
3. 即使從對話中聽得出某人的姓名或職稱，標籤也一律用代號，不要用名字（姓名會在後續步驟另行對應）。
4. 每一行開頭都必須有講者代號；整段只有一位講者也不可省略。

# 規則二：斷行
5. 一行是一句完整的話：同一個人連續說的一句話寫在同一行，不要在句子中間換行或拆成好幾行。
6. 同一個人連續說好幾句時，每句各自一行、各自標時間，不要整段併成一行；換人說話也一定換新的一行。

# 規則三：用字
7. 轉錄成繁體中文。中英夾雜的地方保留英文原文（英文單字、技術名詞不翻譯）；但只有講者確實說英文時才寫英文，聽不清楚的中文不要用英文字或拼音代替。
8. 講者多半是台灣口音：捲舌音（ㄓㄔㄕ）常念成不捲舌（ㄗㄘㄙ），ㄥ和ㄣ常不分。請寫出他實際要說的詞，不要照口音寫字。
   例：聽起來像「搜緊」「再權」「身分引本」，要寫成「收緊」「債權」「身分影本」。
9. 同音字依前後文選這個情境說得通的詞，不要挑字面上最常見的字。
   例：客服開的是「工單」不是「公單」；月底是「下旬」不是「下巡」；失職是「瀆職」不是「獨職」。
10. 只改用字，不要改寫說法：口語、贅詞、說錯重講的地方都照原樣保留。

# 規則四：沒有人說話的地方
11. 靜音、音樂、環境雜音不要輸出任何內容，也不要在沒有人說話時重複輸出同一句話。
"""
# 放在音檔之後的任務句。Google 建議只有單一媒體時把文字指示放在媒體之後
TASK_LINE = "請依照系統指示，轉錄上面這段音檔。"


class GeminiTranscribeError(Exception):
    pass


def _diarization_failed(future: Future | None) -> bool:
    """分群已經確定幫不上忙：出錯，或跑完了卻沒有任何語音段（兩者 apply 都原樣
    沿用 Gemini 的標籤）。還沒跑完不算——那時照原本的假設不付重跑的錢。"""
    if future is None or not future.done():
        return False
    if future.exception() is not None:
        return True
    segments, _duration = future.result()
    return not segments


def voice_relay_parts(voice_refs: list[dict] | None) -> list[str | Path]:
    """把「聲音簿」組成 Gemini contents 的一段前導內容：先前分段已經確認過的
    講者聲音範例＋比對指示。voice_refs 是 [{"label": 代號, "path": 音檔}, ...]。

    沒有樣本（第一段，或功能停用）就回空 list，不佔用這次呼叫——這是
    approach A 的核心：模型每段轉錄都是全新呼叫、沒有跨段記憶，光靠文字
    提示「請沿用同一個代號指稱同一個人」，模型從沒真的聽過那個人的聲音，
    等於要它憑空判斷。這裡把之前段落已經確認的嗓音實際餵給它，讓「沿用
    代號」從文字指示變成真的聽得到、比對得了的依據。

    指示放在所有樣本之後：模型先聽完全部參考音再看到要求，比先看到要求
    再逐一聽樣本更容易對應起來。
    """
    if not voice_refs:
        return []
    parts: list[str | Path] = [
        "以下是先前段落已經確認的講者聲音範例，請記住每個代號對應的嗓音："
    ]
    for ref in voice_refs:
        parts.append(f"【{ref['label']}】的聲音範例：")
        parts.append(Path(ref["path"]))
    parts.append(
        "接下來要轉錄的錄音如果出現上述任一範例的嗓音，請沿用對應的代號；"
        "只有確定是全新的聲音才使用新的代號，不要僅因音色相近就混用，"
        "也不要因為之前用過某個代號就略過中間沒出現過的代號。"
    )
    return parts


class GeminiTranscriber:
    def __init__(
        self,
        api_key: str | None = None,
        model: str = "gemini-flash-latest",
        upload=None,
        generate=None,
        api_keys=None,
        on_call=None,
        glossary=None,
        chunk_seconds: int = 0,
        label_retries: int = 2,
        overlap_seconds: int = 20,
        max_retry_calls: int = 10,
        voice_relay_max_speakers: int = 0,
        relabeled_later: bool = False,
    ):
        # 多把 key 輪替（429 換下一把）；單把 api_key 為向後相容寫法
        self._pool = KeyPool(api_keys if api_keys else [api_key])
        # 每打一次 API 就回報一次，用量統計才會算到重試與換金鑰
        self._on_call = on_call
        self._used = threading.local()  # 見 _note_model
        self.api_key = self._pool.first
        self.model = model
        self._upload = upload
        self._generate = generate
        # callable() -> list[dict]：自訂詞彙表，每次轉錄時讀最新內容
        self._glossary = glossary
        # 每段幾秒；<=0 代表不分段（維持整份送出的舊行為）
        self.chunk_seconds = chunk_seconds
        # 一段的講者標註率過低時，最多再重跑幾次（0＝不重試）
        self.label_retries = label_retries
        # 單一檔案總共最多幾次重試。只設每段上限的話，總量會隨影片長度線性
        # 膨脹（60 分鐘＝15 段 × 2 次＝30 次額外請求，佔每日額度 6%）；
        # 設每檔上限才能讓重試成本與影片長度脫鉤，維持在額度的 2% 以內
        self.max_retry_calls = max_retry_calls
        # 每段往前多抓幾秒當重疊。模型沒聽過前一段，光給講者名單它無從對應
        # 嗓音，只能從自己這段重新編號——同一個人跨段就會換標籤。重疊讓它
        # 聽得到前一段結尾，配合提示裡的對照樣本才能接得起來
        self.overlap_seconds = overlap_seconds
        # 分段轉錄時邊轉邊建「聲音簿」{代號: 樣本音檔}，接力餵給後續分段當
        # 參考音訊（approach A：見 voice_relay_parts）。0＝停用，不剪任何樣本、
        # 不產生額外的 ffmpeg／上傳成本——這是會加成本的功能，class 層級預設關，
        # 「預設開」由 Settings 層的預設值負責
        #
        # relabeled_later：講者之後會被 pyannote 依時間戳整份重標。Gemini 標的代號
        # 最後都會被蓋掉，所以兩件只為講者標籤服務的事都不做：
        # - 聲紋接力：剪樣本、每段重傳樣本的幾百次上傳往返都白付
        # - 為講者標籤重跑整段：實測 10.5 分鐘檔 9 次呼叫裡有 6 次是這種重跑；
        #   重試只留給「整段放棄轉錄」——沒時間戳或沒內容
        self.voice_relay_max_speakers = 0 if relabeled_later else voice_relay_max_speakers
        self.speaker_labels_needed = not relabeled_later

    def build_prompt(self, hint: str | None = None, user: str = DEFAULT_USER) -> str:
        """「本段資訊」：放在音檔之前、每次不同的背景資料；什麼都沒有就回空字串。

        固定的轉錄規則不在這裡，走 system_instruction（_TRANSCRIBE_PROMPT）。
        """
        # 詞彙表含人名，措辭要明講它只管內文用字，否則模型會拿它當講者標籤用；
        # 那句話與「本次專用詞彙」共用，集中在 terms_hint_line
        items = terms_hint_line(self._glossary(user) if self._glossary else [])
        if hint:  # 跨段講者一致性提示＋本次專用詞彙（分段、即時聆聽時帶入）
            items += hint
        return "# 本段資訊" + "\n" + items if items.strip() else ""

    # ---- 對外介面 ----

    def transcribe(self, path, on_progress=None, hint: str | None = None,
                   user: str = DEFAULT_USER, diarization: Future | None = None) -> str:
        """diarization：背景跑的 pyannote 分群。它已經失敗的話，之後就沒有重標
        可以依賴，後面幾段要恢復「講者標籤太差就重跑」。"""
        self._used.models = []
        audio_path = self._ensure_audio(Path(path))
        duration = media.audio_duration(audio_path) if media.ffmpeg_available() else None

        chunks, segments = self._plan_chunks(audio_path, duration)
        if chunks:
            text = self._transcribe_chunked(
                chunks, on_progress, hint, user, diarization, segments
            )
        else:
            text = self._transcribe_whole(audio_path, on_progress, hint, duration, user)
        # 提示裡要求過一行一句，模型還是常拆；縫合後再併一次，接縫兩邊的半句也接得回來
        return merge_fragments(text)

    # ---- 內部 ----

    def _transcribe_whole(
        self,
        audio_path: Path,
        on_progress,
        hint: str | None,
        duration: float | None = None,
        user: str = DEFAULT_USER,
    ) -> str:
        """整份單次轉錄（不分段）。

        串流收字：整份轉錄是一次長呼叫，不串流的話進度條會卡在 10% 好幾分鐘
        再瞬間跳完成，使用者無從判斷是還在跑還是已經掛了。進度依「最後一個
        時間戳 ÷ 音檔長度」估算，是真實進度而不是動畫。
        """
        if on_progress:
            on_progress(0.1, "")

        report = None
        sent = 0  # 已送出幾個字元：on_progress 收的是增量，不是全文
        highest = 0.1
        if on_progress and duration:

            def report(partial: str) -> None:
                nonlocal sent, highest
                delta, sent = partial[sent:], len(partial)
                seconds = last_timestamp_seconds(partial)
                if seconds is not None:
                    # 留 0.99 給收尾：吐完最後一句不等於整份處理完
                    highest = max(highest, min(0.99, seconds / duration))
                on_progress(highest, delta)

        text = drop_empty_lines(
            normalize_timestamps(
                self._transcribe_one(
                    audio_path, hint, on_partial=report, user=user
                )
            )
        )
        if on_progress:
            # 串流過的話預覽已逐段送出，這裡只推進度；沒串流才補上全文
            on_progress(1.0, "" if sent else text)
        return text

    def _plan_chunks(
        self, audio_path: Path, duration: float | None = None
    ) -> tuple[list[Path], list[dict]]:
        """長音檔就切段，回傳 (片段清單, 各段負責範圍)；不需要或做不到分段時回傳空的。

        切點吸附到附近的停頓（media.plan_cuts），每段再多錄 UPLOAD_TAIL_SECONDS
        的尾巴，切點前開始的句子才講得完；每一行歸誰由 segments.assemble 決定。
        """
        if self.chunk_seconds <= 0 or not media.ffmpeg_available():
            return [], []
        if duration is None:
            duration = media.audio_duration(audio_path)
        if duration is None or duration <= DEFAULT_CHUNK_THRESHOLD_SECONDS:
            return [], []
        try:
            silences = media.find_silences(audio_path)
        except media.MediaError as exc:
            logger.warning("偵測停頓失敗（%s），改在固定位置切段", exc)
            silences = []
        segments = media.plan_cuts(duration, self.chunk_seconds, silences)
        try:
            chunks = media.split_audio(
                audio_path, self.chunk_seconds, overlap_seconds=self.overlap_seconds,
                segments=segments, tail_seconds=UPLOAD_TAIL_SECONDS,
            )
        except media.MediaError as exc:
            # 切不動就照舊整份送出：品質可能較差，但不該讓整個轉錄失敗
            logger.warning("音檔分段失敗（%s），改為整份轉錄", exc)
            return [], []
        if len(chunks) > 1:
            # 切段到第一段吐出時間戳之前，進度條完全不動。這行是那段空白的第一個
            # 座標：知道切成幾段，才知道總共要等幾輪
            logger.info(
                "音檔 %.0f 秒切成 %d 段（每段 %d 秒）",
                duration, len(chunks), self.chunk_seconds,
            )
        return (chunks, segments) if len(chunks) > 1 else ([], [])

    def _transcribe_chunked(
        self, chunks, on_progress, hint: str | None, user: str = DEFAULT_USER,
        diarization: Future | None = None, segments: list[dict] | None = None,
    ) -> str:
        """逐段轉錄再縫合：時間戳平移回整場時間，講者標籤跨段沿用同一組。"""
        if not segments or len(segments) != len(chunks):
            segments = [
                {"own_start": i * self.chunk_seconds,
                 "own_end": (i + 1) * self.chunk_seconds, "forced": True}
                for i in range(len(chunks))
            ]
        parts: list[str] = []  # 各段自己負責的行（預覽、接縫檢查用）
        pieces: list[dict] = []  # 給 assemble 的原始轉錄與負責範圍
        speakers: list[str] = []
        retries_left = self.max_retry_calls  # 整個檔案共用的重試預算
        chunk_dir = chunks[0].parent
        previous_text = ""  # 前一段自己負責的行（整場時間），給下一段當對照樣本
        # 聲紋接力（approach A）的聲音簿：{代號: 樣本音檔}。voice_relay_max_speakers
        # <=0 時這裡永遠是空的，_grow_voice_book 會立刻跳過，不產生任何額外成本
        voice_book: dict[str, Path] = {}
        # 已回報過的最高進度：段內重試會讓時間戳從頭來過，不能讓進度倒退
        highest = 0.0
        # 單段失敗會被記下來然後跳過（見迴圈內的 except）。全部段落都沒轉出
        # 東西時要把它拋出去，不能回一份只有缺漏標記的逐字稿——那會被當成
        # 「轉錄成功但整場沒人說話」
        last_error: Exception | None = None
        transcribed = 0

        def inner_reporter(index: int):
            """回報「這一段轉到哪了」。段與段之間隔數十秒，只有段完成才更新
            的話，長檔看起來仍像卡住。段內只推進度數字——預覽文字由每段完成
            時送出，這裡再送一份會被 jobs.py 重複接起來。"""
            if not on_progress or self.chunk_seconds <= 0:
                return None

            def report(partial: str) -> None:
                nonlocal highest
                seconds = last_timestamp_seconds(partial)
                if seconds is None:
                    return
                inner = min(1.0, seconds / self.chunk_seconds)
                fraction = min(0.99, (index + inner) / len(chunks))
                if fraction > highest:
                    highest = fraction
                    on_progress(fraction, "")

            return report
        try:
            for index, chunk in enumerate(chunks):
                # own_start / own_end：本段「負責」的範圍（整場秒數）
                # audio_start：本段音訊實際的起點（第二段起會往前多抓重疊）
                own_start = segments[index]["own_start"]
                own_end = segments[index]["own_end"]
                audio_start = (
                    own_start if index == 0
                    else max(0, own_start - self.overlap_seconds)
                )
                piece = {
                    "text": "", "audio_start": audio_start,
                    "own_start": own_start if index else None,
                    "own_end": own_end if index < len(chunks) - 1 else None,
                    "forced": bool(segments[index].get("forced")),
                }
                pieces.append(piece)
                # 每一段都要帶分段提示（含「即使只有一位講者也要標註」），
                # 並附上已出現的講者清單與重疊處的對照樣本讓標籤接得起來。
                # 第一段若沒標講者，後面就沒有清單可沿用，整條一致性會失效
                # 對照樣本換成本段的相對時間：模型被要求從本段 0:00 起算，
                # 給它整場時間的 [4:03] 會讓它接著寫 [4:05]
                this_hint = chunk_hint(
                    speakers,
                    transcript_tail(previous_text, start=audio_start) if index else "",
                )
                if hint:  # 呼叫端另外給的提示（即時聆聽跨 session 用）附在後面
                    this_hint += hint
                # 聲音簿是本段開始前、上一段結束時的狀態——本段引入的新代號要等
                # 這段轉完才會被加進去，下一段才用得到，不能提前給自己用
                voice_refs = (
                    [{"label": c, "path": p} for c, p in voice_book.items()]
                    if voice_book else None
                )
                logger.info("開始轉錄第 %d/%d 段", index + 1, len(chunks))
                try:
                    text, retries_used = self._transcribe_labelled(
                        chunk,
                        this_hint,
                        retry_budget=retries_left,
                        on_partial=inner_reporter(index),
                        voice_refs=voice_refs,
                        user=user,
                        labels_needed=(
                            self.speaker_labels_needed or _diarization_failed(diarization)
                        ),
                    )
                except Exception as exc:
                    # 一段失敗不該讓整份作廢。金鑰輪替已經退避重試過（見
                    # gemini_keys），走到這裡代表這一段真的拿不到——但前面已經
                    # 轉好的段落還在，丟掉它們等於讓使用者白等十分鐘換一則錯誤。
                    # 缺漏標記讓使用者知道哪一段沒有內容，而不是拿到一份看起來
                    # 完整、中間卻憑空少了四分鐘的逐字稿
                    logger.exception("第 %d 段轉錄失敗，略過該段繼續", index + 1)
                    last_error = exc
                    # 重疊對照樣本是「你這段開頭就是這些內容」。這段整段沒轉出來，
                    # 下一段的開頭跟這份樣本差了一整段，照舊送出就是叫模型拿對不上
                    # 的文字去配聲音。講者清單不受影響，仍然沿用
                    previous_text = ""
                    marker = self._gap_marker(own_start, own_end)
                    parts.append(marker)
                    piece.update(text=marker, forced=False)
                    if on_progress:
                        on_progress(
                            (index + 1) / len(chunks),
                            marker if index == 0 else "\n" + marker,
                        )
                    continue
                retries_left -= retries_used
                if not text:
                    continue
                # 移除模型放棄轉錄留下的空標籤行（標註率修正已讓這種 chunk
                # 先重試過，這裡清掉重試後仍殘留的空行）
                text = drop_empty_lines(text)
                if not text.strip():
                    continue
                # 用本段（chunk 本地時間戳，尚未平移）的文字剪樣本——樣本要從
                # chunk 這個實體音檔剪，時間軸得跟這份逐字稿的時間戳對得上
                self._grow_voice_book(voice_book, text, chunk)
                piece["text"] = shift_timestamps(text, audio_start)
                # 前導是前一段的、尾巴是下一段的，只留本段負責的行；硬切點兩邊的
                # 句子由最後的 assemble 決定用哪一段的版本
                text = own_lines(piece["text"], piece["own_start"], piece["own_end"])
                if not text.strip():
                    continue
                self._check_seam(parts, text, index)
                collect_speakers(text, speakers)
                previous_text = text
                parts.append(text)
                transcribed += 1
                if on_progress:
                    # jobs.py 會把每次回報的文字接起來當即時預覽，
                    # 段與段之間要自己補換行才不會黏成一行
                    on_progress(
                        (index + 1) / len(chunks), text if index == 0 else "\n" + text
                    )
        finally:
            shutil.rmtree(chunk_dir, ignore_errors=True)
        if last_error is not None and not transcribed:
            raise last_error
        return assemble(pieces)

    @staticmethod
    def _check_seam(parts: list[str], text: str, index: int) -> None:
        """接縫兩邊空太久就記一筆。去重疊只看時間戳，任一段的時間戳漂掉，
        重疊區的內容就可能被濾掉；可能只是真的停頓，所以只記錄、不動逐字稿。"""
        if not parts:
            return
        before = last_timestamp_seconds(parts[-1])
        after = first_timestamp_seconds(text)
        if before is None or after is None or after - before <= SEAM_GAP_WARN_SECONDS:
            return
        logger.warning(
            "第 %d、%d 段之間的接縫空了 %d 秒（%s → %s），可能有內容在去重疊時被濾掉",
            index, index + 1, after - before, format_time(before), format_time(after),
        )

    def _gap_marker(self, start: float, end: float) -> str:
        """標出「這段沒有內容」。少了它，使用者拿到的是一份看起來完整、中間
        卻憑空少了幾分鐘的逐字稿，而且完全無從察覺。"""
        span = f"{format_time(start)}~{format_time(end)}"
        return f"[{format_time(start)}] ——（{span} 這段轉錄失敗，未取得內容）——"

    def _grow_voice_book(
        self, voice_book: dict[str, Path], text: str, chunk: Path
    ) -> None:
        """替本段新出現、聲音簿裡還沒有樣本的講者代號剪一小截嗓音，加進聲音簿
        供後續分段當參考音訊（approach A，見 voice_relay_parts）。

        text 必須是本段（chunk 本地時間戳）尚未平移的逐字稿——樣本要從 chunk
        這個實體音檔剪，時間軸才對得上整場時間平移過的版本。

        voice_relay_max_speakers<=0（功能停用）或聲音簿已滿就直接跳過，不呼叫
        ffmpeg：停用時這個功能不該產生任何額外成本，額滿後也不該無限增長。
        剪樣本失敗（ffmpeg 出錯、時間戳異常）只跳過那個代號，不能讓整份轉錄
        因為聲紋這個加分項而失敗——沒有樣本就退回純文字提示接力（既有行為）。
        """
        if len(voice_book) >= self.voice_relay_max_speakers:
            return
        codes: list[str] = []
        collect_speakers(text, codes)
        # 模型的時間戳會漂（本 repo 實測長音訊會漂到超過實際長度）。漂到音檔
        # 之外還去剪，ffmpeg 會 seek 過頭吐出一段空音訊卻不算失敗——那種「樣本」
        # 上傳上去只會誤導模型，不如不要。取一次長度當上界即可
        limit = media.audio_duration(chunk)
        for code in codes:
            if len(voice_book) >= self.voice_relay_max_speakers:
                break
            if code in voice_book:
                continue
            span = speaker_sample_span(text, code)
            if span is None:
                continue
            start, end = span
            if limit is not None:
                if start >= limit - _MIN_VOICE_SAMPLE_SECONDS:
                    continue  # 起點已經在音檔尾巴之外（或只剩不到一秒）
                end = min(end, limit)
            # 檔名用聲音簿序號，不用時間區間：同一個時間戳出現多位講者時，
            # 算出來的區間可能完全相同，用區間當檔名會讓後剪的蓋掉前一個，
            # 兩個代號指向同一段音訊——那比沒有樣本更會誤導模型
            dest = chunk.parent / f"{chunk.stem}_voice{len(voice_book):02d}.wav"
            try:
                voice_book[code] = media.cut_clip(chunk, start, end, dest)
            except media.MediaError as exc:
                logger.warning(
                    "%s 的聲音樣本剪取失敗（%s），改靠文字提示沿用代號", code, exc
                )

    def _transcribe_labelled(
        self,
        chunk: Path,
        hint: str | None,
        retry_budget: int | None = None,
        on_partial=None,
        voice_refs: list[dict] | None = None,
        user: str = DEFAULT_USER,
        labels_needed: bool | None = None,
    ) -> tuple[str, int]:
        """轉錄一段，講者標註率太低就重跑，取標得最好的那次。

        labels_needed：這一段要不要顧講者標籤（None＝看 speaker_labels_needed）。

        retry_budget 是整個檔案剩餘的重試次數（None＝不限）；本段最多只能用掉
        這麼多次，長影片才不會因為段數多而讓重試成本線性膨脹。

        voice_refs：聲紋接力的聲音簿（見 voice_relay_parts），每次重試都帶
        上——重試換的是「這次夠不夠標好」，樣本音訊該不該給是另一件事。

        回傳 (逐字稿, 用掉幾次重試)——呼叫端據此控管整個檔案的重試用量。

        模型偶爾會整段放棄標講者（同一輸入重跑一次就正常），沒有重試的話
        那一段在畫面上就整片沒有講者，前端的續行沿用也會把話歸錯人。
        """
        if labels_needed is None:
            labels_needed = self.speaker_labels_needed
        allowed_retries = self.label_retries
        if retry_budget is not None:
            allowed_retries = min(allowed_retries, max(0, retry_budget))
        best, best_ratio = "", -1.0
        retries_used = 0
        for attempt in range(allowed_retries + 1):
            text = self._transcribe_one(
                chunk, hint, on_partial=on_partial, voice_refs=voice_refs, user=user
            )
            if attempt:
                retries_used += 1
            ratio = self._quality(text, labels_needed)
            if ratio > best_ratio:
                best, best_ratio = text, ratio
            if ratio >= MIN_SPEAKER_LABEL_RATIO:
                return best, retries_used
            if attempt < allowed_retries:
                logger.info(
                    "%s %s只有 %.0f%%，重跑一次", chunk.name,
                    "講者標註率" if labels_needed else "有時間戳的內容",
                    ratio * 100,
                )

        return best, retries_used

    @staticmethod
    def _quality(text: str, labels_needed: bool) -> float:
        """這一輪轉錄合不合格（0~1）：要不要重跑、多次結果取哪一份都看它。"""
        if labels_needed:
            return speaker_label_ratio(text)
        return timed_speech_ratio(text)

    def _transcribe_one(
        self,
        audio_path: Path,
        hint: str | None,
        on_partial=None,
        voice_refs: list[dict] | None = None,
        user: str = DEFAULT_USER,
    ) -> str:
        """on_partial(累積至今的文字)：有給就走串流，模型每吐一段就呼叫一次。

        voice_refs：聲紋接力的聲音簿（見 voice_relay_parts），只有真的走
        Gemini 呼叫時才用得上；測試注入的假 upload/generate 是單檔案的淺層
        介面，不經過這裡（那些測試要驗聲音簿就直接覆寫本方法來看傳了什麼）。
        """
        if self._upload or self._generate:  # 測試注入假物件，不經金鑰輪替
            self._note_model(self.model)
            uploaded = self._upload(audio_path)
            result = self._generate(uploaded)
            if result is None or isinstance(result, str):
                return (result or "").strip()
            # 產生器＝串流，讓測試不必碰真 API 也能驗進度回報
            text = ""
            for piece in result:
                text += piece
                if on_partial:
                    on_partial(text)
            return text.strip()
        # 上傳的檔案綁在該 key 的專案底下，所以「上傳＋轉錄」必須整組用同一把 key
        return (
            # 過載時自動改用另一個模型（見 call_with_model_fallback）
            call_with_model_fallback(
                self._pool,
                self.model,
                lambda key, chosen: self._note_model(chosen, self._transcribe_with_key(
                    key, audio_path, hint, chosen, on_partial, voice_refs, user
                )),
                on_call=self._on_call,
            )
            or ""
        ).strip()

    def _note_model(self, model: str, result=None):
        """記下這次轉錄真正產出文字的模型（過載時會換成備用模型），原樣回傳 result。
        放在 thread-local：同一個轉錄器會被好幾個背景工作同時使用。"""
        used = getattr(self._used, "models", None)
        if used is not None and model not in used:
            used.append(model)
        return result

    def models_used(self) -> list[str]:
        """這個執行緒最近一次 transcribe() 實際用到的模型，依第一次使用排序。"""
        return list(getattr(self._used, "models", None) or [])

    def _ensure_audio(self, path: Path) -> Path:
        """把非 Gemini 原生格式（影片、webm、m4a…）轉成 wav。"""
        if path.suffix.lower() in _SAFE_AUDIO_EXTS:
            return path
        if media.ffmpeg_available():
            return media.extract_audio(path)
        return path  # 沒有 ffmpeg 就盡力而為，交給 Gemini 自行判斷

    def _client(self, key: str | None):
        if not key:
            raise GeminiTranscribeError(
                "未設定 GEMINI_API_KEY：雲端轉錄需要 Gemini 金鑰，"
                "請在部署平台的環境變數設定 GEMINI_API_KEY"
            )
        from google import genai

        return genai.Client(api_key=key)

    def _transcribe_with_key(
        self,
        key: str | None,
        path: Path,
        hint: str | None = None,
        model: str | None = None,
        on_partial=None,
        voice_refs: list[dict] | None = None,
        user: str = DEFAULT_USER,
    ) -> str:
        client = self._client(key)
        # 聲音簿的樣本檔要先於主音訊上傳，contents 裡才排得在「請沿用代號」
        # 指示之前——模型讀 contents 是有順序的，樣本必須先出現才聽得到。
        #
        # 整段包在 try 裡：聲紋接力是加分項，樣本上傳失敗（網路、配額、Gemini
        # 端判定 FAILED、遲遲不 ACTIVE）只該讓這一次沒有參考音訊，不能讓整段
        # 轉錄跟著失敗——沒有樣本就退回純文字提示沿用代號的既有行為。中途失敗
        # 時已經上傳成功的樣本也要立刻刪掉，否則它們不在下面的 finally 管轄範圍
        # 內，會一直留在 Files API 上累積到撞儲存上限
        ref_uploads: list = []
        resolved_refs: list = []
        try:
            for part in voice_relay_parts(voice_refs):
                if not isinstance(part, Path):
                    resolved_refs.append(part)
                    continue
                # 樣本是幾秒鐘的小 wav，正常會立刻 ACTIVE；輪詢上限故意設小，
                # 免得單一卡住的樣本讓整段轉錄乾等（20 份樣本 × 60 秒＝20 分鐘）
                handle = wait_until_active(
                    client, client.files.upload(file=str(part)), max_polls=5
                )
                if getattr(getattr(handle, "state", None), "name", "") != "ACTIVE":
                    raise GeminiTranscribeError(f"聲音樣本 {part.name} 遲遲未就緒")
                ref_uploads.append(handle)
                resolved_refs.append(handle)
        except Exception as exc:
            logger.warning("聲紋樣本準備失敗（%s），這一段改用純文字提示沿用代號", exc)
            for handle in ref_uploads:
                try:
                    client.files.delete(name=handle.name)
                except Exception:
                    pass
            ref_uploads, resolved_refs = [], []

        uploaded = None
        try:
            uploaded = client.files.upload(file=str(path))
            # 音訊通常上傳即就緒；video 或大檔可能要等處理，輪詢到 ACTIVE
            for _ in range(60):
                state = getattr(uploaded, "state", None)
                name = getattr(state, "name", str(state))
                if name == "ACTIVE":
                    break
                if name == "FAILED":
                    raise GeminiTranscribeError("Gemini 檔案處理失敗，請換一個檔案再試")
                time.sleep(1)
                uploaded = client.files.get(name=uploaded.name)
            from google.genai import types

            context = self.build_prompt(hint, user)
            args = {
                "model": model or self.model,
                "contents": [
                    *resolved_refs, *([context] if context else []), uploaded, TASK_LINE,
                ],
                "config": types.GenerateContentConfig(system_instruction=_TRANSCRIBE_PROMPT),
            }
            if on_partial is None:
                return client.models.generate_content(**args).text or ""
            # 串流：一次長呼叫沒有中間狀態可看，逐段收才回報得出真實進度
            text = ""
            for event in client.models.generate_content_stream(**args):
                piece = getattr(event, "text", None)
                if piece:
                    text += piece
                    on_partial(text)
            return text
        finally:
            # Files API 有 20GB 儲存上限；即時聆聽每 45 秒上傳一個檔，用完即刪，
            # 不留給 48 小時自動清除（否則長時間聆聽很快撞到上限）。聲音簿樣本
            # 每段轉錄都會重新上傳（同一把 key 才能跟主音訊同一次呼叫送），
            # 用完同樣要刪，不然累積起來很快撞到儲存上限。
            # uploaded 可能是 None（主音訊上傳就失敗），那時仍要清掉樣本
            for handle in (*ref_uploads, *([uploaded] if uploaded else [])):
                try:
                    client.files.delete(name=handle.name)
                except Exception:
                    pass
