//! UI state; the `ui` module renders a pure view over it.

use crate::clock::UiInstant;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::Arc;
use std::time::Instant;

use crate::post_ready::AccountReads;
use crate::server::{UserQuestion, UserQuestionRequest};
use ratatui::layout::{Position, Rect};
use ratatui::Frame;
use serde_json::Value;
use tokio::sync::mpsc::Sender;

use crate::cli::StartupResume;
use crate::commands::CommandEvent;
use crate::completion_manager::CompletionEntry;
use crate::config::ConfigField;
use crate::config_edit::ConfigEdit;
use crate::feedback::Feedback;
use crate::message_queue::QueueController;
use crate::selection::{
    BottomBarSelection, ClickChain, Granularity, Lines, Region, RegionId, RowSpan, ScrollTarget,
    TableCellHit, TableCellSelection,
};
use crate::transcript::Transcript;
use crate::trust_folders::TrustFolders;
use crate::turn_summary::Narrator;
use crate::ui;
use crate::ui::banner::Banner;
use crate::ui::loading::LoadingAnim;
use crate::utils::file_index::FileIndexHandle;
use crate::utils::history_manager::HistoryManager;
use crate::utils::startup_cache::StartupConfig;
use crate::utils::transcript_cache::{QueueSpacer, TranscriptCache};
use crate::voice::{Recording, TranscribeState, TranscriptionConfig, VoiceEvent};

#[derive(Clone, Copy, PartialEq, Default)]
pub enum Status {
    #[default]
    Starting,
    Failed,
    Ready,
    /// A turn is running since `since` (drives the elapsed counter).
    Generating {
        since: UiInstant,
    },
}

impl Status {
    /// Whether startup has finished and the session is up.
    pub fn is_started(self) -> bool {
        matches!(self, Self::Ready | Self::Generating { .. })
    }
}

/// A mouse selection in region-document cells (anchor = mouse-down, head = last drag).
#[derive(Clone)]
pub struct Selection {
    pub owner: RegionId,
    /// Where the press landed; resolve the selected rows through [`Selection::endpoints`].
    pub anchor: (u16, i32),
    /// Where the drag is; resolve the selected rows through [`Selection::endpoints`].
    pub head: (u16, i32),
    /// Set on release: the next render extracts the selected text and copies it.
    pub pending_copy: bool,
    /// Signed scroll speed while the drag stays near a scrollable-region edge.
    pub edge_scroll: i8,
    /// Scrolling document captured when the gesture began.
    pub scroll_target: ScrollTarget,
    /// Logical markdown table-cell range owning this gesture, if any.
    pub table_cell: Option<TableCellSelection>,
    /// The rows of the logical lines a paragraph gesture covers, soft wraps included.
    pub lines: Option<Lines>,
    /// Selected text cached at paint time so a copy key can read it without the
    /// frame buffer.
    pub text: String,
}

impl Selection {
    /// The points the selection flows between: a paragraph gesture runs from its first line's first row to its last line's last row.
    pub fn endpoints(&self) -> ((u16, i32), (u16, i32)) {
        let Some(Lines { anchor, head }) = self.lines else {
            return (self.anchor, self.head);
        };
        ((0, anchor.0.min(head.0)), (u16::MAX, anchor.1.max(head.1)))
    }
}

/// The surface owning a mouse selection; each maps screen cells its own way.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Surface {
    /// A selectable rendered region, identified independently from its mouse target.
    Region(RegionId),
    Composer,
    /// The bottom bar (working directory, model and token budget), a single selectable row.
    BottomBar,
}

/// Mouse text-selection state, shared by both surfaces (word selection in the
/// transcript and the composer's own multi-click).
#[derive(Default)]
pub struct SelectionState {
    /// Multi-click chain deciding `granularity`.
    pub chain: ClickChain,
    /// Granularity of the gesture in flight: char, word, or paragraph.
    pub granularity: Granularity,
    /// Surface owning the drag, or `None` while no button is down.
    pub drag: Option<Surface>,
    /// Active region selection in document cells, or `None`.
    pub region: Option<Selection>,
    /// Active bottom-bar selection (screen columns on the bar row), or `None`.
    pub bottom_bar: Option<BottomBarSelection>,
    /// Composer drag anchor (byte offset), kept so word/paragraph drags snap.
    pub composer_anchor: Option<usize>,
    /// Screen cell of the last press, so a drag over chrome does not toggle it.
    pub press: Option<(u16, u16)>,
    /// The region the last press tried to select in.
    pub press_owner: Option<RegionId>,
    /// Whether the pointer moved since the press (a drag, not a click).
    pub dragged: bool,
    /// A selection showed when the button went down.
    pub had_selection_at_press: bool,
}

use crate::ui::notice::Notice;

/// Notice severity, selecting its color.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Severity {
    Information,
    Warning,
    Error,
}

/// A prompt the client still owns end to end, used by the `/clear <prompt>` seed.
pub struct QueuedPrompt {
    pub text: String,
    pub message_id: String,
}

/// Text chat input state: the input buffer, caret, keyboard selection, and history.
/// Column remembered across consecutive Up/Down moves.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VerticalColumn {
    pub cursor: usize,
    pub input_len: usize,
    pub column: usize,
}

#[derive(Default)]
pub struct ChatInput {
    pub input: String,
    pub mode: crate::input_modes::InputMode,
    /// Caret position as a byte offset into `input` (always on a char boundary).
    /// Keyboard editing moves and edits here.
    pub cursor: usize,
    /// The fixed end of a keyboard text selection (byte offset), or `None` when
    /// nothing is selected. The selection spans `anchor..cursor`; a Shift-move
    /// sets it, a plain move clears it.
    pub anchor: Option<usize>,
    /// Explicit composer viewport top row. `None` follows the caret automatically.
    pub scroll: Option<u16>,
    /// Caret byte offset right after a history entry was loaded, or `None` when the
    /// chat input does not hold a recalled entry.
    pub cursor_pos_after_load: Option<usize>,
    /// Whether the caret has moved since a history entry was loaded. Once moved,
    /// Up/Down edit text instead of history.
    pub cursor_moved_since_load: bool,
    /// Column Up/Down aim at while only they move the caret; cleared on any other move or edit.
    pub vertical_column: Option<VerticalColumn>,
    /// Input history recalled with Up/Down, persisted to `$VIBE_HOME/vibehistory`.
    pub history: HistoryManager,
    pub edit_history: crate::edit_history::EditHistory,
    /// Accepted `/skill`, `@file`, and image mentions, drawn colored and edited atomically.
    pub mentions: crate::mentions::Mentions,
    /// Pasted images behind the `[Image #N]` placeholders typed or recalled into the input.
    pub pasted_images: crate::image_placeholders::PastedImages,
    /// Long pastes collapsed in the input, so sent prompts can keep them collapsed.
    pub collapsed_pastes: crate::collapsed_pastes::CollapsedPastes,
    /// The paste just collapsed or turned into mentions, which pasting it again
    /// undoes until the next edit.
    pub expandable_paste: Option<crate::long_paste::Offer>,
    /// Text removed by the last kill (Ctrl+K, Ctrl+U, Ctrl+W...), which Ctrl+Y yanks back.
    pub kill_buffer: String,
    /// The kill buffer holds whole lines, from a Vim linewise delete or yank, which `p` puts as lines.
    pub kill_linewise: bool,
    /// The composer as history recall found it, mentions and mode included,
    /// given back whole when Down leaves the recalled entries.
    pub recall_draft: Option<crate::edit_history::Snapshot>,
    /// The draft Ctrl+S set aside, given back after the next submit.
    pub stash: Option<crate::composer_stash::Stash>,
    /// When the last key reached the chat input, so a bottom-app that wants to
    /// replace it can wait for a pause first.
    pub last_keystroke: Option<UiInstant>,
}

impl ChatInput {
    pub fn normalize_positions(&mut self) {
        crate::chat_input::normalize_positions(&self.input, &mut self.cursor, &mut self.anchor);
    }
}

