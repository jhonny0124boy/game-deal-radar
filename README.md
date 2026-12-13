<p align="left">
  <img src="assets/logo.svg" alt="Game Deal Radar Logo" height="48" />
</p>

# Game Deal Radar

**Live Demo:** [https://game-deal-radar.vercel.app/](https://game-deal-radar.vercel.app/)

一個以 **Python (FastAPI) + Supabase + Vercel** 打造的 **Steam & Epic 遊戲特價、史低追蹤與每週限免情報平台**。全站串接免費公開 API（免 Steam / CheapShark API Key），採用精緻淺色商店介面與原創向量品牌識別，雲端部署永不休眠且永久保存追蹤清單與歷史價格。

---

## 核心功能

* **Steam 追蹤清單（台幣計價 + 總預算試算）**：
  * 自動換算新台幣，清楚標示現價、折扣百分比、原價刪除線、歷史最低價（史低標籤）與「追蹤總計 / 特價現省」金額。
  * 支援 **Steam 台灣區中 / 英文即時搜尋候選預覽**（含封面與官方名稱），加入後自動同步價格。
  * 內建 **互動式歷史價格折線圖（Chart.js）** 與 **一鍵匯出 JSON 備份**。
* **Epic Games 每週限免**：自動區分「本週免費領取（含截止日）」與「下週限免預告（含開放日）」。
* **Steam 暢銷遊戲榜（台灣區 Top 100）**：串接 Steam 台灣官方暢銷榜並批次補齊台幣現價、折扣、好評率與史低價，附 `#1`–`#100` 排名、「隱藏免費遊戲」開關與一鍵加入追蹤。
* **Steam 特價總覽（多標籤交集探索）**：每頁載入 8 款（4 欄 × 2 排，支援無限翻頁），確保每張卡片皆完整呈現好評率與史低價；內建 **26 個 Steam 類型標籤**（支援**最多 5 個標籤複選交集**，例如「線上合作 + 恐怖」快速找揪團遊戲）、「只看史低」、預算上限（NT\$ 300 / NT\$ 600 以下）與直覺排序（熱門評分 / 最新特價 / 折扣由高到低 / 價格由低到高 / 好評率由高到低）。
* **揪團特價摘要**：支援跨頁勾選多款特價遊戲，一鍵產生附折後價、史低標記、好評率與 Steam 商店連結的純文字摘要，方便直接貼進 Discord / LINE 揪團。
* **自動化與介面體驗**：內建 **GitHub Actions 每日定時同步排程**、**Vercel Edge CDN 快取加速**、**台灣時間最後同步顯示**、**骨架屏載入**與 **淺色 / 深色模式一鍵切換**。

---

## 系統架構

```mermaid
flowchart LR
    A[Steam Store API<br/>台灣 Top 100 · 多標籤特價 · 好評率 · 台幣價] --> D[fetchers.py<br/>資料抓取與解析]
    B[CheapShark API<br/>非同步史低補載 · 追蹤價格快照] --> D
    C[Epic Games API<br/>每週限免 & 預告] --> D
    D --> E[api/index.py<br/>FastAPI on Vercel Serverless]
    E <--> F[(Supabase PostgreSQL<br/>永久儲存清單與歷史快照)]
    E <--> G[public/index.html<br/>淺色 / 深色商店前端 + Chart.js]
```

## 技術棧與工程亮點

* **後端與資料管線**：`Python`、`FastAPI`、`httpx`、`Pydantic v2`，透過非同步史低端點（`/api/charts/historical-lows`）、6 小時史低快取與 1 小時匯率快取降低延遲，並提供 `Supabase REST API` 與本地 JSON 雙模式儲存（`cloud_storage.py`）。
* **前端與品牌設計**：零框架負擔的原生 `HTML / CSS / Vanilla JS` + `Chart.js`，統一淺色 / 深色 Design System、骨架屏載入、中文 IME 組字安全即時篩選、Steam `460×215` 完整封面雙重備援、極簡 SVG 圖示與原創向量 Logo / Favicon。
* **部署與品質保證**：**Vercel** 原生 Python Serverless 部署（免休眠）、**GitHub Actions CI** 自動執行 `pytest` 離線單元測試。

## 專案結構

```text
game-deal-radar/
├── api/index.py                 # FastAPI 後端 API（Vercel Serverless 入口）
├── public/
│   ├── index.html               # 淺色 / 深色商店前端（Vanilla JS + Chart.js）
│   └── favicon.svg              # 原創 SVG Favicon
├── src/game_radar/
│   ├── auth.py                  # 管理員驗證、Cookie Session、CSRF 與排程密鑰守衛
│   ├── schemas.py               # Pydantic 資料模型
│   ├── fetchers.py              # Steam / CheapShark / Epic API 抓取、多標籤解析與快取
│   └── cloud_storage.py         # Supabase REST 永久儲存 + 本地備援
├── assets/                      # 原創向量品牌 Logo（logo.svg / logo-icon.svg）
├── tests/test_radar.py          # pytest 離線單元測試
├── .github/workflows/           # CI 自動測試 + 每日定時同步排程
├── vercel.json                  # Vercel 原生 Cron 排程設定
└── supabase_schema.sql          # Supabase PostgreSQL 建表腳本
```

---

## 本地開發啟動

```bash
# 1. 取得專案並安裝依賴
git clone https://github.com/jhonny0124boy/game-deal-radar.git
cd game-deal-radar
pip install -r requirements.txt

# 2. 執行離線單元測試
pytest -v

# 3. 啟動本地 FastAPI 開發伺服器（http://localhost:8000）
uvicorn api.index:app --reload
```

---

## 雲端部署（Vercel + Supabase）

1. 在 [Supabase](https://supabase.com/) 建立免費專案，於 **SQL Editor** 執行 [`supabase_schema.sql`](supabase_schema.sql) 建立 `watchlist`、`price_snapshots`、`epic_free_games` 三張資料表，並啟用 **Row Level Security (RLS)** 禁止匿名角色直接寫入。
2. 於 [Vercel](https://vercel.com/) 匯入本 Repository，在 **Environment Variables** 設定：
   * `SUPABASE_URL`：你的 Supabase Project URL
   * `SUPABASE_KEY`：你的 Supabase Secret API Key（僅供後端使用，絕不暴露給前端）
   * `ADMIN_PASSWORD_HASH`：管理員密碼的 `scrypt` 雜湊值（格式：`scrypt$<salt>$<hash>`）
   * `SESSION_SECRET`：簽署管理員 Cookie 用的隨機 32-byte 密鑰
   * `SYNC_TOKEN`：供排程同步用的獨立隨機密鑰（與 `SESSION_SECRET` 分離）
   * `CRON_SECRET`（選用）：若啟用 Vercel 原生 Cron（`/api/cron-sync`），供 Vercel 以 `Authorization: Bearer` 呼叫同步
   * `ALLOWED_ORIGIN`：允許寫入請求的來源網域（例如 `https://game-deal-radar.vercel.app`）
3. 權限與安全設計：
   * **訪客唯讀展示**：未登入訪客僅可呼叫唯讀端點（`/api/bootstrap`、`/api/charts/*`、`/api/history`），所有寫入與搜尋端點（`POST/DELETE /api/watchlist`、`POST /api/sync`、`GET /api/search`）均於 FastAPI 後端回傳 `401`。
   * **管理員登入**：透過 `scrypt` 常數時間雜湊比對驗證密碼，簽發 12 小時 `HttpOnly`、`Secure`、`SameSite=Lax` Cookie，並加上 `Origin` CSRF 檢查。
   * **排程同步**：GitHub Actions 需於 Repository Secrets 設定與 Vercel 相同的 `SYNC_TOKEN`，透過 `X-Sync-Token` Header 觸發同步；Vercel 原生 Cron 則可透過 `CRON_SECRET` 呼叫 `/api/cron-sync`。
