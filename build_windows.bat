@echo off
rem Builds the Windows app and, if Inno Setup 6 is installed, dist\SitemapScraper-Setup.exe.
rem This is only for the PC that BUILDS the installer (needs Python 3.10+ from python.org).
rem The PC that installs it needs nothing.
cd /d "%~dp0"
if not exist .venv-win py -3 -m venv .venv-win || goto :fail
.venv-win\Scripts\python -m pip install -q -r requirements.txt || goto :fail
if exist build rmdir /s /q build
.venv-win\Scripts\python -m PyInstaller --noconfirm --windowed --name "Sitemap Scraper By Durbek & Bek" --icon assets\icon.ico --add-data "assets/icon.png:assets" --collect-all camoufox --collect-all browserforge --collect-all language_tags --collect-all patchright app.py || goto :fail
set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" echo Inno Setup 6 not found, so only the app folder in dist was built. & pause & exit /b 0
"%ISCC%" installer.iss || goto :fail
echo Done: dist\SitemapScraper-Setup.exe
pause
exit /b 0
:fail
echo BUILD FAILED
pause
exit /b 1
