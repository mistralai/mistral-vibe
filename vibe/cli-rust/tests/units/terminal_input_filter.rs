//! Terminal color reports never become composer key events.

use std::time::{Duration, Instant};

use crossterm::event::{Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers, MouseEventKind};
use vibe_rs::terminal_input_filter::TerminalInputFilter;

use crate::support::mouse;

fn key(character: char) -> Event {
    Event::Key(KeyEvent::new(KeyCode::Char(character), KeyModifiers::NONE))
}

fn modified(character: char, modifiers: KeyModifiers) -> Event {
    Event::Key(KeyEvent::new(KeyCode::Char(character), modifiers))
}

fn release(character: char, modifiers: KeyModifiers) -> Event {
    Event::Key(KeyEvent::new_with_kind(
        KeyCode::Char(character),
        modifiers,
        KeyEventKind::Release,
    ))
}

fn mouse_move() -> Event {
    Event::Mouse(mouse(MouseEventKind::Moved, 1, 1))
}

fn report_events(terminator: Event) -> Vec<Event> {
    let mut events = vec![modified(']', KeyModifiers::ALT)];
    events.extend("11;rgb:1e1e/1e1e/2e2e".chars().map(key));
    events.push(terminator);
    events
}

#[test]
fn drops_bell_terminated_color_report() {
    let mut filter = TerminalInputFilter::default();
    let output: Vec<_> = report_events(modified('g', KeyModifiers::CONTROL))
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();

    assert!(output.is_empty());
}

#[test]
fn drops_string_terminated_color_report_and_keeps_following_key() {
    let mut filter = TerminalInputFilter::default();
    let mut output: Vec<_> = report_events(modified('\\', KeyModifiers::ALT))
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();
    output.extend(filter.push(key('x')));

    assert_eq!(output, [key('x')]);
}

#[test]
fn palette_reports_stay_out_of_input_and_preserve_interleaved_events_and_following_keys() {
    let mut filter = TerminalInputFilter::default();
    for terminator in [
        modified('g', KeyModifiers::CONTROL),
        modified('\\', KeyModifiers::ALT),
    ] {
        let mut palette = vibe_rs::terminal_probe::Palette::default();
        let mut events = vec![modified(']', KeyModifiers::ALT)];
        events.extend("4;12;rgb:".chars().map(key));
        events.extend([
            mouse_move(),
            Event::FocusLost,
            release('b', KeyModifiers::NONE),
        ]);
        events.extend("ABAB/cccc/ffff".chars().map(key));
        events.extend([terminator, key('x')]);
        let output: Vec<_> = events
            .into_iter()
            .flat_map(|event| {
                filter.push_with_palette(event, |payload| {
                    palette.record_report(payload);
                })
            })
            .collect();
        assert_eq!(output, [mouse_move(), Event::FocusLost, key('x')]);
        assert_eq!(palette.color(12), Some([0xab, 0xcc, 0xff]));
    }
}

#[test]
fn malformed_palette_reports_drop_the_suffix_but_keep_surrounding_keys() {
    for rgb in ["ab/cd/efZtail", "1//3", "1/2", "12345/2/3"] {
        for terminator in [
            modified('g', KeyModifiers::CONTROL),
            modified('\\', KeyModifiers::ALT),
        ] {
            let mut filter = TerminalInputFilter::default();
            let events = [key('a'), modified(']', KeyModifiers::ALT)]
                .into_iter()
                .chain("4;12;rgb:".chars().chain(rgb.chars()).map(key))
                .chain([terminator, key('X')]);
            let output: Vec<_> = events
                .flat_map(|event| {
                    filter.push_with_palette(event, |_| panic!("published malformed rgb:{rgb}"))
                })
                .collect();
            assert_eq!(output, [key('a'), key('X')], "rgb:{rgb}");
        }
    }
}

#[test]
fn overlong_palette_report_stays_discarded_across_fragments() {
    let mut filter = TerminalInputFilter::default();
    let mut push = |event| filter.push_with_palette(event, |_| panic!("published overlong report"));
    assert!(push(modified(']', KeyModifiers::ALT)).is_empty());
    for event in "4;231;rgb:".chars().map(key) {
        assert!(push(event).is_empty());
    }
    for _ in 0..4096 {
        assert!(push(key('f')).is_empty());
    }
    assert_eq!(push(mouse_move()), [mouse_move()]);
    assert!(push(release('f', KeyModifiers::NONE)).is_empty());
    for event in "/0/a".chars().map(key) {
        assert!(push(event).is_empty());
    }
    assert!(push(modified('\\', KeyModifiers::ALT)).is_empty());
    assert_eq!(push(key('X')), [key('X')]);
}

