# 核心下載器目錄

發行包已附一個 Windows x64 CLI。請讓 `tools` 與主程式位於同一層，只放一個執行檔。建議保留隨附版本；如需試用上游新版，先把舊版備份至其他目錄。

* 支援的檔名形式為 `bili_novel_packer-版本-x86_64-windows.exe` 或 `bili_novel_packer-版本-x86_64-windows-cli.exe`，版本如 `0.2.52`、`0.3.0-alpha`。請勿改名。多顆、TUI、錯誤平台、停用版、清單內版本的檔名或雜湊不符仍會擋下。
* 候選及清單外的新版都會在開始下載前要求確認。請先從可信來源核對檔案，確認後才會執行。執行時若核心回報的版本與檔名不一致，會在送出書籍網址前停止。相容性未驗收，若失敗請換回備份。
* 「記住這個核心」僅將最近一次選擇的 SHA-256 存在主程式旁的 `kernel-trust.json`，不隨發行包提供，也不會放寬打包檢查。可從「檔案」選單清除。啟動與查詢書籍不會執行核心。

## 自行 clone 原始碼

Git 不包含核心執行檔。本版核准的核心為 [bili_novel_packer v0.2.52](https://github.com/Montaro2017/bili_novel_packer/releases/tag/v0.2.52) 的 Windows x64 CLI。請將下列附件放入此目錄：

* 檔名：`bili_novel_packer-0.2.52-x86_64-windows.exe`
* SHA-256：`5d4f482789afb8a83007cf7558e563fd74c981b1c453f1038eddeb4b67c5ba6f`

可在專案根目錄用 PowerShell 執行 `Get-FileHash -Algorithm SHA256 tools/*.exe` 交叉核對。主程式與封裝使用專案根目錄的 `kernels.json`；發行包將它內嵌於主程式，不使用放進 `tools` 的自訂清單。保留舊協定的測試並不表示舊版或上游新版本已通過驗收。

核心為第三方開源工具（MIT 授權），授權全文見本目錄的 `LICENSE-bili_novel_packer.txt`。
