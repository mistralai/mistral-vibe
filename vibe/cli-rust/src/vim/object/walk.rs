//! A byte cursor over the composer text that moves like Vim's word commands, for word objects: a line's
//! end (`\n` or the text end) stands for Vim's NUL.

use crate::vim::motion::{left, right, units, Class};

/// How `inc` and `dec` moved: within a line, onto a line end, or across a line break.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Step {
    Fail,
    Char,
    Break,
    End,
}

pub(super) struct Walk<'a> {
    pub(super) input: &'a str,
    pub(super) at: usize,
    pub(super) big: bool,
}

impl Walk<'_> {
    /// Vim's `cls()`: 0 for blanks and line ends, 1 for punctuation (or any non-blank with `big`), 2 for words.
    pub(super) fn cls(&self) -> u8 {
        let class = units(self.input, self.at, right(self.input, self.at), false).next();
        match class.map(|(_, class)| class) {
            None | Some(Class::Blank | Class::EmptyLine) => 0,
            Some(_) if self.big => 1,
            Some(Class::Punct) => 1,
            Some(Class::Word) => 2,
        }
    }

    pub(super) fn col0(&self) -> bool {
        self.at == 0 || self.input.as_bytes()[self.at - 1] == b'\n'
    }

    pub(super) fn at_end(&self) -> bool {
        self.input[self.at..]
            .chars()
            .next()
            .is_none_or(|c| c == '\n')
    }

    pub(super) fn inc(&mut self) -> Step {
        match self.input[self.at..].chars().next() {
            None => Step::Fail,
            Some('\n') => {
                self.at += 1;
                Step::Break
            }
            Some(_) => {
                self.at = right(self.input, self.at);
                match self.at_end() {
                    true => Step::End,
                    false => Step::Char,
                }
            }
        }
    }

    pub(super) fn dec(&mut self) -> Step {
        if self.at == 0 {
            return Step::Fail;
        }
        let at = self.at;
        self.at = left(self.input, at);
        match self.input.as_bytes()[at - 1] == b'\n' {
            true => Step::Break,
            false => Step::Char,
        }
    }

    /// `inc` that steps over a line end onto the next line.
    pub(super) fn incl(&mut self) -> Step {
        match self.inc() {
            Step::Break | Step::End if !self.col0() => self.inc(),
            step => step,
        }
    }

    /// `dec` that steps over a line end onto the previous line's last character.
    pub(super) fn decl(&mut self) -> Step {
        match self.dec() {
            Step::Break if !self.col0() => self.dec(),
            step => step,
        }
    }

    pub(super) fn oneleft(&mut self) -> bool {
        let moved = !self.col0();
        if moved {
            self.at = left(self.input, self.at);
        }
        moved
    }

    pub(super) fn empty_line(&self) -> bool {
        self.col0() && self.at_end()
    }

    pub(super) fn back_in_line(&mut self) {
        let class = self.cls();
        while !self.col0() {
            let at = self.at;
            self.dec();
            if self.cls() != class {
                self.at = at;
                return;
            }
        }
    }

    /// Vim's `end_word(1, big, TRUE, TRUE)`.
    pub(super) fn end_word(&mut self) -> bool {
        let class = self.cls();
        if self.inc() == Step::Fail {
            return false;
        }
        if self.cls() == class && class != 0 {
            if !self.skip_forward(class) {
                return false;
            }
        } else if class == 0 {
            while self.cls() == 0 {
                if self.empty_line() {
                    return true;
                }
                if self.inc() == Step::Fail {
                    return false;
                }
            }
            if !self.skip_forward(self.cls()) {
                return false;
            }
        }
        self.dec();
        true
    }

    pub(super) fn skip_forward(&mut self, class: u8) -> bool {
        while self.cls() == class {
            if self.inc() == Step::Fail {
                return false;
            }
        }
        true
    }

    /// Vim's `fwd_word(1, big, TRUE)`: stops on a line end.
    pub(super) fn fwd_word(&mut self) -> bool {
        let class = self.cls();
        let last_line = !self.input[self.at..].contains('\n');
        match self.inc() {
            Step::Fail => return false,
            // From a line's last character it stops on the line end, and fails on the last line.
            Step::Break | Step::End => return !last_line,
            Step::Char => {}
        }
        while class != 0 && self.cls() == class {
            if self.inc() != Step::Char {
                return true;
            }
        }
        while self.cls() == 0 && !self.empty_line() {
            if self.inc() != Step::Char {
                return true;
            }
        }
        true
    }

    /// Vim's `bck_word(1, big, TRUE)`.
    pub(super) fn bck_word(&mut self) -> bool {
        let class = self.cls();
        if self.dec() == Step::Fail {
            return false;
        }
        if class == self.cls() || class == 0 {
            while self.cls() == 0 {
                if self.empty_line() || self.dec() == Step::Fail {
                    return true;
                }
            }
            let class = self.cls();
            while self.cls() == class {
                if self.dec() == Step::Fail {
                    return true;
                }
            }
        }
        self.inc();
        true
    }

    /// Vim's `bckend_word(1, big, TRUE)`.
    pub(super) fn bckend_word(&mut self) -> bool {
        let class = self.cls();
        match self.dec() {
            Step::Fail => return false,
            Step::Break => return true,
            _ => {}
        }
        while class != 0 && self.cls() == class {
            if self.dec() != Step::Char {
                return true;
            }
        }
        while self.cls() == 0 && !self.empty_line() {
            if self.dec() != Step::Char {
                return true;
            }
        }
        true
    }
}
