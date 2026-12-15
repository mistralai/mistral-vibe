//! Unit tests for the side-by-side Organization | Workspace OIDC picker and helpers.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::mouse;
use vibe_rs::setup::auth::oidc::{
    display_org_name, match_suggested_tenant, OidcListTenants, OidcSelectTenant, OidcTenantOption,
    OidcTenantRef,
};
use vibe_rs::setup::auth::tenant_picker::{PickerOutcome, PickerPane, TenantPicker};
use vibe_rs::setup::wizard::{
    mouse as wizard_mouse, paint, screens, Action, OnboardingState, Screen,
};

fn render_wizard_at(state: &mut OnboardingState, w: u16, h: u16) -> String {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(w, h)).unwrap();
    terminal
        .draw(|f| paint::draw(&mut app, state, f, Rect::new(0, 0, w, h)))
        .unwrap();
    (0..h)
        .map(|y| {
            (0..w)
                .map(|x| terminal.backend().buffer()[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn click_at(col: u16, row: u16) -> (MouseEvent, MouseEvent) {
    let down = MouseEvent {
        kind: MouseEventKind::Down(MouseButton::Left),
        column: col,
        row,
        modifiers: KeyModifiers::NONE,
    };
    let up = MouseEvent {
        kind: MouseEventKind::Up(MouseButton::Left),
        column: col,
        row,
        modifiers: KeyModifiers::NONE,
    };
    (down, up)
}

#[test]
fn oidc_tenant_helpers_and_split_pane_wizard_picker_navigate_filter_and_disambiguate() {
    let listed: OidcListTenants = serde_json::from_value(json!({
        "tenants": [
            {
                "organizationId": "11111111-aaaa-bbbb-cccc-000000000001",
                "organizationName": "Acme",
                "workspaceId": "ws-1",
                "workspaceName": "Default"
            },
            {
                "organizationId": "22222222-aaaa-bbbb-cccc-000000000002",
                "organizationName": "Acme",
                "workspaceId": "ws-2a",
                "workspaceName": "Staging"
            },
            {
                "organizationId": "22222222-aaaa-bbbb-cccc-000000000002",
                "organizationName": "Acme",
                "workspaceId": "ws-2b",
                "workspaceName": "Production"
            },
            {
                "organizationId": "33333333-aaaa-bbbb-cccc-000000000003",
                "organizationName": "Beta",
                "workspaceId": "ws-3",
                "workspaceName": "Main"
            }
        ],
        "current": { "organizationId": "33333333-aaaa-bbbb-cccc-000000000003", "workspaceId": "ws-3" },
        "suggested": { "organizationId": "22222222-aaaa-bbbb-cccc-000000000002", "workspaceId": "ws-2b" }
    }))
    .unwrap();
    assert_eq!(listed.tenants.len(), 4);
    assert!(listed.env_override.is_none());

    let selected: OidcSelectTenant = serde_json::from_value(json!({
        "organizationId": "22222222-aaaa-bbbb-cccc-000000000002",
        "workspaceId": "ws-2b",
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed",
        "shellApiKeyPreserved": false
    }))
    .unwrap();
    assert_eq!(selected.stored_api_key_removal.as_deref(), Some("removed"));
    assert_eq!(selected.shell_api_key_preserved, Some(false));

    assert_eq!(
        display_org_name(&listed.tenants[0], &listed.tenants),
        "Acme (11111111)"
    );
    assert_eq!(
        display_org_name(&listed.tenants[1], &listed.tenants),
        "Acme (22222222)"
    );
    assert_eq!(
        display_org_name(&listed.tenants[3], &listed.tenants),
        "Beta"
    );

    assert_eq!(
        match_suggested_tenant(&listed.tenants, listed.suggested.as_ref())
            .map(|t| t.workspace_id.as_str()),
        Some("ws-2b")
    );
    assert_eq!(
        match_suggested_tenant(
            &listed.tenants,
            Some(&OidcTenantRef {
                organization_id: Some("33333333-aaaa-bbbb-cccc-000000000003".into()),
                workspace_id: None,
            })
        )
        .map(|t| t.workspace_id.as_str()),
        Some("ws-3")
    );
    assert!(match_suggested_tenant(
        &listed.tenants,
        Some(&OidcTenantRef {
            organization_id: Some("22222222-aaaa-bbbb-cccc-000000000002".into()),
            workspace_id: None,
        })
    )
    .is_none());

    let mut state = OnboardingState {
        open: true,
        screen: Screen::TenantSelection,
        tenant_picker: TenantPicker::new(
            listed.tenants.clone(),
            listed.suggested.as_ref(),
            listed.current.as_ref(),
        ),
        ..Default::default()
    };
    // Filtering matches display names ONLY (never raw UUID fragments like "bbbb-cccc").
    state.tenant_picker.org_filter = "bbbb-cccc".into();
    assert!(state.tenant_picker.org_rows().is_empty());
    state.tenant_picker.org_filter.clear();
    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);
    assert_eq!(state.tenant_picker.org_list.selected(), 1);
    assert_eq!(state.tenant_picker.ws_list.selected(), 1);
    let initial_height = state.tenant_picker.visible_rows();

    let rendered = render_wizard_at(&mut state, 100, 30);
    assert!(rendered.contains("Organizations"), "{rendered}");
    assert!(rendered.contains("Workspaces"), "{rendered}");
    assert!(rendered.contains('│'), "{rendered}");
    assert!(rendered.contains("Acme (22222222) (2)"), "{rendered}");
    assert!(rendered.contains("Staging"), "{rendered}");
    assert!(rendered.contains("Production"), "{rendered}");
    assert!(rendered.contains("↑↓ navigate"), "{rendered}");
    assert!(rendered.contains("→/Enter workspaces"), "{rendered}");
    assert!(rendered.contains("Esc skip"), "{rendered}");
    assert!(!rendered.contains("↑↓/jk"), "{rendered}");

    // Moving down in left pane immediately updates right pane to Beta's workspace without height jump.
    assert!(screens::handle_key(&mut state, key(KeyCode::Down)).is_none());
    assert_eq!(state.tenant_picker.org_list.selected(), 2);
    assert_eq!(state.tenant_picker.ws_list.selected(), 0);
    assert_eq!(state.tenant_picker.visible_rows(), initial_height);
    let on_beta = render_wizard_at(&mut state, 100, 30);
    assert!(on_beta.contains("Main"), "{on_beta}");
    assert!(on_beta.contains("Enter select"), "{on_beta}");

    // Moving back up restores Acme (22222222) and re-highlights preferred workspace Production (index 1).
    assert!(screens::handle_key(&mut state, key(KeyCode::Up)).is_none());
    assert_eq!(state.tenant_picker.ws_list.selected(), 1);

    // Right arrow / Tab / Enter on multi-workspace org focuses the right pane.
    assert!(screens::handle_key(&mut state, key(KeyCode::Right)).is_none());
    assert_eq!(state.tenant_picker.focus, PickerPane::Workspaces);
    assert_eq!(state.tenant_picker.ws_list.selected(), 1);
    let ws_focused = render_wizard_at(&mut state, 100, 30);
    assert!(ws_focused.contains("←/Esc back"), "{ws_focused}");

    // Paste into right pane strips all control characters (tabs, ESC, CR/LF).
    state.tenant_picker.paste("st\t\x1bag\r\n");
    assert_eq!(state.tenant_picker.ws_filter, "stag");
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::SelectTenant { workspace_id, .. }) if workspace_id == "ws-2a"
    ));

    // Esc clears workspace filter, second Esc returns focus to Organizations pane.
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert!(state.tenant_picker.ws_filter.is_empty());
    assert_eq!(state.tenant_picker.focus, PickerPane::Workspaces);
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);

    // Tab enters Workspaces and Shift+Tab / BackTab returns to Organizations.
    assert!(screens::handle_key(&mut state, key(KeyCode::Tab)).is_none());
    assert_eq!(state.tenant_picker.focus, PickerPane::Workspaces);
    assert!(screens::handle_key(&mut state, key(KeyCode::BackTab)).is_none());
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);

    // Selecting a 1-workspace org (Beta) commits immediately on Enter (1-step fast path).
    for ch in "beta".chars() {
        assert!(screens::handle_key(&mut state, key(KeyCode::Char(ch))).is_none());
    }
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::SelectTenant { workspace_id, .. }) if workspace_id == "ws-3"
    ));

    // Esc clears org filter, second Esc skips selection.
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert!(state.tenant_picker.org_filter.is_empty());
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Esc)),
        Some(Action::SkipTenantSelection)
    ));

    // Single-org user starts directly focused on Workspaces with Esc skip (no back).
    let single_org = TenantPicker::new(
        vec![
            OidcTenantOption {
                organization_id: "org-only".into(),
                organization_name: "Mistral AI".into(),
                workspace_id: "ws-a".into(),
                workspace_name: "Alpha".into(),
            },
            OidcTenantOption {
                organization_id: "org-only".into(),
                organization_name: "Mistral AI".into(),
                workspace_id: "ws-b".into(),
                workspace_name: "Beta".into(),
            },
        ],
        None,
        None,
    );
    assert_eq!(single_org.focus, PickerPane::Workspaces);
    assert!(!single_org.can_focus_orgs());
    assert_eq!(single_org.hints()[2], ("Esc", "skip"));
}

