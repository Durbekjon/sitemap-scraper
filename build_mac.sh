#!/bin/bash
# Builds "dist/Sitemap Scraper By Durbek & Bek.dmg". Run on the Mac:  ./build_mac.sh
set -e
cd "$(dirname "$0")"
NAME="Sitemap Scraper By Durbek & Bek"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install -q -r requirements.txt
rm -rf build dist "$NAME.spec"
.venv/bin/python -m PyInstaller --noconfirm --windowed --name "$NAME" \
  --icon assets/icon.icns --add-data "assets/icon.png:assets" \
  --osx-bundle-identifier com.durbekandbek.scraper --collect-all camoufox --collect-all browserforge --collect-all language_tags --collect-all patchright app.py
rm -rf dist/dmg && mkdir dist/dmg
cp -R "dist/$NAME.app" dist/dmg/
ln -s /Applications dist/dmg/Applications
hdiutil create -volname "$NAME" -srcfolder dist/dmg -ov -format UDZO "dist/$NAME.dmg"
rm -rf dist/dmg
echo "Done: dist/$NAME.dmg"
