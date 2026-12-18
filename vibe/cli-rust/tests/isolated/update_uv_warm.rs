//! A pending uv update is pre-run on a throwaway copy of the install, never touching the real one.
#![cfg(unix)]

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use vibe_rs::update_notifier::cache::{UpdateCache, UpdateCacheRepository};
use vibe_rs::update_notifier::gateway::UpdateSource;
use vibe_rs::update_notifier::uv_warm::{warm_after_check, warm_pending_upgrade, warm_uv_cache};

const CHECKED_AT: i64 = 1_000;

struct FakeUvTool {
    _dir: tempfile::TempDir,
    data_dir: PathBuf,
    tool_dir: PathBuf,
    log: PathBuf,
    upgraded_receipt: PathBuf,
    receipt: String,
}

impl FakeUvTool {
    fn install(specifier: Option<&str>) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let tool_dir = data_dir.join("tools");
        let env = tool_dir.join("mistral-vibe");
        std::fs::create_dir_all(env.join("bin")).unwrap();
        std::fs::write(env.join("bin").join("python"), "").unwrap();
        let specifier = specifier.map_or(String::new(), |spec| format!(", specifier = \"{spec}\""));
        let receipt = format!(
            "[tool]\nrequirements = [{{ name = \"mistral-vibe\"{specifier} }}]\nentrypoints = [{{ name = \"vibe\", install-path = \"{}\", from = \"mistral-vibe\" }}]\n\n[tool.options]\nindex-url = \"https://mirror.example/simple/\"\n",
            std::env::current_exe().unwrap().display()
        );
        std::fs::write(env.join("uv-receipt.toml"), &receipt).unwrap();
        let log = dir.path().join("log");
        let upgraded_receipt = dir.path().join("upgraded-receipt.toml");
        let uv = dir.path().join("uv");
        std::fs::write(
            &uv,
            format!(
                "#!/bin/sh\n\
                 case \"$1 $2\" in\n\
                 \"--version \") echo \"uv ${{FAKE_UV_VERSION:-0.13.5}} (fake)\" ;;\n\
                 \"tool dir\") echo '{tool_dir}' ;;\n\
                 \"venv \"*) echo \"$@\" >> '{log}'; [ \"$FAKE_UV_FAIL\" = venv ] && exit 1; for last; do :; done; mkdir -p \"$last\" ;;\n\
                 \"tool upgrade\") echo \"$@ tool_dir=$UV_TOOL_DIR bin_dir=$UV_TOOL_BIN_DIR\" >> '{log}'; cp \"$UV_TOOL_DIR/mistral-vibe/uv-receipt.toml\" '{receipt}'; [ \"$FAKE_UV_FAIL\" = upgrade ] && exit 1 ;;\n\
                 esac\n\
                 exit 0\n",
                tool_dir = tool_dir.display(),
                log = log.display(),
                receipt = upgraded_receipt.display(),
            ),
        )
        .unwrap();
        std::fs::set_permissions(&uv, std::fs::Permissions::from_mode(0o755)).unwrap();
        let path = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{path}", dir.path().display()));
        Self {
            _dir: dir,
            data_dir,
            tool_dir,
            log,
            upgraded_receipt,
            receipt,
        }
    }

    fn calls(&self) -> Vec<String> {
        std::fs::read_to_string(&self.log)
            .map(|log| log.lines().map(str::to_owned).collect())
            .unwrap_or_default()
    }

    fn sandboxes(&self) -> Vec<String> {
        std::fs::read_dir(&self.data_dir)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .filter(|name| name.starts_with(".vibe-update-warm-"))
            .collect()
    }

    fn assert_real_install_untouched(&self) {
        let real = self.tool_dir.join("mistral-vibe").join("uv-receipt.toml");
        assert_eq!(std::fs::read_to_string(real).unwrap(), self.receipt);
        assert_eq!(self.sandboxes(), Vec::<String>::new());
    }

    fn assert_upgraded_a_copy(&self) {
        let calls = self.calls();
        assert_eq!(calls.len(), 2, "{calls:?}");
        let python = self
            .tool_dir
            .join("mistral-vibe")
            .join("bin")
            .join("python");
        let prefix = format!("venv --quiet --python {} ", python.display());
        let sandbox_env = PathBuf::from(calls[0].strip_prefix(&prefix).expect(&calls[0]));
        let sandbox = sandbox_env.parent().unwrap().parent().unwrap();
        assert_eq!(sandbox.parent(), Some(self.data_dir.as_path()));
        let bin = sandbox.join("bin");
        let tools = sandbox.join("tools");
        assert_eq!(
            calls[1],
            format!(
                "tool upgrade mistral-vibe tool_dir={} bin_dir={}",
                tools.display(),
                bin.display()
            )
        );
        let exe = std::env::current_exe().unwrap();
        let moved = bin.join(exe.file_name().unwrap());
        assert_eq!(
            std::fs::read_to_string(&self.upgraded_receipt).unwrap(),
            self.receipt
                .replace(&exe.display().to_string(), &moved.display().to_string())
        );
        self.assert_real_install_untouched();
    }
}

