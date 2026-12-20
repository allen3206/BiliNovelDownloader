<p align="center">
   <img src="./assets/icon.png" width="256" height="256" />
</p>

<h1 align="center">嗶哩輕小說自動下載與繁化工具 (BiliNovelDownloader)</h1>

基於 [bili_novel_packer](https://github.com/Montaro2017/bili_novel_packer) 核心打造的圖形化介面工具，專為 [嗶哩輕小說](https://tw.linovelib.com/) 而設計。支援小說資訊預覽、全自動下載及 EPUB 簡繁轉換。

## 預覽

<img width="952" height="732" alt="screenshot1" src="./assets/screenshots1.png" />

<img width="952" height="732" alt="screenshot2" src="./assets/screenshots2.png" />

<img width="952" height="732" alt="screenshot3" src="./assets/screenshots3.png" />

## 特色與功能

*   **圖形介面**：貼上網址或數字 ID 即可預覽小說資訊（封面、簡介、目錄）
*   **簡繁轉換**：一次下載，保留原始簡體 EPUB，以本機 OpenCC `s2tw` 另製台灣繁體 EPUB，分別存放於 `downloads/簡體/` 與 `downloads/繁體/`
*   **即時狀態追蹤**：內建執行日誌與進度提示，及時查看下載資訊、錯誤訊息
*   **分卷下載**：可選下載 **全部範圍** 或 **指定範圍**（例如：`1, 3-5, 9`）
*   **進階整合選項**：可選擇「合併選取的分卷為單一檔案」，或是「在每章開頭自動添加章節標題」
*   **下載歷史紀錄**：自動儲存近期載入過的小說網址，點擊下拉選單即可重新載入
*   **智慧快取機制**：書籍封面圖片自動快取 24 小時，提升二次載入速度

## 如何使用

**系統需求**：Windows 10 / 11（64 位元）

1. 前往 [Releases 頁面](https://github.com/allen3206/BiliNovelDownloader/releases) 下載最新的 `.zip` 壓縮檔
2. 將下載的壓縮檔 **解壓縮** 到電腦中（例如：桌面或 D 槽）
3. 打開解壓縮後的資料夾，會看到以下結構：
   ```text
   BiliNovelDownloader-...-windows-x64/
   ├── BiliNovelDownloader.exe             (主程式)
   ├── readme.txt                             (使用須知)
   ├── LICENSE.txt
   ├── NOTICES.txt
   ├── THIRD_PARTY_LICENSES.txt
   └── tools/
       ├── bili_novel_packer-xxx-windows.exe  (核心下載器)
       ├── README.md
       └── LICENSE-bili_novel_packer.txt
   ```
4. **雙擊 `BiliNovelDownloader.exe` 即可開始使用**

下載完成後，檔案會存放於以下結構：
```text
downloads/
├── 簡體/
│   └── 書名/
│       ├── 書名 第1卷.epub
│       └── 書名 第2卷.epub
└── 繁體/
    └── 書名/
        ├── 書名 第1卷.epub
        └── 書名 第2卷.epub
```

> **提醒：**
> *   不要在未解壓縮的 ZIP 檔內直接執行程式
> *   請務必保持 `exe` 主程式與 `tools` 資料夾在同一層目錄下。如果想將捷徑放在桌面，請對 `exe` 按右鍵選擇「建立捷徑」並移至桌面，切勿單獨將 exe 檔案移走

### 重抓、中斷與工作資料

* 只有本次核心完整交付的 EPUB 才進入繁化。簡繁兩份都驗過才入庫；若單卷繁化失敗，其餘已完成的配對仍會保留。
* 舊書預設不覆蓋。兩份都逐位元相同才略過；單側既有或內容不同時，簡繁兩份共用新尾碼。即使正文相同，若書目或時間戳有變也可能另存一版。
* 請使用可寫入且空間充足的本機目錄。程式在 `.bnd-work/` 隔離每次工作。寫入兩份檔案不是單一操作；若顯示「待核對」，請先保留工作目錄與已入庫檔案，依提示核對簡繁兩側，不要反覆重新下載或直接清除暫存。
* 書庫、工作區、歷史與日誌可能含私人資料。回報問題時只提供必要錯誤摘要，勿上傳書籍、完整路徑或原始日誌。

**遇到「待核對」時**：

1. 從「檔案 → 開啟本次工作位置」找到 `pending.json`。其中 `src` 相對於這個工作目錄，`dst` 相對於程式根目錄。不要把不明紀錄中的文字當指令執行。
2. 先保全兩側及暫存，確認沒有下載程序仍在執行。對照兩個目標的檔案大小與 SHA-256（Windows 可用 `Get-FileHash -LiteralPath '檔案完整路徑' -Algorithm SHA256`）。兩側都相符時，重開程式會核對並結清紀錄，不重複計入新增。
3. 若有缺檔、雜湊不同或紀錄損毀，請保留現場，暫停入庫直到人工釐清；程式不會自動補檔、回滾或刪除既有書籍。需要回報時，可選「檔案 → 匯出去識別診斷摘要」另存計數，不含書名、例外原文或網址。

離線結構檢查不代表遠端章節與段落一定正確。目前支援 UTF-8 的 XHTML、OPF 與 NCX／EPUB 導覽。缺少必要章節、唯一正文圖片失效或格式不支援時會保留工作資料；一般插圖缺失或遠端引用只警告，不會連線補圖。若簡體來源僅有首項 `mimetype` 使用 Deflate 的封裝差異，程式會保留原檔並只記錄於日誌，不顯示警告；繁體本仍要求首項未壓縮。

## 授權與聲明

*   授權條款：[MIT License](LICENSE)
*   本專案核心下載功能使用 [bili_novel_packer](https://github.com/Montaro2017/bili_novel_packer)
*   本工具僅供學習與交流使用，請勿用於商業用途或大量惡意抓取

## 顯示與縮放

主視窗以 100% 時的 1024 × 768 為基準，依啟動時的 Windows 系統縮放調整。拖曳或最大化時，封面會保持原比例縮放，寬視窗會將書目和簡介並排。工作區較小時會縮短預覽並提供捲軸，分卷列高則依字型計算。若更改縮放或切換不同 DPI 的主顯示器，請結束程式再開啟。

## 下載器核心更新

更新視窗會區分本機版本、上游可取得的版本及本工具已驗證的更新。上游新版本（包含預發布版本）不代表已通過本工具驗收。程式不會自動下載或替換核心。

本機核心與上游分別著色：綠色的「基準版，雜湊相符」只表示與內嵌基準相符，並非核准新版；已驗證推薦也以綠色標示。金黃色表示未驗證或需要確認。手動記住核心不會把它標示為已驗證。

本版核准的核心為 `0.2.52`。建議使用完整發行包。若自行放入新版 Windows x64 CLI，請將舊檔備份到 `tools` 以外的位置，保留新版原始檔名。首次按「開始下載」會顯示未驗收警告；核對來源與 SHA-256 後可單次使用或勾選記住。變更內容會重新檢查，亦可從「檔案 → 清除核心信任紀錄」撤銷。手動同意不代表相容或獲核准發版。詳見 [tools/README.md](tools/README.md)。

---

## 原始碼

如想修改程式碼，請參考以下說明：

### 環境準備

1. 建議使用 Python 3.10 以上
2. 安裝必要的套件：
   ```bash
   pip install -r requirements.txt
   ```

### 直接執行腳本

在專案根目錄下執行：
```bash
python BiliNovelDownloader.py
```

### 打包成 exe

請在乾淨的獨立副本操作。Windows CI 在 Python 3.10 及 3.13.17 執行離線回歸；發行線採用 `packaging/requirements-release.txt` 鎖定的 wheel 與 SHA-256。

```bash
python -B packaging/run_tests.py
pwsh -File packaging/build_release.ps1
```

打包腳本拒絕覆寫舊產物。試建可用基準核心；標籤建置另須有已驗收核准的核心、相符的 `vX.Y.Z` 版本與完整的 ZIP 驗證。推送標籤前請備妥 `.github/release-notes/vX.Y.Z.md`。流程僅建立草稿，仍須在乾淨機驗收及人工核准後才能發布。
