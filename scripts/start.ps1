# Запуск всего стенда одной командой (на ноутбуке): Docker -> координатор -> проверка серверов -> браузер.
# Использование: двойной щелчок по start.bat в корне проекта  (или: powershell -File scripts\start.ps1 [-Build])
#   -Build  пересобрать образы (нужно только после изменения кода)
param([switch]$Build)

# Адреса настоящих серверов (виртуальные машины на втором компьютере). Если роутер выдал другие — поправьте здесь.
$Servers = [ordered]@{ "worker-1" = "192.168.0.91"; "worker-2" = "192.168.0.32"; "worker-3" = "192.168.0.55"; "worker-4" = "192.168.0.87" }
$LaptopIp = "192.168.0.21"          # адрес ноутбука, записанный в /etc/hosts на серверах (строка «coordinator-tls»)
$Url = "https://localhost:8443"

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
function Say($t, $c = "Cyan") { Write-Host $t -ForegroundColor $c }

# 1. Docker
docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Say "1/4 Запускаю Docker Desktop (1–2 минуты)…"
    Start-Process "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    for ($i = 0; $i -lt 60; $i++) { Start-Sleep 3; docker info *> $null; if ($LASTEXITCODE -eq 0) { break } }
    if ($LASTEXITCODE -ne 0) { Say "Docker не запустился. Откройте Docker Desktop вручную и повторите." "Red"; exit 1 }
} else { Say "1/4 Docker уже работает." }

# 2. Координатор (пароль берём из secrets, чтобы он не менялся)
Say "2/4 Запускаю координатор и базу данных…"
$pw = Select-String -Path secrets\demo-users.txt -Pattern '^administrator: (.+)$' -ErrorAction SilentlyContinue
if ($pw) { $env:LC_DEMO_PASSWORD = $pw.Matches[0].Groups[1].Value }
$files = "-f", "deploy/compose.demo.yml", "-f", "deploy/compose.vm.yml"
if ($Build) { docker compose @files up -d --build } else { docker compose @files up -d }
if ($LASTEXITCODE -ne 0) { Say "Не удалось запустить стенд (см. сообщение выше)." "Red"; exit 1 }

Say "    жду готовности сайта…"
$ready = $false
for ($i = 0; $i -lt 60 -and -not $ready; $i++) {
    try { $code = (curl.exe -sk -o NUL -w "%{http_code}" "$Url/login"); $ready = ($code -eq "200") } catch {}
    if (-not $ready) { Start-Sleep 3 }
}
if (-not $ready) { Say "Сайт не отвечает за 3 минуты: docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml logs coordinator-1" "Red"; exit 1 }

# 3. Серверы и адрес ноутбука
Say "3/4 Проверяю серверы (виртуальные машины должны быть включены на втором компьютере)…"
$up = 0
foreach ($n in $Servers.Keys) {
    $ok = (Test-NetConnection $Servers[$n] -Port 22 -WarningAction SilentlyContinue -InformationLevel Quiet)
    if ($ok) { $up++; Say ("    {0,-9} {1,-15} включён" -f $n, $Servers[$n]) "Green" }
    else { Say ("    {0,-9} {1,-15} НЕ отвечает (включите ВМ или проверьте адрес)" -f $n, $Servers[$n]) "Yellow" }
}
$mine = @(Get-NetIPAddress -AddressFamily IPv4 | Select-Object -ExpandProperty IPAddress)
if ($mine -notcontains $LaptopIp) {
    Say "    ВНИМАНИЕ: у ноутбука теперь другой адрес ($($mine -join ', ')), а серверы ждут $LaptopIp. См. docs\real-servers-demo.md, раздел 4." "Yellow"
}

# 4. Готово
Say "4/4 Готово. Открываю $Url" "Green"
Start-Process $Url
Write-Host ""
Write-Host "  Логин: administrator   Пароль: $(if ($pw) { $env:LC_DEMO_PASSWORD } else { '(см. secrets\demo-users.txt)' })"
Write-Host "  Браузер предупредит о сертификате — это нормально: «Дополнительно» → «Перейти на сайт»."
Write-Host "  Серверы онлайн: $up из $($Servers.Count). Дальше: Серверы → Задания → Создать задание → Запустить."
Write-Host "  Выключить всё: двойной щелчок по stop.bat"
