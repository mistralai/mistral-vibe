//! The machine and boot ids read as the shared app server reads them.

use std::path::Path;

use vibe_rs::shared_server::host_ids::{boot_id, first_id_in, machine_id, uuid_upper};

#[test]
fn a_uuid_is_uppercase_with_hyphens() {
    let bytes = [
        0xd3, 0xa1, 0xe5, 0xf7, 0x2b, 0x4c, 0x4d, 0x6e, 0x8f, 0x0a, 0x1b, 0x2c, 0x3d, 0x4e, 0x5f,
        0x60,
    ];
    assert_eq!(uuid_upper(bytes), "D3A1E5F7-2B4C-4D6E-8F0A-1B2C3D4E5F60");
}

#[test]
fn the_first_file_with_an_id_wins_without_its_whitespace() {
    let dir = tempfile::tempdir().unwrap();
    let missing = dir.path().join("missing");
    let blank = dir.path().join("blank");
    let found = dir.path().join("found");
    let later = dir.path().join("later");
    std::fs::write(&blank, " \n").unwrap();
    std::fs::write(&found, "  0123abcd\n").unwrap();
    std::fs::write(&later, "ffff\n").unwrap();

    let files: [&Path; 4] = [&missing, &blank, &found, &later];
    assert_eq!(first_id_in(&files), "0123abcd");
    assert_eq!(first_id_in(&[missing.as_path()]), "");
}

#[test]
fn this_host_has_a_machine_id_and_a_stable_boot_id() {
    assert!(!machine_id().is_empty());
    assert_eq!(machine_id(), machine_id());
    assert_eq!(boot_id(), boot_id());
    if cfg!(any(target_os = "macos", target_os = "linux")) {
        assert!(!boot_id().is_empty());
    }
}
