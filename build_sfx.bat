@echo off
REM Build MEECI-setup.exe (self-extracting installer with a GUI)
setlocal
cd /d %~dp0

echo [1/5] building app...
if exist build rmdir /s /q build
if exist dist\MEECI rmdir /s /q dist\MEECI
python -m PyInstaller --noconfirm --clean --windowed --onedir ^
  --name MEECI --icon icon.ico --add-data "ui;ui" --add-binary "bin\ffmpeg.exe;bin" app.py
if errorlevel 1 goto :fail
copy /y meeci-icon-transparent.svg dist\MEECI\ >nul

echo [2/5] zipping app...
if exist "%TEMP%\MEECI_sfx" rmdir /s /q "%TEMP%\MEECI_sfx"
mkdir "%TEMP%\MEECI_sfx"
tar -a -c -f "%TEMP%\MEECI_sfx\MEECI.zip" -C dist MEECI
if errorlevel 1 goto :fail

echo [3/5] building installer...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name MEECI-setup --icon icon.ico ^
  --add-data "%TEMP%\MEECI_sfx\MEECI.zip;." sfx_launcher.py
if errorlevel 1 goto :fail

echo [4/5] cleaning up...
rmdir /s /q build 2>nul
rmdir /s /q dist\MEECI 2>nul
del "MEECI.spec" 2>nul
del "MEECI-setup.spec" 2>nul
del "MEECI-sfx.spec" 2>nul

echo [5/5] done.
echo.
echo Output: dist\MEECI-setup.exe
exit /b 0

:fail
echo BUILD FAILED
exit /b 1
