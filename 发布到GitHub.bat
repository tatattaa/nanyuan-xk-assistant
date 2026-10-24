@echo off
rem ============================================================
rem  Publish to GitHub  (one-click)
rem  Steps: 1) ensure logged in  2) create repo  3) push
rem  2026-10-24: 不再写死 C:\qiangke / gh.exe 绝对路径 ——
rem  用脚本所在目录（%~dp0）+ PATH 里的 gh（找不到再试常见安装位置）。
rem ============================================================

cd /d "%~dp0"

echo.
echo [1/3] Checking if you are logged into GitHub...
set "GH=gh"
where gh >nul 2>&1
if errorlevel 1 (
    if exist "%ProgramFiles%\GitHub CLI\gh.exe" (
        set "GH=%ProgramFiles%\GitHub CLI\gh.exe"
    ) else (
        echo gh CLI not found. Install it first:  winget install GitHub.cli
        pause
        exit /b 1
    )
)
"%GH%" auth status >nul 2>&1
if errorlevel 1 (
    echo.
    echo You are NOT logged in yet. Starting login...
    echo A one-time code will appear. Open the browser to authorize it.
    echo.
    "%GH%" auth login
    if errorlevel 1 (
        echo Login failed. Please run this again after authorizing.
        pause
        exit /b 1
    )
)

echo.
echo [2/3] Creating repository "nanyuan-xk-assistant" (public)...
"%GH%" repo create nanyuan-xk-assistant --public --source=. --remote=origin --push
if errorlevel 1 (
    echo.
    echo Failed to create/push. Possible reasons:
    echo   - The repo name already exists under your account.
    echo   - The folder already has a remote named "origin".
    echo.
    echo You can retry manually with:
    echo   cd /d "%~dp0"
    echo   gh repo create nanyuan-xk-assistant --public --source=. --remote=origin --push
    pause
    exit /b 1
)

echo.
echo [3/3] Done! Your project is now live at:
echo   https://github.com/YOUR_USERNAME/nanyuan-xk-assistant
echo.
pause
