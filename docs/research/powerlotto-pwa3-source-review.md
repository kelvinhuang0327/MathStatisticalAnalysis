# 威力彩跨彩種方法：原始呼叫與對票審查

本次使用來源快照 `49a25eff`，把第一區號碼範圍調為 1–38、每注 6 個，使用威力彩的歷史期別。固定樣本以 `random.Random(20261226)` 從有至少 500 期前史的期別抽出 99 期，另加 104000011；共 100 期，均不晚於 114000065。每次只把目標期之前的開獎資料交給預測器。票面比較包含注數、注的順序和每注號碼。

來源程式使用的資料庫以因果歷史資料替身提供；原始靜態規則檔與參數照原樣讀取，僅改第一區號碼範圍。原始 `common` 可能退回讀取不受本次邊界約束的排程歷史，因此隔離執行器保留靜態規則路徑並禁止進入該備援。表中行號指來源快照的檔案，不是產品移植檔。來源結果若因缺檔、依賴或逾時無法得到，不能當成同票。

| 方法後綴 `power_biglotto_` | 原始入口與呼叫、歷史順序、窗口與預設值 | 亂數 | 暫定結論 |
| --- | --- | --- | --- |
| `attention_replay_1bet` | `ai_lab/scripts/attention_replay_predictor.py:14,19,43,81,113`；舊到新，近 15 期；先載入模型與資料集 | 模型相關；輸出權重回退為固定值 | 無法執行：快照缺模型與資料檔，環境亦無 torch；不可跳過載入冒稱同票 |
| `cold_hunter_1bet` | `lottery_api/models/cold_hunter_predictor.py:30,47`；新到舊、全歷史；預設 3 熱、1 溫、2 冷；遺漏分界為熱 ≤3、溫 4–9、冷 ≥10 | 無 | 100 期差異 0 |
| `core_satellite_12bet` | `lottery_api/engine/core_satellite.py:47,53,179,335,337,339,343,346`；舊到新、30 期；CLI 預設中頻、3 注、3 錨點 | 建立未釘種子 RNG；候選池足夠時不需隨機補號 | 設定差異：原始預設 3 注，產品組合四種設定為 12 注 |
| `deviation_2bet` | `tools/predict_biglotto_deviation_2bet.py:73,94,158`；舊到新、50 期，熱／冷偏差門檻分別為 +1／−1 | 無 | 100 期差異 0 |
| `dynamic_frequency_1bet` | `tools/dynamic_frequency_predictor.py:21,28,39,67`；舊到新；候選窗口 30/50/100/200/300、回看 50 期 | 無 | 100 期差異 0 |
| `echo_2bet` | `tools/predict_biglotto_echo_2bet.py:66,87,136,214,266`；舊到新；窗口 50、echo 權重 0.25 | 無 | 100 期差異 0 |
| `elite_7bet` | `tools/predict_biglotto_elite7.py:25,43,59,78`；原呼叫保留資料庫新到舊順序，再取尾端 50/100/100/200/100/110 期，最後加共識注；統計參數由 `config/prediction_config.yaml:123,133` 讀取 | 有；統計注以歷史長度設定種子後抽樣（`lottery_api/models/unified_predictor.py:2763,2764,2777`） | 100 期差異 0 |
| `gap_pressure_1bet` | `lottery_api/models/gap_pressure.py:25,34,129`；預測入口按日期必要時反轉為舊到新；全歷史、壓力門檻 1.3、sigmoid 陡度 3、預設不額外排除 | 無 | 100 期差異 0 |
| `gemini_phase2_7bet` | `tools/verify_gemini_phase2_claim.py:38,76,108,137,154,184,216,250,276`；舊到新；七方法依原順序；頻率 50、趨勢 20/50、統計 100 | 票面方法無；腳本另有隨機基準模擬 | 100 期差異 0 |
| `graph_predictor_1bet` | `ai_lab/scripts/graph_predictor.py:15,19,36,55,80,107`；舊到新、全歷史；衰減 0.02、阻尼 0.85、20 次迭代、前 15 候選 | 無 | 100 期差異 0 |
| `high_prize_trend_7bet` | `ai_lab/scripts/high_prize_trend_optimizer.py:17,23,26,54,70,72`；舊到新、全歷史；建構子預設 λ=0.05、一注；七個 λ 是獨立測試設定 | 無 | 設定差異：原始預設一注，產品將七個 λ 合為七注 |
| `hot_cooccurrence_1bet` | `tools/hot_cooccurrence_analyzer.py:42,51,56,85,194,252`；舊到新；熱號 50、共現 100、共現權重 0.3 | 無 | 100 期差異 0 |
| `moderate_rank_1bet` | `lottery_api/models/cold_hunter_predictor.py:30,549`；新到舊、全歷史；排除上期，熱排名 `(5,15)`、冷遺漏 `(8,14)` | 無 | 100 期差異 0 |
| `must_hit_top6_1bet` | `tools/backtest_must_hit.py:28,32,39,88`；舊到新、近 50 期；主程式測試含 top 6，函式預設 top 10 | 無 | 呼叫矛盾：原始預設取 10 與主程式取 6 各跑 100 期；取六差異 0，取十皆為十號，不等於六號票 |
| `optimized_ensemble_1bet` | `lottery_api/models/optimized_ensemble.py:16,39,60,75,100`；舊到新；動量 5、熵 150、遺漏迴圈全歷史，預設一注；大樂透設定權重 0.4/0.3/0.2、熵倍率 40、遺漏區間 6–12、重號倍率 1.2 | 無 | 100 期差異 0 |
| `p0_echo_2bet` | `tools/quick_predict.py:287,423`；舊到新、50 期；echo boost 1.5 | 無 | 100 期差異 0 |
| `pure_cold_1bet` | `lottery_api/models/cold_hunter_predictor.py:30,456`；新到舊、全歷史；預設 top 6 | 無 | 100 期差異 0 |
| `rebound_aware_1bet` | `lottery_api/models/cold_hunter_predictor.py:30,187,241`；新到舊；遺漏用全歷史、回擺看近 10 期，連續門檻 3、大號上限 2 | 無 | 100 期差異 0 |
| `short_window_deviation_1bet` | `lottery_api/models/cold_hunter_predictor.py:30,125`；新到舊；預設 50 期、遺漏權重 0.25 | 無 | 100 期差異 0 |
| `smart_2bet` | `tools/predict_big_lotto_smart_2bet.py:17,24,39,46,61`；資料庫新到舊；第一注頻率窗口 50，第二注偏差用全歷史 | 無 | 100 期差異 0 |

對照組使用相同 100 期：`power_biglotto_asm_3bet` 原始來源與產品有 100 期不同；`power_biglotto_backtest_10bet` 原始流程在產品設定下差異為 0。後者來源 `tools/backtest_10bet_biglotto.py:14,24,30,38,47` 依序呼叫七種方法並加三個趨勢變體；產品固定趨勢 λ 為 0.01、統計方法的和值倍率為 0.4、奇偶容差為 2（見 `src/lottolab/strategies/adapters/powerlotto_biglotto_core.py:147,440`）。若只調整趨勢，來源因設定載入回退而在統計注有 25 期差異；對照重跑才另外套入產品的完整統計設定。這個設定調整僅用於指定的對照組。

上述僅是來源對票；不代表策略具備預測力。七種原本通過的方法及本次新增方法的啟用，必須以隔離暫存庫、逐列核對及正式匯入檢查為準。
