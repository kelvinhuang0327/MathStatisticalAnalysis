正式登記完成；從 origin/main 28c2a62d 建立 W，輸出根目錄建立完成。
完成讀取入口調查；新增可停用的原子摘要、快照快取接點、預先計算 CLI 與合成失效測試。
相容性修正完成；合成摘要 14/14、原排行讀取 87/87、官方 API 34/34 通過。唯讀 APFS 複本建立完成，四組真實基準已送入 heavy-slot（目前排隊）。
把基準工作改為按需求順序分段；修正無 database 屬性的替身回退與 lineage 快取。摘要測試 14/14、Ruff 與 Pyright 0 errors；威力彩基準工作排隊中。
完成逐方法來源指紋與 selective reader，含 schema、未連結及無鍵列的 fail-closed 回退；摘要改用 zlib 原子壓縮。摘要 14/14（BASE TEMP rzVPMI）、ranking 87/87（jM2Cxx）、API 34/34（BBb7cN），Ruff/Pyright 0 errors；K3 以真實 SQLite reader 驗證兩個新方法只讀兩個方法且 JSON 輸出相同。
提交 954d621d；K5 改前後 execution_source_identity 均為 94a64861dd37841e175b065dc1923ee1d02c0b5c377ba7dbef50f8a3f8460003，且 lottolab.__file__ 指向 W。威力彩 FULL/RECENT_750 唯讀基準工作 official-power-final 已送入 heavy-slot FIFO，狀態 queued。
依 R/fingerprint.py 契約把全格子指紋改成不讀 payload_json、改用 result_identity／狀態／attempts，票面與命中仍逐列指紋；摘要測試 14/14（BASE TEMP 7PLtc8），Ruff/Pyright 0 errors。威力彩 job 尚在 FIFO，未讀取基準資料。
補上來源表指紋失效測試 9 組：result identity、狀態、票面、命中、run membership、targets、inventory、manifest、lineage；membership 轉成 UNLINKED 時驗證回退全讀。摘要測試 23/23（BASE TEMP nG5DcR），Ruff/Pyright 0 errors；Power job 仍 queued。
K5 在 d9ab35bd 後重驗仍為 94a64861dd37841e175b065dc1923ee1d02c0b5c377ba7dbef50f8a3f8460003；W import 與 diff --check 通過。Power 基準尚在 FIFO。
Power 唯讀基準排隊滿 30 分鐘，heavy_submit 仍回報 queued；同一 job 的 wait/status/logs 持續監看，沒有開始基準讀取。
Power job 於 2026-12-25 13:59:40 UTC 取得 slot；目前跑 `POWER_LOTTO/FULL` 的無摘要正式庫 clone 快照，仍等待完成輸出。
Power FULL 無摘要基準完成：wall 311.953s、CPU 59.703s、load 10.58→7.73；精確期望快取 ACTIVE。heavy job 正建立 Power FULL 摘要。
因初版完整指紋掃描已跑 18 分鐘仍未完成，於 2026-12-25 14:28:27 UTC 停止本任務自己的 summary job；Power FULL 無摘要基準保留一次結果，SHA-256 162598b20d50aded8ec7dcca71cd77db74edbd138b20cb4187498576a30c9e7c、5,024,366 bytes、wall 311.953s、CPU 59.703s。接著依 R 參考改 rowid/無序指紋再續跑。
改為可交換的分組摘要指紋，移除大表排序並保留 schema 失效訊號；摘要測試 23/23（BASE TEMP M23HN9）、Ruff/Pyright 0 errors。基準腳本可重用已保存的 Power FULL 無摘要結果，準備重送 Power FULL/RECENT_750。
提交 6174be30 後，以新唯一名稱 official-power-reference-fingerprints 重送 Power 分組；目前 heavy-slot 狀態 queued，保留先前 Power FULL 無摘要基準結果供此工作複用。
2026-12-25 14:42 UTC Power 唯讀 benchmark 取得 slot，複用 saved FULL baseline 後開始 build summary；至 15:08 UTC 仍 running，最後一個指紋分片 worker 持續掃描 clone，未見輸出或錯誤。等待同一 job 完成，禁止改動 benchmark 期間的程式。
同一 Power FULL build summary job 已進入約 53 分鐘，status=running；最後 worker 約 56% CPU，仍持有 clone 唯讀連線。輸出與 K1/K2 尚未產生，不要重送同名 job或改動正在使用的程式。
因逐列摘要建置超過 1 小時仍無輸出，於 2026-12-25 15:45:46 UTC 停止本任務自己的 official-power-reference-fingerprints（exit -15）；保留唯一 Power FULL baseline 與唯讀 clone。RIX2 fingerprint.py 顯示 ticket rows 應用 rowid blocks＋fetchmany 批次雜湊；接下來拆分 ticket block jobs，驗證後以新 job 名稱重跑 Power。
停止逐列 fingerprint 後，ticket 摘要改成固定 2,000,000-rowid 分片並以 fetchmany(5000) 取列、每方法每分片批次 BLAKE2；不同方法不共享 digest，並略過該方法不存在的分片，避免新版本使舊版本失效。baseline JSON 已移至 benchmark-output/ 以與 clone 分開；2 GiB space lease 已取得。Ruff/Pyright 0 errors；focused pytest 被 run_focused_pytest.sh 因 2.58 GiB < 3 GiB 拒絕，已請 Owner 釋出至少 1 GiB 或改用 Draft PR 後 remote pytest。
每方法待雜湊緩衝上限降為 500 rows，避免多方法同一 rowid block 時的峰值記憶體；靜態驗證再跑通（Ruff 0、Pyright 0 errors）。等待 pytest 可用空間後驗證 K3 與 ticket 失效情境。
K5 在分塊 ticket fingerprint 實作後重驗，execution_source_identity() 仍為 94a64861dd37841e175b065dc1923ee1d02c0b5c377ba7dbef50f8a3f8460003。
分塊版 benchmark 準備後檢查 lease，available=2.651 GiB；msa_scratch_clone_guard clone 因低於 3 GiB minimum 拒絕（shortfall 375,189,504 bytes，exit 2），沒有 clone 可供後續真實驗收。等待 Owner 釋出空間或明示改走 remote pytest/PR 順序。
可用空間回升至 3.655 GiB 後，摘要聚焦測試 23/23 通過（BASE TEMP ihhktN）；clone guard 重新建立未改動正式庫的唯讀 APFS clone（source change counter 180、20,169,494,528 bytes，verification REUSED）。分塊版 Power job 可重新送入。
已送出新唯一 job official-power-rowid-batch-fingerprints；它複用 baseline-power_lotto-full.json，先建分塊摘要，再依序驗證 Power FULL 與 RECENT_750。当前 heavy-slot queued。
official-power-rowid-batch-fingerprints 已於 2026-12-25 16:06:33 UTC 取得 slot；至此約 19 分鐘，summary worker 已啟動 4 個 rowid block processes 並持續滿載，仍在 build Power FULL summary。Space lease check 通過（available 3.70 GiB）。
