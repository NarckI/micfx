//! MicFX LADSPA plugins.
//!
//! * `micfx_rnnoise` – RNNoise noise reduction (via the pure-Rust `nnnoiseless`
//!   port). Deliberately has **no voice-activity gating**: VAD gating is what made
//!   recordings cut out mid-sentence in EasyEffects.
//! * `micfx_speex`   – Speex preprocessor (denoise, optional dereverb, optional
//!   gentle AGC with a capped max gain).
//!
//! Both process in fixed 10 ms frames, so each adds exactly one frame of latency.
//! When disabled they still pass audio through with the same delay, so toggling
//! an effect never causes a jump or a gap.

use std::ffi::CStr;
use std::os::raw::{c_char, c_int, c_ulong, c_void};
use std::sync::OnceLock;

// ---------------------------------------------------------------- LADSPA ABI

const PORT_INPUT: c_int = 0x1;
const PORT_OUTPUT: c_int = 0x2;
const PORT_CONTROL: c_int = 0x4;
const PORT_AUDIO: c_int = 0x8;

const HINT_BELOW: c_int = 0x1;
const HINT_ABOVE: c_int = 0x2;
const HINT_TOGGLED: c_int = 0x4;
const HINT_INTEGER: c_int = 0x20;
const HINT_DEFAULT_MIN: c_int = 0x40;
const HINT_DEFAULT_MAX: c_int = 0x140;
const HINT_DEFAULT_0: c_int = 0x200;
const HINT_DEFAULT_1: c_int = 0x240;
const HINT_DEFAULT_MIDDLE: c_int = 0xC0;

const PROP_HARD_RT: c_int = 0x4;

#[repr(C)]
#[derive(Clone, Copy)]
struct Hint {
    desc: c_int,
    lo: f32,
    hi: f32,
}

type Handle = *mut c_void;

#[repr(C)]
pub struct Descriptor {
    unique_id: c_ulong,
    label: *const c_char,
    properties: c_int,
    name: *const c_char,
    maker: *const c_char,
    copyright: *const c_char,
    port_count: c_ulong,
    port_descriptors: *const c_int,
    port_names: *const *const c_char,
    port_range_hints: *const Hint,
    implementation_data: *mut c_void,
    instantiate: Option<unsafe extern "C" fn(*const Descriptor, c_ulong) -> Handle>,
    connect_port: Option<unsafe extern "C" fn(Handle, c_ulong, *mut f32)>,
    activate: Option<unsafe extern "C" fn(Handle)>,
    run: Option<unsafe extern "C" fn(Handle, c_ulong)>,
    run_adding: Option<unsafe extern "C" fn(Handle, c_ulong)>,
    set_run_adding_gain: Option<unsafe extern "C" fn(Handle, f32)>,
    deactivate: Option<unsafe extern "C" fn(Handle)>,
    cleanup: Option<unsafe extern "C" fn(Handle)>,
}

// Descriptors only hold pointers to leaked, immutable data.
unsafe impl Send for Descriptor {}
unsafe impl Sync for Descriptor {}

struct PortSpec {
    name: &'static CStr,
    desc: c_int,
    hint: Hint,
}

fn audio(name: &'static CStr, dir: c_int) -> PortSpec {
    PortSpec { name, desc: dir | PORT_AUDIO, hint: Hint { desc: 0, lo: 0.0, hi: 0.0 } }
}

fn control(name: &'static CStr, hint: c_int, lo: f32, hi: f32) -> PortSpec {
    PortSpec {
        name,
        desc: PORT_INPUT | PORT_CONTROL,
        hint: Hint { desc: hint | HINT_BELOW | HINT_ABOVE, lo, hi },
    }
}

fn toggle(name: &'static CStr, default_on: bool) -> PortSpec {
    let d = if default_on { HINT_DEFAULT_1 } else { HINT_DEFAULT_0 };
    PortSpec {
        name,
        desc: PORT_INPUT | PORT_CONTROL,
        hint: Hint { desc: HINT_TOGGLED | d, lo: 0.0, hi: 1.0 },
    }
}

