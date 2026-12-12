# M0 上線步驟：備份 → 部署 → 復原

狀態：**程式已備妥，尚未推送、尚未部署。** 以下步驟等人核准後才執行。

## 這次改了什麼

| 項目 | 以前 | 之後 |
|---|---|---|
| 網頁與 API | 知道網址就能讀寫所有人的持股、開關熔斷 | 全部要登入。只有 `/health`、`/webhook`、`/webhook_ping` 和 LINE 要抓的圖片 `/static/reports/` 不用 |
| 登入方式 | 無 | 瀏覽器會跳出帳密視窗：帳號隨意，密碼是 `ADMIN_API_TOKEN`。程式呼叫用 `X-Admin-Token`。沒設定密碼就全部關閉 |
| 日記、我的最愛、價格區間、推播開關、AI 權重、選股紀錄、本機 SQLite | 容器磁碟，每次部署就消失 | Railway volume。沒掛 volume 就拒絕啟動，舊版會繼續跑 |
| `tvdatafeed` | 來源 repo 已消失，無法建置 | 移除；查價改走程式原有的 yfinance → TWSE 備援 |

LINE Bot 的指令與行為沒有改。持股等資料庫內容沒有改。

## 為什麼順序不能換

- **任何一次部署或重啟，都會清掉舊容器裡的檔案。** 所以第 3 步確認備份完整之前，不要改環境變數、不要掛 volume、不要推 main。
- **舊版已經無法重新建置。** 出事只能用 Railway 保留的舊映像檔退回，Hobby 方案只保留 **72 小時**。上線後三天內要驗收完。

預估停機 20–40 分鐘。建議週六上午，避開排程。

## 0. 事前準備（不影響線上）

