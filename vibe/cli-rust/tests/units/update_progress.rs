//! The upgrade steps read from uv and brew output lines.

use vibe_rs::update_notifier::gateway::UpdateSource;
use vibe_rs::update_notifier::progress::{UpdateProgress, UpdateStep, MAX_OBSERVED_LINE};

fn steps(progress: &mut UpdateProgress, lines: &[&str]) -> Vec<UpdateStep> {
    lines
        .iter()
        .map(|line| {
            progress.observe(line);
            progress.step
        })
        .collect()
}

#[test]
fn uv_tool_upgrade_walks_its_downloads_then_done() {
    // `uv tool upgrade` 0.5 to 0.13 output: only large wheels are announced before the summary.
    let mut progress = UpdateProgress::default();
    assert_eq!(
        steps(
            &mut progress,
            &[
                "Downloading pydantic-core (1.9MiB)",
                " Downloaded pydantic-core",
                "Updated mistral-vibe v3.1.2 -> v3.1.3",
                " - mistral-vibe==3.1.2",
                " + mistral-vibe==3.1.3",
                "Installed 2 executables: vibe, vibe-acp",
            ]
        ),
        [
            UpdateStep::Download,
            UpdateStep::Download,
            UpdateStep::Done,
            UpdateStep::Done,
            UpdateStep::Done,
            UpdateStep::Done,
        ]
    );
}

#[test]
fn brew_classic_output_walks_every_step() {
    let mut progress = UpdateProgress::default();
    assert_eq!(
        steps(
            &mut progress,
            &[
                "==> Upgrading 1 outdated package:",
                "==> Fetching mistral-vibe",
                "==> Upgrading mistral-vibe",
                "==> Pouring mistral-vibe--3.1.3.arm64_sequoia.bottle.tar.gz",
                "🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB",
            ]
        ),
        [
            UpdateStep::Resolve,
            UpdateStep::Download,
            UpdateStep::Install,
            UpdateStep::Install,
            UpdateStep::Done,
        ]
    );
}

#[test]
fn brew_concurrent_downloads_and_a_dependency_summary_are_not_done() {
    let mut progress = UpdateProgress::default();
    assert_eq!(
        steps(
            &mut progress,
            &[
                "==> Fetching downloads for: mistral-vibe",
                "✔︎ Bottle mistral-vibe (3.1.3)",
                "==> Installing mistral-vibe dependency: python@3.13",
                "🍺  /opt/homebrew/Cellar/python@3.13/3.13.5: 3,000 files",
            ]
        ),
        [
            UpdateStep::Download,
            UpdateStep::Download,
            UpdateStep::Install,
            UpdateStep::Install,
        ]
    );
}

#[test]
fn brews_summary_without_emoji_or_with_a_custom_badge_is_done() {
    for summary in [
        "/home/linuxbrew/.linuxbrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB",
        "🚀  /usr/local/Cellar/mistral-vibe/3.1.3: 120 files, 80MB",
    ] {
        let mut progress = UpdateProgress::default();
        progress.observe(summary);
        assert_eq!(progress.step, UpdateStep::Done, "{summary}");
    }
}

#[test]
fn colored_lines_still_advance_and_show_plain() {
    let mut progress = UpdateProgress::default();
    progress.observe("\x1b[34m==>\x1b[0m \x1b[1mPouring mistral-vibe--3.1.3.bottle.tar.gz\x1b[0m");
    assert_eq!(progress.step, UpdateStep::Install);
    assert_eq!(
        progress.log.back().map(String::as_str),
        Some("Pouring mistral-vibe--3.1.3.bottle.tar.gz")
    );
}

#[test]
fn an_unknown_line_still_shows_without_moving_the_step() {
    let mut progress = UpdateProgress::default();
    progress.observe("Downloading pydantic-core (1.9MiB)");
    assert!(progress.observe("warning: something new"));
    assert_eq!(progress.step, UpdateStep::Download);
    assert_eq!(
        progress.log.back().map(String::as_str),
        Some("warning: something new")
    );
    assert!(!progress.observe("   "));
}

#[test]
fn a_brew_install_shows_after_uv_fails_first() {
    let mut progress = UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("error: `mistral-vibe` is not installed");
    assert!(progress.start("brew upgrade mistral-vibe"));
    assert_eq!(
        progress.log.back().map(String::as_str),
        Some("$ brew upgrade mistral-vibe")
    );
    progress.observe("==> Fetching mistral-vibe");
    assert_eq!(progress.step, UpdateStep::Download);
}

#[test]
fn a_pypi_offer_hides_brew_failing_after_uv_upgraded() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Pypi);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    assert!(!progress.start("brew upgrade mistral-vibe"));
    assert!(!progress.observe("==> Downloading https://formulae.brew.sh/api/formula.jws.json"));
    assert!(!progress.observe("Error: No such keg: /opt/homebrew/Cellar/mistral-vibe/3.1.2"));
    assert_eq!(progress.step, UpdateStep::Done);
    assert_eq!(
        progress.log.back().map(String::as_str),
        Some("Updated mistral-vibe v3.1.2 -> v3.1.3")
    );
}