/// Session/turn lifecycle plus the startup projection shown before `ready`.
#[derive(Default)]
pub struct Session {
    pub session_id: Option<String>,
    /// The in-progress turn's id (from `turn/started`), needed to interrupt it. Write it only through `App::set_active_turn`.
    pub active_turn_id: Option<String>,
    /// An interrupt before any answer: once the turn completes, rewind it and refill the input.
    pub taking_back: bool,
    /// That take-back's rewind is sent and not answered yet, so the input holds its submissions.
    pub take_back_sent: bool,
    /// The running manual `!` commands; several run in parallel, with each other and with a turn.
    pub shell_operations: Vec<crate::commands::shell::ShellOperation>,
    pub status: Status,
    /// Working directory resolved once at startup; sent on `session/start` and shown in the footer.
    pub cwd: Option<String>,
    /// The folder the last `cwd::follow` left, for `/cd -`.
    pub previous_cwd: Option<String>,
    /// How the `!` shell reads quotes, from `initialize`; `None` from an older server.
    pub shell_syntax: Option<crate::shell_syntax::ShellSyntax>,
    /// The session and subagent ids Sessions page switches moved away from, each with its main session: their late callbacks are dropped.
    pub departed_sessions: Vec<(String, String)>,
    /// The latest `/cd`'s number: an older one asks no trust and shows no failure.
    pub cd_ticket: u64,
    /// The app-server-prepared worktree the session moved into (`--worktree`),
    /// tracked from the `worktree` transcript effect; follows the footer.
    pub worktree: Option<crate::worktree::WorktreeInfo>,
    /// The worktree THIS run's `--worktree` prepared, from the move announce:
    /// a resumed session's restored effect carries the original run's
    /// `created` verdict, so the exit cleanup pins this run's own.
    pub prepared_worktree: Option<crate::worktree::WorktreeInfo>,
    /// Context budget `(current_tokens, max_tokens)`; `(_, 0)` renders as empty.
    pub tokens: (u64, u64),
    /// A compaction reset the reading: the footer shows `–` until the next one.
    pub context_unmeasured: bool,
    /// This session's last reported context tokens: a drop from it to zero is a reset, not a reading.
    pub context_reading: u64,
    /// The session's PR/MR artifacts, latest first; the rail's PR item opens a window listing them.
    pub artifacts: Vec<crate::server::PublicSessionArtifact>,
    /// The session `artifacts` was read for; a switch away re-reads the list.
    pub artifacts_session: Option<String>,
    /// Artifacts whose status changed since the modal was last open; the bar marks them.
    pub artifacts_unseen: std::collections::HashSet<String>,
    pub stats: crate::server::SessionStats,
    /// The running turn's output tokens, for the loading line.
    pub turn_tokens: crate::turn_tokens::TurnTokens,
    pub startup_config: StartupConfig,
    pub startup_error: Option<String>,
    /// The `--continue`/`--resume` intent, consumed once after `ready`.
    pub startup_resume: StartupResume,
    /// The interactive CLI flags, resent on every resume.
    pub agent_config: crate::server::AgentConfig,
    /// User-facing CLI invocation used when constructing commands that re-launch Vibe.
    pub invocation: crate::invocation::Invocation,
    /// `--model` / `--thinking`, sent with the startup session only.
    pub start_model: crate::cli::StartModel,
    /// The positional `vibe <prompt>` argument, sent once startup has converged.
    pub initial_prompt: Option<String>,
    /// The workspace-trust gate opened during this startup.
    pub trust_prompted: bool,
    /// The `--resume` picker opened during this startup.
    pub resume_picker_shown: bool,
    /// Fresh interactive session with no initial prompt, `--continue`, or `--resume`.
    pub fresh_for_oidc_migration: bool,
    /// The launch's classification by the input its startup accepts.
    pub startup_input: crate::cli::StartupInput,
    /// Prompts queued before the startup Sessions page wait for its outcome instead of the fallback session.
    pub held_for_picker: bool,
    /// The shared app server attempt, reported once the session exists.
    pub shared_launch: Option<crate::shared_server::SharedLaunch>,
    /// Which app server this launch runs on, for crash reports and `vibe.startup`.
    pub server_mode: crate::shared_server::ServerMode,
    /// Catching up after a `connection/resync`.
    pub resync: crate::resync::Gate,
    /// `vibe.startup` properties held until the first frame is painted.
    pub startup_telemetry: Option<std::collections::BTreeMap<String, Value>>,
    /// Telemetry queued before the session id exists, flushed by `set_session_id`.
    pub held_telemetry: Vec<crate::telemetry::TelemetryEvent>,
    /// Whether the last turn failed or was interrupted, so `/retry` can re-run it.
    pub can_retry: bool,
    /// The rows a successful `/retry` replaces.
    pub retry_presentation: Option<crate::commands::retry::RetryPresentation>,
    /// The turn a resync read last settled `/retry` for: a later resync that reads it again
    /// leaves it, so its failure row shows once.
    pub resync_settled_turn: Option<String>,
    /// The turn Esc stopped tracking, until its `turn/completed`: a resync that finds its
    /// completion dropped settles `/retry` for it.
    pub interrupted_turn: Option<String>,
    /// Bumped by each runtime read and each `runtime/updated`: a read's answer applies only if
    /// nothing newer came since it was sent.
    pub runtime_generation: u64,
    /// Bumped by each `session/statsUpdated`: a runtime read sent before one keeps its meter.
    pub stats_generation: u64,
    /// Silent incomplete_stream retries spent.
    pub incomplete_stream_retries: u32,
    /// The mounted what's-new entry, dropped on the first submit.
    pub whats_new: Option<crate::startup::banners::WhatsNew>,
    /// Token usage snapshot at attach; the exit summary reports the delta
    /// against it.
    pub usage_baseline: Option<crate::server::TokenUsage>,
    /// Whether the server has session logging enabled for this session.
    pub session_log_enabled: bool,
    /// Whether the current session has been persisted to disk and can be passed to `--resume`.
    pub session_persisted: bool,
    /// The latest `runtime` value, for views that read it after the event.
    pub runtime: Value,
    /// The session's running background processes, from its latest state.
    pub background_tasks: Vec<crate::server::PublicBackgroundProcess>,
    /// What a running `wait` waits for, when the subagents and tasks name it.
    pub wait_target: Option<String>,
    /// The session's scheduled loops, soonest first, from its latest state and updates.
    pub loops: Vec<crate::server::ScheduledLoop>,
}

