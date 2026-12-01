//! PCM reader feeding the output device, which converts rate and channels itself.

use super::wav::Pcm;

/// Reads `pcm` from the start in interleaved blocks.
pub struct Source {
    pcm: Pcm,
    position: usize,
}

impl Source {
    pub fn new(pcm: Pcm) -> Self {
        Self { pcm, position: 0 }
    }

    /// Fill `out`, silence-padded past the end; returns whether the clip ended.
    pub fn fill(&mut self, out: &mut [i16]) -> bool {
        let remaining = &self.pcm.samples[self.position..];
        let copied = remaining.len().min(out.len());
        out[..copied].copy_from_slice(&remaining[..copied]);
        out[copied..].fill(0);
        self.position += copied;
        self.position >= self.pcm.samples.len()
    }
}