#[test]
fn a_brew_offer_shows_brew_after_a_leftover_uv_install_upgraded() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Brew);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    assert!(progress.start("brew upgrade mistral-vibe"));
    assert_eq!(progress.step, UpdateStep::Resolve);
    assert_eq!(
        steps(
            &mut progress,
            &[
                "==> Fetching mistral-vibe",
                "==> Pouring mistral-vibe--3.1.3.bottle.tar.gz",
                "🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB",
            ]
        ),
        [UpdateStep::Download, UpdateStep::Install, UpdateStep::Done]
    );
}

#[test]
fn a_uv_offer_hides_a_leftover_brew_install_failing_after_it_fetched() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Uv);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    assert!(!progress.start("brew upgrade mistral-vibe"));
    assert!(!progress.observe("==> Fetching mistral-vibe"));
    assert!(!progress.observe("Error: The `brew link` step did not complete successfully"));
    assert_eq!(progress.step, UpdateStep::Done);
    assert_eq!(
        progress.log.back().map(String::as_str),
        Some("Updated mistral-vibe v3.1.2 -> v3.1.3")
    );
}

#[test]
fn a_uv_offer_hides_a_leftover_brew_install_after_uv_failed() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Uv);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("error: Failed to fetch: `https://pypi.org/simple/mistral-vibe/`");
    assert!(!progress.start("brew upgrade mistral-vibe"));
    assert!(!progress.observe("==> Pouring mistral-vibe--3.1.3.bottle.tar.gz"));
    assert!(!progress.observe("🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB"));
    assert_eq!(progress.step, UpdateStep::Resolve);
    assert!(progress
        .log
        .back()
        .is_some_and(|line| line.starts_with("error: Failed to fetch")));
}

#[test]
fn the_log_keeps_the_latest_lines_in_order() {
    let mut progress = UpdateProgress::default();
    progress.start("uv tool upgrade mistral-vibe");
    for n in 1..=5 {
        progress.observe(&format!("line {n}"));
    }
    assert_eq!(
        Vec::from(progress.log.clone()),
        ["line 2", "line 3", "line 4", "line 5"]
    );
}

#[test]
fn a_brew_link_failure_after_the_summary_drops_the_check() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Brew);
    progress.start("brew upgrade mistral-vibe");
    progress.observe("🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB");
    progress.observe("Error: The `brew link` step did not complete successfully");
    assert_eq!(progress.step, UpdateStep::Done);
    assert!(progress.finish(false));
    assert_eq!(progress.step, UpdateStep::Install);
}

#[test]
fn uv_exiting_non_zero_after_its_updated_line_drops_the_check() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Uv);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    assert!(progress.finish(false));
    assert_eq!(progress.step, UpdateStep::Install);
}

#[test]
fn a_successful_exit_or_a_hidden_failure_keeps_the_check() {
    let mut progress = UpdateProgress::for_offer(UpdateSource::Uv);
    progress.start("uv tool upgrade mistral-vibe");
    progress.observe("Updated mistral-vibe v3.1.2 -> v3.1.3");
    assert!(!progress.finish(true));
    progress.start("brew upgrade mistral-vibe");
    progress.observe("🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 120 files, 80MB");
    assert!(!progress.finish(false));
    assert_eq!(progress.step, UpdateStep::Done);
}

#[test]
fn only_brews_install_summary_of_mistral_vibe_is_done() {
    for line in [
        "Removing: /opt/homebrew/Cellar/mistral-vibe/3.1.2... (120 files, 80MB)",
        "Error: /opt/homebrew/Cellar/mistral-vibe/3.1.3/bin: 2 conflicting files",
        "/opt/homebrew/Cellar/mistral-vibe/: 120 files",
        "Warning: /opt/homebrew/Cellar/mistral-vibe/3.1.3: some files were not linked",
    ] {
        let mut progress = UpdateProgress::default();
        progress.observe(line);
        assert_ne!(progress.step, UpdateStep::Done, "{line}");
    }
    let mut progress = UpdateProgress::default();
    progress.observe("🍺  /opt/homebrew/Cellar/mistral-vibe/3.1.3: 1,204 files, 80MB");
    assert_eq!(progress.step, UpdateStep::Done);
}

#[test]
fn an_overlong_line_is_skipped() {
    let mut progress = UpdateProgress::default();
    let line = format!(
        "Updated mistral-vibe {}",
        "\u{9d}".repeat(MAX_OBSERVED_LINE)
    );
    assert!(!progress.observe(&line));
    assert_eq!(progress.step, UpdateStep::Resolve);
    assert!(progress.log.is_empty());
}
