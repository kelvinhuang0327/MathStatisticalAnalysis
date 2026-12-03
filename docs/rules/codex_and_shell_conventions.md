# Codex、回報與 Shell 慣例

> 本檔由 `AGENTS.md` 拆出，內容逐字搬移自原「Codex `/goal`」、「JSON 輸出」、「多段回報」、「長時間指令」與「Shell」各節（2026-12-03 瘦身）；需先讀本檔的觸發條件見 `AGENTS.md` 的「按需載入專題規則索引」。其他章節以標題名稱互相引用，標題在 `AGENTS.md` 或 `docs/rules/*.md` 內皆可找到。

## Codex `/goal`

- 用 `/goal` 開始的任務，goal 已經建立好了。先呼叫 `get_goal` 讀取目前的 goal，
  不要再呼叫 `create_goal`，因為已有未完成的 goal 時它一定會失敗。
- 之後回報進度或完成狀態，只用 `update_goal`。

## JSON 輸出

- 要比較或雜湊會寫成 JSON 的資料時，先做一次 `json.loads(json.dumps(x))` 往返再比較：
  dict 的整數鍵會變成字串、tuple 會變成 list、排序可能改變。

## 多段回報（Codex `/goal` 自動續跑）

- 同一任務在同一對話有多次結尾回報時（`/goal` 自動續跑、Owner 續行或重試），
  最後一次回報必須是完整版：依 Packet 的「Worker 必要回覆」逐欄寫出累計結果，
  整合前面每一輪的結論、證據位置與未完成項；不能只寫本輪的變化或「狀態未變」。
- 每次結尾回報前，把回報全文覆寫到 `<PERSISTENT_EVIDENCE_ROOT>/final_reply.md`，供 Owner 原樣複製給 Planner：
  第一行 `貼回：<Packet 的 TARGET_CONVERSATION>`（沒有就寫 SOURCE_CONVERSATION），接著 TASK_ID 與
  task_lifecycle_state，再寫白話結論（做了什麼、結果、有沒有問題或要 Owner 決定的事）與上一項的累計完整版。
  回報最後兩行依序是 `任務資料夾：<PERSISTENT_EVIDENCE_ROOT 絕對路徑>` 與
  `pbcopy < <final_reply.md 絕對路徑>`。這個檔屬於任務收據，Packet 的 ALLOWED_WRITES 沒列也可以寫；
  不寫入密碼、金鑰、token 或個人資料；Owner 指定只回覆對話、或 Packet 沒有任務資料夾時不建立。
- 之後在對話中貼出的完整回報，一律放在單一程式碼區塊中，讓 Owner 可以原樣複製。
  有 `final_reply.md` 時，區塊內全文必須與該檔內容逐字一致；`final_reply.md` 本身不含外層程式碼區塊標記。
- 程式碼區塊裡的路徑點不開。區塊之後（區塊外）再寫兩行 Markdown 連結，目標用絕對路徑，Codex 桌面版會變成可點的連結：
  「總結檔：[final_reply.md](<final_reply.md 絕對路徑>)」與「任務資料夾：[<TASK_ID>](<PERSISTENT_EVIDENCE_ROOT 絕對路徑>)」。
  連結外面不要加反引號，連結裡也不要有反引號，不要用 `file://`。
- 同一對話中的後續工作（包括採用 Codex 建議的下一步）：屬於某個已有 TASK_ID 的，照上面的續行規則寫進那個任務的資料夾與
  final_reply.md；不屬於任何任務的（例如彙整表、狀態矩陣），產出檔案放在本對話主任務的資料夾，並在主任務的 final_reply.md
  新增「後續追加」一節，每輪列出 Owner 的原句、結果與產出檔案路徑；最後回報仍是累計完整版。
- 需要 Owner 回覆或授權才能繼續時，在同一則回報寫出完整內容與 Owner 要回覆的原句；
  自動續跑的回合只做唯讀複核，不重做任何寫入。

## 長時間指令

- `exec_command` 回傳 `session_id` 表示程序還在執行；要等它結束、讀到結束碼，
  才讀取結果或寫入紀錄。

## Shell

- 指令包裝器不要對 zsh 的 `status`、`path` 賦值（兩者是保留變數）；結束碼請存成 `rc`。
- 只讀 Git 狀態時用 `git --no-optional-locks -c core.fsmonitor=false status`（或設 `GIT_OPTIONAL_LOCKS=0`），
  避免改寫 index 或在 worktree 啟動 fsmonitor 常駐程序。
