# crossterm 0.29.0, patched for Vibe

The crates.io package `crossterm` 0.29.0, extracted unchanged (its sha256, `d8b9f2e4c67f833b660cdb0a3523065869fb35570177239812ed4c905aeff87b`, is the checksum the registry publishes), then patched below. `Cargo.toml` at the crate root uses it through `[patch.crates-io]`, so ratatui gets the same copy, and pins crossterm to `=0.29.0` so a later 0.29.x cannot bypass it.

## Patches

- `src/event/source/unix/tty.rs`: round waits up to whole milliseconds so [filedescriptor 0.8.3](https://docs.rs/filedescriptor/0.8.3/src/filedescriptor/unix.rs.html#446-452) cannot truncate a positive remainder to a busy poll. macOS uses `select` with microseconds instead. [Upstream reader](https://github.com/crossterm-rs/crossterm/blob/36d95b26a26e64b0f8c12edfe11f410a6d56a812/src/event/source/unix/tty.rs#L126-L131), [report](https://github.com/mistralai/mistral-vibe/issues/2084).
- `src/event/sys/unix/parse.rs`: decode xterm modifyOtherKeys keys, `CSI 27 ; modifiers ; codepoint ~`, as the matching `CSI codepoint ; modifiers u` key, with xterm's Meta bit mapped to crossterm's. tmux sends that form for Shift+Enter in its default `extended-keys-format xterm`; upstream 0.29.0 drops the whole sequence. Taken from openai-oss-forks/crossterm `b138e8ae0c` and `741b262aaa`, with their tests. Upstream: crossterm-rs/crossterm#1180, PRs #1178 and #1182.
- `src/terminal/sys/unix.rs`: `terminal::size()` returns the `TIOCGWINSZ` error instead of falling back to `tput cols`/`tput lines`. On a hung-up terminal the fallback ran two processes per frame, and once the hangup's SIGHUP killed them it reported a stale errno (EINTR, ENOENT, EAGAIN, ENOSYS) in place of EIO. Upstream: crossterm-rs/crossterm#422, PR #1136.
- `.gitignore`: drop `**/Cargo.lock`, so the release sync's `git add` keeps the package's `Cargo.lock` in the public tree.
- `Cargo.toml`: `[lints.rust] warnings = "allow"`, the silence a registry dependency gets, so upstream's own warnings stay out of Vibe's build.

## Changing it

Keep every other file byte-identical to the package, line endings included (most sources are CRLF; `cli-rust/.gitattributes` turns off line-ending conversion under `vendor/`). List each patch above, with its reason and upstream reference: `vibe/tests/test_vendored_sources.py` fails when a file differs from `UPSTREAM.sha256` (the sha256 of every file in the package) without being listed, or a listed patch matches upstream again. Regenerate `UPSTREAM.sha256` only when moving to another upstream release, from the extracted `.crate`: `find . -type f | sed 's|^\./||' | LC_ALL=C sort | while read f; do shasum -a 256 "$f"; done`. Run crossterm's parser tests with `cargo test --manifest-path vendor/crossterm/Cargo.toml --target-dir /tmp/crossterm-target --lib event::sys::unix::parse`.

Delete this directory, the `[patch.crates-io]` entry and the pin once a crossterm release carries every patch listed here.
