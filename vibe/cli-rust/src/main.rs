//! vibe-rs: the Vibe TUI over the app-server JSON-RPC protocol.

use anyhow::{Context, Result};
use std::path::PathBuf;
use std::sync::Arc;
use tokio::sync::mpsc;

use vibe_rs::app::App;
use vibe_rs::cli::{rewrite_update_argv, workdir_to_string};
use vibe_rs::headless;
use vibe_rs::headless_prompt;
use vibe_rs::observability::logging;
use vibe_rs::run_export::RunOutcome;
use vibe_rs::startup::{launch_from_env, StartupEvent, StartupRecorder};
use vibe_rs::update_flow;
use vibe_rs::worktree_gate;
use vibe_rs::{agents, event_loop, observability, session_exit, setup, terminal, ui, utils};

fn main() -> std::process::ExitCode {
    // Capture and scrub OSC7577_TOKEN before any thread or child process spawns.
    let resume_token = vibe_rs::program_resume::capture_and_scrub_token();
    let invocation_cwd = std::env::current_dir().ok();
    let invocation = vibe_rs::invocation::Invocation::detect(invocation_cwd.as_deref());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("build tokio runtime");
    runtime.block_on(async {
        match run(invocation_cwd, invocation, resume_token).await {
            Ok(code) => code,
            Err(error) => {
                session_exit::print_error(&format!("{error:#}"));
                // Flush on every exit path, after the error itself is reported.
                observability::sentry::flush();
                std::process::ExitCode::from(1)
            }
        }
    })
}

