# 正式庫「NO_EXPLICIT_LINEAGE」cohort 是什麼、哪些該進排行（LIN1，R1）

日期：2026-12-25。程式引用以 origin/main `96d1487c` 為準。雲端沒有正式回放庫，下文的數字來自 Owner 12-25 在 Mac 貼出的 `msa_chain_summary.py` 結果（正式庫 SHA `c760d8a8…`，與 12-24 備份相同）、已合併 PR 與已提交的登記檔。**確定** = 程式或已提交檔案直接可證；**推論** = 由數字或時間序推得，需新唯讀指令的輸出才能逐組確認。

## 1. 判定規則（檔案:行號）

cohort = `(lottery_type, strategy_id, strategy_version)`，`replay_backfill_cells` 裡出現過的每個組合都算一個；它的 `execution_version` 可有多個。

| # | 規則 | 位置 |
|---|---|---|
| R1 | cohort 在 `replay_backfill_execution_lineage` **沒有任何一筆決定** → `NO_EXPLICIT_LINEAGE` | `src/lottolab/infrastructure/persistence/replay_backfill_lineage.py:510-512` |
| R2 | 決定欄位不合法（種類、版本、actor、basis、locator 為空，或 `source_sha256` 不是 64 位小寫十六進位） → `INVALID_LINEAGE_EVIDENCE` | 同檔 `:514-542` |
| R3 | 退役邊的替代值不是 `retired-before-terminal:<自己>` 或重複退役 → `INVALID_RETIREMENT_EDGE` | `:555-569` |
| R4 | 鏈上 ACTIVATE 不是剛好一筆 → `NO_ACTIVATION_ROOT`／`MULTIPLE_ACTIVATION_ROOTS` | `:571-578` |
| R5 | 分叉或匯流 → `BRANCHED_OR_MERGED_LINEAGE`；根有前任 → `ACTIVATION_ROOT_HAS_PREDECESSOR` | `:580-595` |
| R6 | 環 → `LINEAGE_CYCLE`；有不連通節點 → `DISCONNECTED_LINEAGE_COMPONENT` | `:597-619` |
| R7 | 被退役的版本又在鏈上 → `RETIRED_EXECUTION_IN_CHAIN` | `:620-621` |
| R8 | 庫裡看得到的版本不全在「鏈 ∪ 退役」裡 → `OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN` | `:622-623` |
| R9 | 其餘 → `RESOLVED`，有效版本 = 鏈尾 | `:625-636` |
| R10 | 排行只讀 RESOLVED cohort 的有效版本；其他 cohort 的格子帶 `lineage_withheld_reason`，成功率清成 null，排除類別 `SOURCE_UNKNOWN` | `src/lottolab/application/replay_official_ranking.py:1700-1712`、`:1228-1236`、`:1579-1587` |
| R11 | 摘要的 resolved = R9 的數量；ambig = 其餘；multi = 看得到 >1 個版本；retired = 替代值以 `retired-before-terminal:` 開頭的**邊數**（不是 cohort 數） | `tools/msa_chain_summary.py:197-200, 205-213`（main 版行號） |

`--activate-single-version-cohorts`（`tools/msa_merge.py:2009-2069` 預覽；選擇期上限 `:2045-2048`；寫入要 `y`，`:2086`）用 `plan_single_version_activations`（`tools/msa_merge_lineage_decisions.py:123-229`）。逐 cohort 依序判：

| 結果 | 條件 | 位置 |
|---|---|---|
| `MULTI_VERSION`（不啟用） | 版本 >1 | `:177-180` |
| `SKIPPED EXISTING_LINEAGE_DECISION` | 已有任一決定 | `:181-183` |
| `SKIPPED NO_EXECUTION_VERSION` | 沒有版本（實務上不會發生） | `:184-186` |
| `SKIPPED NO_EXPERIMENT_BOUNDARY` | 該彩種沒有挑選期終點 | `:188-192` |
| `SKIPPED NO_MATCHING_RUN_MANIFEST` | 找不到「宣告這個 cohort+版本、有連到它的格子、且 manifest 的 `target_draw_ids`／`targets`／`source_targets` 全部 ≤ 挑選期終點」的 run；判斷在 SQLite 內做（`:54-76, 144-171`），越界的 manifest 不回到 Python | `:195-208` |
| `ACTIVATE` | 其餘：寫一筆 ACTIVATE，證據是該 run 的 manifest 原文與 SHA-256 | `:210-228, 261-281` |

多版本 cohort 走 `--chain-multi-version-cohorts --terminal-evidence-only`：沒決定的多版本 cohort 都進範圍（`tools/msa_merge_lineage_terminal.py:193-199`）；終端版本要有完整且整個 run 都在挑選期內的 manifest（`:278-291`；整個 run 只要有一格越界就整個不算，`tools/msa_merge_lineage_chain.py:150-188`）；較舊版本只要有任何 run（`:252-272`，否則 `EXECUTION_VERSION_WITHOUT_RUN`），以身分證據退役。

