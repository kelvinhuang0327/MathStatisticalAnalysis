# G3b 正式與實驗結果分離、背景任務表設計提案

狀態：設計提案，待 Owner 決定。這份文件只提出分離與任務佇列方案；不執行資料搬移、不合併結果庫，也不收斂策略主表。

## 決策摘要

- 正式結果繼續留在各彩種既有正式庫；讀取端用來源限定的 adapter 標出 `formal`，不建立單一結果庫或主策略表。
- 新的實驗結果和背景任務輸出留在 `.task-data/_scratch/<job_id>/`。實驗完成仍是實驗；正式化只能交給 G1 的 `tools/msa_merge.py --source <暫存 DB>`，由 Owner 在終端機確認執行。
- 背景任務資料表只存排程、狀態、進度、租約與輸出路徑，不存大型結果 payload，也不直接連正式結果庫寫入。
- 封存結果以唯讀快照與來源 manifest 表示；不由背景 worker 自動封存、搬移或刪除正式資料。
- 相同分析規格沿用同一 `result_id`，新執行覆寫目前版本；保留精簡的版本稽核資訊，不在排名中把歷次執行當成不同策略。

## 1. 唯讀盤點

盤點日期：2026-12-10。SQLite 以 Python 3.13 `sqlite3` URI `file:<path>?mode=ro&immutable=1` 連線。下列列數與 journal mode 都由唯讀查詢直接輸出。廣泛列舉 scratch 檔案的初次輸出曾被截斷，因此不從那份輸出推算全體檔案數；scratch 全部結果檔案總數標為 **UNKNOWN**。

### 結果目前的存放位置

