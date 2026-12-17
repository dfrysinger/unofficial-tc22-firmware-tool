@echo off
setlocal
pushd "%~dp0" || exit /b 1

where dotnet >nul 2>nul
if errorlevel 1 (
  echo The .NET 8 SDK or newer is required to build the Windows release.
  echo Download it from https://dotnet.microsoft.com/download
  pause
  exit /b 1
)

set "APP_OUTPUT=%CD%\Unofficial TC22 Firmware Tool"
set "RELEASE=%CD%\Unofficial TC22 Firmware Tool for Windows"
set "SUPPORT=%RELEASE%\Support"
set "ZIP=%CD%\Unofficial TC22 Firmware Tool for Windows.zip"

echo Building Unofficial TC22 Firmware Tool...
dotnet publish "windows\TC22FirmwareTool\TC22FirmwareTool.csproj" ^
  --configuration Release ^
  --runtime win-x64 ^
  --self-contained true ^
  --output "%APP_OUTPUT%"
if errorlevel 1 goto build_failed

if exist "%RELEASE%" rmdir /s /q "%RELEASE%"
if exist "%RELEASE%" goto build_failed
mkdir "%SUPPORT%"
if errorlevel 1 goto build_failed

copy /y "%APP_OUTPUT%\Unofficial TC22 Firmware Tool.exe" "%RELEASE%\" >nul
if errorlevel 1 goto build_failed
for %%F in (
  "start-editor.cmd"
  "tc22_editor.html"
  "tc22_editor.py"
  "tc22_flash.py"
  "tc22_layout.py"
  "tc22_preview.py"
  "tc22_replay_image.py"
  "tc22_station.webp"
  "tc22_station_cord.webp"
  "tc22_knob_base.webp"
  "tc22_knob_tick.webp"
  "tc22_knob_shine.webp"
  "tc22_surprise.webp"
  "tc22_theme.py"
  "tc22_windows.py"
) do (
  copy /y "%%~F" "%SUPPORT%\" >nul
  if errorlevel 1 goto build_failed
)

powershell -NoProfile -Command ^
  "Get-ChildItem -LiteralPath $env:RELEASE | Compress-Archive -DestinationPath $env:ZIP -CompressionLevel Optimal -Force"
if errorlevel 1 goto build_failed

echo.
echo Built: %ZIP%
start "" explorer.exe /select,"%ZIP%"
popd
exit /b 0

:build_failed
echo.
echo The Windows release build failed.
pause
popd
exit /b 1
