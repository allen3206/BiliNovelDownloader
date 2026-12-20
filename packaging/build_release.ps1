param(
    [string]$Python = 'python',
    [string]$Tag
)

# 在乾淨的獨立副本建置；保留舊產物，避免手動執行時覆寫舊包。
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$check = Join-Path $PSScriptRoot 'release_check.py'
$tagArgs = @()
if ($PSBoundParameters.ContainsKey('Tag')) { $tagArgs += "--tag=$Tag" }

Push-Location -LiteralPath $repo
try {
    $raw = & $Python -B $check --mode local @tagArgs
    if ($LASTEXITCODE -ne 0) { throw "核心、版本或核准資料檢查失敗" }
    $info = $raw | ConvertFrom-Json
    foreach ($item in @('build', 'dist', $info.zip, [IO.Path]::GetFileNameWithoutExtension($info.zip))) {
        if (Test-Path -LiteralPath (Join-Path $repo $item)) {
            throw "建置位置已有 $item，請另用乾淨副本。"
        }
    }

    & $Python -B -m PyInstaller BiliNovelDownloader.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失敗（exit $LASTEXITCODE）" }

    $verified = & $Python -B $check --mode package @tagArgs
    if ($LASTEXITCODE -ne 0) { throw "主程式資源或最終 ZIP 驗收失敗" }
    if ($verified -cnotmatch '^[a-f0-9]{64}$') { throw '驗收未取得有效 SHA-256' }
    Write-Host "$($info.zip) SHA-256: $verified"
    if ($env:GITHUB_ACTIONS -eq 'true') { "sha256=$verified" >> $env:GITHUB_OUTPUT }
} finally {
    Pop-Location
}
