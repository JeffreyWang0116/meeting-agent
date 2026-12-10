# 逐字稿標示「多人同時發言」

狀態：已實作，待真實 pyannote 回傳驗證（§7 第 1 步）　日期：2026-12-10

## 1. 問題

逐字稿一行只能掛一位講者，所以講者辨識向 pyannote 要的是 `exclusive: true` 的結果，用的是 `exclusiveDiarization`（每一刻只算一個人）。兩個人同時講話時，這一行只會標成講最多的那位，另一個人的存在完全看不出來，Gemini 轉出來的文字也可能把兩人的話混在一起。

pyannote 的回傳裡其實還有一份 `diarization`，保留了重疊（同一時間可以有好幾個人）。這份資料目前被丟掉。

## 2. 目標與非目標

**目標**
1. 逐字稿中，落在「兩人以上同時說話」時段的句子，標出「與講者B同時」。
2. 網頁畫面（分析結果、歷史會議完整檢視）與下載的 Markdown 會議紀錄都顯示。
3. 講者改名、預錄聲音對上姓名後，標記裡的名字跟著變。
4. 有重疊就標，不設最短門檻（使用者的決定）。

**非目標**
- 不補回被蓋掉的那個人說了什麼：轉文字仍是 Gemini 一次一段，做不到。
- 不改逐字稿文字本身：改名、引句跳回出處、AI 整理重點都靠逐字稿的固定格式，標記放進文字裡會牽連這些功能。
- 沒有 pyannote 結果的會議（舊會議、沒金鑰、pyannote 失敗）不顯示標記，也不補算。

## 3. 資料格式

會議紀錄多一個欄位，以「行首時間標記」為鍵：

```json
"speaker_overlaps": [
  {"time": "12:05", "with": ["講者B"]},
  {"time": "12:09", "with": ["講者B", "講者C"]}
]
```

- `time`：逐字稿行首方括號裡的時間標記，原樣照抄。前端的泡泡本來就帶這個值（`bubbles.js` 的 `bubble.time`），查表即可，不用在前端重算時間區間。
- `with`：這一行時段內，**除了這一行的講者以外**同時在說話的人，用和逐字稿一致的代號（`code_map`）。
- 同一秒有好幾行時共用同一個 `time`，標記會一起顯示在這幾行上，可以接受。

## 4. 怎麼算（後端，`speaker_align.py`）

新增 `overlap_marks(transcript, overlapped_segments, exclusive_segments) -> list[dict]`，在 `relabel` 之後呼叫：

1. 一行的時間區間沿用 `relabel` 的定義：本行時間戳到下一個時間戳；最後一行給 `LAST_LINE_SECONDS`；最短 `MIN_LINE_SECONDS`。
2. 本行講者：重標後行首的代號。
3. 用 `diarization`（允許重疊）找出這個區間內有說話的所有講者；扣掉本行講者後還剩人，就記一筆 `{time, with}`。
4. pyannote 的 `SPEAKER_xx` 轉成「講者X」時，沿用 exclusive 那份的 `code_map`，兩邊代號才會一致。`diarization` 裡出現、但 exclusive 裡沒有的講者（只在重疊時出聲），排在既有代號之後繼續編號。

**注意**：使用者選了「有重疊就標」，加上一行的區間最長可到下一個時間戳，附和聲（「嗯」「對」）會讓很多行被標記。實作後先拿真實錄音看標記密度，如果整份幾乎每行都有，再回來討論要不要加門檻。

## 5. 資料怎麼一路傳下去

| 路徑 | 改動 |
|---|---|
| 上傳檔案 | `Diarizer._run` 一併回傳 `diarization`；`apply` 回傳 `(逐字稿, overlaps)`；`jobs.py` 把 overlaps 帶到處理結果 |
| 即時聆聽 | `relabel_session` 同上（段落先經 `to_session_time` 換成整場時間）；`live_session` 存到 session，`main.py` 結束時帶給 orchestrator |
| 存檔 | `orchestrator.process_transcript` 多收 `speaker_overlaps`，經 `save_meeting` 存進 local／Firestore 兩種 store |
| 預錄姓名 | orchestrator 套用 `speaker_prior` 時，`with` 裡的代號也換成姓名 |
| 改名 | `rename_meeting_fields` 一併改 `speaker_overlaps[].with` |
| 失敗 | 算 overlaps 出錯只記 log、存空陣列，不影響逐字稿與講者重標（沿用 Diarizer「任何失敗都原樣回傳」的原則） |

## 6. 顯示

- **網頁**：`parseChatMessages` 之後，依 `bubble.time` 查表，在泡泡的講者名稱旁加小標記「⚠ 與講者B同時」，滑過顯示說明「這段有其他人同時說話，講者與文字可能不準」。分析結果頁與歷史完整檢視共用同一套逐字稿畫法，改一處。
- **Markdown 下載**：`meeting_report_md` 的逐字稿段落，有標記的行在行尾加「（與講者B同時發言）」。只改匯出的文字，不改存檔的逐字稿。

## 7. 驗證

1. **先確認 API**：`exclusive: true` 時，回傳裡是否同時有 `diarization`（含重疊）。文件是這樣寫，但專案裡沒有存過真實回傳。拿一段有搶話的錄音呼叫一次 pyannote（會用到一次額度，執行前先確認）。
2. **單元測試（TDD）**：`overlap_marks` 的各種情況（無重疊、插話、三人同時、最後一行、同秒多行、只在重疊時出聲的講者）；改名與預錄姓名會換掉 `with`；pyannote 失敗時存空陣列；Markdown 匯出帶標記；前端查表（沿用 `tests/test_bubbles_js.py` 的 node 測試方式）。
3. **實測**：用 `docs/report/逐字稿核對/` 的片段或一段真實多人會議，看畫面上的標記位置是否合理、密度是否可以接受。
