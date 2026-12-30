//! Pure logic tests share one integration-test binary.
#![allow(clippy::disallowed_methods)] // Tests drive tasks directly; replay acks never run here.

/// Keep the units binary off the host clipboard: install the null sink.
#[ctor::ctor]
fn isolate_host_clipboard() {
    vibe_rs::clipboard::set_sink(std::sync::Arc::new(vibe_rs::clipboard::NullClipboard));
}

#[path = "common/mod.rs"]
mod common;

#[path = "units/agent_socket.rs"]
mod agent_socket;
#[path = "units/agent_switching.rs"]
mod agent_switching;
#[path = "units/app_server_crash.rs"]
mod app_server_crash;
#[path = "units/approval_keys.rs"]
mod approval_keys;
#[path = "units/approval_options.rs"]
mod approval_options;
#[path = "units/approval_outside_scope.rs"]
mod approval_outside_scope;
#[path = "units/approval_outside_scope_resize.rs"]
mod approval_outside_scope_resize;
#[path = "units/approval_resolved.rs"]
mod approval_resolved;
#[path = "units/approval_shell.rs"]
mod approval_shell;
#[path = "units/argument_hint.rs"]
mod argument_hint;
#[path = "units/artifacts.rs"]
mod artifacts;
#[path = "units/artifacts_actions.rs"]
mod artifacts_actions;
#[path = "units/artifacts_dismissed.rs"]
mod artifacts_dismissed;
#[path = "units/artifacts_guards.rs"]
mod artifacts_guards;
#[path = "units/artifacts_modal.rs"]
mod artifacts_modal;
#[path = "units/auth_app_small_terminal.rs"]
mod auth_app_small_terminal;
#[path = "units/banner.rs"]
mod banner;
#[path = "units/bash_file_completion.rs"]
mod bash_file_completion;
#[path = "units/border_corners.rs"]
mod border_corners;
#[path = "units/bottom_bar_copy_path.rs"]
mod bottom_bar_copy_path;
#[path = "units/bottom_bar_layout.rs"]
mod bottom_bar_layout;
#[path = "units/bottom_bar_overflow.rs"]
mod bottom_bar_overflow;
#[path = "units/bottom_bar_selection.rs"]
mod bottom_bar_selection;
#[path = "units/bottom_bar_sessions_button.rs"]
mod bottom_bar_sessions_button;
#[path = "units/bounded_message.rs"]
mod bounded_message;
#[path = "units/builtin_skill_commands.rs"]
mod builtin_skill_commands;
#[path = "units/callback_kinds.rs"]
mod callback_kinds;
#[path = "units/callback_routing.rs"]
mod callback_routing;
#[path = "units/caret_focus.rs"]
mod caret_focus;
#[path = "units/cd_answers.rs"]
mod cd_answers;
#[path = "units/cd_resolve.rs"]
mod cd_resolve;
#[path = "units/check_upgrade_flags.rs"]
mod check_upgrade_flags;
#[path = "units/child_session_events.rs"]
mod child_session_events;
#[path = "units/clear_history.rs"]
mod clear_history;
#[path = "units/click_chain.rs"]
mod click_chain;
#[path = "units/clipboard_isolation.rs"]
mod clipboard_isolation;
#[path = "units/code_preview.rs"]
mod code_preview;
#[path = "units/code_preview_hover.rs"]
mod code_preview_hover;
#[path = "units/code_preview_telemetry.rs"]
mod code_preview_telemetry;
#[path = "units/code_preview_telemetry_close.rs"]
mod code_preview_telemetry_close;
#[path = "units/collapsed_pastes.rs"]
mod collapsed_pastes;
#[path = "units/color_literals.rs"]
mod color_literals;
#[path = "units/color_system.rs"]
mod color_system;
#[path = "units/command_parse.rs"]
mod command_parse;
#[path = "units/command_result_layout.rs"]
mod command_result_layout;
#[path = "units/command_submission.rs"]
mod command_submission;
#[path = "units/compact_handoff.rs"]
mod compact_handoff;
#[path = "units/compact_now.rs"]
mod compact_now;
#[path = "units/compaction_checkpoint.rs"]
mod compaction_checkpoint;
#[path = "units/completion_popup.rs"]
mod completion_popup;
#[path = "units/composer_blur.rs"]
mod composer_blur;
#[path = "units/composer_clicks.rs"]
mod composer_clicks;
#[path = "units/composer_history_edits.rs"]
mod composer_history_edits;
#[path = "units/composer_history_ownership.rs"]
mod composer_history_ownership;
#[path = "units/composer_loading_height.rs"]
mod composer_loading_height;
#[path = "units/composer_mentions.rs"]
mod composer_mentions;
#[path = "units/composer_model_click.rs"]
mod composer_model_click;
#[path = "units/composer_pastes.rs"]
mod composer_pastes;
#[path = "units/composer_stash_hint.rs"]
mod composer_stash_hint;
#[path = "units/composer_stash_recall.rs"]
mod composer_stash_recall;
#[path = "units/composer_yank.rs"]
mod composer_yank;
#[path = "units/config_edit_caret.rs"]
mod config_edit_caret;
#[path = "units/config_filter.rs"]
mod config_filter;
#[path = "units/config_panes.rs"]
mod config_panes;
#[path = "units/config_selection.rs"]
mod config_selection;
#[path = "units/config_write.rs"]
mod config_write;
#[path = "units/connection_resync.rs"]
mod connection_resync;
#[path = "units/connector_web.rs"]
mod connector_web;
#[path = "units/context_app.rs"]
mod context_app;
#[path = "units/context_bar.rs"]
mod context_bar;
#[path = "units/context_footer_click.rs"]
mod context_footer_click;
#[path = "units/copy_light.rs"]
mod copy_light;
#[path = "units/count_format.rs"]
mod count_format;
#[path = "units/credentials.rs"]
mod credentials;
#[path = "units/cron_effect.rs"]
mod cron_effect;
#[path = "units/crossterm_keys.rs"]
mod crossterm_keys;
#[path = "units/cwd_follow.rs"]
mod cwd_follow;
#[path = "units/debug_console.rs"]
mod debug_console;
#[path = "units/denied_tool_label.rs"]
mod denied_tool_label;
#[path = "units/departed_session_callbacks.rs"]
mod departed_session_callbacks;
#[path = "units/dir_complete.rs"]
mod dir_complete;
#[path = "units/dir_completion.rs"]
mod dir_completion;
#[path = "units/dir_listings.rs"]
mod dir_listings;
#[path = "units/dotenv.rs"]
mod dotenv;
#[path = "units/double_escape.rs"]
mod double_escape;
#[path = "units/drawn.rs"]
mod drawn;
#[path = "units/edit_history.rs"]
mod edit_history;
#[path = "units/effect_entry.rs"]
mod effect_entry;
#[path = "units/effect_output.rs"]
mod effect_output;
#[path = "units/emacs_line_keys.rs"]
mod emacs_line_keys;
#[path = "units/event_loop_reconnect.rs"]
mod event_loop_reconnect;
#[path = "units/event_loop_reconnect_watch.rs"]
mod event_loop_reconnect_watch;
#[path = "units/execution_control_flags.rs"]
mod execution_control_flags;
#[path = "units/export_command.rs"]
mod export_command;
#[path = "units/export_history.rs"]
mod export_history;
#[path = "units/external_editor.rs"]
mod external_editor;
#[path = "units/feedback_echo.rs"]
mod feedback_echo;
#[path = "units/feedback_support.rs"]
mod feedback_support;
#[path = "units/fence_copy.rs"]
mod fence_copy;
#[path = "units/file_autocomplete_gate.rs"]
mod file_autocomplete_gate;
#[path = "units/file_index_cap.rs"]
mod file_index_cap;
#[path = "units/file_index_events.rs"]
mod file_index_events;
#[path = "units/file_index_feed.rs"]
mod file_index_feed;
#[path = "units/file_index_metrics.rs"]
mod file_index_metrics;
#[path = "units/file_index_rescan_ignore.rs"]
mod file_index_rescan_ignore;
#[path = "units/file_mention_matching.rs"]
mod file_mention_matching;
#[path = "units/file_mention_unicode.rs"]
mod file_mention_unicode;
#[path = "units/focus.rs"]
mod focus;
#[path = "units/fold_clicks.rs"]
mod fold_clicks;
#[path = "units/footer_gauge.rs"]
mod footer_gauge;
#[path = "units/foreign_session.rs"]
mod foreign_session;
#[path = "units/frames_oversized.rs"]
mod frames_oversized;
#[path = "units/goal.rs"]
mod goal;
#[path = "units/goal_cost.rs"]
mod goal_cost;
#[path = "units/goal_cost_budget.rs"]
mod goal_cost_budget;
#[path = "units/goal_edit_save.rs"]
mod goal_edit_save;
#[path = "units/goal_notice.rs"]
mod goal_notice;
#[path = "units/goal_panels.rs"]
mod goal_panels;
#[path = "units/goal_turn_end.rs"]
mod goal_turn_end;
#[path = "units/headless_cli_flags.rs"]
mod headless_cli_flags;
#[path = "units/headless_final_answer.rs"]
mod headless_final_answer;
#[path = "units/headless_logic.rs"]
mod headless_logic;
#[path = "units/headless_model.rs"]
mod headless_model;
#[path = "units/headless_prompt.rs"]
mod headless_prompt;
#[path = "units/headless_run.rs"]
mod headless_run;
#[path = "units/headless_startup.rs"]
mod headless_startup;
#[path = "units/headless_system_prompt.rs"]
mod headless_system_prompt;
#[path = "units/hints.rs"]
mod hints;
#[path = "units/history_loading.rs"]
mod history_loading;
#[path = "units/history_paging_keys.rs"]
mod history_paging_keys;
#[path = "units/history_wrapped_recall.rs"]
mod history_wrapped_recall;
#[path = "units/hook_notices.rs"]
mod hook_notices;
#[path = "units/hooks_browser.rs"]
mod hooks_browser;
#[path = "units/hover.rs"]
mod hover;
#[path = "units/hover_fields.rs"]
mod hover_fields;
#[path = "units/image_placeholders.rs"]
mod image_placeholders;
#[path = "units/image_prompt.rs"]
mod image_prompt;
#[path = "units/incomplete_stream_retry.rs"]
mod incomplete_stream_retry;
#[path = "units/inline_images.rs"]
mod inline_images;
#[path = "units/input_edit_keys.rs"]
mod input_edit_keys;
#[path = "units/input_line_edges.rs"]
mod input_line_edges;
#[path = "units/input_mode_edges.rs"]
mod input_mode_edges;
#[path = "units/input_modes.rs"]
mod input_modes;
#[path = "units/interactive_agent_config.rs"]
mod interactive_agent_config;
#[path = "units/interrupt_retry_hint.rs"]
mod interrupt_retry_hint;
#[path = "units/invocation.rs"]
mod invocation;
#[path = "units/jump_to_bottom.rs"]
mod jump_to_bottom;
#[path = "units/key_burst.rs"]
mod key_burst;
#[path = "units/launch.rs"]
mod launch;
#[path = "units/linked_lines_gaps.rs"]
mod linked_lines_gaps;
#[path = "units/list_nav.rs"]
mod list_nav;
#[path = "units/list_scroll.rs"]
mod list_scroll;
#[path = "units/literal_image_paste.rs"]
mod literal_image_paste;
#[path = "units/loading_frames.rs"]
mod loading_frames;
#[path = "units/loading_label_live_call.rs"]
mod loading_label_live_call;
#[path = "units/log_level_picker_layout.rs"]
mod log_level_picker_layout;
#[path = "units/logout.rs"]
mod logout;
#[path = "units/long_paste.rs"]
mod long_paste;
#[path = "units/loop_routing.rs"]
mod loop_routing;
#[path = "units/loops.rs"]
mod loops;
#[path = "units/loops_edit.rs"]
mod loops_edit;
#[path = "units/loops_form.rs"]
mod loops_form;
#[path = "units/loops_run.rs"]
mod loops_run;
#[path = "units/loops_telemetry.rs"]
mod loops_telemetry;
#[path = "units/markdown_cache.rs"]
mod markdown_cache;
#[path = "units/markdown_links.rs"]
mod markdown_links;
#[path = "units/markdown_list_blocks.rs"]
mod markdown_list_blocks;
#[path = "units/markdown_math.rs"]
mod markdown_math;
#[path = "units/markdown_math_display.rs"]
mod markdown_math_display;
#[path = "units/markdown_parse.rs"]
mod markdown_parse;
#[path = "units/markdown_plain.rs"]
mod markdown_plain;
#[path = "units/markdown_quotes_html.rs"]
mod markdown_quotes_html;
#[path = "units/markdown_table_layout.rs"]
mod markdown_table_layout;
#[path = "units/markdown_table_styles.rs"]
mod markdown_table_styles;
#[path = "units/mcp_add_args.rs"]
mod mcp_add_args;
#[path = "units/mcp_add_help.rs"]
mod mcp_add_help;
#[path = "units/mcp_browser.rs"]
mod mcp_browser;
#[path = "units/mcp_cli_parity.rs"]
mod mcp_cli_parity;
#[path = "units/mcp_filter.rs"]
mod mcp_filter;
#[path = "units/mcp_oauth.rs"]
mod mcp_oauth;
#[path = "units/mcp_open.rs"]
mod mcp_open;
#[path = "units/mcp_tool_search.rs"]
mod mcp_tool_search;
#[path = "units/message_queue.rs"]
mod message_queue;
#[path = "units/message_queue_delivery.rs"]
mod message_queue_delivery;
#[path = "units/message_queue_replacement.rs"]
mod message_queue_replacement;
#[path = "units/misc_state.rs"]
mod misc_state;
#[path = "units/mode_indicator.rs"]
mod mode_indicator;
#[path = "units/model_enforcement.rs"]
mod model_enforcement;
#[path = "units/model_picker.rs"]
mod model_picker;
#[path = "units/model_picker_locked.rs"]
mod model_picker_locked;
#[path = "units/model_selection.rs"]
mod model_selection;
#[path = "units/mouse_pixels.rs"]
mod mouse_pixels;
#[path = "units/mouse_routing.rs"]
mod mouse_routing;
#[path = "units/mutation_runtime.rs"]
mod mutation_runtime;
#[path = "units/narrator_audio.rs"]
mod narrator_audio;
#[path = "units/narrator_status.rs"]
mod narrator_status;
#[path = "units/navigation_letters.rs"]
mod navigation_letters;
#[path = "units/navigation_mode.rs"]
mod navigation_mode;
#[path = "units/notice_state.rs"]
mod notice_state;
#[path = "units/notices.rs"]
mod notices;
#[path = "units/notices_inline.rs"]
mod notices_inline;
#[path = "units/observability_memory.rs"]
mod observability_memory;
#[path = "units/observability_rotating.rs"]
mod observability_rotating;
#[path = "units/observability_scrub.rs"]
mod observability_scrub;
#[path = "units/observability_sentry_filter.rs"]
mod observability_sentry_filter;
#[path = "units/oidc_device_fallback.rs"]
mod oidc_device_fallback;
#[path = "units/oidc_device_switch.rs"]
mod oidc_device_switch;
#[path = "units/oidc_migration.rs"]
mod oidc_migration;
#[path = "units/oidc_migration_forced.rs"]
mod oidc_migration_forced;
#[path = "units/oidc_migration_forced_guards.rs"]
mod oidc_migration_forced_guards;
#[path = "units/oidc_recovery.rs"]
mod oidc_recovery;
#[path = "units/oidc_recovery_prompt.rs"]
mod oidc_recovery_prompt;
#[path = "units/oidc_tenant_picker.rs"]
mod oidc_tenant_picker;
#[path = "units/older_history.rs"]
mod older_history;
#[path = "units/onboarding_boot_pending.rs"]
mod onboarding_boot_pending;
#[path = "units/onboarding_context.rs"]
mod onboarding_context;
#[path = "units/onboarding_loop_guard.rs"]
mod onboarding_loop_guard;
#[path = "units/onboarding_pinned_console.rs"]
mod onboarding_pinned_console;
#[path = "units/onboarding_provider_choice.rs"]
mod onboarding_provider_choice;
#[path = "units/onboarding_screens.rs"]
mod onboarding_screens;
#[path = "units/onboarding_seed.rs"]
mod onboarding_seed;
#[path = "units/onboarding_selection.rs"]
mod onboarding_selection;
#[path = "units/onboarding_sign_in_flow.rs"]
mod onboarding_sign_in_flow;
#[path = "units/onboarding_small_terminal.rs"]
mod onboarding_small_terminal;
#[path = "units/onboarding_submit_choices.rs"]
mod onboarding_submit_choices;
#[path = "units/onboarding_whoami.rs"]
mod onboarding_whoami;
#[path = "units/operation_gate.rs"]
mod operation_gate;
#[path = "units/option_clicks.rs"]
mod option_clicks;
#[path = "units/option_drift.rs"]
mod option_drift;
#[path = "units/option_hover.rs"]
mod option_hover;
#[path = "units/option_list.rs"]
mod option_list;
#[path = "units/org_picker.rs"]
mod org_picker;
#[path = "units/paragraph_lines.rs"]
mod paragraph_lines;
#[path = "units/paste_folds.rs"]
mod paste_folds;
#[path = "units/paste_image.rs"]
mod paste_image;
#[path = "units/paste_image_clipboard.rs"]
mod paste_image_clipboard;
#[path = "units/paste_path.rs"]
mod paste_path;
#[path = "units/paste_path_list.rs"]
mod paste_path_list;
#[path = "units/paste_probe.rs"]
mod paste_probe;
#[path = "units/paused_queue_commands.rs"]
mod paused_queue_commands;
#[path = "units/pending_commands.rs"]
mod pending_commands;
#[path = "units/plugin_mention.rs"]
mod plugin_mention;
#[path = "units/plugins.rs"]
mod plugins;
#[path = "units/plugins_detail.rs"]
mod plugins_detail;
#[path = "units/plugins_toggle.rs"]
mod plugins_toggle;
#[path = "units/pointer_shape.rs"]
mod pointer_shape;
#[path = "units/provider_auth.rs"]
mod provider_auth;
#[path = "units/provider_key.rs"]
mod provider_key;
#[path = "units/provider_key_pick.rs"]
mod provider_key_pick;
#[path = "units/provider_key_telemetry.rs"]
mod provider_key_telemetry;
#[path = "units/proxy_setup.rs"]
mod proxy_setup;
#[path = "units/question_app.rs"]
mod question_app;
#[path = "units/question_app_answers.rs"]
mod question_app_answers;
#[path = "units/question_app_context.rs"]
mod question_app_context;
#[path = "units/question_app_free_text.rs"]
mod question_app_free_text;
#[path = "units/question_app_hide_other.rs"]
mod question_app_hide_other;
#[path = "units/question_app_input_keymap.rs"]
mod question_app_input_keymap;
#[path = "units/question_app_navigation.rs"]
mod question_app_navigation;
#[path = "units/question_app_number_keys.rs"]
mod question_app_number_keys;
#[path = "units/question_app_other_bar.rs"]
mod question_app_other_bar;
#[path = "units/question_app_paste.rs"]
mod question_app_paste;
#[path = "units/question_app_prefix_chrome.rs"]
mod question_app_prefix_chrome;
#[path = "units/question_app_settled.rs"]
mod question_app_settled;
#[path = "units/question_app_space_toggle.rs"]
mod question_app_space_toggle;
#[path = "units/question_app_stopped_subagent.rs"]
mod question_app_stopped_subagent;
#[path = "units/queue_edit_hold.rs"]
mod queue_edit_hold;
#[path = "units/queue_feedback_session.rs"]
mod queue_feedback_session;
#[path = "units/queue_hints.rs"]
mod queue_hints;
#[path = "units/queue_images.rs"]
mod queue_images;
#[path = "units/queue_one_by_one.rs"]
mod queue_one_by_one;
#[path = "units/queue_paused_after_interrupt.rs"]
mod queue_paused_after_interrupt;
#[path = "units/queue_promotion_settles.rs"]
mod queue_promotion_settles;
#[path = "units/queue_selection_flow.rs"]
mod queue_selection_flow;
#[path = "units/queue_spacer.rs"]
mod queue_spacer;
#[path = "units/queue_steer_failures.rs"]
mod queue_steer_failures;
#[path = "units/queued_compact.rs"]
mod queued_compact;
#[path = "units/quit_confirmation.rs"]
mod quit_confirmation;
#[path = "units/quit_manager_state.rs"]
mod quit_manager_state;
#[path = "units/reader_frame_split.rs"]
mod reader_frame_split;
#[path = "units/release_notes.rs"]
mod release_notes;
#[path = "units/release_notes_frame.rs"]
mod release_notes_frame;
#[path = "units/rename_usage.rs"]
mod rename_usage;
#[path = "units/render_helpers.rs"]
mod render_helpers;
#[path = "units/replay_drained.rs"]
mod replay_drained;
#[path = "units/resume_agent_config.rs"]
mod resume_agent_config;
#[path = "units/resync_backend.rs"]
mod resync_backend;
#[path = "units/resync_backend_frames.rs"]
mod resync_backend_frames;
#[path = "units/retry_ahead_of_paused_queue.rs"]
mod retry_ahead_of_paused_queue;
#[path = "units/retry_presentation.rs"]
mod retry_presentation;
#[path = "units/reverse_search.rs"]
mod reverse_search;
#[path = "units/rewind.rs"]
mod rewind;
#[path = "units/rewind_targets.rs"]
mod rewind_targets;
#[path = "units/rewind_unanswered.rs"]
mod rewind_unanswered;
#[path = "units/rpc_contract.rs"]
mod rpc_contract;
#[path = "units/rpc_error_frame.rs"]
mod rpc_error_frame;
#[path = "units/rpc_error_session_busy.rs"]
mod rpc_error_session_busy;
#[path = "units/run_export.rs"]
mod run_export;
#[path = "units/run_export_subagents.rs"]
mod run_export_subagents;
#[path = "units/runtime_refresh.rs"]
mod runtime_refresh;
#[path = "units/scheduled_loop_fired.rs"]
mod scheduled_loop_fired;
#[path = "units/scratchpad_app.rs"]
mod scratchpad_app;
#[path = "units/scroll_anchor.rs"]
mod scroll_anchor;
#[path = "units/scroll_pane.rs"]
mod scroll_pane;
#[path = "units/scroll_top_pin.rs"]
mod scroll_top_pin;
#[path = "units/scrollbar_drag.rs"]
mod scrollbar_drag;
#[path = "units/scrollbar_track_click.rs"]
mod scrollbar_track_click;
#[path = "units/search_field.rs"]
mod search_field;
#[path = "units/selection_folds.rs"]
mod selection_folds;
#[path = "units/selection_lost_release.rs"]
mod selection_lost_release;
#[path = "units/selection_prompt_marker.rs"]
mod selection_prompt_marker;
#[path = "units/selection_spans.rs"]
mod selection_spans;
#[path = "units/server_deadline.rs"]
mod server_deadline;
#[path = "units/server_notices.rs"]
mod server_notices;
#[path = "units/session_nav.rs"]
mod session_nav;
#[path = "units/session_nav_copy.rs"]
mod session_nav_copy;
#[path = "units/session_nav_landing.rs"]
mod session_nav_landing;
#[path = "units/session_nav_overlays.rs"]
mod session_nav_overlays;
#[path = "units/session_nav_plain.rs"]
mod session_nav_plain;
#[path = "units/session_nav_support.rs"]
mod session_nav_support;
#[path = "units/session_replace.rs"]
mod session_replace;
#[path = "units/sessions_hint.rs"]
mod sessions_hint;
#[path = "units/sessions_page_actions.rs"]
mod sessions_page_actions;
#[path = "units/sessions_page_folders.rs"]
mod sessions_page_folders;
#[path = "units/sessions_page_highlight.rs"]
mod sessions_page_highlight;
#[path = "units/sessions_page_leases.rs"]
mod sessions_page_leases;
#[path = "units/sessions_page_model.rs"]
mod sessions_page_model;
#[path = "units/sessions_page_outcomes.rs"]
mod sessions_page_outcomes;
#[path = "units/sessions_page_preview.rs"]
mod sessions_page_preview;
#[path = "units/sessions_page_rename.rs"]
mod sessions_page_rename;
#[path = "units/sessions_page_render.rs"]
mod sessions_page_render;
#[path = "units/sessions_page_reopen.rs"]
mod sessions_page_reopen;
#[path = "units/sessions_page_resume_policy.rs"]
mod sessions_page_resume_policy;
#[path = "units/sessions_page_selection.rs"]
mod sessions_page_selection;
#[path = "units/sessions_page_trigger.rs"]
mod sessions_page_trigger;
#[path = "units/settle.rs"]
mod settle;
#[path = "units/setup_entrypoint.rs"]
mod setup_entrypoint;
#[path = "units/setup_probe.rs"]
mod setup_probe;
#[path = "units/setup_welcome_gate.rs"]
mod setup_welcome_gate;
#[path = "units/setup_wire.rs"]
mod setup_wire;
#[path = "units/shared_server_client.rs"]
mod shared_server_client;
#[path = "units/shared_server_commands.rs"]
mod shared_server_commands;
#[path = "units/shared_server_env.rs"]
mod shared_server_env;
#[path = "units/shared_server_hello.rs"]
mod shared_server_hello;
#[path = "units/shared_server_host_ids.rs"]
mod shared_server_host_ids;
#[path = "units/shared_server_mode.rs"]
mod shared_server_mode;
#[path = "units/shared_server_paths.rs"]
mod shared_server_paths;
#[path = "units/shared_server_private_paths.rs"]
mod shared_server_private_paths;
#[path = "units/shared_server_reconnect.rs"]
mod shared_server_reconnect;
#[path = "units/shared_server_reconnect_drive.rs"]
mod shared_server_reconnect_drive;
#[path = "units/shared_server_registry.rs"]
mod shared_server_registry;
#[path = "units/shared_server_report.rs"]
mod shared_server_report;
#[path = "units/shared_server_spawn_failure.rs"]
mod shared_server_spawn_failure;
#[path = "units/shared_server_support.rs"]
mod shared_server_support;
#[path = "units/shared_server_windows_client.rs"]
mod shared_server_windows_client;
#[path = "units/shell_beside_turn.rs"]
mod shell_beside_turn;
#[path = "units/shell_submission.rs"]
mod shell_submission;
#[path = "units/shell_syntax.rs"]
mod shell_syntax;
#[path = "units/shift_tab.rs"]
mod shift_tab;
#[path = "units/side_question.rs"]
mod side_question;
#[path = "units/side_question_busy.rs"]
mod side_question_busy;
#[path = "units/skill.rs"]
mod skill;
#[path = "units/skill_mention_completion.rs"]
mod skill_mention_completion;
#[path = "units/skills_browser.rs"]
mod skills_browser;
#[path = "units/skills_browser_body.rs"]
mod skills_browser_body;
#[path = "units/skills_browser_clicks.rs"]
mod skills_browser_clicks;
#[path = "units/skills_browser_columns.rs"]
mod skills_browser_columns;
#[path = "units/skills_browser_deadline.rs"]
mod skills_browser_deadline;
#[path = "units/skills_browser_files.rs"]
mod skills_browser_files;
#[path = "units/skills_browser_follow.rs"]
mod skills_browser_follow;
#[path = "units/skills_browser_page.rs"]
mod skills_browser_page;
#[path = "units/skills_browser_page_keys.rs"]
mod skills_browser_page_keys;
#[path = "units/skills_browser_page_layout.rs"]
mod skills_browser_page_layout;
#[path = "units/skills_browser_pickers.rs"]
mod skills_browser_pickers;
#[path = "units/skills_browser_preview.rs"]
mod skills_browser_preview;
#[path = "units/skills_browser_remove.rs"]
mod skills_browser_remove;
#[path = "units/skills_browser_rows.rs"]
mod skills_browser_rows;
#[path = "units/skills_browser_same_name.rs"]
mod skills_browser_same_name;
#[path = "units/skills_browser_selection.rs"]
mod skills_browser_selection;
#[path = "units/skills_browser_support.rs"]
mod skills_browser_support;
#[path = "units/skills_browser_tabs.rs"]
mod skills_browser_tabs;
#[path = "units/skills_browser_tracking.rs"]
mod skills_browser_tracking;
#[path = "units/skills_wire.rs"]
mod skills_wire;
#[path = "units/slash_completion.rs"]
mod slash_completion;
#[path = "units/startup_cache.rs"]
mod startup_cache;
#[path = "units/startup_failure.rs"]
mod startup_failure;
#[path = "units/startup_input.rs"]
mod startup_input;
#[path = "units/startup_resume_intent.rs"]
mod startup_resume_intent;
#[path = "units/sticky_prompt.rs"]
mod sticky_prompt;
#[path = "units/sticky_prompt_hover.rs"]
mod sticky_prompt_hover;
#[path = "units/storage_broken.rs"]
mod storage_broken;
#[path = "units/storage_busy.rs"]
mod storage_busy;
#[path = "units/storage_clean_progress.rs"]
mod storage_clean_progress;
#[path = "units/storage_delete.rs"]
mod storage_delete;
#[path = "units/storage_flag.rs"]
mod storage_flag;
#[path = "units/storage_kept_names.rs"]
mod storage_kept_names;
#[path = "units/storage_leftovers.rs"]
mod storage_leftovers;
#[path = "units/storage_panel.rs"]
mod storage_panel;
#[path = "units/storage_review_prune.rs"]
mod storage_review_prune;
#[path = "units/storage_telemetry.rs"]
mod storage_telemetry;
#[path = "units/stream_client.rs"]
mod stream_client;
#[path = "units/stress_command.rs"]
mod stress_command;
#[path = "units/subagent_notification.rs"]
mod subagent_notification;
#[path = "units/suspend_key.rs"]
mod suspend_key;
#[path = "units/system_proxy.rs"]
mod system_proxy;
#[path = "units/tab_bar.rs"]
mod tab_bar;
#[path = "units/tab_cells.rs"]
mod tab_cells;
#[path = "units/table_cell_glyphs.rs"]
mod table_cell_glyphs;
#[path = "units/table_cell_rectangle.rs"]
mod table_cell_rectangle;
#[path = "units/terminal_cwd.rs"]
mod terminal_cwd;
#[path = "units/terminal_notifier.rs"]
mod terminal_notifier;
#[path = "units/tmux_focus.rs"]
mod tmux_focus;
#[path = "units/tmux_keys.rs"]
mod tmux_keys;
#[path = "units/todo_tracker.rs"]
mod todo_tracker;
#[path = "units/transcript_row_cap.rs"]
mod transcript_row_cap;
#[path = "units/transcript_snapshot_order.rs"]
mod transcript_snapshot_order;
#[path = "units/trust_folder_copy.rs"]
mod trust_folder_copy;
#[path = "units/trust_folder_keys.rs"]
mod trust_folder_keys;
#[path = "units/trust_folder_margin.rs"]
mod trust_folder_margin;
#[path = "units/trust_folder_selection.rs"]
mod trust_folder_selection;
#[path = "units/trust_folder_small_terminal.rs"]
mod trust_folder_small_terminal;
#[path = "units/turn_tokens.rs"]
mod turn_tokens;
#[path = "units/whats_new_dismiss.rs"]
mod whats_new_dismiss;
#[path = "units/worktree.rs"]
mod worktree;
#[path = "units/zero_width_graphemes.rs"]
mod zero_width_graphemes;