/// Transcript rendering state: content, scroll, per-entry caches, and chrome.
pub struct View {
    pub transcript: Transcript,
    /// Manual scroll-up offset; `0` pins to the newest content. Animated toward `scroll_target`.
    pub scroll: u16,
    /// Desired scroll-up offset; the rendered `scroll` eases toward this each frame.
    pub scroll_target: u16,
    /// Document height of the last frame (the viewport's when it fit); growth is added
    /// to the scroll offset while scrolled up, so streaming never moves the viewport.
    pub last_total: u16,
    /// Per-entry render-height cache, so scrolling and streaming don't re-wrap the whole transcript.
    pub transcript_cache: TranscriptCache,
    /// Bounded prepared Markdown retained across redraws for stable assistant entries.
    pub markdown_cache: ui::markdown::MarkdownCache,
    /// Unfolded entry ids and `tool-group:<first member id>` keys, including a lone call's future group.
    pub expanded: HashSet<String>,
    /// The `collapse_turn_details` config value: a settled turn's steps fold into a `Worked for` group.
    pub collapse_turn_details: bool,
    /// The Ctrl+O bulk fold state applied to every group and collapsible
    /// result body at once.
    pub tools_collapsed: bool,
    /// `/raw`: agent messages show their Markdown source instead of rendered Markdown.
    pub raw: bool,
    /// Per-frame hit map `(top, bottom, header, id)` in screen rows, used to route a click to its entry.
    pub entry_hitmap: Vec<(u16, u16, Option<u16>, String)>,
    /// Markdown links painted in the current frame, used for hover and click routing.
    pub link_hitmap: Vec<ui::markdown::Link>,
    /// The setup wizard's click targets painted this frame, for the hand; its state lives outside `App`.
    pub wizard_clicks: Vec<Rect>,
    /// Wide graphemes of the last frame, whose uncovered columns the next frame repaints.
    pub wide_cells: crate::wide_cells::WideCells,
    /// Per-frame border and edit-diff gutter columns of bordered entries: chrome, so selection and copy start after them.
    pub chrome_hitmap: Vec<crate::selection::RowChrome>,
    /// Per-frame outlines of folded-open groups: a click there folds the group, not the entry under it.
    pub outline_hitmap: Vec<ui::transcript::Outline>,
    /// Per-frame `[top, bottom)` screen rows of `/raw` agent messages: no chrome, selected from the first column.
    pub raw_hitmap: Vec<(u16, u16)>,
    /// Markdown table cells from the current layout, in document coordinates.
    pub table_hitmap: Vec<TableCellHit>,
    /// Banner cat area painted in the current frame; a click on it replays its round.
    pub banner_cat_area: Option<Rect>,
    /// Latest terminal mouse position, used to paint markdown-link hover state.
    pub mouse_position: Option<(u16, u16)>,
    /// Pointer shape last sent to the terminal, so hover only writes on change.
    pub pointer_shape: crate::pointer::Shape,
    /// The selectable region painted last frame, published by the visible screen.
    pub selection_region: Region,
    /// The active model's name on the composer's top border painted last frame, which a click opens `/model` on.
    pub model_area: Rect,
    /// The thinking level's cells at the end of `model_area`, empty when hidden.
    pub thinking_area: Rect,
    /// The mode label on the composer's top border painted last frame, which a click opens the mode picker on.
    pub mode_area: Rect,
    /// The working directory in the bottom bar painted last frame, which navigation mode copies.
    pub footer_cwd_area: Rect,
    /// The context gauge in the bottom bar painted last frame, which a click opens `/context` on.
    pub footer_tokens_area: Rect,
    /// The usage gauge in the bottom bar painted last frame, which a click opens `/usage` on.
    pub footer_usage_area: Rect,
    /// The loading-area row a drag can select, published by whichever screen
    /// paints it.
    pub loading_selection_region: Region,
    /// Soft-wrap rows of the working tip in the loading selection region.
    pub loading_selection_folds: crate::selection::Folds,
    /// The goal row a drag can select, published by whichever screen paints it.
    pub goal_selection_region: Region,
    /// The rail window's content a drag can select.
    pub rail_window_selection_region: Region,
    /// The box content a drag can select while a bottom app replaces the input box.
    pub bottom_app_selection_region: Region,
    /// Bottom-app box `(y, x0, x1)` cells painted as chrome (question option
    /// prefixes, scrollbars), so a selection never highlights or copies them.
    pub bottom_app_selection_chrome: Vec<RowSpan>,
    /// A box split in halves: the columns of its left and right half a selection keeps to, by the half its anchor is in.
    pub bottom_app_selection_halves: Option<(Rect, Rect)>,
    /// Bottom-app box rows that continue a wrapped line, so a copy rejoins them.
    pub bottom_app_selection_folds: crate::selection::Folds,
    /// The bottom app drawn last frame and its box rect, which own the box selection.
    pub bottom_app: Option<(crate::ui::bottom_app::Kind, Rect)>,
    /// The links painted in the bottom bar last frame (the sessions button, the cwd), for click routing.
    pub bottom_bar_links: Vec<ui::bottom_bar::BarLink>,
    /// Inclusive `(y, x0, x1)` cells inside the region that belong to no widget,
    /// so a drag never selects them: padding around and between widgets.
    pub selection_chrome: Vec<(u16, u16, u16)>,
    /// Hang indent cells of painted transcript rows, cut out of the highlight only.
    pub selection_hangs: Vec<(u16, u16, u16)>,
    /// Last rendered selectable-region scrollbar geometry for edge auto-scroll.
    pub selection_scrollbar: ui::scrollbar::State,
    /// Current chat input box, used to map mouse drags to the editor document.
    pub input_area: Rect,
    /// Mouse regions from the latest frame, bounded by the painted UI.
    pub mouse_regions: Vec<crate::mouse::MouseRegion>,
    /// Captured mouse gesture and scrollbar state.
    pub mouse: crate::mouse::MouseState,
    pub banner: Banner,
    /// The VS Code extension promo body, mounted before the messages area, so
    /// it renders under the banner.
    pub promo: Option<String>,
    /// Spinner glyph + label gradient state, ticked every 100ms while thinking.
    pub loading: LoadingAnim,
    /// A background slash command is fetching, so the loading area shows a
    /// hint-free `Loading` spinner.
    pub command_loading: bool,
    /// Shared phase for the 100 ms pulse on active reasoning and tool entries.
    pub pulse_frame: usize,
    /// The wave that crosses a copied selection.
    pub copy_light: crate::ui::copy_light::CopyLight,
    /// Screen cells a selection highlight covers this frame; a click target under one takes no click.
    pub selection_spans: Vec<crate::selection::region::RowSpan>,
    /// The whole frame, selectable where no other region claims a press.
    pub screen_selection_region: Region,
    /// Frame `(y, x0, x1)` cells painted as structure (borders, rules, scrollbars, blank margins), so a screen selection never highlights or copies them.
    pub screen_selection_chrome: Vec<RowSpan>,
    /// The target a screen selection started on and its area, which bounds the selection.
    pub screen_selection_pane: Option<(crate::mouse::MouseTarget, Rect)>,
    /// Current phase of the software block cursor's blink (toggled every 0.5s).
    pub cursor_on: bool,
    /// Chat input caret cell painted this frame, where dead-key and IME previews should draw.
    pub cursor_position: Option<Position>,
    /// Whether the terminal window holds focus; the caret stops blinking and
    /// stays dark while it does not.
    pub app_focus: bool,
    /// Entry index the next frame must bring to the top of the viewport,
    /// consumed by the render.
    pub scroll_to_entry: Option<usize>,
    /// Entry index the next frame scrolls just enough to show whole, consumed by the render.
    pub reveal_entry: Option<usize>,
    /// Entry index and painted rows of the prompt pinned over the transcript top last frame.
    pub sticky_prompt: Option<(usize, u16)>,
    /// Entry index and screen row of the steer pinned under that prompt last frame.
    pub sticky_steer: Option<(usize, u16)>,
    /// The `enable_sticky_prompt` config value.
    pub sticky_prompt_enabled: bool,
    /// Entry an expand/collapse toggle holds steady, consumed by the next render.
    pub scroll_anchor: Option<crate::utils::scroll::ScrollAnchor>,
    /// Per-frame `(index, viewport-relative top, height)` of each painted entry, bounded by the viewport.
    pub entry_rows: Vec<(usize, i32, u16)>,
    /// Whether the last transcript frame showed the document's first row.
    pub at_top: bool,
    /// Set by Home: the transcript top's scroll-up offset last frame, held while older history pages in.
    pub top_pin: Option<u16>,
    /// Rows the last transcript frame inserted above the queue to keep it at the bottom.
    pub queue_spacer: QueueSpacer,
}

impl Default for View {
    fn default() -> Self {
        let mut loading = LoadingAnim::default();
        loading.set_label(ui::loading::INITIALIZING_LOADING_STATUS);
        Self {
            transcript: Transcript::main(),
            scroll: 0,
            scroll_target: 0,
            last_total: 0,
            transcript_cache: TranscriptCache::default(),
            markdown_cache: ui::markdown::MarkdownCache::default(),
            expanded: HashSet::new(),
            collapse_turn_details: false,
            tools_collapsed: true,
            raw: false,
            entry_hitmap: Vec::new(),
            link_hitmap: Vec::new(),
            wizard_clicks: Vec::new(),
            wide_cells: Default::default(),
            chrome_hitmap: Vec::new(),
            outline_hitmap: Vec::new(),
            raw_hitmap: Vec::new(),
            table_hitmap: Vec::new(),
            banner_cat_area: None,
            mouse_position: None,
            pointer_shape: crate::pointer::Shape::default(),
            selection_region: Region::default(),
            model_area: Rect::default(),
            thinking_area: Rect::default(),
            mode_area: Rect::default(),
            footer_cwd_area: Rect::default(),
            footer_tokens_area: Rect::default(),
            footer_usage_area: Rect::default(),
            loading_selection_region: Region::default(),
            loading_selection_folds: crate::selection::Folds::default(),
            goal_selection_region: Region::default(),
            rail_window_selection_region: Region::default(),
            bottom_app_selection_region: Region::default(),
            bottom_app_selection_chrome: Vec::new(),
            bottom_app_selection_halves: None,
            bottom_app_selection_folds: crate::selection::Folds::default(),
            bottom_app: None,
            bottom_bar_links: Vec::new(),
            selection_chrome: Vec::new(),
            selection_hangs: Vec::new(),
            selection_scrollbar: ui::scrollbar::State::default(),
            input_area: Rect::default(),
            mouse_regions: Vec::new(),
            mouse: crate::mouse::MouseState::default(),
            banner: Banner::default(),
            promo: None,
            loading,
            command_loading: false,
            pulse_frame: 0,
            copy_light: crate::ui::copy_light::CopyLight::default(),
            selection_spans: Vec::new(),
            screen_selection_region: Region::default(),
            screen_selection_chrome: Vec::new(),
            screen_selection_pane: None,
            cursor_on: true,
            cursor_position: None,
            app_focus: true,
            scroll_to_entry: None,
            reveal_entry: None,
            sticky_prompt: None,
            sticky_steer: None,
            sticky_prompt_enabled: true,
            scroll_anchor: None,
            entry_rows: Vec::new(),
            at_top: false,
            top_pin: None,
            queue_spacer: QueueSpacer::default(),
        }
    }
}

