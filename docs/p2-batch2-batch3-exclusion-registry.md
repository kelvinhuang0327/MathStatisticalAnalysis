# P2 Batch 2/3 exclusion registry (selection-period replay)

Date: 2026-12-16. Base main: af2a48b. Holdout data was not read; the holdout boundary remains frozen. evolution_engine is excluded per ADR-0006.

## Scope and evidence

- Batch 2 (ledger-only / formula not in repo): identities whose only retained evidence is ledger/artifact output, classified with canonical_exclusion reason `FORMULA_NOT_IN_REPO` (and `FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED` where applicable). They are descriptive-only and must not enter canonical evidence or selection-period replay.
- Batch 3 (unseeded): identities with process-global unseeded randomness, reason `UNSEEDED_NONREPRODUCIBLE`. Seeded-replay successor versions are not excluded by this registry.
- The 1,185-cohort inventory list is not in the repo/cloud; cohort-level registration still requires the Mac replay inventory. This registry is at repo strategy-id level.

## Batch 3: unseeded (9 identities)

| strategy_id | version | reason | evidence |
|---|---|---|---|
| legacy_biglotto__frontend_collaborative_hybrid__97d79db161ba | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_ml_features__3a4324bc2aa9 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_ml_forest__3a4324bc2aa9 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_ml_genetic__3a4324bc2aa9 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_number_pairs_strategy__72ebb17b5a96 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_statistical_analysis_strategy__a9364825de2a | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_unified_ensemble_advanced__8f1183a9d8a7 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_unified_ensemble_weighted__8f1183a9d8a7 | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |
| legacy_biglotto__frontend_wheeling_strategy__ce978baff05b | v0.1 | UNSEEDED_NONREPRODUCIBLE | recovered_strategy_source_manifests_v1.json provenance PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT |

## Batch 2: closed-unexecutable / ledger-artifact-only (74 identities)

Source: biglotto_full_strategy_catalog_v1.json reproduction_status=CLOSED_UNEXECUTABLE. These have no reproducible native ticket sequence from repo contents; retained outputs are descriptive-only.