#[path = "units/subagent_click.rs"]
mod subagent_click;
#[path = "units/subagent_list.rs"]
mod subagent_list;
#[path = "units/subagent_sessions.rs"]
mod subagent_sessions;
#[path = "units/subagent_stop.rs"]
mod subagent_stop;
#[path = "units/subagent_transcript.rs"]
mod subagent_transcript;
#[path = "units/subagent_view_keys.rs"]
mod subagent_view_keys;
#[path = "units/support.rs"]
mod support;
#[path = "units/telemetry_environment.rs"]
mod telemetry_environment;
#[path = "units/telemetry_events.rs"]
mod telemetry_events;
#[path = "units/terminal_detect.rs"]
mod terminal_detect;
#[path = "units/terminal_input_filter.rs"]
mod terminal_input_filter;
#[path = "units/terminal_key.rs"]
mod terminal_key;
#[path = "units/terminal_probe.rs"]
mod terminal_probe;
#[path = "units/terminal_read.rs"]
mod terminal_read;
#[path = "units/theme_detection.rs"]
mod theme_detection;
#[path = "units/theme_scrollbar.rs"]
mod theme_scrollbar;
#[path = "units/thinking_picker.rs"]
mod thinking_picker;
#[path = "units/todo_sidebar_close.rs"]
mod todo_sidebar_close;
#[path = "units/toggle_scroll.rs"]
mod toggle_scroll;
#[path = "units/tool_group_duration.rs"]
mod tool_group_duration;
#[path = "units/tool_group_membership.rs"]
mod tool_group_membership;
#[path = "units/tool_group_stream.rs"]
mod tool_group_stream;
#[path = "units/transcript_diff.rs"]
mod transcript_diff;
#[path = "units/transcript_images.rs"]
mod transcript_images;
#[path = "units/transcript_patch.rs"]
mod transcript_patch;
#[path = "units/transcript_search.rs"]
mod transcript_search;
#[path = "units/transcript_search_edge.rs"]
mod transcript_search_edge;
#[path = "units/transcript_tool_group.rs"]
mod transcript_tool_group;
#[path = "units/trust_gate.rs"]
mod trust_gate;
#[path = "units/trusted_folders_add.rs"]
mod trusted_folders_add;
#[path = "units/tts_request.rs"]
mod tts_request;
#[path = "units/turn_counter.rs"]
mod turn_counter;
#[path = "units/turn_details.rs"]
mod turn_details;
#[path = "units/turn_error_message.rs"]
mod turn_error_message;
#[path = "units/typeahead.rs"]
mod typeahead;
#[path = "units/unsolicited_turn.rs"]
mod unsolicited_turn;
#[path = "units/update_brew_oracle.rs"]
mod update_brew_oracle;
#[path = "units/update_progress.rs"]
mod update_progress;
#[path = "units/update_progress_fuzz.rs"]
mod update_progress_fuzz;
#[path = "units/update_prompt.rs"]
mod update_prompt;

