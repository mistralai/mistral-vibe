//! The cat's `frames.data` parses into the expected rows, dots and steps per variant.

use super::{parse, CatVariant, FRAMES};

#[test]
fn frames_data_parses_with_the_expected_counts() {
    let names: Vec<&str> = parse(FRAMES).iter().map(|(name, _)| *name).collect();
    assert_eq!(names, ["LeChat", "LeChonk"]);
    for (variant, dots, steps) in [(CatVariant::LeChat, 72, 26), (CatVariant::LeChonk, 75, 26)] {
        let frames = variant.frames();
        assert_eq!(frames.rows.len(), 12);
        assert_eq!(frames.rows.iter().map(Vec::len).sum::<usize>(), dots);
        assert_eq!(frames.transitions.len(), steps);
    }
}
