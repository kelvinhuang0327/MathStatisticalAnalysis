# 保留期換新：曝光證據與待決方案（HR1，未完成）

本文件是 2026-12-14 對 `f481a943` 的調查快照，不是晉升授權。Owner 於 2026-12-14 決定：曝光盤點完成前暫維持現有保留界線，盤點完成後再決定是否換新。此決定不授權變更保留界線或 G4 狀態。本文件記錄已知曝光下限與尚待完成的調查及實作，不得據此啟用新邊界。

## 已知曝光與證據限制

| 彩種 | 現行保留期 | 實際讀取有文件證明 | 證據與限制 |
|---|---|---|---|
| 今彩 539 | 115000103–115000202（100 期） | 115000103–115000202，100 期 | [#599 的已合併報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/fa5df179c81f966c406297dbba87c30f332e951b/docs/research/other-lottery-layout-historical-backtest-r1.json#L5-L14)列 115000001–115000296、296 期、缺漏 0，並記錄逐期計分結果。 |
| 威力彩 | 114000066–114000104、115000001–115000061（100 期） | 115000001–115000061，61 期 | [#599 報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/fa5df179c81f966c406297dbba87c30f332e951b/docs/research/other-lottery-layout-historical-backtest-r1.json#L15-L24)列 115000001–115000098、98 期、缺漏 0；[#613 報告](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/0a504970fc811fc41546a5970296904c01210bee/docs/research/p638-k10-k20-layout-search-r1.json#L2-L11)另記同一範圍。114000066–114000104 是否被其他報告讀取仍未知。 |
| 大樂透 | 115000012–115000111（100 期） | 未確定 | [#605 當時的程式](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/blob/5b842ba31cb27a6d02426da02733a53189e3e056/tools/msa_layout_paired_sweep.py#L64-L81)可讀未設上限的逐期結果；但 [PR 說明](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/605)要求另做真實資料驗收，不能證明此工具當時實際讀過哪些保留期。#675 的統計報告明說排除保留期，不可因其最晚日期而認定曝光。其他合併報告尚未盤完。 |

[#610](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/610)、[#614](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/614)、[#615](https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/615) 的原始程式亦有未設保留期上限的查詢；各 PR 說明都要求另做真實資料驗收。它們可造成曝光，但現有證據不能據此推定已執行、或指定讀過的期號。上表是**已證明的下限，不是完整曝光帳**；不能把未查到當成未曝光。

目前 `data/holdout_promotion.jsonl` 不存在；截至本次檢查沒有共享紀錄可供計數，並非對已刪除或外部紀錄的證明。

## 比較方案

| 方案 | 可晉升最早日期 | 考量 |
|---|---|---|
| A：前瞻 100 期（尚未採用） | 未定；最早須完成事前凍結 100 期票組、全部 100 期開出、可核驗雜湊及 Owner 決議後 | 能避免沿用已知曝光期；依常態頻率 539 約四個月、威力彩約一年，這不是已確認的日曆日期。需按實際開獎及停開情形計算，並考慮保留期一年換新規則。 |
| B：已開出、能證明未曝光的連續 100 期 | 未定，尚未證明有可用區段 | #599 已覆蓋 539 的 115000001–296 和威力彩的 115000001–098；目前不能證明其以外任一 100 期未曝光。缺少完整歷史來源與讀取紀錄，因此不能宣稱不存在，也不能把未知當作未曝光。 |
| C：維持邊界並標記今彩 539、威力彩 G4 晉升失效（未採用） | 這兩彩種無有效晉升日期 | 此方案會改變 G4 狀態；Owner 尚未核准，須先完成曝光調查。 |
| D：暫維持目前界線，曝光盤點完成後再決定（目前選擇） | 目前不切換；是否有可晉升區段待盤點 | Owner 於 2026-12-14 選擇暫行此方案；保留界線與 G4 狀態維持不變。 |

目前未採用 A、B 或 C；依 Owner 決定暫維持現有界線，直到曝光盤點完成，再決定後續處置。2026-12-14 讀到的正式開獎庫最新紀錄分別為大樂透 115000112（12-08）、539 115000296（12-08）、威力彩 115000098（12-07），是資料庫最新值而非已確認的現實世界最新期，不能直接作為新保留期起點。若盤點後決定換新，須由 Owner 使用規定流程同步開獎資料，並在核准切換時確認起點、凍結時間和規則式 100 期期別。

## 尚未解決的實作問題

- `load_boundaries` 現在要求具體 100 期期號、非空 deferred 清單，以及固定 `2026-12-09`；跨年未有年末期號時不能預先列舉未來期號。新定義必須同時封住 EXPERIMENT 和 STANDARD 的查詢，直到可安全辨識第 100 期以後資料；不可藉由空清單放行。
- `tools/msa_promote.py` 和 `validate_inputs` 目前只支援大樂透；兩彩種需各自正確的票、開獎格式和精確成功機率，不能共用大樂透計分。
- 規則要求晉升指令讀正式庫並比對已釘住的結果雜湊；未開獎結果無法事前算出。需要定義由晉升指令安全釘雜湊的流程與 100 期票組開獎前凍結的可驗證證據；不能以現讀現算自比來冒充獨立雜湊驗證。
- 不應把資料庫舊最新期固定進正式設定，也不能在這些問題解決前啟用推測中的規則式保留期。

## Lineage 影響檢查

以正式 `replay-backfill.sqlite3` 的 APFS `cp -c` 複本為輸入，唯讀預覽舊上限與候選上限（539 115000296、威力彩 115000098、大樂透不變）。這僅是當時庫內資料的比較，並不是可發布的新前瞻起點；p2、r7r2 完成後還須重新比較。共用紀錄查到 8 個 ACTIVATE，全部屬大樂透且大樂透上限不變；這不是對既有啟用組完整重新驗證。舊上限 0 個新增候選、114 個多版本組、1,211 個跳過；候選上限 132 個新增候選、114 個多版本組、1,079 個跳過。無候選移除，但資格組數改變，H2 未通過。以下是全部新增候選（仍需核實來源與未來實際上限）：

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
