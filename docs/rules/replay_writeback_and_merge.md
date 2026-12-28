> 已降為參考：寫正式庫用 tools/msa_merge.py，刪檔用 tools/msa_delete.py，見 AGENTS.md。

# 回測結果寫入與合併規則

- 大樂透新回放檔匯入前，先用 `tools/msa_build_exact_expectation_cache.py` 補齊快取缺口。

> 本檔由 `AGENTS.md` 拆出，內容逐字搬移自原「回測結果寫入」各節（2026-12-03 瘦身）；需先讀本檔的觸發條件見 `AGENTS.md` 的「按需載入專題規則索引」。其他章節以標題名稱互相引用，標題在 `AGENTS.md` 或 `docs/rules/*.md` 內皆可找到。

## 回測結果寫入

- 回測結果的正式寫入目標只有一個：`data/databases/database-locations.json` 的 `writable_databases` 裡登記給 `LOTTOLAB_REPLAY_BACKFILL_DB` 的檔案。寫入前先讀這個檔確認；Packet 寫的目標和登記不同時，停下回報。
- 每個會產生回測結果的 Packet 要宣告 `RESULT_VISIBILITY`：
  - `UI_REPLAY`：結果寫回正式庫，讓 Owner 在 UI 看到。
  - `EVIDENCE_ONLY`：結果只當證據檔，不會出現在 UI；收據寫「不會出現在 UI」。只適用於非標準回測的探索、診斷或測試資料。
  - 標準歷史回測（逐期回放，產生以下面 6 欄唯一鍵識別的 cell）的結果一律寫回正式庫，不論表現好壞，沒有例外（Owner 2026-11-17）：表現差、沒有增益或決定淘汰的策略也要寫回；不能看完結果再改用途。寫回方式照下一條：研究線交暫存庫與 `MERGE_PENDING.json`，由支線 7 檢查、依授權合併並讀回。
  - Packet 沒有宣告時：標準歷史回測視同 `UI_REPLAY`，其他結果視同 `EVIDENCE_ONLY`；收據寫 `UNDECLARED` 與採用的處理方式。
  - Packet 對結果用途或寫回方式的要求與本節衝突時（例如標準歷史回測卻寫 `EVIDENCE_ONLY`，或沒有列出暫存庫位置），照本節做，不要因此停下：本節要求的唯讀查詢（查正式庫與待合併暫存庫，避免重算）與暫存庫寫入（`.task-data/_scratch/<名稱>/` 與其 `MERGE_PENDING.json`）視同 Packet 已允許。在回報第一段寫明 Packet 原文、衝突點與實際做法。其他寫入範圍仍照 Packet。
