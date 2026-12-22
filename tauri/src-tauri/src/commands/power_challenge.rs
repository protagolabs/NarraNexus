//! Route keyboard cancellation outside WebKit, including nested Google frames.
use tauri::menu::{MenuItem, Submenu};

mod owner;

use std::sync::{LazyLock, Mutex};
use tauri::{Emitter, Manager};

static OWNER: LazyLock<Mutex<owner::Owner>> = LazyLock::new(Default::default);
const MENU: &str = "power-verification";

pub fn dispatch(app: &tauri::AppHandle, name: &str) {
    if !matches!(name, "power-cancel" | "power-focus") {
        return;
    }
    let attempt = OWNER.lock().ok().and_then(|slot| slot.attempt.clone());
    if let Some(attempt) = attempt {
        let _ = app.emit_to("main", &format!("{name}-{attempt}"), ());
    }
}

// Synchronous so IPC reserves the order before any asynchronous listener setup.
#[tauri::command]
pub fn reserve_power_challenge(window: tauri::WebviewWindow) -> Result<u64, String> {
    if window.label() != "main" {
        return Err("invalid verification context".into());
    }
    Ok(OWNER
        .lock()
        .map_err(|_| "verification menu unavailable")?
        .reserve())
}

#[tauri::command]
pub async fn power_challenge_menu(
    window: tauri::WebviewWindow,
    attempt: String,
    generation: u64,
    enabled: bool,
) -> Result<bool, String> {
    if window.label() != "main"
        || attempt.len() != 32
        || !attempt.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err("invalid verification context".into());
    }
    // Mutate the owner and the single AppKit menu on the same event loop.
    let app = window.app_handle().clone();
    let (tx, rx) = tokio::sync::oneshot::channel();
    window
        .run_on_main_thread(move || {
            let result = update(&app, generation, attempt, enabled);
            if let Err(error) = &result {
                log::warn!("verification menu update failed: {error}");
            }
            let _ = tx.send(result);
        })
        .map_err(|e| e.to_string())?;
    rx.await.map_err(|e| e.to_string())?
}

fn update(
    app: &tauri::AppHandle,
    generation: u64,
    attempt: String,
    enabled: bool,
) -> Result<bool, String> {
    let menu = app.menu().ok_or("application menu unavailable")?;
    if !OWNER
        .lock()
        .map_err(|_| "verification menu unavailable")?
        .update(generation, attempt, enabled)
    {
        return Ok(false);
    }
    if let Some(item) = menu.get(MENU) {
        if !enabled {
            menu.remove(&item).map_err(|e| e.to_string())?;
        }
        return Ok(enabled);
    }
    if !enabled {
        return Ok(false);
    }
    let cancel = MenuItem::with_id(
        app,
        "power-cancel",
        "Cancel Verification",
        true,
        Some("CmdOrCtrl+Period"),
    )
    .map_err(|e| e.to_string())?;
    let focus = MenuItem::with_id(
        app,
        "power-focus",
        "Focus Cancel Button",
        true,
        Some("CmdOrCtrl+Shift+Period"),
    )
    .map_err(|e| e.to_string())?;
    let submenu = Submenu::with_id_and_items(app, MENU, "Verification", true, &[&cancel, &focus])
        .map_err(|e| e.to_string())?;
    menu.append(&submenu).map_err(|e| e.to_string())?;
    Ok(true)
}