struct PendingRepository(UpdateCache);

impl UpdateCacheRepository for PendingRepository {
    fn get(&self) -> Option<UpdateCache> {
        Some(self.0.clone())
    }

    fn set(&self, _cache: &UpdateCache) -> std::io::Result<()> {
        Ok(())
    }
}

fn pending(stored_at: i64, dismissed: Option<&str>) -> PendingRepository {
    PendingRepository(UpdateCache {
        latest_version: "9.9.9".to_owned(),
        stored_at_timestamp: stored_at,
        seen_whats_new_version: None,
        dismissed_version: dismissed.map(str::to_owned),
        source: Some("uv".to_owned()),
        source_stored_at: Some(stored_at),
    })
}

fn set_old(path: &Path) {
    let old = std::time::SystemTime::now() - std::time::Duration::from_secs(2 * 24 * 3600);
    std::fs::File::open(path)
        .unwrap()
        .set_modified(old)
        .unwrap();
}

#[tokio::test]
async fn an_unpinned_install_upgrades_a_copy_with_its_receipt_and_interpreter() {
    let tool = FakeUvTool::install(None);
    warm_uv_cache("9.9.9").await;
    tool.assert_upgraded_a_copy();
}

#[tokio::test]
async fn an_array_of_tables_receipt_moves_its_entrypoints_too() {
    let mut tool = FakeUvTool::install(None);
    let exe = std::env::current_exe().unwrap();
    tool.receipt = format!(
        "[tool]\nrequirements = [{{ name = \"mistral-vibe\" }}]\n\n[[tool.entrypoints]]\nname = \"vibe\"\ninstall-path = \"{}\"\nfrom = \"mistral-vibe\"\n",
        exe.display()
    );
    let real = tool.tool_dir.join("mistral-vibe").join("uv-receipt.toml");
    std::fs::write(real, &tool.receipt).unwrap();
    warm_uv_cache("9.9.9").await;
    tool.assert_upgraded_a_copy();
}

#[tokio::test]
async fn a_uv_without_outdated_never_warms() {
    let tool = FakeUvTool::install(None);
    std::env::set_var("FAKE_UV_VERSION", "0.2.37");
    warm_uv_cache("9.9.9").await;
    assert_eq!(tool.calls(), Vec::<String>::new());
}

#[tokio::test]
async fn a_git_install_is_never_rebuilt_in_the_background() {
    let tool = FakeUvTool::install(None);
    let real = tool.tool_dir.join("mistral-vibe").join("uv-receipt.toml");
    let git = tool.receipt.replace(
        "{ name = \"mistral-vibe\" }",
        "{ name = \"mistral-vibe\", git = \"https://example.com/vibe.git\" }",
    );
    assert_ne!(git, tool.receipt);
    std::fs::write(real, git).unwrap();
    warm_uv_cache("9.9.9").await;
    assert_eq!(tool.calls(), Vec::<String>::new());
}

