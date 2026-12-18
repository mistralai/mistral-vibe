//! The composer's top-border title: the active model, its thinking level muted, then the agent and approval policy.

use ratatui::layout::Rect;
use ratatui::style::Color;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::theme;
use crate::agents;
use crate::app::App;
use crate::rail::nav::Chrome;
use crate::server::AgentSafety;
use crate::utils::text::ellipsize;

/// Between the model, the agent and the policy.
const SEP: &str = " · ";
/// The model's name shrinks to this many cells before it hides.
const MODEL_FLOOR: usize = 12;

/// The policy label's color per safety; the borders stay neutral.
fn safety_color(safety: AgentSafety) -> Color {
    match safety {
        AgentSafety::Safe => theme::success(),
        AgentSafety::Neutral => theme::muted(),
        AgentSafety::Destructive | AgentSafety::Smart => theme::warning(),
        AgentSafety::Yolo => theme::error(),
    }
}

/// The title at `width` cells, right-aligned on the top border, and the model's cells within it.
pub struct Title {
    pub line: Line<'static>,
    /// The model name's offset and width from the title's left edge; zero wide when hidden.
    pub model: (u16, u16),
    /// The thinking level's width at the end of the model; zero when hidden.
    pub thinking: u16,
    /// The mode label's offset and width from the title's left edge.
    pub mode: (u16, u16),
}

/// ` mistral-medium-3.5[high] · reviewer · accept edits ─`, narrowing the model first: no thinking level, an elided name, then none; navigation mode's letters lead each target.
pub fn title(app: &App, width: u16) -> Title {
    let letter = |chrome| super::rail::chrome_letter(app, chrome);
    let cells = |span: &Option<Span>| span.as_ref().map_or(0, Span::width);
    let policy = agents::displayed(app);
    let bypass = agents::bypass_tool_permissions(app);
    let policy_name = agents::indicator_policy_name(policy, bypass);
    let mode_letter = letter(Chrome::Mode).filter(|_| !policy_name.is_empty());
    let policy_width = cells(&mode_letter) + policy_name.width();
    let agent = agents::indicator_agent_name(app).map(|agent| format!("{agent}{SEP}"));
    let agent = agent.unwrap_or_default();
    let mode_width = agent.width() + policy_width;
    let mode_style = theme::text(safety_color(agents::indicator_safety(policy, bypass)));
    let border = theme::border_style();
    let model = app.session.startup_config.active_model.as_str();
    let (name, thinking) = model.find('[').map_or((model, ""), |at| model.split_at(at));
    let model_letter = letter(Chrome::Model);
    let thinking_letter = letter(Chrome::Thinking);
    // A space parts the thinking level's letter from the model name.
    let gap = usize::from(thinking_letter.is_some());
    let thinking_letter_width = cells(&thinking_letter);
    let thinking_cells = |thinking: &str| match thinking.is_empty() {
        true => 0,
        false => gap + thinking_letter_width + thinking.width(),
    };
    // The border keeps a corner of its own on each side of the title.
    let room = (width as usize).saturating_sub(2);
    let sep = if mode_width == 0 { "" } else { SEP };
    let fixed = 1 + mode_width + 1 + cells(&model_letter);
    let forms = [
        (name.to_owned(), thinking),
        (name.to_owned(), ""),
        (ellipsize(name, MODEL_FLOOR), ""),
    ];
    let chosen = forms
        .into_iter()
        .filter(|(name, _)| !name.is_empty())
        .find(|(name, thinking)| {
            fixed + name.width() + thinking_cells(thinking) + sep.width() <= room
        });
    let mut spans = vec![Span::raw(" ")];
    let mut model_cells = (1, 0);
    let mut thinking_width = 0;
    if let Some((name, thinking)) = chosen {
        model_cells.1 = (cells(&model_letter) + name.width() + thinking_cells(thinking)) as u16;
        spans.extend(model_letter);
        spans.push(Span::styled(name, theme::text(theme::foreground())));
        if !thinking.is_empty() {
            thinking_width = (thinking_cells(thinking) - gap) as u16;
            if let Some(letter) = thinking_letter {
                spans.extend([Span::raw(" "), letter]);
            }
            spans.push(Span::styled(thinking.to_owned(), theme::muted_style()));
        }
        if mode_width == 0 {
            spans.push(Span::raw(" "));
        }
        spans.push(Span::styled(sep, theme::muted_style()));
    }
    // Only the policy name opens the mode picker; an agent prefix is no approval policy.
    let at = spans.iter().map(Span::width).sum::<usize>() + agent.width();
    let mode_cells = (at as u16, policy_width as u16);
    if mode_width > 0 {
        if !agent.is_empty() {
            spans.push(Span::styled(agent, mode_style));
        }
        spans.extend(mode_letter);
        spans.push(Span::styled(format!("{policy_name} "), mode_style));
    }
    spans.push(Span::styled("─", border));
    Title {
        line: Line::from(spans),
        model: model_cells,
        thinking: thinking_width,
        mode: mode_cells,
    }
}

