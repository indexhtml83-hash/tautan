<#  veett.ps1 - token tetap antar-sesi, server, dan uji keamanan
    .\veett.ps1              server DRY-RUN (lakukan ini dulu)
    .\veett.ps1 -Check       uji token + kill-switch ke server dry-run yang sedang jalan
    .\veett.ps1 -Live        server LIVE (diminta konfirmasi)
    .\veett.ps1 -NewToken    ganti token
    Tambahkan -Lan 192.168.1.10 untuk iPhone (cert.pem/key.pem di $env:LOCALAPPDATA\veett-cert) #>
param([switch]$Live, [switch]$Check, [switch]$NewToken, [string]$Lan)
$ErrorActionPreference = 'Stop'

$token = [Environment]::GetEnvironmentVariable('VEETT_BRIDGE_TOKEN', 'User')
if ($NewToken -or -not $token) {
    $bytes = New-Object byte[] 24
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_')
    [Environment]::SetEnvironmentVariable('VEETT_BRIDGE_TOKEN', $token, 'User')
    Write-Host 'Token baru dibuat. Restart server dan isi ulang di camera UI.'
}
$env:VEETT_BRIDGE_TOKEN = $token

$base = if ($Lan) { "https://${Lan}:8765" } else { 'http://127.0.0.1:8765' }
$origin = if ($Lan) { $base } else { 'http://localhost:8000' }

if ($Check) {
    function Send($name, $payload = @{}, $key = $token) {
        Invoke-RestMethod "$base/event" -Method Post -ContentType 'application/json' `
            -Headers @{ Origin = $origin; 'X-Veett-Token' = $key } `
            -Body (@{ name = $name; payload = $payload } | ConvertTo-Json)
    }
    function Assert($ok, $label) { if (-not $ok) { throw "GAGAL: $label" }; Write-Host "LULUS: $label" }

    $ping = Send 'ping'
    Assert ($ping.reason -like 'dry_run*') 'server dalam mode dry-run'
    Assert (-not $ping.state.killed) 'kill-switch tidak sedang aktif'
    $status = 0
    try { Send 'ping' @{} 'token-salah' | Out-Null } catch { $status = [int]$_.Exception.Response.StatusCode }
    Assert ($status -eq 401) 'token salah ditolak (401)'
    try {
        Assert (Send 'kill_switch' @{ active = $true }).ok 'kill-switch aktif'
        Assert ((Send 'volume_up').reason -eq 'killed') 'aksi diblokir saat kill'
    } finally {
        Send 'kill_switch' @{ active = $false } | Out-Null
    }
    Assert (Send 'volume_up').ok 'aksi diterima lagi (dry-run)'
    Assert ((Send 'volume_up').reason -eq 'cooldown') 'cooldown menahan spam'
    return
}

$argsList = @("$PSScriptRoot\bridge_server.py")
if ($Lan) {
    $certs = "$env:LOCALAPPDATA\veett-cert"
    $argsList += '--host', $Lan, '--cert', "$certs\cert.pem", '--key', "$certs\key.pem"
}
if ($Live) {
    if ((Read-Host 'Sudah lulus -Check, Test Koneksi, dan kill-switch? Ketik LIVE') -cne 'LIVE') { return }
    $argsList += '--live'
}
try { Set-Clipboard $token; Write-Host 'Token ada di clipboard: tempel ke camera UI.' } catch {}
if (-not $Lan) { Write-Host "UI (terminal lain): python -m http.server 8000 --bind 127.0.0.1 -d `"$PSScriptRoot`"" }
python @argsList
