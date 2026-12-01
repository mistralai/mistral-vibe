//! Default audio devices through the vendored miniaudio C library (`miniaudio.c`).

use std::ffi::{c_char, c_int, c_void, CStr};
use std::fmt;
use std::ptr::NonNull;

#[repr(C)]
struct RawDevice {
    _private: [u8; 0],
}

type Proc = unsafe extern "C" fn(*mut c_void, *mut i16, u32);
type Capture = Box<dyn FnMut(&[i16]) + Send>;
type Playback = Box<dyn FnMut(&mut [i16]) + Send>;

extern "C" {
    fn vibe_audio_count(capture: c_int) -> c_int;
    fn vibe_audio_open(
        capture: c_int,
        channels: u32,
        sample_rate: u32,
        proc_: Proc,
        user: *mut c_void,
        out: *mut *mut RawDevice,
        device_rate: *mut u32,
    ) -> c_int;
    fn vibe_audio_running(device: *mut RawDevice) -> c_int;
    fn vibe_audio_close(device: *mut RawDevice);
    fn vibe_audio_error(result: c_int) -> *const c_char;
    static vibe_audio_no_backend: c_int;
}

/// miniaudio found no audio system it can load, or a device call failed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Error {
    NoBackend,
    Failed(String),
}

impl Error {
    fn from_code(code: c_int) -> Self {
        // SAFETY: a constant the C shim initializes at load time.
        if code == unsafe { vibe_audio_no_backend } {
            return Self::NoBackend;
        }
        // SAFETY: miniaudio returns a static NUL-terminated string for every code.
        let description = unsafe { CStr::from_ptr(vibe_audio_error(code)) };
        Self::Failed(description.to_string_lossy().into_owned())
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NoBackend if cfg!(target_os = "linux") => f.write_str(
                "No audio system found. Install ALSA (Debian/Ubuntu: libasound2, Fedora/Arch: alsa-lib).",
            ),
            Self::NoBackend => f.write_str("No audio system found."),
            Self::Failed(description) => write!(f, "Audio backend is unavailable: {description}"),
        }
    }
}

/// How many capture or playback devices the system exposes; blocking.
pub fn count(capture: bool) -> Result<usize, Error> {
    // SAFETY: a self-contained call that opens and closes its own context.
    let result = unsafe { vibe_audio_count(c_int::from(capture)) };
    usize::try_from(result).map_err(|_| Error::from_code(result))
}

/// The callback the audio thread calls, owned by `Device` until it closes.
#[derive(Clone, Copy)]
enum Callback {
    Capture(*mut Capture),
    Playback(*mut Playback),
}

impl Callback {
    fn proc_and_user(self) -> (Proc, *mut c_void) {
        match self {
            Self::Capture(callback) => (capture_proc, callback.cast()),
            Self::Playback(callback) => (playback_proc, callback.cast()),
        }
    }

    /// # Safety
    /// No device may still call it.
    unsafe fn free(self) {
        // SAFETY: both pointers come from `Box::into_raw`, and the caller guarantees no other user.
        unsafe {
            match self {
                Self::Capture(callback) => drop(Box::from_raw(callback)),
                Self::Playback(callback) => drop(Box::from_raw(callback)),
            }
        }
    }
}

/// A started default device; dropping it stops the stream, then frees the callback.
pub struct Device {
    raw: NonNull<RawDevice>,
    callback: Callback,
    pub sample_rate: u32,
}

// SAFETY: miniaudio devices may be polled and closed from any thread, and the callbacks are `Send`.
unsafe impl Send for Device {}

impl Device {
    /// Mono capture at the device's own rate; `on_data` gets each captured block.
    pub fn capture(on_data: impl FnMut(&[i16]) + Send + 'static) -> Result<Self, Error> {
        let callback = Box::into_raw(Box::new(Box::new(on_data) as Capture));
        Self::open(true, 1, 0, Callback::Capture(callback))
    }

    /// Playback of interleaved `channels` at `sample_rate`; miniaudio converts to the device.
    pub fn playback(
        channels: u16,
        sample_rate: u32,
        on_data: impl FnMut(&mut [i16]) + Send + 'static,
    ) -> Result<Self, Error> {
        let callback = Box::into_raw(Box::new(Box::new(on_data) as Playback));
        Self::open(
            false,
            u32::from(channels),
            sample_rate,
            Callback::Playback(callback),
        )
    }

    fn open(capture: bool, channels: u32, rate: u32, callback: Callback) -> Result<Self, Error> {
        let (proc_, user) = callback.proc_and_user();
        let mut raw = std::ptr::null_mut();
        let mut sample_rate = 0;
        // SAFETY: `user` stays valid until `Device` closes the device, or until the failure below.
        let result = unsafe {
            vibe_audio_open(
                c_int::from(capture),
                channels,
                rate,
                proc_,
                user,
                &mut raw,
                &mut sample_rate,
            )
        };
        let Some(raw) = NonNull::new(raw).filter(|_| result == 0) else {
            // SAFETY: the device failed to open, so nothing calls the callback.
            unsafe { callback.free() };
            return Err(Error::from_code(result));
        };
        Ok(Self {
            raw,
            callback,
            sample_rate,
        })
    }

    /// False once the device stopped on its own, e.g. it was unplugged.
    pub fn is_running(&self) -> bool {
        // SAFETY: `raw` stays valid until drop.
        unsafe { vibe_audio_running(self.raw.as_ptr()) != 0 }
    }
}

impl Drop for Device {
    fn drop(&mut self) {
        // SAFETY: closes once, and miniaudio returns only after the callback's last call.
        unsafe {
            vibe_audio_close(self.raw.as_ptr());
            self.callback.free();
        }
    }
}

unsafe extern "C" fn capture_proc(user: *mut c_void, samples: *mut i16, count: u32) {
    // SAFETY: `user` is the `Capture` of `Device::capture`, and miniaudio hands over `count` samples.
    let (callback, samples) = unsafe {
        (
            &mut *user.cast::<Capture>(),
            std::slice::from_raw_parts(samples, count as usize),
        )
    };
    callback(samples);
}

unsafe extern "C" fn playback_proc(user: *mut c_void, samples: *mut i16, count: u32) {
    // SAFETY: `user` is the `Playback` of `Device::playback`, and miniaudio hands over `count` samples.
    let (callback, samples) = unsafe {
        (
            &mut *user.cast::<Playback>(),
            std::slice::from_raw_parts_mut(samples, count as usize),
        )
    };
    callback(samples);
}
