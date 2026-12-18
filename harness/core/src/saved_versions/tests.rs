use std::io::Cursor;

use super::{SavedVersions, saved_versions};

const NEWEST_STATE: u64 = 7;

fn newer_checkpoint() -> u64 {
    // Above any version a build restores, whatever its number is now.
    1 << 40
}

fn verdict(document: &[u8]) -> SavedVersions {
    saved_versions(Cursor::new(document), NEWEST_STATE)
}

/// The checkpoint text of a session: JSON, whose `checkpoint_version` is `version` as raw JSON.
fn checkpoint(version: &str) -> String {
    format!(
        r#"{{"checkpoint_version":{version},"context":{{"messages":[{{"text":"a \"quoted\" {{brace}} é\n"}}]}}}}"#
    )
}

fn quoted(text: &str) -> String {
    serde_json::to_string(text).unwrap()
}

fn journal(state_version: &str, checkpoint_text: &str) -> String {
    format!(
        r#"{{"state_version":{state_version},"session_id":"s","config":{{"a":["}}"]}},"core_checkpoint":{},"terminal_turns":[]}}"#,
        quoted(checkpoint_text)
    )
}

#[test]
fn a_journal_of_this_build_is_not_newer() {
    let current = journal(&NEWEST_STATE.to_string(), &checkpoint("1"));

    assert_eq!(verdict(current.as_bytes()), SavedVersions::NotNewer);
}

#[test]
fn a_newer_state_version_is_found_wherever_it_sits() {
    let first = journal(&(NEWEST_STATE + 1).to_string(), &checkpoint("1"));
    let last = format!(
        "{},\"state_version\":{}}}",
        &journal("1", &checkpoint("1"))[..journal("1", &checkpoint("1")).len() - 1],
        NEWEST_STATE + 1
    );

    assert_eq!(
        verdict(first.as_bytes()),
        SavedVersions::NewerState(NEWEST_STATE + 1)
    );
    assert_eq!(
        verdict(last.as_bytes()),
        SavedVersions::NewerState(NEWEST_STATE + 1)
    );
}

