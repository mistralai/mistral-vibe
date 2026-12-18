//! The versions a saved Runtime State holds, read from its bytes in bounded memory.
//!
//! The outer fields it reads (`state_version`, `core_checkpoint`) are the Python Runtime's journal
//! format, which this module mirrors on purpose and owns beside the Python binding that serves it,
//! not in `core/`: it takes bytes and gives a verdict, and does no I/O. What Core owns is the
//! checkpoint's own version, which it reads through `checkpoint_requires_newer_reader_from`.
//!
//! A Runtime saves its State as one JSON object with a `state_version` and, as a JSON string,
//! the Core checkpoint with its own `checkpoint_version`. The checkpoint is most of the file, so
//! the check reads the file twice and keeps neither it nor the checkpoint. The first pass reads
//! the whole document with the JSON reader the checkpoint probe uses, keeping only the last
//! `state_version` and the offset of the last `core_checkpoint`. The second decodes that string
//! as it reads it, into the probe `checkpoint_requires_newer_reader` runs on the whole string.
//! The verdict depends on no field order, and a document this reader does not accept is
//! `Undecided`, left to the caller's whole read.

use std::cell::{Cell, RefCell};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom};
use std::rc::Rc;

use serde::Deserialize;
use serde::de::{Deserializer as _, IgnoredAny, MapAccess, SeqAccess, Visitor};

use crate::core::checkpoint_requires_newer_reader_from;

/// What a saved Runtime State says about the versions this build reads.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum SavedVersions {
    /// Neither version is newer than what this build reads: this build's, an older one, or one
    /// of another type, all left to the full read.
    NotNewer,
    /// `state_version` is a whole number above the newest this build reads.
    NewerState(u64),
    /// The `checkpoint_version` of the checkpoint is above the one this build restores.
    NewerCheckpoint(u64),
    /// The bytes are not a document this check can decide on: not a JSON object, damaged,
    /// nested past the reader's limit, or a `state_version` it cannot tell from a float. The
    /// caller decides as it does for a value it reads whole.
    Undecided,
}

/// The versions of the saved Runtime State that `source` holds, a file or a slice. The newest
/// `state_version` this build reads is `newest_state_version`.
pub(crate) fn saved_versions<R: Read + Seek>(
    mut source: R,
    newest_state_version: u64,
) -> SavedVersions {
    let position = Rc::new(Cell::new(0));
    let elided = Rc::new(RefCell::new(Vec::new()));
    let lexer = Rc::new(RefCell::new(Lexer::default()));
    let seen = {
        let reduced = Elide::new(&mut source, lexer.clone(), Some(elided.clone()));
        let counted = Counting {
            inner: BufReader::with_capacity(BUFFER, reduced),
            position: position.clone(),
        };
        let mut document = serde_json::Deserializer::from_reader(counted);
        let Ok(seen) = document.deserialize_map(Document {
            position: position.clone(),
        }) else {
            return SavedVersions::Undecided;
        };
        if document.end().is_err() {
            return SavedVersions::Undecided;
        }
        seen
    };
    if !lexer.borrow().acceptable() {
        return SavedVersions::Undecided;
    }
    let state = match seen.state {
        StateVersion::Absent | StateVersion::NotWhole => None,
        StateVersion::Whole(version) => Some(version),
        StateVersion::Ambiguous => return SavedVersions::Undecided,
    };
    if let Some(version) = state.filter(|version| *version > newest_state_version) {
        return SavedVersions::NewerState(version);
    }
    let Some(reduced_offset) = seen.checkpoint else {
        return SavedVersions::NotNewer;
    };
    // The offset in the file: what the reader had taken of the reduced document, and the bytes of
    // the long strings before it that the reduced document left out.
    let left_out = elided
        .borrow()
        .iter()
        .take_while(|(reduced, _)| *reduced <= reduced_offset)
        .last()
        .map_or(0, |(_, left_out)| *left_out);
    match checkpoint_version_in(&mut source, reduced_offset + left_out) {
        Ok(Some(version)) => SavedVersions::NewerCheckpoint(version),
        Ok(None) => SavedVersions::NotNewer,
        Err(_) => SavedVersions::Undecided,
    }
}

