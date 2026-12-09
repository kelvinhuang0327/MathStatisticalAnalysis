> 已降為參考：寫正式庫用 tools/msa_merge.py，刪檔用 tools/msa_delete.py，見 AGENTS.md。

# 共用資源、租約鎖與資料庫備份還原

> 本檔由 `AGENTS.md` 拆出，內容逐字搬移自原「共用資源的租約與變更紀錄」與「資料庫備份與還原」各節（2026-12-03 瘦身）；需先讀本檔的觸發條件見 `AGENTS.md` 的「按需載入專題規則索引」。其他章節以標題名稱互相引用，標題在 `AGENTS.md` 或 `docs/rules/*.md` 內皆可找到。

## 共用資源的租約與變更紀錄

- 共用資源指 `data/databases/database-locations.json`、`writable_databases` 登記的正式 DB，以及 `data/databases/legacy/INDEX.json`。
- 要寫入共用資源前，先建立租約檔 `data/databases/locks/<資源檔名>.lease.json`（目錄不存在就先建立），用不可覆寫的方式建立（例如 Python 的 `open(path, "x")`）。內容寫 TASK_ID、模式 WRITE、開始時間、預計結束時間、授權句位置。
  - 建立失敗表示別的任務正在寫：不要開始，回報 `WAITING_ON_LEASE` 並附上對方的租約內容。這不算 INCIDENT。
  - 寫完並讀回後，刪掉自己的租約檔。
- 只讀核對不需要租約，可以並行。Packet 把某個共用資源當輸入、核對對象或寫入目標時，才需要在開始時記下它的 sha256、結束前再核一次；看到別人的 WRITE 租約時，等它結束再核。Packet 沒有提到的共用資源不需要核對，也不因它的雜湊改變而停止。
- 共用主 checkout（`/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis` 本身）與它的 Git refs、index、工作樹，常被其他任務同時改動（Owner 2026-11-23）：Packet 不要要求證明它們從頭到尾未變；Packet 若這樣寫，Worker 改成只記錄（開始與結束各記一次，別人的改動寫進收據），不因此 BLOCKED，也不必保留這個 checkout。Worker 只需證明自己的寫入都在 ALLOWED_WRITES 內（用自己的指令紀錄或自己工作複本的 diff）。不放寬的部分：自己要修改的目標在修改前被別人改過，仍要停下；上面共用資源（登記表、正式 DB、`legacy/INDEX.json`）的雜湊核對照舊。
- 登記表 `database-locations.json` 一律用 `lottolab db-registry` 修改，不要用腳本或手動編輯；工具會自己取租約、重核雜湊、原子寫入並追加 `REGISTRY_CHANGELOG.jsonl`，不要手動建立或刪除租約檔：
  - 唯讀檢查：`lottolab db-registry verify`。結束碼 0＝OK；2＝UNRECORDED_CHANGE（登記表與最後一筆紀錄的雜湊對不上）；3＝NO_CHANGELOG；4＝BROKEN_CHAIN。開始任何會讀或寫登記表的任務前先跑一次，把輸出的 status 寫進收據。
  - 修改：`lottolab db-registry add-writable <DB 檔名>` 或 `remove-writable <DB 檔名>`，都要 `--task-id <TASK_ID>` 與 `--authorization-file <絕對路徑>`；該檔必須含「我授權 <TASK_ID>」，否則工具拒絕。
  - 只有 `verify` 是 OK 時才能 add／remove。NO_CHANGELOG 或 UNRECORDED_CHANGE 時，先用 `backfill --entries <JSON 檔>`（同樣要 `--task-id` 與 `--authorization-file`，並需 Owner 授權）補上歷史紀錄，不得跳過。
  - 租約被占用時工具回報 `WAITING_ON_LEASE`，附上對方的租約內容：不要重試覆蓋，這不算 INCIDENT。
  - 工具在 origin/main，目前主 checkout 不含它。請從 origin/main 的乾淨 worktree 執行，並加 `PYTHONPATH=<worktree>/src`、確認 `lottolab.__file__` 位於該 worktree 內（見 `AGENTS.md`「驗證指令」）；工具會自動解析到主專案的 `data/databases`。
  - `legacy/INDEX.json` 目前沒有對應工具，仍照下一條手動追加紀錄。
