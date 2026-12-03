# 大戶集中＋低檔盤整名單（輕量網頁版）

這是專為手機與長輩日常查閱設計的超輕量台股名單網頁：
- **不放折線圖與複雜篩選器**，打開直接看到最新名單（代號、公司、收盤價、總市值、逾千張大戶、120 日振幅、離低點漲幅、PBR、官方殖利率、董監質押）。
- **手機自動切換成大字卡片**，免左右滑動表格；支援「標準／大字／特大」字體、即時搜尋、排序、點擊展開官方公告連結與一鍵列印。
- **整個資料夾不到 3 MB**（不需要搬 1GB 的 `stock.db`），可透過 GitHub Pages 免費代管，並由 GitHub Actions 每天收盤後自動抓取台灣官方資料更新。

## 固定篩選條件（與主儀表板說明書「大戶集中＋低檔盤整」預設 100% 一致）

1. **大公司**：總市值 ≥ 300 億元（上市櫃中大型規模）
2. **大戶集中**：持股逾 1,000 張（1,000,001 股以上，集保第 15 級）大戶占比 ≥ 40%
3. **低檔整理**：近 120 交易日股價區間振幅 ≤ 35%，且離近 120 日低點漲幅 ≤ 25%
4. **避開紅燈**：固定排除與主儀表板「大戶集中＋低檔盤整」預設相同的 5 項紅燈（內部人申報市場賣股、近 4 季本業虧錢帳面卻賺錢、近 4 季帳面賺錢但營業現金流非正〔金融業不適用〕、董監質押 > 30%、近 120 日低點起漲 ≥ 50%），不會因累積多期集保或董監而臨時追加額外條件。

> 僅供個人研究參考，不是買賣建議。

## 本機測試方式

1. **直接打開網頁**：雙擊 `index.html`（或執行 `python -m http.server 8000` 後開瀏覽器到 `http://127.0.0.1:8000`）。
2. **離線重算名單**（驗證引擎與資料完整性）：
   ```bash
   python scripts/update.py --recompute-only
   ```
3. **每季更新財報紅燈（僅更新季報紅燈，保留網站累積的較新日行情與籌碼）**：
   ```bash
   python scripts/seed_from_db.py --financials-only
   ```
   > 若是首次初始化或刻意整包重設，才執行不帶旗標的 `python scripts/seed_from_db.py`（會以本機 `data/stock.db` 覆蓋全部輕量狀態檔）。
4. **實測連網抓取最新官方資料**（零外部套件，僅用 Python 標準庫）：
   ```bash
   python scripts/update.py
   ```

## 部署到 GitHub Pages 與每日自動更新（3 步驟）

這個 `site/` 資料夾已經準備成一個**獨立可直接推上 GitHub 的專案根目錄**（內含 `.github/workflows/daily-update.yml`）：

1. 在 GitHub 建立一個新的公開（或支援 Pages 的）Repository（例如 `tw-stock-watchlist`）。
2. 在本機把 `D:\Stock\site\` 裡的檔案推到該 Repository 的 `main` 分支：
   ```bash
   cd D:\Stock\site
   git init
   git branch -M main
   git add .
   git commit -m "初始化輕量名單網頁"
   git remote add origin https://github.com/<你的帳號>/<你的專案>.git
   git push -u origin main
   ```
3. 到 GitHub 專案頁設定兩個選項：
   - **Settings → Pages**：Build and deployment 的 Source 選 **`GitHub Actions`**（不要選 `Deploy from a branch`，因為 GitHub 預設 `GITHUB_TOKEN` 推送分支不會觸發 Pages 重建；本專案排程已內建 `deploy-pages` 步驟，更新完資料會立刻發布新頁面）。設定完成後即可在 Actions 頁面看到公開網址：`https://<你的帳號>.github.io/<你的專案>/`。
   - **Settings → Actions → General**：確認 Workflow permissions 勾選 **Read and write permissions**（讓排程能自動提交更新後的 `data/` 檔案並保留歷史狀態）。

