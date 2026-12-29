@echo off
REM Elhagry ERP - web interface on this computer only (127.0.0.1). The company comes from .env (ELHAGRY_CLIENT).
REM First run without a configured company: fictional demo data is created automatically in clients\demo.
REM Temporary use on the local network (explicit choice): set ELHAGRY_BIND=192.168.x.x in the same window first.
chcp 65001 >nul
title Elhagry ERP
cd /d "%~dp0"
python scripts\seed_demo.py --ensure
if errorlevel 1 goto end
if exist ".env" findstr /x /c:"ELHAGRY_CLIENT=demo" ".env" >nul && if exist "clients\demo\initial_admin_password.txt" type "clients\demo\initial_admin_password.txt"
if not defined ELHAGRY_BIND set "ELHAGRY_BIND=127.0.0.1"
python -m streamlit run streamlit_app.py --server.address %ELHAGRY_BIND% --server.showEmailPrompt false
:end
pause