1. 在 Railway 後台記下：目前部署的 commit、服務名稱、服務網址，以及服務是否已經有 Volume。
2. 安裝 Railway CLI 並登入：`railway login`，再 `railway link` 選 `focused-radiance`。
3. GitHub → Actions，逐一停用（Disable workflow）：`auto_maintain`、`self_improve`、`daily_enhance`、`weekly_enhance`、`line_agent`。這些會自動改程式碼推 main，觸發部署。另外 `auto_test` 會檢查 `/api/quote/2330`，上線後會因為 401 顯示失敗，屬預期，也一併停用。
4. 產生登入密碼，存進密碼管理員，**不要貼到聊天或 repo**：
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`
5. 本機建立只有自己看得到的備份資料夾，例如 `C:\twb-backup`。裡面會有使用者持股與 LINE id，不要放雲端同步資料夾，也不要放進任何 repo。

## 1. 暫停寫入

LINE Developers Console → Messaging API → 關閉 **Use webhook**。從這裡到第 6 步，Bot 不回應；使用者不會在備份之後又寫入新資料。

## 2. 取出檔案與資料庫

以下 `<服務>`、`<資料庫服務>` 換成第 0 步記下的名稱；`<服務網址>` 是 `xxx.up.railway.app`。

**程式服務：** 執行 `railway ssh -s <服務>` 進入容器，在裡面貼上：

```sh
pwd; ls -laR /app/data; ls -la /app/*.json /app/*.db
cd /app && tar czf /tmp/twb-files.tgz -C /app/data . -C /app $(ls quant_feedback.json quant_signals.db quant_dev.db quant_factor_weights.json alpha_registry_cache.json 2>/dev/null)
sha256sum /tmp/twb-files.tgz; tar tzf /tmp/twb-files.tgz | grep -vc '/$'
```

**資料庫服務：** 執行 `railway ssh -s <資料庫服務>`，在裡面貼上（在資料庫容器裡匯出，版本一定相符，密碼也不會出現在本機）：

```sh
pg_dump -Fc "$DATABASE_URL" -f /tmp/twb.dump && sha256sum /tmp/twb.dump
```

**回到本機下載。** 資料庫服務沒有公開網址，要在 Railway 後台按 Ctrl+K → Copy Service Instance ID：

```powershell
scp <服務網址>@ssh.railway.com:/tmp/twb-files.tgz C:\twb-backup\
scp <資料庫服務實例ID>@ssh.railway.com:/tmp/twb.dump C:\twb-backup\
Get-FileHash C:\twb-backup\* -Algorithm SHA256
```

- `pwd` 不是 `/app` 時，把上面指令裡的 `/app` 全部換成實際路徑。
- 不要用 PowerShell 的 `>` 存備份，會破壞二進位檔；一律用 `scp`。

## 3. 確認備份真的能用（沒通過就停）

1. 兩個檔案的 SHA256 和容器裡顯示的相同。
2. 解開 `twb-files.tgz`，檔案數相同，`journals`、`favorites` 打得開。**若資料夾是空的，先停下來查**：可能是上次部署時就已經清掉。
3. 在本機還原資料庫（`16` 換成線上的主要版本）：

```powershell
docker run -d --name twb-check --network none -e POSTGRES_PASSWORD=x pgvector/pgvector:pg16
docker cp C:\twb-backup\twb.dump twb-check:/tmp/
docker exec twb-check createdb -U postgres check
docker exec twb-check pg_restore -U postgres --no-owner --no-acl -d check /tmp/twb.dump
docker exec twb-check psql -U postgres check -c "select (select count(*) from portfolio) portfolio, (select count(*) from watchlist) watchlist, (select count(*) from trade_log) trade_log, (select count(*) from subscribers) subscribers"
```

4. 同一句查詢在線上資料庫跑一次（只讀），筆數要相同。
5. 另外在 Railway 的 Postgres → Backups 按一次手動備份。

## 4. 部署

1. 在服務上新增 Volume，**掛載路徑填 `/app/data`**。用這個路徑，退回舊版時舊程式會讀到同一份檔案。
2. 設定變數 `ADMIN_API_TOKEN`（第 0 步的密碼）。其他變數不動；確認 `LINE_CHANNEL_SECRET` 有值。
3. 把 `fix/m0-containment` 合併到 `main` 並推送，Railway 會自動部署。
4. 看部署紀錄，應出現 `User files: /app/data`。出現 `No Railway volume is attached` 代表第 1 步沒生效；舊版仍在跑，補掛再部署即可。

## 5. 放回檔案

1. 本機：`scp C:\twb-backup\twb-files.tgz <服務網址>@ssh.railway.com:/app/data/`
2. `railway ssh -s <服務>` 進入容器，貼上：`cd /app/data && tar xzf twb-files.tgz && rm twb-files.tgz && find . -type f | wc -l`
3. 本機：`railway restart -s <服務>`

一定要重啟：推播開關等設定只在啟動時讀取。

## 6. 驗收（全部通過才開放）

| 檢查 | 預期 |
|---|---|
| `curl.exe -s -o NUL -w "%{http_code}" https://<服務網址>/health` | 200 |
| 同上，`/api/portfolio`、`/api/alerts`、`/docs`、`/` | 401 |
| 用瀏覽器開網頁，輸入密碼 | 儀表板與持股頁正常 |
| `find /app/data -type f` 的檔案數 | 不少於備份 |
| 打開 LINE **Use webhook**，送 `/help`、`/p`、`/journal list`、`/myfav` | 正常，舊資料都在 |
| 新增一筆測試日記，再 `railway restart`，重新查詢 | 還在；確認後刪掉 |

最後在服務的 Backups 分頁開啟 volume 的每日備份；Postgres 的每日備份也一起開。

## 7. 出事怎麼復原

| 狀況 | 做法 |
|---|---|
| 新版建置或啟動失敗 | 不用做事，舊版還在跑。查紀錄修正後再部署 |
| 新版能跑但 LINE 壞了（72 小時內） | Railway → Deployments → 前一版 → **Rollback**。volume 留著不要拆，舊版會讀同一份檔案。**退回後持股 API 又會變成公開**，所以要盡快修好再上 |
| 超過 72 小時 | 舊映像檔已刪，舊版也無法重建。從本分支往前修 |
| 日記或我的最愛不見 | 重做第 5 步。會覆蓋上線後新寫的檔案，先用第 2 步的指令再備份一次 |
| 資料庫內容不對 | 這次沒有改資料庫結構或內容。先停服務，把 `twb.dump` 還原到**新的**資料庫比對，不要直接蓋掉線上的 |
| 忘記密碼 | 換一個新的 `ADMIN_API_TOKEN` 再部署 |

完成並穩定後，刪掉容器 `/tmp` 裡的匯出檔（重新部署後會自動消失）和本機 `twb-check` 容器。`C:\twb-backup` 留到合併完成。

## 已驗證與未驗證

**已在本機用測試資料驗證：** 乾淨的 Python 3.11 能完成建置；22 項測試通過；Chrome 登入後舊網頁、持股頁與即時連線正常；舊版匯出 → 新版還原 → 再部署，11 個檔案內容逐位元相同；資料庫匯出能還原；沒有 volume 時拒絕啟動；退回舊版後讀得到新版寫入的日記。

**沒有驗證：** Railway 上的實際操作（本機用 Dockerfile 建置，線上用的是 RAILPACK）、線上環境變數、線上是否已有 volume、實際資料量，以及有外網時的行情抓取。

**仍存在的限制：** `/static/reports/` 的圖片必須公開，LINE 才抓得到；檔名是時間，理論上可以猜到。
