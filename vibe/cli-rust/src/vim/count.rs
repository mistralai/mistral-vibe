//! Vim counts: the number typed before a command, and after its operator (`2d3w` deletes six words).

use super::Vim;

/// The largest count kept, so a stray long count cannot freeze the composer.
const MAX: usize = 9_999;

/// The most bytes a counted put or Insert adds, so a large register or text times a large count cannot exhaust memory.
const MAX_TEXT: usize = 1 << 20;

/// Whether `n` copies of `len` bytes stay within what a count may add.
pub(super) fn fits(len: usize, n: usize) -> bool {
    len.saturating_mul(n) <= MAX_TEXT
}

/// Take `c` as the next count digit; a `0` that starts no count is the `0` motion instead.
pub(super) fn digit(vim: &mut Vim, c: char) -> bool {
    let Some(d) = c.to_digit(10) else {
        return false;
    };
    if d == 0 && vim.count.is_none() {
        return false;
    }
    vim.count = Some((vim.count.unwrap_or(0) * 10 + d as usize).min(MAX));
    true
}

/// The count the command runs with: the counts before and after its operator, multiplied.
pub(super) fn take(vim: &mut Vim) -> Option<usize> {
    match (vim.op_count.take(), vim.count.take()) {
        (None, None) => None,
        (before, after) => Some((before.unwrap_or(1) * after.unwrap_or(1)).min(MAX)),
    }
}