#[tokio::test]
async fn a_pinned_install_never_downloads_what_it_cannot_install() {
    let tool = FakeUvTool::install(Some("==1.0.0"));
    warm_uv_cache("9.9.9").await;
    assert_eq!(tool.calls(), Vec::<String>::new());
}

#[tokio::test]
async fn a_contacted_check_warms_the_pending_update() {
    let tool = FakeUvTool::install(None);
    warm_pending_upgrade(&pending(CHECKED_AT, None), "1.0.0", CHECKED_AT).await;
    tool.assert_upgraded_a_copy();
}

#[tokio::test]
async fn only_a_successful_uv_check_warms() {
    let tool = FakeUvTool::install(None);
    let repository = pending(CHECKED_AT, None);
    warm_after_check(
        &Ok::<(), ()>(()),
        UpdateSource::Pypi,
        &repository,
        "1.0.0",
        CHECKED_AT,
    )
    .await;
    warm_after_check(
        &Err::<(), ()>(()),
        UpdateSource::Uv,
        &repository,
        "1.0.0",
        CHECKED_AT,
    )
    .await;
    assert_eq!(tool.calls(), Vec::<String>::new());
    warm_after_check(
        &Ok::<(), ()>(()),
        UpdateSource::Uv,
        &repository,
        "1.0.0",
        CHECKED_AT,
    )
    .await;
    tool.assert_upgraded_a_copy();
}

#[tokio::test]
async fn a_check_answered_from_the_cache_does_not_warm_again() {
    let tool = FakeUvTool::install(None);
    warm_pending_upgrade(&pending(CHECKED_AT - 60, None), "1.0.0", CHECKED_AT).await;
    assert_eq!(tool.calls(), Vec::<String>::new());
}

#[tokio::test]
async fn a_dismissed_update_is_not_warmed() {
    let tool = FakeUvTool::install(None);
    warm_pending_upgrade(&pending(CHECKED_AT, Some("9.9.9")), "1.0.0", CHECKED_AT).await;
    assert_eq!(tool.calls(), Vec::<String>::new());
}

#[tokio::test]
async fn a_failed_venv_skips_the_upgrade_and_cleans_up() {
    let tool = FakeUvTool::install(None);
    std::env::set_var("FAKE_UV_FAIL", "venv");
    warm_uv_cache("9.9.9").await;
    assert_eq!(tool.calls().len(), 1);
    tool.assert_real_install_untouched();
}

#[tokio::test]
async fn a_failed_upgrade_cleans_up() {
    let tool = FakeUvTool::install(None);
    std::env::set_var("FAKE_UV_FAIL", "upgrade");
    warm_uv_cache("9.9.9").await;
    assert_eq!(tool.calls().len(), 2);
    tool.assert_real_install_untouched();
}

#[tokio::test]
async fn a_contacted_check_sweeps_a_stale_copy_and_keeps_a_running_one() {
    let tool = FakeUvTool::install(None);
    let stale = tool.data_dir.join(".vibe-update-warm-stale");
    std::fs::create_dir_all(stale.join("tools")).unwrap();
    std::fs::create_dir_all(tool.data_dir.join(".vibe-update-warm-running")).unwrap();
    set_old(&stale);
    let dismissed = pending(CHECKED_AT, Some("9.9.9"));
    warm_after_check(
        &Ok::<(), ()>(()),
        UpdateSource::Uv,
        &dismissed,
        "1.0.0",
        CHECKED_AT,
    )
    .await;
    assert_eq!(tool.calls(), Vec::<String>::new());
    assert_eq!(
        tool.sandboxes(),
        vec![".vibe-update-warm-running".to_owned()]
    );
}
