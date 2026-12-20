@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set PYEXE=%USERPROFILE%\anaconda3\python.exe
if not exist "%PYEXE%" set PYEXE=python

echo ========================================================
echo  資源エネルギー庁 電力調査統計 Excel 取り込み ＆ GitHub 同期
echo ========================================================
echo  ブラウザで Downloads フォルダへ保存した 1-1-*.xlsx / 2-1-*.xlsx
echo  （または power_data\meti_ep002\ 内のExcel）を自動パースして反映します。
echo.
echo [1/3] GitHub の最新データを取得中 (git pull)...
git pull --rebase origin main
if errorlevel 1 (
    echo [ERROR] git pull に失敗しました。未コミットの変更がないか確認してください。
    pause
    exit /b 1
)

echo.
echo [2/3] 電力調査統計 Excel を取り込み・集計中...
"%PYEXE%" update_jp_stats.py --import-downloads --local-only
if errorlevel 1 (
    echo [ERROR] 集計処理に失敗しました。
    pause
    exit /b 1
)

echo.
echo [3/3] 集計CSVに変更があれば GitHub へプッシュします...
git add "power_data/jp_stats/ep002_*.csv"
git diff --cached --quiet
if %errorlevel%==0 (
    echo 電力調査統計データに変更はありませんでした。
) else (
    git commit -m "data: update METI ep002 capacity and generation CSVs from local"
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