| strategy_id | version | reason |
|---|---|---|
| legacy_biglotto__advanced_bayesian_analyzer__8ad90229f37a | legacy-source-49a25effa62f-8ad90229f37a | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__advanced_prediction_engine__f92be0a25fc2 | legacy-source-49a25effa62f-f92be0a25fc2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__advanced_strategies__91c682887cd0 | legacy-source-49a25effa62f-91c682887cd0 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__analyze_biglotto_special__d3f92b5b3209 | legacy-source-49a25effa62f-d3f92b5b3209 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__analyze_draw_115000019__acf606fdb2de | legacy-source-49a25effa62f-acf606fdb2de | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__analyze_proximity_115000019__55b5baedcc2c | legacy-source-49a25effa62f-55b5baedcc2c | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__analyze_theoretical_vs_actual__7b4cedc419e1 | legacy-source-49a25effa62f-7b4cedc419e1 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__arbitrage_analysis__2bb4dc75d414 | legacy-source-49a25effa62f-2bb4dc75d414 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__audit_raw_experts__771e17bc998a | legacy-source-49a25effa62f-771e17bc998a | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__auto_optimizer__7328cf15d874 | legacy-source-49a25effa62f-7328cf15d874 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__auto_optimizer_v2__d3238f515f54 | legacy-source-49a25effa62f-d3238f515f54 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__autogluon_model__e9a3e1a09e72 | legacy-source-49a25effa62f-e9a3e1a09e72 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__automl_strategy_optimizer__ad4b69c62db3 | legacy-source-49a25effa62f-ad4b69c62db3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_39lotto_comprehensive__c233ed549b92 | legacy-source-49a25effa62f-c233ed549b92 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_6_bets__4b666aefe91e | legacy-source-49a25effa62f-4b666aefe91e | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_8_bets_2025__27f87ada05f9 | legacy-source-49a25effa62f-27f87ada05f9 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_8_bets_2025_v2__cd7dd52ca00c | legacy-source-49a25effa62f-cd7dd52ca00c | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_ml_comprehensive_2025_biglotto__a3e2b5b7e5b3 | legacy-source-49a25effa62f-a3e2b5b7e5b3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_must_not_hit__bcc49069158b | legacy-source-49a25effa62f-bcc49069158b | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_p1_dynamic__dec641938dd2 | legacy-source-49a25effa62f-dec641938dd2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__backtest_phase1_comparison__c9400489aee3 | legacy-source-49a25effa62f-c9400489aee3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__bayesian_ensemble__711996adc453 | legacy-source-49a25effa62f-711996adc453 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__benchmark_dual_bet__0d6d2be1b3a2 | legacy-source-49a25effa62f-0d6d2be1b3a2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__benchmark_hybrid__b1f675531fcf | legacy-source-49a25effa62f-b1f675531fcf | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__benchmark_new_strategies__b297ac69391a | legacy-source-49a25effa62f-b297ac69391a | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__benchmark_rl__ba7a42835b53 | legacy-source-49a25effa62f-ba7a42835b53 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__big_lotto_2025_tournament__bd7616eaae09 | legacy-source-49a25effa62f-bd7616eaae09 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__big_lotto_dual_bet_optimizer__4f4e30404e43 | legacy-source-49a25effa62f-4f4e30404e43 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__big_lotto_optimizer__bbeb05c43577 | legacy-source-49a25effa62f-bbeb05c43577 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__biglotto_special_v4__00256ce82d7c | legacy-source-49a25effa62f-00256ce82d7c | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__compare_models__adce89cc4bbc | legacy-source-49a25effa62f-adce89cc4bbc | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__coverage_strategy_research__85f3a0c86a82 | legacy-source-49a25effa62f-85f3a0c86a82 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__covering_research__4ffaf2571955 | legacy-source-49a25effa62f-4ffaf2571955 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__dynamic_ensemble_predictor__9d1dce6311e2 | legacy-source-49a25effa62f-9d1dce6311e2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__enhanced_predictor__7bd110ea9eab | legacy-source-49a25effa62f-7bd110ea9eab | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__eval_traits_115000021__be2da602c464 | legacy-source-49a25effa62f-be2da602c464 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__find_best_test_periods__f3174bd64347 | legacy-source-49a25effa62f-f3174bd64347 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__generate_final_predictions__5add2d975c50 | legacy-source-49a25effa62f-5add2d975c50 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__generate_realistic_data__bff44e409ab9 | legacy-source-49a25effa62f-bff44e409ab9 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__generate_v7_predictions__e941ef56d900 | legacy-source-49a25effa62f-e941ef56d900 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__lstm_attention_predictor__99fa7814c95d | legacy-source-49a25effa62f-99fa7814c95d | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__mcts_portfolio_optimizer__2475434b6ed2 | legacy-source-49a25effa62f-2475434b6ed2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__meta_learning__93da5e6fe335 | legacy-source-49a25effa62f-93da5e6fe335 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__multi_bet_optimizer__10e45b087256 | legacy-source-49a25effa62f-10e45b087256 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__multi_bet_optimizer__fd171e7f2a12 | legacy-source-49a25effa62f-fd171e7f2a12 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__negative_selector__80e79f80f9f5 | legacy-source-49a25effa62f-80e79f80f9f5 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__negative_selector_optimized__55cf2af964a9 | legacy-source-49a25effa62f-55cf2af964a9 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__null_hypothesis_115000019__49c23be4d340 | legacy-source-49a25effa62f-49c23be4d340 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__optimized_predictor__ea587dc9d257 | legacy-source-49a25effa62f-ea587dc9d257 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__p270b_outcome_blind_portfolio_geometry_power_audit__98e45eed87c8 | legacy-source-49a25effa62f-98e45eed87c8 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__p282b_big649_deduplicated_portfolio_replay__25db67c395d7 | legacy-source-49a25effa62f-25db67c395d7 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__p47_wave4_powerlotto_adapters__f167f693f4a3 | legacy-source-49a25effa62f-f167f693f4a3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__p540a_full_replay_regeneration_readiness__c4b73b3cf9d5 | legacy-source-49a25effa62f-c4b73b3cf9d5 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__p540b_daily539_incremental_replay_generation__fd786b751d6d | legacy-source-49a25effa62f-fd786b751d6d | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__perball_lstm__cfe6216f73d3 | legacy-source-49a25effa62f-cfe6216f73d3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predict_114000118__42c5b74e1ea7 | legacy-source-49a25effa62f-42c5b74e1ea7 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predict_big_lotto_115000003__794d6ebebe47 | legacy-source-49a25effa62f-794d6ebebe47 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predict_biglotto_6bets_optimized__f8bf1f0ecd74 | legacy-source-49a25effa62f-f8bf1f0ecd74 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predict_biglotto_7bets_optimized__eda0e6bd148a | legacy-source-49a25effa62f-eda0e6bd148a | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predict_superlotto_best__e0cc0edec951 | legacy-source-49a25effa62f-e0cc0edec951 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__predraw_ledger__5b2eb5d589e8 | legacy-source-49a25effa62f-5b2eb5d589e8 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__report__d44620e4a3b3 | legacy-source-49a25effa62f-d44620e4a3b3 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__rolling_backtest_2025__e6949e10ba63 | legacy-source-49a25effa62f-e6949e10ba63 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__selective_ensemble__423bd30a0a94 | legacy-source-49a25effa62f-423bd30a0a94 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__strategy_leaderboard__5af2848b2059 | legacy-source-49a25effa62f-5af2848b2059 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__test_all_optimizations__c7bc2a0fe6f9 | legacy-source-49a25effa62f-c7bc2a0fe6f9 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__test_optimization_b__bb1ae535163a | legacy-source-49a25effa62f-bb1ae535163a | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__test_optimization_simple__888431e7cfd2 | legacy-source-49a25effa62f-888431e7cfd2 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__test_smh__dc7d83ebf7b7 | legacy-source-49a25effa62f-dc7d83ebf7b7 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__train_critic__e0cfda5699f8 | legacy-source-49a25effa62f-e0cfda5699f8 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__transformer_model__58662b208fee | legacy-source-49a25effa62f-58662b208fee | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__ultra_optimized_predictor__67e02f62b826 | legacy-source-49a25effa62f-67e02f62b826 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__unified_predictor__32d0112c95ce | legacy-source-49a25effa62f-32d0112c95ce | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |
| legacy_biglotto__verify_cluster_size__fdb1cdbd08b6 | legacy-source-49a25effa62f-fdb1cdbd08b6 | FORMULA_NOT_IN_REPO / RECOMPUTABILITY_UNKNOWN (fail-closed) |