#[test]
fn diverging_text_is_still_input_for_partial_palette_headers_and_osc11() {
    for prefix in ["4;12;rgb", "11;rgb:ff/00/"] {
        let mut filter = TerminalInputFilter::default();
        let events = [modified(']', KeyModifiers::ALT)]
            .into_iter()
            .chain(prefix.chars().map(key))
            .chain([key('Z'), key('X')]);
        let output: Vec<_> = events.flat_map(|event| filter.push(event)).collect();
        assert_eq!(output, [key('Z'), key('X')], "{prefix}");
    }
}

#[test]
fn real_key_interrupts_even_a_discarded_palette_report() {
    let mut filter = TerminalInputFilter::default();
    let down = Event::Key(KeyEvent::new(KeyCode::Down, KeyModifiers::NONE));
    let events = [modified(']', KeyModifiers::ALT)]
        .into_iter()
        .chain("4;1;rgb:zz".chars().map(key))
        .chain([down.clone(), key('X')]);
    let output: Vec<_> = events.flat_map(|event| filter.push(event)).collect();
    assert_eq!(output, [down, key('X')]);
}

#[test]
fn a_late_palette_reply_is_discarded_even_without_an_active_query() {
    let mut filter = TerminalInputFilter::default();
    assert!(filter
        .flush_expired(Instant::now() + Duration::from_secs(10))
        .is_empty());
    let mut events = vec![key('a'), modified(']', KeyModifiers::ALT)];
    events.extend("4;231;rgb:f/0/a".chars().map(key));
    events.extend([modified('g', KeyModifiers::CONTROL), key('b')]);
    let output: Vec<_> = events
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();
    assert_eq!(output, [key('a'), key('b')]);
}

#[test]
fn drops_the_report_start_when_the_sequence_is_not_a_color_report() {
    let mut filter = TerminalInputFilter::default();
    let start = modified(']', KeyModifiers::ALT);

    assert!(filter.push(start).is_empty());
    assert_eq!(filter.push(key('x')), [key('x')]);
}

#[test]
fn drops_a_non_ascii_color_candidate_and_keeps_the_diverging_key() {
    let mut filter = TerminalInputFilter::default();
    let mut events = vec![modified(']', KeyModifiers::ALT)];
    events.extend("1;rgb".chars().map(key));
    let diverging = key('é');
    events.push(diverging.clone());

    let output: Vec<_> = events
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();

    assert_eq!(output, [diverging]);
}

#[test]
fn drops_color_report_interleaved_with_releases_and_mouse() {
    let mut filter = TerminalInputFilter::default();
    let mut events = vec![
        modified(']', KeyModifiers::ALT),
        release(']', KeyModifiers::ALT),
        mouse_move(),
        Event::Resize(80, 24),
        Event::FocusLost,
        Event::FocusGained,
    ];
    events.extend(
        "11;rgb:1e1e/1e1e/2e2e"
            .chars()
            .flat_map(|character| [key(character), release(character, KeyModifiers::NONE)]),
    );
    events.push(modified('g', KeyModifiers::CONTROL));

    let output: Vec<_> = events
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();

    assert_eq!(
        output,
        [
            mouse_move(),
            Event::Resize(80, 24),
            Event::FocusLost,
            Event::FocusGained,
        ]
    );
}

#[test]
fn holds_the_match_across_noise_then_delivers_the_real_key() {
    let mut filter = TerminalInputFilter::default();
    let start = modified(']', KeyModifiers::ALT);

    assert!(filter.push(start).is_empty());
    assert!(filter.push(release(']', KeyModifiers::ALT)).is_empty());
    assert_eq!(filter.push(mouse_move()), [mouse_move()]);
    assert_eq!(filter.push(key('x')), [key('x')]);
}

#[test]
fn drops_an_incomplete_candidate_after_the_bound() {
    let mut filter = TerminalInputFilter::default();
    let start = modified(']', KeyModifiers::ALT);

    assert!(filter.push(start).is_empty());
    assert!(filter
        .flush_expired(Instant::now() + Duration::from_secs(1))
        .is_empty());
    // The filter is clean again: the next key passes straight through.
    assert_eq!(filter.push(key('x')), [key('x')]);
}

#[test]
fn delivers_a_user_key_that_interrupts_a_partial_report() {
    let mut filter = TerminalInputFilter::default();
    let down = Event::Key(KeyEvent::new(KeyCode::Down, KeyModifiers::NONE));

    let mut events = vec![modified(']', KeyModifiers::ALT)];
    events.extend("11;rgb:1e1e/1e1e/1e1e".chars().map(key));

    let output: Vec<_> = events
        .into_iter()
        .flat_map(|event| filter.push(event))
        .collect();
    assert!(output.is_empty());

    // The user presses Down mid-report: the report bytes are dropped, the
    // Down is delivered alone instead of joining a replayed junk batch.
    assert_eq!(filter.push(down.clone()), [down]);
    // And the stream is clean for the next key.
    assert_eq!(filter.push(key('x')), [key('x')]);
}
