//! Route keyboard cancellation outside WebKit, including nested Google frames.
use tauri::menu::{MenuItem, Submenu};

#[tauri::command]
pub async fn power_challenge_menu(
    window: tauri::WebviewWindow,
    attempt: String,
    enabled: bool,
) -> Result<(), String> {
    if window.label() != "main"
        || attempt.len() != 32
        || !attempt.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err("invalid verification context".into());
    }
    use tauri::Manager;
    let app = window.app_handle();
    let menu = app.menu().ok_or("application menu unavailable")?;
    let id = format!("power-verification-{attempt}");
    if !enabled {
        if let Some(item) = menu.get(id.as_str()) {
            menu.remove(&item).map_err(|e| e.to_string())?;
        }
        return Ok(());
    }
    let cancel = MenuItem::with_id(
        app,
        format!("power-cancel-{attempt}"),
        "Cancel Verification",
        true,
        Some("CmdOrCtrl+Period"),
    )
    .map_err(|e| e.to_string())?;
    let focus = MenuItem::with_id(
        app,
        format!("power-focus-{attempt}"),
        "Focus Cancel Button",
        true,
        Some("CmdOrCtrl+Shift+Period"),
    )
    .map_err(|e| e.to_string())?;
    let submenu = Submenu::with_id_and_items(app, id, "Verification", true, &[&cancel, &focus])
        .map_err(|e| e.to_string())?;
    menu.append(&submenu).map_err(|e| e.to_string())
}
