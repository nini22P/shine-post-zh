@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "REBUILD_FONTS=0"
set "CLEAN=0"

for %%A in (%*) do (
    if /i "%%~A"=="--rebuild-fonts" set "REBUILD_FONTS=1"
    if /i "%%~A"=="--clean"         set "CLEAN=1"
)

echo ==================================================
echo   Usage: pack.bat [--rebuild-fonts] [--clean]
echo ==================================================

python -c "import lz4, numpy, scipy, PIL, fontTools, texture2ddecoder, astc-encoder-py" >nul 2>&1
if errorlevel 1 (
    echo Installing required Python packages...
    python -m pip install lz4 numpy scipy Pillow fontTools texture2ddecoder astc-encoder-py
    if errorlevel 1 goto :fail
)

if not exist "raw\romfs" (
    echo [ERROR] Game dump not found: raw\romfs
    pause
    exit /b 1
)

if not exist "build" mkdir "build"
if not exist "data" mkdir "data"

if not exist "data\text.csv" (
    echo.
    echo data\text.csv not found. Extracting text from raw\...
    python tools\sp_tool.py export --raw raw --index build\index.sqlite --type text -o data\text.csv --qtable SelfCallName,CorpAdventure,CorpLiveCostume,LiveStage,LiveSetlist,Music,CorpFundingCommand,CorpSponsorPertner,TutorialFlag
    if errorlevel 1 goto :fail
    echo.
    echo ==================================================
    echo   Extracted: data\text.csv
    echo   Please translate data\text.csv and run pack.bat again.
    echo ==================================================
    pause
    exit /b 0
)

echo.
echo Found data\text.csv, proceeding to build...

echo.
if "%REBUILD_FONTS%"=="1" (
    echo Rebuilding Chinese fonts...
    if exist "build\fonts" rmdir /s /q "build\fonts"
)
if not exist "build\fonts\romfs" (
    echo Baking Chinese TMP fonts into build\fonts...
    python tools\build_font.py --game-dir raw --out-dir build\fonts --font-dir fonts --target all
    if errorlevel 1 goto :fail
) else (
    echo Reusing cached fonts in build\fonts ^(pass --rebuild-fonts to rebuild^)
)

echo.
if "%CLEAN%"=="1" (
    echo Cleaning build\romfs and build cache...
    if exist "build\romfs" rmdir /s /q "build\romfs"
    if exist "build\build_cache.json" del /q "build\build_cache.json"
)

echo Syncing cached fonts into build\romfs...
xcopy /e /i /y /q "build\fonts\romfs" "build\romfs" >nul
if errorlevel 1 goto :fail

echo Importing from data\ into build\romfs...
python tools\sp_tool.py import --raw raw --index build\index.sqlite -i data -o build --cache build\build_cache.json --no-pronoun-system
if errorlevel 1 goto :fail

echo.
echo ==================================================
echo   Build succeeded!
echo   Index         : build\index.sqlite
echo   LayeredFS dir : build\romfs
echo ==================================================
pause
exit /b 0

:fail
echo.
echo [FAILED] Build failed. Check the log above.
pause
exit /b 1