#[allow(clippy::too_many_arguments)]
fn make_descriptor(
    id: c_ulong,
    label: &'static CStr,
    name: &'static CStr,
    ports: Vec<PortSpec>,
    instantiate: unsafe extern "C" fn(*const Descriptor, c_ulong) -> Handle,
    connect_port: unsafe extern "C" fn(Handle, c_ulong, *mut f32),
    activate: unsafe extern "C" fn(Handle),
    run: unsafe extern "C" fn(Handle, c_ulong),
    cleanup: unsafe extern "C" fn(Handle),
) -> Descriptor {
    let descs: &'static [c_int] = Box::leak(ports.iter().map(|p| p.desc).collect());
    let names: &'static [*const c_char] = Box::leak(ports.iter().map(|p| p.name.as_ptr()).collect());
    let hints: &'static [Hint] = Box::leak(ports.iter().map(|p| p.hint).collect());
    Descriptor {
        unique_id: id,
        label: label.as_ptr(),
        properties: PROP_HARD_RT,
        name: name.as_ptr(),
        maker: c"MicFX".as_ptr(),
        copyright: c"MIT".as_ptr(),
        port_count: ports.len() as c_ulong,
        port_descriptors: descs.as_ptr(),
        port_names: names.as_ptr(),
        port_range_hints: hints.as_ptr(),
        implementation_data: std::ptr::null_mut(),
        instantiate: Some(instantiate),
        connect_port: Some(connect_port),
        activate: Some(activate),
        run: Some(run),
        run_adding: None,
        set_run_adding_gain: None,
        deactivate: None,
        cleanup: Some(cleanup),
    }
}

// ------------------------------------------------------------- frame helper

/// Turns arbitrary host block sizes into fixed-size frames with exactly one
/// frame of latency. `dry` holds the unprocessed copy of the frame currently
/// being played out, so wet/dry mixing stays time-aligned.
struct Framer {
    n: usize,
    pos: usize,
    inb: Vec<f32>,
    outb: Vec<f32>,
    dry: Vec<f32>,
}

impl Framer {
    fn new(n: usize) -> Self {
        Framer { n, pos: 0, inb: vec![0.0; n], outb: vec![0.0; n], dry: vec![0.0; n] }
    }
    fn reset(&mut self) {
        self.pos = 0;
        self.inb.fill(0.0);
        self.outb.fill(0.0);
        self.dry.fill(0.0);
    }
    /// Feed one sample, get one (wet, dry) pair back. Calls `process(in, out)`
    /// whenever a full frame is collected.
    #[inline]
    fn tick(&mut self, x: f32, mut process: impl FnMut(&[f32], &mut [f32])) -> (f32, f32) {
        let wet = self.outb[self.pos];
        let dry = self.dry[self.pos];
        self.inb[self.pos] = x;
        self.pos += 1;
        if self.pos == self.n {
            process(&self.inb, &mut self.outb);
            self.dry.copy_from_slice(&self.inb);
            self.pos = 0;
        }
        (wet, dry)
    }
}

#[inline]
fn sanitize(x: f32) -> f32 {
    if x.is_finite() { x.clamp(-1.0, 1.0) } else { 0.0 }
}

// ------------------------------------------------------------------ RNNoise

const RN_IN: usize = 0;
const RN_OUT: usize = 1;
const RN_ENABLED: usize = 2;
const RN_STRENGTH: usize = 3;
const RN_PORTS: usize = 4;

struct RnNoise {
    ports: [*mut f32; RN_PORTS],
    rate_ok: bool,
    state: Box<nnnoiseless::DenoiseState<'static>>,
    framer: Framer,
    scratch_in: Vec<f32>,
    scratch_out: Vec<f32>,
}

unsafe extern "C" fn rn_instantiate(_d: *const Descriptor, rate: c_ulong) -> Handle {
    let n = nnnoiseless::DenoiseState::FRAME_SIZE;
    let p = Box::new(RnNoise {
        ports: [std::ptr::null_mut(); RN_PORTS],
        rate_ok: rate == 48000,
        state: nnnoiseless::DenoiseState::new(),
        framer: Framer::new(n),
        scratch_in: vec![0.0; n],
        scratch_out: vec![0.0; n],
    });
    Box::into_raw(p) as Handle
}

unsafe extern "C" fn rn_connect(h: Handle, port: c_ulong, data: *mut f32) {
    let p = &mut *(h as *mut RnNoise);
    if (port as usize) < RN_PORTS {
        p.ports[port as usize] = data;
    }
}

unsafe extern "C" fn rn_activate(h: Handle) {
    let p = &mut *(h as *mut RnNoise);
    p.state = nnnoiseless::DenoiseState::new();
    p.framer.reset();
}

unsafe extern "C" fn rn_run(h: Handle, count: c_ulong) {
    let p = &mut *(h as *mut RnNoise);
    let n = count as usize;
    if p.ports[RN_IN].is_null() || p.ports[RN_OUT].is_null() {
        return;
    }
    let enabled = p.ports[RN_ENABLED].as_ref().map_or(1.0, |v| *v) >= 0.5 && p.rate_ok;
    let strength = p.ports[RN_STRENGTH].as_ref().map_or(1.0, |v| *v).clamp(0.0, 1.0);
    let input = std::slice::from_raw_parts(p.ports[RN_IN], n);
    let output = std::slice::from_raw_parts_mut(p.ports[RN_OUT], n);

    let RnNoise { state, framer, scratch_in, scratch_out, .. } = p;
    for i in 0..n {
        let x = input[i];
        let (wet, dry) = framer.tick(x, |inb, outb| {
            if enabled {
                // nnnoiseless works on 16-bit-scaled floats.
                for (s, v) in scratch_in.iter_mut().zip(inb) {
                    *s = v * 32768.0;
                }
                state.process_frame(scratch_out, scratch_in);
                for (o, v) in outb.iter_mut().zip(scratch_out.iter()) {
                    *o = v / 32768.0;
                }
            } else {
                outb.copy_from_slice(inb);
            }
        });
        let y = if enabled { wet * strength + dry * (1.0 - strength) } else { dry };
        output[i] = sanitize(y);
    }
}

