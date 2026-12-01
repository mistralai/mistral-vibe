//! OSC 7577 revision 0.5 wire encoding and validation.

use std::fmt;

use base64::{engine::general_purpose::STANDARD, Engine};
use sha2::{Digest, Sha256};

/// Maximum wire length of one OSC 7577 escape sequence in bytes.
pub const MAX_SEQUENCE_BYTES: usize = 2048;

/// Maximum number of argv elements allowed by the protocol.
pub const MAX_ARGV_ELEMENTS: usize = 64;

/// Non-empty authentication token read from `OSC7577_TOKEN`; redacted in `Debug`.
#[derive(Clone, PartialEq, Eq)]
pub struct ResumeToken(String);

impl ResumeToken {
    /// Wrap a token value; empty tokens or tokens containing control characters are rejected.
    pub fn parse(raw: String) -> Option<Self> {
        if raw.is_empty() || has_control_char(&raw) {
            return None;
        }
        Some(Self(raw))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for ResumeToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("ResumeToken(<redacted>)")
    }
}

/// Why a candidate resume command could not be encoded under OSC 7577.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EncodeError {
    InvalidPid,
    InvalidTime,
    EmptyArgv,
    TooManyArgs,
    InvalidProgram,
    ControlChar,
    RelativeCwd,
    TooLong,
}

/// Encode an OSC 7577 report sequence (`ESC ] 7577 ; body ESC \`).
pub fn encode_report(
    pid: u32,
    unix_time: u64,
    argv: &[String],
    cwd: Option<&str>,
    token: &ResumeToken,
) -> Result<String, EncodeError> {
    if pid == 0 {
        return Err(EncodeError::InvalidPid);
    }
    if unix_time == 0 {
        return Err(EncodeError::InvalidTime);
    }
    validate_argv(argv)?;
    if let Some(cwd) = cwd {
        validate_cwd(cwd)?;
    }

    let mut body = format!("pid={pid}:time={unix_time}:argv=");
    for (idx, arg) in argv.iter().enumerate() {
        if idx > 0 {
            body.push(',');
        }
        body.push_str(&STANDARD.encode(arg.as_bytes()));
    }
    if let Some(cwd) = cwd {
        body.push_str(":cwd=");
        body.push_str(&STANDARD.encode(cwd.as_bytes()));
    }
    finish_sequence(body, token)
}

/// Encode an OSC 7577 clear sequence (`pid=...:time=...:clear=1:mac=...`).
pub fn encode_clear(pid: u32, unix_time: u64, token: &ResumeToken) -> Result<String, EncodeError> {
    if pid == 0 {
        return Err(EncodeError::InvalidPid);
    }
    if unix_time == 0 {
        return Err(EncodeError::InvalidTime);
    }
    finish_sequence(format!("pid={pid}:time={unix_time}:clear=1"), token)
}

fn finish_sequence(body: String, token: &ResumeToken) -> Result<String, EncodeError> {
    let mac = compute_mac(&body, token.as_str());
    let seq = format!("\x1b]7577;{body}:mac={mac}\x1b\\");
    if seq.len() > MAX_SEQUENCE_BYTES {
        return Err(EncodeError::TooLong);
    }
    Ok(seq)
}

/// Compute lowercase hex SHA-256 of `<body-before-:mac=>:<token>`.
pub fn compute_mac(body_before_mac: &str, token: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(body_before_mac.as_bytes());
    hasher.update(b":");
    hasher.update(token.as_bytes());
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{byte:02x}");
    }
    hex
}

fn validate_argv(argv: &[String]) -> Result<(), EncodeError> {
    if argv.is_empty() {
        return Err(EncodeError::EmptyArgv);
    }
    if argv.len() > MAX_ARGV_ELEMENTS {
        return Err(EncodeError::TooManyArgs);
    }
    for arg in argv {
        if has_control_char(arg) {
            return Err(EncodeError::ControlChar);
        }
    }
    let program = &argv[0];
    if !is_valid_program(program) {
        return Err(EncodeError::InvalidProgram);
    }
    Ok(())
}

fn validate_cwd(cwd: &str) -> Result<(), EncodeError> {
    if cwd.is_empty() || !is_absolute_path(cwd) {
        return Err(EncodeError::RelativeCwd);
    }
    if has_control_char(cwd) {
        return Err(EncodeError::ControlChar);
    }
    Ok(())
}

fn is_valid_program(program: &str) -> bool {
    if program.is_empty() {
        return false;
    }
    if is_absolute_path(program) {
        return true;
    }
    // Bare command name: must not start with `-` and must not be a relative path.
    !program.starts_with('-') && !program.contains('/') && !program.contains('\\')
}

fn is_absolute_path(path: &str) -> bool {
    if path.starts_with('/') {
        return true;
    }
    let bytes = path.as_bytes();
    // Windows drive-letter absolute path (`C:\...` or `C:/...`) or UNC (`\\...`).
    (bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && (bytes[2] == b'\\' || bytes[2] == b'/'))
        || path.starts_with("\\\\")
}

/// Control characters forbidden by OSC 7577: U+0000..=U+001F, U+007F, U+0080..=U+009F.
pub fn has_control_char(value: &str) -> bool {
    value
        .chars()
        .any(|c| c <= '\u{001f}' || c == '\u{007f}' || ('\u{0080}'..='\u{009f}').contains(&c))
}
