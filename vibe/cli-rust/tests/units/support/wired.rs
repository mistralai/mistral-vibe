//! An app wired to a stub server that records every frame the client writes.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent};
use serde_json::Value;
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::clock;
use vibe_rs::commands::{submission, CommandEvent};
use vibe_rs::config;
use vibe_rs::server::{Client, Notification};
use vibe_rs::ui_event::UiEvent;

use super::{key, settle};

pub struct Wired {
    pub app: App,
    pub client: Arc<Client>,
    pub frames: mpsc::UnboundedReceiver<Value>,
    pub events: mpsc::Receiver<UiEvent>,
    pub commands: mpsc::Receiver<CommandEvent>,
    pub config_tx: mpsc::Sender<config::Loaded>,
    _config_rx: mpsc::Receiver<config::Loaded>,
}

/// A turn generating since now.
pub fn generating() -> Status {
    Status::Generating {
        since: clock::now(),
    }
}

impl Wired {
    /// An idle session `session` whose UI events and command events land in `events` and `commands`.
    pub fn ready() -> Self {
        Self::with_status(Status::Ready)
    }

    /// A session generating a turn.
    pub fn generating() -> Self {
        Self::with_status(generating())
    }

    pub fn with_status(status: Status) -> Self {
        let (client, frames) = Client::stub_answering();
        Self::with_client(client, frames, status)
    }

    /// A generating session whose server answers only `methods` and leaves the others pending.
    pub fn answering_only(methods: &'static [&'static str]) -> Self {
        let (client, frames) = Client::stub_answering_only(methods);
        Self::with_client(client, frames, generating())
    }

    /// An idle session whose server refuses every request; `frames` stays empty.
    pub fn refusing() -> Self {
        let (_, frames) = mpsc::unbounded_channel();
        Self::with_client(Client::stub(), frames, Status::Ready)
    }

    fn with_client(client: Client, frames: mpsc::UnboundedReceiver<Value>, status: Status) -> Self {
        let (events_tx, events) = mpsc::channel(8);
        let (commands_tx, commands) = mpsc::channel(8);
        let (config_tx, _config_rx) = mpsc::channel(1);
        let mut app = App::default();
        app.session.session_id = Some("session".into());
        app.session.status = status;
        app.events = Some(events_tx);
        app.command_tx = Some(commands_tx);
        Self {
            app,
            client: Arc::new(client),
            frames,
            events,
            commands,
            config_tx,
            _config_rx,
        }
    }

    /// Route one key through the composer's key handler; true means exit.
    pub fn send_key(&mut self, key: KeyEvent) -> bool {
        vibe_rs::input::handle_key(&mut self.app, &self.client, &self.config_tx, key)
    }

    pub fn press(&mut self, code: KeyCode) -> bool {
        self.send_key(key(code))
    }

    pub fn type_text(&mut self, text: &str) {
        for character in text.chars() {
            self.press(KeyCode::Char(character));
        }
    }

    /// Submit `text` as if typed in the composer; true means exit.
    pub fn submit(&mut self, text: &str) -> bool {
        self.app.chat_input.load_full_text(text.to_owned());
        submission::submit(&mut self.app, &self.client, &self.config_tx)
    }

    /// Apply one server notification and assert the app handled it, then run what waits, as the event loop does.
    pub fn notify(&mut self, method: &str, params: Value) {
        let notification = Notification {
            method: method.into(),
            params,
        };
        assert!(vibe_rs::event_handler::apply_notification(
            &mut self.app,
            &self.client,
            &notification
        ));
        vibe_rs::commands::waiting::flush(&mut self.app, &self.client, &self.config_tx);
    }

    /// The next frame the client writes, within five seconds.
    pub async fn next_frame(&mut self) -> Value {
        tokio::time::timeout(Duration::from_secs(5), self.frames.recv())
            .await
            .expect("a frame within 5s")
            .expect("the frame channel is open")
    }

    pub async fn next_method(&mut self) -> String {
        self.next_frame().await["method"]
            .as_str()
            .expect("a request frame")
            .to_owned()
    }

    /// Frames written so far, once spawned requests had a chance to run.
    pub async fn sent_frames(&mut self) -> Vec<Value> {
        settle().await;
        std::iter::from_fn(|| self.frames.try_recv().ok()).collect()
    }

    pub async fn sent_methods(&mut self) -> Vec<String> {
        self.sent_frames()
            .await
            .into_iter()
            .filter_map(|frame| frame["method"].as_str().map(str::to_owned))
            .collect()
    }
}
