# Otvori webovy dashboard dosky 1 v prehliadaci (PC s Windows, pristup na dosku cez Tailscale).
#   powershell -ExecutionPolicy Bypass -File scripts\open_dashboard.ps1            otvor dashboard
#   powershell -ExecutionPolicy Bypass -File scripts\open_dashboard.ps1 -Restart   restartuj sluzby a otvor
#   powershell -ExecutionPolicy Bypass -File scripts\open_dashboard.ps1 -Shortcut  vytvor ikonu na ploche
# Adresa s tokenom sa ulozi do %USERPROFILE%\.kd240sync_dashboard_url.txt (token sa nevypisuje).
# Predpoklad: v ~/.ssh/config je hostitel "kria1" (doska 1) a "kria2" (doska 2 cez kria1).
param([switch]$Restart, [switch]$Shortcut, [string]$Board = "kria1", [string]$BoardIp = "100.79.102.96", [int]$Port = 8080)
$ErrorActionPreference = "Stop"
$urlFile = Join-Path $env:USERPROFILE ".kd240sync_dashboard_url.txt"

if ($Shortcut) {
    $lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "KD240 Dashboard.lnk"
    $ws = New-Object -ComObject WScript.Shell
    $s = $ws.CreateShortcut($lnk)
    $s.TargetPath = "powershell.exe"
    $s.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    $s.WorkingDirectory = Split-Path $PSCommandPath
    $s.IconLocation = "shell32.dll,13"
    $s.Save()
    Write-Host "Ikona vytvorena: $lnk"
    exit 0
}

if ($Restart) {
    Write-Host "Restart sluzieb (pyta heslo pre sudo na kazdej doske)..."
    ssh -t kria2 "sudo systemctl restart kd240-tsn kd240-receiver"
    ssh -t $Board "sudo systemctl restart kd240-tsn kd240-dashboard"
}

# cakaj, kym dashboard odpoveda (po zapnuti dosky to trva asi minutu)
$ok = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 -Uri "http://${BoardIp}:$Port/favicon.ico"
        $ok = $true; break
    } catch {
        if ($_.Exception.Response) { $ok = $true; break }   # odpoved (aj 401/404) = server bezi
        if ($i -eq 0) { Write-Host "Cakam na dashboard na ${BoardIp}:$Port ..." }
        Start-Sleep -Seconds 2
    }
}
if (-not $ok) {
    Write-Host "Dashboard neodpoveda. Skontroluj: ssh $Board 'systemctl status kd240-dashboard'"
    Read-Host "Enter zatvori okno"
    exit 1
}

if (-not (Test-Path $urlFile)) {
    $tok = (ssh $Board "cat ~/.kd240sync_dashboard_token").Trim()
    if (-not $tok) { Write-Host "Token sa nepodarilo nacitat."; exit 1 }
    Set-Content -Path $urlFile -Value "http://${BoardIp}:$Port/?token=$tok" -Encoding ascii -NoNewline
    Remove-Variable tok
}
Start-Process (Get-Content $urlFile -Raw).Trim()
