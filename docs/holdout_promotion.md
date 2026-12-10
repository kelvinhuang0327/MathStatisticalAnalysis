# G4a 保留期與晉升核對

本模組獨立於現有回測。G3 必須在資料讀取入口接上 `visible_history`，所有實驗的長、中、短期窗都以 `selection_end` 為終點；接線前本模組無法阻止其他程式直接讀取保留期。`visible_history` 僅接受實際請求的期號，若包含終點之後的期號即拒絕。

晉升的成功定義為大樂透「任一張中任一官方獎」（含特別號）；精確機率假設公平獨立開獎，所有 100 期票組需在看到任何保留期結果之前共同固定，且不得根據保留期結果調整。單尾 p 值採精確 Poisson-binomial 分布。

## 門檻

每次核對的門檻都一樣：單尾 p 嚴格小於 0.05 ÷ 這個保留期允許的核對次數（`renew_at_checks`，目前 10），也就是 0.005。同一個保留期最多核對 10 次，所以全部核對合計，在所有策略都沒有預測力時誤判「通過」的機率不超過 0.05。舊做法「第 k 次用 0.05/k」10 次合計約 0.146，已停用。通過只表示「未在保留期被推翻」，不是策略有效或前瞻可重現的證明。

## 命令（需互動終端與 y）

```sh
PYTHONPATH=src /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python tools/msa_promote.py --strategy ID --registration-date YYYY-MM-DD --source source.json --tickets tickets.jsonl
```

`source.json` 為 `{"git_commit":"完整40位SHA", "parameters": {"參數": "值"}, "seed": 42}`。票檔每行 `{"draw_id":"115000012", "tickets":[[1,2,3,4,5,6]]}`，依設定完整列出 100 期。

## 指令自己做的檢查

- **開獎資料**：指令自己從主 checkout 的 `data/databases/lottolab.db` 唯讀讀出 100 期保留期開獎，不接受呼叫者提供的開獎檔（`--draws` 已移除）。讀出的結果必須等於 `config/holdout_boundaries.json` 釘死的 `holdout_outcome_sha256`，否則拒絕。雜湊的內容是依保留期順序排列的 `{"draw_id", "main_numbers"(排序), "special_number"}`，以 `sort_keys`、`separators=(",", ":")` 序列化後取 SHA-256。大樂透的雜湊在 2026-12-10 從專案庫算出，並確認和 `~/Library/Application Support/LottoLab/lottolab.db` 的同 100 期一致。
- **來源 commit**：`source.git_commit` 必須是 `origin/main` 的祖先，也就是策略程式已經由 Owner 審過並合併。
- **共用紀錄**：所有 checkout 共用同一本紀錄 `<主 checkout>/data/holdout_promotion.jsonl`，由 git common dir 找到主 checkout，在 worktree 裡執行也寫到同一個檔，k 不會因為換 worktree 歸零。`--log` 已移除。紀錄只能追加，使用檔案鎖與 fsync；每筆都帶 `prev_sha256`（前一行的 SHA-256，第一筆是 64 個 0），中間任何一筆被改或被刪，下一次執行就會拒絕。不論通過與否，每次核對都會留下紀錄。
- **次數上限**：k 到 10，或滿 1 年（2027-12-09），一律回「需換新」。

## 仍然無法驗證的事

- 登記日由操作者提供；舊策略只有名稱在切換時點清單內才會被擋，改名就認不出來。清單取自 `fa47b058` 靜態 inventory 與當時正式回測庫已登記身分的聯集。
- 票檔是否在看到保留期結果之前產生、100 期票組是否共同固定，指令無法證明。
- 紀錄的最後幾筆如果被整段刪掉，雜湊鏈看不出來；`data/` 受 G2 保護，刪除需要 Owner 在終端機確認。
- 保留期號碼公開在官網，也在正式庫裡；G3／G4 防的是程式意外讀到，不是保密。

換新流程、其他彩種的精確晉升與前瞻追蹤均不在本次範圍。
