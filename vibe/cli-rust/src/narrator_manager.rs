//! The narrator's speaking half: TTS, playback and read-aloud telemetry.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Instant;

use serde_json::{json, Value};
use tokio::task::AbortHandle;

use crate::app::App;
use crate::audio_player::{self, wav, AudioError};
use crate::credentials::{resolve_local_api_key, RequestCredential};
use crate::telemetry::{self, bmap, event};
use crate::tts::{self, SpeechConfig};
use crate::turn_summary::{Event, NarratorState};

/// The clip being synthesized or played; `id` tells its events from a stopped clip's.
pub struct Speech {
    id: u64,
    stop: Arc<AtomicBool>,
    task: AbortHandle,
}

/// Read-aloud telemetry bookkeeping for the current narration.
#[derive(Default)]
pub struct ReadAloudTracking {
    pub session_id: String,
    requested_at: Option<Instant>,
    play_started_at: Option<Instant>,
}

impl ReadAloudTracking {
    pub fn reset(&mut self) {
        self.session_id = uuid::Uuid::new_v4().to_string();
        self.requested_at = Some(crate::clock::real_now());
        self.play_started_at = None;
    }

    pub fn mark_play_started(&mut self) {
        self.play_started_at = Some(crate::clock::real_now());
    }

    pub fn time_to_first_read_s(&self) -> f64 {
        match (self.requested_at, self.play_started_at) {
            (Some(requested), Some(started)) => started.duration_since(requested).as_secs_f64(),
            _ => 0.0,
        }
    }

    pub fn elapsed_since_play_s(&self) -> f64 {
        self.play_started_at.map_or(0.0, |started| {
            crate::clock::real_now()
                .duration_since(started)
                .as_secs_f64()
        })
    }
}

/// The TTS settings, refreshed with every runtime snapshot.
pub fn apply_runtime(app: &mut App, runtime: &Value) {
    app.narrator.speech_config = SpeechConfig::from_runtime(runtime);
}

/// Record a narration request.
pub fn on_read_aloud_requested(app: &mut App) {
    app.narrator.tracking.reset();
    telemetry::record(
        app,
        event::READ_ALOUD_REQUESTED,
        bmap(json!({
            "read_aloud_session_id": app.narrator.tracking.session_id,
            "trigger": "autoplay_next_message",
        })),
    );
}

/// Record how a narration ended.
pub fn on_read_aloud_ended(app: &App, status: &str, error_type: Option<&str>) {
    telemetry::record(
        app,
        event::READ_ALOUD_ENDED,
        bmap(json!({
            "read_aloud_session_id": app.narrator.tracking.session_id,
            "status": status,
            "error_type": error_type,
            "speed_selection": null,
            "elapsed_seconds": app.narrator.tracking.elapsed_since_play_s(),
        })),
    );
}

/// Speak a turn summary; the row reads `summarizing` until audio starts.
pub fn speak(app: &mut App, text: String) {
    stop(app);
    let (Some(cfg), Some(tx), Some(session_id)) = (
        app.narrator.speech_config.clone(),
        app.events.clone(),
        app.session.session_id.clone(),
    ) else {
        app.narrator.state = NarratorState::Idle;
        return;
    };
    app.narrator.speech_id += 1;
    let id = app.narrator.speech_id;
    let stop = Arc::new(AtomicBool::new(false));
    let task_stop = stop.clone();
    let credential_client = app.credential_client.clone();
    let task = crate::work::spawn_daemon(async move {
        let event = match speak_summary(
            &cfg,
            credential_client.as_deref(),
            &session_id,
            &text,
            task_stop,
            &tx,
            id,
        )
        .await
        {
            Ok(()) => Event::Finished { id },
            Err(error) => {
                tracing::warn!(error = %error.message, "TTS speak failed");
                Event::Failed {
                    id,
                    error_type: error.error_type,
                }
            }
        };
        let _ = tx.send(event.into()).await;
    });
    app.narrator.speech = Some(Speech {
        id,
        stop,
        task: task.abort_handle(),
    });
}

/// Synthesize and play the summary, checking the device before paying for the TTS request.
async fn speak_summary(
    cfg: &SpeechConfig,
    credential_client: Option<&crate::server::Client>,
    session_id: &str,
    text: &str,
    stop: Arc<AtomicBool>,
    tx: &crate::ui_event::Sender,
    id: u64,
) -> Result<(), AudioError> {
    let env_var = cfg.api_key_env_var.clone();
    let uses_oidc = env_var == "MISTRAL_API_KEY"
        && crate::credentials::oidc::uses_oidc_for_client(credential_client);
    let (available, credential) = if uses_oidc {
        let available = crate::work::spawn_blocking(audio_player::check_available)
            .await
            .map_err(|e| AudioError::backend(e.to_string()))?;
        (available, RequestCredential::Oidc)
    } else {
        let (available, api_key) = crate::work::spawn_blocking(move || {
            (
                audio_player::check_available(),
                resolve_local_api_key(&env_var),
            )
        })
        .await
        .map_err(|e| AudioError::backend(e.to_string()))?;
        (
            available,
            RequestCredential::ApiKey(api_key.unwrap_or_default()),
        )
    };
    available?;
    let metadata = tts::audio_request_metadata(session_id);
    let audio = tts::speak(cfg, credential_client, &credential, text, metadata).await?;
    let pcm = wav::decode_wav(&audio).map_err(AudioError::decode)?;
    let done = audio_player::play(pcm, stop).await?;
    let _ = tx.send(Event::Speaking { id }.into()).await;
    done.await.unwrap_or(Ok(()))
}

/// The playback half of a cancel: stop the clip and orphan its pending events.
pub fn stop(app: &mut App) {
    if let Some(speech) = app.narrator.speech.take() {
        speech.stop.store(true, Ordering::Relaxed);
        speech.task.abort();
    }
}

/// Speaking and playback-finished state changes; stopped clips are ignored.
pub fn apply_event(app: &mut App, event: Event) {
    let current = |app: &App, id: u64| app.narrator.speech.as_ref().is_some_and(|s| s.id == id);
    match event {
        Event::Speaking { id } if current(app, id) => {
            app.narrator.state = NarratorState::Speaking;
            app.narrator.frame = 0;
            app.narrator.tracking.mark_play_started();
            telemetry::record(
                app,
                event::READ_ALOUD_PLAY_STARTED,
                bmap(json!({
                    "read_aloud_session_id": app.narrator.tracking.session_id,
                    "time_to_first_read_s": app.narrator.tracking.time_to_first_read_s(),
                    "speed_selection": null,
                })),
            );
        }
        Event::Finished { id } if current(app, id) => {
            app.narrator.speech = None;
            if app.narrator.state == NarratorState::Speaking {
                on_read_aloud_ended(app, "completed", None);
                app.narrator.state = NarratorState::Idle;
            }
        }
        Event::Failed { id, error_type } if current(app, id) => {
            app.narrator.speech = None;
            on_read_aloud_ended(app, "error", Some(error_type));
            app.narrator.state = NarratorState::Idle;
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests;