/// The `checkpoint_version` of the checkpoint saved as the JSON string that starts after the
/// `core_checkpoint` key ending at `offset`, when it is newer than this build restores; `None`
/// when it is not a string, or the probe on its text says so. An error when the text is one the
/// check cannot decide on.
fn checkpoint_version_in<R: Read + Seek>(source: &mut R, offset: u64) -> io::Result<Option<u64>> {
    source.seek(SeekFrom::Start(offset))?;
    let mut reader = BufReader::with_capacity(BUFFER, source);
    if !skip_to_value(&mut reader)? {
        return Ok(None);
    }
    let text = BufReader::with_capacity(
        BUFFER,
        StringBody {
            reader: &mut reader,
            pending: [0; 4],
            pending_from: 0,
            pending_to: 0,
            done: false,
        },
    );
    let lexer = Rc::new(RefCell::new(Lexer::default()));
    let reduced = BufReader::with_capacity(BUFFER, Elide::new(text, lexer.clone(), None));
    // A read that failed is not a text the checkpoint probe says is not newer: it is not decided on.
    let version = checkpoint_requires_newer_reader_from(reduced)?;
    // A text the lexer does not accept is not decided on, however the probe read it.
    if !lexer.borrow().acceptable() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(version)
}

/// Moves `reader` past the colon after a key and the white space around it, to the first byte of
/// the value; whether that value is a JSON string, whose opening quote is then consumed.
fn skip_to_value<R: BufRead>(reader: &mut R) -> io::Result<bool> {
    fn skip_white<R: BufRead>(reader: &mut R) -> io::Result<Option<u8>> {
        loop {
            let buffer = reader.fill_buf()?;
            let Some(&byte) = buffer.first() else {
                return Ok(None);
            };
            if matches!(byte, b' ' | b'\t' | b'\n' | b'\r') {
                reader.consume(1);
            } else {
                return Ok(Some(byte));
            }
        }
    }
    if skip_white(reader)? != Some(b':') {
        return Err(io::ErrorKind::InvalidData.into());
    }
    reader.consume(1);
    if skip_white(reader)? != Some(b'"') {
        return Ok(false);
    }
    reader.consume(1);
    Ok(true)
}

/// The decoded bytes of the JSON string literal a reader is inside of, up to its closing quote:
/// escapes become the characters they stand for, one buffer's worth at a time.
struct StringBody<'a, R> {
    reader: &'a mut R,
    pending: [u8; 4],
    pending_from: usize,
    pending_to: usize,
    done: bool,
}

impl<R: BufRead> StringBody<'_, R> {
    fn next_byte(&mut self) -> io::Result<u8> {
        let buffer = self.reader.fill_buf()?;
        let Some(&byte) = buffer.first() else {
            return Err(io::ErrorKind::UnexpectedEof.into());
        };
        self.reader.consume(1);
        Ok(byte)
    }

    fn hex_unit(&mut self) -> io::Result<u32> {
        let mut unit = 0;
        for _ in 0..4 {
            let digit = char::from(self.next_byte()?)
                .to_digit(16)
                .ok_or(io::ErrorKind::InvalidData)?;
            unit = unit * 16 + digit;
        }
        Ok(unit)
    }

    /// The character after a backslash, as its UTF-8 bytes in `pending`.
    fn escape(&mut self) -> io::Result<()> {
        let character = match self.next_byte()? {
            b'"' => '"',
            b'\\' => '\\',
            b'/' => '/',
            b'b' => '\u{8}',
            b'f' => '\u{c}',
            b'n' => '\n',
            b'r' => '\r',
            b't' => '\t',
            b'u' => {
                let unit = self.hex_unit()?;
                let code = if (0xD800..0xDC00).contains(&unit) {
                    if self.next_byte()? != b'\\' || self.next_byte()? != b'u' {
                        return Err(io::ErrorKind::InvalidData.into());
                    }
                    let low = self.hex_unit()?;
                    if !(0xDC00..0xE000).contains(&low) {
                        return Err(io::ErrorKind::InvalidData.into());
                    }
                    0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00)
                } else {
                    unit
                };
                char::from_u32(code).ok_or(io::ErrorKind::InvalidData)?
            }
            _ => return Err(io::ErrorKind::InvalidData.into()),
        };
        self.pending_from = 0;
        self.pending_to = character.encode_utf8(&mut self.pending).len();
        Ok(())
    }
}