| 結果面 | 目前路徑與表 | 核對到的資料 | UI／API 讀取路徑 |
| --- | --- | --- | --- |
| 大樂透等 replay-backfill 正式回放 | `data/databases/replay-backfill.sqlite3`；`replay_backfill_strategy_inventory`、`replay_backfill_runs`、`replay_backfill_cells`、`replay_backfill_run_cells`、`replay_backfill_targets`、`replay_backfill_tickets`、`replay_backfill_training` | inventory 有 1,826 列、1,236 個不同 `strategy_id`；`source_kind=FIXED_OUTCOME_INDEPENDENT_RANDOM_PORTFOLIO` 有 1,000 個不同 ID；cells 有 1,126,194 列，tickets 有 11,184,567 列。 | registry 的 `LOTTOLAB_REPLAY_BACKFILL_DB` 指向此正式庫。`local_app.py` 以 `read_only=True` 建立 `SQLiteBackfillStore`；`/api/v1/replay-backfill/...` 提供 strategies、strategy-runs、predictions、results、coverage、runs 等讀取 API。UI 由 `frontend/src/api/replayBackfill.ts` 與回放歷史／總覽頁讀取。 |
| T539 歷史回放 | `data/databases/t539-historical-20261208-LOTTOLAB_T539_HISTORICAL_DB-e64951ce0117.sqlite3`；`strategy_coverage`、`prediction_scores`、`prediction_tickets`、`target_completion` | `strategy_coverage` 有 124 列、62 個不同 `strategy_id`；scores 與 tickets 各有 1,131,079 列。 | registry 的 `LOTTOLAB_T539_HISTORICAL_DB` 指向此 snapshot。API 為 `/api/v1/t539-historical/...`；UI client 為 `frontend/src/api/t539Historical.ts`，由 T539 回放頁讀取。 |
| P638 當前回放 | `data/databases/p638-current-replay-20261207-LOTTOLAB_P638_CURRENT_REPLAY_DB-96d60ae3c39b-2.sqlite3`；`strategy_ledger`、`strategy_targets`、`tickets`、`scores` | ledger 有 140 列、70 個不同 `strategy_id`；targets 有 273,210 列，tickets 與 scores 各有 808,534 列。 | registry 的 `LOTTOLAB_P638_CURRENT_REPLAY_DB` 指向此 snapshot。API 為 `/api/v1/p638-historical/...`；UI client 為 `frontend/src/api/p638Historical.ts`，由 P638 回放頁讀取。 |
| P638 排名結果 | `data/databases/p638-current-ranking-20261207-LOTTOLAB_P638_CURRENT_RANKING_DB-a4d255c13115-3.sqlite3`；`p638_current_strategy`、`p638_current_target`、`p638_current_ticket` | strategy 表有 70 列、70 個不同 `strategy_id`；target 有 137,900 列，ticket 有 408,183 列。 | 由 `LOTTOLAB_P638_CURRENT_RANKING_DB` 綁定，與 P638 replay 是不同的 DB／repository；排名 API 在 `/api/v1/p638-historical/.../rankings`。 |
| Research／scoring 結果 | `data/databases/lottolab_research.db`；`research_runs`、`research_strategy_snapshots`、`research_ticket_results`、`research_prediction_targets`、`research_prediction_tickets` 等 | runs 有 157 列、strategy snapshots 有 325 列、ticket results 有 331,848 列。此 DB 在 `writable_databases` 清單中。 | `/api/v1/replay-scoring/...` 與 UI client `frontend/src/api/replayScoringProjections.ts` 存在；reader 依 `LOTTOLAB_REPLAY_SCORING_DB` 環境值選路徑。此變數未由目前 `database-locations.json` 的 `read_databases` 綁定，因此服務執行時實際讀取檔案標為 **UNKNOWN**，不能直接認定就是 `lottolab_research.db`。此既有庫的歷史資料也不能因此視為新實驗的核准寫入位置。 |
| 實驗與研究檔案 | `.task-data/_scratch/<任務名>/...`；常見有 `*-result.json`、`*-report.md`、`*-attempt-ledger.json`、暫存 SQLite 與 staging 副本。已核對例子位於 `.task-data/_scratch/NUMBER2_C5_PR480_C61_UI_ADOPTION_CANDIDATE_20261128_R1/worktree/docs/research/matrix-native-results/`。另有受版控的 `docs/research/**` 結果與報告檔。 | scratch 內可能同一研究在 `staging/`、`worktree/` 等路徑出現多份副本；檔案數不是獨立結果數。scratch 全體結果檔總數：**UNKNOWN**。 | 主要由研究工具、任務目錄與報告連結讀取；目前沒有一個跨任務實驗結果索引或共同 scope API。 |
| 舊版／封存候選 | `data/databases/legacy/`、`data/databases/backups/`、`data/replay/reference/`；`data/databases/legacy/INDEX.json` 維護部分退役 DB 的 keeper 對照。 | 這些是檔案或 DB 層級的 legacy、backup、reference 慣例，並非已確認的共同 `archived` 結果狀態。各封存結果總數：**UNKNOWN**。 | 個別舊資料有 legacy resolver；不是所有來源都經過同一個封存讀取 API。UI 不應把它們混入當前正式排名。 |

`data/replay/active/replay-backfill.sqlite3` 是另一份唯讀參考副本；`data/replay/active/FROZEN_NOTICE.md` 明定唯一寫入目標是 `data/databases/replay-backfill.sqlite3`。唯讀查詢在該副本與 `data/replay/reference/real-history-replay.sqlite3` 各找到 124 個不同 strategy ID，與 registry 指向的正式 replay 庫 1,236 個不同 ID 不同，故不能只靠檔名判定哪份是當前正式結果。

在 `database-locations.json` 的讀取／可寫清單與 draw DB 中逐一核對的 7 個 DB 路徑，`PRAGMA journal_mode` 都輸出 `delete`，未觀察到 WAL。所有正式結果 reader 應保持短查詢；背景任務不可在計算期間持有正式 DB 交易或鎖。

### UI、API 與策略識別碼來源

