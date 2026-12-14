# 保留期換新：曝光證據與待決方案（HR1，未完成）

本文件是 2026-12-14 基於 `953c71bb` 的調查快照，不是晉升授權。Owner 於 2026-12-14 決定：曝光盤點完成前暫維持現有保留界線，盤點完成後再決定是否換新。此決定不授權變更保留界線或 G4 狀態。本文件記錄現有保留期曝光及尚待完成的決策與實作，不得據此啟用新邊界。

## 保留期曝光帳（2026-12-14，期號中繼資料）

指定唯讀複本 `ar1-taskdata-cloud-archive-20261213/replay-backfill.readonly.sqlite3` 的 `replay_backfill_targets`，以 `mode=ro&immutable=1` 僅查 `lottery_type`、`target_draw_id`、`run_id`。該表含所讀目標的開獎資料；這次 SQL 沒有選取開獎號碼欄位。每個範圍都是逐個期號與設定清單交集，無缺漏；每行至少列出一個覆蓋整段的來源 run，並非所有讀取來源。

| 彩種 | 已讀保留期期號 | 期數 | 證據 |
|---|---|---:|---|
| 大樂透 | 115000012–115000111 | 100/100 | 唯讀複本 `replay_backfill_targets`，run `29be382cebb497c2f63fa44504d08131196b806cf4df69163e6a7813991a7bae`；共 249 個不同 run 命中至少一期。 |
| 今彩 539 | 115000103–115000202 | 100/100 | 同表 run `023da30894e1de1e37f1bde8d3df2d8153f1dfd3d1bea14999251ab7600f79bf`；[#599 報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/fa5df179c81f966c406297dbba87c30f332e951b/docs/research/other-lottery-layout-historical-backtest-r1.json#L5-L14)另提供歷史計分證據。 |
| 威力彩 | 114000066–114000104、115000001–115000061 | 100/100 | 同表 run `power_p638_stage_1dc4870c7eb00e68ed208c9c`；[#599 報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/fa5df179c81f966c406297dbba87c30f332e951b/docs/research/other-lottery-layout-historical-backtest-r1.json#L15-L24)及 [#613 報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/0a504970fc811fc41546a5970296904c01210bee/docs/research/p638-k10-k20-layout-search-r1.json#L2-L11)亦佐證 115000001–115000061。 |

期號與 run 的完整對照保存在任務 scratch 的 `hr1-exposure.log`。因每個彩種的全部 100 期均已有讀取證據，本輪保留期中沒有剩下可稱為「未曝光」的期號；這不宣稱對所有其他資料庫或報告已完成普查。開獎庫最新資料日期之後是否開獎未知，不依此推估新保留期期號。`data/holdout_promotion.jsonl` 不存在，按任務已確認事實 k=0。

**本次調查的操作失誤：**搜尋單行研究 JSON 時，搜尋輸出連同一筆大樂透保留期（115000086）的開獎號碼被顯示，違反本次不得讀取號碼的限制；後續查詢已限制欄位。此事實不增加上表的期數，也不改變 Owner 的 D 方案。

## 比較方案

| 方案 | 可晉升最早日期 | 考量 |
|---|---|---|
| A：前瞻 100 期（尚未採用） | 未定；最早須完成事前凍結 100 期票組、全部 100 期開出、可核驗雜湊及 Owner 決議後 | 能避免沿用已知曝光期；依常態頻率 539 約四個月、威力彩約一年，這不是已確認的日曆日期。需按實際開獎及停開情形計算，並考慮保留期一年換新規則。 |
| B：已開出、能證明未曝光的連續 100 期 | 未定，尚未證明有可用區段 | #599 已覆蓋 539 的 115000001–296 和威力彩的 115000001–098；目前不能證明其以外任一 100 期未曝光。缺少完整歷史來源與讀取紀錄，因此不能宣稱不存在，也不能把未知當作未曝光。 |
| C：維持邊界並標記今彩 539、威力彩 G4 晉升失效（未採用） | 539、威力彩無有效晉升日期；大樂透日期未定 | 三彩種現行保留期都已證實曝光；此方案只標記兩彩種失效，不能據此宣稱大樂透可有效晉升。Owner 尚未核准。 |
| D：暫維持目前界線，曝光盤點完成後再決定（目前選擇） | 目前不切換；現行三彩種各 100 期均有曝光，是否及如何處置待 Owner 決定 | Owner 於 2026-12-14 選擇暫行此方案；保留界線與 G4 狀態維持不變。 |

目前未採用 A、B 或 C；依 Owner 決定暫維持現有界線，直到曝光盤點完成，再決定後續處置。2026-12-14 讀到的正式開獎庫最新紀錄分別為大樂透 115000112（12-08）、539 115000296（12-08）、威力彩 115000098（12-07），是資料庫最新值而非已確認的現實世界最新期，不能直接作為新保留期起點。若盤點後決定換新，須由 Owner 使用規定流程同步開獎資料，並在核准切換時確認起點、凍結時間和規則式 100 期期別。

## 尚未解決的實作問題

- `load_boundaries` 現在要求具體 100 期期號、非空 deferred 清單，以及固定 `2026-12-09`；跨年未有年末期號時不能預先列舉未來期號。新定義必須同時封住 EXPERIMENT 和 STANDARD 的查詢，直到可安全辨識第 100 期以後資料；不可藉由空清單放行。
- `tools/msa_promote.py` 和 `validate_inputs` 目前只支援大樂透；兩彩種需各自正確的票、開獎格式和精確成功機率，不能共用大樂透計分。
- 規則要求晉升指令讀正式庫並比對已釘住的結果雜湊；未開獎結果無法事前算出。需要定義由晉升指令安全釘雜湊的流程與 100 期票組開獎前凍結的可驗證證據；不能以現讀現算自比來冒充獨立雜湊驗證。
- 不應把資料庫舊最新期固定進正式設定，也不能在這些問題解決前啟用推測中的規則式保留期。

## Lineage 影響檢查

### 八個既有 ACTIVATE 的來源上限核對（12-14 10:22 複本）

每個來源 `target_draw_ids`、`targets`、`source_targets` 均經現有 `_selection_manifest_filter` 在舊與候選大樂透上限 `115000011` 驗證。來源 run 由既有 `source_locator` 檔名中的 run-id 雜湊匹配而得；這項檢查不聲稱已重新核驗來源檔案的內容雜湊。

| 策略 | 版本 | 三組目標期號中的最大值 | 舊、新上限 |
|---|---|---|---|
| `legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5` | `v0.2` | 96000013 | 通過 |
| `legacy_biglotto__high_prize_trend_optimizer__0fc72409150e__disjoint_repair_v1` | `v1` | 115000011 | 通過 |
| `legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669__disjoint_repair_v1` | `v1` | 115000011 | 通過 |
| `legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1` | `v1` | 115000011 | 通過 |
| `legacy_biglotto__predict_biglotto_elite7__eb46a9856446__disjoint_repair_v1` | `v1` | 115000011 | 通過 |
| `legacy_biglotto__social_wisdom_predictor__a00829b5d875__disjoint_repair_v1` | `v1` | 115000011 | 通過 |
| `research_biglotto__quick_ml_corrected_successor_v2` | `v2` | 115000011 | 通過 |
| `research_biglotto__radical_recorded_causal_successor_v1` | `v1` | 115000011 | 通過 |

### 新舊上限候選預覽（12-14 10:22 唯讀複本）

使用既有 `ar1-taskdata-cloud-archive-20261213/replay-backfill.readonly.sqlite3`，連線參數為 `mode=ro&immutable=1`，沒有建立複本。舊上限為大樂透 115000011、539 115000102、威力彩 114000065；候選上限為大樂透 115000011、539 115000296、威力彩 115000098。這僅是影響測試，Owner 的 D 方案沒有更動實際設定，也不是可發布的新前瞻起點；p2、r7r2 寫入後仍須重新核對。

| 快照與上限 | 新增候選 | 多版本組 | 跳過組 |
|---|---:|---:|---:|
| 09:55 使用的舊複本，舊上限 | 0 | 114 | 1,211 |
| 09:55 使用的舊複本，候選上限 | 132 | 114 | 1,079 |
| 10:22 複本，舊上限 | 0 | 123 | 1,202 |
| 10:22 複本，候選上限 | 132 | 123 | 1,070 |

新舊候選名單比較：10:22 為 539 62 組、威力彩 70 組；與 09:55 的 132 組逐一相同，執行版本與來源 run 也都相同，無新增或移除。多版本與跳過總數分別較舊複本多 9 與少 9。大樂透上限不變，10:22 舊上限預覽沒有新增候選，因此新上限僅重算 539 與威力彩；上表新上限的跳過原因中，大樂透的部分因未傳上限被標為無界線，不能拿來逐項比較跳過原因。

為避免讀取保留期開獎號碼，候選查詢投影僅包含 run、彩種、策略與執行版本等身分欄位，並以原工具的期號過濾與候選判定邏輯判斷；原 manifest 本文與結果雜湊未作重驗。計算記錄分別位於任務 scratch 的 `hr1-cont-lineage.log`（舊上限）及 `hr1-cont-two-games.log`（新上限）。以下為全部 132 個新增候選：

| 彩種 | 策略 | 版本 |
|---|---|---|
| DAILY_539 | `539_3bet_orthogonal` | `v0.1-p36` |
| DAILY_539 | `acb_1bet` | `v0.1-p31a` |
| DAILY_539 | `acb_markov_midfreq` | `v0.1-p31a` |
| DAILY_539 | `acb_markov_midfreq_3bet` | `v0.1` |
| DAILY_539 | `acb_single_539` | `v0.1-p36` |
| DAILY_539 | `daily539_f4cold` | `v0.1` |
| DAILY_539 | `daily539_f4cold_3bet` | `v0.1` |
| DAILY_539 | `daily539_f4cold_5bet` | `v0.1` |
| DAILY_539 | `daily539_markov_cold` | `v0.1` |
| DAILY_539 | `markov_1bet_539` | `v0.1-p36` |
| DAILY_539 | `midfreq_acb_2bet` | `v0.1` |
| DAILY_539 | `midfreq_fourier_2bet` | `v0.1` |
| DAILY_539 | `p0b_539_3bet_f_cold_fmid` | `v0.1-p36` |
| DAILY_539 | `p0c_539_3bet_f_cold_x2` | `v0.1-p36` |
| DAILY_539 | `t539_biglotto_asm_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_attention_replay_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_auto_optimizer_alpha_25bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_backtest_10bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_cag_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_cold_hunter_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_core_satellite_12bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_deviation_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_diversified_ensemble_v6_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_dm_dms_2bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_dms_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_dms_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_dynamic_frequency_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_echo_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_elite_7bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_enhanced_dual_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_exhaustive_audit_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_five_me_5bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_gap_pressure_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_gemini_phase2_7bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_gemini_v1_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_graph_predictor_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_high_prize_trend_7bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_hot_cooccurrence_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_hpsb_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_moderate_rank_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_must_hit_top6_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_mwsc_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_optimized_ensemble_1bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_p0_echo_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_pure_cold_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_random_core_satellite_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_random_zone_split_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_rebound_aware_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_short_window_deviation_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_smart_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_tme_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_tme_optimizer_4bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_two_bet_elite_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_two_bet_final_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_two_bet_optimizer_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_two_bet_optimizer_v2_2bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_variant_history_11bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_zdp_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_zone_balance_5bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `t539_biglotto_zone_momentum_1bet` | `v0.1-t539-batch15` |
| DAILY_539 | `t539_biglotto_zone_split_3bet` | `v0.1-t539-cross-lottery-r2` |
| DAILY_539 | `zone_gap_3bet_539` | `v0.1-p36` |
| POWER_LOTTO | `cold_complement_2bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `fourier30_markov30_2bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `fourier_rhythm_3bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `lag_reversion_2bet` | `v0.1-p638-wave2` |
| POWER_LOTTO | `midfreq_fourier_2bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `midfreq_fourier_mk_3bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `power_apriori_2bet` | `v0.1-p638-wave2` |
| POWER_LOTTO | `power_apriori_ext_4bet` | `v0.2-p638-wave2` |
| POWER_LOTTO | `power_biglotto_asm_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_attention_replay_1bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_auto_optimizer_alpha_25bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_backtest_10bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_cag_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_cold_hunter_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_core_satellite_12bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_deviation_2bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_diversified_ensemble_v6_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_dm_dms_2bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_dms_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_dms_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_dynamic_frequency_1bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_echo_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_elite_7bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_enhanced_dual_2bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_exhaustive_audit_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_five_me_5bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_gap_pressure_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_gemini_phase2_7bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_gemini_v1_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_graph_predictor_1bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_high_prize_trend_7bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_hot_cooccurrence_1bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_hpsb_1bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_moderate_rank_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_must_hit_top6_1bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_mwsc_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_optimized_ensemble_1bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_p0_echo_2bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_pure_cold_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_random_core_satellite_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_random_zone_split_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_rebound_aware_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_short_window_deviation_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_smart_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_tme_3bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_tme_optimizer_4bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_two_bet_elite_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_two_bet_final_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_two_bet_optimizer_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_two_bet_optimizer_v2_2bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_variant_history_11bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_biglotto_zdp_3bet` | `v0.1-p638-wave5` |
| POWER_LOTTO | `power_biglotto_zone_balance_5bet` | `v0.1-p638-wave3` |
| POWER_LOTTO | `power_biglotto_zone_momentum_1bet` | `v0.1-p638-wave6` |
| POWER_LOTTO | `power_biglotto_zone_split_3bet` | `v0.1-p638-wave4` |
| POWER_LOTTO | `power_c01_recency_decay_1bet` | `v0.1-p638-p173` |
| POWER_LOTTO | `power_c02_gap_overdue_1bet` | `v0.1-p638-p173` |
| POWER_LOTTO | `power_c03_pair_centrality_1bet` | `v0.1-p638-p176` |
| POWER_LOTTO | `power_c04_zone_balanced_1bet` | `v0.1-p638-p173` |
| POWER_LOTTO | `power_c05_dispersion_match_1bet` | `v0.1-p638-p176` |
| POWER_LOTTO | `power_c06_regime_cusum_1bet` | `v0.1-p638-p176` |
| POWER_LOTTO | `power_c07_borda_ensemble_1bet` | `v0.1-p638-p176` |
| POWER_LOTTO | `power_fourier_gap_rebound_2bet` | `v0.1-p638-wave2` |
| POWER_LOTTO | `power_fourier_rhythm_2bet` | `v0.1-p638-all10` |
| POWER_LOTTO | `power_lead_lag_2bet` | `v0.1-p638-wave2` |
| POWER_LOTTO | `power_momentum_2bet` | `v0.1-p638-wave2` |
| POWER_LOTTO | `power_orthogonal_5bet` | `v0.1-p638-all10` |
| POWER_LOTTO | `power_precision_3bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `pp3_freqort_4bet` | `v0.1-p638-wave1` |
| POWER_LOTTO | `zonal_entropy_2bet` | `v0.1-p638-wave1` |
