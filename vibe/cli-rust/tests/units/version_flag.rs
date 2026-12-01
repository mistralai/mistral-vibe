//! `-v`/`--version` flag: prints `vibe <version>` and exits.

use clap::error::ErrorKind;
use clap::Parser;
use vibe_rs::cli::Cli;

#[test]
fn version_flags_display_the_version_before_unknown_args() {
    for (case, args) in [
        ("-v", &["-v"][..]),
        ("--version --bogus", &["--version", "--bogus"]),
    ] {
        let err = Cli::try_parse_from([&["vibe-rs"][..], args].concat()).unwrap_err();
        assert_eq!(err.kind(), ErrorKind::DisplayVersion, "{case}");
    }
}

#[test]
fn version_output_format() {
    let err = Cli::try_parse_from(["vibe-rs", "--version"]).unwrap_err();
    let rendered = err.to_string();
    assert_eq!(rendered, format!("vibe {}\n", env!("CARGO_PKG_VERSION")));
}