unsafe extern "C" fn rn_cleanup(h: Handle) {
    drop(Box::from_raw(h as *mut RnNoise));
}

// -------------------------------------------------------------------- Speex

#[repr(C)]
struct SpeexPreprocessState {
    _private: [u8; 0],
}

extern "C" {
    fn speex_preprocess_state_init(frame_size: c_int, rate: c_int) -> *mut SpeexPreprocessState;
    fn speex_preprocess_state_destroy(st: *mut SpeexPreprocessState);
    fn speex_preprocess_run(st: *mut SpeexPreprocessState, x: *mut i16) -> c_int;
    fn speex_preprocess_ctl(st: *mut SpeexPreprocessState, req: c_int, ptr: *mut c_void) -> c_int;
}

const SPX_SET_DENOISE: c_int = 0;
const SPX_SET_AGC: c_int = 2;
const SPX_SET_VAD: c_int = 4;
const SPX_SET_AGC_LEVEL: c_int = 6;
const SPX_SET_DEREVERB: c_int = 8;
const SPX_SET_NOISE_SUPPRESS: c_int = 18;
const SPX_SET_AGC_MAX_GAIN: c_int = 30;

const SP_IN: usize = 0;
const SP_OUT: usize = 1;
const SP_ENABLED: usize = 2;
const SP_DENOISE_DB: usize = 3;
const SP_DEREVERB: usize = 4;
const SP_AGC: usize = 5;
const SP_AGC_TARGET_DB: usize = 6;
const SP_AGC_MAX_GAIN_DB: usize = 7;
const SP_PORTS: usize = 8;

#[derive(PartialEq, Clone, Copy)]
struct SpeexSettings {
    denoise_db: i32,
    dereverb: bool,
    agc: bool,
    agc_target_db: i32,
    agc_max_gain_db: i32,
}

struct Speex {
    ports: [*mut f32; SP_PORTS],
    rate: c_int,
    st: *mut SpeexPreprocessState,
    applied: Option<SpeexSettings>,
    framer: Framer,
    pcm: Vec<i16>,
}

unsafe fn speex_apply(st: *mut SpeexPreprocessState, s: &SpeexSettings) {
    let mut on: c_int = 1;
    speex_preprocess_ctl(st, SPX_SET_DENOISE, &mut on as *mut _ as *mut c_void);
    let mut ns: c_int = s.denoise_db.clamp(-90, -1);
    speex_preprocess_ctl(st, SPX_SET_NOISE_SUPPRESS, &mut ns as *mut _ as *mut c_void);
    // VAD is never enabled: it silences quiet speech (the original bug).
    let mut off: c_int = 0;
    speex_preprocess_ctl(st, SPX_SET_VAD, &mut off as *mut _ as *mut c_void);
    let mut dr: c_int = s.dereverb as c_int;
    speex_preprocess_ctl(st, SPX_SET_DEREVERB, &mut dr as *mut _ as *mut c_void);
    let mut agc: c_int = s.agc as c_int;
    speex_preprocess_ctl(st, SPX_SET_AGC, &mut agc as *mut _ as *mut c_void);
    let mut level: f32 = 32768.0 * 10f32.powf(s.agc_target_db as f32 / 20.0);
    speex_preprocess_ctl(st, SPX_SET_AGC_LEVEL, &mut level as *mut _ as *mut c_void);
    let mut maxg: c_int = s.agc_max_gain_db.clamp(0, 30);
    speex_preprocess_ctl(st, SPX_SET_AGC_MAX_GAIN, &mut maxg as *mut _ as *mut c_void);
}

unsafe extern "C" fn sp_instantiate(_d: *const Descriptor, rate: c_ulong) -> Handle {
    let rate = rate as c_int;
    let n = (rate / 100).max(1) as usize; // 10 ms frames
    let st = speex_preprocess_state_init(n as c_int, rate);
    if st.is_null() {
        return std::ptr::null_mut();
    }
    let p = Box::new(Speex {
        ports: [std::ptr::null_mut(); SP_PORTS],
        rate,
        st,
        applied: None,
        framer: Framer::new(n),
        pcm: vec![0; n],
    });
    Box::into_raw(p) as Handle
}

