# 文件入口（canonical）

> 本頁是新系統文件的**唯一入口**（ADR-0002）。每個主題只有一份 canonical 文件；歷史軌跡留在 LotteryNew 原地，由 capability catalog 的 `provenance` 欄位反查。

## 路由

| 主題 | 位置 | 狀態 |
|---|---|---|
| 系統架構與依賴規則 | [architecture/system.md](architecture/system.md) | CURRENT |
| 排行排除紀錄保存與識別 | [architecture/ranking-exclusion-archives.md](architecture/ranking-exclusion-archives.md) | CURRENT |
| 架構決策紀錄（ADR） | [decisions/](decisions/) | CURRENT |
| 功能盤點（capability catalog） | [capabilities/catalog.yaml](capabilities/catalog.yaml) | P600A VERIFIED |
| 舊系統入口機器清單 | [capabilities/legacy-entrypoints.yaml](capabilities/legacy-entrypoints.yaml) | P600A PINNED |
| LotteryNew 基線稽核 | [audits/lotterynew-baseline.md](audits/lotterynew-baseline.md) | P600A VERIFIED |
| LotteryNew wiki 完整性 | [audits/lotterynew-wiki-integrity.md](audits/lotterynew-wiki-integrity.md) | P600A VERIFIED |
| Phase-S snapshot 停止紀錄 | [audits/p600ab-phase-s-snapshot-stop.md](audits/p600ab-phase-s-snapshot-stop.md) | STOPPED · NOT CANONICAL EVIDENCE |
| 外部 agent 相依 | [integrations/external-agent-dependencies.yaml](integrations/external-agent-dependencies.yaml) | P600A METADATA ONLY |
| 遷移計畫 P600 | [migration/p600-plan.md](migration/p600-plan.md) | CURRENT |
| 遷移帳本（哪些 capability 已遷/退役） | [migration/migration-ledger.yaml](migration/migration-ledger.yaml) | P600A INVENTORIED · P600B MIGRATING |
| LotteryNew → LottoLab 非多票 Web parity R1 | [migration/lotterynew-lottolab-non-multiticket-web-parity-r1.md](migration/lotterynew-lottolab-non-multiticket-web-parity-r1.md) | LOCAL IMPLEMENTATION COMPLETE · LEGACY PARITY PARTIAL |
| Legacy single-/multi-file import full vertical migration R1 | [migration/legacy-single-multifile-import-full-vertical-migration-r1.md](migration/legacy-single-multifile-import-full-vertical-migration-r1.md) | OWNER-AUTHORIZED · IMPLEMENTATION |
| BIGLOTTO68 → T539/P638 cross-lottery closure R1 | [migration/biglotto68-to-t539-p638-cross-lottery-closure-r1.md](migration/biglotto68-to-t539-p638-cross-lottery-closure-r1.md) | LOCAL IMPLEMENTATION · DETERMINISTIC FIXTURE VERIFIED |
| Strategy Matrix Phase 11 T539/P638 Zone-1 iterative exact 1-exchange replication R1 | [research/matrix-native-results/strategy-matrix-phase11-t539-p638-zone1-iterative-exact-1exchange-replication-v1-report.md](research/matrix-native-results/strategy-matrix-phase11-t539-p638-zone1-iterative-exact-1exchange-replication-v1-report.md) | COMPLETE · DRAFT PR OPEN |
| B649 K20 canonical single-count reconciliation R1 | [research/matrix-native-results/b649-k20-canonical-single-count-reconciliation-r1.json](research/matrix-native-results/b649-k20-canonical-single-count-reconciliation-r1.json) | CORRECTED ANALYTICAL AUTHORITY · PILOT / CP-SAT NOT RUN |
| 第三方套件授權與 attribution | [provenance/third-party-notices.md](provenance/third-party-notices.md) | CURRENT |
| API 契約 | [../contracts/](../contracts/) | CURRENT |
| AI agent context（repo-local Worker context、安全邊界、runbook） | [../.ai/ai-context/PROJECT_PROFILE.md](../.ai/ai-context/PROJECT_PROFILE.md) | CURRENT |

## 治理規則

1. 新增文件必須掛進本頁路由表，否則視為散落。
2. 文件被取代時標 `SUPERSEDED` 並連到新位置，不直接刪除。
3. LotteryNew 在 pinned commit 沒有 canonical `wiki/README.md`；舊知識入口以
   [wiki 完整性稽核](audits/lotterynew-wiki-integrity.md)記錄的實際路徑為準。兩邊**不重複內容**，跨系統引用一律走連結。
