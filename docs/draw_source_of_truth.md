# 開獎資料單一真相

截至 2026-12-10，`data/databases/lottolab.db` 是歷史開獎資料的唯一真相；`~/Library/Application Support/LottoLab/lottolab.db` 是排程程式使用的副本。兩庫重疊的期數已逐期比對，BIG_LOTTO 2194/2194、DAILY_539 202/202、POWER_LOTTO 67/67 完全一致。專案庫多出 DAILY_539 的 94 期與 POWER_LOTTO 的 31 期，因此更新方向是專案庫 → 排程庫。

排程資料庫更新只新增專案庫已有、排程庫缺少的開獎。發現內容衝突或排程庫有專案庫沒有的期數時，工具停止且不寫入。更新前備份會放在主 checkout 的 `.task-data/_scratch/draw-source-of-truth/draw-sync-backups/`；工具以 SQLite backup API 建立一致快照。

## 同步指令

不帶選項或加 `--sync-scheduler` 都只預覽。預覽會列出兩庫期數、待新增期數、排程庫獨有期數與衝突數，不列開獎號碼。

只有加 `--execute` 才會要求互動終端確認；Owner 必須輸入小寫 `y`。成功後只會追加缺少的列，不會覆寫或刪除既有期數。遇到中途錯誤時，工具保留同步前備份；這是追加式操作，可重新預覽後續跑。

`--source <official-stage.db>` 仍用於把 `tools/msa_fetch_official_draws.py` 建立的官方 API 暫存庫匯入專案庫。它不會改變排程資料庫的單一來源方向。

## 2026-12-10 影響盤點

- `com.lottolab.b649-goalc-r1` 的 LaunchAgent 將 `LOTTOLAB_DATA_DIR` 指向排程資料庫目錄。唯讀 integrity report 會掃描 `draws` 全表並按彩種彙總；B649 預測歷史查詢與官方開獎同步則只篩 BIG_LOTTO。兩庫的大樂透資料逐期相同。
- P638 operational loop 的兩筆歷史新預測都以 2026-08-13 的期數為 history cutoff；沒有讀到 2026-08-20 之後排程庫缺少的期數。沒有找到 `T539_OPERATIONAL_PREDICTION_LOOP_R1` 的 operational output 目錄。
- UI／API 未設定 `LOTTOLAB_DATA_DIR` 時，預設使用專案庫。只有明確繼承排程 plist 環境變數的程序才會改讀排程資料庫。

本文件記錄當日唯讀盤點，不代表未來排程副本會自動保持同步。改完正式專案庫後，Owner 可先預覽專案庫到排程庫的差異，再於互動終端確認執行。
