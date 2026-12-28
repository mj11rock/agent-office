#!/bin/zsh
# Собирает «Agent Office.app»: отдельное окно офиса со встроенным сервером.
# Запуск: ./build-app.sh [папка назначения, по умолчанию ~/Applications]
set -euo pipefail
here="${0:A:h}"
dest="${1:-$HOME/Applications}"
app="$dest/Agent Office.app"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

swiftc -O "$here/app/main.swift" -o "$work/AgentOffice" -framework Cocoa -framework WebKit

python3 "$here/app/make_icon.py" "$work/icon.png"
mkdir "$work/AppIcon.iconset"
for s in 16 32 128 256 512; do
  sips -z $s $s "$work/icon.png" --out "$work/AppIcon.iconset/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$work/icon.png" --out "$work/AppIcon.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$work/AppIcon.iconset" -o "$work/AppIcon.icns"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$work/AgentOffice" "$app/Contents/MacOS/AgentOffice"
cp "$work/AppIcon.icns" "$here/server.py" "$here/index.html" "$app/Contents/Resources/"
command -v python3 > "$app/Contents/Resources/python-path"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Agent Office</string>
  <key>CFBundleDisplayName</key><string>Офис агентов</string>
  <key>CFBundleIdentifier</key><string>local.agent-office</string>
  <key>CFBundleExecutable</key><string>AgentOffice</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Офис агентов переключает вкладки iTerm2 и отправляет в них ваши сообщения агентам.</string>
</dict></plist>
PLIST
# Подпись. Для раздачи другим нужен сертификат «Developer ID Application»
# (сертификат «Apple Development» годится только для своих устройств).
#   SIGN_ID          имя сертификата; по умолчанию берется Developer ID из связки ключей
#   NOTARY_PROFILE   профиль notarytool (xcrun notarytool store-credentials <имя>);
#                    если задан, приложение уходит на нотаризацию и собирается zip для раздачи
sign_id="${SIGN_ID:-$(security find-identity -v -p codesigning | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | head -1)}"
if [[ -n "$sign_id" ]]; then
  codesign --force --options runtime --timestamp --entitlements "$here/app/entitlements.plist" --sign "$sign_id" "$app"
  echo "Подписано: $sign_id"
  if [[ -n "${NOTARY_PROFILE:-}" ]]; then
    zip="$dest/Agent Office.zip"
    ditto -c -k --keepParent "$app" "$work/upload.zip"
    xcrun notarytool submit "$work/upload.zip" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$app"
    ditto -c -k --keepParent "$app" "$zip"
    echo "Для раздачи: $zip"
  else
    echo "Без нотаризации: на чужом Mac Gatekeeper все равно предупредит. Задайте NOTARY_PROFILE." >&2
  fi
else
  codesign --force --sign - "$app" >/dev/null 2>&1 || echo "Не удалось подписать приложение, оно все равно запустится." >&2
  echo "Сертификата Developer ID нет: подпись локальная, приложение годится только для этого Mac." >&2
fi
echo "Готово: $app"
