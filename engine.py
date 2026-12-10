"""MicFX engine: settings, PipeWire filter-chain generation, service control,
live parameter updates and level metering. No GTK in here.

Audio path (one mono chain, runs in its own `pipewire -c chain.conf` process
managed by the `micfx.service` systemd user unit):

    mic -> low cut -> noise reduction (RNNoise) -> [deep noise remover]
        -> speech processor (Speex) -> compressor -> limiter -> "MicFX Microphone"

Every effect except the deep noise remover is always in the graph; disabling one
just bypasses it, so toggles and slider moves are applied live (pw-cli
set-param) without restarting audio. Only changing the input device or adding or
removing the deep noise remover restarts the chain.
"""

import copy
import json
import math
import os
import shutil
import struct
import subprocess
import threading

HOME = os.path.expanduser("~")
CONF_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.join(HOME, ".config")), "micfx")
SETTINGS_FILE = os.path.join(CONF_DIR, "settings.json")
CHAIN_FILE = os.path.join(CONF_DIR, "chain.conf")
PRESET_DIR = os.path.join(CONF_DIR, "presets")
LIB_DIR = os.path.join(HOME, ".local", "lib", "micfx")
PLUGIN = os.path.join(LIB_DIR, "libmicfx_ladspa.so")
DF_PLUGIN = os.path.join(LIB_DIR, "libdeep_filter_ladspa.so")
SERVICE = "micfx.service"

LSP = "http://lsp-plug.in/plugins/lv2/"
CAPTURE_NAME = "micfx_capture"
SOURCE_NAME = "micfx_source"
SOURCE_DESC = "MicFX Microphone"

DEFAULTS = {
    "device": "",               # node.name of the real mic; "" = system default
    "set_default": True,        # make "MicFX Microphone" the default input
    "lowcut": {"enabled": True, "freq": 80},
    "rnnoise": {"enabled": True, "strength": 100},
    "deepfilter": {"enabled": False, "atten": 30},
    "speex": {"enabled": False, "denoise": -25, "dereverb": False,
              "agc": False, "agc_target": -18, "agc_max_gain": 12},
    "compressor": {"enabled": True, "threshold": -20, "ratio": 3.0,
                   "attack": 10, "release": 150, "makeup": 4},
    "limiter": {"enabled": True, "ceiling": -1.0},
}

# Built-in presets only list what they change; the rest comes from DEFAULTS.
BUILTIN_PRESETS = {
    "Clean voice": {},
    "Noisy room": {
        "rnnoise": {"enabled": True, "strength": 100},
        "speex": {"enabled": True, "denoise": -20},
    },
    "Very noisy (deep)": {
        "rnnoise": {"enabled": False},
        "deepfilter": {"enabled": True, "atten": 40},
        "speex": {"enabled": False},
    },
    "Raw (everything off)": {
        "lowcut": {"enabled": False}, "rnnoise": {"enabled": False},
        "deepfilter": {"enabled": False}, "speex": {"enabled": False},
        "compressor": {"enabled": False}, "limiter": {"enabled": False},
    },
}
EFFECT_KEYS = ["lowcut", "rnnoise", "deepfilter", "speex", "compressor", "limiter"]


# ------------------------------------------------------------------ settings

def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return merge(DEFAULTS, json.load(f))
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULTS)


def save_settings(s):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, SETTINGS_FILE)


def list_presets():
    names = list(BUILTIN_PRESETS)
    if os.path.isdir(PRESET_DIR):
        names += sorted(f[:-5] for f in os.listdir(PRESET_DIR) if f.endswith(".json"))
    return names


def preset_effects(name):
    """Return the effect part of a preset, merged over the defaults."""
    if name in BUILTIN_PRESETS:
        data = BUILTIN_PRESETS[name]
    else:
        with open(os.path.join(PRESET_DIR, name + ".json")) as f:
            data = json.load(f)
    full = merge(DEFAULTS, data)
    return {k: full[k] for k in EFFECT_KEYS}


