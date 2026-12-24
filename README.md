# snapshotrank-data

SnapshotRank（快照排名）App 的排名收集器。大約每 2～3 小時收集一次 175 國 App Store 排行榜（排程每小時，GitHub 常跳過），同一天的多次收集合併成一份、只留最近 30 天；
長期歷史存在每個使用者自己的手機上。

## 使用說明

- 本專案跟 Apple 沒有任何關係。資料來自公開的 App Store 排行榜，App Store 是 Apple Inc. 的商標。
- 這裡的資料只供 SnapshotRank App 使用。不保證正確或完整，格式隨時可能改變，也可能隨時停止提供。
- 程式碼保留所有權利（沒有開源授權）。想使用程式碼或資料，請先開 Issue 聯絡。
- 請不要大量或自動抓取這些資料，也請勿把這些資料用於 AI 模型訓練。

### Notice

- Not affiliated with Apple. The data comes from the public App Store charts; App Store is a trademark of Apple Inc.
- The data is provided only for the SnapshotRank app, as is, with no guarantee of accuracy or completeness. The format may change and the data may stop being published at any time.
- The code is all rights reserved (no open-source license). To use the code or the data, please open an issue first.
- Please don't scrape this data in bulk, and don't use it to train AI models.

## 收集什麼

| 榜單 | 來源 | 深度 |
|---|---|---|
| iPhone 總榜、24 個分類榜（免費、付費） | App Store 官網排行榜頁 `apps.apple.com/{cc}/iphone/charts/{genre}` | 前 200 名 |
| Mac 總榜、20 個分類榜（免費、付費） | App Store 官網排行榜頁 `apps.apple.com/{cc}/mac/charts/{genre}` | 前 200 名 |
| iPhone 營收總榜 | 官方 RSS `itunes.apple.com/{cc}/rss/topgrossingapplications` | 前 100 名 |

官網排行榜頁的 HTML 裡內嵌了 `serialized-server-data`，免費、付費兩份各有前 25 名完整資料，
加上後面 175 個 App ID，所以一頁就有兩個榜的前 200 名。國家和分類在 `config.py`。

## 資料格式（`data` 分支）

```
manifest.json                         有哪些日子、收集時間、每天有沒有分包（shards）
days/2026-11-14/apps/00.txt … ff.txt  依 App ID 分包（App 讀這個），留 30 天
days/2026-11-14/coverage.txt          這次每個榜抓到了哪些國家
best/2026-11-14/…                      最新兩天「到目前為止的當天最佳」（同樣格式，App 不讀，見下面）
days/2026-11-14/iphone-free.txt       舊格式：每個榜一個大檔（已停用，見下面）
days/2026-11-14/6002-mac-free.txt     舊格式：Mac 工具程式（6002）免費榜
```

**分包**：`apps/NN.txt` 的 NN 是「App ID 除以 256 的餘數」（兩位十六進位）。一行一個 App：

```
6830033261<TAB>6002-mac-free=ae:139,tw:37<TAB>mac-free=tw:180
```

也就是這個 App 在「榜=國:名次,…」的全部名次。手機只下載自己追蹤的 App 所在的那一包（壓縮後約 37 KB），
不用下載整份榜。`coverage.txt` 一行一個榜：`榜 國 國 …`，App 用它分辨「查過、沒上榜」和「這國這榜沒抓到」。
分包數 256 寫死在 App 裡，不能改。

**每天存的是什麼名次**：最新兩天（通常是今天和昨天，UTC）存當天最後一次收集的名次；更舊的日子存**當天最佳**。

- 今天那份是 App 的「目前名次」，▲▼ 是今天跟昨天比，所以這兩天不能存最佳。
- 每次收集把每個 App 在每國每榜的最好名次累積在 `best/<日期>/`；滿兩天後用它換掉 `days/<日期>/`，再刪掉 `best/` 那天。
- 換檔分兩次做：這次先換檔案（`manifest.json` 記 `bestAt`），下一次收集、至少隔 15 分鐘才改 `fetchedAt` 讓手機重抓。
  GitHub 的檔案快取 5 分鐘而且不看網址的 `?v=`，同時做的話手機可能抓到換檔前的內容，之後也不會再抓。
- 新的 `fetchedAt` 是當天最後一次收集的前 1 分鐘：不會比最後一筆新，換成各地時間也還是同一天。
- 這部分出錯只會在 Actions 留下警告，不影響當天的名次；下一次收集會再試。
- 測試：`python3 -m unittest discover tests`

**舊格式**：每個 `.txt` 一行一個國家：`國碼 第1名ID 第2名ID …`，名次就是排列順序。
現在 workflow 用 `--legacy-days 0`，不再發佈舊格式（目前沒有舊版 App 在用）；要恢復就改回 14。

App 透過主網站讀取（主網站的 vercel.json 把資料路徑轉到本 repo 的 data 分支，網址寫在 App 的 `RankServer.swift`）。

`data` 分支每次都強制覆蓋成只有一個 commit，所以 repo 不會因為每天的資料越長越大。

## 排程

`.github/workflows/collect.yml`：每小時排一次（每小時的 17 分）。GitHub 排程常延遲或跳過，實際大約每 2～3 小時一次。
同一天的每次收集會合併進當天的檔案：這次抓到的榜用新的，這次被 Apple 擋掉、沒抓到的榜保留當天前一次的結果。
公開倉庫 60 天沒有活動，GitHub 會自動停掉排程；workflow 每次跑完會呼叫「啟用」的 API 重設計時，不用另外 commit。
萬一還是被停掉：到 Actions 頁面選 collect-rankings，按 Enable workflow。

`manifest.json` 的 `fetchedAt` 跟著更新；App 看到收集時間變了就再同步一次，所以手機上會有一天內的變化。
GitHub 排程常延遲，App 以實際收集時間為準。

- `collect`：分成 8 台機器同時跑，每台負責約 22 個國家（每台的 IP 不同，對 Apple 的請求分散開）
- `publish`：合併 8 份結果，寫進 `data` 分支；成功率低於 60% 就不發佈，避免用壞資料蓋掉

Apple 被打太多時會回 403／429，`collect.py` 會讓那個請求退避重試，整體也自動放慢。

## 本機測試

```bash
python3 collect.py collect --countries tw,jp --iphone-genres 6002 --mac-genres 36,6002 --partial out/p.json
python3 collect.py publish out/p.json --out out/site
python3 -m http.server 8765 --directory out/site   # App 用 RANK_SERVER=http://localhost:8765/ 指過來
```

`tools/check_countries.py` 檢查 `config.COUNTRIES` 每個國家是否有資料。