- 回放歷史 API、T539 歷史 API、P638 歷史 API 的路由目前皆為 GET；這幾個模組沒有 POST／PUT／DELETE 路由。對應 UI client 是 `frontend/src/api/replayBackfill.ts`、`t539Historical.ts`、`p638Historical.ts`，頁面在 `frontend/src/features/replay-history/`、`t539-replay/`、`p638-replay/` 與 `p638-historical-replay/`。本次搜尋沒有找到這些頁面觸發重算的 API 呼叫或「重算／重新計算」控制項。
- Replay 的策略清單 API 同時載入程式內 `load_replay_strategy_inventory()`，再以正式 DB 的 run snapshots 補資料；正式 replay DB 另有每 run 的 `replay_backfill_strategy_inventory`。T539 與 P638 則分別從自己的 DB 讀 `strategy_coverage`、`strategy_ledger`，P638 排名還有獨立的 `p638_current_strategy`。Research snapshot 與任務目錄中的 JSON 又提供其他本地身份資料。
- 因此至少有 6 個具體清單／身份面：程式 inventory、replay DB inventory、T539 coverage、P638 replay ledger、P638 ranking strategy、research strategy snapshots；研究 JSON 另有逐檔名稱。已核對的持久清單分別有 replay 1,236、T539 62、P638 replay 70、P638 ranking 70 個不同 ID。這些數字可能跨庫重疊，不能相加當作唯一策略總數；目前沒有共同 crosswalk。
- 現有 `strategy_id`、`strategy_version`、`run_id`、`execution_version`、`dataset_identity` 與 source/provenance 欄位依來源而異；在目前 schemas、API 與 UI client 中未找到統一 `result_scope` 欄位或跨來源 filter。
- `local_app.py` 將 replay-backfill store 以唯讀模式開啟；T539、P638 使用各自唯讀 query repository。這些查詢 API 不等同寫入授權。背景重算即使由 UI 啟動，也只能產生實驗結果，不能寫正式庫。

## 2. 三種結果狀態與轉換

| scope | 存放位置 | 可讀／可寫規則 | 轉換 |
| --- | --- | --- | --- |
| `experiment`（實驗） | 每個 job 的 `.task-data/_scratch/<job_id>/`，含暫存結果 DB／檔案與 manifest。Job table 記 `output_uri`，不存結果 payload。 | UI/API 可讀；只有 worker 可寫該 job 的 scratch 輸出。回測 cutoff、資料指紋與策略版本一併存入 manifest；不可讀超出預先選定終點的開獎資料。 | 成功後仍為 `experiment`。如要正式化，只把暫存 DB 交給 G1 `tools/msa_merge.py --source <暫存 DB>`；Owner 在終端機確認後，由 G1 寫正式庫並回報正式 `run_id`。job worker 與 API 不呼叫、不代替 G1。 |
| `formal`（正式） | 各彩種既有正式 DB 與現有 domain table，依 `database-locations.json` 的來源設定讀取。 | 產品 query adapter 唯讀。寫入只走 G1；策略研究是否完成仍依專案標準回測、inventory 登記及 UI 比較標準判定。 | `experiment → formal` 僅走 G1。API 回應保留實驗 `result_id` 與正式 `run_id` 的來源對照，不產生第二個策略身份。 |
| `archived`（封存） | 唯讀快照放在 Owner 核准的 archive／keeper 位置；沿用 `data/databases/legacy/`、`backups/`、`data/replay/reference/` 時，需有 manifest 說明快照身份及來源。 | 僅唯讀，UI 預設排除於正式排名；不得由背景任務刪除或改寫。封存讀取須能追到來源 DB、table/run、schema 版本與 SHA-256。 | `formal → archived` 由獨立、明確核准的封存程序產生快照與登錄；不由重算 job 自動搬移。封存內容若要重新成為正式結果，仍須經 G1 匯入。 |

`job.status` 與 `result_scope` 分開：job `succeeded` 只表示實驗計算完成，不代表正式化。可以另有 `promotion_status=READY_FOR_G1|MERGED`，但沒有任何 API 狀態可以自行宣稱 `formal`。

## 3. 穩定識別碼、覆寫與版本

採用來源限定的策略參照，不假設不同 DB 的同名 ID 是同一策略：

```text
strategy_ref = (source_namespace, strategy_id, strategy_version)
result_id = hash(canonical_json(
  strategy_ref,
  source_commit_or_code_hash,
  parameter_hash,
  lottery_type,
  dataset_identity_and_cutoff,
  evaluation_window,
  ticket_count_or_cost,
  success_definition,
  baseline_policy,
  random_seed_if_any
))
```

`result_id` 不包含 `job_id`、建立時間或 `result_scope`。完全相同的評估規格重跑時沿用同一 `result_id`；新 job 會有新的 `job_id`，但成功提交後原子替換該 ID 的 current artifact。策略程式、參數、資料指紋、期別、成本或成功定義改變時，產生新 `result_id`，避免把不等價的比較覆蓋在一起。

