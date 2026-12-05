//! Startup marks stay in memory until the engine confirms a staff account.
//! Incomplete starts remain useful, including starts with no terminal to attach.
use std::fs::{self, File};
use std::io::{Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use tauri::Manager;

const RECORD_VERSION: u32 = 2;
const STEPS: &[&str] = &[
    "instance_wait_started", "instance_wait_finished", "instance_claim_started", "instance_claim_finished",
    "tauri_context_created", "tauri_build_started", "tauri_build_finished", "tauri_setup_started",
    "tauri_setup_finished", "page_load_started", "webview", "page_load_finished",
    "engine_swap_started", "engine_swap_restart_started", "engine_swap_restart_finished",
    "engine_swap_old_record_removed", "engine_swap_replacement_published", "engine_swap_replacement_connected",
    "engine_swap", "daemon_start_entered", "daemon_start_in_entered", "daemon_start_child_acquired",
    "daemon_start_listener_ready", "replacement_start_entered", "replacement_start_in_entered",
    "replacement_start_child_acquired", "replacement_start_listener_ready",
    "daemon", "meta", "snapshot", "sessions_feed",
    "shell_painted", "panes_ready", "recovery_complete", "terminal_attached",
];

struct Timing<W> {
    since: Instant,
    started: u128,
    steps: [Option<u128>; STEPS.len()],
    webview_inline_to_module_ms: Option<u64>,
    relaunch_wait_ms: Option<u64>,
    output: Option<(W, u64)>,
    opening_marker: Option<PathBuf>,
}

impl<W: Write + Seek> Timing<W> {
    fn new() -> Self {
        Self {
            since: Instant::now(),
            started: SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis(),
            steps: [None; STEPS.len()],
            webview_inline_to_module_ms: None,
            relaunch_wait_ms: None,
            output: None,
            opening_marker: None,
        }
    }

    fn line(&self) -> String {
        let mut line = format!("{{\"version\":{},\"started_unix_ms\":{},\"elapsed_ms\":{{", RECORD_VERSION, self.started);
        for (i, step) in STEPS.iter().enumerate() {
            if i > 0 { line.push(','); }
            let value = self.steps[i].map(|ms| ms.to_string()).unwrap_or_else(|| "null".into());
            // u128 has at most 39 digits: the record never changes length.
            line.push_str(&format!("\"{step}\":{value:>39}"));
        }
        // The webview and relaunch helper have their own clocks, so their
        // durations sit outside the app's elapsed marks.
        let boot = self.webview_inline_to_module_ms.map(|ms| ms.to_string()).unwrap_or_else(|| "null".into());
        let wait = self.relaunch_wait_ms.map(|ms| ms.to_string()).unwrap_or_else(|| "null".into());
        line.push_str(&format!("}},\"webview_inline_to_module_ms\":{boot:>39},\"relaunch_wait_ms\":{wait:>39}}}\n"));
        line
    }

    fn persist(&mut self) {
        if self.output.is_none() { return; }
        let line = self.line();
        if let Some((file, offset)) = self.output.as_mut() {
            // Best effort only: diagnostics never change startup's outcome.
            let _ = file.seek(SeekFrom::Start(*offset))
                .and_then(|_| file.write_all(line.as_bytes()))
                .and_then(|_| file.flush());
        }
    }

    fn mark(&mut self, step: &str, inline_to_module_ms: Option<f64>) {
        self.mark_at(step, self.since.elapsed().as_millis(), inline_to_module_ms);
    }

    fn mark_at(&mut self, step: &str, elapsed_ms: u128, inline_to_module_ms: Option<f64>) {
        let daemon_start = step.starts_with("daemon_start_");
        let step = if daemon_start && self.has_mark("engine_swap_old_record_removed") {
            // An initial start may have adopted the old child and entered
            // handover. Preserve those timestamps and track the new child.
            match step {
                "daemon_start_entered" => "replacement_start_entered",
                "daemon_start_in_entered" => "replacement_start_in_entered",
                "daemon_start_child_acquired" => "replacement_start_child_acquired",
                "daemon_start_listener_ready" => "replacement_start_listener_ready",
                _ => return,
            }
        } else {
            step
        };
        let Some(index) = STEPS.iter().position(|known| *known == step) else { return };
        if self.steps[index].is_some() { return; }
        if (step.starts_with("engine_swap") || daemon_start || step.starts_with("replacement_start_"))
            && self.has_mark("daemon")
        {
            return;
        }
        self.steps[index] = Some(elapsed_ms);
        if step == "webview" {
            self.webview_inline_to_module_ms = inline_to_module_ms
                .filter(|ms| (0.0..u64::MAX as f64).contains(ms))
                .map(|ms| ms as u64);
        }
        if matches!(step, "terminal_attached" | "panes_ready") {
            if let Some(marker) = self.opening_marker.take() {
                let _ = fs::remove_file(marker);
            }
        }
        self.persist();
    }

    fn has_mark(&self, step: &str) -> bool {
        STEPS.iter().zip(&self.steps).any(|(name, mark)| *name == step && mark.is_some())
    }
}

static TIMING: OnceLock<Mutex<Timing<File>>> = OnceLock::new();
static AUTHORIZING: OnceLock<()> = OnceLock::new();

pub fn begin(relaunch_wait_ms: Option<u64>) {
    let _ = TIMING.set(Mutex::new(Timing { relaunch_wait_ms, ..Timing::new() }));
}

pub fn hold_room(home: &Path) {
    if let Some(timing) = TIMING.get() {
        if let Ok(mut timing) = timing.lock() {
            timing.hold_room_in(home);
        }
    }
}

pub fn open(app: &tauri::AppHandle) {
    if AUTHORIZING.set(()).is_err() { return; }
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        // Never hold the timing lock across daemon discovery or the backend:
        // marks and startup continue even when the account cannot be checked.
        let staff = observe_after_recovery(
            |path| app.state::<crate::daemon::Engine>().get(path),
            || std::thread::park_timeout(std::time::Duration::from_millis(250)),
        );
        let Ok(dir) = app.path().app_data_dir() else { return };
        let Some(timing) = TIMING.get() else { return };
        let Ok(mut timing) = timing.lock() else { return };
        timing.open_in(&dir, staff);
    });
}