**合成資料重現**：用固定種子 `random.Random(20261225).sample(R1..R14, 3)` 抽到 R7、R12（= 上表 NO_EXPERIMENT_BOUNDARY）、R2，三條都在合成資料重現（`RETIRED_EXECUTION_IN_CHAIN`、`NO_EXPERIMENT_BOUNDARY`、`INVALID_LINEAGE_EVIDENCE`）。另外新測試 `tests/unit/test_msa_chain_summary_ambiguous.py` 重現 R1、R4、R8、MULTI_VERSION、EXISTING_LINEAGE_DECISION、NO_MATCHING_RUN_MANIFEST（越界 manifest 與沒有 run 兩種）與 ACTIVATE。

## 2. 這 1,064 + 47 是什麼

**不是**「已匯入、可直接啟用卻沒啟用」的單版本 cohort。主因是舊 run 跑進保留期。

依據（確定）：
- 12-15 Owner 在 Mac 貼的單版本預覽：`NO_MATCHING_RUN_MANIFEST` 1,116 = 大樂透 1,069 + 47 個 `power_biglotto_*`；同日 Owner 查 runs 表確認原因：舊版本有 manifest，但 run 跑到保留期（539 舊 run 到 115000202、威力彩到 115000061，大樂透多數到 115000099–115000111；挑選期終點分別是 115000102、114000065、115000011，`config/holdout_boundaries.json`）。這是保留期護欄的預期行為。大樂透同時有 116 個多版本 cohort 因同因無法串接。1,069 + 116 = 1,185，就是「12-15 的 1,185 組大樂透舊策略」。
- PR #1013（12-23，正式庫 APFS 全驗證複本）：單版本規劃 14 個候選、230 個多版本、1,330 個略過，合計 1,574 cohort；12-25 三彩種 cohort 合計 1,381 + 100 + 93 = 1,574，多版本 145 + 62 + 23 = 230，兩天一樣。

### 2.1 威力彩 47（強推論：就是 WAVE3–6 的 47 個移植策略的舊匯入結果）

- 確定：`powerlotto_wave3..6` 共 9 + 18 + 11 + 9 = 47 個策略；其中 45 個在 `config/outside_denominator_classification.json` 列為「威力彩匯入歷史結果」（匯入結果尚未接上現行回放綁定，PBG1），另 2 個 `power_biglotto_random_*` 是隨機對照。12-15 預覽的 47 個 `power_biglotto_*` 是 `NO_MATCHING_RUN_MANIFEST`。威力彩 93 = 已解決 46 + 47。
- 確定：#1057（PBG1，12-24 合併）只改登記與程式，不寫正式庫。它的 stage `pbg1-power-ported-47-ranked-20261224/full-stage.sqlite3` 有 144,807 格 = 79 cohort × 1,833 期（47 原策略 + 32 個 `_layout` 結構版），最大期號 114000065。
- 推論：PBG1 stage **尚未入庫**。理由：入庫會多 32 個 `_layout` cohort，但 12-23 到 12-25 cohort 總數沒變；最後一筆寫入是 l8g5（大樂透），uni5 沒寫入。
- 結論：只做「單版本啟用預覽」解決不了這 47 個，預覽會照樣把它們列成 `SKIPPED NO_MATCHING_RUN_MANIFEST`。要先匯入 PBG1 stage。匯入後，47 個原策略若出現新的 execution_version，會變成「多版本、無決定」，要用 terminal-evidence 串接；32 個新 `_layout` 是單版本、在挑選期內，可在匯入時用 `--and-activate-single-version-cohorts` 一起啟用。若新舊 execution_version 相同，仍是單版本，啟用預覽會直接給出 ACTIVATE。實際走哪條，以 `msa_merge --check` 與匯入後的預覽為準。

### 2.2 大樂透 1,064（推論，附算術）

