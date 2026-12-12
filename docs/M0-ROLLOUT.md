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

## 為什麼順序不能換

- **任何一次部署或重啟，都會清掉舊容器裡的檔案。** 所以第 3 步確認備份完整之前，不要改環境變數、不要掛 volume、不要推 main。
- **關掉 LINE webhook 停不了舊版。** 舊版的排程和公開 API 仍會寫資料，而且舊版沒有暫停開關。所以備份分兩次：第 2 步先備份檔案和資料庫，第 5 步在新版**暫停狀態**下再備份一次資料庫，那一份才是最終版。
- **舊版已經無法重新建置。** 最後手段是用 Railway 保留的舊映像檔退回，Hobby 方案只保留 **72 小時**。上線後三天內要驗收完。

預估停機 20–40 分鐘。建議週六上午，避開排程。

## 0. 事前準備（不影響線上）

1. 在 Railway 後台記下：目前部署的 commit、服務名稱、服務網址，以及服務是否已經有 Volume。**如果已經有 Volume，先停下來**：第 3、4 步的順序不適用（新版會直接啟動、不會暫停），而且**改任何變數都會重新部署**，可能先清掉還沒備份的檔案。什麼都不要改，先記下 volume 的掛載路徑，重新排好步驟再開始。
2. 把備份專用的 SSH 公鑰加到 Railway → Account Settings → SSH Keys。記下程式服務的網址 `xxx.up.railway.app`，或按 Ctrl+K → Copy Service Instance ID。不需要 Railway CLI。
3. GitHub → Actions，逐一停用（Disable workflow）：`auto_maintain`、`self_improve`、`daily_enhance`、`weekly_enhance`、`line_agent`。這些會自動改程式碼推 main，觸發部署。另外 `auto_test` 會檢查 `/api/quote/2330`，上線後會因為 401 顯示失敗，屬預期，也一併停用。
4. 產生登入密碼，存進密碼管理員，**不要貼到聊天或 repo**：
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`
5. 看服務的 Variables。若有 `REPORT_HISTORY_DB`、`FAV_DIR`、`QUANT_FEEDBACK_PATH`、`QUANT_DB_URL`、`SIGNAL_DB_URL`、`STATIC_DIR`、`DATA_DIR` 任何一個，**先停下來**：檔案不在預設位置，備份工具也會拒絕執行。確認 `LINE_CHANNEL_SECRET` 有值。
6. 本機建立只有自己看得到的備份資料夾，例如 `C:\twb-backup`。裡面會有使用者持股與 LINE id，不要放雲端同步資料夾，也不要放進任何 repo。

## 1. 先停 LINE

LINE Developers Console → Messaging API → 關閉 **Use webhook**。使用者不會再寫入新的日記或持股。排程這時**還在跑**，到第 4 步才會停。建議週六 09:05 之後開始，多數排程已經跑完。

## 2. 備份並確認能還原（沒通過就停）

在本機 Git Bash 執行一個指令，`<服務網址>` 是 `xxx.up.railway.app`：

```sh
bash /c/twb-backup/tool/backup.sh <服務網址>
```

它會自動做完下面的事，任何一步不符就停止，最後出現 `BACKUP VERIFIED` 才算成功：

1. 從程式容器打包 `/app/data` 和量化檔案，下載後比對 SHA256 與檔案數。
2. 經由程式服務的 SSH 通道，在**本機**用相同版本的 `pg_dump` 唯讀匯出資料庫。密碼只放在記憶體，不顯示也不存檔。
3. 在沒有網路的本機容器還原，逐張表比對筆數。

**不要進資料庫服務的容器裡執行指令。** 演練時這樣做曾讓測試資料庫進入當機復原。

另外兩件事要人看：看備份資料夾的 `files`，確認 `journals`、`favorites` 有內容（**若是空的先停下來查**，可能上次部署時就已清掉）；在 Railway 的 Postgres → Backups 按一次手動備份。

## 3. 推送新版，再備份一次檔案

1. 把 `fix/m0-containment` 合併到 `main` 並推送。新版因為沒有 volume 會拒絕啟動，**舊版繼續跑**，這是預期的。先推送、後掛 volume，舊版才不會在空的 volume 上執行。
2. 等 Railway 顯示新版部署失敗後，立刻執行，記下最後一行顯示的資料夾：

   ```sh
   bash /c/twb-backup/tool/backup.sh <服務網址> --files-only
   ```

舊版沒有暫停開關，所以這份備份到下一步生效之間（幾分鐘）舊排程若剛好寫檔，那一筆會遺失。請在整點或半點過後 5–25 分之間做第 3、4 步，避開每 30 分鐘一次的新聞工作。資料庫不受影響，因為第 5 步會再備份一次。

## 4. 以暫停狀態部署

1. **緊接著**在服務上新增 Volume，**掛載路徑填 `/app/data`**；同時設定變數 `ADMIN_API_TOKEN`（第 0 步的密碼）和 `PAUSE_WRITES` = `1`，一起部署。
2. 確認部署的是剛推送的 commit，紀錄裡有 `User files: /app/data` 和 `PAUSE_WRITES is on`。兩行都要有，才做下一步。暫停時只有 `/health` 會回應，網頁打不開是正常的。

## 5. 放回檔案，再做最終備份

1. 放回第 3 步的檔案（`<檔案備份>` 換成那個資料夾）：

   ```sh
   bash /c/twb-backup/tool/restore_files.sh <服務網址> <檔案備份>
   ```

   它會比對 SHA256、確認服務在暫停狀態、先把 volume 現有檔案另存一份，再放回並逐檔核對。第二次執行會被擋下，因為會蓋掉之後新寫的資料。
2. 系統仍在暫停，做最終備份。要看到 `BACKUP VERIFIED`：

   ```sh
   bash /c/twb-backup/tool/backup.sh <服務網址>
   ```

3. 刪掉變數 `PAUSE_WRITES`，Railway 會重新部署，排程開始跑，推播開關等設定也會重新讀取。

## 6. 驗收（全部通過才開放）

| 檢查 | 預期 |
|---|---|
| `curl.exe -s -o NUL -w "%{http_code}" https://<服務網址>/health` | 200 |
| 同上，`/api/portfolio`、`/api/alerts`、`/docs`、`/` | 401 |
| 用瀏覽器開網頁，輸入密碼 | 儀表板與持股頁正常 |
| 部署紀錄 | 沒有 `PAUSE_WRITES is on` |
| 打開 LINE **Use webhook**，送 `/help`、`/p`、`/journal list`、`/myfav` | 正常，舊資料都在 |
| 送 `/status`、`/pipeline 2330`、`/recommend` | 有結果。`/recommend` 沒有資料時會說明，不會出現 401 或「API 無回應」 |
| 新增一筆測試日記，再到 Railway 後台按 **Restart**，重新查詢 | 還在；確認後刪掉 |

