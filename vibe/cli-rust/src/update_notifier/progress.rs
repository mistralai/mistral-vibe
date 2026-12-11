//! Upgrade progress read from the package managers' output lines.

use std::collections::VecDeque;

use super::gateway::UpdateSource;
use super::update::{command_source, PROJECT_PACKAGE};
use crate::utils::clean::clean_output;

/// How many output lines the dialog's log keeps.
pub const LOG_LINES: usize = 4;
/// Longer lines skip the progress: cleaning one is quadratic on unterminated control sequences.
pub const MAX_OBSERVED_LINE: usize = 4096;

/// The upgrade's steps, in order.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub enum UpdateStep {
    #[default]
    Resolve,
    Download,
    Install,
    Done,
}

/// The furthest step a command reached and its latest output lines, as the dialog shows them.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct UpdateProgress {
    pub step: UpdateStep,
    pub log: VecDeque<String>,
    command_step: UpdateStep,
    /// The offer's manager, whose command always shows; `None` and `Pypi` own no command.
    offer: Option<UpdateSource>,
    /// The offer's own command has started, so another manager's command no longer shows.
    own_started: bool,
    /// The running command never shows: another manager's, after the offer's own.
    hidden: bool,
}

impl UpdateProgress {
    /// Progress for an offer from `source`, whose own command always shows.
    pub fn for_offer(source: UpdateSource) -> Self {
        Self {
            offer: Some(source),
            ..Self::default()
        }
    }

    /// A command starts over at the first step, logged, unless it is another manager's after the offer's own, or an earlier command got further.
    pub fn start(&mut self, command: &str) -> bool {
        self.command_step = UpdateStep::Resolve;
        let own = self.offer == Some(command_source(command));
        let managed = matches!(self.offer, Some(UpdateSource::Uv | UpdateSource::Brew));
        self.hidden = managed && !own && self.own_started;
        self.own_started |= own;
        if self.hidden || (!own && self.step > UpdateStep::Resolve) {
            return false;
        }
        self.step = UpdateStep::Resolve;
        self.push(format!("$ {command}"));
        true
    }

    /// Any line of the leading command shows; a command behind it, such as brew failing after uv upgraded on a uv offer, stays hidden.
    pub fn observe(&mut self, line: &str) -> bool {
        if line.len() > MAX_OBSERVED_LINE {
            return false;
        }
        let line = clean_output(line);
        let line = line.trim();
        if line.is_empty() {
            return false;
        }
        if let Some(step) = step_of(line) {
            self.command_step = self.command_step.max(step);
        }
        if self.hidden || self.command_step < self.step {
            return false;
        }
        self.step = self.command_step;
        self.push(line.trim_start_matches("==> ").to_owned());
        true
    }

    /// A leading command that exits non-zero leaves `Done`, so a failure never shows a check mark.
    pub fn finish(&mut self, succeeded: bool) -> bool {
        let failed_done = !succeeded && !self.hidden && self.command_step == UpdateStep::Done;
        if failed_done {
            self.command_step = UpdateStep::Install;
            self.step = self.step.min(UpdateStep::Install);
        }
        failed_done
    }

    fn push(&mut self, line: String) {
        if self.log.len() == LOG_LINES {
            self.log.pop_front();
        }
        self.log.push_back(line);
    }
}

/// The step a uv or brew line announces, across their versions and output settings; `uv tool upgrade` prints only its large downloads before its summary.
fn step_of(line: &str) -> Option<UpdateStep> {
    if is_brew_summary(line) {
        return Some(UpdateStep::Done);
    }
    if let Some(header) = line.strip_prefix("==> ") {
        return brew_step(header);
    }
    // brew 4.5+ lists each finished download as `✔︎ Bottle mistral-vibe (3.1.3)`.
    if line.starts_with('✔') {
        return Some(UpdateStep::Download);
    }
    let mut words = line.split_whitespace();
    match (words.next()?, words.next()) {
        ("Downloading" | "Downloaded", _) => Some(UpdateStep::Download),
        ("Updated", Some(PROJECT_PACKAGE)) => Some(UpdateStep::Done),
        _ => None,
    }
}

/// brew's `<prefix>/Cellar/mistral-vibe/<version>: N files, size` summary, whatever badge (or none) leads it; a dependency's names another keg.
fn is_brew_summary(line: &str) -> bool {
    let Some((_, keg)) = line.split_once(&format!("/Cellar/{PROJECT_PACKAGE}/")) else {
        return false;
    };
    let Some((version, summary)) = keg.split_once(": ") else {
        return false;
    };
    let mut words = summary.split_whitespace();
    let count = words.next().unwrap_or_default();
    !version.is_empty()
        && !version.contains(['/', ' '])
        && !count.is_empty()
        && count.chars().all(|c| c.is_ascii_digit() || c == ',')
        && words.next().is_some_and(|word| word.starts_with("file"))
}

/// A brew `==> ` header's step; `Upgrading 1 outdated package:` is a preamble.
fn brew_step(header: &str) -> Option<UpdateStep> {
    let mut words = header.split_whitespace();
    match (words.next()?, words.next()) {
        ("Fetching" | "Downloading", _) => Some(UpdateStep::Download),
        ("Upgrading", Some(PROJECT_PACKAGE)) | ("Pouring" | "Installing", _) => {
            Some(UpdateStep::Install)
        }
        _ => None,
    }
}