#[test]
fn split_pane_narrow_fallback_unicode_truncation_and_mouse_interaction() {
    let tenants = vec![
        OidcTenantOption {
            organization_id: "org-jp".into(),
            organization_name: "日本語オーガニゼーション株式会社".into(),
            workspace_id: "ws-jp-1".into(),
            workspace_name: "プロダクション環境メイン".into(),
        },
        OidcTenantOption {
            organization_id: "org-jp".into(),
            organization_name: "日本語オーガニゼーション株式会社".into(),
            workspace_id: "ws-jp-2".into(),
            workspace_name: "ステージング環境テスト".into(),
        },
        OidcTenantOption {
            organization_id: "org-2".into(),
            organization_name: "Globex".into(),
            workspace_id: "ws-g".into(),
            workspace_name: "Default".into(),
        },
    ];
    let mut state = OnboardingState {
        open: true,
        screen: Screen::TenantSelection,
        tenant_picker: TenantPicker::new(tenants, None, None),
        ..Default::default()
    };

    // Wide terminal: split pane preserves vertical divider cell column even with wide CJK labels.
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(72, 24)).unwrap();
    terminal
        .draw(|f| paint::draw(&mut app, &mut state, f, Rect::new(0, 0, 72, 24)))
        .unwrap();
    let buf = terminal.backend().buffer();
    let divider_cols: Vec<u16> = (0..24)
        .filter_map(|y| (0..72).find(|&x| buf[(x, y)].symbol() == "│"))
        .collect();
    assert!(divider_cols.len() >= 3, "expected split-pane divider rows");
    assert!(
        divider_cols.iter().all(|&c| c == divider_cols[0]),
        "divider column shifted: {divider_cols:?}"
    );

    // Mouse wheel through the real router (`mouse::route_at` -> `wizard_mouse::handle_mouse`)
    // scrolls the pane under the pointer without changing focus.
    let ws_area = state.tenant_picker.ws_pane_area;
    let org_area = state.tenant_picker.org_pane_area;
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);
    assert_eq!(state.tenant_picker.ws_list.selected(), 0);
    let wheel_down = MouseEvent {
        kind: MouseEventKind::ScrollDown,
        column: ws_area.x + 1,
        row: ws_area.y + 2,
        modifiers: KeyModifiers::NONE,
    };
    let routed = mouse::route_at(&mut app, wheel_down, f64::from(wheel_down.row));
    assert_eq!(routed, Some(mouse::MouseTarget::OnboardingTenantList));
    assert!(
        wizard_mouse::handle_mouse(&mut app, &mut state, wheel_down, routed.unwrap()).is_none()
    );
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);
    assert_eq!(state.tenant_picker.ws_list.selected(), 1);

    // Click on workspace row 1 focuses Workspaces pane (without committing on first click from org focus).
    let (down, up) = click_at(ws_area.x + 1, ws_area.y + 3);
    assert_eq!(state.tenant_picker.handle_mouse(down), PickerOutcome::None);
    assert_eq!(state.tenant_picker.handle_mouse(up), PickerOutcome::None);
    assert_eq!(state.tenant_picker.focus, PickerPane::Workspaces);
    assert_eq!(state.tenant_picker.ws_list.selected(), 1);

    // Second click on already-selected workspace row 1 commits it!
    let (down, up) = click_at(ws_area.x + 1, ws_area.y + 3);
    assert_eq!(state.tenant_picker.handle_mouse(down), PickerOutcome::None);
    assert_eq!(
        state.tenant_picker.handle_mouse(up),
        PickerOutcome::Selected {
            organization_id: "org-jp".into(),
            workspace_id: "ws-jp-2".into(),
        }
    );

    // Click on left pane row 1 (Globex) switches focus to Organizations & updates right pane.
    let (down, up) = click_at(org_area.x + 1, org_area.y + 3);
    assert_eq!(state.tenant_picker.handle_mouse(down), PickerOutcome::None);
    assert_eq!(state.tenant_picker.handle_mouse(up), PickerOutcome::None);
    assert_eq!(state.tenant_picker.focus, PickerPane::Organizations);
    assert_eq!(state.tenant_picker.org_list.selected(), 1);

    // Single-org user on a wide terminal renders single-pane Workspaces only, and org clicks/wheel never steal focus.
    let mut single_state = OnboardingState {
        open: true,
        screen: Screen::TenantSelection,
        tenant_picker: TenantPicker::new(
            vec![
                OidcTenantOption {
                    organization_id: "org-only".into(),
                    organization_name: "Mistral AI".into(),
                    workspace_id: "ws-a".into(),
                    workspace_name: "Alpha".into(),
                },
                OidcTenantOption {
                    organization_id: "org-only".into(),
                    organization_name: "Mistral AI".into(),
                    workspace_id: "ws-b".into(),
                    workspace_name: "Beta".into(),
                },
            ],
            None,
            None,
        ),
        ..Default::default()
    };
    let single_rendered = render_wizard_at(&mut single_state, 100, 24);
    assert!(
        single_rendered.contains("Workspaces — Mistral AI"),
        "{single_rendered}"
    );
    assert!(!single_rendered.contains('│'), "{single_rendered}");
    let ws_single_area = single_state.tenant_picker.ws_pane_area;
    single_state
        .tenant_picker
        .handle_wheel(true, Some((ws_single_area.x + 1, ws_single_area.y + 2)));
    assert_eq!(single_state.tenant_picker.focus, PickerPane::Workspaces);
    assert_eq!(single_state.tenant_picker.ws_list.selected(), 1);
    // Even if org_list has a layout hit, clicking it must not steal focus when !can_focus_orgs().
    single_state
        .tenant_picker
        .org_list
        .layout_rows(1, Rect::new(0, 0, 10, 1));
    let (down, up) = click_at(1, 0);
    assert_eq!(
        single_state.tenant_picker.handle_mouse(down),
        PickerOutcome::None
    );
    assert_eq!(
        single_state.tenant_picker.handle_mouse(up),
        PickerOutcome::None
    );
    assert_eq!(single_state.tenant_picker.focus, PickerPane::Workspaces);
    assert_eq!(single_state.tenant_picker.ws_list.selected(), 1);

    // Narrow terminal (< 56 cols): falls back gracefully to single-pane without vertical divider.
    let narrow_org = render_wizard_at(&mut state, 48, 22);
    assert!(narrow_org.contains("Organizations"), "{narrow_org}");
    assert!(!narrow_org.contains('│'), "{narrow_org}");
    state.tenant_picker.focus = PickerPane::Workspaces;
    let narrow_ws = render_wizard_at(&mut state, 48, 22);
    assert!(narrow_ws.contains("Workspaces — Globex"), "{narrow_ws}");
    assert!(!narrow_ws.contains('│'), "{narrow_ws}");
}