#[path = "units/program_resume.rs"]
mod program_resume;
#[path = "units/program_status.rs"]
mod program_status;
#[path = "units/program_status_detection.rs"]
mod program_status_detection;
#[path = "units/program_status_gates.rs"]
mod program_status_gates;
#[path = "units/program_status_regressions.rs"]
mod program_status_regressions;
#[path = "units/rail.rs"]
mod rail;
#[path = "units/rail_letters.rs"]
mod rail_letters;
#[path = "units/rail_over_answer.rs"]
mod rail_over_answer;
#[path = "units/rail_prs.rs"]
mod rail_prs;
#[path = "units/rail_spacing.rs"]
mod rail_spacing;
#[path = "units/rail_switching.rs"]
mod rail_switching;
#[path = "units/rail_task_output.rs"]
mod rail_task_output;
#[path = "units/rail_tasks.rs"]
mod rail_tasks;
#[path = "units/rail_windows.rs"]
mod rail_windows;
#[path = "units/terminal_late_completion.rs"]
mod terminal_late_completion;
#[path = "units/terminal_lifecycle.rs"]
mod terminal_lifecycle;
#[path = "units/text_case.rs"]
mod text_case;
#[path = "units/update_uv_oracle.rs"]
mod update_uv_oracle;
#[path = "units/update_uv_warm_receipt.rs"]
mod update_uv_warm_receipt;
#[path = "units/update_version.rs"]
mod update_version;
#[path = "units/usage_app.rs"]
mod usage_app;
#[path = "units/usage_gauge_reads.rs"]
mod usage_gauge_reads;
#[path = "units/user_hint_row.rs"]
mod user_hint_row;
#[path = "units/user_hints.rs"]
mod user_hints;
#[path = "units/version_flag.rs"]
mod version_flag;
#[path = "units/vim.rs"]
mod vim;
#[path = "units/vim_count.rs"]
mod vim_count;
#[path = "units/vim_edit.rs"]
mod vim_edit;
#[path = "units/vim_find.rs"]
mod vim_find;
#[path = "units/vim_object.rs"]
mod vim_object;
#[path = "units/vim_operator.rs"]
mod vim_operator;
#[path = "units/vim_parity.rs"]
mod vim_parity;
#[path = "units/vim_put.rs"]
mod vim_put;
#[path = "units/vim_render.rs"]
mod vim_render;
#[path = "units/vim_repeat.rs"]
mod vim_repeat;
#[path = "units/vim_visual.rs"]
mod vim_visual;
#[path = "units/vim_yank.rs"]
mod vim_yank;
#[path = "units/voice_errors.rs"]
mod voice_errors;
#[path = "units/voice_settings.rs"]
mod voice_settings;
#[path = "units/voice_text.rs"]
mod voice_text;
#[path = "units/voice_tracking.rs"]
mod voice_tracking;
#[path = "units/waiting_actions.rs"]
mod waiting_actions;
#[path = "units/waiting_line.rs"]
mod waiting_line;
#[path = "units/whats_new.rs"]
mod whats_new;
#[path = "units/whoami.rs"]
mod whoami;
#[path = "units/whoami_tenant.rs"]
mod whoami_tenant;
#[path = "units/wide_cells.rs"]
mod wide_cells;
