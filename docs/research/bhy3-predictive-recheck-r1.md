# BHX1：#1073 BOCPD／Hypergeometric 大樂透預測增益複核（R1）

結論：**B**（不顯著：#1073 的 4/4 預測增益是假陽性，全族校正後亦不顯著）

範圍：大樂透選擇期 96000001–115000011，共 2093 期（selection_end 115000011；只經實驗模式護欄讀取，不讀保留期與空窗期）。成功定義：含普獎的任一獎（103000081 起含柒獎），精確期望與正式排行相同（依期別選規則）。票面用 main 的 adapter 重產，未用正式庫或 replay 庫。
開獎資料 SHA-256 `6c1272826c0fa86247d07773d56e79378bddd516df73b82e3ba2fdec312e34ae`。重跑指令見文末。

## 1. 重產結果與 #1073 核對

| 方法 | 成功／評估 | 暖身排除 | 實際率 % | 隨機基準 % | 精確期望 % | 結構增益 pp | 預測增益 pp | z | 單尾 p | Holm(4) | BH(4) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | 80/1215 | 878 | 6.58436 | 6.09455 | 6.17243 | 0.077874 | 0.411934 | 0.596654 | 0.291367 | 0.926808 | 0.582734 |
| bocpd_conditional_portfolio_k3 | 120/1215 | 878 | 9.87654 | 9.00109 | 9.23175 | 0.230655 | 0.644792 | 0.776424 | 0.231702 | 0.926808 | 0.582734 |
| causal_hypergeometric_transition_k2 | 101/2092 | 1 | 4.82792 | 5.16117 | 5.22116 | 0.059998 | -0.393248 | -0.809718 | 0.80379 | 1 | 0.80379 |
| causal_hypergeometric_transition_k3 | 157/2092 | 1 | 7.50478 | 7.63571 | 7.81364 | 0.177928 | -0.308858 | -0.527515 | 0.712463 | 1 | 0.80379 |

BOCPD 以 main 的 `_RunLengthPosterior` 依序更新，再用 adapter 本身抽查 26 期／方法（sample），不一致 0 筆；Hypergeometric 每期都由 adapter 產生。缺漏 0、FAILED 0。

#1073 的 verdict.csv 只在 Owner Mac 的 scratch；PR 說明與 repo 都沒有逐列數字，以下以 PR 說明的陳述逐項核對：

| 方法 | 項目 | #1073 | 複核 | 一致 |
|---|---|---|---|---|
| bocpd_conditional_portfolio_k2 | evaluated | 1215 | 1215 | 是 |
| bocpd_conditional_portfolio_k2 | warmup_or_no_history | 878 | 878 | 是 |
| bocpd_conditional_portfolio_k2 | failed | 0 | 0 | 是 |
| bocpd_conditional_portfolio_k2 | actual_above_exact_expectation | 是 | 是 | 是 |
| bocpd_conditional_portfolio_k2 | holm4_one_sided_p_below_0_005 | 是 | 否 | 否 |
| bocpd_conditional_portfolio_k3 | evaluated | 1215 | 1215 | 是 |
| bocpd_conditional_portfolio_k3 | warmup_or_no_history | 878 | 878 | 是 |
| bocpd_conditional_portfolio_k3 | failed | 0 | 0 | 是 |
| bocpd_conditional_portfolio_k3 | actual_above_exact_expectation | 是 | 是 | 是 |
| bocpd_conditional_portfolio_k3 | holm4_one_sided_p_below_0_005 | 是 | 否 | 否 |
| causal_hypergeometric_transition_k2 | evaluated | 2092 | 2092 | 是 |
| causal_hypergeometric_transition_k2 | warmup_or_no_history | 1 | 1 | 是 |
| causal_hypergeometric_transition_k2 | failed | 0 | 0 | 是 |
| causal_hypergeometric_transition_k2 | actual_above_exact_expectation | 是 | 否 | 否 |
| causal_hypergeometric_transition_k2 | holm4_one_sided_p_below_0_005 | 是 | 否 | 否 |
| causal_hypergeometric_transition_k3 | evaluated | 2092 | 2092 | 是 |
| causal_hypergeometric_transition_k3 | warmup_or_no_history | 1 | 1 | 是 |
| causal_hypergeometric_transition_k3 | failed | 0 | 0 | 是 |
| causal_hypergeometric_transition_k3 | actual_above_exact_expectation | 是 | 否 | 否 |
| causal_hypergeometric_transition_k3 | holm4_one_sided_p_below_0_005 | 是 | 否 | 否 |