impl<R: BufRead> Read for StringBody<'_, R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let mut written = 0;
        while written < out.len() {
            if self.pending_from < self.pending_to {
                out[written] = self.pending[self.pending_from];
                self.pending_from += 1;
                written += 1;
                continue;
            }
            if self.done {
                break;
            }
            let buffer = self.reader.fill_buf()?;
            if buffer.is_empty() {
                return Err(io::ErrorKind::UnexpectedEof.into());
            }
            let room = out.len() - written;
            let window = &buffer[..buffer.len().min(room)];
            let plain = quote_or_backslash(window);
            let special = (plain < window.len()).then_some(plain);
            out[written..written + plain].copy_from_slice(&window[..plain]);
            self.reader.consume(plain);
            written += plain;
            if special.is_some() {
                match self.next_byte()? {
                    b'"' => self.done = true,
                    _ => self.escape()?,
                }
            }
        }
        Ok(written)
    }
}

/// How deep a document may nest for this check to decide on it: far above what a Runtime saves,
/// and under what either JSON reader that a whole read could use accepts (they stop at 128 and
/// at 200). Deeper documents are read whole.
const MAX_DEPTH: u32 = 100;

/// A string longer than this is passed to the JSON reader cut to this many bytes: the reader
/// skips its content anyway, and a long checkpoint is mostly such strings.
const KEPT_OF_A_STRING: usize = 1024;

/// How many digits in a row, outside a string, this check decides on: far above any number a
/// Runtime saves, and under the 4,300 that the whole read's JSON reader accepts. A longer run is
/// read whole.
const MAX_DIGITS: u32 = 1000;

const BUFFER: usize = 64 * 1024;

/// Watches a document for what the JSON reader does not check when it skips a value, and a whole
/// read does: nesting depth, the escapes of a string (including surrogate pairs), the bytes of a
/// string being UTF-8, no control characters, and the length of a number. A document that fails
/// any is not decided on.
#[derive(Default)]
struct Lexer {
    depth: u32,
    digits: u32,
    in_string: bool,
    escape: Escape,
    /// How many bytes of a multi-byte character remain, and the range of the next one.
    utf8_left: u8,
    utf8_range: (u8, u8),
    bad: bool,
}

#[derive(Default, Clone, Copy, PartialEq, Eq)]
enum Escape {
    #[default]
    None,
    /// After a backslash.
    Start,
    /// In the four hex digits of a `\u` escape: how many are read, the value so far, and whether
    /// a low surrogate is due.
    Hex(u8, u32, bool),
    /// After a high surrogate: the backslash and the `u` of the low one are next.
    AwaitLow,
    AwaitLowU,
}

/// What a byte is to the `Lexer`.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Step {
    /// Outside a string.
    Outside,
    /// The quote that opens a string.
    Opens,
    /// A byte of a string.
    Inside,
    /// The quote that closes a string.
    Closes,
}

/// A byte that is itself in a string: no quote, no backslash, no control character, ASCII.
const fn plain_table() -> [bool; 256] {
    let mut table = [false; 256];
    let mut byte = 0x20;
    while byte < 0x80 {
        table[byte] = byte != b'"' as usize && byte != b'\\' as usize;
        byte += 1;
    }
    table
}

static PLAIN: [bool; 256] = plain_table();

