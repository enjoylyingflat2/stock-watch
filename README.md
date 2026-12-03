# 大戶集中＋低檔盤整名單（輕量網頁版）

這是專為手機與長輩日常查閱設計的超輕量台股名單網頁：
- **不放折線圖與複雜篩選器**，打開直接看到最新名單（代號、公司、收盤價、總市值、逾千張大戶、120 日振幅、離低點漲幅、PBR、官方殖利率、董監質押）。
- **手機自動切換成大字卡片**，免左右滑動表格；支援「標準／大字／特大」字體、即時搜尋、排序、點擊展開官方公告連結與一鍵列印。
- **整個資料夾不到 3 MB**（不需要搬 1GB 的 `stock.db`），可透過 GitHub Pages 免費代管，並由 GitHub Actions 每天收盤後自動抓取台灣官方資料更新。

## 固定篩選條件（與主儀表板「大戶集中＋低檔盤整」100% 一致）

1. **大公司**：總市值 ≥ 300 億元（上市櫃中大型規模）
2. **大戶集中**：持股逾 1,000 張（1,000,001 股以上，集保第 15 級）大戶占比 ≥ 40%
3. **低檔整理**：近 120 交易日股價區間振幅 ≤ 35%，且離近 120 日低點漲幅 ≤ 25%
4. **避開紅燈**：排除已確認踩中紅燈的公司（內部人申報市場賣股、近 4 季本業虧錢帳面卻賺錢、近 4 季帳面賺錢但營業現金流非正〔金融業不適用〕、董監質押 > 30%、近 120 日低點起漲 ≥ 50%；累積相鄰兩期後亦自動排除董監質押單月大增 ≥ 10 個百分點、大戶減散戶增且股價上漲）

> 僅供個人研究參考，不是買賣建議。

## 本機測試方式

1. **直接打開網頁**：雙擊 `index.html`（或執行 `python -m http.server 8000` 後開瀏覽器到 `http://127.0.0.1:8000`）。
2. **離線重算名單**（驗證引擎與資料完整性）：
   ```bash
   python scripts/update.py --recompute-only
   ```
3. **從主專案 `data/stock.db` 重新匯出輕量種籽資料**（僅在需要重設或每季更新財報紅燈時使用）：
   ```bash
   python scripts/seed_from_db.py
   ```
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
   - **Settings → Pages**：Build and deployment 選 `Deploy from a branch`，Branch 選 `main`、資料夾選 `/ (root)`，按下 Save。等待約 1 分鐘就會拿到手機也能直接開的網址：`https://<你的帳號>.github.io/<你的專案>/`。
   - **Settings → Actions → General**：確認 Workflow permissions 勾選 **Read and write permissions**（讓排程能自動提交更新後的 `data/` 檔案）。

設定完成後，GitHub Actions 會在每週一至週五台灣時間 **15:15** 與 **18:30** 自動執行更新；你也可以隨時到 **Actions → 每日收盤後自動更新名單 → Run workflow** 手動觸發。

## 關於台灣官網阻擋國外 IP 與季報更新

- **國外 IP 容錯機制**：GitHub Actions 的機器位於美國，若台灣官方站點（證交所／櫃買／集保）偶爾限制國外 IP 連線或遇休市，腳本會**保留上一交易日的完整名單**（絕不清空名單或寫入殘缺資料），並在網頁頂部顯示醒目的琥珀色提醒列說明沿用上一交易日結果與原因。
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
