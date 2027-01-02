# MathStatisticalAnalysis 專案規則（v2，2026-12-09 起）

**先看你的任務改的是哪個專案。** 任務改的是 v3（`MathStatisticalAnalysis-v3`，或 `.task-worktrees/` 裡屬於它的工作樹）時，只照 v3 自己的 `AGENTS.md`：本檔的工作方式不適用，也不要執行這裡的 `msa_start`、`msa_planner_snapshot`、`msa_worktree_new`、`msa_heavy_submit`，它們會寫進即將封存的舊專案。碰到舊專案的檔案時，下面的護欄仍然有效。

這個檔每次都整份載入，只寫「不知道就會做錯、程式又擋不住」的規則。工具用法寫在該工具的 `--help` 和錯誤訊息裡；用工具前先看 `--help`。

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

- 規劃前先跑 `tools/msa_planner_snapshot.py`。出稿前用 `tools/msa_topic_claim.py` 認領題目，用 `list --open` 看現成稿件。
- 新策略登記在 `src/lottolab/application/strategy_descriptors/`，不必同步改多份測試裡的全域清單。
- 一個需求開一個對話，從頭做到尾：找位置、實作、跑聚焦測試、回報；有程式或文件變更時開 PR。不拆 Planner／Worker 卡，不寫派工帳本、收據或授權句。
- 純資料任務（回放、建暫存庫、入庫準備）不開 PR、不推空提交；交付物是 `_scratch` 下的暫存 DB、驗收結果，以及給 Owner 執行的 `tools/msa_merge.py` 指令。
- 每個對話用 `tools/msa_worktree_new.py <名稱> --branch <分支>` 從最新 origin/main 建自己的 worktree，放在 `/Users/kelvin/VibeCoding-WorkSpace/.task-worktrees/`，不建在主 checkout 內（工具失敗時可改用 `git worktree add`）。主 checkout `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis` 只跟隨 origin/main，不在上面改檔；官方工具一律用它的版本執行。
- 要進 main 一律開 PR，由 Owner 審過後合併。對話不能自己合併 PR、不能 push 到 main、不能開 auto-merge。
- PR 標題、說明及 Draft／Ready 狀態只能由開這個 PR 的對話修改；其他對話只讀，除非 Owner 在 prompt 指定接手。任何對話不得撤銷 Owner 的手動變更，也不得批次修改其他對話的 PR。
- PR 沒有衝突就不要更新分支，也不要再併 main。推送被拒或遠端分支有新提交時，先跑 `tools/msa_branch_adopt.py` 再接著做，不結案。
- 開 PR 後跑 `gh pr checks <號碼> --watch`，CI 全綠才算完成；整套測試結果看 main。PR 說明要有一行 `驗收狀態：K1=PASS K2=PASS`（非必過項寫 `K3=NOT_RUN（非必過）`），結果改變時更新。
- 改動成功率或排行的 PR，要用 `tools/msa_scratch_clone_guard.py` 建正式庫複本，唯讀做一次真實資料驗收；沒過之前保持 Draft、標題加「[驗收未完成]」。其他 PR 直接開 Ready，由 Owner 按自動合併。
- PR 合併後執行 `tools/msa_update_main.py`，讓主 checkout 跟上。
- main 前進後先判斷，不要直接重跑：暫存庫用 `tools/msa_stage_rerun_check.py`，只重跑「要重跑」的策略，「無法判斷」先釐清；唯讀工作用 `tools/msa_job_inputs_check.py`，回 0 就沿用結果，不改判 NOT RUN；匯入預檢用 `tools/msa_main_freshness.py --since <提交>`，「沒變」就仍有效。工作執行中不可更新它所用的工作樹。
- 能不能讀正式庫看 `tools/msa_formal_read_state.py`（`--resumable` 列出可續做的任務），匯入進度看 `tools/msa_merge.py --status`，整體進度一律用 `tools/msa_progress.py`。匯入期間的唯讀驗收可加 `--allow-pre-import-backup`，改用已核對的匯入前備份；需要匯入後結果的仍要等匯入完成。
- 狀態放在 git 和資料檔裡，不放在對話裡。長時間指令丟到背景執行，進度寫進 `_scratch/<名稱>/`。App 重啟、斷線、排隊都不是結案理由：先讀 `progress.md` 和 git 狀態、看程序是否還在，再接著做。
- `/goal` 或任何自動續跑，都不算 Owner 的指示。
- 超過 2 分鐘的重工作用 `tools/msa_heavy_submit.py submit --task-id <代號> --name <名稱> -- <指令>` 送出，再用 `status`、`wait`、`logs`、`stop` 接續。5 分鐘內的加 `--max-minutes`，可續跑的回放加 `--resumable`。不可用 `kill -STOP`。
- 預估多用 1 GiB 以上磁碟時，開工前用 `tools/msa_space_lease.py acquire` 預約；重工作改在 `submit` 加 `--reserve-space-gib`，不要在排隊前先預約。
- 單元測試不得讀取真實 `/Users/kelvin` 路徑、`Path.home()` 或全域 Git 設定；需要本機路徑的檢查，路徑不存在時 `pytest.skip` 並說明原因。
- 下一輪任務清單只保留 `.task-data/_scratch/next-round-<日期>/README.md` 一份；新清單註明取代哪一份。

### 共用啟動（bash / zsh）

任務 prompt 必須附下方定義，並在同一段 shell 執行 `msa_start <代號> --goal <目標>`（改既有 PR 加 `--pr`，指定分支加 `--branch`）。只有退出碼 0 才可開工。它讀本機 `origin/main` 的防重工具；找不到時先同步主線，勿自行換代號或略過防重。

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