差異 6 筆，項目：actual_above_exact_expectation, holm4_one_sided_p_below_0_005；其餘項目（evaluated, failed, warmup_or_no_history）全部一致。原因：用正式排行的定義重算，預測增益的 p 都不小於 0.05（見上表）。

可能原因（推測，未取得 verdict.csv 無法證實）：若精確期望在所有期別都只用「中 3 個主號以上」事件，而成功數在 103000081 後仍計入柒獎（2 主號＋特別號），會得到以下假增益（Holm(4) 後 p<0.005 的有 3/4 個）：

| 方法 | 成功／評估 | 期望（3+ 事件） | z | 單尾 p | Holm(4) |
|---|---:|---:|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | 80/1215 | 45.2545 | 5.26393 | 1.16101e-06 | 3.48303e-06 |
| bocpd_conditional_portfolio_k3 | 120/1215 | 67.8296 | 6.51912 | 2.06058e-09 | 8.24232e-09 |
| causal_hypergeometric_transition_k2 | 101/2092 | 77.9196 | 2.66478 | 0.00593883 | 0.00593883 |
| causal_hypergeometric_transition_k3 | 157/2092 | 116.79 | 3.82921 | 0.000148555 | 0.00029711 |

## 2. 安慰劑（票面固定，換開獎）

均勻隨機開獎：1000 次，seed 20261225。

| 方法 | 真實 z | 虛無平均 z | 虛無標準差 | 虛無 95 百分位 | 真實百分位 | p |
|---|---:|---:|---:|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | 0.596654 | -0.016213 | 0.975542 | 1.66956 | 76.2 | 0.238761 |
| bocpd_conditional_portfolio_k3 | 0.776424 | -0.012168 | 0.956183 | 1.56928 | 82 | 0.180819 |
| causal_hypergeometric_transition_k2 | -0.809718 | 0.059473 | 0.97142 | 1.65091 | 17 | 0.83017 |
| causal_hypergeometric_transition_k3 | -0.527515 | 0.038756 | 1.01433 | 1.75847 | 28.8 | 0.712288 |

四方法最大 z：真實 0.776424，百分位 44.8，p 0.552448。

打亂真實開獎順序：1000 次，seed 20261226。

| 方法 | 真實 z | 虛無平均 z | 虛無標準差 | 虛無 95 百分位 | 真實百分位 | p |
|---|---:|---:|---:|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | 0.596654 | 0.089647 | 1.00941 | 1.78877 | 70.8 | 0.292707 |
| bocpd_conditional_portfolio_k3 | 0.776424 | 0.075343 | 1.01722 | 1.76749 | 76.1 | 0.23976 |
| causal_hypergeometric_transition_k2 | -0.809718 | -0.00529 | 1.02576 | 1.65583 | 21.4 | 0.786214 |
| causal_hypergeometric_transition_k3 | -0.527515 | -0.031212 | 1.02259 | 1.67683 | 34.3 | 0.657343 |

四方法最大 z：真實 0.776424，百分位 41，p 0.59041。

均勻隨機開獎下虛無 z 的平均接近 0、標準差接近 1，表示精確期望的算法本身沒有偏差。

## 3. 全族多重比較

族規模來源：tests/snapshots/replay_strategy_inventory_identities.jsonl (replay_strategy_inventory snapshot on main)；計數方法：BIG_LOTTO rows; every inventoried strategy gets an exact-expectation predictive gain in the official ranking。大樂透 identity 1666 列、策略 id 1572 個、去掉 _layout 後 1396 個；#1044 號碼檢定 314 個。
其他策略的 p 未逐一取得，下表假設它們全部 p=1（對本 4 方法最有利），所以是校正後 p 的下限。

