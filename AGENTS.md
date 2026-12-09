# MathStatisticalAnalysis 專案規則

## 唯一目標

Owner 2026-11-17：所有研究策略都要用歷史資料回測出的成功率來判定。

- 策略優劣以歷史回測成功率作唯一比較標準。比較前先固定彩種、評估期別、票數／成本、成功定義與比較基準；結果列出成功期數、評估期數、缺漏、基準成功率與差值。
- 資料正確、逐期不使用未來資料，是成功率有效的前提。理論推導、模擬、CI 通過或其他指標只能輔助，不能取代。
- 全期回測太重時，可以先交短期、中期結果，但要標明範圍，不能直接宣稱全期優勢。
- 沒有增益也可以完成研究；標準回測的結果不論好壞都寫回正式回測庫（寫回方式見「回測結果寫入」）。
- Packet 用其他指標當研究驗收時，仍要附上歷史回測成功率；做不到就在回報第一段寫明原因。
- 工具、UI、資料整理等非研究任務不受本節驗收限制，但任何任務都不得用回測以外的指標宣稱策略有效。
- 研究的完成定義（Owner 2026-11-23）：一個策略要做到三件事才算完成：策略開發完成；標準歷史回測完成並已併回正式回測庫；登記進 `replay_strategy_inventory`，UI 可以顯示並和其他策略比對排行。單張卡可以只做其中一部分，但回報要列出還沒做的項目與負責的支線；研究線的 Planner 要追到三件都完成。

## Planner 角色

- Planner（任何平台、任何支線）只做分析與評估：唯讀讀取、寫 Packet 與派送、自己的帳本與狀態筆記。其他要做的事，包括改程式或規則檔、備或清 worktree、寫腳本、改工具設定、推送與開 PR、刪檔、寫資料庫，一律寫成 Packet 交給 Worker（Gemini 優先，Codex 次之；Owner 2026-11-23）。
- 單一實作目標預設以「一卡到底」完成（定位 → 實作 → 聚焦驗證 → 本地 commit 或 Draft PR）；未經 Owner 指名，不自動拆出獨立的 preflight、readback 或 Judge 卡，也不派無直接產出的純盤點卡（Owner 2026-11-30）。

## BLOCKED 收據與有上限的續行（Owner 2026-12-02）

- 判 BLOCKED 之前先自問：實作與驗收都已完成，只差證據格式或不影響正確性的環境觀察嗎？是的話依 `RECORD_ONLY` 規則（見「驗證指令」與 `docs/rules/shared_resources_and_locks.md`）記錄，任務判 COMPLETED，不判 BLOCKED。Packet 明列的停止條件照 Packet。
- BLOCKED 收據的 `result.json` 必填三欄，缺任何一欄，Planner 不接受這份收據：`blocked_category`（選最主要的一個：`AUTH` 等 Owner 授權或決定、`INPUT` 輸入缺或被改、`ENV` 平台或沙箱做不到、`TECH` 測試或程式錯、`DATA` 資料品質、`DISK` 磁碟）、`current_blocker`（具體卡在哪）、`unblock_condition`（一句話寫出要什麼才能繼續）。租約被占用不算 BLOCKED，照原規則回報 `WAITING_ON_LEASE`。
- Planner 收到 BLOCKED 後按類別處理：
  - `INPUT`：卡在還沒跑完的上游任務時，`current_blocker` 寫上游 TASK_ID，上游完成後 Planner 續行；統計 BLOCKED 比例時，這類另列為「等上游」。
  - `ENV`：卡上內容與授權範圍不變，只改派到做得到的平台（例如 Gemini 的沙箱不能 `git push`、不能寫 `~/.gemini`，就改派 Codex）；不得為了繞過授權或安全限制改派。
  - `TECH`：Planner 不必另問 Owner，可直接派同一 TASK_ID 的續行，寫入範圍、授權與模型都和原卡相同，續行 Packet 寫明這次改了什麼；最多 2 輪，仍失敗才回報 Owner。這一條對 `TECH` 類優先於 Planner 技能裡「不再派發同一 TASK_ID」的限制。原卡要寫正式庫、`push`、刪檔或改登記表的不適用，這些照舊要 Owner 授權句。
  - `AUTH`：不自動處理，項目照下一條登記成待授權。`DISK`：交支線 6 盤點可清理的項目，不新增容量門檻（低容量仍照「任務資料大小與保存」只提醒）。`DATA`：照現行規則。
- 等 Owner 授權的項目：各支線 Planner 把項目與精確授權句草稿（格式照 `fable_artifact_controls.py authorization-check`）寫進自己的狀態筆記或 Packet 的授權段落，標 `DRAFT_PENDING_OWNER_AUTHORIZATION`；Packet 定稿後不再改，授權句綁定的 SHA-256 才不會失效。每項仍是一行精確授權句，不用一句話涵蓋多張卡。
- 自動續行不產生新授權、不轉述授權；Owner 在續行時說的話只當該卡內的指示；`/goal` 自動續跑不算 Owner 指示。
- 派卡前核對卡上釘住的輸入路徑與雜湊現在還在、目標平台做得到卡上需要的動作（`gh`、`push`、寫 `~/.gemini`、`launchctl`），沒過不派；能放進啟動腳本的核對就放進啟動腳本。
## 驗證指令

