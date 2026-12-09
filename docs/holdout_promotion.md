# G4a 保留期與晉升核對

本模組獨立於現有回測。G3 必須在資料讀取入口接上 `visible_history`，所有實驗的長、中、短期窗都以 `selection_end` 為終點；接線前本模組無法阻止其他程式直接讀取保留期。`visible_history` 僅接受實際請求的期號，若包含終點之後的期號即拒絕。

晉升的成功定義為大樂透「任一張中任一官方獎」（含特別號）；精確機率假設公平獨立開獎，所有 100 期票組需在看到任何保留期結果之前共同固定，且不得根據保留期結果調整。單尾 p 值採精確 Poisson-binomial 分布，嚴格小於 0.05/k 才通過。這不是策略有效或前瞻可重現的證明。

命令（需互動終端與 y）：

```sh
PYTHONPATH=src /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python tools/msa_promote.py --strategy ID --registration-date YYYY-MM-DD --source source.json --tickets tickets.jsonl --draws draws.jsonl
```

`source.json` 為 `{"git_commit":"完整40位SHA", "parameters": {"參數": "值"}, "seed": 42}`。票檔每行 `{"draw_id":"115000012", "tickets":[[1,2,3,4,5,6]]}`，開獎檔每行 `{"draw_id":"115000012", "main_numbers":[1,2,3,4,5,6], "special_number":7}`；兩檔依設定完整列出 100 期，且開獎資料須來自可信來源。`--log` 可指定測試位置，正式使用必須共用同一個預設日誌，所有核對才會共用 k；預設路徑的 `data/` 目錄須已存在。紀錄使用追加、鎖定及 fsync，格式受損時拒絕。切勿刪除、重建或改寫日誌，否則無法保證 k；目前沒有防止外部直接竄改或以另一日誌繞過的系統級保護。

切換時點清單取自 `fa47b058` 靜態 inventory 與當時正式回測庫已登記身分的聯集，按策略 ID 拒絕已知舊策略。其餘策略須由操作者提供可信登記日；本獨立模組無法驗證登記日、來源 commit、票檔的開獎前產生時間、100 期票組是否在觀看保留期結果前共同固定，或開獎資料真實性，也無法識別未出現在快照的舊策略。G3／後續登記機制須提供可信且不可繞過的登記與來源證據；完成前這些限制不能視為已封閉的護欄。換新流程、其他彩種的精確晉升與前瞻追蹤均不在本次範圍。