/// The transcript's scroll offsets and Home's held top, put back when a session switch fails.
#[derive(Clone, Copy)]
pub struct ScrollState {
    scroll: u16,
    target: u16,
    top_pin: Option<u16>,
}

impl View {
    /// Show the newest content, releasing a top Home holds.
    pub fn to_bottom(&mut self) {
        self.scroll = 0;
        self.scroll_target = 0;
        self.top_pin = None;
    }

    pub fn scroll_state(&self) -> ScrollState {
        ScrollState {
            scroll: self.scroll,
            target: self.scroll_target,
            top_pin: self.top_pin,
        }
    }

    pub fn restore_scroll(&mut self, state: ScrollState) {
        self.scroll = state.scroll;
        self.scroll_target = state.target;
        self.top_pin = state.top_pin;
    }
}

/// Transient overlays: inline notice and quit confirm.
#[derive(Default)]
pub struct Overlays {
    /// Active inline notice: a confirmation fades on its timer, a refusal stays until the next key.
    pub notice: Option<Notice>,
    /// Shown under `notice` until the running turn ends: a pick saved for the next turn.
    pub next_turn: Option<Notice>,
    /// When the last unhandled Escape landed, so a second one within
    /// `DOUBLE_ESC_DELAY` clears the input or enters rewind mode.
    pub last_escape: Option<UiInstant>,
}

/// Shared `/` and `@` completion popup state.
#[derive(Default)]
pub struct Completion {
    /// User-invocable skills, shown as `/name` popup rows.
    pub skills: Vec<crate::skill::Skill>,
    /// The session's plugins, shown as `@name` popup rows.
    pub plugins: crate::completion_manager::plugin_entries::Offered,
    /// Files below `cwd`, maintained by a background watcher the handle owns.
    pub files: FileIndexHandle,
    /// Directories listed on demand for `@/`, `@~/`, `@./` and `@../` queries.
    pub dirs: crate::dir_complete::DirListings,
    /// Entries currently displayed by the shared `/` and `@` popup.
    pub entries: Vec<CompletionEntry>,
    /// Selected entry index in the completion popup (Up/Down, wrap-around).
    pub selected: usize,
    /// Top visual-line offset of the popup viewport, set by wheel/finger scroll.
    pub scroll: usize,
    /// Set on keyboard selection: the next render scrolls just enough to reveal it.
    pub reveal: bool,
    /// The arrows moved the highlight since the list last changed: Enter
    /// takes the highlighted entry rather than what was typed.
    pub picked: bool,
    /// Esc hides the current popup until the input changes again.
    pub dismissed: bool,
    /// Subfolders listed for the `/cd ` popup.
    pub cd_dirs: crate::dir_completion::Dirs,
}

/// Voice-mode state: config projection, recording lifecycle, and mic level.
#[derive(Default)]
pub struct Voice {
    /// Whether voice mode is on; gates Ctrl+T.
    pub mode_enabled: bool,
    /// Projected transcription config, `None` until `config/read` returns.
    pub transcription: Option<TranscriptionConfig>,
    /// Current recording lifecycle.
    pub transcribe_state: TranscribeState,
    /// Live mic level in `[0,1]`, written by the audio thread, read by the indicator.
    pub peak: Arc<AtomicU32>,
    /// The active recording handle, or `None` when idle.
    pub recording: Option<Recording>,
    /// Sender the recording pipeline uses to push transcript/state updates to the UI.
    pub tx: Option<Sender<VoiceEvent>>,
    /// Frame counter driving the flushing-indicator animation (advanced per voice tick).
    pub frame: usize,
    /// Per-recording analytics bookkeeping.
    pub tracking: crate::voice::tracking::RecordingTracking,
}

/// `/config` settings screen state (a full-screen page).
#[derive(Default)]
pub struct ConfigScreen {
    pub sandbox_available: bool,
    pub initial_path: Option<&'static str>,
    /// While set, the settings page covers the chat and Esc closes it.
    pub open: bool,
    /// The initial `config/fields/read` request is in flight.
    pub loading: bool,
    /// Field rows shown by the config screen, from `config/fields/read`.
    pub fields: Vec<ConfigField>,
    /// Writable persistence layers from `config/fields/read`.
    pub targets: Vec<String>,
    /// Sidebar groups: Common first, then the server's order.
    pub groups: Vec<crate::config::Group>,
    /// Highlighted group and the sidebar viewport.
    pub group_list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// The pane the arrows move in.
    pub pane: crate::config::Pane,
    /// The last draw showed one pane at a time (a narrow terminal).
    pub single_pane: bool,
    /// Highlighted field and the option-list viewport.
    pub list: crate::option_list::OptionList<crate::option_list::MultiAction>,
    /// Settings rows available above or beside the details on the last draw.
    pub list_rows: usize,
    /// Search field filtering the settings rows.
    pub search: crate::search_field::Search,
    /// Nested editor opened by Enter on a writable settings field.
    pub edit: Option<ConfigEdit>,
    /// A failure or refusal shown in place of the key hints until the next key.
    pub status: Option<Notice>,
    /// The highlighted setting's details, scrolled on their own.
    pub details: crate::pane_scroll::PaneScroll,
}

/// `/theme` picker state (a bottom-app).
#[derive(Default)]
pub struct ThemePicker {
    /// While set the picker replaces the input box: title, option list, hint.
    pub open: bool,
    /// Highlighted option (0 = `auto`, then `theme::ALL`) and the viewport.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Option index carrying the current configured name, including `auto`.
    pub current: usize,
    /// `theme::ALL` index to restore if the picker is cancelled (Esc).
    pub original: usize,
    /// Deadline of the pending debounced preview.
    pub preview_at: Option<Instant>,
}

/// Agents and approval policies: the runtime snapshot plus the Shift+Tab switch in flight.
#[derive(Default)]
pub struct Agents {
    /// Every agent from the runtime snapshot, in the server's discovery order.
    pub all: Vec<crate::server::AgentSummary>,
    /// The server's active agent.
    pub active: crate::server::AgentSummary,
    /// The approval policies Shift+Tab cycles, in the server's order.
    pub policies: Vec<crate::server::ApprovalPolicySummary>,
    /// The server's active approval policy.
    pub active_policy: crate::server::ApprovalPolicySummary,
    /// Session-wide auto-approve (`--yolo` or config), which survives a switch,
    /// as opposed to the YOLO policy's own.
    pub force_bypass_tool_permissions: bool,
    /// Name the last Shift+Tab asked for, painted before the server answers
    /// and re-used as the base of a coalesced press.
    pub desired: Option<String>,
    /// The last target the server refused; the next Shift+Tab cycles from it
    /// so a broken profile does not trap the cycle.
    pub refused: Option<String>,
    /// Whether a `session/approvalPolicy/update` is in flight.
    pub switch_active: bool,
    /// When the prompt spinner is due, or `None` once fired or cancelled.
    pub spinner_at: Option<UiInstant>,
    /// Whether the spinner has replaced the prompt marker.
    pub switching_indicator: bool,
    /// Spinner frame, advanced on the shared 100 ms tick.
    pub frame: usize,
}

/// A selectable model: `alias` is persisted, `display_name` is shown.
#[derive(Clone, Default)]
pub struct ModelOption {
    pub alias: String,
    pub display_name: String,
    /// The model's configured thinking level and the levels it offers.
    pub thinking: String,
    pub thinking_levels: Vec<String>,
    /// The provider key Vibe cannot resolve; a pick asks for it first.
    pub missing_api_key: Option<crate::server::MissingApiKey>,
    /// The model has configured prices, so a goal on it can have a cost budget.
    pub cost_budget_available: bool,
}

/// `/model` picker state (a bottom-app).
#[derive(Default)]
pub struct ModelPicker {
    /// While set the picker replaces the input box: title, option list, hint.
    pub open: bool,
    /// Highlighted visible row and the viewport.
    pub list: crate::option_list::OptionList<crate::option_list::MultiAction>,
    /// The `/` fuzzy filter over the rows; empty shows every model.
    pub search: crate::search_field::Search,
    /// Model snapshot from `runtime/read`, refreshed on `runtime/updated`.
    pub models: Vec<ModelOption>,
    /// The active model's alias (`activeModel.alias`).
    pub current_model: String,
    /// Whether the active model is pinned (`activeModelPinned`); unpinned = Default.
    pub is_pinned: bool,
    /// Display name of the default model, shown in the Default row hint.
    pub default_display_name: String,
    /// Alias the Default row resolves to (`defaultModelAlias`).
    pub default_alias: String,
    /// Models the plan locks, in catalog order: listed to upsell them, never picked.
    pub locked: Vec<ModelOption>,
    /// The locked model whose upgrade link Enter opened, for the line under the list.
    pub opened_upgrade: Option<String>,
    /// The locked models this opening already counted in `vibe.upsell.rendered`.
    pub rendered_upsells: std::collections::HashSet<String>,
    /// Catalog checks started by opening the picker that have not answered yet.
    pub checks_in_flight: usize,
}

