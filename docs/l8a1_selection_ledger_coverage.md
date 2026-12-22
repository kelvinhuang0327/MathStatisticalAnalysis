# L8A1 selection ledger coverage

The source hashes of the 41 ledger entries were checked against their module constants. Counts below cover targets at or before 115000011 only. The L8A4 entries below record the original ledger-only audit; their subsequent decisions and period counts are in [the native source follow-up](l8a1_native_source_followup.md).

For varying ticket counts, the table shows each observed count and its number of available periods.

| Group | Source | Module | Decision | Selection periods | Tickets: periods |
| --- | --- | --- | --- | ---: | --- |
| L8A2 | `ai_lab/automl_biglotto/portfolio_optimizer.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1887 | 5: 1887 |
| L8A2 | `feature_discovery_and_retrospective.py` | `legacy_source_grid_native_portfolios_wave52.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A2 | `tools/analyze_prediction_115000019.py` | `legacy_source_grid_native_portfolios_wave53.py` | Bound in this PR | 1587 | 14: 1587 |
| L8A2 | `tools/backtest_biglotto_6bet.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1887 | 11: 1887 |
| L8A2 | `tools/backtest_biglotto_6bet_ewma.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1887 | 17: 1887 |
| L8A2 | `tools/backtest_biglotto_enhancements.py` | `legacy_source_grid_native_portfolios_wave48.py` | Bound in this PR | 1438 | 42: 1438 |
| L8A2 | `tools/backtest_biglotto_triple_strike_v2.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1587 | 3: 1587 |
| L8A2 | `tools/backtest_direction_3.py` | `legacy_source_grid_native_portfolios_wave48.py` | Bound in this PR | 1587 | 6: 1587 |
| L8A2 | `tools/backtest_markov_repeat_exception.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1937 | 24: 1937 |
| L8A2 | `tools/backtest_structural_group.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1937 | 10: 1937 |
| L8A2 | `tools/edge_splicer.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 1438 | 5: 1438 |
| L8A2 | `tools/edge_splicer_5bet.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 1438 | 5: 1438 |
| L8A2 | `tools/edge_splicer_v2.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 1438 | 3: 1438 |
| L8A2 | `tools/evaluate_combinations.py` | `legacy_source_grid_native_portfolios_wave49.py` | Bound in this PR | 1438 | 14: 1438 |
| L8A2 | `tools/evaluate_concentrator.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 1438 | 2: 1438 |
| L8A2 | `tools/exhaustive_feature_sweep_v2.py` | `legacy_source_grid_native_portfolios_wave50.py` | Bound in this PR | 88 | 12: 88 |
| L8A2 | `tools/generate_2_3_bets.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 2086 | 5: 2086 |
| L8A2 | `tools/historical_audit_rigorous.py` | `legacy_source_grid_native_portfolios_wave52.py` | Bound in this PR | 1887 | 2: 1887 |
| L8A2 | `tools/optimal_2bet_3bet_matrix.py` | `legacy_source_grid_native_portfolios_wave46.py` | Bound in this PR | 1887 | 5: 1887 |
| L8A2 | `tools/optimize_biglotto_cluster.py` | `legacy_source_grid_native_portfolios_wave51.py` | Bound in this PR | 88 | 4: 88 |
| L8A2 | `tools/optimize_deviation_extreme_generic.py` | `legacy_source_grid_native_portfolios_wave51.py` | Bound in this PR | 88 | 1: 88 |
| L8A2 | `tools/predict_consensus_ensemble.py` | `legacy_source_grid_native_portfolios_wave54.py` | Bound in this PR | 2037 | 2: 2037 |
| L8A2 | `tools/quick_predict.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 2037 | 5: 2037 |
| L8A2 | `tools/rgf_walkforward_validator.py` | `legacy_source_grid_native_portfolios_wave53.py` | Bound in this PR | 1887 | 6: 1887 |
| L8A2 | `tools/standard_ts3_5bet.py` | `legacy_source_grid_native_portfolios_wave47.py` | Bound in this PR | 1438 | 5: 1438 |
| L8A3 | `ai_lab/scripts/benchmark_ai.py` | `legacy_checkpoint_native_portfolios_wave44.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A3 | `ai_lab/scripts/benchmark_ai_zdp.py` | `legacy_checkpoint_native_portfolios_wave44.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A3 | `ai_lab/scripts/benchmark_v3.py` | `legacy_checkpoint_native_portfolios_wave44.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A3 | `lottery_api/models/xgboost_model.py` | `legacy_xgboost_native_portfolios_wave64.py` | Bound in this PR | 2072 | 1: 2072 |
| L8A3 | `tools/advanced_methods_benchmark.py` | `legacy_advanced_methods_native_portfolios_wave63.py` | Bound in this PR | 2086 | 25: 2086 |
| L8A3 | `tools/backtest_big_lotto_3bet.py` | `legacy_fft_native_portfolios_wave45.py` | Bound in this PR | 1587 | 3: 1587 |
| L8A3 | `tools/backtest_biglotto_triple_strike_original.py` | `legacy_fft_native_portfolios_wave45.py` | Bound in this PR | 1587 | 3: 1587 |
| L8A3 | `tools/backtest_diversified_3bet.py` | `legacy_diversified_native_portfolios_wave62.py` | Unbound in L8A9: causality not proven | 438 | 3: 350, 6: 88 |
| L8A3 | `tools/backtest_fcf_vs_ts3.py` | `legacy_fft_native_portfolios_wave45.py` | Bound in this PR | 1937 | 6: 1937 |
| L8A3 | `tools/biglotto_diversified_ensemble.py` | `legacy_diversified_native_portfolios_wave62.py` | Bound in this PR | 2037 | 3: 2037 |
| L8A3 | `tools/hybrid_integration_benchmark.py` | `legacy_seeded_benchmark_native_portfolios_wave60.py` | Bound in this PR | 2086 | 12: 2086 |
| L8A3 | `tools/orthogonal_diversification_benchmark.py` | `legacy_seeded_benchmark_native_portfolios_wave60.py` | Bound in this PR | 2086 | 35: 2086 |
| L8A3 | `tools/predict_6expert.py` | `legacy_checkpoint_native_portfolios_wave55.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A3 | `tools/predict_next_draw.py` | `legacy_checkpoint_native_portfolios_wave55.py` | Not bound: no tickets in the selection period | 0 | — |
| L8A3 | `tools/test_5bet_optimization.py` | `legacy_five_bet_native_portfolios_wave61.py` | Unbound in L8A9: causality not proven | 133 | 15: 49, 25: 84 |
| L8A3 | `tools/zone_split_optimizer.py` | `legacy_seeded_benchmark_native_portfolios_wave60.py` | Bound in this PR | 2086 | 18: 2086 |
| L8A4 | `lottery_api/models/quantum_random_predictor.py` | `legacy_history_native_portfolios_wave3.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_biglotto_7bet_optimized.py` | `legacy_source_native_portfolios_wave29.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_biglotto_portfolio.py` | `legacy_source_native_portfolios_wave40.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_cluster_pivot_biglotto.py` | `legacy_source_native_portfolios_wave9.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_diversified_2bet.py` | `legacy_history_native_portfolios_wave5.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_graph_method.py` | `legacy_source_native_portfolios_wave41.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_moderate_selection.py` | `legacy_history_native_portfolios_wave5.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_p0p1_upgrade.py` | `legacy_source_native_portfolios_wave9.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/compare_random_vs_smart.py` | `legacy_source_native_portfolios_wave6.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/exhaustive_nbet_benchmark.py` | `legacy_source_native_portfolios_wave11.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/feasibility_benchmark_biglotto.py` | `legacy_source_native_portfolios_wave33.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/optimize_3rd_bet.py` | `legacy_source_native_portfolios_wave8.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/optimize_moderate_selection.py` | `legacy_source_native_portfolios_wave12.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/predict_biglotto_7bets.py` | `legacy_source_native_portfolios_wave28.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/predict_biglotto_best.py` | `legacy_source_native_portfolios_wave7.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/predict_biglotto_radical.py` | `legacy_source_native_portfolios_wave31.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/research_cluster_enhancements.py` | `legacy_source_native_portfolios_wave8.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/research_true_orthogonal.py` | `legacy_source_native_portfolios_wave9.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/sbp_baseline_check.py` | `legacy_source_native_portfolios_wave6.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/scientific_baseline_report.py` | `legacy_source_native_portfolios_wave17.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/verify_elite7_claim.py` | `legacy_source_native_portfolios_wave29.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/verify_gemini_3bet_claim.py` | `legacy_source_native_portfolios_wave27.py` | Deferred: native producer needs parity and availability verification | unknown | unknown |
| L8A4 | `tools/backtest_biglotto_5bet_ts3markov.py` | `—` | Not bound: no source module identified | unknown | unknown |
| L8A4 | `tools/predict_biglotto_triple_strike.py` | `—` | Not bound: no source module identified | unknown | unknown |

The six selection-empty entries are not proof that a source is permanently unreproducible. For the subsequent L8A4 audit and current decisions, see [the native source follow-up](l8a1_native_source_followup.md).

## Causality of three ledger strategies (L8A5 audit, applied in L8A9)

Each was run from the frozen source (commit `49a25effa62f`) with only the draws after the target changed.

| Source | Verdict | Source lines | Measured |
| --- | --- | --- | --- |
| `tools/biglotto_diversified_ensemble.py` | Causal: stays bound | 35–36 reseed for every new instance; 279–284 predict from the history passed in | 100 sampled targets: 0 changed by a rewritten future, 0 changed between two processes, 100 equal to the ledger; no data or model file opened while predicting |
| `tools/backtest_diversified_3bet.py` | Not causal: unbound | 45–47 seed once per run; 57–58 first target from the dataset length | One added future draw: 0 of 87 common targets identical (150-draw horizon), 0 of 437 (500-draw horizon) |
| `tools/test_5bet_optimization.py` | Not causal: unbound | 83 seed once per run; 86–90 targets from the dataset length | One added future draw: 120 of 137 common targets identical; no future draws at all: 28 of 138 |

The two unbound ledger extracts stay packaged and unchanged. Their inventory rows are `UNAVAILABLE` with a `CAUSALITY_NOT_PROVEN` reason. The ranking coverage exclusion policy still lists both; they are now outside the denominator because they are not bound.
