# 台指選擇權盤中 IV 分析 → Telegram（GitHub Actions 版）

每個交易日盤中每 5 分鐘抓期交所行情，計算價平 CALL/PUT 隱含波動率（IV），
用三級反轉訊號判讀，觸發訊號或在摘要時間把分析傳到你的 Telegram 機器人。

## 訊號定義（2026-12-16 盤中反轉研究）

- **A 底部背離（一級預警）**：價格創區間新低，但 Put IV 低於 10 分鐘前，
  Call 成交活動增加、Put 成交活動減少。
- **B 筆數轉折（二級反轉確認）**：C/P 比由 <1 轉為 ≥1，期貨上漲且 Put IV 下降。
- **C 上漲加速（三級加速確認）**：C/P ≥2 且前一期 ≥1，期貨上漲並突破前兩區間高點。

重要觀念：IV 不是方向指標，雙邊 IV 下降也可伴隨強勢反彈，不要把 Call IV 急升
當必要多方條件；成交活動不是主動買賣方向；訊號在區間結束後才可得知；
單日樣本有過度配適風險，訊息非投資建議。

**成交量 vs 成交筆數**：即時公開資料只能取得累計成交量，拿不到成交筆數，
所以 C/P 比用「成交量增量」近似成交活動，訊息中會明確標註，不會混稱筆數。

## 特別狀況警報（日盤與夜盤）

除了 A/B/C 觸發/失效，以下狀況會馬上通知（同一事件不重複轟炸，
嚴重程度升級才再通知，狀態記錄在 state.json）：

- 台指期 5 分鐘漲跌超過約 300 點（夜盤約 15 分鐘 400 點）
- CALL/PUT IV 單區間變化超過約 5 個百分點（夜盤 8 個百分點），
  或 IV 創當日新高/新低伴隨價格破低/破高
- Put 偏斜異常擴大（單區間擴大 3 個百分點以上）
- C/P 成交量增量比 ≥3 或 ≤0.33（夜盤需伴隨價格明顯移動）
- 結算日 13:00 後異常波動
- 資料抓取連續失敗 3 次（通知監控可能中斷；但若 GitHub Actions 本身
  或 Telegram 故障，程式可能傳不出訊息，無法保證通知送達）

## 夜盤監控

夜盤（交易日 15:00–隔日 05:00，週五夜盤到週六 05:00）只通知特別狀況，
不跑 A/B/C 訊號，門檻較高，訊息會標明夜盤。夜盤排程每 15 分鐘一次
（日盤每 5 分鐘），原因是 Actions 分鐘數：日盤每天約 59 次 + 夜盤約 57 次，
每次約 1 分鐘，月用量約 2,500 分鐘，超過 private repo 免費額度 2,000 分鐘。
調整方式：改用 public repo（Actions 免費不限分鐘，Secrets 不公開），或把夜盤
cron 改為 `*/30`（分鐘數約減半，但警報延遲最久 30 分鐘），或關閉夜盤兩行 cron。

## 部署步驟

1. **建立 repo**：在 GitHub 新增一個 repo（建議 private）。把本資料夾所有檔案
   上傳，保留 `.github/workflows/txo-iv.yml` 的目錄結構。
   注意：網頁上傳時 `.github` 是隱藏資料夾，建議用 git push 或 GitHub Desktop。
2. **準備 Telegram 資料**
   - Bot Token：向 @BotFather 取得。**舊 Token 若曾外洩（貼在對話等），
     必須先 Revoke 換新 Token**，只用新 Token。
   - Chat ID：先在 Telegram 對你的機器人按 Start 並傳一句話，再用瀏覽器開
     `https://api.telegram.org/bot<TOKEN>/getUpdates`，找 `"chat":{"id":...}` 的數字。
3. **設定 Secrets**：repo → Settings → Secrets and variables → Actions →
   New repository secret，新增兩個：
   - `TELEGRAM_BOT_TOKEN` = 新 Token
   - `TELEGRAM_CHAT_ID` = Chat ID
   Token 只放 Secrets，**不要寫進程式碼、不要貼到對話或 commit 訊息**。
4. **手動測試**：repo → Actions → 「台指選擇權盤中 IV 分析」→ Run workflow，
   勾選 force_send。成功後 Telegram 會收到一則分析訊息。
5. **自動排程**：之後週一至週五台灣時間 08:45–13:35 每 5 分鐘自動執行，
   觸發 A/B/C 訊號或摘要時間（08:50、09:30、10:30、11:30、12:30、13:20）
   才傳訊息，其餘只累積狀態。

## 排程與額度說明

- GitHub cron 用 UTC，workflow 已換算（UTC 00:45–05:35 = 台灣 08:45–13:35）。
- **GitHub cron 常延遲**數分鐘，尖峰時可能更久，訊號時間僅供參考，不要當即時下單依據。
- 每 5 分鐘執行是為了配合 5 分鐘區間訊號邏輯（10 分鐘前比較、前三區間低點）。
  日盤每天約 59 次、夜盤（每 15 分鐘）約 57 次，每次約 1 分鐘，
  月用量約 2,500 分鐘，超過 private repo 免費額度每月 2,000 分鐘（GitHub Free）。
  建議 public repo（Actions 免費不限分鐘）或依上方夜盤章節調降頻率。
- 狀態檔 `state.json` 用 Actions cache 跨執行保存，不 commit 回 repo。
  Cache 超過 7 天未使用會被清除，當天訊號歷史會重新累積，屬正常現象。

## 資料來源與限制

- 主要：期交所行情資訊網 `mis.taifex.com.tw` 公開 API（getQuoteList），
  抓台指期與最近到期台指選擇權價平附近報價，Black-76 反推 IV（利率 0，
  T = 距到期日曆時間/365）。
- 備援：即時來源失敗時改用期交所 OpenAPI 每日行情（前一交易日結算價），
  訊息會明確標示「非即時」，不會編造數字。
- 期交所網站偶有 520 錯誤或限流，程式會自動重試並切換備援。
- 假日休市時排程仍會執行，但程式判斷不在交易時段就不傳訊息
  （手動觸發 force_send 除外）。

## 本機測試

```bash
pip install -r requirements.txt
python main.py --self-test     # IV 計算驗證
DRY_RUN=1 python main.py       # 抓資料算訊息，只印不傳
```

## 常見問題

- **沒收到訊息**：先手動 Run workflow 看 log；確認 Secrets 名稱拼字正確；
  確認已對機器人按 Start（沒 Start 機器人不能主動傳訊息給你）。
- **訊息顯示備援資料**：期交所即時站當下異常，下一輪通常恢復。
- **訊號一直未成立**：需要累積至少 4 個區間（約 20 分鐘）才能判讀 A 訊號，
  開盤初期歷史不足屬正常。
