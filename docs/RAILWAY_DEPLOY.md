# Railway 部署指南

本專案以 `Dockerfile` + `start.sh` 部署。Railway 偵測到 Dockerfile 會自動使用，不需額外設定檔。

> Railway 的 `railway.json`（Config as Code）已被官方標示為 deprecated，舊服務僅支援到 2027-01-01，
> 所以本專案不依賴它；以下設定一律在 Railway 網頁介面完成。

## 0. 搬家前（重要）

1. **確認券商實際持倉**：服務停止期間沒有程式在管停損。先在永豐 App 確認 TMF 有無部位。
2. **保留部位資料**：若舊資料庫還能連，匯出 `virtual_positions` 與 `trade_history`，匯入新資料庫。
   - 這兩張表是重啟還原（進場價、停損、trade_id）與每 5 分鐘對帳的依據。
   - 若舊資料無法取回、而券商目前**有**部位：先手動處理部位，或在新資料庫的 `virtual_positions`
     手動寫入一列與券商一致的部位（`average_cost` 填實際成交均價），否則對帳會持續發出「部位不同步」警報。
   - 若券商**沒有**部位，空資料庫即可，`start.sh` 會自動建表。

## 1. 建立服務

1. Railway → **New Project** → **Deploy from GitHub repo** → 選 `Futures-Trading-System`，分支選 `main`。
2. 在同一個 Project 內 **+ New → Database → PostgreSQL**。

## 2. 服務設定（Service → Settings）

| 項目 | 建議值 | 原因 |
|---|---|---|
| Region | **Southeast Asia (Singapore)** | 離台灣最近 |
| Replicas | **1** | 只能有一個交易實例 |
| Restart Policy | **Always** | 交易程式在前景，當掉即重啟容器 |
| Networking → Generate Domain | 開啟 | 對外開放 Streamlit 儀表板（使用 `$PORT`） |

## 3. 環境變數（Service → Variables）

| 變數 | 說明 |
|---|---|
| `DATABASE_URL` | 填 `${{Postgres.DATABASE_URL}}`（引用同 Project 的 PostgreSQL） |
| `API_KEY` / `SECRET_KEY` | Shioaji API 金鑰 |
| `CERT_BASE64` | `.pfx` 憑證的 base64：本機執行 `python scripts/generate_base64_cert.py certs/Sinopac.pfx` 取得 |
| `CERT_PATH` | 例如 `/tmp/Sinopac.pfx`（程式會把 `CERT_BASE64` 還原到暫存目錄，只取檔名） |
| `CERT_PASS` | 憑證密碼 |
| `DISCORD_WEBHOOK_URL` | Discord 通知 |
| `SIMULATION` | 實盤 `false`；想先用模擬環境驗證可設 `true` |
| `ENABLE_TRIPLE_CONFIRM` | 選填，**預設啟用**；設 `false` 可停用 Triple-Confirm |
| `ENABLE_MXF` | 選填，**預設暫停**（回測虧損）；設 `true` 恢復門神一號 |
| `ENABLE_BNF` | 選填，**預設暫停**（回測虧損）；設 `true` 恢復 BNF-B |

> 策略停用時若資料庫仍有該策略的部位，會以「只出場」模式繼續管理停損直到平倉，不會讓部位無人看管。

## 4. 重新部署時不會重複下單

Railway 重新部署時，新舊容器會短暫重疊。為避免兩個實例同時交易，`src/instance_lock.py`
會在啟動時取得 PostgreSQL advisory lock，**拿到鎖才登入券商**；舊容器結束（連線關閉）時鎖自動釋放，
新容器才接手。部署 log 會看到：

```
⏳ [InstanceLock] 另一個交易實例仍持有鎖，等待中...
🔒 [InstanceLock] 已取得單一實例鎖，開始交易流程。
```

若執行中失去鎖且無法重新取得，程式會發 Discord 警報並自行結束。

## 5. 上線後檢查

- 部署 log 出現 `登入與 CA 憑證啟用成功`、`鎖定合約: ...`、`歷史資料載入完畢`。
- 每分鐘有 `[Monitor]` 行情日誌；每 5 分鐘有 `✅ 週期對帳成功`。
- 有持倉時重啟，應收到 ♻️ 重啟還原通知，且部位不會被立刻平倉。

## 注意事項

- **API 金鑰 IP 白名單**：若永豐 API 金鑰有綁定 IP，Railway 預設的對外 IP 不固定；
  需改用 Railway 的固定對外 IP 功能（付費方案），或取消 IP 綁定。
- **儀表板也會登入 Shioaji**：`app.py` 另外建立一個 API 連線查權益數，與交易程式是兩個 session。
