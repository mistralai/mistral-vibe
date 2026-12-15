//! The rail's last use survives into the next session through `cache.toml`.

use vibe_rs::app::App;

#[tokio::test]
async fn a_saved_use_is_what_the_next_session_loads() {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());

    let mut app = App::default();
    vibe_rs::rail::load_use(&mut app);
    assert_eq!(app.rail.used_at, None);
    app.rail.used_at = Some(1_700_000_000);
    let lock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(home.path().join(".cache.toml.lock"))
        .unwrap();
    lock.lock().unwrap();
    let mut save = vibe_rs::rail::save_use(&mut app).unwrap();
    let held = std::time::Duration::from_millis(50);
    assert!(tokio::time::timeout(held, &mut save).await.is_err());
    drop(lock);
    save.await.unwrap();

    let mut next = App::default();
    vibe_rs::rail::load_use(&mut next);
    assert_eq!(next.rail.used_at, Some(1_700_000_000));
}

#[tokio::test]
async fn cache_updates_preserve_other_sessions_writes_after_contention() {
    use vibe_rs::utils::cache_store;

    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    let lock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(home.path().join(".cache.toml.lock"))
        .unwrap();
    lock.lock().unwrap();
    cache_store::write_string("telemetry", "last_run_version", "3.0.0");
    cache_store::merge_string_list("warnings", "dirs", &["first".into()]);
    assert_eq!(
        cache_store::read_string("telemetry", "last_run_version"),
        None
    );
    drop(lock);
    cache_store::merge_string_list("warnings", "dirs", &["second".into()]);
    tokio::time::timeout(std::time::Duration::from_secs(2), async {
        while !vibe_rs::work::idle() {
            vibe_rs::work::finished().await;
        }
    })
    .await
    .unwrap();

    assert_eq!(
        cache_store::read_string("telemetry", "last_run_version").as_deref(),
        Some("3.0.0")
    );
    assert_eq!(
        cache_store::read_string_list("warnings", "dirs").unwrap(),
        ["first", "second"]
    );
}