fn observe_after_recovery(
    get: impl Fn(&str) -> Result<(u16, String), String>,
    mut pending: impl FnMut(),
) -> bool {
    loop {
        if let Some(staff) = staff_after_recovery(&get) { return staff; }
        // Only active recovery keeps authorization pending. Failed or unknown
        // answers finish without a file; this observer never holds startup.
        pending();
    }
}

fn staff_after_recovery(get: impl Fn(&str) -> Result<(u16, String), String>) -> Option<bool> {
    let resuming = match get("/v1/meta") {
        Ok((200, body)) => serde_json::from_str::<serde_json::Value>(&body).ok()
            .and_then(|v| v.get("resuming").and_then(serde_json::Value::as_bool)),
        _ => None,
    };
    match resuming {
        Some(true) => None,
        Some(false) => Some(crate::updates::engine_says_staff(get)),
        None => Some(false),
    }
}

impl Timing<File> {
    fn hold_room_in(&mut self, home: &Path) {
        if fs::create_dir_all(home).is_err() { return; }
        let marker = home.join("app-opening");
        let staged = home.join(format!(".app-opening-{}-{}", std::process::id(), self.started));
        let Ok(file) = File::create_new(&staged) else { return };
        drop(file);
        if fs::rename(&staged, &marker).is_ok() {
            self.opening_marker = Some(marker);
        } else {
            let _ = fs::remove_file(staged);
        }
    }

    fn open_in(&mut self, dir: &Path, staff: bool) {
        if !staff { return; }
        if std::fs::create_dir_all(dir).is_err() { return; }
        let Ok(mut file) = File::options().create(true).truncate(false).write(true).open(dir.join("app-startup.log")) else { return };
        let Ok(offset) = file.seek(SeekFrom::End(0)) else { return };
        self.output = Some((file, offset));
        self.persist();
    }
}

pub fn mark(step: &str) {
    record_step(step, None);
}

fn record_step(step: &str, inline_to_module_ms: Option<f64>) {
    if let Some(timing) = TIMING.get() {
        if let Ok(mut timing) = timing.lock() { timing.mark(step, inline_to_module_ms); }
    }
}

#[tauri::command]
pub fn app_startup_step(app: tauri::AppHandle, step: String, inline_to_module_ms: Option<f64>) {
    record_step(&step, inline_to_module_ms);
    if matches!(step.as_str(), "panes_ready" | "recovery_complete") { open(&app); }
}

