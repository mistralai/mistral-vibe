//! Random chunked package-manager output never panics the progress or its dialog.

use ratatui::backend::TestBackend;
use ratatui::Terminal;
use vibe_rs::ui::banner::petit_chat::PetitChat;
use vibe_rs::update_notifier::gateway::UpdateSource;
use vibe_rs::update_notifier::progress::UpdateProgress;
use vibe_rs::update_prompt::{UpdatePromptMode, UpdatePromptState};

const FRAGMENTS: &[&[u8]] = &[
    b"Downloading pydantic-core (1.9MiB)",
    b"Updated mistral-vibe v3.1.2 -> v3.1.3",
    b" + mistral-vibe==3.1.3",
    b"==> Fetching mistral-vibe",
    b"==> Pouring mistral-vibe--3.1.3.bottle.tar.gz",
    "🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB".as_bytes(),
    "✔︎ Bottle mistral-vibe (3.1.3)".as_bytes(),
    b"Error: The `brew link` step did not complete successfully",
    b"https://ghcr.io/v2/homebrew/core/mistral-vibe/blobs/sha256:abc",
    b"\x1b[34m==>\x1b[0m \x1b[1m",
    b"\x1b]8;;https://x\x07link\x1b]8;;\x07",
    b"\x1b[",
    b"\x1b]",
    "\u{9d}\u{9b}\u{90}".as_bytes(),
    b"\xff\xfe\xc3",
    "\u{fe0f}\u{200b}\u{1f37a}…".as_bytes(),
    b"\t[ ",
    b"\n",
    b"\r",
    b"\r\n",
    b"",
];

const COMMANDS: [&str; 2] = ["uv tool upgrade mistral-vibe", "brew upgrade mistral-vibe"];

struct XorShift(u64);

impl XorShift {
    fn below(&mut self, bound: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 % bound as u64) as usize
    }
}

/// Split the stream into chunks, then into lines on `\n` and `\r`, as the pipe reader does.
fn feed(progress: &mut UpdateProgress, stream: &[u8], rng: &mut XorShift) {
    let mut buffer = Vec::new();
    let mut reported = 0;
    let mut rest = stream;
    while !rest.is_empty() {
        let (chunk, tail) = rest.split_at(1 + rng.below(rest.len().min(64)));
        rest = tail;
        let scanned = buffer.len();
        buffer.extend_from_slice(chunk);
        for end in scanned..buffer.len() {
            if matches!(buffer[end], b'\n' | b'\r') {
                progress.observe(&String::from_utf8_lossy(&buffer[reported..end]));
                reported = end + 1;
            }
        }
    }
}

fn draw(progress: &UpdateProgress, width: u16, height: u16) {
    let mut state = UpdatePromptState::new(
        "3.1.2",
        "3.1.3",
        UpdatePromptMode::Startup,
        UpdateSource::Uv,
    );
    state.updating = true;
    let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
    vibe_rs::update_prompt::draw(&mut terminal, &state, &mut PetitChat::default(), progress);
}

#[test]
fn random_chunked_output_never_panics() {
    let mut rng = XorShift(0x9e37_79b9_7f4a_7c15);
    let offers = [UpdateSource::Uv, UpdateSource::Brew, UpdateSource::Pypi];
    for round in 0..300 {
        let mut progress = UpdateProgress::for_offer(offers[round % offers.len()]);
        for command in COMMANDS {
            progress.start(command);
            let stream: Vec<u8> = (0..rng.below(40))
                .flat_map(|_| FRAGMENTS[rng.below(FRAGMENTS.len())].iter().copied())
                .collect();
            feed(&mut progress, &stream, &mut rng);
            progress.finish(rng.below(2) == 0);
            draw(
                &progress,
                1 + rng.below(40) as u16,
                1 + rng.below(20) as u16,
            );
        }
    }
}