unsafe extern "C" fn sp_connect(h: Handle, port: c_ulong, data: *mut f32) {
    let p = &mut *(h as *mut Speex);
    if (port as usize) < SP_PORTS {
        p.ports[port as usize] = data;
    }
}

unsafe extern "C" fn sp_activate(h: Handle) {
    let p = &mut *(h as *mut Speex);
    let n = p.framer.n as c_int;
    speex_preprocess_state_destroy(p.st);
    p.st = speex_preprocess_state_init(n, p.rate);
    p.applied = None;
    p.framer.reset();
}

unsafe extern "C" fn sp_run(h: Handle, count: c_ulong) {
    let p = &mut *(h as *mut Speex);
    let n = count as usize;
    if p.ports[SP_IN].is_null() || p.ports[SP_OUT].is_null() || p.st.is_null() {
        return;
    }
    let ctl = |i: usize, d: f32| p.ports[i].as_ref().map_or(d, |v| *v);
    let enabled = ctl(SP_ENABLED, 1.0) >= 0.5;
    let settings = SpeexSettings {
        denoise_db: ctl(SP_DENOISE_DB, -25.0).round() as i32,
        dereverb: ctl(SP_DEREVERB, 0.0) >= 0.5,
        agc: ctl(SP_AGC, 0.0) >= 0.5,
        agc_target_db: ctl(SP_AGC_TARGET_DB, -18.0).round() as i32,
        agc_max_gain_db: ctl(SP_AGC_MAX_GAIN_DB, 12.0).round() as i32,
    };
    if p.applied != Some(settings) {
        speex_apply(p.st, &settings);
        p.applied = Some(settings);
    }

    let input = std::slice::from_raw_parts(p.ports[SP_IN], n);
    let output = std::slice::from_raw_parts_mut(p.ports[SP_OUT], n);
    let Speex { st, framer, pcm, .. } = p;
    let st = *st;
    for i in 0..n {
        let (wet, dry) = framer.tick(input[i], |inb, outb| {
            if enabled {
                for (s, v) in pcm.iter_mut().zip(inb) {
                    *s = (v * 32767.0).round().clamp(-32768.0, 32767.0) as i16;
                }
                speex_preprocess_run(st, pcm.as_mut_ptr());
                for (o, s) in outb.iter_mut().zip(pcm.iter()) {
                    *o = *s as f32 / 32768.0;
                }
            } else {
                outb.copy_from_slice(inb);
            }
        });
        output[i] = sanitize(if enabled { wet } else { dry });
    }
}

unsafe extern "C" fn sp_cleanup(h: Handle) {
    let p = Box::from_raw(h as *mut Speex);
    if !p.st.is_null() {
        speex_preprocess_state_destroy(p.st);
    }
}

// --------------------------------------------------------------- registry

fn descriptors() -> &'static [Descriptor] {
    static D: OnceLock<Vec<Descriptor>> = OnceLock::new();
    D.get_or_init(|| {
        vec![
            make_descriptor(
                0x4D46_0001,
                c"micfx_rnnoise",
                c"MicFX Noise Reduction (RNNoise)",
                vec![
                    audio(c"Input", PORT_INPUT),
                    audio(c"Output", PORT_OUTPUT),
                    toggle(c"Enabled", true),
                    control(c"Strength", HINT_DEFAULT_MAX, 0.0, 1.0),
                ],
                rn_instantiate,
                rn_connect,
                rn_activate,
                rn_run,
                rn_cleanup,
            ),
            make_descriptor(
                0x4D46_0002,
                c"micfx_speex",
                c"MicFX Speech Processor (Speex)",
                vec![
                    audio(c"Input", PORT_INPUT),
                    audio(c"Output", PORT_OUTPUT),
                    toggle(c"Enabled", true),
                    control(c"Noise suppression (dB)", HINT_INTEGER | HINT_DEFAULT_MIDDLE, -70.0, -1.0),
                    toggle(c"Dereverb", false),
                    toggle(c"AGC", false),
                    control(c"AGC target (dB)", HINT_INTEGER | HINT_DEFAULT_MIDDLE, -30.0, -6.0),
                    control(c"AGC max gain (dB)", HINT_INTEGER | HINT_DEFAULT_MIN, 0.0, 30.0),
                ],
                sp_instantiate,
                sp_connect,
                sp_activate,
                sp_run,
                sp_cleanup,
            ),
        ]
    })
}

/// LADSPA entry point.
#[no_mangle]
pub extern "C" fn ladspa_descriptor(index: c_ulong) -> *const Descriptor {
    descriptors().get(index as usize).map_or(std::ptr::null(), |d| d as *const _)
}