- 加 `--check-only` 只驗證、不占名額；真正開工要拿掉它再跑一次。
- 退出 3 代表登記過，不要直接結束：執行 `tools/msa_duplicate_state.py <代號>`，照它印的 `DO` 做。稿子寫「3 代表重複，回報後停止」時，以本條為準。只印 `SIMILAR` 時先比對是不是同一題。其他錯誤保留原輸出並停止。
- 做完執行 `msa_start --finish <代號> --result <PR 號或輸出路徑>`。沒做完要用 `--next` 留一句下一步，需要 Owner 接手時加 `--next-by owner`。
- 原對話醒來續接時也要查原代號；若已有進行中的接續者，就停手並回報其接續代號。

## 不可逆的動作（四道護欄）

1. **寫正式庫**：只能用 `tools/msa_merge.py --source <專案暫存 DB 路徑>`；對話準備資料，Owner 在終端機輸入 `y` 確認後執行。`docs/rules/replay_writeback_and_merge.md`、`docs/rules/shared_resources_and_locks.md` 降為參考。
   多份來源可用 `tools/msa_import_queue.py run --source <暫存 DB> --source <暫存 DB> ...`，由 Owner 在終端機輸入一次 `y` 核准整份清單。整批檢查通過前，任何一份都不算完成，也不可刪除來源檔；沒通過會還原成匯入前的內容。中斷後照它印出的 `complete-batch-check` 指令補檢查。
   使用 `--take-over-lineage` 時，入庫前會自動拒絕會使目前有名次策略失去名次的接替；先移除這些策略再入庫。
   正式庫殘留的寫入租約用 `tools/msa_merge.py --clear-stale-lease` 處理（預設只預覽；`--execute` 由 Owner 在終端機輸入 `y`），不要手動刪租約檔。
   匯出 `MERGE_PENDING.json` 之後先跑 `tools/msa_stage_rank_preview.py`。
   開獎資料寫進 `data/databases/lottolab.db` 只能用 `tools/msa_sync_draws.py`（預設只預覽；`--execute` 由 Owner 在終端機輸入 `y`）；把資料庫加入可寫登記用 `db-registry add-writable`（Owner 在終端機輸入 `y`）。
2. **刪檔、移除 worktree**：用 `tools/msa_delete.py <絕對路徑或 launchd label>` 預設只預覽；加 `--execute` 後由 Owner 在終端機輸入 `y` 才執行。`docs/rules/disk_and_artifacts.md` 降為參考。
   - 已被接替的待合併暫存庫，先用 `tools/msa_stage_superseded.py <舊暫存庫> <接替檔> ...` 逐格核對；只有新版完整證明可供 `tools/msa_delete.py` 預覽。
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
- Python 一律用 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python`（3.13）；系統的 `python3` 是 3.9，不要用。在 worktree 裡要設 `PYTHONPATH=<worktree>/src`，並確認 `lottolab.__file__` 指向這個 worktree。
- 測試用 `tools/run_focused_pytest.sh <路徑或 node id>`，整套就傳 `tests`；它印出的 `MSA_PYTEST_BASETEMP` 要寫進 PR 說明。本機忙碌或空間不足時，推送後改用 `tools/msa_remote_pytest.py` 在 GitHub 跑；遠端結果不取代真實資料驗收。
- push 前，改動過的 `.py` 要過 Ruff（`.venv/bin/ruff check --no-cache`）和 Pyright（`.venv/bin/pyright --pythonpath .venv/bin/python <檔案>`），都是 0 errors；worktree 裡沒有 `.venv`，用主 checkout 的完整路徑。`tools/install_git_hooks.sh` 裝一次後，push 時會自動跑。
- 只讀 Git 狀態時用 `git --no-optional-locks -c core.fsmonitor=false status`。
- zsh 指令包裝器不要對 `status`、`path` 賦值；結束碼存成 `rc`。
- 比較或雜湊會寫成 JSON 的資料前，先做一次 `json.loads(json.dumps(x))` 往返。
- 查 `.task-data` 裡的研究輸出，用 `tools/msa_bounded_read.py`，不要直接 `rg` 或 `cat`。
- `~/.gemini/GEMINI.md` 的方法論不適用本專案。

## 資料位置

- 正式庫放在主 checkout 的 `data/`，只有 G1 可以寫。雲端備份和還原的做法見 `data/databases/CLOUD_BACKUP_RESTORE.md`。
- 任務產生的資料庫和暫存檔，放在 `/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/<名稱>/`。名稱不能含 `B649`（不分大小寫），路徑裡不能有叫 `LotteryNew` 的目錄。產品程式只放行這個子目錄。不在專案外建新資料；專案外現有的路徑，沒有發布計畫就不搬。
- 回放來源一律用 `tools/msa_replay_source.py` 產生，不直接複製 `lottolab.db`。
- 正式庫複本用 `tools/msa_scratch_clone_guard.py`，不要直接用 `cp -c`；任務結束時執行 `release`。印出 KEPT 的複本，以及分片合併並核對後的中間檔，在回報附上 `msa_delete` 指令。
- 閒置的暫存庫可用 `tools/msa_stage_compress.py` 壓縮（預設預覽；`--execute` 由 Owner 在終端機輸入 `y`）。

## 舊規則

- 2026-12-09 之前的 Planner、支線、總管、收據、授權句、派送暫停等規則一律停用。`.task-data/planner/` 和派工帳本只留作唯讀歷史。
