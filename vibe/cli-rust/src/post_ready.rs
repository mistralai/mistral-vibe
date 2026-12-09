//! Post-ready startup work: the account plan.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::app::App;
use crate::commands::CommandEvent;
use crate::server::{method, Client};

/// The `identity`, `account`, and (when needed) `providerAuth/read` objects
/// behind the banner and `/whoami`.
#[derive(Clone, Default)]
pub struct AccountReads {
    pub identity: Value,
    pub account: Value,
    pub auth: Option<Value>,
}

/// Read identity and account together; `None` when either call fails, so a
/// failed read is never cached as an answer.
pub async fn read_identity_account(client: &Arc<Client>, session_id: &str) -> Option<AccountReads> {
    let params = json!({"sessionId": session_id});
    let (identity, account) = tokio::join!(
        client.request(method::IDENTITY_READ, params.clone()),
        client.request(method::ACCOUNT_READ, params),
    );
    Some(AccountReads {
        identity: field(identity.ok()?, "identity"),
        account: field(account.ok()?, "account"),
        auth: None,
    })
}

/// Read identity and account together, plus `providerAuth/read` when
/// `planOffer` asks to switch keys so the Pro-plan banner can name the active
/// credential source.
pub async fn read(client: &Arc<Client>, session_id: &str) -> Option<AccountReads> {
    let mut reads = read_identity_account(client, session_id).await?;
    if reads
        .account
        .pointer("/planOffer/kind")
        .and_then(Value::as_str)
        == Some("switch_api_key")
    {
        reads.auth = crate::commands::provider_auth::read(client, session_id).await;
    }
    Some(reads)
}

fn field(response: Value, key: &str) -> Value {
    response.get(key).cloned().unwrap_or(Value::Null)
}

/// The plan label the banner appends to its model line.
pub fn plan_title(account: &Value) -> Option<String> {
    account
        .pointer("/plan/title")
        .and_then(Value::as_str)
        .map(str::to_owned)
}

/// Fetch the account and identity once the session is ready, for the banner's
/// plan title and the `/whoami` cache. Holds the app busy until they land, so a
/// settled frame never misses them.
pub fn fetch(app: &mut App, client: &Arc<Client>) {
    let (Some(session_id), Some(tx)) = (app.session.session_id.clone(), app.command_tx.clone())
    else {
        return;
    };
    let model = crate::usage_gauge::account_model(app).to_owned();
    app.whoami.ask(model.clone());
    let client = client.clone();
    crate::work::spawn(async move {
        let reads = read(&client, &session_id).await;
        let _ = tx.try_send(CommandEvent::PostReady { model, reads });
    });
}