- 每次修改登記表或 INDEX.json，在同一步驟於 `data/databases/REGISTRY_CHANGELOG.jsonl` 追加一行，內容包括時間、TASK_ID、檔名、修改前與修改後的 sha256、授權句位置。
- 核對期間發現資源的雜湊變了：
  - 變的是登記表或 `legacy/INDEX.json`：先查 `REGISTRY_CHANGELOG.jsonl`。新雜湊對得上一筆有授權的變更，就依新狀態重新核對一次，並在收據註明；對不上，才以 BLOCKED 回報「未知寫入者」。
  - 變的是正式回放庫的內容（登記表沒變）：`REGISTRY_CHANGELOG.jsonl` 不記這種變更，不能拿它當依據。改找已授權的正式寫入紀錄：在你記下起始狀態之後、結束核對之前完成或更新的收據（`.task-data/` 底下任何日期的資料夾都要找，包括任務開始那天的資料夾，也包括收據旁的附屬 JSON 檔），只要寫明它寫了正式回放庫、記有授權來源（授權句位置或授權檔）與寫入前備份的路徑，且備份大小等於你記下的起始大小（以大小與時間窗為準），就算已知寫入者；不限 task_id 含 `MERGE` 的合併任務。對得上，就依新狀態重新核對一次，在收據註明該任務的 TASK_ID，不算未知寫入者、不算 INCIDENT；對不上，才以 BLOCKED 回報「未知寫入者」。
- 正式 SQLite DB 的寫入入口先取得 `<DB 檔名>.writer.lock` 的獨佔檔案鎖，再用 `BEGIN IMMEDIATE`；拿不到鎖就立刻失敗，不等待。寫入入口提交進 Git 之前沒有統一入口，寫入前一律先取得上面的租約。
- 一般研究讀取、策略比較與例行核對，直接用唯讀連線（`file:<路徑>?mode=ro`）查詢，不複製整個資料庫；WAL 模式也一樣。需要一致性時把查詢放在同一個讀取交易內，讀完立刻結束交易。rollback journal 模式（`PRAGMA journal_mode` 回 `delete`；正式回放庫就是）在交易期間寫入者無法提交，所以看到別人的 WRITE 租約時先等它結束。
- 只有需要檔案層級的雜湊驗證或備份時，才另外處理：
  - rollback journal 模式：在唯讀讀取交易內直接算檔案 SHA-256（正式回放庫整檔約 5–15 秒），用這條指令：

        /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python -B -c 'import sqlite3,hashlib,sys;p=sys.argv[1];c=sqlite3.connect(f"file:{p}?mode=ro",uri=True,isolation_level=None);c.execute("BEGIN");c.execute("SELECT count(*) FROM sqlite_master").fetchone();h=hashlib.sha256();f=open(p,"rb");[h.update(b) for b in iter(lambda:f.read(1<<20),b"")];print(h.hexdigest());c.execute("COMMIT")' <DB 路徑>

  - WAL 模式：用 SQLite backup API 複製到 `.task-data/_scratch/` 再算，算完刪掉副本。
- 正式匯入前必要的復原備份，由支線 7 依上面「回測結果寫入」的既定備份規則處理。

## 資料庫備份與還原

- 已退役研究 DB 的 keeper 在 `data/databases/legacy/`，對照表是 `data/databases/legacy/INDEX.json`（舊絕對路徑 → keeper_path）。
- 這些 keeper 在 Owner 的 Google Drive 另有一份雲端備份，批次名稱是 `MSADBBK-<YYYYMMDD>`，可透過 rclone remote `msa-gdrive:` 存取。
- 遇到以下情況，照 `data/databases/CLOUD_BACKUP_RESTORE.md` 的步驟處理：keeper 不見或損毀、測試找不到 `legacy/` 底下的 DB、需要從雲端還原。
  - 步驟依序為：下載到暫存資料夾 → 用 CATALOG 核對 sha256 → 用 `04 RESTORE` 還原到 `data/databases`。
  - 還原不覆寫既有檔。
- rclone 的登入由 Owner 執行。
  - agent 不得讀取或印出 `~/.config/rclone/rclone.conf`。
  - 雲端只能用 `rclone copy` 或 `copyto`，不得刪除或覆蓋雲端上的舊批次。
