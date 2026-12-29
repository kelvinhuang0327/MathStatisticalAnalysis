# MathStatisticalAnalysis 專案規則（v2，2026-12-09 起）

- 新策略優先登記在 `src/lottolab/application/strategy_descriptors/`，讓新增策略不必同步改多份測試中的全域清單。

## 唯一目標

- 策略好壞只看歷史回測成功率。資料要正確，每一期都不能用到未來資料，否則成功率無效。理論、模擬、CI 只能當輔助。
- 比較前先固定：彩種、評估期別、票數或成本、成功定義、比較基準。
- 結果要列出：成功期數、評估期數、缺漏、基準成功率、差值。
- 只跑短期或中期時要標明範圍，不能宣稱全期都有優勢。沒有增益也要寫回正式回測庫。
- 排行分兩欄：
  - **結構增益**：這組票的精確期望命中率，減去隨機選票的期望命中率。
  - **預測增益**：實際命中率，減去這組票自己的精確期望命中率。
  - 先做大樂透。其他彩種補上精確期望之前，照舊顯示「成功率 vs 基準」。
- 研究做完的定義：標準回測已併入正式庫、已登記 `replay_strategy_inventory`、UI 上可以和其他策略比對。
- 原始程式對票結論集中記錄於 `config/strategy_source_parity.json`；新結論必須寫入此清單。

## 工作方式

