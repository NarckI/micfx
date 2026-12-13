#!/usr/bin/env bash
# Build and install MicFX for the current user (no sudo needed).
#   ./install.sh               build plugin, install service, launcher and chain
#   ./install.sh --deepfilter  also build the DeepFilterNet plugin from vendor/
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
APP_DIR="$PWD"
LIB_DIR="$HOME/.local/lib/micfx"
UNIT_DIR="$HOME/.config/systemd/user"
CARGO="${CARGO:-$(command -v cargo || echo "$HOME/.cargo/bin/cargo")}"

# Release tarballs ship ready-built plugins in prebuilt/; a git checkout builds them.
mkdir -p "$LIB_DIR"
if [[ -f prebuilt/libmicfx_ladspa.so ]]; then
  echo "==> Using prebuilt MicFX plugin"
  SRC=prebuilt/libmicfx_ladspa.so
else
  echo "==> Building MicFX plugin"
  (cd plugin && "$CARGO" build --release)
  SRC=plugin/target/release/libmicfx_ladspa.so
fi
install -m 755 "$SRC" "$LIB_DIR/libmicfx_ladspa.so.new"
mv -f "$LIB_DIR/libmicfx_ladspa.so.new" "$LIB_DIR/libmicfx_ladspa.so"

if [[ "${1:-}" == "--deepfilter" ]]; then
  if [[ -f prebuilt/libdeep_filter_ladspa.so ]]; then
    echo "==> Using prebuilt DeepFilterNet plugin"
    SRC=prebuilt/libdeep_filter_ladspa.so
  else
    echo "==> Building DeepFilterNet plugin (takes a while)"
    if [[ ! -d vendor/DeepFilterNet ]]; then
      git clone --depth 1 https://github.com/Rikorose/DeepFilterNet.git vendor/DeepFilterNet
    fi
    (cd vendor/DeepFilterNet && "$CARGO" build --release -p deep-filter-ladspa)
    SRC=vendor/DeepFilterNet/target/release/libdeep_filter_ladspa.so
  fi
  install -m 755 "$SRC" "$LIB_DIR/libdeep_filter_ladspa.so.new"
  mv -f "$LIB_DIR/libdeep_filter_ladspa.so.new" "$LIB_DIR/libdeep_filter_ladspa.so"
fi

echo "==> Installing service"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/micfx.service" <<EOF
[Unit]
Description=MicFX microphone effects chain
After=pipewire.service wireplumber.service
Wants=pipewire.service

[Service]
ExecStart=/usr/bin/pipewire -c %h/.config/micfx/chain.conf
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
EOF

echo "==> Installing launcher"
mkdir -p "$HOME/.local/share/applications" "$HOME/.local/bin"
ln -sf "$APP_DIR/micfx.py" "$HOME/.local/bin/micfx"
cat > "$HOME/.local/share/applications/micfx.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=MicFX
Comment=Microphone noise removal and compressor
Exec=python3 $APP_DIR/micfx.py
Icon=audio-input-microphone
Categories=AudioVideo;Audio;
Keywords=microphone;noise;compressor;easyeffects;
EOF

mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/micfx-tray.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=MicFX tray
Comment=MicFX tray icon
Exec=python3 $APP_DIR/micfx_tray.py
Icon=audio-input-microphone
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF

systemctl --user daemon-reload
systemctl --user enable micfx.service >/dev/null
python3 "$APP_DIR/micfx.py" --apply
setsid python3 "$APP_DIR/micfx_tray.py" >/dev/null 2>&1 < /dev/null &
echo "==> Done. Open \"MicFX\" from the app menu."
