---
name: vibe-rust-tui
description: Ratatui UI conventions for the Mistral Vibe Rust CLI (vibe/cli-rust). Use when adding or changing any screen, list, picker, footer hint, keyboard shortcut, list navigation, scrolling or mouse clicks, back/close behavior, search field, selection highlight, color, or onboarding/dialog copy in the Rust TUI.
metadata:
  display-name: Vibe Rust TUI
  short-description: Hint, keyboard, navigation, mouse, search, list-cursor and color conventions for the Rust TUI
  default-prompt: Use $vibe-rust-tui to follow the Rust TUI hint, keyboard, navigation, search, list-cursor and color conventions.
---

# Vibe Rust TUI

UI conventions for `vibe/cli-rust/`. Every screen follows them so the TUI reads as one product. Local code rules, scenarios and goldens live in `vibe/cli-rust/AGENTS.md` and `client-e2e/AGENTS.md`.

## Shortcut hints

- Name keys and actions only through `src/hints.rs`: `key::*`, `action::*` and the shared pairs (`hints::NAVIGATE`, `SELECT`, `SEARCH`, `CANCEL`, `CLOSE`, `BACK`). Never write a key or action as a string literal at a call site. A single letter key (`"d"`, `"r"`) is fine as long as its action comes from `action::*`. When a key or verb is missing, add it to `src/hints.rs`.
- A hint is an unpadded `(key, action)` pair (`hints::Hint`). The renderer owns all spacing; never bake spaces into a label.
- Wording: actions are lowercase verbs (`navigate`, `select`, `close`); keys keep their canonical casing (`Enter`, `Esc`, `Ctrl+C`, `Backspace`). Combined keys use `/` (`Space/Enter`, `Esc/Ctrl+C`).
- Vertical navigation is `key::NAV` (`↑↓/jk`) whenever j/k work; use `key::ARROWS` (`↑↓`) only where a focused text field owns the letters. Horizontal navigation is `key::LEFT_RIGHT` (`←→`).
- Footers read `key action  key action`, ending with the Esc hint. Inline status lines (loading line, narrator) are the one exception and read `key to action`.
- Hints are never cut: a footer too wide for its box wraps between `key action` pairs (`hints::rows`), never inside one, and the box grows by the extra rows (`hint_line::extra` for a box's height, `browser_box::chrome` for the shared browser box). Never drop hints to make a footer fit. The one exception is a footer whose `?` unfolds every key (the Sessions page): its one row keeps as many hints as fit, in priority order (`hints::fit`), with `? all keys & marks` pinned to the right edge (`hint_line::draw_pinned`).
- Render every footer through `ui/hint_line.rs` (`draw`, `draw_footer`, `draw_above`, `lines`, `styled_rows`, `height`): they apply the shared key/action styles and wrap to the width they are given. Never place hint text with hardcoded x offsets or custom key styles. Center a hint with `hints::width`.
- Onboarding and dialogs follow the same footer form (`Enter continue`, `Esc back`), not sentences like "Press Esc to go back".

## Keyboard navigation

- Every navigable list accepts `j`/`k` alongside `↑`/`↓` when no text field is focused. Match only plain keys (no Ctrl/Alt/Super) so `Ctrl+J`/`Ctrl+K` keep their editing meaning.
- Show the navigation keys a screen actually handles: write `↑↓/jk` only where j/k are wired.
- Tab bars: `←`/`→` switch tabs too, unless a focused text field owns them, and the hint reads `key::TAB_LEFT_RIGHT` (`Tab/←→`).
- Shift+↑↓ always scrolls the conversation; no screen takes it. A pane of text beside a list scrolls with PageUp/PageDown, and with the arrows only when the screen has no row to move to.
- Edges: `↑↓`/`jk` (and `←→` across dialog options) wrap at both ends; PageUp/PageDown/Home/End clamp. Move an `OptionList` (`src/option_list.rs`) with `step(down, len, wrap, selectable)`, whose `selectable` skips rows (section headers, notes, blanks) that cannot take the cursor; `list_nav::wrap` is only for the onboarding's fixed two-choice screens. Never hand-roll `saturating_sub`/`min(len - 1)` for arrow moves. The only list that does not wrap is the one attached to the composer: Down past the newest queued prompt leaves queue mode.
- Back: Esc goes back exactly one level (field → list, detail → list, auth flow → its `/mcp` list) and closes only at the top level. Backspace edits text and is never a navigation key. A nested view's footer ends with `hints::BACK` (`Esc back`); a top-level view's footer ends with `hints::CLOSE` or `hints::CANCEL`.
- Tab: wherever Tab moves through something (form fields, tabs, save targets), Shift+Tab moves back through it, wrapping like Tab. It is implicit: hints show only `Tab`, never `Shift+Tab`. Add the surface to `focus::tab_navigates`, so Shift+Tab reaches it instead of cycling agents, and give it a unit test.
- Digits: a row's digit shortcut exists if and only if the row displays its number (`1. Trust folder`). Pressing it is the same as moving to the row and pressing Enter. Parse it with `list_nav::digit`; never accept digits on unnumbered rows, and never number rows that do not accept their digit.

## Scrolling

- A scrolling list is an `OptionList`: its renderer calls `layout(lines, area)` (the option on each line, `None` for headers) or `layout_rows(len, area)`, which keeps the highlight in view through `ui/list_scroll.rs` `follow` and records the click hit map; never write its own `scroll = selected` reconciliation. It moves the viewport the least and brings the option's non-selectable neighbours along: its section header above it, the list's leading lines for the first option, the trailing lines for the last one. Wrapping from the bottom back to the top therefore always shows the very top of the list.
- The wheel and the scrollbar (`wheel`, `detach_at`) free the viewport until the next keyboard move (`step`, `select`); a freed viewport only clamps its offset. `highlight` moves the highlight without reattaching it.
- A displayed scrollbar always works: dragging its thumb and clicking its track scroll what it belongs to, on every screen.
  - Paint it only through `ui/scrollbar.rs` (`column`, `draw`, `draw_large`): it registers the bar as its own mouse region on top, so the owner's regions never need to cover the bar's column.
  - Give its `MouseTarget` an arm in `mouse/scrollbar/position.rs` `apply` that sets the offset the renderer reads. An `OptionList` target goes in its first arm, which scrolls what `mouse::option_list` returns, so it must be listed there too. The match has no catch-all, so a new target must choose an arm.
  - A modal drawn over a screen registers a region over everything it blocks once the screen behind it has painted, so the scrollbars behind it stop taking presses: the modal's own target when it routes its clicks (the `/sessions` rename modal), `MouseTarget::Blocked` when it takes none.
  - Never paint a scrollbar over a pane that cannot scroll. Give the pane a `ScrollPane` (`src/scroll_pane.rs`), its own `MouseTarget`, wheel and drag (like `LoopsDetails` and `HooksDetails`), or cut its lines to the rows it has.
  - A new scrollbar gets a `client-e2e` drag scenario (`*_scrollbar_drag`) that checks the content moved.

## Mouse

- Every clickable list is an `OptionList<R>`: route its press, drag and release through `mouse::option_gesture` (it keeps text selection working inside the bottom app) or `OptionList::mouse`, and add it to `mouse::option_list` so it gets the wheel, scrollbar and hover. Never hit-test rows by hand.
- A click may drift up to two cells on its option between press and release (trackpads, touch taps) and still clicks; a longer drag, or one that leaves the option, selects text. Every other click target (buttons, links, labels, tabs, chips) clicks only when the pointer never left the pressed cell (`mouse::clicked`): moving to the next cell selects one character, since a fallback or bottom-bar drag stops before the cell under the pointer.
- Every painted text is selectable, click targets included. A click acts on release, only when the gesture selected nothing: never act on the press, and check `mouse::clicked` on the release, since a press on a border or a blank starts no selection and still sends the release to the target. A surface with its own selection region selects there (`mouse/footer.rs` shows the pattern for a row of buttons). Elsewhere (borders, labels, chips, hints, lists without a region) the router falls back to a selection over the painted frame (`RegionId::Screen`, `mouse/screen.rs`), and passes the release to the target only when it was a click. That selection keeps to the area of the target pressed, skips structure (borders, rules, scrollbars), and follows a scrolling body only when `selection/screen.rs::scroll` knows its offset: add a scrolling surface there. A region's padding and gutters stay unselectable on purpose: the fallback skips a cell inside the region a surface's press tried (`selection.press_owner`). A fallback selection is dropped once its target no longer paints the same area (closed, resized).
- A selection makes the targets it covers inert: no hover, the default pointer, and a click on one only clears the selection, while a drag or double click there still selects. `hover::at` drops a target that `view.selection_spans` overlaps; for a gesture that starts where `hover::inert_at` holds, the router passes the press and drags to the target but ends the selection itself on release, so no click runs. A surface that paints its own selection highlight publishes its cells in `view.selection_spans`.
- The click rule `R` is part of the list's type and comes from the item's per-item actions, the keys that act on the highlighted item. Navigation, search, Esc and whole-list keys (`r` refresh or reload, Tab switching the save target) do not count.
  - One action, choosing the item (tool approval, questions, `/theme`, subagents (their `s` and `a` stops stay keyboard-only), config choices, the remote project picker): `SingleAction`, one click confirms. A click yields the option index.
  - Several actions (`/model` and `/thinking`: Enter or `s`; `/resume`: Enter or `d`; `/mcp` and `/plugins`: Enter, `d` or `e`; `/config`: Enter or Ctrl+R): `MultiAction`, a click highlights and a click on the highlight does what Enter does. A click yields `Click::Highlight` or `Click::Confirm`; a highlight click moves like an arrow key (`/resume` previews).
- A row's own click targets (the `/log-level` badges) are one action each, so a click on one acts at once.
- Hover hints a click: every click target (list item, tab, chip, button, badge, foldable entry, link) takes a hover look and the hand pointer, and nothing else does.
  - The tint covers exactly what a click acts on. A target made of several parts is one target: the footer cwd copies the whole path from any cell, even shortened. A separator beside a target takes no click, so neither tint nor hand: the `·` after the footer's `← sessions`, the rule line under the pinned prompt.
  - Exceptions: the highlighted row and the active chip keep their bar, with the hand and no tint; the subagent list moves its bar to the hovered row; an open tab takes no click, so it gets neither. The conversation's own content (a tool call, thinking, a `Worked for` group, in the transcript and the `/sessions` preview) folds on a click but takes the hand alone, so the text being read stays calm. The welcome banner cat replays its animation on a click but is a hidden easter egg: neither tint nor hand.
  - Where: `src/hover.rs` `at` owns the hover and the pointer. Add a new click target there (an `OptionList` only needs to be in `mouse::option_list`), never as a screen's own hover painting or a pointer special case. The click itself stays routed by its surface, so hit-test both from the same helper (`bottom_bar::link_at`, `sticky::on_separator`).
- Text fields follow what a click on them does.
  - A click that only focuses a field makes it a click target: tint and hand on its whole row, label included. This covers an unfocused empty field showing its placeholder, an unfocused search row (a click there never moves the caret), and the label of an unfocused filled field.
  - A click that places the caret makes it an input: the I-beam and no tint (`Look::Caret`). This covers the text of a filled field and the focused field.
  - Route every field through `hover/fields.rs` `field` or `search_look`. The setup wizard keeps its state outside `App`, so it publishes its click targets in `app.view.wizard_clicks` and paints their tint itself.
- The free-text row of a question is an input: a click places the caret and a click on its number toggles it in multi-select. It never submits.

## Searchable lists

- Use `search_field::Search`, `search_field::handle_key` and `search_field::paste` for any filterable list, and build its footer with `search_field::hints`.
- The model: lists open with the list focused; `/` focuses the field; typing filters live (letters, including j/k, go to the field); `↑↓`, PageUp/PageDown and Enter keep acting on the list while the field is focused; Esc first leaves the field (the filter stays), then clears the filter, then closes the screen.
- Do not add other entry points into search (Tab, Left, type-to-search on open). Do not make Enter only "apply" the filter: it acts on the highlighted item.
- The list footer includes `hints::SEARCH`.
- The search row sits directly under the title, followed by one blank row, and reads `/  placeholder` (`Search plugins`, `Search settings`). It is always visible in the list view and hidden in detail views. Draw it only with `ui/search_field.rs` `draw_row`, which owns the `/` and the field's indent; a bottom-app box draws it with `draw_under_title`, which also registers the field's mouse region and keeps box drags from selecting it. Never put a search field at the bottom of a list or in the footer. The project picker is the one exception: its labelled `Search projects:` field shares the form `Field` of its create view.
- Text that is read rather than picked from (a background task's output) searches like a pager instead: `/` opens a one-row search at the bottom of the text, shown only while searching, typing jumps to the latest match with every match lit, Enter keeps the search, `n`/`N` move between matches, and Esc leaves the field, then clears the search, then goes back. It never filters the text.

## Selection

- The focused row is the list-cursor bar: `ui/list_cursor.rs` `style()` across the full row width (block-cursor colors, bold). No glyph cursors (`›`, `▸`, `>`) for focus.
- Draw the bar only through `list_cursor`: `paint(f, area)` fills a row area, `styles(highlighted)` / `styles_on(highlighted, bg)` give the `(text, dim)` styles of a row, `marker_style` styles the current-value marker on it. Never read `theme::block_cursor_bg`/`block_cursor_fg` outside `ui/theme/` and `ui/list_cursor.rs` (a unit test enforces it). Text-field carets are not list cursors: use `theme::block_caret` (TextArea-like fields) or `theme::fixed::input_caret` (compact `Input`-like fields).
- Horizontal options (dialog buttons) render each option as a ` label ` chip; the selected chip takes `list_cursor::style()`. Keep labels at the same columns when switching selection.
- The current value (the active model, theme, level, layer or session) is marked with `list_cursor::marker(true)` (`› `) in `list_cursor::current_color()`, in a two-column slot that stays blank (`list_cursor::BLANK`) on other rows.
- `(String, Style)` row renderers paint the full-width bar for rows where `list_cursor::is_bar` holds, and keep a span's own background instead of overwriting it.

## Colors

- Every color value lives in `src/ui/theme/`: theme-dependent colors in the theme palettes (`theme::foreground()`, `theme::muted_style()`, ...), fixed brand and terminal colors in `ui/theme/fixed.rs` (`ORANGE`, `LOADING_GRADIENT`, onboarding colors, `sgr::*` escape codes, the Monokai/Alabaster named palette via `fixed::named`), syntax colors in `ui/theme/syntax.rs`. A fixed color such as the brand orange is fine, but it is defined once there and imported everywhere else.
- Outside `src/ui/theme/`, never write `Color::Rgb(..)`, `Color::Indexed(..)`, a named `Color::*` variant or a raw SGR color code. When a screen needs a new color, add a named constant or theme accessor first. `tests/units/color_literals.rs` fails on any literal outside the theme module (only `update_prompt/ansi.rs`, which converts any `Color` to SGR, and test code are exempt).

## Borders

- Borders use ratatui's default square corners (`┌┐└┘`). Never set `BorderType::Rounded` or draw `╭╮╰╯`; `tests/units/border_corners.rs` fails on them under `src/`.

## Verification

- Any change to a hint, a key, a list behavior (wrap, back, digits, scroll, search, clicks) or a selection style is user-visible: update the affected `client-e2e` scenarios (`screen_contains`, key sequences, mouse coordinates) and regenerate their goldens as described in `vibe/cli-rust/AGENTS.md`. A new behavior gets its own scenario (for example `mcp/mcp_wrap_scroll`).
- Shared helpers carry their own unit tests (`tests/units/option_list.rs`, `option_clicks.rs`, `list_nav.rs`, `list_scroll.rs`, `search_field.rs`); extend them when a helper changes instead of testing the rule screen by screen.
- `tests/units/color_literals.rs` guards the color and list-cursor rules. Do not add exemptions to make it pass: move the color into `src/ui/theme/` or route the bar through `list_cursor`.
