use super::RegionId;

/// Exhaustive on purpose: a new variant fails to compile here; give it the next slot and append it to `RegionId::ALL`.
fn slot(id: RegionId) -> usize {
    match id {
        RegionId::Main => 0,
        RegionId::Loading => 1,
        RegionId::Goal => 2,
        RegionId::BottomApp => 3,
        RegionId::RailWindow => 4,
        RegionId::CodePreview => 5,
        RegionId::Preview => 6,
        RegionId::SessionsTitle => 7,
        RegionId::PreviewHeader => 8,
        RegionId::Screen => 9,
    }
}

#[test]
fn all_lists_every_region_once() {
    for (index, id) in RegionId::ALL.into_iter().enumerate() {
        assert_eq!(slot(id), index, "{id:?}");
    }
}