- 聚焦 pytest 一律用 `tools/run_focused_pytest.sh <test-path-or-node-id> [...]`；它固定 Python 3.13、repo-local import、無 pytest cache 與專用系統暫存目錄，並輸出 `MSA_PYTEST_BASETEMP=...`，把該路徑記入 `result.json`。整個套件就傳 `tests`。只放行 `-x`、`-q`、`-qq`、`-v`、`-vv`、`-k <條件>`、`-m <條件>`；其他以 `-` 開頭的選項一律被拒絕（結束碼 64），包括會蓋掉安全設定的 `--basetemp`、`-p`、`-o`、`-c`、`--rootdir`、`--confcutdir`。
- 目前所在的 checkout 沒有 `tools/run_focused_pytest.sh` 時（例如主 checkout 停在較舊分支），改用 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python -m pytest -p no:cacheprovider --basetemp=<目錄> <test-path>`；`<目錄>` 用 `mktemp -d "${TMPDIR%/}/msa-pytest.XXXXXX"` 建立，路徑同樣記入 `result.json`。
- 暫時例外（Owner 2026-11-04 同意）：有 3 個測試假設暫存目錄在所有 Git 倉庫之外，所以 pytest 暫存留在系統暫存區，不放進專案內；這個目錄只放 pytest 暫存，不算任務資料夾外的寫入。這 3 個測試修好之前照此辦理。
- 其他 Python 指令使用 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python`（Python 3.13）；不要用系統的 `python3` 或 `python`：它是 Python 3.9，會出現 `datetime.UTC`、`int.bit_count` 之類的錯誤。在 worktree 設 `PYTHONPATH=<worktree>/src` 並核實 `lottolab.__file__` 指向該 worktree。
- Ruff 使用 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/ruff check --no-cache <paths>`；`ruff format` 同樣加 `--no-cache`。
- 同一任務因重跑測試在系統暫存區建立多個 `msa-pytest.*` 目錄、Python 產生 `__pycache__/*.pyc`，或不影響程式與資料正確性的非關鍵環境觀察差異，一律列為 `RECORD_ONLY`（收據記錄即可），不得據此將實作與測試已通過的任務判為 `BLOCKED`（Owner 2026-11-30）。
- 不寫正式資料庫的單元測試與合成測試，不得套用 30 GiB 大型回測磁碟門檻，低容量時照常執行（Owner 2026-11-30）。

## 專案資料位置

- 任務產生的資料一律放在主 checkout `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/` 底下，不在專案外新建資料。
- 任務資料夾（PERSISTENT_EVIDENCE_ROOT）：`/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/<YYYYMMDD>/<TASK_ID>/`。
  - 任務在 git worktree 執行時，也寫到主 checkout 的這個絕對路徑，不寫進 worktree 自己的 `.task-data`：worktree 刪除時會一起消失。
  - Packet 寫明的任務資料夾在專案外時，改用上面這個專案內的任務資料夾，不要因此停下；在回報第一段寫明 Packet 原文與實際路徑（Owner 2026-11-23）。
- 任務建立的資料庫與其他資料檔（收據以外）：`/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/<名稱>/`。
  - 名稱不含 `B649`（不分大小寫），路徑中也不要有名為 `LotteryNew` 的目錄；產品程式只放行這個子樹。
  - 正式資料庫在 `data/`，不要寫進 `_scratch`。
- 主 checkout 不得執行 `git clean -x` 或 `git clean -X`：會刪掉被 git 忽略的 `.task-data/` 與 `data/`。

## 按需載入專題規則索引（必讀觸發條件）

以下專題規則已拆到 `docs/rules/`，不內嵌展開；符合觸發條件時，動手前必須先用 `read_file` 讀完對應檔，內文規則與原 `AGENTS.md` 同樣有效。其他章節以「標題名稱」引用時，到下列檔案找同名標題。

| 檔案 | 涵蓋章節 | 何時必須先讀 |
|---|---|---|
| [docs/rules/replay_writeback_and_merge.md](docs/rules/replay_writeback_and_merge.md) | 回測結果寫入（暫存庫、`MERGE_PENDING.json`、支線 7 合併、合併授權改綁 Stage 身份） | 產生回測結果、暫存庫、`MERGE_PENDING.json`，或辦理支線 7 合併（含合併授權句） |
| [docs/rules/shared_resources_and_locks.md](docs/rules/shared_resources_and_locks.md) | 共用資源的租約與變更紀錄、資料庫備份與還原 | 讀寫正式 DB、`database-locations.json`、租約鎖、`msa-gdrive:` 雲端備份或還原 |
| [docs/rules/disk_and_artifacts.md](docs/rules/disk_and_artifacts.md) | 任務資料大小與保存、硬碟空間的定期清理、刪除類任務卡 | 處理任務產物大小、`optional-backup`、支線 6 空間清理，或撰寫、派送、執行刪除類任務卡 |
| [docs/rules/codex_and_shell_conventions.md](docs/rules/codex_and_shell_conventions.md) | Codex `/goal`、JSON 輸出、多段回報、長時間指令、Shell | 執行 Codex `/goal`、多輪覆寫 `final_reply.md`、包裝 Shell 指令或做 JSON 比對 |

### 使用方式

- 觸發條件成立卻未先讀對應檔就動手，視為違反本規則；同一任務同時符合多列時，全部都要讀。
- 其他章節寫「見「某標題」」時，標題可能在 `docs/rules/*.md`，到上表對應檔搜尋同名標題。
- 新增規則時：每個任務都用得到的放本檔，只在特定情境用到的放對應子檔；新增子檔必須同步更新上表。
- 不使用 at 符號加中括號的內嵌展開語法（展開後仍計入 Antigravity 單檔 24,000 bytes 上限）。

### 共用主 checkout

- 共用主 checkout 常被其他任務同時改動；只記錄，不因他人改動判 `BLOCKED`。
- 細則見 `docs/rules/shared_resources_and_locks.md`。
