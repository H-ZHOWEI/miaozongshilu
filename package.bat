@echo off
chcp 65001 > nul
:: 打包脚本（与仓库发布版一致）
pyinstaller --onefile --windowed --noconsole --noconfirm ^
--name "喵踪时录" ^
--icon=application-note.ico ^
--hidden-import=updater ^
reminder_app.py

echo.
echo 构建完成！可执行文件位于 dist 目录下
echo 文件名称：喵踪时录.exe
echo.
pause