#[tauri::command]
pub fn app_library_timing(label: String, start_ms: f64, elapsed: f64, decode: f64, status: u16) {
    const LABELS: &[&str] = &[
        "library-list", "library-scopes", "library-results", "library-folders", "library-people", "library-work",
        "doc", "plan-record", "plan-access", "plan-sync", "design-owner", "shared-design", "design-history",
        "design-revision", "design-work", "design-receipts", "plan-render", "design-render",
    ];
    if std::env::var("BRINDLE_TIMING").as_deref() == Ok("1") && LABELS.contains(&label.as_str()) {
        eprintln!("brindle-library-timing app {label} start={start_ms:.0} ms={elapsed:.2} decode={decode:.2} status={status}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn app_opening_marker_clears_at_first_ready_mark() {
        for (first, second) in [("terminal_attached", "panes_ready"), ("panes_ready", "terminal_attached")] {
            let home = std::env::current_dir().unwrap()
                .join(format!("target/app-opening-{}-{first}", std::process::id()));
            let marker = home.join("app-opening");
            let mut timing = Timing::<File>::new();
            timing.hold_room_in(&home);
            assert!(marker.is_file());
            timing.mark("shell_painted", None);
            assert!(marker.is_file());
            timing.mark(first, None);
            assert!(!marker.exists());

            File::create(&marker).unwrap();
            timing.mark(second, None);
            assert!(marker.is_file());
            std::fs::remove_dir_all(home).unwrap();
        }
    }

    #[test]
    fn deadline_during_recovery_keeps_startup_authorization_pending() {
        let dir = std::env::current_dir().unwrap().join(format!("target/startup-deadline-{}", std::process::id()));
        let mut timing = Timing::<File> { relaunch_wait_ms: Some(137), ..Timing::new() };
        timing.mark("panes_ready", None); // the launch page's deadline settles while the engine is still resuming
        let resuming = std::cell::Cell::new(true);
        let observations = std::cell::Cell::new(0);
        let staff = observe_after_recovery(|path| {
            if path == "/v1/meta" {
                observations.set(observations.get() + 1);
                Ok((200, format!(r#"{{"resuming":{}}}"#, resuming.get())))
            } else {
                assert!(!resuming.get(), "account check must follow recovery");
                Ok((200, r#"{"staff":true}"#.into()))
            }
        }, || {
            assert!(!dir.exists() && timing.output.is_none());
            resuming.set(false); // the background observer's next turn, without another startup mark
        });
        timing.open_in(&dir, staff);
        assert!(timing.output.is_some(), "completed recovery must publish the buffered staff record");
        assert_eq!(observations.get(), 2);
        drop(timing);
        let record: serde_json::Value = serde_json::from_slice(&std::fs::read(dir.join("app-startup.log")).unwrap()).unwrap();
        assert!(record["elapsed_ms"]["panes_ready"].is_number());
        assert_eq!(record["relaunch_wait_ms"], 137);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn non_staff_startup_leaves_no_file() {
        let dir = std::env::current_dir().unwrap().join(format!("target/startup-account-{}", std::process::id()));
        let mut timing = Timing::<File>::new();
        timing.mark("webview", None);
        let non_staff = observe_after_recovery(|path| Ok((200, if path == "/v1/meta" {
            r#"{"resuming":false}"#.into()
        } else { r#"{"staff":false}"#.into() })), || panic!("non-staff must finish without a file"));
        timing.open_in(&dir, non_staff);
        assert!(!dir.exists() && timing.output.is_none());
        let unknown = observe_after_recovery(|path| if path == "/v1/meta" {
            Ok((200, r#"{"resuming":false}"#.into()))
        } else { Err("offline".into()) }, || panic!("failed staff check must finish without a file"));
        timing.open_in(&dir, unknown);
        assert!(!dir.exists());
        let no_answer = observe_after_recovery(|path| Ok((200, if path == "/v1/meta" {
            r#"{"resuming":false}"#.into()
        } else { r#"{"staff":null}"#.into() })), || panic!("unknown staff must finish without a file"));
        timing.open_in(&dir, no_answer);
        assert!(!dir.exists());
        let recovering = staff_after_recovery(|path| {
            assert_eq!(path, "/v1/meta");   // no backend account request while recovery runs
            Ok((200, r#"{"resuming":true}"#.into()))
        });
        assert_eq!(recovering, None);
        assert!(!dir.exists());
        let staff = staff_after_recovery(|path| Ok((200, if path == "/v1/meta" {
            r#"{"resuming":false}"#.into()
        } else { r#"{"staff":true}"#.into() })));
        timing.open_in(&dir, staff.unwrap());
        drop(timing);
        let record: serde_json::Value = serde_json::from_slice(&std::fs::read(dir.join("app-startup.log")).unwrap()).unwrap();
        assert!(record["elapsed_ms"]["webview"].is_number());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn startup_record_preserves_native_order_and_the_separate_page_duration() {
        let app_marks = [
            "instance_wait_started", "instance_wait_finished", "instance_claim_started",
            "instance_claim_finished", "tauri_context_created", "tauri_build_started",
            "tauri_build_finished", "tauri_setup_started", "tauri_setup_finished",
            "page_load_started", "webview", "page_load_finished", "engine_swap_started",
            "engine_swap_restart_started", "engine_swap_restart_finished",
        ];
        let published = [
            "engine_swap_replacement_published", "engine_swap_replacement_connected",
            "engine_swap", "daemon",
        ];
        let removed = [
            "engine_swap_old_record_removed", "engine_swap", "replacement_start_entered",
            "replacement_start_in_entered", "replacement_start_child_acquired",
            "replacement_start_listener_ready", "daemon",
        ];
        for (handover, other_path) in [
            (published.as_slice(), removed.as_slice()),
            (removed.as_slice(), published.as_slice()),
        ] {
            let mut timing = Timing::<Cursor<Vec<u8>>>::new();
            let steps = app_marks.iter().chain(handover);
            for (i, &step) in steps.clone().enumerate() {
                let page_duration = (step == "webview").then_some(42.75);
                timing.mark_at(step, 100 * (i as u128 + 1), page_duration);
            }
            assert!(timing.output.is_none());
            timing.output = Some((Cursor::new(Vec::new()), 0));
            timing.persist();
            timing.mark_at("webview", 3000, Some(900.0));
            timing.mark_at("daemon_start_listener_ready", 3100, None);

            let bytes = timing.output.as_ref().unwrap().0.get_ref();
            let record: serde_json::Value = serde_json::from_slice(bytes).unwrap();
            for (i, &step) in steps.enumerate() {
                assert_eq!(record["elapsed_ms"][step].as_u64(), Some(100 * (i as u64 + 1)), "{step}");
            }
            assert_eq!(record["webview_inline_to_module_ms"].as_u64(), Some(42));
            for &step in other_path.iter().filter(|step| !handover.contains(step)) {
                assert!(record["elapsed_ms"].get(step).unwrap().is_null());
            }
        }

        // start_in can adopt the old child and enter handover from inside its
        // readiness loop. The second start belongs to the replacement.
        let mut timing = Timing::<Cursor<Vec<u8>>>::new();
        for (i, step) in [
            "daemon_start_entered", "daemon_start_in_entered", "daemon_start_child_acquired",
            "engine_swap_started", "engine_swap_old_record_removed", "engine_swap",
            "replacement_start_entered", "daemon_start_in_entered", "daemon_start_child_acquired",
            "daemon_start_listener_ready", "daemon",
        ].into_iter().enumerate() {
            timing.mark_at(step, (i + 1) as u128, None);
        }
        let record: serde_json::Value = serde_json::from_str(&timing.line()).unwrap();
        let elapsed = &record["elapsed_ms"];
        assert_eq!(elapsed["daemon_start_child_acquired"], 3);
        assert_eq!(elapsed["engine_swap_old_record_removed"], 5);
        assert_eq!(elapsed["replacement_start_entered"], 7);
        assert_eq!(elapsed["replacement_start_in_entered"], 8);
        assert_eq!(elapsed["replacement_start_child_acquired"], 9);
        assert_eq!(elapsed["replacement_start_listener_ready"], 10);
        assert!(elapsed["daemon_start_listener_ready"].is_null());
    }

    #[test]
    fn startup_record_keeps_one_line_and_first_times() {
        let mut timing = Timing::new();
        let previous = b"previous start\n";
        timing.output = Some((Cursor::new(previous.to_vec()), previous.len() as u64));
        timing.persist();
        let size = timing.output.as_ref().unwrap().0.get_ref().len();
        let partial: serde_json::Value = serde_json::from_slice(&timing.output.as_ref().unwrap().0.get_ref()[previous.len()..]).unwrap();
        assert_eq!(partial["version"], RECORD_VERSION);
        assert!(partial["elapsed_ms"]["recovery_complete"].is_null());
        assert!(partial["elapsed_ms"]["terminal_attached"].is_null());
        timing.mark("not a milestone: secret", None);
        // Exercise the initial start marks before record removal routes them
        // to the replacement marks.
        let (initial_start, other_steps): (Vec<_>, Vec<_>) = STEPS.iter().copied()
            .partition(|step| step.starts_with("daemon_start_"));
        for step in initial_start.into_iter().chain(other_steps) {
            timing.mark(step, (step == "webview").then_some(25.0));
            let first = timing.steps;
            timing.mark(step, None);
            assert_eq!(timing.steps, first);
            let bytes = timing.output.as_ref().unwrap().0.get_ref();
            assert_eq!(bytes.len(), size);
            assert!(bytes.starts_with(previous));
            assert_eq!(bytes.iter().filter(|b| **b == b'\n').count(), 2);
            let record: serde_json::Value = serde_json::from_slice(&bytes[previous.len()..]).unwrap();
            assert!(record["elapsed_ms"][step].is_number());
            assert!(!String::from_utf8_lossy(bytes).contains("secret"));
        }

        let mut reused = Timing::<Cursor<Vec<u8>>>::new();
        reused.mark("daemon", None);
        reused.mark("engine_swap_started", None);
        reused.mark("engine_swap", None);
        let record: serde_json::Value = serde_json::from_str(&reused.line()).unwrap();
        assert!(record["elapsed_ms"]["engine_swap_started"].is_null());
        assert!(record["elapsed_ms"]["engine_swap"].is_null());
    }
}