/// The bottom-border hint shown while Ctrl+S holds a stashed draft and can restore it.
pub fn stash_hint(app: &App) -> Line<'static> {
    if app.chat_input.stash.is_none() || !crate::composer_stash::key_reaches_stash(app) {
        return Line::default();
    }
    let hint = (
        crate::hints::key::CTRL_S,
        crate::hints::action::RESTORE_STASH,
    );
    let mut spans = vec![Span::raw(" ")];
    spans.extend(super::hint_line::spans(&[hint]));
    spans.push(Span::raw(" "));
    spans.push(Span::styled("─", theme::border_style()));
    Line::from(spans).right_aligned()
}

/// The bottom border's one hint line: the stash's restore key, else navigation mode's keys.
pub fn bottom_hint(app: &App) -> Line<'static> {
    let stash = stash_hint(app);
    match stash.spans.is_empty() {
        true => nav_hints(app),
        false => stash,
    }
}

/// Keys on a box's bottom border, right-aligned, ending on the border's last cell.
pub(crate) fn border_hint(hints: &[crate::hints::Hint]) -> Line<'static> {
    let mut spans = vec![Span::raw(" ")];
    spans.extend(super::hint_line::spans(hints));
    spans.push(Span::raw(" "));
    spans.push(Span::styled("─", theme::border_style()));
    Line::from(spans).right_aligned()
}

/// The bottom-border keys while navigation mode is on the chips, the title or the footer.
fn nav_hints(app: &App) -> Line<'static> {
    let Some(hints) = crate::rail::nav::hints(app) else {
        return Line::default();
    };
    let mut spans = vec![Span::raw(" ")];
    spans.extend(super::hint_line::spans(&hints));
    spans.push(Span::raw(" "));
    spans.push(Span::styled("─", theme::border_style()));
    Line::from(spans).right_aligned()
}

/// Publish where the title painted the model, its thinking level and the mode in the composer at `area`, for clicks and navigation mode.
pub fn place_model(app: &mut App, area: Rect, title: &Title) {
    let left = area.right().saturating_sub(title.line.width() as u16);
    let cells = |(offset, width): (u16, u16)| Rect::new(left + offset, area.y, width, 1);
    app.view.model_area = cells(title.model);
    let thinking = title.thinking;
    let model_end = left + title.model.0 + title.model.1;
    app.view.thinking_area = Rect::new(model_end - thinking, area.y, thinking, 1);
    app.view.mode_area = cells(title.mode);
}

/// Whether `at` is on the composer's mode label while a click there may open the mode picker.
pub fn mode_at(app: &App, at: (u16, u16)) -> bool {
    app.focus() == crate::focus::Focus::Composer && app.view.mode_area.contains(at.into())
}

/// Whether `at` is on the composer's model name while a click there may open `/model`, gated like the typed command.
pub fn model_at(app: &App, at: (u16, u16)) -> bool {
    app.focus() == crate::focus::Focus::Composer
        && app.view.model_area.contains(at.into())
        && crate::commands::submission::model_command_refusal(app).is_none()
}
