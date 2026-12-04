@echo off
chcp 65001 >nul
title Atmos Interactive Position Test
cd /d "%~dp0"

rem ---- 查找 Python：先看官方安装目录，再退回 PATH ----
rem 想固定用某个解释器，直接把完整路径写进下面这行：set "PY=D://Python//python.exe"
set "PY="
for %%D in ("%LOCALAPPDATA%\Programs\Python\Python313" "%LOCALAPPDATA%\Programs\Python\Python312" "%LOCALAPPDATA%\Programs\Python\Python311" "%LOCALAPPDATA%\Programs\Python\Python310" "%LOCALAPPDATA%\Programs\Python\Python39") do (
    if not defined PY if exist "%%~D\python.exe" set "PY=%%~D\python.exe"
)
if not defined PY (
    where python >nul 2>&1
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    echo ERROR: 没找到 Python 3.9+。
    echo   装的时候请勾选 "Add Python to PATH"，或在本文件里写死 PY 路径。
    pause
    exit /b 1
)
"%PY%" -V >nul 2>&1
if errorlevel 1 (
    echo ERROR: 找到的 Python 跑不起来：%PY%
    pause
    exit /b 1
)

echo ============================================================
echo  Atmos Interactive Position Tester
echo  Before: Windows Spatial Sound = Dolby Atmos for Home Theater
echo          Close Minecraft first.
echo ============================================================
echo.
echo  Opening GUI... drag the sliders to move the sound in real time.
echo  Start with "A/B Compare" button to hear ceiling vs front.
echo.

"%PY%" interactive_atmos.py

if errorlevel 1 (
  echo.
  echo Python exited with an error. See above.
)
pause
