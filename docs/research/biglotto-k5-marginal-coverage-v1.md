# 大樂透 K5 條件加權邊際覆蓋

在 103000018 至 115000011 的挑選期，加權與同池均勻選票各成功 149 期。
兩組共同命中 122 期，各自獨有 27 期。這次沒有觀察到條件加權提高成功率。

## 比較設定

四組每期各買五注。2014-02-18 至 2026-02-06 共 1,342 期，之前 751 期只用來預熱。
成功定義為至少一注中任一當期正式獎項（含普獎）。前 63 期按舊制，
自 103000081 起的 1,279 期納入兩主號加特別號的柒獎。各組缺漏及失敗均為 0。
每期隨機基準依當期單注公平中獎率 p 計算 1 − (1 − p)⁵，跨期平均為 14.2856%。

| 策略 | 成功期數 | 成功率 | 差於隨機基準（百分點） | 自身精確期望 | 結構增益（百分點） | 預測增益（百分點） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 條件加權邊際覆蓋 | 149 | 11.1028% | −3.1828 | 10.4563% | −3.8294 | +0.6466 |
| 同池均勻邊際覆蓋 | 149 | 11.1028% | −3.1828 | 10.4189% | −3.8667 | +0.6839 |
| 同池低重疊 | 147 | 10.9538% | −3.3318 | 10.3246% | −3.9611 | +0.6292 |
| 固定不重疊 | 210 | 15.6483% | +1.3627 | 15.0146% | +0.7290 | +0.6336 |

各期用當期票組在公平抽取下的精確機率計算期望，總共 171 種票組結構。
結構增益為自身期望減隨機基準，預測增益為實際成功率減自身期望。
正的歷史差值本身不能確立預測能力。這次只比較挑選期，未核對保留期。

## 實作與限制

[原有條件共現](../../src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py)
用 50、300、750 期的共現排名選出十號，取全部 210 種六號組合。
[原有選票器](../../src/lottolab/research/biglotto_multi_ticket_constructors_r1.py)
按重疊與使用次數挑票。[K2/K3 加權子集](../../src/lottolab/strategies/adapters/biglotto_causal_weighted_subset_odds.py)
則按單號權重分票。檢視程式及研究登記時，未找到同時採用下述條件分布和未覆蓋中獎機率的等價實作。

[本次 K5 選票器](../../src/lottolab/application/biglotto_marginal_coverage.py)
每期重建上述十號池。最近已開出的主號集合為 A。在之前已完成的 750 次相鄰轉移
X → Y 中，給 Y 的權重為 |X ∩ A|。按權重抽取一個歷史 Y 作為主號，
特別號在其餘 43 號中均勻抽取。此經驗分布與公平開獎分布各占一半，
歷史總權重為零時只用公平分布。混合比例在回測前固定，並未以開獎結果調參。

每一步選出可額外涵蓋最多機率的票，移除已涵蓋的結果，同分取候選池較早者。
舊制計主號六號集合，新制計含特別號的七號集合，交集至少三號即中獎。
只記錄上述集合在十號池內的投影。公平分布下，特定投影含 j 號的結果數為
C(39, d − j)，d 為 6 或 7。經驗分布下逐一計入能改變投影的特別號，
其餘合法特別號合併計數。全程採整數計算。

同池均勻組只把機率分布改成公平分布，十號池仍由歷史決定。
低重疊組使用相同候選順序與既有低重疊選票器。固定組使用
[BEST_LAYOUT_TICKETS 的五注](../../src/lottolab/application/biglotto_best_layout.py)，
覆蓋 30 個不同號碼，用來對照候選池限制。

在這 1,342 期中，只有 185 期的十號池與當期適用的六號或七號集合至少重疊三號。
這是事後檢查整個候選池的成功期數上限（13.7854%），沒有用於選票。
即使每次都選到池內中獎票，上限仍低於固定組的 210 期。若進一步研究，
應另行預先固定較寬的候選池，保留同池均勻對照。

## 重現

在專案 worktree 設定 PYTHONPATH 指向其 src，並使用專案 Python 3.13。
以下指令透過標準回測流程，只讀取挑選期。執行前確認 BIG_LOTTO 挑選期終點
及可見來源仍與本次一致。輸出使用獨立的專案暫存路徑。

```bash
main=/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis
export PYTHONPATH="$PWD/src"
"$main/.venv/bin/python" -m lottolab.interfaces.cli.replay_backfill \
  --lottery-type BIG_LOTTO --source-database "$main/data/databases/lottolab.db" \
  --database "$main/.task-data/_scratch/cwmc-k5-reproduction/stage.sqlite3" \
  --read-mode experiment --start-date 2014-02-18 --end-date 2026-02-06 \
  --strategy-id research_cwmc_weighted_k5 --strategy-id research_cwmc_uniform_k5 \
  --strategy-id research_cwmc_low_overlap_k5 --strategy-id research_cwmc_fixed_k5
```

四組版本均為 `CWMC_V1`。以期號配對，檢查每組每期恰有一筆 COMPLETE、
前一期為截止期、歷史期數相符、五注合法且互異，再按歷史獎規重算每注。
按期平均 `exact_portfolio_probability` 與 `iid_period_probability` 時，
依該期期號設定 `rule_o`。本次逐注核對 26,840 注，與儲存的評分一致。