/// The PR window the rail opens: the session's PR/MR links.
#[derive(Default)]
pub struct ArtifactsModal {
    /// The config turns PR monitoring on, so `/pr` is offered.
    pub enabled: bool,
    /// Highlighted artifact (latest first) and the viewport; a row has several actions (Enter, `c`, `f`).
    pub list: crate::option_list::OptionList<crate::option_list::MultiAction>,
    /// Option rows from the last render; PageUp/PageDown move by its height.
    pub list_area: ratatui::layout::Rect,
}

/// `/log-level` picker state (a bottom-app).
#[derive(Default)]
pub struct LogLevelPicker {
    /// While set the picker replaces the input box.
    pub open: bool,
    /// Highlighted level index into `LOG_LEVELS`.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Draft session-tier level; `None` means no override.
    pub session: Option<String>,
    /// Draft config-tier level; `None` means the field is unset.
    pub config: Option<String>,
    /// Which badge Enter toggles: `session` or `config`.
    pub focused_badge: &'static str,
    /// Painted badge rectangles from the last frame, for clicks.
    pub badges: Vec<(Rect, &'static str)>,
    /// The chain as it stood when the picker opened, for the diff on apply.
    pub chain: crate::observability::level::LogLevelChain,
}

/// `/thinking` picker state (a bottom-app).
pub struct ThinkingPicker {
    /// While set the picker replaces the input box.
    pub open: bool,
    /// Highlighted level index into `levels`.
    pub list: crate::option_list::OptionList<crate::option_list::MultiAction>,
    /// The active model's current thinking level (`activeModel.thinking`).
    pub current_level: String,
    /// The levels the active model offers (`activeModel.thinkingLevels`).
    pub levels: Vec<String>,
    /// A `/model` pick held until its chained thinking level is chosen or skipped.
    pub model_pick: Option<crate::thinking_picker::ModelPick>,
}

/// Rewind bottom-app state, including whether rewind mode is on.
#[derive(Default)]
pub struct Rewind {
    /// While set the panel replaces the input box and owns every key.
    pub open: bool,
    /// History entry id of the highlighted user message, or `None` when none is.
    pub entry_id: Option<String>,
    /// Walking back waits on an older history page.
    pub older: bool,
    /// `/rewind` started the wait and should warn if paging finishes with no targets.
    pub(crate) warn_empty: bool,
    /// Text of the highlighted user message, shown in the panel title.
    pub preview: crate::collapsed_pastes::Collapsed,
    /// Whether rewinding here would restore files (`session/rewind/read`).
    pub has_file_changes: bool,
    /// Which of the two option sets is shown: the action, then the persistence.
    pub step: crate::rewind::Step,
    /// The action step's answer, carried into the persistence step.
    pub restore_files: bool,
    /// Commands of the background processes that refused the rewind or the summary.
    pub processes: Vec<String>,
    /// Set from sending a rewind or a summary until its answer, even after `q`: the panel takes only `q` and does not reopen meanwhile.
    pub sending: bool,
    /// Highlighted option in the current step.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Whether conversation precedes the highlighted message (`hasEarlier`), so a summary up to it has something to summarize.
    pub has_earlier: bool,
    /// Instructions typed on a summarize option, guiding the summary.
    pub instructions: String,
}

/// `ask_user_question` bottom-app state.
#[derive(Default)]
pub struct QuestionApp {
    /// While set the app replaces the input box and owns every key.
    pub open: bool,
    /// Delivered questions waiting for the open one to close or for a pause in
    /// the user's typing, oldest first, as `(source, request)`.
    pub pending: VecDeque<(crate::question_app::QuestionSource, UserQuestionRequest)>,
    /// Loader label of the latest question callback (the server titles every question alike), restored after a switch drops another callback's label.
    pub title: Option<String>,
    /// Who the open app answers: a `user_input` callback or a local question.
    pub source: Option<crate::question_app::QuestionSource>,
    pub questions: Vec<UserQuestion>,
    pub footer_note: Option<String>,
    pub current_question_idx: usize,
    /// Cursor row (an option, then the free-text row, then the submit row)
    /// and the box viewport.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Saved answers by question index, as `(answer, is_other)`.
    pub answers: BTreeMap<usize, (String, bool)>,
    /// Ticked option indices per multi-select question.
    pub multi_selections: BTreeMap<usize, BTreeSet<usize>>,
    /// Free-text answers per question, kept while switching questions.
    pub other_texts: BTreeMap<usize, String>,
    /// Caret byte offset into the current question's free-text answer.
    pub other_cursor: usize,
    /// First visible wrapped row of the free-text field once it overflows.
    pub other_scroll: usize,
    /// `e` unlocked the submitted free-text answer, until the cursor leaves the row.
    pub other_unlocked: bool,
    /// Per-frame screen geometry of the free-text field, to map a click to the caret.
    pub other_field: Option<crate::question_app::OtherField>,
    /// Per-frame screen area of every visible question tab, for clicks.
    pub tab_areas: Vec<(usize, Rect)>,
    /// When the app opened, so buffered keys cannot answer it instantly.
    pub mount_time: Option<UiInstant>,
    /// The newest `eventId` received from each session, applied or held behind a resync read; each
    /// session numbers its own events. One number per session seen, never pruned: a session's
    /// question may come after its events were received (a subagent shown later, a `callback/call`
    /// waiting for room).
    pub received_events: HashMap<String, u64>,
    /// When each open or queued question was first asked, by `(session id, callback id)`: kept
    /// when a rejected answer reopens it, dropped once it closes.
    pub asked: HashMap<(String, String), Asked>,
    /// The answers sent and not replied to yet, by `(session id, callback id)`; a settlement
    /// meanwhile removes its answer, so a failed reply reopens nothing.
    pub answering: HashMap<(String, String), AnswerInFlight>,
    /// Answers sent so far, numbering each `AnswerInFlight`.
    pub answers_sent: u64,
}

/// A question answer sent and not replied to yet.
#[derive(Debug, Clone)]
pub struct AnswerInFlight {
    /// Its number, telling its reply from that of an earlier answer under the same callback id.
    pub answer: u64,
    /// The callback it answers.
    pub address: crate::server::CallbackAddress,
    /// When its question was first asked.
    pub first_asked: Asked,
}

/// When a question was first asked.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Asked {
    /// The newest `eventId` of the question's session received before its `callback/call`: a
    /// snapshot or settlement of that session at or before it predates the question.
    pub after: u64,
    /// The newest `eventId` of the shown session received before its `callback/call`: a subagent's
    /// status update, numbered in the shown session's events, at or before it predates the
    /// question.
    pub root_after: u64,
    /// The number of the resync read in flight when its `callback/call` came: the state of that
    /// read or an earlier one may predate it, and its session's events cannot tell when the
    /// question is a subagent's. A later read was sent after it came.
    pub during_read: Option<u64>,
}

/// `/mcp` browser state (a bottom-app).
#[derive(Default)]
pub struct MCPApp {
    pub search: crate::search_field::Search,
    /// The viewed source's tool search, cleared whenever a source opens.
    pub tool_search: crate::search_field::Search,
    /// While set the browser replaces the input box: title, option list, hint.
    pub open: bool,
    /// Latest `mcp/read` projection, refreshed by `mcp/refresh` and `mcp/toggle`.
    pub state: crate::server::MCPState,
    /// Last server-confirmed state, restored when a toggle is rejected.
    pub confirmed: crate::server::MCPState,
    /// A refresh is in flight; further refreshes are coalesced into it.
    pub refreshing: bool,
    /// When the open browser next re-discovers sources in the background.
    pub refresh_at: Option<UiInstant>,
    /// Source whose tools are listed, or `None` in the source list view.
    pub viewing_name: Option<String>,
    pub viewing_kind: Option<crate::server::MCPSourceKind>,
    /// Highlighted row index; headers and notes are skipped when navigating.
    pub list: crate::option_list::OptionList<crate::option_list::MultiAction>,
    /// The connector whose `connector_catalog/connect` is in flight, if any.
    pub connecting: Option<String>,
}