- 規劃前先執行 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python -B /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/tools/msa_planner_snapshot.py`。
- 規劃出稿前先用 `tools/msa_topic_claim.py` 原子認領題目；認領會比對近似目標、執行中登記與 PR／前一棒重疊，不必讀完整份 README。
- 出稿前用 `tools/msa_topic_claim.py list --open` 查看現成稿件。
- 新策略優先用 `src/lottolab/application/strategy_descriptors/` 登記。
- 一個需求開一個對話，從頭做到尾：找位置、實作、跑聚焦測試、回報；有程式或文件變更時開 PR。未完成結案要用 `--next` 留一句下一步；需要 Owner 接手時加 `--next-by owner`。不拆 Planner／Worker 卡，不寫派工帳本、收據或授權句。工具自動產生的唯讀彙整頁不算派工帳本，不得手動填寫。
- 純資料任務（回放、建暫存庫、入庫準備）不開 PR、不推空提交；交付物是 .task-data/_scratch 下的暫存 DB、驗收結果，以及給 Owner 執行的 tools/msa_merge.py 指令。
- 新 worktree 一律建在主 checkout 外的 `/Users/kelvin/VibeCoding-WorkSpace/.task-worktrees/<名稱>`。主 checkout 內已有 102 個（`.task-worktrees` 47、`.task-data` 35、`.worktrees` 11、`.claude` 5、`.fable` 2、`build` 2），不得增加；既有 worktree 只能用 `tools/msa_delete.py` 處理。
- 建新 worktree 使用 `tools/msa_worktree_new.py <名稱> --branch <分支>`（需要 detached 時用 `--detach`）；工具失敗時可改用 `git worktree add`。
- 每個對話在自己的 worktree 與分支上工作，從最新的 origin/main 開出來。主 checkout `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis` 只跟隨 origin/main，不在上面改檔。
- 官方工具一律用主 checkout 的版本執行。
- 正式匯入預檢的相依檔若經 `tools/msa_main_freshness.py --since <提交>` 回報「沒變」，即使 main 前進，預檢仍有效，不必只因 main 前進重跑。
- 匯入期間的唯讀驗收可在 `msa_scratch_clone_guard.py` 的 `clone`、`check` 或 `msa_acceptance_on_clone.py` 加上 `--allow-pre-import-backup`，使用已核對的匯入前備份；需要匯入後結果的工作仍要等匯入完成。
- 查匯入進度用 `tools/msa_merge.py --status`。
- 查現在能否唯讀正式回測庫用 `.venv/bin/python -B tools/msa_formal_read_state.py`；列出匯入等待後可接續任務用 `--resumable`。
- 要進 main 一律開 PR，由 Owner 審過後合併。對話不能自己合併 PR、不能 push 到 main、不能開 auto-merge。
- PR 沒有衝突就不要更新分支，也不要再併 main；每次更新都會讓進行中的 CI 作廢。
- 推送被拒或遠端 PR 分支有新提交時，先跑 `tools/msa_branch_adopt.py`；只有 main 合併就接上續做，不結案、不等 Owner。
- PR 標題、說明及 Draft／Ready 狀態只能由開這個 PR 的對話修改；其他對話只讀，除非 Owner 在 prompt 指定接手。任何對話不得撤銷 Owner 的手動變更，也不得批次修改其他對話的 PR。
- PR 合併後執行 tools/msa_update_main.py 讓主 checkout 跟上；沒有新提交時顯示「已是最新」並退出 0；需要確認時先送通知，只在互動終端詢問，預設最多等 10 分鐘（可用 --confirmation-timeout-seconds 調整），逾時等同拒絕；更新只會被實際使用本次變更檔案或無法判斷來源的程序擋下，僅使用虛擬環境或路徑的程序不擋。
- main 更新後，以現存小型暫存庫和 tools/msa_scratch_clone_guard.py 建立的唯讀正式庫複本執行一次 .venv/bin/python -B tools/msa_main_smoke.py --stage-db <暫存庫> --ranking-db <唯讀複本>；首次由 Owner 確認基準時加 --accept-current-baseline <說明>，後續只有「正常」代表快檢通過。
- PR 合併後執行 tools/msa_update_main.py 讓主 checkout 跟上；沒有新提交時顯示「已是最新」並退出 0；需要確認時先送通知，只在互動終端詢問，預設最多等 10 分鐘（可用 --confirmation-timeout-seconds 調整），逾時等同拒絕；更新只會被實際使用本次變更檔案或無法判斷來源的程序擋下，僅使用虛擬環境或路徑的程序不擋。Owner 要同時清掉已合併的工作樹時加 `--remove-merged`：更新後（沒有新提交時也會做）用 msa_delete 的安全判斷列出一次最多 25 棵（`--remove-limit` 可調），在互動終端輸入 `y` 才移除；非互動執行時忽略這個選項。
- main 更新後先用 `tools/msa_stage_rerun_check.py` 檢查暫存庫；只重跑判定「要重跑」的策略，「無法判斷」先釐清原因。
- 唯讀工作綁定某個提交；main 前進後先跑 `tools/msa_job_inputs_check.py`，回 0 就沿用結果，不重排，也不改判 NOT RUN。工作執行中不可更新它所用的工作樹。
- 狀態放在 git 和資料檔裡，不放在對話裡。長時間指令丟到背景執行，進度寫進 `.task-data/_scratch/<名稱>/`。對話斷了，新對話照紀錄接著做。
- 回報進度一律執行 `.venv/bin/python -B tools/msa_progress.py`；需要機器可讀格式時加 `--json`。
- App 重啟或回合中斷後自動續接不算停止；先讀 `progress.md` 與 git 狀態、看程序是否還在，再接著做，排隊也不是結案理由。續接後 30 分鐘內的未完成結案只有兩個出口：`--reason` 寫明 Owner 要求停止，或下一步只有 Owner 能做（`--reason` 加 `--next-by owner`，`--next` 寫出 Owner 要做的動作）。
- 超過 2 分鐘的重工作用 `tools/msa_heavy_submit.py submit --task-id <任務代號> --name <工作名稱> -- <指令>` 送出（launchd 一次性工作，App 被強制結束仍會跑完、排隊號碼不變），之後用 `status`、`wait`、`logs`、`stop` 加同樣兩個參數接續；重開機後第一次執行 `submit`、`status` 或 `wait` 時，從未開始的工作按提交順序用原名稱恢復，已開始且標記 `--resumable` 的工作沿用續跑方式恢復，其他已開始的工作維持 `disappeared` 且不自動重跑。只傳 `PATH`、`PYTHONPATH` 和用 `--env <名稱>` 列出的變數。送出前可加 `--require-free-gib`、`--require-main-current`、`--require-job-success TASK_ID/NAME`、`--require-job-finished TASK_ID/NAME`、重複的 `--require-file PATH` 或唯讀 `--require-check '指令'`；條件不合預設不入隊，加 `--wait-for-conditions` 才保留原票號等候，總等候時間可用 `--condition-timeout-minutes` 設定。自訂檢查退出 78 表示條件不可能成立，佇列會立即結束；退出 1 仍表示尚未成立。
- 5 分鐘內的檢查用 `--max-minutes`；可續跑的回放用 `--resumable`；不可用 `kill -STOP`。
- 本機非 CI 的聚焦 pytest、`msa_merge --check`、`msa_stage_rank_preview` 與 replay-backfill 回放會自動共用 heavy-slot 隊列；使用電池且低於 40% 時，新的重工作等接上電源再開始。可用記憶體低於 20% 時，隊伍內沒有其他重工作才放行 1 個，低於 10% 不放行新的（已在跑的不停；沒有 `--wait-forever` 時因記憶體等超過 2 小時回傳 75；紀錄在隊伍資料夾的 `memory-events.jsonl`）。
- 預估會多用 1 GiB 以上磁碟的任務，開工前執行 `tools/msa_space_lease.py acquire --code <代號> --need-gib <估計值>`；代號用 `msa_start` 登記的完整代號。並以可重複的 `--path <絕對路徑>` 列出本任務會寫入的資料夾；長時間步驟每 10 分鐘執行一次 `check --code <代號>`；只有最晚預約的任務因空間超額退出 5；check 退出 5 或 acquire 退出 4 時，先停止新增寫入並用 `wait --code <代號>` 等待，逾時退出 4 後再結案；任務自身超量退出 5 時立即停止並 release。只由 `tools/msa_heavy_submit.py` 重工作寫入的空間，改在 `submit` 時加 `--reserve-space-gib <估計值>` 與可重複的 `--reserve-space-path <絕對路徑>`，不要在排隊前先預約（排隊期間不佔空間，拿到名額、條件都成立、真正要開始時才預約；預約不到就讓位並保留排隊順序；工作結束、失敗、被停止、程序消失或重開機都會釋放）。
- `/goal` 或任何自動續跑，都不算 Owner 的指示。
- 有程式或文件變更的任務開 PR 後執行 `gh pr checks <號碼> --watch`；CI 全綠才算完成。只有改動成功率或排行、且真實資料驗收未過的 PR 保持 Draft，標題加上「[驗收未完成]」；其他 PR 直接開成 Ready、不加標記，由 Owner 按自動合併。
- PR 綠燈代表受影響的測試通過；整套測試結果看 main。
- 開 PR 時必須在說明加入 `驗收狀態：K1=PASS K2=PASS` 格式的驗收狀態行；驗收結果改變時更新該行，非必過項可標為 `K3=NOT_RUN（非必過）`。
- 單元測試不得讀取真實 `/Users/kelvin` 路徑、`Path.home()` 或全域 Git 設定；需要本機路徑的檢查，路徑不存在時 `pytest.skip` 並說明原因。
- 任務 prompt 必須附下方的 `msa_start` 定義並在同一段 shell 執行 `msa_start <代號>`。改既有 PR 加 `--pr <號碼>`，指定分支加 `--branch <分支>`，一律加 `--goal <目標>`（大小寫、空白、底線視為相同）。只有退出碼 0 才可開工，3 代表這個任務登記過，處理方式見下一條，其餘錯誤保留原輸出並停止。尚未開始工作的任務可用 `--release <代號>` 釋放；已開始工作的任務以新代號加 `--continue-of <原代號>` 續接。完成交付後執行 `msa_start --finish <代號> --result <PR 號或輸出路徑>`；`--continue-of` 只在原任務閒置 30 分鐘以上時通過。
- `msa_start` 退出 3 時不要直接結束，先執行 `.venv/bin/python -B tools/msa_duplicate_state.py <代號或它印出的路徑>`，照 `DO` 處理：已完成就回報既有結果；有其他對話在做就不重做；中斷或未完成就用 `COMMAND` 登記接續，從原工作樹、分支與 `progress.md` 停下的地方做完；剛停下就等 `RETRY_AFTER_MINUTES` 後再查一次。稿子只寫「3 代表重複，回報後停止」時，以本條為準。只印 `SIMILAR` 代表目標文字相近，先比對是不是同一題；不是就加 `--distinct-from <原目標>` 重新登記。
- 原對話醒來續接時也要查原代號；若已有進行中的接續者，就停手並回報其接續代號。
- 下一輪任務清單只保留 `.task-data/_scratch/next-round-<日期>/README.md` 一份；新清單註明取代哪一份。
- 改動成功率或排行的 PR，須使用 `tools/msa_scratch_clone_guard.py` 建立正式庫 APFS 複本，唯讀執行一次真實資料驗收。

### 共用啟動（bash / zsh）

從主庫的本機 `origin/main` 取出已合併的防重工具，避免舊 checkout 缺檔。沿用既有防重目錄，不依賴任務工作樹。若找不到 Git 物件，先由一個對話核對並同步主線，勿自行換代號或略過防重。

```bash
msa_start() (
    cd -P /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/tools || exit 1
    unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE
    local guard common
    common=$(git rev-parse --path-format=absolute --git-common-dir) || exit 1
    if [[ "$common" != "${PWD%/tools}/.git" || -n "${MSA_RUN_GUARD_ROOT+x}" ]]; then
        echo 'Wrong main checkout or guard root override' >&2
        exit 1
    fi
    guard=$(git --no-replace-objects cat-file blob refs/remotes/origin/main:tools/msa_run_guard.py) || exit 1
    [[ -n "$guard" ]] || { echo 'Empty guard in origin/main' >&2; exit 1; }
    ../.venv/bin/python -IB - "$@" <<< "$guard"
)
```

派送前可加 `--check-only` 驗證參數與衝突，不占名額。真正開工必須移除該選項再執行一次。

## 不可逆的動作（四道護欄）

1. **寫正式庫**：只能用 `tools/msa_merge.py --source <專案暫存 DB 路徑>`；對話準備資料，Owner 在終端機輸入 `y` 確認後執行。`docs/rules/replay_writeback_and_merge.md`、`docs/rules/shared_resources_and_locks.md` 降為參考。
   多份來源可用 `tools/msa_import_queue.py run --source <暫存 DB> --source <暫存 DB> ...` 列出清單，由 Owner 在終端機輸入一次 `y` 核准清單上的各份匯入及列出的舊備份清除。每份仍分別預覽、備份、寫入、逐列核對、核對列數、檢查新增列外鍵與記錄前後 SHA-256；整庫的 `PRAGMA foreign_key_check` 與 `PRAGMA integrity_check` 改為整批最後執行一次。整批檢查通過前，任何一份都不標示「完成」（狀態為「已寫入，待整批檢查」），並多保留一份整批開始前的備份、所有來源暫存庫與 `MERGE_PENDING.json`。整批檢查通過後才標示完成、刪除來源檔並呼叫 `tools/msa_backup_retention.py` 清除舊備份，只保留最新一份備份；未通過則把正式庫還原為整批開始前的內容（SHA-256 相同）且保留所有來源檔。若中斷後處於「待整批檢查」，任何新匯入一律拒絕並印出唯一的 `tools/msa_import_queue.py complete-batch-check` 補檢查指令。單檔匯入與 `tools/msa_merge.py --source` 不變。
   使用 `--take-over-lineage` 時，入庫前會自動拒絕會使目前有名次策略失去名次的接替；先移除這些策略再入庫。
   正式庫殘留的寫入租約用 `tools/msa_merge.py --clear-stale-lease` 處理（預設只預覽；`--execute` 由 Owner 在終端機輸入 `y`），不要手動刪租約檔。
   匯出 `MERGE_PENDING.json` 之後先跑 `tools/msa_stage_rank_preview.py`。
   開獎資料寫進 `data/databases/lottolab.db` 只能用 `tools/msa_sync_draws.py`（預設只預覽；`--execute` 由 Owner 在終端機輸入 `y`）；把資料庫加入可寫登記用 `db-registry add-writable`（Owner 在終端機輸入 `y`）。
2. **刪檔、移除 worktree**：用 `tools/msa_delete.py <絕對路徑或 launchd label>` 預設只預覽；加 `--execute` 後由 Owner 在終端機輸入 `y` 才執行。`docs/rules/disk_and_artifacts.md` 降為參考。
   - 已被接替的待合併暫存庫，先用 `tools/msa_stage_superseded.py <舊暫存庫> <接替檔> [其他接替檔 ...]` 逐格核對。資料集、彩種、策略、期號、日期、狀態、重試次數與票面都必須相同；相同 `cell_identity` 還必須有逐位元組相同的 `payload_json` 和相同的資料庫 `result_identity`。不同 `cell_identity` 時，解析 payload 後只容許 `cell_identity`、`result_identity`、`execution_version`、`engine_version` 四個身分鍵不同，其餘鍵及票面都必須相同。工具輸出兩條 payload 規則各涵蓋幾格，只有新版完整證明可供 `tools/msa_delete.py` 預覽；舊版證明無效，純檔案預覽模式維持原有封鎖。
   - 有未提交或未推送改動的 worktree，用 `tools/msa_worktree_salvage.py` 先保存再移除（預設預覽；`--execute` 由 Owner 在終端機輸入 `y`）。
   - 以下路徑一律不動：正式排程 launchd `com.lottolab.b649-goalc-r1` 和它的 worktree `B649_PRODUCTION_56c9715c…`、`~/Library/Application Support/LottoLab/`、`/Users/kelvin/VibeCoding-WorkSpace/.task-data/*_OPERATIONAL_PREDICTION_LOOP_R1/`、產品程式有引用的專案外路徑、`data/` 和所有備份。例外：msa_merge 寫入前建立的 APFS clone 備份只保留最新一份，較舊的用 tools/msa_backup_retention.py（預設預覽；--execute 由 Owner 在終端機輸入 y）處理。
   - 窄例外：`data/databases/legacy/`、`imported/`、`backups/` 中，本機 SHA-256 等於雲端 SHA256SUMS、雲端物件大小／雜湊相符、無引用且未被開啟的檔，可用 `tools/msa_cloud_verified_delete.py`（預設預覽；`--execute` 由 Owner 在終端機輸入 `y`）移到 Trash；msa_merge 最新 clone 與其他 `data/` 路徑照舊不動。
   - 窄例外：`tools/msa_scratch_clone_guard.py release` 可刪除它自己建立、檔頭版本未變、沒有人開啟的 `_scratch` 複本。
   - 主 checkout 不准執行 `git clean -x` 或 `git clean -X`。
3. **實驗與正式分開**：實驗結果和正式結果分開存放、分開顯示。同一個策略重跑時，用同一個識別碼覆寫。這道護欄生效之前，實驗結果只寫進 `_scratch`。
4. **封存保留期**：
   - 實驗模式讀不到目前挑選期終點之後的期號。設定中的 `deferred_selection_draw_ids` 是本輪保留期之後、切換日之前的空窗；本輪實驗仍不可讀，下次換新時併入挑選期，永遠不列為保留期。
   - 只有晉升指令 `tools/msa_promote.py` 能讀保留期，開獎由指令自己從正式庫讀並比對釘死的雜湊。每核對一次 k 就加 1，所有 worktree 共用主 checkout 的 `data/holdout_promotion.jsonl`；k 到 10 就要換新。每次門檻固定為單尾 p < 0.005（0.05 / 10），10 次合計誤判不超過 5%。
   - 晉升只核對在看見任何保留期結果前一起固定的完整 100 期票組，結果標明「凍結版」；逐期 walk-forward 是分開的評估，不能替代凍結版保留期核對。
   - 前瞻追蹤只認開獎前就寫好的預測，或是固定在某個 commit、參數、種子後重跑的結果；目前只報描述統計，不做有效性檢定或通過判定，也不能因反覆查看排行宣稱策略有效。
   - 切換日之前就有的策略，只看切換日之後的前瞻追蹤。

## 環境

- 未經 Owner 明示，不得修改測試釘住的凍結基準雜湊、挑選期終點、保留期邊界、統計門檻或安全護欄；測試失敗時修程式，不改這些斷言。
- Python 一律用 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python`（3.13）。系統的 `python3` 是 3.9，不要用。
- zsh 指令包裝器不要對 `status`、`path` 賦值；結束碼存成 `rc`。
- 只讀 Git 狀態時用 `git --no-optional-locks -c core.fsmonitor=false status`。
- 比較或雜湊會寫成 JSON 的資料前，先做一次 `json.loads(json.dumps(x))` 往返。
- `~/.gemini/GEMINI.md` 的方法論不適用本專案。
- 查 `.task-data` 裡的研究輸出，用 `tools/msa_bounded_read.py`，不要直接 `rg` 或 `cat`。
- 在 worktree 裡要設 `PYTHONPATH=<worktree>/src`，並確認 `lottolab.__file__` 指向這個 worktree。
- 測試用 `tools/run_focused_pytest.sh <路徑或 node id>`，整套就傳 `tests`。
  - 只能加 `-x`、`-q`、`-qq`、`-v`、`-vv`、`-k`、`-m` 這幾個選項。
  - 聚焦測試啟動會在 5 秒內清理 `$TMPDIR` 第一層符合格式、超過 24 小時未修改且無使用中的舊暫存；可用 `tools/msa_pytest_temp_cleanup.py --preview` 唯讀預覽。
  - 它印出的 `MSA_PYTEST_BASETEMP` 要寫進 PR 說明。
  - 本機空間不足或忙碌時，可在主 checkout 用 `.venv/bin/python -B tools/msa_remote_pytest.py --records-dir <絕對路徑> [允許選項] tests/...` 在 GitHub 跑聚焦測試；必須是乾淨且已推送的目前 HEAD，並用 `--resume <執行編號>` 接續，遠端結果不取代真實資料驗收。
  - 暫時例外：有 3 個測試修好之前，pytest 的暫存目錄留在系統暫存區。
- Ruff 用 `.venv/bin/ruff check --no-cache`。
- push 之前，對改動過的 `.py` 檔跑 Pyright。CI 用 strict 模式，涵蓋 `src`、`tests`、`tools`；worktree 裡沒有 `.venv`，所以要加 `--pythonpath`：`/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/pyright --pythonpath /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python <改動的檔案>`。結果必須是 0 errors 才能 push。
- 用 `tools/install_git_hooks.sh` 安裝一次後，push 時會自動跑 ruff＋pyright。

## 資料位置

- 正式庫放在主 checkout 的 `data/`，只有 G1 可以寫。雲端備份和還原的做法見 `data/databases/CLOUD_BACKUP_RESTORE.md`。
- 閒置暫存 SQLite 庫可先用 `tools/msa_stage_compress.py` 預覽，再以 `--execute` 和終端機輸入 `y` 壓縮；以可寫方式改動已壓縮檔時，系統會把整個檔案還原成原本大小。lsof 只檢查目前使用者；root 的備份與索引唯讀程序不阻擋，唯讀 handle 可繼續讀取原 inode。
- 任務產生的資料庫和暫存檔，放在 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/<名稱>/`。名稱不能含 `B649`（不分大小寫），路徑裡不能有叫 `LotteryNew` 的目錄。產品程式只放行這個子目錄。
- 回放來源一律用 `tools/msa_replay_source.py` 產生，不直接複製 `lottolab.db`。
- 正式庫複本使用 `tools/msa_scratch_clone_guard.py`（同程序用臨時類別，跨程序用 `clone --holder <代號>`），不要直接用 `cp -c`；任務結束時執行 `release`，工具會直接清掉自己建立、內容未改、沒有人開啟的複本；印出 KEPT 的才在回報附上 `msa_delete` 指令。分片合併並逐列核對後，中間檔也要在回報附上 `msa_delete` 指令。
- 不在專案外建新資料。專案外現有的路徑，沒有發布計畫就不搬。

## 舊規則

- 2026-12-09 之前的 Planner、支線、總管、收據、授權句、派送暫停等規則一律停用。`.task-data/planner/` 和派工帳本只留作唯讀歷史。
