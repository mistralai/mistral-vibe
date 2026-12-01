//! Microphone capture via miniaudio, streamed.

use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::Duration;

use tokio::sync::mpsc::{self, UnboundedReceiver, UnboundedSender};

use super::signal::{mic_access_hint, RecordingSignal};
use crate::audio_device::{self, Device};

/// Open the default input device and stream mono `pcm_s16le` chunks until `stop`.
/// Returns the chunk receiver and the sample rate actually captured at.
pub fn start(
    _requested_rate: u32,
    peak: Arc<AtomicU32>,
    stop: Arc<AtomicBool>,
    signal: Arc<RecordingSignal>,
) -> Result<(UnboundedReceiver<Vec<u8>>, u32), String> {
    let (tx, rx) = mpsc::unbounded_channel::<Vec<u8>>();
    let (ready_tx, ready_rx) = std::sync::mpsc::channel::<Result<u32, String>>();
    // Device lookup blocks, and Windows wants a device opened and closed on one thread.
    std::thread::spawn(move || {
        let device = match open(tx, peak, signal.clone()) {
            Ok(device) => device,
            Err(error) => {
                let _ = ready_tx.send(Err(error));
                return;
            }
        };
        let _ = ready_tx.send(Ok(device.sample_rate));
        while !stop.load(Ordering::Relaxed) {
            if !device.is_running() {
                signal.lose_device();
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        // Dropping the device stops capture and drops the sender, closing `rx`.
        drop(device);
    });
    match ready_rx.recv() {
        Ok(Ok(sample_rate)) => Ok((rx, sample_rate)),
        Ok(Err(error)) => Err(error),
        Err(_) => Err("Audio thread exited before start".to_string()),
    }
}

fn open(
    tx: UnboundedSender<Vec<u8>>,
    peak: Arc<AtomicU32>,
    signal: Arc<RecordingSignal>,
) -> Result<Device, String> {
    if audio_device::count(true).map_err(|e| e.to_string())? == 0 {
        return Err(format!(
            "No audio input device found.{}",
            mic_access_hint(std::env::consts::OS)
        ));
    }
    Device::capture(move |samples| {
        let mut bytes = Vec::with_capacity(samples.len() * 2);
        let mut block_peak = 0.0_f32;
        for &sample in samples {
            block_peak = block_peak.max((f32::from(sample) / 32768.0).abs());
            bytes.extend_from_slice(&sample.to_le_bytes());
        }
        signal.observe(block_peak);
        peak.store(block_peak.to_bits(), Ordering::Relaxed);
        let _ = tx.send(bytes);
    })
    .map_err(|e| e.to_string())
}
