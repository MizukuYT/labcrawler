@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Останавливаю стенд (данные сохраняются)...
docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml stop
echo.
echo Готово. Теперь можно выключить виртуальные машины (в VirtualBox: Машина - Закрыть - Послать сигнал завершения работы), затем компьютеры.
pause
