@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "REBUILD_FONTS=0"

if /i "%~1"=="--rebuild-fonts" set "REBUILD_FONTS=1"

echo ==================================================
echo   Usage: pack.bat [--rebuild-fonts]
echo ==================================================

python -c "import lz4, UnityPy, numpy, scipy, PIL, fonttools" >nul 2>&1
if errorlevel 1 (
    echo [0/6] Installing required Python packages...
    python -m pip install lz4 UnityPy numpy scipy Pillow fonttools
    if errorlevel 1 goto :fail
)

if not exist "raw\romfs" (
    echo [ERROR] Game dump not found: raw\romfs
    pause
    exit /b 1
)
if not exist "config\bundle_mapping.json" (
    echo [ERROR] Mapping file not found: config\bundle_mapping.json
    pause
    exit /b 1
)
if not exist "tables" (
    echo [ERROR] tables\ directory not found. Copy cloud .xlsx files into tables\ first.
    pause
    exit /b 1
)

if not exist "build" mkdir "build"
if not exist "dist\reports" mkdir "dist\reports"

if not exist "build\text_assets\bundle_mapping.json" (
    echo.
    echo [1/6] First build: unpacking text assets via config\bundle_mapping.json...
    python tools\en-toolkit\bundle_tool.py unpack raw build\unpacked --map config\bundle_mapping.json --progress auto
    if errorlevel 1 goto :fail

    python -c "import pathlib, shutil, sys; sys.path.insert(0, 'tools/en-toolkit'); import mesg_tool; src, dst = pathlib.Path('build/unpacked'), pathlib.Path('build/text_assets'); dst.mkdir(parents=True, exist_ok=True); shutil.copyfile(src/'bundle_mapping.json', dst/'bundle_mapping.json'); n = sum(1 for f in mesg_tool.list_assets(str(src)) if (d := (src/f).read_bytes()) and (mesg_tool.is_mesg(d) or (mesg_tool.is_json_asset(d) and b'MsgIdName' in d)) and shutil.copyfile(src/f, dst/f)); print('Filtered', n, 'text assets into build/text_assets')"
    if errorlevel 1 goto :fail
) else (
    echo.
    echo [1/6] Reusing cached text assets in build\text_assets
)

echo.
echo [2/6] Collecting .xlsx tables from tables\...
if exist "build\tables" rmdir /s /q "build\tables"
mkdir "build\tables"
python -c "import pathlib, shutil; src, dst = pathlib.Path('tables'), pathlib.Path('build/tables'); files = [p for p in src.rglob('*.xlsx') if not p.name.startswith('~$')]; [shutil.copy2(p, dst/p.name) for p in files]; print('Collected', len(files), 'xlsx files')"
if errorlevel 1 goto :fail

echo.
echo [3/6] Checking and repacking text assets...
python tools\en-toolkit\mesg_tool.py check build\tables -o dist\reports\line_check.xlsx --progress auto
if errorlevel 1 goto :fail

if exist "build\patched" rmdir /s /q "build\patched"
python tools\en-toolkit\mesg_tool.py repack build\text_assets build\tables build\patched --no-pronoun-system --progress auto
if errorlevel 1 goto :fail

if exist "build\patched\repack_report.xlsx" (
    copy /y "build\patched\repack_report.xlsx" "dist\reports\repack_report.xlsx" >nul
)

echo.
if "%REBUILD_FONTS%"=="1" (
    echo [4/6] Rebuilding Chinese fonts...
    if exist "build\fonts" rmdir /s /q "build\fonts"
)
if not exist "build\fonts\romfs" (
    echo [4/6] Baking Chinese TMP fonts into build\fonts...
    python tools\build_font.py --game-dir raw --out-dir build\fonts --font-dir fonts --target all
    if errorlevel 1 goto :fail
) else (
    echo [4/6] Reusing cached fonts in build\fonts (run 'pack.bat --rebuild-fonts' to rebuild)
)

echo.
echo [5/6] Repacking text bundles and merging fonts into dist\romfs...
if exist "dist\romfs" rmdir /s /q "dist\romfs"
xcopy /e /i /y /q "build\fonts\romfs" "dist\romfs" >nul
if errorlevel 1 goto :fail

python tools\en-toolkit\bundle_tool.py repack raw build\patched dist --progress auto
if errorlevel 1 goto :fail

python tools\en-toolkit\bundle_tool.py verify dist build\patched --deep --progress auto
if errorlevel 1 goto :fail

echo.
echo ==================================================
echo   Build succeeded!
echo   LayeredFS dir : dist\romfs
echo   Reports       : dist\reports\repack_report.xlsx
echo                   dist\reports\line_check.xlsx
echo ==================================================
pause
exit /b 0

:fail
echo.
echo [FAILED] Build failed. Check the log above.
pause
exit /b 1
