//! The form that adds or edits a hook: where it is saved, then one input or choice per `[[hooks]]` field.

use ratatui::layout::Rect;

use super::kinds::{self, KINDS};
use crate::chat_input::{self, Action};
use crate::proxy_setup::{Field, MAX_INPUT_BYTES};
use crate::ui::composer_layout::ComposerLayout;

/// Rows a text field shows before it scrolls.
pub const MAX_ROWS: usize = 5;
use crate::server::{HookEntry, HookFile, HooksList};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FormField {
    File,
    Name,
    Event,
    Match,
    Command,
    Timeout,
    Strict,
    Description,
}

impl FormField {
    pub const ALL: [Self; 8] = [
        Self::File,
        Self::Name,
        Self::Event,
        Self::Match,
        Self::Command,
        Self::Timeout,
        Self::Strict,
        Self::Description,
    ];

    pub fn label(self) -> &'static str {
        match self {
            Self::File => "Save in",
            Self::Name => "Name",
            Self::Event => "Event",
            Self::Match => "Match",
            Self::Command => "Command",
            Self::Timeout => "Timeout",
            Self::Strict => "Strict",
            Self::Description => "Description",
        }
    }

    /// Left and right cycle these instead of moving a caret.
    pub fn is_choice(self) -> bool {
        matches!(self, Self::File | Self::Event | Self::Strict)
    }

    /// Ctrl+J and Shift+Enter add a line to these.
    pub fn is_multi_line(self) -> bool {
        matches!(self, Self::Command | Self::Description)
    }
}

#[derive(Default)]
pub struct Form {
    /// The editable files it can save in, as indexes into `hooks.files`.
    pub files: Vec<usize>,
    /// The chosen one, an index into `files`.
    pub file: usize,
    /// The chosen event, an index into `KINDS`.
    pub kind: usize,
    pub name: Field,
    pub r#match: Field,
    pub command: Field,
    pub timeout: Field,
    pub description: Field,
    pub strict: bool,
    pub focused: Option<FormField>,
    /// The hook it saves over; `None` adds a new one.
    pub editing: Option<String>,
    /// Each field's rows and input as last drawn, for clicks.
    pub areas: Vec<(FormField, Rect, Rect)>,
    /// The inputs' width in the last frame, for moving the caret by wrapped row.
    pub width: u16,
}

fn field(text: &str) -> Field {
    Field {
        anchor: None,
        ..Field::new(text.to_owned())
    }
}

impl Form {
    /// A new hook in `files[target]`, the first event preselected.
    pub fn new(hooks: &HooksList, target: usize) -> Self {
        let files: Vec<usize> = (0..hooks.files.len())
            .filter(|index| hooks.files[*index].editable)
            .collect();
        let file = files.iter().position(|index| *index == target).unwrap_or(0);
        Self {
            files,
            file,
            kind: kinds::index("post_agent").unwrap_or(0),
            focused: Some(FormField::Name),
            ..Self::default()
        }
    }

    /// `hook` of `files[target]`, saving over it; `None` for an event this client cannot write back.
    pub fn editing(target: usize, hook: &HookEntry) -> Option<Self> {
        let kind = kinds::index(&hook.kind)?;
        let timeout = hook
            .timeout
            .map(|value| super::rows::seconds(value).trim_end_matches('s').to_owned());
        Some(Self {
            files: vec![target],
            kind,
            name: field(&hook.name),
            r#match: field(hook.r#match.as_deref().unwrap_or("")),
            command: field(&hook.command),
            timeout: field(timeout.as_deref().unwrap_or("")),
            description: field(hook.description.as_deref().unwrap_or("")),
            strict: hook.strict,
            focused: Some(FormField::Command),
            editing: Some(hook.name.clone()),
            ..Self::default()
        })
    }

