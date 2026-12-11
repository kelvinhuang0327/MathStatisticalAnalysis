# 大樂透策略庫處置（計畫任務 N10）

策略庫的 221 個策略每個都有一個處置，由 `src/lottolab/application/strategy_dispositions.py` 從打包的策略目錄算出，測試確認沒有遺漏。

| 處置 | 數量 | 意思 |
|---|---|---|
| `KEEP` | 135 | 已回測，留在排行。預測增益收縮後為 0 的，排行加註「零增益」 |
| `CLOSED_UNEXECUTABLE` | 74 | 無法執行，不進排行，原因沿用目錄的 why_not_runnable |
| `MERGED_INTO_TARGET` | 12 | 重複別名，合併到目標策略，排行不另外排名 |

## 12 個合併的別名

| 別名 | 合併到 |
|---|---|
| `legacy_biglotto__p333_strategy_pick_combination_scoreboard__d39088abefb6` | `bet2_fourier_expansion_biglotto` |
| `legacy_biglotto__ensemble_predictor__c66ab4e86aad` | `legacy_biglotto__hpsb_optimizer__cf5cd7d971e8` |
| `legacy_biglotto__big649_no_db_strategy_output_adapter__6da3a06f4377` | `bet2_fourier_expansion_biglotto` |
| `legacy_biglotto__biglotto_diversified_ensemble_v6_backup__8caaac8fcb5d` | `legacy_biglotto__biglotto_diversified_ensemble_v6__8caaac8fcb5d` |
| `legacy_biglotto__final_draw_v11__9b2b5dcb8a0b` | `legacy_biglotto__advanced_strategies__91c682887cd0` |
| `legacy_biglotto__optimize_5bet_weights__fa736ab445cc` | `legacy_biglotto__standard_ts3_5bet__527fed00a7c4` |
| `legacy_biglotto__p280aw_big649_private_ticket_decision_runner__c07867a4c43a` | `bet2_fourier_expansion_biglotto` |
| `legacy_biglotto__predict_v9_anomaly_cluster__e44a6f1f3466` | `legacy_biglotto__advanced_strategies__91c682887cd0` |
| `legacy_biglotto__predictability_engine__6b456e127787` | `legacy_biglotto__optimal_2bet_3bet_matrix__6e5aec296145` |
| `legacy_biglotto__stability_coverage_study__71ce29834518` | `legacy_biglotto__backtest_big_lotto_orthogonal_5bet__c4dff46c5a5e` |
| `legacy_biglotto__verify_biglotto_3bet_comparison__03bb602d9a26` | `legacy_biglotto__backtest_biglotto_triple_strike_original__4a8297a758b9` |
| `legacy_biglotto__verify_randomness_impact__95c4b24121a5` | `legacy_biglotto__verify_gemini_3bet_claim__05734b9e2afe` |

## 排行上的行為

- 別名若出現在回放資料中，列會保留以供診斷，但 `rank` 為空，`merged_into` 指向目標，原因寫「重複別名, 已合併到 …, 不另排名」。同一策略在排行只排名一次。
- `zero_predictive_gain` 為真表示：預測增益收縮後為 0:中獎率可由排法與運氣解釋。只供顯示，不改排名。