| 族規模 m | bocpd_conditional_portfolio_k2 Holm／BH | bocpd_conditional_portfolio_k3 Holm／BH | causal_hypergeometric_transition_k2 Holm／BH | causal_hypergeometric_transition_k3 Holm／BH |
|---|---:|---:|---:|---:|
| 1572 | 1／1 | 1／1 | 1／1 | 1／1 |
| 1666 | 1／1 | 1／1 | 1／1 | 1／1 |
| 1396 | 1／1 | 1／1 | 1／1 | 1／1 |
| 314 | 1／1 | 1／1 | 1／1 | 1／1 |

## 4. 穩定性

| 方法 | 區段 | 期號 | 成功／評估 | 預測增益 pp | z |
|---|---|---|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | 4 段-1 | 96000001–101000001 | 0/0 | – | – |
| bocpd_conditional_portfolio_k2 | 4 段-2 | 101000002–105000095 | 16/168 | 3.35138 | 1.80503 |
| bocpd_conditional_portfolio_k2 | 4 段-3 | 105000096–110000068 | 31/524 | -0.256398 | -0.243886 |
| bocpd_conditional_portfolio_k2 | 4 段-4 | 110000069–115000011 | 33/523 | 0.137323 | 0.130497 |
| bocpd_conditional_portfolio_k2 | 2 段-1 | 96000001–105000095 | 16/168 | 3.35138 | 1.80503 |
| bocpd_conditional_portfolio_k2 | 2 段-2 | 105000096–115000011 | 64/1047 | -0.059725 | -0.080304 |
| bocpd_conditional_portfolio_k3 | 4 段-1 | 96000001–101000001 | 0/0 | – | – |
| bocpd_conditional_portfolio_k3 | 4 段-2 | 101000002–105000095 | 20/168 | 2.67301 | 1.19687 |
| bocpd_conditional_portfolio_k3 | 4 段-3 | 105000096–110000068 | 45/524 | -0.643965 | -0.509236 |
| bocpd_conditional_portfolio_k3 | 4 段-4 | 110000069–115000011 | 55/523 | 1.2845 | 1.01479 |
| bocpd_conditional_portfolio_k3 | 2 段-1 | 96000001–105000095 | 20/168 | 2.67301 | 1.19687 |
| bocpd_conditional_portfolio_k3 | 2 段-2 | 105000096–115000011 | 100/1047 | 0.319347 | 0.356967 |
| causal_hypergeometric_transition_k2 | 4 段-1 | 96000001–101000001 | 23/522 | 0.681482 | 0.822222 |
| causal_hypergeometric_transition_k2 | 4 段-2 | 101000002–105000095 | 26/523 | 0.160849 | 0.17218 |
| causal_hypergeometric_transition_k2 | 4 段-3 | 105000096–110000068 | 29/524 | -0.638077 | -0.60694 |
| causal_hypergeometric_transition_k2 | 4 段-4 | 110000069–115000011 | 23/523 | -1.77472 | -1.68651 |
| causal_hypergeometric_transition_k2 | 2 段-1 | 96000001–105000095 | 49/1045 | 0.420916 | 0.674 |
| causal_hypergeometric_transition_k2 | 2 段-2 | 105000096–115000011 | 52/1047 | -1.20586 | -1.62135 |
| causal_hypergeometric_transition_k3 | 4 段-1 | 96000001–101000001 | 29/522 | -0.027127 | -0.026995 |
| causal_hypergeometric_transition_k3 | 4 段-2 | 101000002–105000095 | 37/523 | -0.12682 | -0.112468 |
| causal_hypergeometric_transition_k3 | 4 段-3 | 105000096–110000068 | 39/524 | -1.789 | -1.41471 |
| causal_hypergeometric_transition_k3 | 4 段-4 | 110000069–115000011 | 52/523 | 0.710888 | 0.56162 |
| causal_hypergeometric_transition_k3 | 2 段-1 | 96000001–105000095 | 66/1045 | -0.077021 | -0.101977 |
| causal_hypergeometric_transition_k3 | 2 段-2 | 105000096–115000011 | 91/1047 | -0.540251 | -0.603893 |

