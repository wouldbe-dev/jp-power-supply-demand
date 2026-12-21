@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set PYEXE=%USERPROFILE%\anaconda3\python.exe
if not exist "%PYEXE%" set PYEXE=python

echo ========================================================
echo  沖縄電力 CSV ローカル取得 ＆ GitHub 自動同期
echo ========================================================
echo.
echo [1/3] GitHub の最新データを取得中 (git pull)...
git pull --rebase --autostash origin main
if errorlevel 1 (
    echo [ERROR] git pull に失敗しました。未コミットの変更がないか確認してください。
    pause
    exit /b 1
)

echo.
echo [2/3] 沖縄電力の最新CSVを取得中...
"%PYEXE%" update_data.py --areas okinawa --no-jepx --retry-pass
set FETCH_RC=%errorlevel%

rem fetch_status.json は GitHub Actions 側が管理するためローカル差分を戻して競合を防ぐ
git checkout -- power_data/fetch_status.json 2>nul

if not "%FETCH_RC%"=="0" (
    echo [ERROR] 取得できなかったデータか、読み込めないファイルがあります。上のログを確認してください。
    pause
    exit /b 1
)

echo.
echo [3/3] 沖縄CSVに変更があれば GitHub へプッシュします...
git add "power_data/*/okinawa_*.csv"
git diff --cached --quiet
if %errorlevel%==0 (
    echo 沖縄電力のデータに変更はありませんでした。
) else (
    git commit -m "data: update okinawa CSV from local"
    git push origin main
    if errorlevel 1 (
        echo [ERROR] git push に失敗しました。
        pause
        exit /b 1
    )
    echo.
    echo 完了！GitHub Actions が自動でダッシュボードを再デプロイします。
)

echo.
pause