    pub fn kind(&self) -> &'static str {
        KINDS[self.kind].name
    }

    /// The fields shown, top to bottom: the file only while there is a choice to make, strict only where it means something.
    pub fn visible(&self) -> Vec<FormField> {
        FormField::ALL
            .into_iter()
            .filter(|which| match which {
                FormField::File => self.editing.is_none(),
                FormField::Strict => kinds::allows_strict(self.kind()),
                _ => true,
            })
            .collect()
    }

    pub fn focused_field(&self) -> FormField {
        self.focused.unwrap_or(FormField::Name)
    }

    /// Tab and the arrows move between the fields, wrapping at both ends.
    pub fn move_focus(&mut self, down: bool) {
        let visible = self.visible();
        let len = visible.len();
        let at = visible
            .iter()
            .position(|which| *which == self.focused_field())
            .unwrap_or(0);
        self.focused = Some(visible[(at + if down { 1 } else { len - 1 }) % len]);
    }

    /// Left and right on a choice: the next file or event, or flip strict.
    pub fn cycle(&mut self, forward: bool) {
        let step = |value: usize, len: usize| match forward {
            true => (value + 1) % len.max(1),
            false => (value + len.max(1) - 1) % len.max(1),
        };
        match self.focused_field() {
            FormField::File => self.file = step(self.file, self.files.len()),
            FormField::Event => {
                self.kind = step(self.kind, KINDS.len());
                self.strict &= kinds::allows_strict(self.kind());
            }
            FormField::Strict => self.strict = !self.strict,
            _ => {}
        }
    }

    pub fn field(&self, which: FormField) -> Option<&Field> {
        Some(match which {
            FormField::Name => &self.name,
            FormField::Match => &self.r#match,
            FormField::Command => &self.command,
            FormField::Timeout => &self.timeout,
            FormField::Description => &self.description,
            _ => return None,
        })
    }

    /// A text field wrapped to `width`, the last cell kept for the caret.
    pub fn layout(&self, which: FormField, width: u16) -> Option<ComposerLayout<'_>> {
        let field = self.field(which)?;
        Some(ComposerLayout::new(&field.text, "", field.cursor, width))
    }

    /// Move the caret one wrapped row in the focused field; `false` on its edge or a choice.
    pub fn move_caret(&mut self, down: bool) -> bool {
        let which = self.focused_field();
        let Some((cursor, true)) = self
            .layout(which, self.width)
            .map(|layout| layout.vertical_offset(down))
        else {
            return false;
        };
        if let Some(field) = self.text_field(which) {
            field.cursor = cursor;
        }
        true
    }

    pub fn text_field(&mut self, which: FormField) -> Option<&mut Field> {
        Some(match which {
            FormField::Name => &mut self.name,
            FormField::Match => &mut self.r#match,
            FormField::Command => &mut self.command,
            FormField::Timeout => &mut self.timeout,
            FormField::Description => &mut self.description,
            _ => return None,
        })
    }

    /// Edit the focused input; only the command and the description take line breaks.
    pub fn edit(&mut self, action: Action) {
        let which = self.focused_field();
        let Some(field) = self.text_field(which) else {
            return;
        };
        if !(which.is_multi_line() && action == Action::Insert('\n')) {
            return field.edit(action);
        }
        if field.text.len() < MAX_INPUT_BYTES {
            chat_input::apply(
                &action,
                &mut field.text,
                &mut field.cursor,
                &mut field.anchor,
            );
            field.anchor = None;
        }
    }

    /// A click on a field's row focuses it; on its text it also moves the caret there.
    pub fn press(&mut self, at: (u16, u16)) {
        let Some(&(which, _, input)) = self
            .areas
            .iter()
            .find(|(_, row, _)| row.contains(at.into()))
        else {
            return;
        };
        self.focused = Some(which);
        if !input.contains(at.into()) {
            return;
        }
        let (row, column) = (usize::from(at.1 - input.y), usize::from(at.0 - input.x));
        let top = self.field(which).map_or(0, |field| field.scroll);
        let Some(cursor) = self
            .layout(which, self.width)
            .map(|layout| layout.offset_at(top + row, column))
        else {
            return;
        };
        if let Some(field) = self.text_field(which) {
            field.cursor = cursor;
            field.anchor = None;
        }
    }

    /// The file it saves in.
    pub fn file<'a>(&self, hooks: &'a HooksList) -> Option<&'a HookFile> {
        hooks.files.get(*self.files.get(self.file)?)
    }
}