/// How many bytes of `bytes`, from its start, are ordinary bytes of a string. Blocks of 32 are
/// tested without branching, which the compiler vectorizes: a long string is most of the file.
fn plain_run(bytes: &[u8]) -> usize {
    const BLOCK: usize = 32;
    let mut at = 0;
    for block in bytes.chunks_exact(BLOCK) {
        let special = block.iter().fold(false, |found, &byte| {
            found | (byte < 0x20) | (byte == b'"') | (byte == b'\\') | (byte >= 0x80)
        });
        if special {
            break;
        }
        at += BLOCK;
    }
    at + bytes[at..]
        .iter()
        .position(|&byte| !PLAIN[usize::from(byte)])
        .unwrap_or(bytes.len() - at)
}

/// The offset of the first quote or backslash in `bytes`, or its length.
fn quote_or_backslash(bytes: &[u8]) -> usize {
    const BLOCK: usize = 32;
    let mut at = 0;
    for block in bytes.chunks_exact(BLOCK) {
        let special = block.iter().fold(false, |found, &byte| {
            found | (byte == b'"') | (byte == b'\\')
        });
        if special {
            break;
        }
        at += BLOCK;
    }
    at + bytes[at..]
        .iter()
        .position(|&byte| byte == b'"' || byte == b'\\')
        .unwrap_or(bytes.len() - at)
}

impl Lexer {
    fn acceptable(&self) -> bool {
        !self.bad && !self.in_string && self.depth == 0
    }

    fn at_rest(&self) -> bool {
        self.escape == Escape::None && self.utf8_left == 0
    }

    fn step(&mut self, byte: u8) -> Step {
        if !self.in_string {
            match byte {
                b'"' => {
                    self.in_string = true;
                    return Step::Opens;
                }
                b'[' | b'{' => {
                    self.depth += 1;
                    self.bad |= self.depth > MAX_DEPTH;
                }
                b']' | b'}' => self.depth = self.depth.saturating_sub(1),
                _ => {}
            }
            if byte.is_ascii_digit() {
                self.digits += 1;
                self.bad |= self.digits > MAX_DIGITS;
            } else {
                self.digits = 0;
            }
            return Step::Outside;
        }
        let closes = self.in_string_byte(byte);
        if closes {
            return Step::Closes;
        }
        Step::Inside
    }

    /// Whether the byte, in a string, is the quote that closes it.
    fn in_string_byte(&mut self, byte: u8) -> bool {
        match self.escape {
            Escape::None => {}
            Escape::Start => {
                self.escape = match byte {
                    b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => Escape::None,
                    b'u' => Escape::Hex(0, 0, false),
                    _ => {
                        self.bad = true;
                        Escape::None
                    }
                };
                return false;
            }
            Escape::Hex(read, value, low_due) => {
                let Some(digit) = char::from(byte).to_digit(16) else {
                    self.bad = true;
                    self.escape = Escape::None;
                    return false;
                };
                let value = value * 16 + digit;
                if read < 3 {
                    self.escape = Escape::Hex(read + 1, value, low_due);
                    return false;
                }
                let high = (0xD800..0xDC00).contains(&value);
                let low = (0xDC00..0xE000).contains(&value);
                self.bad |= low_due != low || (high && low_due);
                self.escape = if high && !self.bad {
                    Escape::AwaitLow
                } else {
                    Escape::None
                };
                return false;
            }
            Escape::AwaitLow => {
                self.bad |= byte != b'\\';
                self.escape = if self.bad {
                    Escape::None
                } else {
                    Escape::AwaitLowU
                };
                return false;
            }
            Escape::AwaitLowU => {
                self.bad |= byte != b'u';
                self.escape = if self.bad {
                    Escape::None
                } else {
                    Escape::Hex(0, 0, true)
                };
                return false;
            }
        }
        if self.utf8_left > 0 {
            if byte < self.utf8_range.0 || byte > self.utf8_range.1 {
                self.bad = true;
                self.utf8_left = 0;
                return false;
            }
            self.utf8_left -= 1;
            self.utf8_range = (0x80, 0xBF);
            return false;
        }
        match byte {
            b'"' => {
                self.in_string = false;
                return true;
            }
            b'\\' => self.escape = Escape::Start,
            0..=0x1F => self.bad = true,
            0x20..=0x7F => {}
            0xC2..=0xDF => (self.utf8_left, self.utf8_range) = (1, (0x80, 0xBF)),
            0xE0 => (self.utf8_left, self.utf8_range) = (2, (0xA0, 0xBF)),
            0xE1..=0xEC | 0xEE | 0xEF => (self.utf8_left, self.utf8_range) = (2, (0x80, 0xBF)),
            0xED => (self.utf8_left, self.utf8_range) = (2, (0x80, 0x9F)),
            0xF0 => (self.utf8_left, self.utf8_range) = (3, (0x90, 0xBF)),
            0xF1..=0xF3 => (self.utf8_left, self.utf8_range) = (3, (0x80, 0xBF)),
            0xF4 => (self.utf8_left, self.utf8_range) = (3, (0x80, 0x8F)),
            _ => self.bad = true,
        }
        false
    }
}