/// The identity and account reads `/whoami` renders, kept from the post-ready
/// fetch so the command answers without a round trip. Keyed on the active
/// model, since that decides which credential (if any) they describe.
#[derive(Default)]
pub struct WhoamiCache {
    model: Option<String>,
    reads: AccountReads,
    /// When the account was last read or asked for, to space the usage gauge's re-reads.
    read_at: Option<Instant>,
    /// The model the latest read was asked for, so a model switch asks once
    /// and an answer for an older ask is dropped.
    asked: Option<String>,
    /// When the latest read failed, so a retry waits a little instead of asking every frame.
    failed_at: Option<Instant>,
}

impl WhoamiCache {
    /// Keep `reads` for the `model` they were asked under, unless a later ask superseded it.
    pub fn store(&mut self, model: String, reads: AccountReads) {
        if self.asked.as_ref().is_some_and(|asked| *asked != model) {
            return;
        }
        self.asked = Some(model.clone());
        self.model = Some(model);
        self.reads = reads;
        self.failed_at = None;
        self.read_at.get_or_insert_with(crate::clock::real_now);
    }

    /// Forget a failed ask for `model` at `at`, so the next frame asks again
    /// once the retry delay passes; the last stored reads stay.
    pub fn failed(&mut self, model: &str, at: Instant) {
        if self.asked.as_deref() != Some(model) || self.model.as_deref() == Some(model) {
            return;
        }
        self.asked = self.model.clone();
        self.failed_at = Some(at);
    }

    pub fn failed_at(&self) -> Option<Instant> {
        self.failed_at
    }

    /// Record that the account is being read for `model` (startup, `/whoami`).
    pub fn ask(&mut self, model: String) {
        self.asked = Some(model);
    }

    pub fn read_at(&self) -> Option<Instant> {
        self.read_at
    }

    pub fn mark_read(&mut self, at: Instant, model: String) {
        self.read_at = Some(at);
        self.asked = Some(model);
    }

    /// Whether any read was asked for; until the post-ready fetch asks, it owns the account.
    pub fn has_asked(&self) -> bool {
        self.asked.is_some()
    }

    pub fn asked_for(&self, model: &str) -> bool {
        self.asked.as_deref() == Some(model)
    }

    pub fn hit(&self, model: &str) -> Option<&AccountReads> {
        (self.model.as_deref() == Some(model)).then_some(&self.reads)
    }

    /// The account read the rate-limit message consults, independent of the
    /// model it was read for.
    pub fn account(&self) -> &serde_json::Value {
        &self.reads.account
    }

    /// Drop cached account reads (e.g. after switching credentials to OIDC).
    pub fn clear(&mut self) {
        *self = Self::default();
    }
}

/// MCP OAuth bottom-app state.
#[derive(Default)]
pub struct MCPOAuthApp {
    /// While set the app replaces the input box and owns every key.
    pub open: bool,
    /// The server being authenticated, shown in the title.
    pub server_name: String,
    /// The URL the running login streamed back, or `None` before it arrives.
    pub auth_url: Option<String>,
    /// Whether "Manually show the URL" revealed it under the options.
    pub auth_url_visible: bool,
    /// Status prefixed to the help line.
    pub status_message: Option<String>,
    /// Whether an `mcp/login` is in flight, so `R` cannot start a second one.
    pub logging_in: bool,
    /// Whether the last login failed; the list then shows the retry note.
    pub failed: bool,
    /// Highlight among the three selectable action rows.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Login attempt counter, so a stale answer cannot settle a retry.
    pub generation: u64,
}

/// Connector auth bottom-app state.
#[derive(Default)]
pub struct ConnectorAuthApp {
    /// While set the app replaces the input box and owns every key.
    pub open: bool,
    /// The connector being authenticated, shown in the title.
    pub connector_name: String,
    /// Whether `connectors/auth/read` answered; before that the list is a note.
    pub fetched: bool,
    /// The connector's auth URL, or `None` when it needs no authentication.
    pub auth_url: Option<String>,
    /// Whether "Manually show the URL" revealed it under the options.
    pub auth_url_visible: bool,
    /// Status prefixed to the help line.
    pub status_message: Option<String>,
    /// Highlight among the three selectable action rows.
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    /// Open-attempt counter, so a stale worker answer cannot land.
    pub generation: u64,
}

#[derive(Default)]
pub struct App {
    pub credential_client: Option<Arc<crate::server::Client>>,
    pub terminal_notifier: crate::terminal_notifier::TerminalNotifier,
    pub program_resume: crate::program_resume::ProgramResume,
    pub terminal_cwd: crate::terminal_cwd::TerminalCwd,
    pub chat_input: ChatInput,
    pub vim: crate::vim::Vim,
    pub session: Session,
    pub agents: Agents,
    pub view: View,
    pub selection: SelectionState,
    pub overlays: Overlays,
    pub completion: Completion,
    /// The Ctrl+R prompt-history search the composer holds, if any.
    pub reverse_search: Option<crate::reverse_search::ReverseSearch>,
    pub paste_image: crate::paste_image::State,
    pub voice: Voice,
    pub voice_app: crate::voice_app::VoiceApp,
    pub branch_app: crate::branch_app::BranchApp,
    pub proxy_setup: crate::proxy_setup::ProxySetupApp,
    pub provider_key: crate::provider_key::ProviderKeyApp,
    pub config_screen: ConfigScreen,
    pub release_notes: crate::release_notes::State,
    pub theme_picker: ThemePicker,
    pub model_picker: ModelPicker,
    pub org_picker: crate::org_picker::OrgPickerState,
    pub log_level_picker: LogLevelPicker,
    pub thinking_picker: ThinkingPicker,
    pub mode_picker: crate::mode_picker::ModePicker,
    pub artifacts_modal: ArtifactsModal,
    /// The full-screen Sessions page.
    pub sessions_page: crate::sessions_page::SessionsPage,
    pub loops: crate::loops::LoopsApp,
    pub storage: crate::storage_panel::State,
    /// The latest written todo list, never seeded from history.
    pub todo_tracker: crate::todo_tracker::TodoTracker,
    pub todo_sidebar: crate::todo_tracker::TodoSidebar,
    /// The status rail on the loading row and its keyboard focus.
    pub rail: crate::rail::Rail,
    /// Navigation mode's cursor on the conversation.
    pub session_nav: crate::session_nav::SessionNav,
    /// Conversation search rail window state.
    pub transcript_search: crate::transcript_search::TranscriptSearch,
    /// The background tasks panel the rail's tasks item opens.
    pub tasks_panel: crate::tasks_panel::TasksPanel,
    /// The session goal, its panels and the resume choice.
    pub goal: crate::goal::State,
    pub rewind: Rewind,
    pub approval: crate::approval::State,
    pub question_app: QuestionApp,
    pub mcp: MCPApp,
    pub plugins: crate::plugins::State,
    /// The `/trusted-folders` bottom app.
    pub trusted_folders: crate::trusted_folders::State,
    /// The `/hooks` bottom app.
    pub hooks: crate::hooks::State,
    pub skills_browser: crate::skills_browser::State,
    /// The `/context` bottom app.
    pub context_app: crate::context_app::State,
    /// The `/scratchpad` bottom app.
    pub scratchpad: crate::scratchpad::State,
    /// The `/usage` bottom app.
    pub usage_app: crate::usage_app::State,
    /// The `/btw` side question and its answer.
    pub side_question: crate::side_question::State,
    pub mcp_oauth: MCPOAuthApp,
    pub connector_auth: ConnectorAuthApp,
    /// Phase 1 soft opt-in prompt to migrate a stored Vibe API key to OIDC.
    pub oidc_migration: crate::oidc_migration::OidcMigrationApp,
    /// Interactive 401 -> OIDC sign-in recovery prompt.
    pub oidc_recovery: crate::oidc_recovery::OidcRecoveryApp,
    /// The pre-session workspace-trust gate.
    pub trust: TrustFolders,
    /// The server-gated rating prompt shown beside the loading area.
    pub feedback: Feedback,
    /// Occasional tips shown while waiting on a long turn or after a reply.
    pub user_hints: crate::user_hints::UserHints,
    /// Narrator read-aloud state and its turn summary tracker.
    pub narrator: Narrator,
    /// The app server's accepted prompt queue and its selection/edit mode.
    pub queue: QueueController,
    /// Ctrl+C / Ctrl+D double-press quit confirmation.
    pub quit: crate::quit_manager::QuitManager,
    /// Widget answers to async requests, applied by the main event loop.
    pub events: Option<crate::ui_event::Sender>,
    /// Async slash-command results, reduced by the main event loop.
    pub command_tx: Option<tokio::sync::mpsc::Sender<CommandEvent>>,
    /// Analytics events queued by the reducer, sent by the main event loop.
    pub telemetry_tx: Option<tokio::sync::mpsc::Sender<crate::telemetry::TelemetryEvent>>,
    /// Identity and account reads reused by `/whoami`.
    pub whoami: WhoamiCache,
    /// Handle to the `/stress` firehose task, or `None` when it is off. A second
    /// `/stress` aborts it.
    pub stress: Option<tokio::task::JoinHandle<()>>,
    /// The session operation in flight, which gates commands and stamps its reply.
    pub operation: Option<crate::operation::Operation>,
    /// The last ticket handed to an operation.
    pub operation_tickets: u64,
    /// Actions that cannot run yet, in the order the user typed them.
    pub waiting: std::collections::VecDeque<crate::commands::waiting::Waiting>,
    /// A `/clear` the screen already shows, until the server answers it.
    pub clearing: Option<crate::commands::clear::Clearing>,
    /// Ctrl+Z requested suspend; the event loop performs the SIGTSTP cycle.
    pub suspend_requested: bool,
    /// Post-exit message printed on stdout after the TUI restores (e.g. `/logout`).
    pub exit_message: Option<String>,
    /// Ctrl+G requested the external editor; the event loop hands it the terminal.
    pub external_editor_requested: bool,
    /// A file to open in the external editor as it is, such as a skill's `SKILL.md`.
    pub external_editor_file: Option<std::path::PathBuf>,
    /// App-server child exited unexpectedly (stdout EOF during steady state).
    pub server_closed: bool,
    /// Reconnecting to the shared app server after it died: where it was, the attempts left.
    pub reconnect: crate::shared_server::reconnect::Reconnect,
    /// Sub-agents view state: child sessions, the status list, the viewed child.
    pub subagents: crate::subagents::Subagents,
    /// Older history paged in once the transcript is scrolled to its top.
    pub older_history: crate::older_history::OlderHistory,
    /// Config validation warnings already shown.
    pub shown_config_warnings: HashSet<String>,
    /// The startup warnings box, filled until the first turn.
    pub startup_notices: crate::notices::StartupNotices,
    /// The last key was Ctrl+X over a tmux warning, so `h` now hides it.
    pub tmux_hint_armed: bool,
    /// The tmux Shift+Enter warning in the startup box, which names the config lines missing at startup.
    pub tmux_keys_hint: Option<String>,
    /// The `/debug` console: a right-docked live view of the session logs.
    pub debug_console: crate::debug_console::DebugConsole,
    /// The popup previewing the file a hovered transcript link points to.
    pub code_preview: crate::code_preview::CodePreview,
}

