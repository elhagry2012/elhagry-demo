@echo off
REM Elhagry ERP - desktop interface (Tkinter)
chcp 65001 >nul
cd /d "%~dp0"
python scripts\seed_demo.py --ensure
if not errorlevel 1 python elhagry_erp.py
if errorlevel 1 pause
