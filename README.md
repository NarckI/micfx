# MicFX

[![Support on Ko-fi](https://img.shields.io/badge/Ko--fi-support-FF5E5B?logo=kofi&logoColor=white)](https://ko-fi.com/narck) [![GCash / Maya](https://img.shields.io/badge/GCash%20%2F%20Maya-QR-007DFE)](.github/gcash-qr.png)

**Pinoy?** Tip via GCash or Maya: scan the [QR code](.github/gcash-qr.png) with your GCash, Maya or bank app.

A small EasyEffects-style microphone processor for Linux (PipeWire), with nothing but the mic effects you actually need. It creates a virtual microphone called **"MicFX Microphone"** that apps like Discord, Meet or OBS can record from.

The processing chain:

**Low cut → Noise reduction (RNNoise) → Deep noise remover (DeepFilterNet, optional) → Speech processor (Speex) → Compressor → Limiter**

MicFX never gates the signal with voice detection (VAD). Mixing VAD with auto-gain and a noise gate is a common cause of words getting cut off, so it's left out on purpose.

## Screenshots

![MicFX main window: input device, level meters, presets and effects chain](screenshots/main-window.png)

## Features
- GTK4 / libadwaita window: pick the input device, turn effects on and off, adjust each one live
- Input and output level meters, plus a warning when the mic is sending pure silence (hardware mute)
- Built-in presets (**Clean voice**, **Noisy room**, **Very noisy (deep)**, **Raw**) and your own saved presets
- **Listen to my mic** to hear the processed signal
- Optional "use as default microphone" switch
- Tray icon to switch presets or quit
- Runs as a systemd user service, so it keeps working with the window closed. It does not start at login: open MicFX to start it
- Changes apply live with no audio drop; the chain restarts only when the device or plugin set changes

## Requirements
- PipeWire (with `pw-cli`, `pw-record`, `pw-loopback`)
- Python 3, GTK4, libadwaita and PyGObject
- Rust (`cargo`) to build the plugin
- `libspeexdsp` (the runtime library is enough; no `-dev` package needed)
- `lsp-plugins-lv2` for the compressor and limiter
- For the tray: GTK3 with AyatanaAppIndicator3 (on GNOME, the AppIndicator extension)

On Debian / Ubuntu, roughly:
```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libspeexdsp1 lsp-plugins-lv2 \
                 gir1.2-ayatanaappindicator3-0.1 cargo
```

## Install
**From a release (no Rust needed):** download `micfx-<version>-linux-x86_64.tar.gz` from the
[Releases](https://github.com/NarckI/micfx/releases) page, then:
```bash
tar xzf micfx-*-linux-x86_64.tar.gz
cd micfx-*-linux-x86_64
./install.sh                # or ./install.sh --deepfilter (prebuilt, no slow build)
```
Keep the extracted folder where it is: the `micfx` command and the app-menu entry point into it.

**From source:**
```bash
git clone https://github.com/NarckI/micfx.git
cd micfx
./install.sh                # build the plugin, install the service, launcher and chain
./install.sh --deepfilter   # also build the DeepFilterNet plugin (slow to build, heavy on CPU)
```
Everything installs for the current user, without sudo:
- plugin in `~/.local/lib/micfx/`
- `micfx.service` (and `micfx-monitor.service`) in `~/.config/systemd/user/`
- `micfx` command in `~/.local/bin/` and a "MicFX" app-menu entry

Run `./install.sh` again after pulling updates.

## Usage
- Open **MicFX** from the app menu, or run `micfx` / `python3 micfx.py`.
- In your call or recording app, choose **MicFX Microphone** as the input.
- `python3 micfx.py --apply` rewrites the chain from the saved settings and restarts it without opening the window.
- Logs: `journalctl --user -u micfx.service`

Settings are saved in `~/.config/micfx/settings.json`, and your presets in `~/.config/micfx/presets/`.

## How it works
- The audio runs in a PipeWire `filter-chain` (`pipewire -c ~/.config/micfx/chain.conf`), started by the `micfx.service` user unit.
- `plugin/` is a Rust LADSPA plugin with two effects: `micfx_rnnoise` (via [nnnoiseless](https://github.com/jneem/nnnoiseless)) and `micfx_speex` (noise suppression from the system libspeexdsp). A disabled effect passes audio through with the same delay, so toggling it doesn't click or jump.
- The compressor and limiter are [LSP](https://lsp-plug.in/) LV2 plugins; the low cut is PipeWire's built-in biquad high-pass.
- DeepFilterNet comes from [Rikorose/DeepFilterNet](https://github.com/Rikorose/DeepFilterNet)'s LADSPA plugin. It sounds great but uses a lot of CPU, so it's off unless you pick the "Very noisy (deep)" preset.
- `engine.py` holds the logic (settings, presets, config generation, live updates through `pw-cli set-param`, meters) and doesn't use GTK. `micfx.py` is the window and `micfx_tray.py` the tray icon.

The chain is mono and assumes 48 kHz (RNNoise passes audio through at other sample rates).

## Tests
```bash
python3 tests/test_plugin.py   # loads the built plugin with ctypes and runs it offline
```

## Uninstall
```bash
systemctl --user disable --now micfx.service micfx-monitor.service
rm -rf ~/.local/lib/micfx ~/.config/micfx ~/.local/bin/micfx \
       ~/.config/systemd/user/micfx*.service ~/.local/share/applications/micfx*.desktop \
       ~/.config/autostart/micfx-tray.desktop
```

## License
[MIT](LICENSE)