def save_preset(name, s):
    os.makedirs(PRESET_DIR, exist_ok=True)
    with open(os.path.join(PRESET_DIR, name + ".json"), "w") as f:
        json.dump({k: s[k] for k in EFFECT_KEYS}, f, indent=2)


def delete_preset(name):
    if name not in BUILTIN_PRESETS:
        try:
            os.remove(os.path.join(PRESET_DIR, name + ".json"))
        except OSError:
            pass


def df_available():
    return os.path.exists(DF_PLUGIN)


# --------------------------------------------------------------- the graph

def db2lin(db):
    return 10.0 ** (db / 20.0)


def use_df(s):
    return bool(s["deepfilter"]["enabled"]) and df_available()


def controls(s):
    """Map settings to {"node:port": value} for every live-adjustable control."""
    lc, rn, sp = s["lowcut"], s["rnnoise"], s["speex"]
    co, li = s["compressor"], s["limiter"]
    c = {
        "lowcut:Freq": float(lc["freq"]) if lc["enabled"] else 5.0,
        "lowcut:Q": 0.707,
        "rnnoise:Enabled": 1.0 if rn["enabled"] else 0.0,
        "rnnoise:Strength": rn["strength"] / 100.0,
        "speex:Enabled": 1.0 if sp["enabled"] else 0.0,
        "speex:Noise suppression (dB)": float(sp["denoise"]),
        "speex:Dereverb": 1.0 if sp["dereverb"] else 0.0,
        "speex:AGC": 1.0 if sp["agc"] else 0.0,
        "speex:AGC target (dB)": float(sp["agc_target"]),
        "speex:AGC max gain (dB)": float(sp["agc_max_gain"]),
        "comp:enabled": 1.0 if co["enabled"] else 0.0,
        "comp:al": db2lin(co["threshold"]),
        "comp:cr": float(co["ratio"]),
        "comp:at": float(co["attack"]),
        "comp:rt": float(co["release"]),
        "comp:mk": db2lin(co["makeup"]),
        "limiter:enabled": 1.0 if li["enabled"] else 0.0,
        "limiter:th": db2lin(li["ceiling"]),
        "limiter:boost": 0.0,
    }
    if use_df(s):
        c["df:Attenuation Limit (dB)"] = float(s["deepfilter"]["atten"])
    return c


def structure(s):
    """The parts of the settings that need a chain restart when changed."""
    return {"device": s["device"], "df": use_df(s), "plugin": PLUGIN}


def _q(x):
    return json.dumps(x)  # SPA-JSON accepts JSON strings


def build_config(s):
    ctl = controls(s)

    def node_controls(node):
        items = [(k.split(":", 1)[1], v) for k, v in ctl.items() if k.split(":", 1)[0] == node]
        return " ".join(f"{_q(p)} = {v:g}" for p, v in items)

    nodes = [
        ("lowcut", f'type = builtin name = lowcut label = bq_highpass', "In", "Out"),
        ("rnnoise", f'type = ladspa name = rnnoise plugin = {_q(PLUGIN)} label = micfx_rnnoise', "Input", "Output"),
    ]
    if use_df(s):
        nodes.append(("df", f'type = ladspa name = df plugin = {_q(DF_PLUGIN)} label = deep_filter_mono',
                      "Audio In", "Audio Out"))
    nodes += [
        ("speex", f'type = ladspa name = speex plugin = {_q(PLUGIN)} label = micfx_speex', "Input", "Output"),
        ("comp", f'type = lv2 name = comp plugin = {_q(LSP + "compressor_mono")}', "in", "out"),
        ("limiter", f'type = lv2 name = limiter plugin = {_q(LSP + "limiter_mono")}', "in", "out"),
    ]
    node_txt = "\n".join(
        f"                    {{ {head} control = {{ {node_controls(name)} }} }}" for name, head, _, _ in nodes)
    links = "\n".join(
        f"                    {{ output = {_q(a[0] + ':' + a[3])} input = {_q(b[0] + ':' + b[2])} }}"
        for a, b in zip(nodes, nodes[1:]))
    first, last = nodes[0], nodes[-1]
    target = f"target.object = {_q(s['device'])}" if s["device"] else ""

    return f"""# micfx-struct: {json.dumps(structure(s), sort_keys=True)}
# Generated by MicFX. Edit settings in the MicFX app, not here.
context.properties = {{
    log.level = 0
}}
context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}}
context.modules = [
    {{ name = libpipewire-module-rt args = {{ }} flags = [ ifexists nofail ] }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = {_q(SOURCE_DESC)}
            media.name       = {_q(SOURCE_DESC)}
            filter.graph = {{
                nodes = [
{node_txt}
                ]
                links = [
{links}
                ]
                inputs  = [ {_q(first[0] + ':' + first[2])} ]
                outputs = [ {_q(last[0] + ':' + last[3])} ]
            }}
            capture.props = {{
                node.name      = {_q(CAPTURE_NAME)}
                node.description = "MicFX input"
                audio.position = [ MONO ]
                node.passive   = true
                {target}
            }}
            playback.props = {{
                node.name      = {_q(SOURCE_NAME)}
                node.description = {_q(SOURCE_DESC)}
                media.class    = Audio/Source
                audio.position = [ MONO ]
            }}
        }}
    }}
]
"""


