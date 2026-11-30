@echo off
title Exness MT5 Local Bridge - CoinRadar
echo ========================================================
echo   KICH HOAT EXNESS MT5 LOCAL BRIDGE AUTO-TRADER
echo ========================================================
echo.
:loop
"C:\Users\vivas\AppData\Local\Python\bin\python.exe" "c:\Users\vivas\Desktop\Coin\mt5_bridge_worker.py"
echo.
echo [Bridge] Tien trinh dung, se tu dong khoi dong lai sau 3 giay...
timeout /t 3 /nobreak >nul
goto loop