async fn run(
    invocation_cwd: Option<PathBuf>,
    invocation: vibe_rs::invocation::Invocation,
    resume_token: Option<vibe_rs::program_resume::ResumeToken>,
) -> Result<std::process::ExitCode> {
    vibe_rs::clipboard::set_sink(Arc::new(vibe_rs::clipboard::SystemClipboard));
    let mut timings = StartupRecorder::new();
    timings.record("process_entry");
    // clap's parse_from treats the first element as the program name, so hand
    // it the whole argv — the rewrite looks at the element after the program.
    // A bad argument is a usage error, exit 1: 2 means an infrastructure
    // failure in headless mode. Help and version keep clap's exit.
    let args = rewrite_update_argv(std::env::args_os().collect());
    let shared_commands = vibe_rs::cli::may_name_shared_command(&args)
        && vibe_rs::shared_server::command::commands_apply();
    let mut cli = match vibe_rs::cli::try_parse(args, shared_commands) {
        Ok(cli) => cli,
        Err(error) if error.use_stderr() => {
            let _ = error.print();
            std::process::exit(1);
        }
        Err(error) => error.exit(),
    };
    if let Some(vibe_rs::cli::CliCommand::Status { .. } | vibe_rs::cli::CliCommand::Stop { .. }) =
        &cli.command
    {
        // They read the registry only, so they run before the workdir is looked at: a deleted
        // current directory or a `VIBE_CWD` that is not a directory does not stop them.
        logging::init_file_logging(logging::log_file().as_deref());
        vibe_rs::credentials::dotenv::load_dotenv_values();
        return Ok(match &cli.command {
            Some(vibe_rs::cli::CliCommand::Stop { yes, force, .. }) => {
                vibe_rs::shared_server::command::run_stop(*yes, *force).await
            }
            _ => vibe_rs::shared_server::command::run_status().await,
        });
    }
    let acp_setup = vibe_rs::startup::init_entrypoint(cli.setup);
    // Resolve the headless paths right after parse, before --workdir changes
    // directory, so relative paths name what the caller meant.
    if let Some(cwd) = invocation_cwd.as_deref() {
        cli.resolve_headless_paths(cwd);
    }
    // Reject a --time-limit that is not positive and finite at parse time;
    // it would otherwise panic in Duration::from_secs_f64.
    if let Some(message) = vibe_rs::headless_run::invalid_time_limit(cli.time_limit) {
        eprintln!("Error: {message}");
        std::process::exit(1);
    }
    // Built as soon as the arguments are parsed, so every later failure can
    // leave an export and the time limit counts from process start.
    let headless = vibe_rs::headless_run::HeadlessRun::for_cli(&cli);
    if let Some(message) = vibe_rs::headless_run::invalid_price_limit(cli.max_price) {
        if let Some(run) = &headless {
            return Ok(run.fail(RunOutcome::UsageError, &message).into());
        }
        eprintln!("Error: {message}");
        std::process::exit(1);
    }
    // `--agent-socket` usage errors, before `--workdir` is looked at.
    if let Some(message) = vibe_rs::agent_socket::usage_error(&cli, cfg!(windows)) {
        if let Some(run) = &headless {
            return Ok(run.fail(RunOutcome::UsageError, &message).into());
        }
        eprintln!("Error: {message}");
        std::process::exit(1);
    }
    let startup_resume = cli.startup_resume();
    let cwd = match cli.change_workdir() {
        Ok(cwd) => cwd,
        Err(error) => {
            // A usage error leaves an export in headless mode and exits 1
            // otherwise.
            if let Some(run) = &headless {
                return Ok(run.fail(RunOutcome::UsageError, &format!("{error}")).into());
            }
            eprintln!("{error:#}");
            std::process::exit(1);
        }
    };
    // Validate `--add-dir` paths before the run starts: a path that is not
    // a directory is a usage error.
    if let Some(run) = &headless {
        if let Err(message) = cli.validate_add_dirs() {
            return Ok(run.fail(RunOutcome::UsageError, &message).into());
        }
    }
    let cwd_text = workdir_to_string(&cwd)?;
    let mut launch = launch_from_env(invocation_cwd.as_deref().unwrap_or(&cwd));
    if let Some(path) = &cli.agent_socket {
        let path = vibe_rs::agent_socket::server_path(
            path,
            invocation_cwd.as_deref(),
            launch.cwd.as_deref(),
        );
        launch
            .args
            .extend(vibe_rs::agent_socket::app_server_args(&path));
    }
    let cwd = Some(cwd);
    timings.record("cli_parsed");
    logging::init_file_logging(logging::log_file().as_deref());
    observability::sentry::install_panic_hook();
    ui::loading::easter_eggs::init();
    vibe_rs::user_hints::init();

    // Load ~/.vibe/.env into the client's own environment. The app-server
    // child loads the file itself: the dotenv-set keys are stripped from its
    // env in `Client::spawn`, so python-dotenv — not this parser — decides them.
    vibe_rs::credentials::dotenv::load_dotenv_values();

    if let Some(vibe_rs::cli::CliCommand::Mcp { command }) = &cli.command {
        return Ok(vibe_rs::mcp_command::run(command, launch).await);
    }
    if let Some(vibe_rs::cli::CliCommand::Config { command }) = &cli.command {
        return Ok(vibe_rs::config_command::run(command, launch).await);
    }
    if matches!(cli.command, Some(vibe_rs::cli::CliCommand::Logout)) {
        return Ok(vibe_rs::logout_command::run(launch).await);
    }
    if let Some(vibe_rs::cli::CliCommand::RunServer {
        max_runs,
        runs_per_app_server,
    }) = &cli.command
    {
        let options = vibe_rs::run_server::ServerOptions {
            max_runs: max_runs.map(|n| n as usize),
            runs_per_app_server: *runs_per_app_server as usize,
        };
        let invocation = invocation_cwd.clone().or_else(|| cwd.clone());
        let invocation = invocation.unwrap_or_default();
        let code =
            vibe_rs::run_server::run(options, launch, Some(cwd_text.clone()), invocation).await;
        // A pending stdin read holds a blocking thread the runtime's drop would wait for.
        std::process::exit(code.into());
    }

    // The forced check runs after the workdir switch and
    // before anything interactive (and without the pre-ready Sentry init).
    if cli.check_upgrade {
        return Ok(update_flow::run_check_upgrade().await);
    }

    // Piped stdin is read once, before choosing interactive vs headless, so
    // `echo hi | vibe` feeds the TUI initial prompt while /dev/tty (which
    // crossterm reads for events) keeps terminal input interactive.
    // A given prompt skips the read: a caller may hold stdin open without EOF (Modal's exec does).
    // Read before the piped prompt: once drained, stdin points back at the terminal.
    let stdin_was_terminal = std::io::IsTerminal::is_terminal(&std::io::stdin());
    let stdin_prompt = if cli.prompt_given() {
        None
    } else {
        headless_prompt::read_stdin_prompt().await
    };

    // Headless (programmatic) mode: no TUI, no terminal init.
    if cli.is_headless() {
        let headless = headless.expect("a headless run is built for -p/--prompt-file");
        // A missing prompt fails the run, export included.
        let options = match cli.headless_options(stdin_prompt) {
            Ok(opts) => opts,
            Err(message) => {
                return Ok(headless.fail(RunOutcome::UsageError, &message).into());
            }
        };
        // `change_workdir` already resolved and chdir'd; re-resolving here would
        // reinterpret relative `--workdir` values against the new directory.
        observability::sentry::init_sentry(false, true, [].into());
        // The worktree lines print in programmatic mode too; "Using worktree"
        // follows inside `headless::run`, once the settle lands.
        worktree_gate::print_preparing(options.worktree.as_ref());
        // headless::run writes the export (if --output-dir is set) and returns
        // the outcome's exit code. Returning rather than exiting inside the
        // run lets the client drop kill the app-server's process group and
        // the Sentry flush below run.
        let exit_code = headless::run(options, Some(cwd_text), launch, headless).await;
        observability::sentry::flush();
        return Ok(exit_code);
    }

    // No local config read exists here, so the `crashReportsEnabled` gate is
    // unknowable before Ready: the spawn/handshake window holds its reports on
    // disk until Ready sends or deletes them.
    observability::held_reports::set_launch_agent(
        if cli.continue_session || cli.resume.is_some() {
            observability::held_reports::LaunchAgent::Resumed
        } else {
            observability::held_reports::LaunchAgent::Selected(cli.agent.clone())
        },
    );
    observability::sentry::init_pre_ready(
        false,
        [("entrypoint".to_owned(), "vibe-rs".to_owned())].into(),
    );

    // Resolve the shared session flags before the TUI owns the terminal, so an
    // invalid `--add-dir` fails with a readable error instead of a crash later.
    // Bare `--worktree` names the worktree from the initial prompt (positional
    // or piped stdin), which is already read at this point. `--setup` skips
    // the worktree preparation: the wizard runs and the process
    // exits, so there is no session to move into a worktree.
    let worktree_request = if cli.setup {
        None
    } else {
        cli.worktree_request(cli.interactive_initial_prompt(stdin_prompt.clone()))
    };
    let interactive_agent_config = cli.interactive_agent_config(
        Some(cwd_text.clone()),
        worktree_request,
        vibe_rs::terminal_key::current(),
    )?;
    let start_model = cli.start_model().unwrap_or_else(|message| {
        eprintln!("Error: {message}");
        std::process::exit(1);
    });
    // After argument errors; before anything spawns or draws.
    terminal::require_interactive_terminal();

    let cached_startup_config = utils::startup_cache::StartupConfig::load();
    let show_unready_config = cached_startup_config.is_none();
    let startup_config = cached_startup_config.unwrap_or_default();
    let resolved_auto = vibe_rs::theme_detection::resolve_auto_theme();
    ui::theme::prepare_active(&startup_config.theme, resolved_auto);
    // The worktree is prepared before the TUI exists: wait the server's
    // preparation out right here, with its two stderr lines, and let the
    // terminal start only once the
    // session has moved. The preparation itself stays server-side (ADR 0016);
    // this only sequences the startup around it.
    let worktree_run = interactive_agent_config.worktree.is_some();
    // A worktree run spawns the app-server before the wait below, so the
    // handlers go in first: a Ctrl-C during `Preparing worktree...` tears
    // the child down instead of dying on the default SIGINT path.
    let mut shutdown = if worktree_run {
        Some(vibe_rs::server::signal::install().context("install signal handlers")?)
    } else {
        None
    };
    // The early handshake names the terminal before `terminal::init` reads tmux.
    if worktree_run {
        vibe_rs::tmux::refresh();
    }
    let early = match shutdown.as_mut() {
        Some(signals) => match worktree_gate::early_start(
            launch.clone(),
            cwd_text.clone(),
            show_unready_config,
            startup_resume.clone(),
            interactive_agent_config.clone(),
            start_model.clone(),
            signals,
        )
        .await
        {
            Ok(start) => Some(start),
            Err(error) => {
                // An interrupt in this window becomes a dim `Bye!` and
                // exit 0; the child is dropped (and its
                // process group killed) inside `early_start`.
                if error
                    .downcast_ref::<worktree_gate::PrepInterrupt>()
                    .is_some()
                {
                    vibe_rs::worktree_exit::print_dim("\nBye!");
                    observability::sentry::flush();
                    return Ok(std::process::ExitCode::SUCCESS);
                }
                return Err(error);
            }
        },
        None => None,
    };
    // The startup update prompt runs after the worktree settle and before
    // the terminal is taken over. A non-worktree run settles
    // nothing, so its prompt timing is unchanged. An IDE-launched setup
    // (`vibe-acp --setup`) cannot act on a `vibe` update, so it skips it.
    if !acp_setup {
        update_flow::maybe_run_startup_update_prompt(
            &startup_config,
            early.as_ref().map(|start| &start.child),
        )
        .await;
    }
    // Install before the TUI owns the terminal, so a failure exits cleanly.
    let mut shutdown = match shutdown {
        Some(signals) => signals,
        None => vibe_rs::server::signal::install().context("install signal handlers")?,
    };
    // The probe only queries the terminal, so capture can be turned on later with pixel reports.
    vibe_rs::terminal_probe::run();
    // The cached setting decides capture from the first frame; each redraw then follows the live config.
    let (mut terminal, mut terminal_guard) = terminal::init(startup_config.enable_mouse_capture)?;
    timings.record("terminal_ready");

    // `@` completions follow the move into the worktree: the gate's settle
    // is that moment. A settle that never came (deadline, old server) keeps
    // the startup cwd.
    let index_root = early
        .as_ref()
        .and_then(|start| {
            start.startup.iter().find_map(|event| match event {
                StartupEvent::Ready(ready) => ready.settled.as_deref().map(PathBuf::from),
                _ => None,
            })
        })
        .or_else(|| cwd.clone());
    let cached_tokens = (0, startup_config.context_window);
    let mut app = App::default();
    vibe_rs::rail::load_use(&mut app);
    // The index starts only from a warm cache that enables it; a cold start
    // defers to the Ready event's authoritative config. The env check is a
    // read-only shortcut so a single-run opt-out never pays for a build.
    let start_index = !show_unready_config
        && startup_config.enable_file_autocomplete
        && !vibe_rs::utils::file_index::env_opt_out();
    app.completion.files = vibe_rs::cwd::launch_index(index_root, &startup_config, start_index);
    app.terminal_notifier
        .enable_program_reports(vibe_rs::program_status::reports_enabled());
    app.program_resume
        .configure(resume_token, vibe_rs::program_resume::supported());
    // Hold the positional prompt until startup converges. An empty positional
    // (`vibe ""`) yields to the piped prompt.
    app.session.initial_prompt = cli.interactive_initial_prompt(stdin_prompt);
    // One agent config for the process, resent on every resume.
    app.session.agent_config = interactive_agent_config.clone();
    app.session.invocation = invocation;
    app.session.start_model = start_model.clone();
    app.chat_input.history = utils::history_manager::HistoryManager::load();
    let history_flush = app.chat_input.history.flush_handle();
    // `--setup` runs workspace-less (the wizard exits before
    // any server session exists), and no session is ever opened, so the
    // trust gate never fires for it either.
    app.session.cwd = Some(cwd_text.clone());
    let launch_cwd = invocation_cwd.and_then(|cwd| cwd.to_str().map(str::to_owned));
    let stdout_tty = std::io::IsTerminal::is_terminal(&std::io::stdout());
    app.terminal_cwd.start(&cwd_text, launch_cwd, stdout_tty);
    app.session.startup_resume = startup_resume;
    app.completion.skills = startup_config.skills.clone();
    agents::show_startup_agents(&mut app, &startup_config);
    app.view.banner.sync_model_variant(&startup_config);
    app.session.startup_config = startup_config;
    app.session.tokens = cached_tokens;
    app.subagents.main_tokens = cached_tokens;
    // The API key requirement meets ADR 0016's draw-first
    // rule: a keyed launch goes straight to the session handshake, and only
    // a keyless one asks the pre-session `setup/status` — whose missing-key
    // answer opens the wizard on the SAME child (one child per round,
    // server-owned key persistence). A worktree run's verdict sits in the
    // replay buffer; the wizard round it opens spawns its own child.
    app.session.startup_input = cli.startup_input();
    let (mut input, input_reader) = vibe_rs::terminal_events::spawn(app.session.startup_input);
    app.terminal_notifier.program_status_detection = input_reader.program_status.clone();
    // `--setup` never renders the chat frame: the wizard owns the first
    // paint and holds every choice behind the overlapped boot's welcome
    // gate, then prints and exits without a session, so the run ends here.
    if cli.setup {
        let code = setup::rounds::setup_round(
            terminal,
            terminal_guard,
            &mut app,
            &mut input,
            &mut shutdown,
            &launch,
            &mut timings,
        )
        .await?;
        setup::exit::exit_flushes(&history_flush, &timings);
        return Ok(code);
    }
    vibe_rs::event_handler::announce_resume(&mut app);
    if !show_unready_config {
        vibe_rs::event_handler::show_dangerous_directory_warning(&mut app);
    }
    // A worktree run spawned the client pre-TUI and drove the handshake
    // while the gate waited; everything it absorbed is replayed after the
    // channels exist, below. A normal launch spawns behind the drawn frame
    // and hands the boot the ready channel's sender; a worktree run skips
    // the probe (its early arm never reads `keyed`, so the keyring read is
    // skipped).
    let keyed = !worktree_run && vibe_rs::credentials::default_key_present();
    // The draw-first overlap (ADR 0016), gated on the probe: a keyed normal
    // launch paints the unready frame before the child exists, and the
    // spawn, the boot, and the handshake converge behind it. A
    // probe-negative launch never reaches the loop before its first paint:
    // the wizard's pre-loop round owns the first frame and hands the booted
    // child back (below). A worktree run keeps the gate's sequencing.
    if !worktree_run && keyed {
        terminal::draw(&mut terminal, &mut app)?;
        timings.record("first_draw");
        vibe_rs::startup::mark_first_draw();
    }

    let mut retry_version: Option<Option<String>> = None;
    let mut held_input = Vec::new();
    let (client, server, notifications, crash_rx, ready_tx, ready_rx, trust_tx, mut replay) =
        match early {
            Some(early) => {
                // The gate's handshake consumed its ready channel's sender;
                // the event loop needs a live pair for the missing-key
                // wizard's post-persist retry.
                let (ready_tx, ready_rx) = mpsc::channel::<StartupEvent>(1);
                drop(early.ready);
                (
                    early.client,
                    vibe_rs::server::ServerHandle::Process(early.child),
                    early.notifications,
                    early.crash_rx,
                    ready_tx,
                    ready_rx,
                    Some(early.trust_tx),
                    Some(early.startup),
                )
            }
            None if !keyed => {
                // A keyless run's wizard paints instantly (it needs no
                // server); the
                // boot overlaps behind the welcome screen, and the round
                // hands the same booted child back for the handshake's
                // retry on it (below).
                match setup::preloop::round(
                    terminal,
                    terminal_guard,
                    &mut app,
                    &mut input,
                    &mut shutdown,
                    &launch,
                    &mut timings,
                )
                .await?
                {
                    setup::preloop::PreloopEnd::Exit(code) => {
                        setup::exit::exit_flushes(&history_flush, &timings);
                        return Ok(code);
                    }
                    setup::preloop::PreloopEnd::Booted(booted) => {
                        terminal = booted.terminal;
                        terminal_guard = booted.terminal_guard;
                        // The round's continue-anyway warnings are owed on
                        // the real terminal before the loop repaints.
                        if let Some(message) = booted.warning {
                            setup::exit::print_pre_tui_warning(
                                &message,
                                &mut terminal,
                                &mut terminal_guard,
                            )?;
                        }
                        retry_version = Some(booted.server_version);
                        let (ready_tx, ready_rx) = mpsc::channel::<StartupEvent>(1);
                        (
                            booted.client,
                            vibe_rs::server::ServerHandle::Process(booted.child),
                            booted.notifications,
                            booted.crash_rx,
                            ready_tx,
                            ready_rx,
                            None,
                            None,
                        )
                    }
                }
            }
            None => {
                // The shared app server when the flag and its gates hold (ADR 0023), else a private child.
                // Its connect can last the shared server's whole boot, so it runs behind the
                // drawn frame: the loading animation moves, Ctrl+C quits, other input waits.
                let start =
                    vibe_rs::shared_server::start_server(&launch, &cwd_text, stdin_was_terminal);
                let waited = vibe_rs::startup::frame_wait::behind_first_frame(
                    start,
                    &mut input,
                    shutdown.wait(),
                    || {
                        app.view.pulse_frame = app.view.pulse_frame.wrapping_add(1);
                        app.view.loading.tick();
                        terminal::draw(&mut terminal, &mut app)
                    },
                )
                .await?;
                let started = match waited {
                    vibe_rs::startup::frame_wait::Waited::Done { value, held } => {
                        held_input = held;
                        value?
                    }
                    vibe_rs::startup::frame_wait::Waited::Quit(reason) => {
                        // The loop's own quit teardown: nothing has a session to stop yet.
                        let _paused = event_loop::release_terminal(
                            &mut app,
                            &mut input,
                            &input_reader,
                            terminal_guard,
                            terminal,
                            Some(reason),
                        )
                        .await;
                        setup::exit::exit_flushes(&history_flush, &timings);
                        return Ok(std::process::ExitCode::SUCCESS);
                    }
                };
                let client = started.client;
                if let Some(line) = started
                    .shared
                    .as_ref()
                    .and_then(|s| s.report.fallback_line())
                {
                    vibe_rs::notices::warn(&mut app, &line);
                }
                app.session.shared_launch = started.shared;
                timings.record("child_spawned");
                // One boot task owns the ready channel end to end: it
                // initializes the connection and runs the session
                // handshake on the same child (the probe already said the
                // key is present, so no pre-session status is asked).
                let (ready_tx, ready_rx) = mpsc::channel::<StartupEvent>(1);
                let (trust_tx, trust_rx) = mpsc::channel::<String>(1);
                vibe_rs::work::spawn_daemon(setup::boot::background_boot(
                    client.clone(),
                    ready_tx.clone(),
                    trust_rx,
                    vibe_rs::startup::HandshakeParams {
                        cwd: app.session.cwd.clone(),
                        show_unready_config,
                        resume: app.session.startup_resume.clone(),
                        agent_config: interactive_agent_config.clone(),
                        start_model,
                        notifications: None,
                        pre_initialized: started.pre_initialized,
                        trust_already_resolved: false,
                    },
                ));
                (
                    client,
                    started.server,
                    started.notifications,
                    started.crash_rx,
                    ready_tx,
                    ready_rx,
                    Some(trust_tx),
                    None,
                )
            }
        };
    app.trust.tx = trust_tx;
    app.credential_client = Some(client.clone());
    let channels = vibe_rs::channels::connect(&mut app);
    let config_tx = channels.config_tx.clone();

    let sources = channels.sources(notifications, ready_rx);
    let mut run = event_loop::EventLoop {
        terminal,
        terminal_guard,
        app,
        client,
        server: Some(server),
        launch,
        config_tx,
        ready_tx,
        show_unready_config,
        sources,
        input,
        held_input,
        input_reader,
        crash_rx,
        shutdown,
    };
    if let Some(version) = retry_version.take() {
        // The pre-loop round's child is initialized and already plumbed:
        // the handshake retries on it (the server's own env mutation is
        // what made a persisted key visible) and the chat frame paints
        // over the wizard's last frame.
        // The pre-loop round's retry is this child's first handshake: the
        // trust gate still has to run.
        setup::retry_handshake(&mut run, None, version, false);
        run = setup::rounds::paint_relaunch(run, &mut timings);
    }

    // The replay fold and the live ready stream raise the same missing-key
    // verdict; the rounds driver runs the pre-session wizard and re-enters
    // the loop on the round's child — never an in-loop overlay.
    let (result, _summary) =
        match setup::rounds::run_rounds(run, replay.take(), &history_flush, &mut timings).await? {
            setup::rounds::RoundsOutcome::Finished { result, summary } => (result, summary),
            setup::rounds::RoundsOutcome::ExitSuccess => {
                return Ok(std::process::ExitCode::SUCCESS)
            }
            setup::rounds::RoundsOutcome::ExitFailure => {
                return Ok(std::process::ExitCode::from(1))
            }
        };

    // History persists off-thread; drain anything still pending before exit.
    history_flush.flush();

    timings.flush();
    if let Err(error) = &result {
        // Only fatal ERROR crosses the Sentry bridge, so WARN keeps the fault in the
        // log without reporting a terminal that simply went away.
        if observability::sentry::is_environmental(error) {
            tracing::warn!(vibe_boundary = "event_loop", "{error:#}");
        } else {
            tracing::error!(vibe_boundary = "event_loop", fatal = true, "{error:#}");
        }
    }
    // A fatal error takes the red `Error:` path in `main` with exit code 1;
    // a clean quit already printed the resume block inside the event loop,
    // before the worktree cleanup.
    result?;
    // Flush after the resume block, so the summary is never delayed by the
    // bounded flush.
    observability::sentry::flush();
    Ok(std::process::ExitCode::SUCCESS)
}