/// Where strings were cut: after each cut, the offset in the cut document and the bytes left out
/// so far.
type Elisions = Rc<RefCell<Vec<(u64, u64)>>>;

/// Reads the document from `inner` through the `Lexer`, and gives the JSON reader the same
/// document with each string cut to `KEPT_OF_A_STRING` bytes, so that the reader parses the
/// structure and not the text. With `elided`, notes after each string cut the offset in the cut
/// document and the bytes left out so far, to find a place in the original.
struct Elide<R> {
    inner: R,
    lexer: Rc<RefCell<Lexer>>,
    elided: Option<Elisions>,
    raw: Box<[u8]>,
    raw_at: usize,
    raw_len: usize,
    /// Bytes of the string in progress passed on, and whether the rest is being left out.
    kept: usize,
    skipping: bool,
    produced: u64,
    left_out: u64,
    /// A quote still to give: the one that closes a cut string.
    owed_quote: bool,
    ended: bool,
}

impl<R: Read> Elide<R> {
    fn new(inner: R, lexer: Rc<RefCell<Lexer>>, elided: Option<Elisions>) -> Self {
        Self {
            inner,
            lexer,
            elided,
            raw: vec![0; BUFFER].into_boxed_slice(),
            raw_at: 0,
            raw_len: 0,
            kept: 0,
            skipping: false,
            produced: 0,
            left_out: 0,
            owed_quote: false,
            ended: false,
        }
    }
}

impl<R: Read> Read for Elide<R> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let mut written = 0;
        while written < out.len() {
            if self.owed_quote {
                out[written] = b'"';
                written += 1;
                self.produced += 1;
                self.owed_quote = false;
                continue;
            }
            if self.raw_at == self.raw_len {
                if self.ended {
                    break;
                }
                self.raw_len = self.inner.read(&mut self.raw)?;
                self.raw_at = 0;
                if self.raw_len == 0 {
                    self.ended = true;
                    break;
                }
            }
            let mut lexer = self.lexer.borrow_mut();
            // A run of ordinary bytes in a string: nothing to decide on, and most of the file.
            if lexer.in_string && lexer.at_rest() && !lexer.bad {
                let run = plain_run(&self.raw[self.raw_at..self.raw_len]);
                if run > 0 {
                    let room = KEPT_OF_A_STRING.saturating_sub(self.kept);
                    if self.skipping {
                        self.left_out += run as u64;
                        self.raw_at += run;
                    } else if room == 0 {
                        // A run of ordinary bytes is a place a string may be cut.
                        self.skipping = true;
                        self.owed_quote = true;
                        self.left_out += run as u64;
                        self.raw_at += run;
                    } else {
                        let pass = run.min(room).min(out.len() - written);
                        out[written..written + pass]
                            .copy_from_slice(&self.raw[self.raw_at..self.raw_at + pass]);
                        written += pass;
                        self.produced += pass as u64;
                        self.kept += pass;
                        self.raw_at += pass;
                    }
                    continue;
                }
            }
            let byte = self.raw[self.raw_at];
            self.raw_at += 1;
            // A string is cut before a character or an escape, never inside one.
            let at_rest = lexer.at_rest();
            match lexer.step(byte) {
                Step::Outside => {
                    out[written] = byte;
                    written += 1;
                    self.produced += 1;
                }
                Step::Opens => {
                    out[written] = byte;
                    written += 1;
                    self.produced += 1;
                    self.kept = 0;
                    self.skipping = false;
                }
                Step::Inside => {
                    if self.skipping {
                        self.left_out += 1;
                    } else if self.kept >= KEPT_OF_A_STRING && at_rest {
                        self.skipping = true;
                        self.owed_quote = true;
                        self.left_out += 1;
                    } else {
                        out[written] = byte;
                        written += 1;
                        self.produced += 1;
                        self.kept += 1;
                    }
                }
                Step::Closes => {
                    if self.skipping {
                        // The closing quote was given when the string was cut: it leaves nothing out.
                        self.skipping = false;
                    } else {
                        out[written] = byte;
                        written += 1;
                        self.produced += 1;
                    }
                    if let Some(elided) = &self.elided {
                        let mut elided = elided.borrow_mut();
                        if elided
                            .last()
                            .is_none_or(|(_, left_out)| *left_out != self.left_out)
                        {
                            elided.push((self.produced, self.left_out));
                        }
                    }
                }
            }
        }
        Ok(written)
    }
}

