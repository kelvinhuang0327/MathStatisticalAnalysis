# 系統架構

狀態：CURRENT ｜ 建立：2026-07-15（P600B 骨架）

## 分層

```text
Frontend (Vue3 + TS)
   │  versioned API contract（contracts/openapi.json → 生成 TS types）
Interfaces (FastAPI routes / CLI)          ← 薄殼、composition root
   │
Application (use cases / ports / DTO)
   │
Domain (draws / strategies / lifecycle)    ← 純模型，零外部依賴
   ▲
Infrastructure (persistence / snapshot / scheduler)  ← 實作 ports
```

## 強制執行的架構邊界

依賴方向與策略目錄不變式以程式測試為準：
[`tests/architecture/test_dependency_rules.py`](../../tests/architecture/test_dependency_rules.py)、
[`tests/unit/test_strategy_catalog.py`](../../tests/unit/test_strategy_catalog.py)。
修改邊界時更新測試與程式；本文件不重複列出測試已檢查的規則。

## 與舊系統的關係

- LotteryNew 唯讀；資料經 hash-pinned snapshot 匯入（`tools/import_snapshot.py`）。
- Parity 由 characterization tests 對 golden 檔驗證，不跨 repo import。
- 可重現性條款見 ADR-0003。