impl App {
    /// Whether `session_id` is the attached session.
    pub fn is_session(&self, session_id: &str) -> bool {
        self.session.session_id.as_deref() == Some(session_id)
    }

    pub fn set_session_id(&mut self, session_id: String) {
        if self.session.session_id.as_deref() != Some(session_id.as_str()) {
            self.terminal_notifier.drop_run_report();
            self.branch_app = Default::default();
            crate::program_status::reset_shell(self);
            self.terminal_notifier.clear_outcome();
            // The retry offer names the previous session's turn and rows.
            crate::commands::retry::cancel(self);
            crate::rewind::cancel_older(self);
            self.session.resync_settled_turn = None;
            self.session.interrupted_turn = None;
            // A session switch starts a new log: drop the old session's lines
            // and paging offset so the console repopulates from the new one.
            crate::debug_console::clear_session(&mut self.debug_console);
            // The old session's PRs/MRs go with it; `artifacts::follow_session` reads the new ones.
            self.session.artifacts.clear();
            self.session.artifacts_session = None;
            self.session.artifacts_unseen.clear();
            crate::artifacts_modal::close(self);
            // The old session's background work is not the new one's.
            self.session.background_tasks.clear();
            self.tasks_panel.close_output();
            self.session.wait_target = None;
            self.session.loops.clear();
            crate::loops::close(self);
            // The notes shown and their editor copies are the old session's.
            crate::scratchpad::session_changed(self);
            crate::side_question::reset(self);
            self.session.taking_back = false;
            self.session.take_back_sent = false;
            self.session.session_persisted = false;
            self.session.context_unmeasured = false;
            self.session.context_reading = 0;
        }
        // The console's poll task reads the current id on every tick.
        if let Some(session_tx) = &self.debug_console.session_tx {
            let _ = session_tx.send(session_id.clone());
        }
        self.session.session_id = Some(session_id);
        // Background emitters can queue before the handshake lands.
        for event in self.session.held_telemetry.drain(..) {
            crate::telemetry::enqueue(self.telemetry_tx.as_ref(), event.name, event.properties);
        }
    }

    /// Track `turn` as the running one, or none; the transcript keeps the groups of its running calls live.
    pub fn set_active_turn(&mut self, turn: Option<String>) {
        self.view.transcript.set_active_turn(turn.clone());
        self.session.active_turn_id = turn;
    }

    /// Transition status; entering `Generating` resets the spinner, re-entering keeps the original start.
    pub fn set_status(&mut self, status: Status) {
        if !matches!(status, Status::Generating { .. }) {
            self.user_hints.clear_working();
        }
        if matches!(status, Status::Generating { .. }) {
            self.terminal_notifier.clear_outcome();
        }
        // A failed start never runs the waiting actions, so the queue header stops naming them.
        if matches!(status, Status::Failed) {
            self.waiting.clear();
        }
        if matches!(self.session.status, Status::Generating { .. }) && status == Status::Ready {
            crate::commands::shell::take_loading_line(self);
        }
        match (self.session.status, status) {
            (Status::Generating { .. }, Status::Generating { .. }) => {}
            (_, Status::Generating { .. }) => {
                self.restart_loading();
                self.session.status = status;
            }
            _ => self.session.status = status,
        }
    }

    /// Whether a question or an approval is open or queued, so the loader waits on the user.
    pub fn callback_waiting(&self) -> bool {
        crate::question_app::question_callback_active(self)
            || self.approval.active.is_some()
            || self.approval.has_pending()
    }

    /// Whether a switch moved away from `session_id`: a callback it still sends comes back when it is resumed.
    pub fn departed_session(&self, session_id: Option<&str>) -> bool {
        session_id.is_some_and(|id| {
            self.session
                .departed_sessions
                .iter()
                .any(|(gone, _)| gone == id)
        })
    }

    /// Restart the spinner and its timer for a new job; a turn takes the line from a slash command's.
    pub fn restart_loading(&mut self) {
        self.view.loading = LoadingAnim::default();
        if self.session.shell_operations.is_empty() {
            self.view.command_loading = false;
        }
    }

    /// Surface a working tip if the running turn's delay elapsed while the UI is calm.
    pub fn on_working_hint_due(&mut self) {
        let now = crate::clock::now();
        let ctx = crate::user_hints::context(self);
        let calm = crate::ui::user_hint::can_show_initial(self)
            && matches!(self.session.status, Status::Generating { .. });
        self.user_hints.on_working_due(now, ctx, calm);
    }

    /// True once state the replay harness cannot see has landed: startup
    /// finished, no config screen loading, no coalescing window armed. A running
    /// turn does not count: the harness releases its events itself.
    pub fn is_settled(&self) -> bool {
        // An open gate counts as settled: nothing of ours is in flight.
        (self.trust.open || !matches!(self.session.status, Status::Starting))
            && (!self.config_screen.open || !self.config_screen.loading)
            // A debounced theme preview repaints later; stay busy until it lands
            // so the captured frame shows the applied theme.
            && self.theme_picker.preview_at.is_none()
            // A scheduled child-transcript refresh owes the frame a re-fetch.
            && self.subagents.refresh_at.is_none()
    }

    /// Only the main input ignores the shared blink phase when blinking is disabled.
    pub fn main_input_cursor_on(&self) -> bool {
        self.view.app_focus && (!self.session.startup_config.cursor_blink || self.view.cursor_on)
    }

    /// Follow terminal focus; unfocused carets stay hidden.
    pub fn set_app_focus(&mut self, focused: bool) {
        self.view.app_focus = focused;
        self.view.cursor_on = focused;
    }

    /// Terminal focus regained only lights the input while the composer owns
    /// it; a child view or the focused list keeps it off.
    pub fn set_app_focus_from_terminal(&mut self, focused: bool) {
        if !focused || (self.subagents.viewed_subagent_id.is_none() && !self.subagents.list.focused)
        {
            self.set_app_focus(focused);
        }
    }

