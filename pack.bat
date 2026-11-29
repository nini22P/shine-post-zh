@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY=python"
set "MESG=tools\en-toolkit\mesg_tool.py"
set "BUNDLE=tools\en-toolkit\bundle_tool.py"
set "FONT=tools\build_font.py"
set "REBUILD_FONTS=0"

if /i "%~1"=="--rebuild-fonts" set "REBUILD_FONTS=1"

echo ==================================================
echo   Usage: pack.bat [--rebuild-fonts]
echo ==================================================

where "%PY%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found in PATH. Please install Python 3.8+.
    pause
    exit /b 1
)

"%PY%" -c "import lz4, UnityPy, numpy, scipy, PIL" >nul 2>&1
if errorlevel 1 (
    echo [0/6] Installing required Python packages...
    "%PY%" -m pip install lz4 UnityPy numpy scipy Pillow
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

rem 1. Unpack original text assets once (reused on subsequent runs)
if not exist "build\text_assets\bundle_mapping.json" (
    echo.
    echo [1/6] First build: unpacking text assets via config\bundle_mapping.json...
    "%PY%" "%BUNDLE%" unpack raw build\unpacked --map config\bundle_mapping.json --progress auto
    if errorlevel 1 goto :fail

    "%PY%" -c "import pathlib, shutil, sys; sys.path.insert(0, 'tools/en-toolkit'); import mesg_tool; src, dst = pathlib.Path('build/unpacked'), pathlib.Path('build/text_assets'); dst.mkdir(parents=True, exist_ok=True); shutil.copyfile(src/'bundle_mapping.json', dst/'bundle_mapping.json'); n = sum(1 for f in mesg_tool.list_assets(str(src)) if (d := (src/f).read_bytes()) and (mesg_tool.is_mesg(d) or (mesg_tool.is_json_asset(d) and b'MsgIdName' in d)) and shutil.copyfile(src/f, dst/f)); print('Filtered', n, 'text assets into build/text_assets')"
    if errorlevel 1 goto :fail
) else (
    echo.
    echo [1/6] Reusing cached text assets in build\text_assets
)

rem 2. Collect all .xlsx files recursively from tables\ (ignoring ~$ temp files)
echo.
echo [2/6] Collecting .xlsx tables from tables\...
if exist "build\tables" rmdir /s /q "build\tables"
mkdir "build\tables"
"%PY%" -c "import pathlib, shutil; src, dst = pathlib.Path('tables'), pathlib.Path('build/tables'); files = [p for p in src.rglob('*.xlsx') if not p.name.startswith('~$')]; [shutil.copy2(p, dst/p.name) for p in files]; print('Collected', len(files), 'xlsx files')"
if errorlevel 1 goto :fail

rem 3. Check line counts and repack MESG/JSON
echo.
echo [3/6] Checking and repacking text assets...
"%PY%" "%MESG%" check build\tables -o dist\reports\line_check.xlsx --progress auto
if errorlevel 1 goto :fail

if exist "build\patched" rmdir /s /q "build\patched"
"%PY%" "%MESG%" repack build\text_assets build\tables build\patched --no-pronoun-system --progress auto
if errorlevel 1 goto :fail

if exist "build\patched\repack_report.xlsx" (
    copy /y "build\patched\repack_report.xlsx" "dist\reports\repack_report.xlsx" >nul
)

rem 4. Bake Chinese fonts (cached in build\fonts; pass --rebuild-fonts to force)
echo.
if "%REBUILD_FONTS%"=="1" (
    echo [4/6] Rebuilding Chinese fonts...
    if exist "build\fonts" rmdir /s /q "build\fonts"
)
if not exist "build\fonts\romfs" (
    echo [4/6] Baking Chinese TMP fonts into build\fonts...
    "%PY%" "%FONT%" --game-dir raw --out-dir build\fonts --charset assets\chars.txt --target all
    if errorlevel 1 goto :fail
) else (
    echo [4/6] Reusing cached fonts in build\fonts (run 'pack.bat --rebuild-fonts' to rebuild)
)

rem 5. Assemble dist\romfs (fonts + repacked text bundles) and verify
echo.
echo [5/6] Repacking text bundles and merging fonts into dist\romfs...
if exist "dist\romfs" rmdir /s /q "dist\romfs"
xcopy /e /i /y /q "build\fonts\romfs" "dist\romfs" >nul
if errorlevel 1 goto :fail

"%PY%" "%BUNDLE%" repack raw build\patched dist --progress auto
if errorlevel 1 goto :fail

"%PY%" "%BUNDLE%" verify dist build\patched --deep --progress auto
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
