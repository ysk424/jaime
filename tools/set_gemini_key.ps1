<#
.SYNOPSIS
    Securely register GEMINI_API_KEY as a persistent Windows User environment variable
    without echoing the key to stdout or chat logs, then verify API connectivity.
#>

$ErrorActionPreference = "Stop"

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  GEMINI_API_KEY 永続登録ツール (Windows User 環境変数)" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "新しい Gemini API キーを貼り付け (Ctrl+V または右クリック) して Enter を押してください。"
Write-Host "※ セキュリティのため入力文字は画面に表示されません（* でマスクされます）。" -ForegroundColor DarkGray
Write-Host ""

$secure = Read-Host -Prompt "GEMINI_API_KEY" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}

$key = if ($null -ne $plain) { $plain.Trim() } else { "" }
if ([string]::IsNullOrWhiteSpace($key)) {
    Write-Host ""
    Write-Host "[中止] キーが空のため、環境変数は変更しませんでした。" -ForegroundColor Yellow
    Read-Host "Enter キーでウィンドウを閉じます"
    exit 1
}

# Persist to Windows User environment (survives reboot)
[Environment]::SetEnvironmentVariable("GEMINI_API_KEY", $key, "User")
$env:GEMINI_API_KEY = $key

# Notify Windows Explorer / new processes of environment change
Add-Type -Namespace Win32 -Name NativeEnv -MemberDefinition @"
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
public static extern IntPtr SendMessageTimeout(
    IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam,
    uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);
"@
$result = [UIntPtr]::Zero
[void][Win32.NativeEnv]::SendMessageTimeout(
    [IntPtr]0xFFFF, 0x001A, [UIntPtr]::Zero, "Environment", 0x0002, 5000, [ref]$result
)

Write-Host ""
Write-Host "[OK] Windows ユーザー環境変数 GEMINI_API_KEY を保存しました（再起動後も保持されます / 長さ: $($key.Length) 文字）。" -ForegroundColor Green

# Live connectivity check against Google AI Studio Gemini API (never prints the key)
Write-Host "[..] Google AI Studio Gemini API への疎通を確認中..." -ForegroundColor Cyan
try {
    $uri = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key=" + [Uri]::EscapeDataString($key)
    $resp = Invoke-WebRequest -Uri $uri -Method Get -TimeoutSec 10
    Write-Host "[OK] Gemini API 認証成功 (HTTP $($resp.StatusCode))!" -ForegroundColor Green
} catch {
    $status = if ($_.Exception.Response) { $_.Exception.Response.StatusCode } else { $_.Exception.Message }
    Write-Host "[NG] Gemini API 認証エラー: $status" -ForegroundColor Red
    Write-Host "     キーのコピー漏れや有効状態を確認してください。" -ForegroundColor Yellow
} finally {
    $plain = $null
    $key = $null
}

Write-Host ""
Write-Host "※ 既に開いている他の PowerShell / エディタへ反映するには、ウィンドウを開き直してください。" -ForegroundColor DarkGray
Read-Host "確認できたら Enter キーでウィンドウを閉じます"