    /// Show the hint-free `label` spinner while a slash command fetches, unless another job owns the line.
    pub fn begin_command_loading(&mut self, label: &str) {
        // A running shell command or turn keeps its own loading line.
        if !self.session.shell_operations.is_empty()
            || matches!(self.session.status, Status::Generating { .. })
        {
            return;
        }
        self.view.loading = LoadingAnim::default();
        self.view.loading.set_label(label);
        self.view.command_loading = true;
    }

    /// Render the whole UI; layout and per-region drawing live in `ui`.
    pub fn draw(&mut self, f: &mut Frame) {
        self.chat_input.normalize_positions();
        self.view.mouse_regions.clear();
        self.view.selection_spans.clear();
        crate::mouse::register_region(self, f.area(), crate::mouse::MouseTarget::Blocked);
        ui::draw(self, f);
        crate::terminal_hyperlinks::mark(
            self,
            f.buffer_mut(),
            crate::mouse::MouseTarget::Transcript,
        );
        self.view.wide_cells.refresh(f.buffer_mut());
    }
}

/// Seconds a voice notice line stays up, matching the copy notice.
const VOICE_NOTICE_SECS: u64 = 4;

impl App {
    /// True whenever a recording is in flight.
    pub fn recording_active(&self) -> bool {
        self.voice.transcribe_state != TranscribeState::Idle
    }

    /// Latest mic level in `[0,1]` for the recording indicator.
    pub fn current_peak(&self) -> f32 {
        f32::from_bits(self.voice.peak.load(Ordering::Relaxed))
    }

    /// Ctrl+T: start or stop recording.
    pub fn toggle_recording(&mut self) {
        match self.voice.transcribe_state {
            TranscribeState::Idle => self.start_recording(),
            TranscribeState::Recording => self.stop_recording(),
            TranscribeState::Flushing => {}
        }
    }

    /// Ctrl+O: flip the global fold state and apply it to every group and
    /// collapsible result body at once.
    pub fn toggle_tools(&mut self) {
        self.view.tools_collapsed = !self.view.tools_collapsed;
        let expand = !self.view.tools_collapsed;
        let viewed_child = self.subagents.viewed_subagent_id.clone();
        let mut expanded = std::mem::take(&mut self.view.expanded);
        let child = viewed_child
            .as_deref()
            .and_then(|child_id| self.subagents.transcripts.child(child_id));
        // A folded question or `!` command, and a paste shown in full, are the user's choice, which neither direction overrides.
        expanded.retain(|id| {
            crate::transcript::is_paste_key(id)
                || self.view.transcript.opens_unfolded(id)
                || child.is_some_and(|child| child.transcript.opens_unfolded(id))
        });
        if expand {
            for id in self.view.transcript.expandable_ids() {
                expanded.insert(id);
            }
            if self.view.collapse_turn_details {
                expanded.extend(self.view.transcript.details_keys());
            }
        }
        // Every mounted section flips; the viewed child's transcript is only
        // swapped in at render time, so its ids and cache are handled here — in
        // both directions, or a collapse keeps the cached expanded layout.
        if let Some(child) = viewed_child
            .as_deref()
            .and_then(|child_id| self.subagents.transcripts.child_mut(child_id))
        {
            if expand {
                expanded.extend(child.transcript.expandable_ids());
            }
            child.transcript_cache.invalidate_layout();
        }
        self.view.expanded = expanded;
        self.view.transcript_cache.invalidate_layout();
        self.view.scroll_anchor = crate::utils::scroll::bulk_toggle_anchor(
            self.view.scroll_target,
            &self.view.entry_rows,
            self.view.sticky_prompt.map_or(0, |(_, rows)| rows),
        );
    }

    /// History (re)builds consult the bulk fold state: while expanded,
    /// every rebuilt group, reasoning row and loop prompt mounts unfolded. Rebuilt
    /// tool results keep their collapsed default, so only group keys, reasoning
    /// and loop prompt ids join `expanded`. True rebuilds (resume, rewind) remount
    /// every widget fresh, so their callers clear `expanded` first; the
    /// mid-turn snapshot path keeps live widget state and stays insert-only.
    pub fn expand_rebuilt_tools(&mut self) {
        if self.view.tools_collapsed {
            return;
        }
        let mut expanded = std::mem::take(&mut self.view.expanded);
        for value in self.view.transcript.lines() {
            if let Some(group) = value.group.as_ref().filter(|group| group.first) {
                expanded.insert(group.key.clone());
            }
            if self.view.collapse_turn_details {
                expanded.extend(self.view.transcript.details_key(value.id));
            }
            if value.fired_loop.is_some() || self.view.transcript.is_reasoning(value.id) {
                expanded.insert(value.id.to_owned());
            }
        }
        self.view.expanded = expanded;
        self.view.transcript_cache.invalidate_layout();
    }

    fn start_recording(&mut self) {
        let (Some(cfg), Some(tx)) = (self.voice.transcription.clone(), self.voice.tx.clone())
        else {
            return;
        };
        match crate::voice::start(
            &cfg,
            self.credential_client.clone(),
            self.voice.peak.clone(),
            tx,
        ) {
            Ok(rec) => {
                self.voice.recording = Some(rec);
                self.voice.transcribe_state = TranscribeState::Recording;
                self.voice.tracking.start();
            }
            Err(msg) => ui::notice::show_sticky(self, Severity::Warning, &msg),
        }
    }

    /// Signal end-of-audio; the pipeline drains and later returns to idle.
    pub fn stop_recording(&mut self) {
        if self.voice.transcribe_state != TranscribeState::Recording {
            return;
        }
        if let Some(rec) = &self.voice.recording {
            rec.stop();
        }
        self.voice.tracking.mark_stopped();
        self.voice.transcribe_state = TranscribeState::Flushing;
    }

    /// Abort recording without a transcript.
    pub fn cancel_recording(&mut self) {
        if self.voice.transcribe_state == TranscribeState::Idle {
            return;
        }
        if let Some(rec) = self.voice.recording.take() {
            rec.cancel();
        }
        crate::telemetry::record(
            self,
            crate::telemetry::event::TRANSCRIPTION_CANCEL,
            self.voice.tracking.cancel_properties(),
        );
        self.voice.transcribe_state = TranscribeState::Idle;
    }

    /// Reduce a pipeline update: append transcript, surface notices, settle state.
    pub fn apply_voice_event(&mut self, ev: VoiceEvent) {
        match ev {
            VoiceEvent::TextDelta(text) => {
                self.voice.tracking.add_transcript(&text);
                self.chat_input.normalize_positions();
                let before = crate::edit_history::Snapshot::capture(&self.chat_input);
                self.chat_input.anchor = None;
                self.chat_input.scroll = None;
                crate::input::reset_history_state(self);
                crate::utils::input_edit::insert(
                    &mut self.chat_input.input,
                    &mut self.chat_input.cursor,
                    &text,
                );
                self.chat_input
                    .record_edit(before, true, crate::clock::now());
                crate::completion_manager::input_changed(self);
            }
            // A cancelled recording already reported; its late session is noise.
            VoiceEvent::SessionCreated(_)
                if self.voice.transcribe_state == TranscribeState::Idle => {}
            VoiceEvent::SessionCreated(request_id) => {
                self.voice.tracking.recording_id = request_id;
                crate::telemetry::record(
                    self,
                    crate::telemetry::event::TRANSCRIPTION_START,
                    self.voice.tracking.start_properties(),
                );
            }
            VoiceEvent::Notice(msg) => self.show_voice_notice(msg),
            VoiceEvent::Error(msg) => {
                crate::telemetry::record(
                    self,
                    crate::telemetry::event::TRANSCRIPTION_ERROR,
                    self.voice.tracking.error_properties(&msg),
                );
                self.voice.recording = None;
                self.voice.transcribe_state = TranscribeState::Idle;
                let message = format!("Voice transcription failed: {msg}");
                crate::notices::inline(self, Severity::Error, &message);
            }
            VoiceEvent::Finished => {
                crate::telemetry::record(
                    self,
                    crate::telemetry::event::TRANSCRIPTION_DONE,
                    self.voice.tracking.done_properties(),
                );
                self.voice.recording = None;
                self.voice.transcribe_state = TranscribeState::Idle;
            }
        }
    }

    fn show_voice_notice(&mut self, text: String) {
        ui::notice::show(self, Severity::Information, &text, VOICE_NOTICE_SECS);
    }
}
