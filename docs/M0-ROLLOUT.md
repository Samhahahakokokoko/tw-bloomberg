# M0 上線步驟：備份 → 部署 → 復原

狀態：**程式已備妥，尚未推送、尚未部署。** 以下步驟等人核准後才執行。

## 這次改了什麼

| 項目 | 以前 | 之後 |
|---|---|---|
| 網頁與 API | 知道網址就能讀寫所有人的持股、開關熔斷 | 全部要登入。只有 `/health`、`/webhook`、`/webhook_ping` 和 LINE 要抓的圖片 `/static/reports/` 不用 |
| 登入方式 | 無 | 瀏覽器會跳出帳密視窗：帳號隨意，密碼是 `ADMIN_API_TOKEN`。程式呼叫用 `X-Admin-Token`。沒設定密碼就全部關閉 |
| 日記、我的最愛、價格區間、推播開關、AI 權重、選股紀錄、本機 SQLite | 容器磁碟，每次部署就消失 | Railway volume。沒掛 volume 就拒絕啟動，舊版會繼續跑 |
| `tvdatafeed` | 來源 repo 已消失，無法建置 | 移除；查價改走程式原有的 yfinance → TWSE 備援 |

| 排程、啟動工作、LINE 訊息、網頁與 API | 一啟動就開始 | 設 `PAUSE_WRITES=1` 時全部停住，用來放回檔案和做最後備份；拿掉後恢復 |
| `/recommend` | 沒有資料時拿示範股票當推薦 | 說明暫時無法提供 |
| `LINE_CHANNEL_SECRET` 空白 | 任何人都能偽造訊息 | webhook 拒收 |

其他 LINE 指令的行為沒有改。持股等資料庫內容沒有改。

## 為什麼可以直接部署，不用暫停（2026-12-13 改寫）

- 已唯讀核對線上：版本 `32f3f1a`、網站服務沒有 Volume、資料庫是 PostgreSQL 18。容器裡**沒有任何使用者檔案**：`/app` 和 Git 完全相同。要保住的資料只有資料庫。
- 新舊版用**同一個資料庫**，這次沒有改資料表結構。部署不會換掉資料庫，所以備份之後新增的資料仍在線上。
- 所以不需要 SSH，也不需要暫停。`PAUSE_WRITES=1` 保留給日後真的要放回檔案時使用。
- 舊映像檔 Hobby 方案只保留 **72 小時**，上線後三天內要驗收完。

## 0. 事前準備（不影響線上）

1. GitHub → Actions，停用會自動推 main 的 `auto_maintain`、`self_improve`、`daily_enhance`、`weekly_enhance`、`line_agent`，以及會因 401 失敗的 `auto_test`。
2. 產生登入密碼存進密碼管理員，**不要貼到聊天或 repo**：`python -c "import secrets; print(secrets.token_urlsafe(32))"`
3. 確認 Variables 裡 `LINE_CHANNEL_SECRET` 有值，且沒有 `REPORT_HISTORY_DB`、`FAV_DIR`、`QUANT_FEEDBACK_PATH`、`QUANT_DB_URL`、`SIGNAL_DB_URL`、`STATIC_DIR`、`DATA_DIR`。只看，不要改：改變數會重新部署。

## 1. 備份（沒通過就停）

雙擊 `C:\twb-backup\備份資料庫.cmd`，貼上 Postgres 的 `DATABASE_PUBLIC_URL`。它只讀取，並在沒有網路的環境還原，逐表比對內容、結構與序號。看到「備份完成，已還原驗證」才算通過。之後每天自動執行，結果在 `C:\twb-backup\備份狀態.txt`。

上線當天要有一份當天通過的備份，並用新版在離線環境接上還原出來的資料庫啟動一次。

## 2. 推送

把 `fix/m0-containment` 合併到 `main` 並推送。新版因為沒有 Volume 會拒絕啟動，**舊版繼續跑**，這是預期的。

## 3. 上線

1. 再核對一次容器：`/app/data` 底下仍沒有 `journals`、`favorites`、`*.json`、`*.db`，`/app` 的檔案仍和 Git 相同。**多出任何檔案就停**，先處理那些檔案。
2. 再跑一次備份，等它通過。
3. 在網站服務新增 Volume，掛載路徑 `/app/data`，同時設定 `ADMIN_API_TOKEN`，**一起部署一次**。
4. 部署紀錄要有 `User files: /app/data`，而且是剛推送的 commit。

切換時會中斷一小段時間（實際長短沒有量過）。這段時間傳給 LINE 的訊息可能沒有處理，需要重傳。**不要為此打開 LINE 的 Webhook redelivery**：程式還沒有用 `webhookEventId` 去除重複，同一個指令可能執行兩次。

## 4. 驗收（72 小時內）

| 檢查 | 預期 |
|---|---|
| `/health` | 200 |
| `/api/portfolio`、`/api/alerts`、`/docs`、`/`（未登入） | 401 |
| 瀏覽器輸入密碼 | 儀表板與持股頁正常，筆數和備份相符 |
| LINE 送 `/help`、`/p`、`/status`、`/recommend` | 正常；沒有資料時會說明，不會出現 401 |
| 新增一筆測試日記，按 **Restart** 後再查 | 還在；確認後刪掉 |
| 隔天 02:00 內建資料庫備份的紀錄 | 不再出現版本不合。有沒有上傳成功要看 Google Drive 設定 |
| 上線後再跑一次本機備份 | 通過 |

## 5. 出事怎麼復原

| 狀況 | 做法 |
|---|---|
| 新版建置或啟動失敗 | 查紀錄修正後再部署。還沒掛 Volume 時舊版仍在跑 |
| 新版能跑但某些功能壞了 | **不要退回舊版**，從本分支往前修。退回會讓所有人的持股又變成公開 |
| 非退回不可（72 小時內） | 先在 Networking **移除公開網域**，確認網址打不開，再 Rollback。**只退程式，不要還原資料庫**，還原會蓋掉備份後的新資料 |
| 資料庫內容不對 | 先停服務，把備份還原到**新的**資料庫比對，不要直接蓋掉線上的 |
| 忘記密碼 | 換一個新的 `ADMIN_API_TOKEN` 再部署 |

## 已驗證與未驗證

**本機已驗證：** Dockerfile 在目前的基礎映像建置成功（原本的套件來源和新的基礎系統不合，已固定版本）；新版在離線的 PostgreSQL 18 上啟動，未登入 401、登入 200，內建備份的 `pg_dump` 可以匯出；31 項測試通過（`e9412b3`，之後只改 Dockerfile 與文件）；備份程式在 PostgreSQL 16 與 18 上通過全部情況。

**沒有驗證：** 正式資料庫的備份還沒做過；Railway 上的部署、中斷時間，以及有外網時的行情抓取。

**仍存在的限制：** `/static/reports/` 的圖片必須公開，LINE 才抓得到；檔名已加上亂碼，猜不到。