BOCPD 暖身 878 期，第一個評估期 104000037（103000081 規則切換之後）。暖身是否造成選擇偏差：把 Hypergeometric 切成同一評估窗與窗前比較：

| 方法 | 窗 | 成功／評估 | 預測增益 pp | z | p |
|---|---|---:|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | BOCPD 評估窗 | 80/1215 | 0.411934 | 0.596654 | 0.291367 |
| bocpd_conditional_portfolio_k3 | BOCPD 評估窗 | 120/1215 | 0.644792 | 0.776424 | 0.231702 |
| causal_hypergeometric_transition_k2 | BOCPD 評估窗 | 66/1215 | -0.74033 | -1.07231 | 0.872361 |
| causal_hypergeometric_transition_k2 | 窗前 | 35/877 | 0.0876 | 0.13402 | 0.470687 |
| causal_hypergeometric_transition_k3 | BOCPD 評估窗 | 104/1215 | -0.67208 | -0.809283 | 0.803837 |
| causal_hypergeometric_transition_k3 | 窗前 | 53/877 | 0.194353 | 0.245467 | 0.423121 |

## 5. 檢定力（80%）

| 方法 | α | MDE pp | 觀察增益所需期數 | 還缺期數 |
|---|---|---:|---:|---:|
| bocpd_conditional_portfolio_k2 | alpha_0_005 | 2.3594 | 39860 | 38645 |
| bocpd_conditional_portfolio_k2 | family_bonferroni_1572 | 3.342 | 79971 | 78756 |
| bocpd_conditional_portfolio_k3 | alpha_0_005 | 2.8381 | 23539 | 22324 |
| bocpd_conditional_portfolio_k3 | family_bonferroni_1572 | 4.02 | 47226 | 46011 |
| causal_hypergeometric_transition_k2 | alpha_0_005 | 1.6597 | – | – |
| causal_hypergeometric_transition_k2 | family_bonferroni_1572 | 2.3509 | – | – |
| causal_hypergeometric_transition_k3 | alpha_0_005 | 2.0009 | – | – |
| causal_hypergeometric_transition_k3 | family_bonferroni_1572 | 2.8342 | – | – |

## 判讀

用 main 的程式重產後，四方法的單尾 p 都大於 0.05，兩種安慰劑也都落在虛無分布中間；#1073 所稱 4/4 預測增益（Holm p<0.005）無法重現，標記為假陽性：不只是多重比較造成，未校正也不顯著；全族（m≥314）校正後更不可能顯著。不登記前瞻候選、不改排行。BOCPD 的正增益量級（0.411934、0.644792 pp）遠低於 MDE，後續若要追，只能當前瞻描述統計。

## 重跑

```bash
PYTHONPATH=src python tools/msa_bhx1_predictive_recheck.py --draw-db <lottolab.db 唯讀複本> --seed 20261225 --simulations 1000 --out-json docs/research/bhy3-predictive-recheck-r1.json --out-md docs/research/bhy3-predictive-recheck-r1.md
```

票面雜湊（重跑一致性）：

- bocpd_conditional_portfolio_k2: `c205d556fa00b4397c2c0d36ad21517a69381ca953078dcd1d6f679a2c095b47`
- bocpd_conditional_portfolio_k3: `6fa850d09ca14f6341191c6f29cb88af995a221a532e1aed3c6afca928ce7c42`
- causal_hypergeometric_transition_k2: `aef0fac75d0ca84a002d5e0bc5eccae7accab5f94d45ff8f22b92e9084a49d40`
- causal_hypergeometric_transition_k3: `791f94647751173778ef212819eb99a6081d8f41c46343fe87c6932610327e0c`