| 類別 | 估計數 | 該進排行？ | 依據 |
|---|---:|---|---|
| A. K30 隨機種子對照 `research_biglotto__k30_histseed_638ed055b80ff5e5_0000…0999` | ≈1,000 | **不應**：隨機對照，而且 seed 0001–0999 的窗是 115000057–115000106，全在保留期內 | `src/lottolab/application/replay_strategy_inventory.py:1945-1990`（1,200 筆 stage 紀錄、1,000 個 ID）、`config/holdout_legacy_strategies.json`（12-09 切換前的大樂透 1,356 個 ID，其中 1,000 個是 histseed）、`tools/msa_outside_denominator.py:66-70` 把它們歸「隨機對照」 |
| B. 舊匯入的單版本、run 跑進保留期，登記上可執行（`EXECUTABLE`） | 數十（≈1,064−1,000 再扣 C） | **應**：要重跑到 115000011 | 12-15 查詢；登記可執行，可確定性重跑 |
| B'. 同上，但登記不可執行（`B649_RESEARCH_CATALOG` 的 `legacy-source-*` 版本、`REPLAY_BACKFILL_IMPORTED_RESULT`、因果被拒） | 未知 | **不應**：無法重跑或用到未來資料 | `replay_strategy_inventory.py:1442-1447`（CAUSALITY_REJECTED）；#971 的 2 個用到未來資料的策略在正式庫是 0 格 |
| C. 多版本、無決定 | 未知 | 終端版本在挑選期內的**應**排名（用 terminal-evidence 串接）；終端也越界的併入 B／B' | `msa_merge_lineage_terminal.py:278-291` |
| D. 1 個 `OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN` | 1 | **應**：已有鏈，後來又匯入了新版本 | 用 `--extend-existing-chains` 預覽 |

算術（推論）：如果 1,000 個 histseed 都在正式庫裡，大樂透 1,381 − 1,000 = 381 個「真策略」cohort，其中已解決 316，未解決約 65（= B + B' + C + D）。要取得逐組名單，請在 Mac 跑新的唯讀清單（第 3 節）。

已入庫的批次：
- l8g5（MERGE_CHANGELOG entry 23）：40 個大樂透 cohort 從 750 期補到全歷史，其中 14 個也在 BL77 v2 的 73 個原策略裡。
- BL77 v2（149 個策略，挑選期內 96000001–115000011，`execution_version bcfb03e3…`）：未入庫。它的 73 個原策略多半就是 B／C 的一部分。另外 14 個已由 l8g5 處理，入庫時要看 `WOULD_HOLD`。
- uni5「43」：沒寫入，內容不明。

### 2.3 今彩539

100/100 已解決，沒有待處理項。

## 3. 新的唯讀清單

`tools/msa_chain_summary.py --list-ambiguous <TSV>` 預設列出三彩種，每個未解決 cohort 一列，欄位如下：

- `lottery_type, strategy_id, strategy_version`
- `execution_version_count, execution_versions`
- `lineage_reason`（R1–R8）
- `activation_plan`（與 `msa_merge --activate-single-version-cohorts` 預覽同一個規劃器、同一組挑選期上限：`ACTIVATE`／`MULTI_VERSION`／`SKIPPED:<原因>`）
- `registry`（`EXECUTABLE/<來源>`、`UNAVAILABLE/<來源>`、`NOT_REGISTERED`）
- `next_step`（只是建議，不改任何判定）：
  - `PREVIEW_ACTIVATE_SINGLE_VERSION`
  - `PREVIEW_CHAIN_MULTI_VERSION_TERMINAL_EVIDENCE`
  - `NEEDS_IN_WINDOW_REPLAY`
  - `NOT_REPLAYABLE_KEEP_WITHHELD`
  - `PREVIEW_EXTEND_EXISTING_CHAINS`
  - `INSPECT_*`

這個指令以 SQLite `mode=ro` 加 `query_only` 開庫，不讀期號、票、開獎或分數，不寫證據檔。終端最多印 60 行分組計數。

## 4. 完成度項目「正式排行有命中率（15%）」的分母

| 彩種 | 算法 A：resolved / 全部 cohort | 算法 B：應排名中已排名 / 應排名（推論分母） |
|---|---|---|
| 大樂透 | 316 / 1,381 = 22.9% | 316 / 381 = 82.9%（扣掉 ≈1,000 個 histseed） |
| 今彩539 | 100 / 100 = 100% | 100 / 100 = 100% |
| 威力彩 | 46 / 93 = 49.5% | 46 / 93 = 49.5%（47 個 PBG1 都應排名）；PBG1 入庫並串接後約 92 / 93（`zone_momentum_1bet` 缺 706 格，沒有全期名次） |
| 合計 | 462 / 1,574 = 29.4% | 462 / 574 = 80.5% |

- 「已排名」這裡用 RESOLVED 計，是上限：還要 manifest 範圍與資格檢查都過（`replay_official_ranking.py:1228-1236`）。官方的登記分母口徑是 `tools/msa_inventory_ranking_coverage.py`：12-22 是 411/501 = 82.0%（#971），12-24 分母是 557（#1036），之後的分子要 Owner 重跑才知道。
- 對 90% 的影響：本項權重 15%。若照 90% 算，貢獻 13.5 分。用算法 A 合計 29.4%，只剩 4.4 分（−9.1）；三彩種平均 57.5%，是 8.6 分（−4.9）。用算法 B 合計 80.5%，是 12.1 分（−1.4）。大樂透 316/1,381 只在「把隨機對照也算進分母」時才會把本項拉低到三成以下。建議用算法 B，並在 `--list-ambiguous` 輸出出來後，改成逐組確定的分母。
