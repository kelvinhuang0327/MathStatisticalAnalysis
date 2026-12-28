# PLS3／PLS4：正式排行 FULL 各注數前 10 名預測增益安慰劑篩檢 r1

任務代號 PLS4（接續 PLS3，PLS3 在 Mac 上因磁碟預約被擋、未執行）。本文件只描述回放與安慰劑分布，不改排行、不改成功率，也不宣稱任何策略有效。

## 資料與重現
- 程式：origin/main `ef011fac`。工具：`tools/msa_prediction_placebo.py`（#993）、`lottolab.application.replay_official_ranking.aggregate_ranking`（與 `tools/msa_ranking_acceptance.py` 的 `ranking_items` 相同路徑）。
- 回放庫：正式庫 2026-12-28 快照的唯讀副本，SHA-256 `8d2e2925b1f97d09747ffe1891b71c3f725b2ce2ff4ac8f94b61fac0ce4cd69a`（寫入紀錄最後一筆 uni8 的 after_sha256）；開獎庫 `dd78a5f6…4b3`。雲端還原後逐段與整檔 SHA 核對相符，檔案設為唯讀。
- Mac 的 APFS 複本守門（`msa_scratch_clone_guard.py`）在雲端無法使用（沒有登記的正式庫本體），改以整檔 SHA 核對代替；排行由 `ranking_items` 直接在唯讀副本上計算。
- 大樂透精確期望快取：`msa_build_exact_expectation_cache.py --max-draw-id 115000011`，55,268 鍵，SHA-256 `f50b8694…612f`。
- 安慰劑：每彩種「均勻隨機開獎」與「打亂真實開獎」各 1,000 次，seed `20261226`。539 用同一 seed 重跑一次，輸出（扣除耗時欄）完全一致。
- 選擇期終點：大樂透 115000011、539 115000102、威力彩 114000065；截止期違規 0、命中重算不符 0（三彩種）。

## 方法
1. 取三彩種 FULL 排行中有名次、未被排除、未併入他列的列，依注數分組，每組取名次最前的 10 列（同名次並列時一併收入）。
2. 每列以安慰劑工具算出的單策略 z，對照兩種虛無分布的「全族最高 z（max_z）」求經驗 p 值 = (1 + #{null ≥ z}) / 1001。
3. 對全部 209 個受檢列（兩種 p 值各自）做 Holm 與 BH 校正。固定排法參考列（非預測）不受檢。

## 結果

| 彩種 | 受檢列 | 校正後顯著（Holm < 0.05，兩種虛無都要） | 最高單策略 z | 其 max_z p（隨機／打亂） | 全族平均增益 | 全族 p（隨機／打亂） | 排行中位 MDE |
|---|---:|---:|---:|---:|---:|---:|---:|
| 539 | 64 | 0 | 2.51 | 0.359／0.513 | +0.534pp | 0.002／0.002 | 2.89pp |
| 威力彩 | 48 | 0 | 2.42 | 0.226／0.600 | +0.218pp | 0.334／0.748 | 2.77pp |
| 大樂透 | 97 | 0 | 3.12 | 0.300／0.775 | +0.087pp | 0.305／0.687 | 2.06pp |

（全族指標取自安慰劑工具對全部可計分策略的輸出；539 97 組、威力彩 58 組、大樂透 398 組。）

## 判讀（三選一）
- **539：B（前 10 名全部不顯著）。** 但全族層級不尋常：增益為正的策略占 85.6%、平均增益 +0.534pp，兩種安慰劑的 p 都是 0.002；錯開曲線在 +0～+11 期為正、+20 期後回到 0 附近。這比較像相鄰期開獎分布的緩慢漂移被所有「看近期」的策略共同吃到，不是個別策略的預測力。沒有任何單一策略可以凍結為前瞻候選。
- **威力彩：B。** 全族與單策略都在運氣範圍內。
- **大樂透：B。** 全族與單策略都在運氣範圍內；樣本最多，MDE 最小（中位 2.06pp），仍無訊號。
- 結論與 #1104、#1044、#1025 一致：排行頂端的差異來自票組結構，不來自挑號碼。

## 需要注意
- **前 10 名裡有參數確認用到未來資料的策略：** 依 `config/strategy_parameter_sources.json`，CONFIRMED_FUTURE 的 10 個策略中有 6 個（8 列）在各自注數的前 10 名：539 `t539_biglotto_elite_7bet`（含 layout）、威力彩 `power_biglotto_elite_7bet_layout`、大樂透 `legacy_composite__quick_predict_5bet_ts3_markov_freqort`、`legacy_biglotto__predict_biglotto_elite7__eb46a9856446__disjoint_repair_v1`（含 layout）。它們的命中率主要也來自結構，但名次不宜當作預測力的證據。
- **12-24 之後新啟用的組別：** 寫入紀錄 l8g5 之後新增 103 個啟用決策（大樂透 84、威力彩 19：啟用 11 組、PRT6 56 組、uni8 36 組），其中 30 列進入各注數前 10 名；它們全部在受檢範圍內，沒有一列顯著。清單在 JSON 的 rows（可用 strategy_id 比對）。
- 名次欄（rank）在同一注數內可能並列，因此每組可能超過 10 列。

## 來源指令
```
PYTHONPATH=src python tools/msa_prediction_placebo.py --database <副本> --draw-database <開獎庫副本> --lottery <L> --simulations 1000 --seed 20261226 [--exact-cache <快取>] --json-output … --summary-output …
PYTHONPATH=src python tools/msa_build_exact_expectation_cache.py --db <副本> --max-draw-id 115000011 --output <快取> --workers 4 --execute
ranking_items(SQLiteBackfillStore(<副本>, read_only=True), <L>, "FULL")
```
