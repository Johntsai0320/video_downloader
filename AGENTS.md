# AGENTS.md — Video Downloader（桌面版 + 網頁／手機版）

## 1. 專案範圍與目錄邊界
- **專案名稱**：Video Downloader（PyQt6 桌面版 + FastAPI WebSocket 後端 + GitHub Pages 手機前端）
- **核心目錄**：`main.py`（PyQt6 入口）、`web_app.py`（FastAPI 入口）、`src/core/`（共用核心引擎）、`src/desktop/`、`src/web/`、`docs/`（GitHub Pages 靜態前端）、`tests/`
- **嚴禁提交檔案**：`allcookie.txt`、`.env` 與任何瀏覽器 Cookie／憑證檔。
- **單一真相來源（SSOT）**：`pyproject.toml`、`requirements.txt`、`README.md`

## 2. 架構約定
- 桌面與網頁共用邏輯一律置於 `src/core/`（`downloader.py`、`cookies.py`、`ffmpeg_helper.py`），避免在 UI 層複製邏輯。
- 修改核心下載或 FFmpeg 流程後，務必確認不影響 `desktop` 的非同步工作執行緒（避免下載卡死 UI）。

## 3. 一鍵啟動與自動驗收指令
- **語法檢查**：
  `python "C:\Users\user\.gemini\config\skills\e2e-self-verification\scripts\smoke_verify.py" syntax src`
- **測試執行**：
  `pytest`
- **程式碼風格檢查**：若已安裝 `ruff`，執行 `ruff check .`

## 4. 已知踩坑與回歸清單
- PyQt6 桌面版下載卡死（耗時任務與 I/O 不可阻塞主執行緒）。
- GitHub Actions / GitHub Pages 部署來源設定與靜態資源路徑一致性。
- Meta / 外部平台 Cookie 純化與本機 FFmpeg / FFprobe 路徑偵測。

## 5. 人機權責邊界（本專案）
- **Agent 可自主執行**：語法檢查、`pytest`、Ruff 檢查、核心 Bug 修復、本機 Git Checkpoint Commit。
- **須先詢問使用者**：更新或提交真實 Cookie / `.env`、變更 GitHub Pages 設定、`git push` 到遠端。