- 歷史資料從 Packet 指定的現有正式開獎資料 DB 唯讀查詢；策略的逐期回測結果最後保存到上面登記的正式回測 DB。報告中的成功率必須能從正式回測 DB 的逐期紀錄重算。
- 開獎資料缺少最近紀錄時提醒 Owner。除非 Owner 明確指示執行該次查詢，Agent 不得主動上網搜尋、核對或下載官方開獎資料。現有資料如有錯誤、缺漏或尚未驗證，須如實標示，不得假稱正確或已驗證。
- `UI_REPLAY` 的結果，預設流程是「暫存＋合併卡」：
  - Packet 不直接寫正式庫。正式庫的寫入需要 Owner 的授權句、租約與 writer.lock，多個任務各自寫會互相擋住。
  - 暫存 DB 放 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/<名稱>/`（名稱不含 `B649`），同資料夾放 `MERGE_PENDING.json`，欄位：`task_id`、`db_path`、`db_sha256`、`schema_version`、`lottery_types`、`strategies`（每項含 `strategy_id`、`strategy_version`、cells 筆數、目標期範圍、`source_history_provenance_status`、`in_code_inventory`＝是或否）、`run_ids`、各表筆數、`created_at`。收據寫 `MERGE_PENDING` 與這個 JSON 的絕對路徑。
  - 含 `replay_backfill_cells` 表的暫存 DB 沒有 `MERGE_PENDING.json`，視為收據不合格（驗收 FAIL）。不含回測表的測試用暫存 DB 不受此限。
  - 合併節奏是「當天」，以批次進行：
    - 每個工作日一批。批次截止時間 15:00：`created_at`（沒有就用檔案 mtime）在截止前、通過資格檢查的暫存庫併成一張合併卡；截止後才完成的併入下一批。
    - 資格檢查：schema 版本與 checksum 和正式庫相同；與正式庫的 6 欄唯一鍵重疊為 0（不為 0 時，合併卡要先寫明處理方式）；`MERGE_PENDING.json` 欄位齊全；每個 cell 的 payload 帶 `source_history_provenance_status`；暫存庫用 origin/main 上已合併的 Store 產生，`MERGE_PENDING.json` 記下 Store 的 commit。
    - 一批只備份一次，多個暫存庫依序匯入，每個匯入後各自讀回。
    - 合併卡寫入正式庫，仍需要 Owner 的授權句。資料庫整合 Planner 預先擬好每批的卡與授權句（只換 TASK_ID 與 STAGE_SET），Owner 貼一句即可派送。
      - 合併授權句改綁暫存庫身份（Owner 2026-11-30），嚴格區分「綁定授權（簽名條件）」與「執行驗證」：
        - 綁定授權（簽名條件）：`TASK_ID`、正式登記的寫入目標（`LOTTOLAB_REPLAY_BACKFILL_DB`）、Stage 清單與各暫存庫路徑／DB SHA-256／`MERGE_PENDING.json` SHA-256、預期增量（`+runs`／`+cells` 等）、`packet_sha256`，以及含 `UNKNOWN` 或 `UNVERIFIED` 格數時的明示同意。
        - 退出簽名條件、保留執行驗證：正式庫當時的 SHA-256、列數、合併後總數與備份大小退出授權簽名條件，改列為 Packet 撰寫時快照，仍須於執行當下實測並記入收據；執行當下若正式庫已被其他已授權寫入更新（符合「共用資源的租約與變更紀錄」之「已知寫入者」條件），依新狀態重核後繼續；若出現未知寫入者、暫存庫或 `MERGE_PENDING.json` SHA-256 不符、schema 不符、6 欄唯一鍵重疊不為 0、租約被占用或容量不足，仍必須停下；租約、`writer.lock`、可驗證備份、增量核對（`合併後 − 合併前 = 暫存庫數字`）與正式 API 讀回均照原流程不放寬。
    - 超過 24 小時（以 `created_at` 計）仍未合併的，通知 Owner 並說明原因（待授權句、資格檢查未過、前一批未完成等）。
    - 發現方式有兩種：資料庫整合 Planner 每次開工與每個批次截止時掃描 `.task-data/_scratch/*/`；另有只讀、只報告不寫入的定期掃描（由 C 支線排程），列出滿 24 小時的 `MERGE_PENDING.json`，以及含回測表卻沒有 `MERGE_PENDING.json` 的暫存庫，報告給 Owner。
  - 匯入前先用 `tools/msa_independent_recount.py` 從票面號碼與開獎號碼獨立重算成功期數和評估期數。正式排行對照由另一個程序呼叫 `tools/msa_independent_recount_reference.py`；獨立重算程式只用 Python 標準函式庫，不匯入專案計分或排行程式。一般暫存庫用法：

    ```bash
    PYTHONPATH="$WORKTREE/src" \
      /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python -B \
      "$WORKTREE/tools/msa_independent_recount.py" \
      --database "$STAGE_DB" --official-reference --output-dir "$CHECK_DIR"
    ```

    也可重複指定 `--reference-snapshot <FULL排行JSON>`，以匯入前固定的排行快照作對照。工具對來源資料庫使用 SQLite immutable read-only 模式，拒絕直接讀取主 checkout 的 `data/`，且依 `config/holdout_boundaries.json` 的 `selection_end` 在 SQL 查詢中限制開獎期號。計分只讀票面與開獎號碼，不讀取資料庫已存的命中數。以相同輸入和輸出目錄再次執行會略過已提交的策略列，支援中斷接續；`--workers` 只接受 1 到 3 個程序。`results.csv` 列出每個策略的參考值、重算值、缺票、多票和開獎證據衝突；`summary.md` 為摘要，`differences.csv` 列出不一致策略的期號、原始票面、開獎號碼和重算判定。退出碼 0 表示全部相符，1 表示存在差異，2 表示輸入不合格或尚未完成。退出碼不是 0 時不得把該次檢核記成通過。

  - 合併用 `replay-backfill import-stage`：來源先用 `cp -c` 複製進 `_scratch` 並核對 sha256；取租約，再備份、匯入、從 API 讀回、釋放租約。合併後原任務的收據補記 `MERGED` 與正式庫的 run_id。
    - 備份優先用 APFS clone（`cp -c -p`），以下條件全部成立才可用，任何一項不成立就改用 SQLite backup API：持有租約與 `<DB 檔名>.writer.lock`；沒有其他程序以寫入模式開啟該 DB；DB 不是 WAL 模式，且沒有 `-wal`、`-shm`、`-journal`；clone 前後來源的 sha256 相同，且等於 clone 的 sha256；clone 通過 `PRAGMA quick_check`。
    - 一批只做一次備份。該批讀回確認無誤後，前一批的備份才可以清除；清除備份需要 Owner 的授權句。
    - 正式回放庫（`replay-backfill.sqlite3`）的合併前備份只保留最新 2 份，以合併卡收據的時間排序（不以檔案 mtime 排序，因為 clone 備份保留來源檔的 mtime）。新一批的備份建立並讀回確認無誤後，超過 2 份的舊備份先移到 `data/databases/backups/_quarantine_<YYYYMMDD>/` 隔離；隔離滿 24 小時，且沒有任務因此失敗，才可以永久刪除。隔離與刪除都需要 Owner 的授權句，由資料庫整合 Planner 擬卡；執行前再掃一次未完成任務的 Packet，確認沒有引用。這條只管 `replay-backfill.sqlite3` 的備份，其他資料庫的備份另案。
    - clone 只能當「合併失敗時還原」的依據，不能取代離線備份。不要預期它省空間：2026-11-10 取樣核對，合併後的 clone 備份幾乎不與正式庫共用區塊，每份備份以約一個正式庫大小（約 2 GB）估算磁碟。正式回測庫的離線備份（雲端批次）另由 Owner 決定。
    - 暫存庫的清理（Owner 2026-11-18）：支線 7 把一個暫存庫合併並從 API 讀回確認無誤後，直接刪除這個暫存庫（`.task-data/_scratch/<名稱>/` 裡的 DB 與其 `MERGE_PENDING.json`），不必另取 Owner 的授權句；每個暫存庫各自讀回、各自刪除。原任務收據補記刪除的路徑、大小、SHA-256 與刪除時間，合併收據寫明對應的正式庫 run_id。尚未合併、讀回未確認、或合併失敗的暫存庫一律保留。不是支線 7 合併的舊暫存檔由支線 6 清理：先確認該暫存庫已被合併並讀回、原研究線沒有執行中的任務還在用，再依 Owner 的授權清理。
- 資料進正式庫不等於 UI 看得到：策略清單頁（`/api/v1/replay-backfill/strategies`）逐項列出程式裡 `replay_strategy_inventory` 的策略，再去正式庫補資料。`UI_REPLAY` 的 Packet 若涉及新的策略，必須同時列出「登記進 `replay_strategy_inventory`」這項程式變更與負責的支線，並在 `MERGE_PENDING.json` 記 `in_code_inventory`。
- 每個 cell 的 payload 帶 `source_history_provenance_status`；標記為 `UNKNOWN` 或 `UNVERIFIED` 的結果，合併卡要把這個狀態寫進收據，並由 Owner 在授權句中明確同意收進正式庫。UI 目前不顯示這個欄位。
- 例外：Owner 對某一張卡明確授權時，該 Packet 可直接寫入已登記的正式目標；仍要租約、writer.lock、寫入前備份、前後列數與 API 讀回。
- 以下位置不得當成最終寫入目標：任務資料夾裡的 DB、`data/replay/reference/`、`data/databases/legacy/`（keeper）、`data/databases/backups/`、尚未完成的封存，以及未登記的 `data/replay/active/`。
- 不重跑已有結果。開跑前，用 cell 的唯一鍵（`lottery_type`、`strategy_id`、`strategy_version`、`execution_version`、`dataset_identity`、`target_draw_id`）查正式 DB 與待合併的暫存 DB：已完成的跳過，只算缺的。收據寫出「已存在跳過 N、新算 M」。
- 待合併的暫存結果用匯入合併，不重新計算。
- 同一個 DB 同時只能有一個寫入者。寫入前後記錄列數，寫入後從 App 或 API 的讀取路徑讀回。