/// Counts the bytes the JSON reader has taken: it reads one at a time, so the count is where the
/// reader is.
struct Counting<R> {
    inner: R,
    position: Rc<Cell<u64>>,
}

impl<R: Read> Read for Counting<R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let read = self.inner.read(buffer)?;
        self.position.set(self.position.get() + read as u64);
        Ok(read)
    }
}

#[derive(Default)]
enum StateVersion {
    #[default]
    Absent,
    /// A whole number, or `true` or `false` as Python reads them.
    Whole(u64),
    /// Anything else the field can hold: text, a negative number, `null`, a list, an object.
    NotWhole,
    /// A number the reader gives as a float: it may be a whole number too large for 64 bits.
    Ambiguous,
}

#[derive(Default)]
struct Seen {
    state: StateVersion,
    /// The offset after the key of the last `core_checkpoint` of the document.
    checkpoint: Option<u64>,
}

struct Document {
    position: Rc<Cell<u64>>,
}

impl<'de> Visitor<'de> for Document {
    type Value = Seen;

    fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("a JSON object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Seen, A::Error> {
        let mut seen = Seen::default();
        while let Some(key) = map.next_key::<String>()? {
            match key.as_str() {
                "state_version" => seen.state = map.next_value::<StateVersion>()?,
                "core_checkpoint" => {
                    seen.checkpoint = Some(self.position.get());
                    map.next_value::<IgnoredAny>()?;
                }
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        Ok(seen)
    }
}

impl<'de> Deserialize<'de> for StateVersion {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(StateVersionVisitor)
    }
}

struct StateVersionVisitor;

impl<'de> Visitor<'de> for StateVersionVisitor {
    type Value = StateVersion;

    fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("any JSON value")
    }

    fn visit_u64<E>(self, value: u64) -> Result<StateVersion, E> {
        Ok(StateVersion::Whole(value))
    }

    fn visit_bool<E>(self, value: bool) -> Result<StateVersion, E> {
        Ok(StateVersion::Whole(u64::from(value)))
    }

    fn visit_i64<E>(self, _value: i64) -> Result<StateVersion, E> {
        Ok(StateVersion::NotWhole)
    }

    fn visit_f64<E>(self, _value: f64) -> Result<StateVersion, E> {
        Ok(StateVersion::Ambiguous)
    }

    fn visit_str<E>(self, _value: &str) -> Result<StateVersion, E> {
        Ok(StateVersion::NotWhole)
    }

    fn visit_unit<E>(self) -> Result<StateVersion, E> {
        Ok(StateVersion::NotWhole)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<StateVersion, A::Error> {
        while seq.next_element::<IgnoredAny>()?.is_some() {}
        Ok(StateVersion::NotWhole)
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<StateVersion, A::Error> {
        while map.next_entry::<IgnoredAny, IgnoredAny>()?.is_some() {}
        Ok(StateVersion::NotWhole)
    }
}

#[cfg(test)]
mod tests;
