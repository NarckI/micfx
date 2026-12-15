#!/usr/bin/env python3
"""MicFX - a small EasyEffects-style microphone effects window.

Run without arguments for the window, or with --apply to (re)start the chain
from saved settings without a window (used by install.sh).
"""

import os
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import engine  # noqa: E402


def resolve_device(s):
    """Pick a real mic if none is chosen (never our own virtual source)."""
    devs = engine.input_devices()
    names = [d["name"] for d in devs]
    if s["device"] in names:
        return False
    cur = engine.default_source_name()
    s["device"] = cur if cur in names else (names[0] if names else "")
    return True


def headless_apply():
    s = engine.load_settings()
    resolve_device(s)
    engine.save_settings(s)
    engine.Engine().restart(s)
    if not engine.Engine().service_active():
        sys.exit("MicFX failed to start. See micfx log.")
    print(f"MicFX chain running on {s['device'] or 'default mic'}")


if sys.argv[1:] in (["help"], ["--help"], ["-h"]):
    print("Usage: micfx [start|stop|restart|status|log [N]|--apply] (no arguments opens the window)")
    sys.exit()

if sys.argv[1:] == ["stop"]:
    # Use the tray's normal quit action, preserving login preferences.
    for app in ("Tray", "MicFX"):
        result = subprocess.run([
            "gdbus", "call", "--session", "--dest", f"local.micfx.{app}",
            "--object-path", f"/local/micfx/{app}", "--method",
            "org.gtk.Actions.Activate", "quit", "[]", "{}",
        ], capture_output=True, timeout=6)
        if result.returncode == 0:
            break
    if engine.Engine().service_active():
        sys.exit(subprocess.call(["systemctl", "--user", "stop", engine.SERVICE]))
    print("Not running." if result.returncode else "Stopped.")
    sys.exit()

if sys.argv[1:] == ["status"]:
    print("Running." if engine.Engine().service_active() else "Not running.")
    sys.exit()

if sys.argv[1:2] == ["log"]:
    sys.exit(subprocess.call(["journalctl", "--user", "-u", engine.SERVICE,
                              "--no-pager", "-n", sys.argv[2] if len(sys.argv) > 2 else "30"]))

if sys.argv[1:] == ["start"] and engine.Engine().service_active():
    print("Already running.")
    sys.exit()

if "--apply" in sys.argv or sys.argv[1:] in (["start"], ["restart"]):
    headless_apply()
    sys.exit(0)

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

CSS = b"""
levelbar.micfx trough { min-height: 10px; }
levelbar.micfx block.ok { background-color: @success_color; }
levelbar.micfx block.hot { background-color: @error_color; }
levelbar.micfx block.empty { background-color: alpha(currentColor, 0.1); }
.meter-label { font-feature-settings: "tnum"; min-width: 5em; }
"""

METER_FLOOR = -60.0


def db_fmt(v):
    return f"{v:+.0f} dB" if v else "0 dB"


class MicFXWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="MicFX")
        self.set_default_size(560, 780)
        self.s = engine.load_settings()
        self.engine = engine.Engine()
        self.devices = []
        self._live_pending = False
        self._save_pending = False
        self._busy = False
        self._silent_for = 0.0

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.spinner = Gtk.Spinner()
        header.pack_start(self.spinner)
        view.add_top_bar(header)

        self.banner_mute = Adw.Banner(
            title="Your mic is sending pure silence. Check the mute button on the mic itself.")
        self.banner_ee = Adw.Banner(
            title="EasyEffects is running. Turn off its input effects or quit it, "
                  "so it doesn't take over your mic.")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.banner_mute)
        box.append(self.banner_ee)
        self.page_holder = Adw.Bin(vexpand=True)
        box.append(self.page_holder)
        view.set_content(box)
        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self.meter_in = engine.Meter(self.s["device"] or "", lambda v: GLib.idle_add(self._meter, "in", v))
        self.monitor = engine.Monitor()
        self._monitor_on = self.monitor.running()
        self.meter_out = engine.Meter(engine.SOURCE_NAME, lambda v: GLib.idle_add(self._meter, "out", v))
        self.connect("close-request", self._on_close)

        # Pick up changes made elsewhere (the tray's preset menu).
        self._file_mon = Gio.File.new_for_path(engine.SETTINGS_FILE).monitor_file(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
        self._file_mon.connect("changed", self._on_settings_file)
        self._reload_pending = False

        self.build_page()
        self.set_busy(True, "Starting…")
        threading.Thread(target=self._startup, daemon=True).start()

    # ------------------------------------------------------------ lifecycle
    def _startup(self):
        self.devices = engine.input_devices()
        changed = resolve_device(self.s)
        if changed:
            engine.save_settings(self.s)
        self.engine.sync(self.s)
        ee = any(n["name"] == "easyeffects_source" for n in engine.pw_nodes())
        GLib.idle_add(self._started, ee)

    def _started(self, ee_running):
        self.set_busy(False)
        # Bring the tray icon back if it was quit.
        tray = os.path.join(os.path.dirname(os.path.realpath(__file__)), "micfx_tray.py")
        if os.path.exists(tray):  # the tray exits at once if one is already running
            subprocess.Popen([sys.executable, tray], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.banner_ee.set_revealed(ee_running)
        self.build_page()
        self.meter_in.target = self.s["device"]
        self.meter_in.start()
        self.meter_out.start()
        GLib.timeout_add_seconds(5, self._poll_status)
        return False

    def _on_settings_file(self, *_):
        if not self._reload_pending:
            self._reload_pending = True
            GLib.timeout_add(300, self._reload_settings)

    def _reload_settings(self):
        self._reload_pending = False
        if self._save_pending or self._busy:
            return False  # our own unsaved edits win
        new = engine.load_settings()
        if new != self.s:
            self.s = new
            self.build_page()
        return False

    def _on_close(self, *_):
        self.meter_in.stop()
        self.meter_out.stop()
        if self._save_pending:
            self._do_save()
        return False

    def _poll_status(self):
        def work():
            active = self.engine.service_active()
            GLib.idle_add(self._set_status, active)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _set_status(self, active):
        if hasattr(self, "status_row"):
            self.status_row.set_subtitle("Running: apps can use “MicFX Microphone”" if active
                                         else "Stopped")
            self.status_btn.set_label("Stop" if active else "Start")
        return False

    def set_busy(self, busy, msg=None):
        self._busy = busy
        self.spinner.set_spinning(busy)
        if getattr(self, "_busy_toast", None):
            self._busy_toast.dismiss()
            self._busy_toast = None
        if busy and msg:
            self._busy_toast = Adw.Toast(title=msg, timeout=0)
            self.toasts.add_toast(self._busy_toast)

    # ------------------------------------------------------------- changes
    def changed(self):
        """A live-adjustable value changed: push it to the chain and save soon."""
        if self.engine.needs_restart(self.s):
            self.restart_chain()
            return
        if not self._live_pending:
            self._live_pending = True
            GLib.timeout_add(80, self._do_live)
        if not self._save_pending:
            self._save_pending = True
            GLib.timeout_add(700, self._do_save)

    def _do_live(self):
        self._live_pending = False
        snap = engine.merge(self.s, {})
        threading.Thread(target=self.engine.apply_live, args=(snap,), daemon=True).start()
        return False

    def _do_save(self):
        self._save_pending = False
        engine.save_settings(self.s)
        if not self.engine.needs_restart(self.s):
            engine.write_config(self.s)  # so the next login starts with these values
        return False

    def restart_chain(self):
        if self._busy:
            return
        engine.save_settings(self.s)
        self.set_busy(True, "Restarting audio chain…")
        snap = engine.merge(self.s, {})

        def work():
            self.engine.restart(snap)
            GLib.idle_add(self._restarted)
        threading.Thread(target=work, daemon=True).start()

    def _restarted(self):
        self.set_busy(False)
        self.meter_in.retarget(self.s["device"])
        self.meter_out.retarget(engine.SOURCE_NAME)
        self._poll_status()
        return False

    def _monitor_failed(self, row):
        self._monitor_on = False
        row.set_active(False)
        self.toasts.add_toast(Adw.Toast(title="Couldn't start listening (pw-loopback)", timeout=3))
        return False

    # -------------------------------------------------------------- meters
    def _meter(self, which, db):
        bar, label = (self.bar_in, self.lbl_in) if which == "in" else (self.bar_out, self.lbl_out)
        if db is None:
            bar.set_value(0)
            label.set_label("—")
            return False
        frac = max(0.0, min(1.0, (db - METER_FLOOR) / -METER_FLOOR))
        # fast attack, slow release so speech is readable
        cur = bar.get_value()
        bar.set_value(frac if frac > cur else cur * 0.85 + frac * 0.15)
        label.set_label(f"{db:5.0f} dB" if db > -100 else "silent")
        if which == "in":
            self._silent_for = self._silent_for + 0.05 if db <= -119 else 0.0
            self.banner_mute.set_revealed(self._silent_for > 2.0)
        return False

    def make_meter(self, title):
        row = Adw.ActionRow(title=title)
        bar = Gtk.LevelBar(min_value=0, max_value=1, hexpand=True, valign=Gtk.Align.CENTER)
        for name in ("low", "high", "full"):
            bar.remove_offset_value(name)
        bar.add_offset_value("ok", 0.95)
        bar.add_offset_value("hot", 1.0)
        bar.add_css_class("micfx")
        bar.set_size_request(240, -1)
        lbl = Gtk.Label(label="—", xalign=1, width_chars=7)
        lbl.add_css_class("meter-label")
        lbl.add_css_class("dim-label")
        row.add_suffix(bar)
        row.add_suffix(lbl)
        return row, bar, lbl

    # ---------------------------------------------------------- widgets
    def scale_row(self, title, subtitle, sect, key, lo, hi, step, fmt, digits=0):
        row = Adw.ActionRow(title=title, subtitle=subtitle or "")
        adj = Gtk.Adjustment(value=self.s[sect][key], lower=lo, upper=hi,
                             step_increment=step, page_increment=step * 5)
        scale = Gtk.Scale(adjustment=adj, digits=digits, draw_value=False,
                          hexpand=True, valign=Gtk.Align.CENTER)
        scale.set_size_request(200, -1)
        lbl = Gtk.Label(label=fmt(self.s[sect][key]), xalign=1, width_chars=8)
        lbl.add_css_class("dim-label")

        def on_change(a):
            v = round(a.get_value() / step) * step
            v = int(round(v)) if digits == 0 else round(v, digits)
            if v == self.s[sect][key]:
                return
            self.s[sect][key] = v
            lbl.set_label(fmt(v))
            self.changed()
        adj.connect("value-changed", on_change)
        row.add_suffix(scale)
        row.add_suffix(lbl)
        return row

    def switch_row(self, title, subtitle, sect, key):
        row = Adw.SwitchRow(title=title, subtitle=subtitle or "", active=bool(self.s[sect][key]))

        def on(r, _p):
            self.s[sect][key] = r.get_active()
            self.changed()
        row.connect("notify::active", on)
        return row

    def effect(self, title, subtitle, sect):
        row = Adw.ExpanderRow(title=title, subtitle=subtitle, show_enable_switch=True,
                              enable_expansion=bool(self.s[sect]["enabled"]))

        def on(r, _p):
            if bool(r.get_enable_expansion()) != bool(self.s[sect]["enabled"]):
                self.s[sect]["enabled"] = bool(r.get_enable_expansion())
                self.changed()
        row.connect("notify::enable-expansion", on)
        return row

    # ------------------------------------------------------------- page
    def build_page(self):
        s = self.s
        page = Adw.PreferencesPage()

        # --- mic
        g = Adw.PreferencesGroup(title="Microphone")
        names = [d["name"] for d in self.devices]
        labels = [d["desc"] for d in self.devices] or ["(looking for microphones…)"]
        dev_row = Adw.ComboRow(title="Input device", model=Gtk.StringList.new(labels))
        if s["device"] in names:
            dev_row.set_selected(names.index(s["device"]))

        def on_dev(r, _p):
            i = r.get_selected()
            if 0 <= i < len(names) and names[i] != s["device"]:
                s["device"] = names[i]
                self.restart_chain()
        dev_row.connect("notify::selected", on_dev)
        g.add(dev_row)

        def_row = Adw.SwitchRow(title="Use as default microphone",
                                subtitle="Apps record from “MicFX Microphone” automatically",
                                active=s["set_default"])

        def on_def(r, _p):
            s["set_default"] = r.get_active()
            target = engine.SOURCE_NAME if s["set_default"] else s["device"]
            threading.Thread(target=engine.set_default_source, args=(target,), daemon=True).start()
            self.changed()
        def_row.connect("notify::active", on_def)
        g.add(def_row)

        row, self.bar_in, self.lbl_in = self.make_meter("Mic level (raw)")
        g.add(row)
        row, self.bar_out, self.lbl_out = self.make_meter("After effects")
        g.add(row)

        mon_row = Adw.SwitchRow(
            title="Listen to my mic",
            subtitle="Hear yourself with the effects applied. Stays on until you turn it off. "
                     "Use headphones, or speakers will squeal",
            active=self._monitor_on)

        def on_mon(r, _p):
            on = r.get_active()
            if on == self._monitor_on:
                return
            self._monitor_on = on

            def work():
                ok = self.monitor.start() if on else (self.monitor.stop() or True)
                if not ok:
                    GLib.idle_add(self._monitor_failed, r)
            threading.Thread(target=work, daemon=True).start()
        mon_row.connect("notify::active", on_mon)
        g.add(mon_row)

        self.status_row = Adw.ActionRow(title="Effects chain", subtitle="…")
        self.status_btn = Gtk.Button(label="…", valign=Gtk.Align.CENTER)

        def on_status(_b):
            if self.status_btn.get_label() == "Stop":
                threading.Thread(target=lambda: (self.engine.stop(), GLib.idle_add(self._poll_status)),
                                 daemon=True).start()
            else:
                self.restart_chain()
        self.status_btn.connect("clicked", on_status)
        self.status_row.add_suffix(self.status_btn)
        g.add(self.status_row)
        page.add(g)

        # --- presets
        g = Adw.PreferencesGroup(title="Preset")
        presets = engine.list_presets()
        prow = Adw.ComboRow(title="Load preset", model=Gtk.StringList.new(["Choose…"] + presets))

        def on_preset(r, _p):
            i = r.get_selected()
            if i <= 0:
                return
            name = presets[i - 1]
            self.s.update(engine.preset_effects(name))
            GLib.idle_add(self._after_preset, name)
        prow.connect("notify::selected", on_preset)
        save_btn = Gtk.Button(icon_name="document-save-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text="Save current settings as a preset")
        save_btn.add_css_class("flat")
        save_btn.connect("clicked", self._save_preset_dialog)
        del_btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text="Delete a saved preset")
        del_btn.add_css_class("flat")
        del_btn.connect("clicked", self._delete_preset_dialog)
        prow.add_suffix(save_btn)
        prow.add_suffix(del_btn)
        g.add(prow)
        page.add(g)

        # --- effects
        g = Adw.PreferencesGroup(title="Effects",
                                 description="Top to bottom is the order your voice goes through them.")

        e = self.effect("Low cut", "Removes rumble, desk bumps and fan hum", "lowcut")
        e.add_row(self.scale_row("Cutoff", "Higher removes more low end", "lowcut", "freq",
                                 40, 200, 5, lambda v: f"{v:.0f} Hz"))
        g.add(e)

        e = self.effect("Noise reduction", "RNNoise: steady background noise, keyboard, fans",
                        "rnnoise")
        e.add_row(self.scale_row("Strength", "Lower it if your voice sounds robotic",
                                 "rnnoise", "strength", 0, 100, 5, lambda v: f"{v:.0f}%"))
        g.add(e)

        if engine.df_available():
            e = self.effect("Deep noise remover", "DeepFilterNet: strongest cleanup, uses more CPU",
                            "deepfilter")
            e.add_row(self.scale_row("Max reduction", "How much noise it may remove",
                                     "deepfilter", "atten", 6, 100, 1, lambda v: f"{v:.0f} dB"))
        else:
            e = Adw.ExpanderRow(title="Deep noise remover",
                                subtitle="Not installed. Run ./install.sh --deepfilter in the MicFX folder")
            e.set_sensitive(False)
        g.add(e)

        e = self.effect("Speech processor", "Speex: extra denoise and optional auto volume", "speex")
        e.add_row(self.scale_row("Noise suppression", "How far noise is pushed down",
                                 "speex", "denoise", -70, -5, 1, lambda v: f"{v:.0f} dB"))
        e.add_row(self.switch_row("Dereverb", "Reduce room echo", "speex", "dereverb"))
        e.add_row(self.switch_row("Auto volume (AGC)",
                                  "Can pump volume up and down. Leave off unless you need it",
                                  "speex", "agc"))
        e.add_row(self.scale_row("AGC target", None, "speex", "agc_target",
                                 -30, -6, 1, lambda v: f"{v:.0f} dB"))
        e.add_row(self.scale_row("AGC max boost", "Kept low so it can't blow up background noise",
                                 "speex", "agc_max_gain", 0, 30, 1, lambda v: f"{v:.0f} dB"))
        g.add(e)

        e = self.effect("Compressor", "Evens out loud and quiet parts of your voice", "compressor")
        e.add_row(self.scale_row("Threshold", "Compression starts above this level",
                                 "compressor", "threshold", -50, 0, 1, lambda v: f"{v:.0f} dB"))
        e.add_row(self.scale_row("Ratio", None, "compressor", "ratio",
                                 1, 10, 0.5, lambda v: f"{v:.1f}:1", digits=1))
        e.add_row(self.scale_row("Attack", None, "compressor", "attack",
                                 1, 100, 1, lambda v: f"{v:.0f} ms"))
        e.add_row(self.scale_row("Release", None, "compressor", "release",
                                 20, 1000, 10, lambda v: f"{v:.0f} ms"))
        e.add_row(self.scale_row("Makeup gain", "Boost after compressing",
                                 "compressor", "makeup", 0, 24, 1, db_fmt))
        g.add(e)

        e = self.effect("Limiter", "Stops loud peaks from clipping", "limiter")
        e.add_row(self.scale_row("Ceiling", None, "limiter", "ceiling",
                                 -12, 0, 0.5, lambda v: f"{v:.1f} dB", digits=1))
        g.add(e)
        page.add(g)

        self.page_holder.set_child(page)
        self._poll_status()

    # ------------------------------------------------------------ presets
    def _after_preset(self, name):
        self.build_page()
        self.changed()
        self.toasts.add_toast(Adw.Toast(title=f"Loaded “{name}”", timeout=2))
        return False

    def _save_preset_dialog(self, _b):
        d = Adw.AlertDialog(heading="Save preset", body="Name for the current settings:")
        entry = Gtk.Entry(activates_default=True)
        d.set_extra_child(entry)
        d.add_response("cancel", "Cancel")
        d.add_response("save", "Save")
        d.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("save")

        def on_resp(_d, resp):
            name = entry.get_text().strip().replace("/", "-")
            if resp == "save" and name:
                if name in engine.BUILTIN_PRESETS:
                    name += " (mine)"
                engine.save_preset(name, self.s)
                self.build_page()
                self.toasts.add_toast(Adw.Toast(title=f"Saved “{name}”", timeout=2))
        d.connect("response", on_resp)
        d.present(self)

    def _delete_preset_dialog(self, _b):
        mine = [p for p in engine.list_presets() if p not in engine.BUILTIN_PRESETS]
        if not mine:
            self.toasts.add_toast(Adw.Toast(title="No saved presets to delete", timeout=2))
            return
        d = Adw.AlertDialog(heading="Delete preset", body="Built-in presets can't be deleted.")
        dd = Gtk.DropDown(model=Gtk.StringList.new(mine))
        d.set_extra_child(dd)
        d.add_response("cancel", "Cancel")
        d.add_response("delete", "Delete")
        d.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)

        def on_resp(_d, resp):
            if resp == "delete":
                engine.delete_preset(mine[dd.get_selected()])
                self.build_page()
        d.connect("response", on_resp)
        d.present(self)


class MicFXApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id="local.micfx.MicFX")

    def do_startup(self):
        Adw.Application.do_startup(self)
        # "quit" is called over D-Bus by the tray's "Quit MicFX".
        act = Gio.SimpleAction.new("quit", None)
        act.connect("activate", self._quit)
        self.add_action(act)

    def _quit(self, *_):
        win = self.get_active_window()
        if win:
            win.close()  # runs _on_close, which saves pending changes
        self.quit()

    def do_activate(self):
        win = self.get_active_window()
        if not win:
            css = Gtk.CssProvider()
            css.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            win = MicFXWindow(self)
        win.present()


if __name__ == "__main__":
    sys.exit(MicFXApp().run([a for a in sys.argv if a != "--apply"]))
