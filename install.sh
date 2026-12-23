#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ID="io.github.dropframe.App"
BIN_DIR="${HOME}/.local/bin"
APPS_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN_DIR" "$APPS_DIR" "$ICON_DIR"

# Install icon
cp "${APP_DIR}/data/icons/${APP_ID}.svg" "${ICON_DIR}/${APP_ID}.svg"

# Install launcher script
cat > "${BIN_DIR}/dropframe" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${APP_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 "${APP_DIR}/main.py" "\$@"
EOF
chmod +x "${BIN_DIR}/dropframe"

# Install desktop entry
cat > "${APPS_DIR}/${APP_ID}.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Dropframe
GenericName=Media Downloader
Comment=Fast native Linux media & audio downloader powered by yt-dlp and FFmpeg
Exec=${BIN_DIR}/dropframe %U
Icon=${APP_ID}
Terminal=false
Categories=AudioVideo;Network;Utility;
Keywords=video;audio;download;youtube;mp4;mp3;playlist;yt-dlp;
StartupWMClass=${APP_ID}
StartupNotify=true
EOF

# Refresh icon and desktop caches if available
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
fi

echo "Dropframe installed successfully!"
echo "  Launcher: ${BIN_DIR}/dropframe"
echo "  Desktop:  ${APPS_DIR}/${APP_ID}.desktop"
echo "  Icon:     ${ICON_DIR}/${APP_ID}.svg"