def chain_struct_on_disk():
    try:
        with open(CHAIN_FILE) as f:
            first = f.readline()
        if first.startswith("# micfx-struct: "):
            return json.loads(first[len("# micfx-struct: "):])
    except (OSError, ValueError):
        pass
    return None


def write_config(s):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = CHAIN_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(build_config(s))
    os.replace(tmp, CHAIN_FILE)


# ----------------------------------------------------------- PipeWire bits

def _run(*cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def pw_nodes():
    r = _run("pw-dump", timeout=8)
    if not r or r.returncode != 0:
        return []
    try:
        objs = json.loads(r.stdout)
    except ValueError:
        return []
    out = []
    for o in objs:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        out.append({"id": o["id"], "name": p.get("node.name", ""),
                    "desc": p.get("node.description") or p.get("node.nick") or p.get("node.name", ""),
                    "class": p.get("media.class", "")})
    return out


def node_id(name):
    for n in pw_nodes():
        if n["name"] == name:
            return n["id"]
    return None


def input_devices():
    """Real microphones (not our own source, not EasyEffects' virtual one)."""
    return [n for n in pw_nodes()
            if n["class"] == "Audio/Source"
            and not n["name"].startswith(("micfx_", "easyeffects_"))]


def default_source_name():
    r = _run("pw-metadata", "0", "default.audio.source")
    if r and r.stdout:
        for line in r.stdout.splitlines():
            if "default.audio.source" in line and "value:'" in line:
                try:
                    return json.loads(line.split("value:'", 1)[1].rsplit("'", 1)[0]).get("name")
                except ValueError:
                    pass
    return None


def set_default_source(name):
    nid = node_id(name)
    if nid is not None:
        _run("wpctl", "set-default", str(nid))
        return True
    return False


class Engine:
    """Keeps the running chain in step with the settings."""

    def __init__(self):
        self._capture_id = None
        self._lock = threading.Lock()

    # --- service
    def service_active(self):
        r = _run("systemctl", "--user", "is-active", SERVICE)
        return bool(r) and r.stdout.strip() == "active"

    def restart(self, s):
        write_config(s)
        self._capture_id = None
        _run("systemctl", "--user", "restart", SERVICE, timeout=15)
        self._after_start(s)

    def stop(self):
        self._capture_id = None
        _run("systemctl", "--user", "stop", SERVICE, timeout=15)

    def _after_start(self, s):
        import time
        for _ in range(30):  # wait up to ~3 s for the source to show up
            if node_id(SOURCE_NAME) is not None:
                break
            time.sleep(0.1)
        if s["set_default"]:
            set_default_source(SOURCE_NAME)

    def sync(self, s):
        """Called at app start: restart only if the graph shape changed."""
        same = chain_struct_on_disk() == json.loads(json.dumps(structure(s)))
        if same and self.service_active():
            write_config(s)
            self.apply_live(s)
            if s["set_default"] and default_source_name() != SOURCE_NAME:
                set_default_source(SOURCE_NAME)
            return False
        self.restart(s)
        return True

    def needs_restart(self, s):
        return chain_struct_on_disk() != json.loads(json.dumps(structure(s)))

    # --- live parameters
    def apply_live(self, s):
        params = []
        for k, v in controls(s).items():
            params += [k, v]
        body = "{ params = [ " + " ".join(
            (json.dumps(x) if isinstance(x, str) else f"{x:g}") for x in params) + " ] }"
        with self._lock:
            if self._capture_id is None:
                self._capture_id = node_id(CAPTURE_NAME)
            if self._capture_id is None:
                return False
            r = _run("pw-cli", "set-param", str(self._capture_id), "Props", body)
            if not r or r.returncode != 0:
                self._capture_id = None
                return False
        return True


# ----------------------------------------------------------------- meters

class Meter:
    """Reads a source with pw-record and reports peak level in dBFS ~20x/s."""

    RATE = 48000
    CHUNK = RATE // 20

    def __init__(self, target, callback):
        self.target, self.callback = target, callback
        self.proc = None
        self._stop = False

    def start(self):
        if not shutil.which("pw-record"):
            return
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        import time
        while not self._stop:
            try:
                self.proc = subprocess.Popen(
                    ["pw-record", "--raw", "--target", self.target, "--rate", str(self.RATE),
                     "--channels", "1", "--format", "f32",
                     "-P", "{ media.name = \"MicFX meter\" node.dont-reconnect = true }", "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                return
            nbytes = self.CHUNK * 4
            while not self._stop:
                data = self.proc.stdout.read(nbytes)
                if not data or len(data) < nbytes:
                    break
                vals = struct.unpack(f"{self.CHUNK}f", data)
                peak = max(abs(min(vals)), abs(max(vals)))
                self.callback(20 * math.log10(peak) if peak > 1e-6 else -120.0)
            self._kill()
            if not self._stop:
                self.callback(None)
                time.sleep(1.0)  # source missing; retry

    def _kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def retarget(self, target):
        self.target = target
        self._kill()

    def stop(self):
        self._stop = True
        self._kill()


# ---------------------------------------------------------------- monitoring

MONITOR_SERVICE = "micfx-monitor.service"
MONITOR_UNIT = f"""[Unit]
Description=MicFX - listen to my mic
After=micfx.service
PartOf=micfx.service

[Service]
ExecStart=/usr/bin/pw-loopback -n micfx_monitor -C {SOURCE_NAME} -c 1 -m "[ MONO ]" -l 20 -i "{{ node.passive = false node.dont-reconnect = true }}" -o "{{ node.description = \\"MicFX monitor\\" media.name = \\"MicFX monitor\\" }}"
Restart=always
RestartSec=2

[Install]
WantedBy=micfx.service
"""


class Monitor:
    """'Listen to my mic': pw-loopback from the MicFX source to the default
    output, run as its own user service so it keeps going after the window
    closes. Enabled together with micfx.service, so it also survives reboots."""

    def _ensure_unit(self):
        unit_dir = os.path.join(HOME, ".config", "systemd", "user")
        path = os.path.join(unit_dir, MONITOR_SERVICE)
        try:
            with open(path) as f:
                if f.read() == MONITOR_UNIT:
                    return
        except OSError:
            pass
        os.makedirs(unit_dir, exist_ok=True)
        with open(path, "w") as f:
            f.write(MONITOR_UNIT)
        _run("systemctl", "--user", "daemon-reload", timeout=15)

    def running(self):
        r = _run("systemctl", "--user", "is-active", MONITOR_SERVICE)
        return bool(r) and r.stdout.strip() == "active"

    def start(self):
        self._ensure_unit()
        r = _run("systemctl", "--user", "enable", "--now", MONITOR_SERVICE, timeout=15)
        return bool(r) and r.returncode == 0

    def stop(self):
        _run("systemctl", "--user", "disable", "--now", MONITOR_SERVICE, timeout=15)
