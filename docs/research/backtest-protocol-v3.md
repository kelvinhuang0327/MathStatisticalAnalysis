# 回測協定 v3（計畫任務 N6）

每一筆對外報告的回測結果，都必須帶齊下列內容。

## 主指標

- 中獎機率（任一官方獎項；大樂透含普獎）。
- 期望獎金只能放在次要欄位，不得用來排序。

## 兩個固定評估期，並排呈現

| 評估期 | 內容 |
|---|---|
| `FULL` | 正式庫全部歷史期別的回放 |
| `FORWARD` | 切換日之後、每期開獎前已寫入的預測（`tools/msa_forward_structural_log.py score`），只做描述統計 |

## 每筆結果的必備欄

- `baseline`：同注數隨機票的中獎機率。
- `exact_expectation`：同一組票的精確期望中獎機率。
- `minimum_detectable_gain`：在這個期數下，單尾 5%、檢定力 80% 能偵測到的最小增益：
  `(z_0.95 + z_0.80) × sqrt(Σ p(1−p)) / n`。
  觀察到的增益小於此值時，不能當作有效或無效的證據。

官方排行的可靠度欄已加入 `minimum_detectable_gain`（API 欄位與「最小可偵測增益」欄），
只供顯示，不改變排名與成功率。

## 參考數值

`src/lottolab/application/backtest_protocol_v3.py` 的 `periods_needed(p, gain)` 可算出
要偵測某個增益需要多少期。例如單期中獎機率 p = 0.3 時，要偵測 1 個百分點的增益約需 13,000 期。
