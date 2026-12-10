#!/usr/bin/env python3
"""Offline check of the MicFX LADSPA plugins (no PipeWire needed).
Feeds 1 s tone+noise / 1 s noise and prints input vs output RMS.
Usage: python3 tests/test_plugin.py [path/to/libmicfx_ladspa.so]"""
import ctypes as C, math, random, sys, os
so = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(__file__), "..", "plugin", "target", "release", "libmicfx_ladspa.so")
lib = C.CDLL(so)
class D(C.Structure): pass
D._fields_ = [("id", C.c_ulong), ("label", C.c_char_p), ("props", C.c_int), ("name", C.c_char_p),
              ("maker", C.c_char_p), ("copy", C.c_char_p), ("pc", C.c_ulong), ("pd", C.POINTER(C.c_int)),
              ("pn", C.POINTER(C.c_char_p)), ("ph", C.c_void_p), ("impl", C.c_void_p),
              ("inst", C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_ulong)),
              ("conn", C.CFUNCTYPE(None, C.c_void_p, C.c_ulong, C.POINTER(C.c_float))),
              ("act", C.CFUNCTYPE(None, C.c_void_p)), ("run", C.CFUNCTYPE(None, C.c_void_p, C.c_ulong)),
              ("ra", C.c_void_p), ("rag", C.c_void_p), ("deact", C.c_void_p),
              ("clean", C.CFUNCTYPE(None, C.c_void_p))]
lib.ladspa_descriptor.restype = C.POINTER(D)
ok = True
for idx, ctl in ((0, [1.0, 1.0]), (1, [1.0, -30.0, 0.0, 0.0, -18.0, 12.0])):
    d = lib.ladspa_descriptor(idx).contents
    print(d.label.decode(), [d.pn[i].decode() for i in range(d.pc)])
    h = d.inst(C.byref(d), 48000); d.act(h)
    ctls = [C.c_float(v) for v in ctl]
    for i, c in enumerate(ctls): d.conn(h, i + 2, C.pointer(c))
    N, blk = 48000 * 2, 256
    random.seed(1)
    sig = [0.3 * math.sin(2 * math.pi * 220 * t / 48000) * (1 if (t // 24000) % 2 == 0 else 0)
           + 0.02 * random.gauss(0, 1) for t in range(N)]
    out = []
    for s in range(0, N, blk):
        ib = (C.c_float * blk)(*sig[s:s + blk]); ob = (C.c_float * blk)()
        d.conn(h, 0, ib); d.conn(h, 1, ob); d.run(h, blk); out += list(ob)
    rms = lambda a: math.sqrt(sum(x * x for x in a) / len(a))
    tone_in, tone_out = rms(sig[4800:24000]), rms(out[4800:24000])
    noise_in, noise_out = rms(sig[28800:45600]), rms(out[28800:45600])
    print(f"  tone  in {tone_in:.4f} out {tone_out:.4f}\n  noise in {noise_in:.4f} out {noise_out:.4f}")
    ok &= tone_out > 0.5 * tone_in and noise_out < 0.5 * noise_in and not any(x != x for x in out)
    d.clean(h)
print("PASS" if ok else "FAIL"); sys.exit(0 if ok else 1)
