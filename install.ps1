# Автоматическая установка и запуск координатора LabCrawler одной командой на Windows 10/11 (PowerShell).
# Использование:
#   irm https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.ps1 | iex
& {
    $ErrorActionPreference = "Stop"

    $RepoUrl = if ($env:LC_REPO_URL) { $env:LC_REPO_URL } else { "https://github.com/MizukuYT/labcrawler.git" }
    $Branch = if ($env:LC_BRANCH) { $env:LC_BRANCH } else { "main" }

    function Write-Step([string]$Msg) { Write-Host "[LabCrawler] $Msg" -ForegroundColor Cyan }
    function Write-Warn([string]$Msg) { Write-Host "[LabCrawler] $Msg" -ForegroundColor Yellow }
    function Fail([string]$Msg) { Write-Host "[LabCrawler] ОШИБКА: $Msg" -ForegroundColor Red; throw $Msg }

    function Update-SessionPath {
        $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
        $user = [Environment]::GetEnvironmentVariable("Path", "User")
        $extra = @(
            "$env:ProgramFiles\Git\cmd",
            "$env:ProgramFiles\Docker\Docker\resources\bin"
        ) | Where-Object { Test-Path $_ }
        $parts = @($machine, $user) + $extra | Where-Object { $_ }
        $env:Path = ($parts -join ";")
    }

    function Ensure-WingetPackage([string]$Id, [string]$Title) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            return $false
        }
        Write-Step "Устанавливаю $Title через winget ($Id)..."
        winget install --id $Id -e --source winget --accept-package-agreements --accept-source-agreements --silent
        Update-SessionPath
        return ($LASTEXITCODE -eq 0)
    }

    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        [void](Ensure-WingetPackage -Id "Git.Git" -Title "Git")
    }

    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        [void](Ensure-WingetPackage -Id "Docker.DockerDesktop" -Title "Docker Desktop")
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
            Fail "Docker Desktop не найден в PATH. Если он только что установился — перезагрузите Windows и повторите команду."
        }
    }

    $null = docker info 2>$null
    if ($LASTEXITCODE -ne 0) {
        $exe = @(
            "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe",
            "$env:LocalAppData\Docker\Docker Desktop.exe"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
        if ($exe) {
            Write-Step "Запускаю Docker Desktop и жду готовности..."
            Start-Process -FilePath $exe | Out-Null
        } else {
            Write-Warn "Docker не отвечает — жду запуска службы Docker..."
        }
        $dockerReady = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 4
            $null = docker info 2>$null
            if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break }
        }
        if (-not $dockerReady) {
            Fail "Docker Desktop не успел запуститься (или требует перезагрузки для WSL2). Дождитесь статуса Engine running и повторите команду."
        }
    }

    $null = docker compose version 2>$null
    if ($LASTEXITCODE -ne 0) {
        Fail "Не найден плагин docker compose (нужен Docker Desktop с Compose v2)."
    }

    if ((Test-Path ".\docker-compose.yml") -and (Test-Path ".\deploy\Dockerfile") -and ((Get-Content ".\docker-compose.yml" -Raw) -match "labcrawler")) {
        $TargetDir = (Get-Location).Path
        Write-Step "Обнаружен локальный репозиторий LabCrawler: $TargetDir"
    } else {
        $TargetDir = if ($env:LC_DIR) { $env:LC_DIR } else { Join-Path $HOME "labcrawler" }
        if (Test-Path (Join-Path $TargetDir ".git")) {
            Write-Step "Обновляю репозиторий в $TargetDir..."
            git -C $TargetDir fetch --depth 1 origin $Branch
            if ($LASTEXITCODE -ne 0) { Fail "Не удалось получить обновления Git." }
            git -C $TargetDir checkout -B $Branch "origin/$Branch"
            if ($LASTEXITCODE -ne 0) { Fail "Не удалось переключиться на ветку $Branch." }
        } elseif ((Test-Path $TargetDir) -and ((Get-ChildItem -Force $TargetDir | Measure-Object).Count -gt 0)) {
            Fail "Каталог $TargetDir уже существует и не пуст. Укажите другой путь через `$env:LC_DIR."
        } elseif (Get-Command git -ErrorAction SilentlyContinue) {
            Write-Step "Клонирую $RepoUrl ($Branch) в $TargetDir..."
            git clone --branch $Branch --depth 1 $RepoUrl $TargetDir
            if ($LASTEXITCODE -ne 0) { Fail "Ошибка git clone." }
        } else {
            $zipUrl = ($RepoUrl -replace '\.git$', '') + "/archive/refs/heads/$Branch.zip"
            $tmp = Join-Path $env:TEMP ("lc-src-" + [guid]::NewGuid().ToString("N"))
            New-Item -ItemType Directory -Path $tmp | Out-Null
            try {
                Write-Step "Git не установлен — скачиваю архив $zipUrl..."
                $zip = Join-Path $tmp "repo.zip"
                Invoke-WebRequest -Uri $zipUrl -OutFile $zip -UseBasicParsing
                Expand-Archive -Path $zip -DestinationPath $tmp -Force
                $root = Get-ChildItem -Path $tmp -Directory | Select-Object -First 1
                if (-not $root) { Fail "Пустой архив репозитория." }
                Move-Item -Path $root.FullName -Destination $TargetDir
            } finally {
                Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }

    $ServerIp = "127.0.0.1"
    try {
        $ipObj = Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -ne $null -and $_.NetAdapter.Status -eq "Up" } |
            Select-Object -First 1
        if ($ipObj -and $ipObj.IPv4Address) {
            $ServerIp = $ipObj.IPv4Address.IPAddress
        }
    } catch { }

    Push-Location $TargetDir
    try {
        $envFile = Join-Path $TargetDir ".env"
        if (-not (Test-Path $envFile) -and $ServerIp -and $ServerIp -ne "127.0.0.1") {
            [System.IO.File]::WriteAllText($envFile, "LC_EXTRA_SITE_ADDRS=${ServerIp}:443`n", [System.Text.UTF8Encoding]::new($false))
        }

        Write-Step "Собираю образ и запускаю координатор LabCrawler одной командой (docker compose up -d --build)..."
        docker compose up -d --build
        if ($LASTEXITCODE -ne 0) { Fail "docker compose up завершился с ошибкой." }

        Write-Step "Ожидаю готовности координатора на порту 8443..."
        $ready = $false
        $hasCurl = [bool](Get-Command curl.exe -ErrorAction SilentlyContinue)
        for ($i = 0; $i -lt 30; $i++) {
            if ($hasCurl) {
                $null = curl.exe -skf https://127.0.0.1:8443/api/health 2>$null
                if ($LASTEXITCODE -eq 0) { $ready = $true; break }
            } else {
                try {
                    $handler = New-Object System.Net.Http.HttpClientHandler
                    $handler.ServerCertificateCustomValidationCallback = { $true }
                    $hc = New-Object System.Net.Http.HttpClient($handler)
                    $resp = $hc.GetAsync("https://127.0.0.1:8443/api/health").GetAwaiter().GetResult()
                    $hc.Dispose()
                    if ([int]$resp.StatusCode -eq 200) { $ready = $true; break }
                } catch { }
            }
            Start-Sleep -Seconds 2
        }

        if (-not $ready) {
            Write-Warn "Координатор не ответил вовремя. Последние логи:"
            docker compose logs --tail 30 coordinator-1 coordinator-2
            Fail "Проверьте состояние командой: cd `"$TargetDir`"; docker compose ps"
        }
    } finally {
        Pop-Location
    }

    Write-Host ""
    Write-Step "============================================================"
    Write-Step "LabCrawler успешно установлен и запущен на Windows!"
    Write-Step "Каталог проекта: $TargetDir"
    Write-Step "Веб-интерфейс:   https://${ServerIp}:8443"
    Write-Step "Локально:        https://localhost:8443"
    Write-Step "Вход по умолч.:  administrator / LabCrawler2026"
    Write-Step ""
    Write-Step "Локальные агенты и mock НЕ запущены."
    Write-Step "Подключение 3 ВМ: Серверы -> + Добавить агента (SSH + Ansible -> Docker lc-agent)."
    Write-Step "Проверка статуса: cd `"$TargetDir`"; docker compose ps"
    Write-Step "Остановка:        cd `"$TargetDir`"; docker compose down"
    Write-Step "============================================================"
}