## Duplicate aliases (12, not independent strategies)

- legacy_biglotto__big649_no_db_strategy_output_adapter__6da3a06f4377 (legacy-source-49a25effa62f-6da3a06f4377)
- legacy_biglotto__biglotto_diversified_ensemble_v6_backup__8caaac8fcb5d (legacy-source-49a25effa62f-8caaac8fcb5d)
- legacy_biglotto__ensemble_predictor__c66ab4e86aad (legacy-source-49a25effa62f-c66ab4e86aad)
- legacy_biglotto__final_draw_v11__9b2b5dcb8a0b (legacy-source-49a25effa62f-9b2b5dcb8a0b)
- legacy_biglotto__optimize_5bet_weights__fa736ab445cc (legacy-source-49a25effa62f-fa736ab445cc)
- legacy_biglotto__p280aw_big649_private_ticket_decision_runner__c07867a4c43a (legacy-source-49a25effa62f-c07867a4c43a)
- legacy_biglotto__p333_strategy_pick_combination_scoreboard__d39088abefb6 (legacy-source-49a25effa62f-d39088abefb6)
- legacy_biglotto__predict_v9_anomaly_cluster__e44a6f1f3466 (legacy-source-49a25effa62f-e44a6f1f3466)
- legacy_biglotto__predictability_engine__6b456e127787 (legacy-source-49a25effa62f-6b456e127787)
- legacy_biglotto__stability_coverage_study__71ce29834518 (legacy-source-49a25effa62f-71ce29834518)
- legacy_biglotto__verify_biglotto_3bet_comparison__03bb602d9a26 (legacy-source-49a25effa62f-03bb602d9a26)
- legacy_biglotto__verify_randomness_impact__95c4b24121a5 (legacy-source-49a25effa62f-95c4b24121a5)

## Acceptance

- Batch 3 count: 9; Batch 2 count: 74; aliases: 12; total catalog: 221.
- No holdout read, no production DB write, no strategy semantics changed.
