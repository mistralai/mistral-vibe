//! Speaker playback via miniaudio.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use tokio::sync::oneshot;

use super::source::Source;
use super::wav::Pcm;
use super::AudioError;
use crate::audio_device::{self, Device};

/// The device drains its buffer before the stream closes.
const TAIL: Duration = Duration::from_millis(200);
const POLL: Duration = Duration::from_millis(20);
/// Slack past the clip's length before a stalled device counts as done.
const STALL_MARGIN: Duration = Duration::from_secs(2);

type Done = oneshot::Receiver<Result<(), AudioError>>;

impl From<audio_device::Error> for AudioError {
    fn from(error: audio_device::Error) -> Self {
        Self::backend(error.to_string())
    }
}

/// Whether an output device is usable; blocking, so run it off the async runtime.
pub fn check_available() -> Result<(), AudioError> {
    match audio_device::count(false)? {
        0 => Err(AudioError::no_device()),
        _ => Ok(()),
    }
}

/// Start `pcm` on the default output device; `Done` resolves when it ends or `stop` is set.
pub async fn play(pcm: Pcm, stop: Arc<AtomicBool>) -> Result<Done, AudioError> {
    let (ready_tx, ready_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    // Device lookup blocks, so the stream lives on this thread.
    std::thread::spawn(move || {
        let length = Duration::from_secs_f64(
            pcm.samples.len() as f64 / f64::from(pcm.channels) / f64::from(pcm.sample_rate),
        );
        let ended = Arc::new(AtomicBool::new(false));
        let device = match open(pcm, ended.clone()) {
            Ok(device) => device,
            Err(error) => {
                let _ = ready_tx.send(Err(error));
                return;
            }
        };
        let _ = ready_tx.send(Ok(()));
        let deadline = crate::clock::real_now() + length + STALL_MARGIN;
        while !stop.load(Ordering::Relaxed)
            && !ended.load(Ordering::Relaxed)
            && device.is_running()
            && crate::clock::real_now() < deadline
        {
            std::thread::sleep(POLL);
        }
        let stalled = !device.is_running();
        if ended.load(Ordering::Relaxed) && !stop.load(Ordering::Relaxed) {
            std::thread::sleep(TAIL);
        }
        drop(device);
        let result = if stalled {
            Err(AudioError::backend("Audio output stopped".to_owned()))
        } else {
            Ok(())
        };
        let _ = done_tx.send(result);
    });
    match ready_rx.await {
        Ok(Ok(())) => Ok(done_rx),
        Ok(Err(error)) => Err(error),
        Err(_) => Err(AudioError::backend(
            "Audio thread exited before start".into(),
        )),
    }
}

fn open(pcm: Pcm, ended: Arc<AtomicBool>) -> Result<Device, AudioError> {
    let (channels, sample_rate) = (pcm.channels, pcm.sample_rate);
    let mut source = Source::new(pcm);
    let device = Device::playback(channels, sample_rate, move |out| {
        if source.fill(out) {
            ended.store(true, Ordering::Relaxed);
        }
    })?;
    Ok(device)
}