#[test]
fn a_newer_checkpoint_version_is_found_wherever_it_sits_in_the_checkpoint() {
    let first = journal("1", &checkpoint(&newer_checkpoint().to_string()));
    let last = journal(
        "1",
        &format!(
            r#"{{"context":{{"messages":[{{"text":"x"}}]}},"checkpoint_version":{}}}"#,
            newer_checkpoint()
        ),
    );

    assert_eq!(
        verdict(first.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
    assert_eq!(
        verdict(last.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
}

#[test]
fn versions_that_are_not_newer_whole_numbers_are_not_newer() {
    let cases = [
        journal("-1", &checkpoint("1")),
        journal("\"9\"", &checkpoint("1")),
        journal("null", &checkpoint("1")),
        journal("true", &checkpoint("1")),
        journal("[9]", &checkpoint("1")),
        journal("{\"a\":9}", &checkpoint("1")),
        journal("1", &checkpoint("0")),
        journal("1", &checkpoint("\"99\"")),
        journal("1", &checkpoint("18446744073709551616")),
        journal("1", &checkpoint("-1")),
        journal("1", &checkpoint("99.0")),
        journal("1", "not json"),
        r#"{"state_version":1,"config":{}}"#.to_string(),
        r#"{"state_version":1,"core_checkpoint":{"checkpoint_version":99}}"#.to_string(),
        r#"{"state_version":1,"core_checkpoint":null}"#.to_string(),
        "{}".to_string(),
    ];

    for case in cases {
        assert_eq!(verdict(case.as_bytes()), SavedVersions::NotNewer, "{case}");
    }
}

#[test]
fn a_checkpoint_read_as_a_list_is_read_as_the_checkpoint_probe_reads_it() {
    // The probe reads a list as the fields of a struct, so a list of one number is a version.
    let list = journal("1", &format!("[{}]", newer_checkpoint()));

    assert_eq!(
        verdict(list.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
}

#[test]
fn the_last_of_a_repeated_field_decides() {
    let newer_state_last = format!(
        r#"{{"state_version":1,"state_version":{}}}"#,
        NEWEST_STATE + 1
    );
    let newer_state_first = format!(
        r#"{{"state_version":{},"state_version":1}}"#,
        NEWEST_STATE + 1
    );
    let newer_checkpoint_last = format!(
        r#"{{"core_checkpoint":{},"core_checkpoint":{}}}"#,
        quoted(&checkpoint("1")),
        quoted(&checkpoint(&newer_checkpoint().to_string()))
    );
    let newer_checkpoint_first = format!(
        r#"{{"core_checkpoint":{},"core_checkpoint":{}}}"#,
        quoted(&checkpoint(&newer_checkpoint().to_string())),
        quoted(&checkpoint("1"))
    );

    assert_eq!(
        verdict(newer_state_last.as_bytes()),
        SavedVersions::NewerState(NEWEST_STATE + 1)
    );
    assert_eq!(
        verdict(newer_state_first.as_bytes()),
        SavedVersions::NotNewer
    );
    assert_eq!(
        verdict(newer_checkpoint_last.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
    assert_eq!(
        verdict(newer_checkpoint_first.as_bytes()),
        SavedVersions::NotNewer
    );
}

#[test]
fn a_key_is_read_as_the_json_reader_decodes_it() {
    let checkpoint_text = quoted(&checkpoint(&newer_checkpoint().to_string()));
    let escaped_key = format!(r#"{{"core\u005fcheckpoint":{checkpoint_text}}}"#);

    assert_eq!(
        verdict(escaped_key.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
}

#[test]
fn a_checkpoint_is_decoded_whatever_its_escapes_and_white_space() {
    // The checkpoint's text holds white space between its tokens, an escaped quote, an escaped
    // backslash, a unicode escape of its own, and two characters that the document then writes
    // as unicode escapes, one as a surrogate pair.
    let inner = format!(
        "{{\t\n\r\"context\":\"é😀\\\\ \\u00e9 \\/\",\"checkpoint_version\":{}}}",
        newer_checkpoint()
    );
    let escaped = journal("1", &inner)
        .replace('é', "\\u00e9")
        .replace('😀', "\\ud83d\\ude00");

    assert_eq!(
        verdict(escaped.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
}

#[test]
fn a_document_the_reader_does_not_accept_is_undecided() {
    let nested = format!(
        r#"{{"config":{}{},"state_version":{}}}"#,
        "[".repeat(10_000),
        "]".repeat(10_000),
        NEWEST_STATE + 1
    );
    let cases: Vec<Vec<u8>> = vec![
        b"[1, 2]".to_vec(),
        b"null".to_vec(),
        b"{not json".to_vec(),
        b"".to_vec(),
        b"{\"state_version\":9} trailing".to_vec(),
        format!(
            r#"{{"state_version":{},"x":{}}}"#,
            NEWEST_STATE + 1,
            "9".repeat(1001)
        )
        .into_bytes(),
        format!(
            r#"{{"state_version":{},"x":1.{}}}"#,
            NEWEST_STATE + 1,
            "9".repeat(1001)
        )
        .into_bytes(),
        format!(r#"{{"state_version":{}.0}}"#, NEWEST_STATE + 1).into_bytes(),
        br#"{"state_version":99999999999999999999}"#.to_vec(),
        br#"{"state_version":NaN}"#.to_vec(),
        nested.into_bytes(),
        b"{\"sess\xff_id\":1,\"state_version\":9}".to_vec(),
        format!(
            r#"{{"core_checkpoint":"\ud800","state_version":{}}}"#,
            NEWEST_STATE + 1
        )
        .into_bytes(),
        journal(&(NEWEST_STATE + 1).to_string(), &checkpoint("1")).as_bytes()[..40].to_vec(),
    ];

    for case in cases {
        assert_eq!(
            verdict(&case),
            SavedVersions::Undecided,
            "{}",
            String::from_utf8_lossy(&case)
        );
    }
}

#[test]
fn a_large_checkpoint_is_read_without_a_copy_of_it() {
    // Prepare: a 24 MiB checkpoint, its newer version after the text.
    let text = "x".repeat(24 * 1024 * 1024);
    let checkpoint_text = format!(
        r#"{{"context":"{text}\\n","checkpoint_version":{}}}"#,
        newer_checkpoint()
    );
    let large = journal("1", &checkpoint_text);

    assert_eq!(
        verdict(large.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
}

#[test]
fn long_strings_of_every_kind_are_passed_over_wherever_they_sit() {
    let kinds = [
        "x".repeat(5000),
        "é".repeat(5000),
        "€".repeat(5000),
        "😀".repeat(5000),
        "a\\n\\u00e9\\ud83d\\ude00\\\\\\\"".repeat(2000),
        "é".repeat(1023) + "😀",
        "x".repeat(1024),
        "x".repeat(1025),
    ];

    for text in kinds {
        let config = format!(r#"{{"s":"{text}","t":["{text}"]}}"#);
        let document = format!(
            r#"{{"{text}":"k","config":{config},"state_version":1,"core_checkpoint":{},"after":"{text}"}}"#,
            quoted(&format!(
                r#"{{"context":"{}","checkpoint_version":{},"more":["{}"]}}"#,
                text.replace('\\', "\\\\").replace('"', "\\\""),
                newer_checkpoint(),
                "é".repeat(3000)
            ))
        );

        assert_eq!(
            verdict(document.as_bytes()),
            SavedVersions::NewerCheckpoint(newer_checkpoint()),
            "{}",
            &text[..text.len().min(40)]
        );
    }
}

/// A source that fails once it has given `budget` bytes.
struct FailsAfter {
    inner: Cursor<Vec<u8>>,
    budget: usize,
}

impl std::io::Read for FailsAfter {
    fn read(&mut self, out: &mut [u8]) -> std::io::Result<usize> {
        if self.budget == 0 {
            return Err(std::io::ErrorKind::Other.into());
        }
        let room = out.len().min(self.budget);
        let read = self.inner.read(&mut out[..room])?;
        self.budget -= read;
        Ok(read)
    }
}

impl std::io::Seek for FailsAfter {
    fn seek(&mut self, to: std::io::SeekFrom) -> std::io::Result<u64> {
        self.inner.seek(to)
    }
}

#[test]
fn a_read_that_fails_in_the_white_space_after_a_checkpoint_is_undecided() {
    let text = format!(
        r#"{{"checkpoint_version":{},"context":[]}}{}"#,
        newer_checkpoint(),
        " ".repeat(3_000_000)
    );
    let document = journal("7", &text);
    let whole = document.len();
    assert_eq!(
        verdict(document.as_bytes()),
        SavedVersions::NewerCheckpoint(newer_checkpoint())
    );
    // The first pass reads the document; the second fails in the white space of the checkpoint.
    for budget in [whole + 200_000, whole + 1_000_000, whole + 2_500_000] {
        let source = FailsAfter {
            inner: Cursor::new(document.clone().into_bytes()),
            budget,
        };
        assert_eq!(
            saved_versions(source, NEWEST_STATE),
            SavedVersions::Undecided,
            "budget {budget}"
        );
    }
}
