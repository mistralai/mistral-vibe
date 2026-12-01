//! The animated braille cat: one round per start or click, or looped as a spinner.

#[cfg(test)]
mod tests;

use std::collections::HashSet;
use std::sync::OnceLock;
use std::time::Duration;

use crate::ui::braille_renderer;

const FRAMES: &str = include_str!("petit_chat/frames.data");

const WIDTH: i16 = 22;
const HEIGHT: i16 = 12;
const LECHONK_WIDTH: i16 = 26;
const LECHONK_HEIGHT: i16 = 12;
pub const FRAME_INTERVAL: Duration = Duration::from_millis(160);

/// Which cat sprite to animate.
#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub enum CatVariant {
    /// The classic petit chat (22×12).
    #[default]
    LeChat,
    /// The chonkier pixilart cat (26×12), shown for Mistral Large / ml4 models.
    LeChonk,
}

impl CatVariant {
    /// Pick the variant from a model display name or alias.
    /// "ml4", "mistral large" (or any "mistral-large-*" API alias),
    /// "le-chaton-fat", "le-gros-chaton", "le-chonk" → LeChonk.
    /// Anything else → LeChat.
    pub fn from_model(model: &str) -> Self {
        let lower = model.to_lowercase();
        // Normalize hyphens to spaces so "mistral large" catches both
        // "Mistral Large" and "mistral-large-latest" / "mistral-large-4" etc.
        let normalized = lower.replace('-', " ");
        if normalized.contains("ml4")
            || normalized.contains("mistral large")
            || lower.contains("le-chaton-fat")
            || lower.contains("le-gros-chaton")
            || lower.contains("le-chonk")
        {
            CatVariant::LeChonk
        } else {
            CatVariant::LeChat
        }
    }

    /// This variant's `frames.data` block, parsed on first use and found by header name.
    fn frames(self) -> &'static Frames {
        static ALL: OnceLock<Vec<(&str, Frames)>> = OnceLock::new();
        let name = match self {
            CatVariant::LeChat => "LeChat",
            CatVariant::LeChonk => "LeChonk",
        };
        let all = ALL.get_or_init(|| parse(FRAMES));
        let (_, frames) = all
            .iter()
            .find(|(header, _)| *header == name)
            .expect("block");
        frames
    }

    fn width(&self) -> i16 {
        match self {
            CatVariant::LeChat => WIDTH,
            CatVariant::LeChonk => LECHONK_WIDTH,
        }
    }

    fn height(&self) -> i16 {
        match self {
            CatVariant::LeChat => HEIGHT,
            CatVariant::LeChonk => LECHONK_HEIGHT,
        }
    }
}

/// The animated cat state: one round plays from the starting pose back to it.
pub struct PetitChat {
    dots: HashSet<(i16, i16)>,
    transition_index: usize,
    /// Whether a round is playing; a finished round rests until restarted.
    animating: bool,
    variant: CatVariant,
}

impl Default for PetitChat {
    fn default() -> Self {
        Self::at_start(CatVariant::LeChat)
    }
}

impl PetitChat {
    /// Switch to a different cat variant, replaying its round.
    pub fn set_variant(&mut self, variant: CatVariant) {
        if self.variant == variant {
            return;
        }
        *self = Self::at_start(variant);
    }

    /// Replay a full round, e.g. on a click; one already playing is left to finish.
    pub fn restart(&mut self) {
        self.animating = true;
    }

    /// Advance one frame; a rest skips the tick. Returns whether the dots changed.
    pub fn tick(&mut self) -> bool {
        if !self.animating {
            return false;
        }
        let transitions = &self.variant.frames().transitions;
        let transition = &transitions[self.transition_index];
        let mut changed = false;
        for dot in &transition.remove {
            changed |= self.dots.remove(dot);
        }
        for &dot in &transition.add {
            changed |= self.dots.insert(dot);
        }
        self.transition_index = (self.transition_index + 1) % transitions.len();
        self.animating = self.transition_index != 0;
        changed
    }

    /// Advance one frame, looping rounds endlessly.
    pub fn spin(&mut self) -> bool {
        self.restart();
        self.tick()
    }

    /// The current frame as a braille grid (`\n`-joined rows).
    pub fn render(&self) -> String {
        braille_renderer::render_braille(&self.dots, self.variant.width(), self.variant.height())
    }

    /// The cat set to `variant`'s starting pose, with its round ready to play.
    fn at_start(variant: CatVariant) -> Self {
        let mut dots = HashSet::new();
        for (y, row) in variant.frames().rows.iter().enumerate() {
            for &x in row {
                dots.insert((x, y as i16));
            }
        }
        Self {
            dots,
            transition_index: 0,
            animating: true,
            variant,
        }
    }
}

/// One animation step: the dots to clear, then the dots to set.
struct Transition {
    remove: Vec<(i16, i16)>,
    add: Vec<(i16, i16)>,
}

/// A variant's starting pose (x values per row y) and its round of steps.
#[derive(Default)]
struct Frames {
    rows: Vec<Vec<i16>>,
    transitions: Vec<Transition>,
}

/// `# Name` blocks: x per row (blank = empty row), then `remove | add # label` steps (lone `|` = empty).
fn parse(data: &str) -> Vec<(&str, Frames)> {
    let mut all: Vec<(&str, Frames)> = Vec::new();
    for line in data.lines() {
        if let Some(name) = line.strip_prefix('#') {
            all.push((name.trim(), Frames::default()));
            continue;
        }
        let (_, frames) = all.last_mut().expect("frames.data starts with a # header");
        match line.split_once('|') {
            Some((remove, add)) => frames.transitions.push(Transition {
                remove: dots(remove),
                add: dots(add.split_once('#').map_or(add, |(add, _label)| add)),
            }),
            None => frames
                .rows
                .push(line.split_whitespace().map(number).collect()),
        }
    }
    all
}

fn dots(list: &str) -> Vec<(i16, i16)> {
    let dot = |d: &str| d.split_once(',').map(|(x, y)| (number(x), number(y)));
    list.split_whitespace()
        .map(|d| dot(d).expect("x,y dot"))
        .collect()
}

fn number(text: &str) -> i16 {
    text.parse().expect("frames.data number")
}
