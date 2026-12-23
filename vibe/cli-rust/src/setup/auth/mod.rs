//! The wizard's headless auth half: browser
//! sign-in, tenant resolution, and the `setup/*` RPC calls. The client
//! never persists anything itself — the app-server owns every write.

pub mod browser_sign_in;
pub mod oidc;
mod oidc_cancel;
mod oidc_poll;
mod oidc_sink;
pub mod oidc_tenants;
pub mod rpc;
pub mod sign_in_flow;
pub mod sign_in_gateway;
pub mod sign_in_url;
pub mod tenant_picker;
pub mod whoami;
