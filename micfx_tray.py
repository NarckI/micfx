#!/usr/bin/env python3
"""MicFX tray icon (AppIndicator). Separate process because the main window is
GTK4 and AppIndicator needs GTK3. Started at login via ~/.config/autostart."""

import os
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import engine  # noqa: E402

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AI, Gio, GLib, Gtk  # noqa: E402

APP_DIR = os.path.dirname(os.path.realpath(__file__))
ICON_ON = "audio-input-microphone-symbolic"
ICON_OFF = "microphone-sensitivity-muted-symbolic"


class Tray:
    def __init__(self, app):
        self.app = app
        self.engine = engine.Engine()
        self.monitor = engine.Monitor()
        self._updating = False

        self.ind = AI.Indicator.new("micfx", ICON_ON, AI.IndicatorCategory.HARDWARE)
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)
        self.ind.set_title("MicFX")

        m = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="MicFX")
        self.status_item.set_sensitive(False)
        m.append(self.status_item)
        m.append(Gtk.SeparatorMenuItem())

        open_item = Gtk.MenuItem(label="Open MicFX")
        open_item.connect("activate", self.open_window)
        m.append(open_item)

        self.fx_item = Gtk.CheckMenuItem(label="Effects on")
        self.fx_item.connect("toggled", self.on_fx)
        m.append(self.fx_item)

        self.mon_item = Gtk.CheckMenuItem(label="Listen to my mic")
        self.mon_item.connect("toggled", self.on_mon)
        m.append(self.mon_item)

        self.preset_item = Gtk.MenuItem(label="Presets")
        m.append(self.preset_item)
        self.preset_item.connect("activate", lambda *_: None)
        self.build_presets()

        m.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="Quit MicFX")
        quit_item.connect("activate", self.quit_all)
        m.append(quit_item)
        m.show_all()
        self.menu = m
        self.ind.set_menu(m)

        self.refresh()
        GLib.timeout_add_seconds(4, self.refresh)

    # ------------------------------------------------------------- state
    def refresh(self):
        def work():
            fx = self.engine.service_active()
            mon = self.monitor.running()
            GLib.idle_add(self._show, fx, mon)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _show(self, fx, mon):
        if engine.list_presets() != self._preset_names:
            self.build_presets()  # user saved/deleted a preset in the window
        self._updating = True
        self.fx_item.set_active(fx)
        self.mon_item.set_active(mon)
        self._updating = False
        s = engine.load_settings()
        bits = []
        if fx:
            if s["rnnoise"]["enabled"] or engine.use_df(s):
                bits.append("noise removal")
            if s["compressor"]["enabled"]:
                bits.append("compressor")
            if mon:
                bits.append("listening")
        self.status_item.set_label("MicFX: " + (", ".join(bits) if bits else "on") if fx else "MicFX: off")
        self.ind.set_icon_full(ICON_ON if fx else ICON_OFF, "MicFX on" if fx else "MicFX off")
        return False

    # ----------------------------------------------------------- actions
    def open_window(self, *_):
        subprocess.Popen([sys.executable, os.path.join(APP_DIR, "micfx.py")],
                         start_new_session=True)

    def quit_all(self, *_):
        """Stop the effects (listening stops with them: PartOf=micfx.service),
        close an open window, then remove the tray icon. Both services stay
        enabled, so everything comes back at next login or when MicFX is opened."""
        self.ind.set_status(AI.IndicatorStatus.PASSIVE)
        subprocess.run(["gdbus", "call", "--session", "--dest", "local.micfx.MicFX",
                        "--object-path", "/local/micfx/MicFX",
                        "--method", "org.gtk.Actions.Activate", "quit", "[]", "{}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        self.engine.stop()
        self.app.quit()

    def _bg(self, fn):
        def work():
            fn()
            GLib.idle_add(self.refresh)
        threading.Thread(target=work, daemon=True).start()

    def on_fx(self, item):
        if self._updating:
            return
        if item.get_active():
            self._bg(lambda: self.engine.restart(engine.load_settings()))
        else:
            self._bg(self.engine.stop)

    def on_mon(self, item):
        if self._updating:
            return
        self._bg(self.monitor.start if item.get_active() else self.monitor.stop)

    def build_presets(self):
        self._preset_names = engine.list_presets()
        sub = Gtk.Menu()
        for name in self._preset_names:
            it = Gtk.MenuItem(label=name)
            it.connect("activate", self.on_preset, name)
            sub.append(it)
        sub.show_all()
        self.preset_item.set_submenu(sub)

    def on_preset(self, _item, name):
        def work():
            s = engine.load_settings()
            s.update(engine.preset_effects(name))
            restart = self.engine.needs_restart(s)
            engine.save_settings(s)  # an open window picks this up by itself
            if restart or not self.engine.service_active():
                self.engine.restart(s)
            else:
                engine.write_config(s)
                self.engine.apply_live(s)
        self._bg(work)


def main():
    # A unique Gtk.Application: starting a second tray just exits, so callers
    # can launch it without checking whether one is already running.
    app = Gtk.Application(application_id="local.micfx.Tray",
                          flags=Gio.ApplicationFlags.FLAGS_NONE)
    state = {}

    def on_activate(a):
        if "tray" not in state:
            state["tray"] = Tray(a)
            act = Gio.SimpleAction.new("quit", None)  # same as the menu item
            act.connect("activate", state["tray"].quit_all)
            a.add_action(act)
            a.hold()
    app.connect("activate", on_activate)
    return app.run([])


if __name__ == "__main__":
    sys.exit(main())