建議以「current 覆寫 + append-only revision audit」實現：同一 `result_id` 只有一筆 current 結果供 UI 排名；每次成功覆寫增加 `revision`、寫入舊版摘要雜湊、執行 commit、時間及前一版位置。完整舊 payload 可按 Owner 的保留決定保留於 scratch revision 檔或只留摘要；不把每個 revision 當成新策略，也不跨 DB 建主策略表。G1 匯入時保存相同 `result_id`，另記 G1 配發的正式 `run_id`。

## 4. 背景任務表與狀態機

### 建議位置與欄位

建議獨立 `data/jobs.sqlite3`，只存運作中繼資料；不要把 job table 塞入任一正式結果庫或研究結果 DB。它與 scratch 結果分開，且避免 job heartbeat 和正式結果同檔互鎖。此位置要先由 Owner 明確核准為「非正式結果的 operational DB」，並在實作時建立獨立路徑／寫入登記；在核准與 G3b 寫入隔離完成前，產品仍不得在該路徑寫入，實驗輸出仍只能放 `_scratch`。替代方案列於 Owner 決策清單。

`jobs` 欄位建議：

| 欄位 | 用途 |
| --- | --- |
| `job_id` | UUID 主鍵；每次工作請求唯一。 |
| `idempotency_key` | 防止 UI 重送或雙擊造成重複 enqueue；相同 key 回傳既有 job。 |
| `job_kind`, `result_scope` | 工作種類與目標 scope；目前允許的寫入 scope 僅 `experiment`。 |
| `strategy_namespace`, `strategy_id`, `strategy_version` | 保留策略來源限定身份。 |
| `lottery_type`, `request_json`, `request_sha256` | 固定期別、成本、成功定義、基準、seed 等完整請求。JSON 入庫前先做 JSON round-trip。 |
| `result_id`, `output_uri`, `checkpoint_uri` | 連回覆寫目標、scratch 輸出與可恢復檢查點。 |
| `status`, `attempt_no`, `progress_done`, `progress_total` | 任務狀態、重試代數與顯示進度。 |
| `created_at`, `started_at`, `updated_at`, `heartbeat_at` | 可排序、逾時判定與中斷恢復。 |
| `lease_owner`, `lease_expires_at` | worker 認領租約；避免多個 worker 重複跑同一 job。 |
| `cancel_requested_at`, `error_code`, `error_summary` | 合作式取消及可安全顯示的錯誤摘要。 |
| `promotion_status`, `formal_run_id` | `READY_FOR_G1`／`MERGED` 等交接資訊；只由 G1 的結果回填，不授予 worker 寫正式庫權限。 |

另設 append-only `job_events(job_id, at, from_status, to_status, event_code)` 記錄狀態轉移。大型 JSON、ticket、逐期結果留在 `output_uri`，避免 queue DB 膨脹。

### 狀態、取消與中斷後接續

```text
queued → running → succeeded
                 ↘ failed
                 ↘ cancel_requested → canceled
queued → canceled
running 或 cancel_requested --租約逾時／程序重啟--> interrupted
interrupted → queued（核對 checkpoint 與 request hash 後 resume；否則從頭重跑同一 result_id）
```

- 取消是合作式：API 設 `cancel_requested_at`；worker 在每個 target／期別區塊邊界讀旗標，停止後提交 scratch checkpoint，回 `canceled`。不刪除部分輸出，也不將部分輸出列為成功結果。
- worker 啟動時將 heartbeat 過期的 `running` job 改為 `interrupted`；確認 checkpoint、`request_sha256`、資料指紋與 code commit 一致才續跑。任一不符就由同一 `result_id` 從頭跑並遞增 `attempt_no`，不能沿用不相符的舊結果。
- SQLite 目前為 DELETE journal。認領 job 用短 `BEGIN IMMEDIATE` 交易，更新 lease／heartbeat 後立即 commit；計算全程在交易之外。初版建議一個 worker，避免多個 writer 互相等待；不在 job DB 或正式 DB 長時間持鎖。
- Worker 的唯一結果寫入目的地是該 job 的 `_scratch`；`result_scope` 必須由 server 固定為 `experiment`，拒絕呼叫端要求 `formal` 或 `archived`。