設定完成後，每次推送到 `main` 會直接發布網頁；GitHub Actions 也會在每週一至週五台灣時間 **15:15** 與 **18:30** 自動抓取官方資料、提交 `data/` 並直接發布最新版網頁；你也可以隨時到 **Actions → 每日收盤後自動更新並發布名單 → Run workflow** 手動觸發。

## 關於台灣官網阻擋國外 IP、漏抓補洞與季報更新

- **行情缺口自動補洞**：若因網路異常或限流漏抓了前幾個交易日，恢復連線時程式會先自動查詢並補齊中間缺漏的開市日（國定假日則依官網回應確認休市），避免近 120 日振幅失真；若任一缺漏日補抓失敗，會中止寫入並原封不動凍結舊名單。
- **集保 1-5 雙端點與 IPv4 退路**：集保大戶資料預設抓取官方 OpenAPI（`openapi.tdcc.com.tw/v1/opendata/1-5`，純 IPv4 雲端節點，避免 GitHub Actions 無 IPv6 導致 `smart.tdcc.com.tw` 連線失敗），並保留 `smart.tdcc.com.tw` CSV 與 IPv4 退路作為備援。
- **國外 IP 雙層容錯機制**：
  - **收盤行情無法取得／日期不同步／官方仍回傳舊交易日／補洞失敗**：整份資料快照**完整凍結**（絕不混用局部更新資料導致偷偷換股，也不覆寫最近成功同步時間），原封不動保留上一交易日完整名單，並在頁首顯示琥珀色提醒；同時僅預存晚於凍結日的新內部人賣股申報，待隔日補齊行情時自動套用、不漏紅燈。
  - **收盤行情成功，但當日發行股數、集保、董監、內部人、公司行動或估值任一來源暫時無法連線**：行情與其餘正常來源照常更新、失敗來源暫沿用前期（不悄悄以不同口徑覆寫股數或忽略異常狀態），並於頁首琥珀色橫幅明確點名哪幾個來源暫時沿用前期。
- **財報類紅燈（每季一次）**：`data/state/financials.json` 保存了本季財報紅燈（「本業虧錢帳面卻賺錢」、「帳面賺錢但營業現金流非正」與負權益標記），僅約 110 KB，每季財報公布後（約 4 月、5 月、8 月、11 月中旬）於本機更新完資料庫再跑一次 `python scripts/seed_from_db.py --financials-only`（僅更新季報紅燈、保留累積日行情）推上 GitHub 即可同步新季報。

## 資料夾結構

```text
site/
├── index.html                           # 輕量網頁主頁（桌機表格＋手機大卡片）
├── styles.css                           # RWD 與列印樣式（無外部依賴）
├── app.js                               # 搜尋、排序、字體切換與核對展開
├── data/
│   ├── watchlist.json                   # 網頁讀取的最終名單（約 28 KB）
│   ├── watchlist.js                     # 本機雙擊免伺服器版名單（約 20 KB）
│   └── state/                           # 輕量計算狀態檔（合計約 2.5 MB）
│       ├── companies.json               # 上市櫃公司基本資料與對齊股數
│       ├── prices.json.gz               # 近 260 交易日收盤價（gzip 壓縮）
│       ├── tdcc.json                    # 近 2 週集保 1-5 大戶／散戶比率
│       ├── director.json                # 近 2 期董監持股與質押比率
│       ├── insiders.json                # 近 30 日內部人市場賣股申報
│       ├── cap_actions.json             # 近 260 日減資／面額變更／大額除權
│       ├── financials.json              # 當季財報紅燈與負權益標記
│       ├── valuation.json               # 官方 PBR／本益比／殖利率（參考）
│       └── status.json                  # 自動更新狀態與降級提示資訊
├── scripts/
│   ├── screen.py                        # 純標準庫篩選計算引擎
│   ├── update.py                        # 每日收盤後官方資料抓取＋容錯更新
│   └── seed_from_db.py                  # 從本機 data/stock.db 匯出輕量種籽
└── .github/workflows/daily-update.yml   # GitHub Actions 每日排程設定
```
