@echo off
curl -L -o ff.zip https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-lgpl.zip
powershell -Command "Expand-Archive ff.zip -DestinationPath ff -Force"
mkdir ffmpeg 2>nul
copy /y ff\*\bin\ffmpeg.exe ffmpeg\
copy /y ff\*\bin\ffprobe.exe ffmpeg\
rmdir /s /q ff & del ff.zip
echo FFmpeg OK. Double-click MO-TOOL.bat
pause