## 5. API 與 UI

### API 變更

- 增加 `result_scope` 與 `strategy_ref` 欄位，並為每個現有 domain query 加明確 scope filter／response label。讀取端透過各自的 source adapter 查目前正式庫、scratch 實驗輸出或唯讀封存；不把結果複製進單一資料庫。未設定 scope 時維持現有 endpoint 相容行為，第一版 UI 明確傳 scope；錯誤 scope 回 422，不得 fallback 到另一個 scope。
- 增加唯讀 `GET /api/v1/jobs`、`GET /api/v1/jobs/{job_id}`、`GET /api/v1/jobs/{job_id}/events`；增加 `POST /api/v1/jobs/replay` 建立實驗工作，`POST /api/v1/jobs/{job_id}/cancel` 合作取消，`POST /api/v1/jobs/{job_id}/resume` 僅恢復 `interrupted` 工作。
- 不提供 `/promote` 或任何由 API/UI 寫正式結果的 endpoint。實驗輸出標為 `READY_FOR_G1` 後，由 Owner 手動執行 `tools/msa_merge.py --source ...`；只有 G1 成功後才將正式 run 關聯回 job。
- 封存 API 唯讀，例如 `GET /api/v1/archived-results` 或相同 query API 的 `scope=archived`；依 Owner 對封存索引的選擇實作，不新增多餘的第二套 result DB。

### UI 變更

- 在現有回放／策略結果頁加 `正式／實驗／封存` 篩選，預設 `正式`。三種 scope 使用明顯 badge；實驗項目顯示 job 狀態、資料期別、策略版本與是否 `READY_FOR_G1`；封存頁只讀，不出現取消、重算或正式化控制項。
- UI 排名一次只比較同一 scope 與同一評估條件。實驗結果不能混進正式排行榜，也不因 job 成功自動升正式。
- 若 Owner 核准 UI enqueue，重算按鈕只建立 experiment job；列表可查看進度、取消、對 interrupted job 恢復。正式化仍是 G1 CLI 流程。
- 僅調整現有頁面與 API client；不做前端 27→5 頁重構。

## 6. 可分開開 PR 的實作步驟

| PR | 交付與邊界 | 預計異動檔案 |
| --- | --- | --- |
| 1. Scope 合約與唯讀來源 adapter | 定義 scope、來源限定身份與 response contract；正式、scratch、封存都透過來源 adapter 讀取，保留現有 API 相容。 | 新增 `src/lottolab/domain/result_scope.py`、`src/lottolab/application/result_scope_queries.py`、`src/lottolab/infrastructure/persistence/result_scope_readers.py`；修改 `src/lottolab/interfaces/api/replay_backfill.py`、`t539_historical.py`、`p638_historical.py`、`app.py`、`local_app.py`；更新 `frontend/src/api/generated/openapi.d.ts`；新增 `tests/unit/test_result_scope.py`、`tests/integration/test_result_scope_api.py`。 |
| 2. Job ledger 與 API | 新增 operational-only DB 的 schema、原子認領、租約、事件、取消與 stale job 恢復；不執行回測。 | 新增 `src/lottolab/domain/jobs.py`、`src/lottolab/application/job_service.py`、`src/lottolab/infrastructure/persistence/job_schema.py`、`job_repository.py`、`src/lottolab/interfaces/api/jobs.py`、`tools/msa_jobs.py`；修改 `src/lottolab/interfaces/api/app.py`、`local_app.py` 與 DB 路徑設定；新增 `tests/unit/test_job_state_machine.py`、`tests/integration/test_jobs_api.py`。`data/jobs.sqlite3` 只在 runtime 建立，不進版控。 |
| 3. 實驗 worker、覆寫與 G1 交接 | worker 只寫單一 job 的 scratch；固定 `result_id`、revision audit、checkpoint 與 G1-ready manifest。G1 仍是唯一正式 writer。 | 新增 `src/lottolab/application/replay_job_runner.py`、`src/lottolab/infrastructure/persistence/experiment_result_store.py`、`src/lottolab/infrastructure/persistence/result_manifest.py`；修改 `src/lottolab/interfaces/api/jobs.py`、`tools/msa_merge.py`（只加入來源 manifest／result_id 驗證與正式 run 回填，所有正式寫入仍留在既有 G1 路徑）；新增 `tests/integration/test_experiment_result_overwrite.py`、`test_msa_merge_experiment_source.py`。 |
| 4. UI scope 與工作操作 | 現有結果頁可分 scope；實驗 job 可 enqueue／查看／取消／resume；不增加 UI promotion。 | 新增 `frontend/src/api/jobs.ts`；修改 `frontend/src/api/replayBackfill.ts`、`t539Historical.ts`、`p638Historical.ts`、`frontend/src/features/replay-history/ReplayHistoryPage.vue`、`frontend/src/features/replay-overview/ReplayOverviewPage.vue`、`frontend/src/features/t539-replay/T539ReplayPage.vue`、`frontend/src/features/p638-replay/P638ReplayPage.vue`、`frontend/src/features/p638-historical-replay/P638HistoricalReplayPage.vue`；新增 scope selector／job panel component 與對應 `frontend/tests/`。 |