最後在服務的 Backups 分頁開啟 volume 的每日備份；Postgres 的每日備份也一起開。

## 7. 出事怎麼復原

| 狀況 | 做法 |
|---|---|
| 新版建置或啟動失敗 | 不用做事，舊版還在跑。查紀錄修正後再部署 |
| 新版能跑但 LINE 某些功能壞了 | **不要退回舊版**，從本分支往前修。退回會讓所有人的持股又變成公開 |
| 新版完全不能用，非退回不可（72 小時內） | 先在 Settings → Networking **移除公開網域**，確認網址打不開，再 Deployments → 前一版 → **Rollback**。這時 LINE 和網頁都停用，但排程與資料照常；修好新版再加回網域。volume 不要拆。**量化檔案會回到映像檔裡的舊值**（`quant_feedback.json` 等：舊版讀 `/app`，不讀 volume），新值仍在 volume，再上新版就會回來 |
| 超過 72 小時 | 舊映像檔已刪，舊版也無法重建。從本分支往前修 |
| 日記或我的最愛不見 | 先 `--files-only` 再備份一次，設 `PAUSE_WRITES=1`，再執行 `restore_files.sh <服務網址> <檔案備份> --overwrite`。會蓋掉上線後新寫的檔案；被蓋掉的版本留在 volume 的 `.before-restore-*.tgz` |
| 資料庫內容不對 | 這次沒有改資料庫結構或內容。先停服務，把 `twb.dump` 還原到**新的**資料庫比對，不要直接蓋掉線上的 |
| 忘記密碼 | 換一個新的 `ADMIN_API_TOKEN` 再部署 |

完成並穩定後，刪掉容器 `/tmp` 裡的匯出檔（重新部署後會自動消失）和本機 `twb-check` 容器。`C:\twb-backup` 留到合併完成。

## 已驗證與未驗證

**已在本機用測試資料驗證：** 乾淨的 Python 3.11 能完成建置；31 項測試通過；備份與還原工具在假的 Railway SSH 上跑過（含備份時持續寫入資料、檔案損壞、服務沒有暫停、重複還原）；Chrome 登入後舊網頁、持股頁與即時連線正常；舊版匯出 → 新版還原 → 再部署，11 個檔案內容逐位元相同；資料庫匯出能還原；沒有 volume 時拒絕啟動；退回舊版後讀得到新版寫入的日記。

**沒有驗證：** Railway 上的實際操作（本機用 Dockerfile 建置，線上用的是 RAILPACK）、線上環境變數、線上是否已有 volume、實際資料量，以及有外網時的行情抓取。

**仍存在的限制：** `/static/reports/` 的圖片必須公開，LINE 才抓得到；檔名已加上亂碼，猜不到。