PR 1 可先交付讀取隔離；PR 2 可獨立驗證 queue；PR 3 依 PR 2 的 job contract 執行；PR 4 依已核准的 API contract 接 UI。每個 PR 僅改其列出的程式與測試，不順手重構頁面或資料庫。

## 7. 待 Owner 決定

1. **Job DB 位置與寫入分類**
   - A. 獨立 `data/jobs.sqlite3`，只存 job metadata，登記為 operational DB。**建議**：隔離正式結果寫鎖；實作前需 Owner 核准新的 operational 寫入路徑。
   - B. 在 `lottolab_research.db` 增加 jobs table。改動較少，但 job 更新會與研究資料同檔競爭 DELETE-journal 寫鎖，且混淆工作狀態與結果資料。
   - C. 只用每個 `_scratch/<job_id>/job.json`，不設中央 SQLite queue。最符合目前 scratch 邊界，但無法可靠集中列舉、租約認領與事件查詢。

2. **UI 是否可建立實驗 job**
   - A. UI 可 enqueue／取消／恢復實驗 job，API 僅寫 job DB 與該 job scratch。**建議**：可提供重算流程，同時保持正式庫完全唯讀。
   - B. 第一階段只顯示已存在的實驗結果與 job，enqueue 僅 CLI。
   - C. UI 也能送出 G1 merge；不建議，且本提案不實作，因正式化需 Owner 在終端機確認 G1。

3. **相同 `result_id` 重跑後的舊版保留**
   - A. 覆寫 current 結果，保留 revision、hash、commit、輸出位置的 audit；完整舊 payload 依保留政策清除。**建議**：符合「同 ID 覆寫」且能追查變更。
   - B. 覆寫 current 並永久保留每份完整 payload。稽核最完整，scratch 容量增長最快。
   - C. 直接覆寫且丟棄所有舊版資訊。最省空間，但無法解釋結果何時、為何改變。

4. **封存是快照還是原庫標記**
   - A. 建唯讀快照與 manifest；保留正式來源 DB 不刪除，archive index 記來源和雜湊。**建議**：不破壞來源，且容易核對歷史版本。
   - B. 原庫加 archived flag，由 API 排除；不產生獨立快照。
   - C. 暫時只把 `legacy/`、`backups/`、`reference/` 當作檔案慣例，不提供新的 archive scope API。

5. **跨庫策略 ID 是否立即建立人工對照**
   - A. 只使用 `(source_namespace, strategy_id, strategy_version)`；不同來源預設不同策略。**建議**：符合延後主策略表收斂的決定。
   - B. 另維護可審核的 crosswalk 檔，僅記 Owner 確認的一對一等價關係。
   - C. 自動以顯示名稱或相同字串合併；不建議，可能錯把別名或不同版本當成相同策略。

## 8. 本提案刻意不涵蓋

- 前端 27→5 頁重構。
- 單一結果 DB、主策略表或全域策略 ID 收斂。
- 背景 job 直接寫正式庫、由 UI 呼叫 G1、或自動封存／刪除結果。
- 本次任何程式、測試、正式庫或 `AGENTS.md` 變更。
