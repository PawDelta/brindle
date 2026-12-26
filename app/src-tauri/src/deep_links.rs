//! `brindle://` links from outside the app: a shared plan's "Open in brindle"
//! (brindle://plan/<org>/<plan>/<token>, brindle://plan/b/<token>; the URL
//! format is docs/deep-links.md).
//!
//! The scheme is registered with the system by the bundle (tauri.conf.json's
//! `plugins > deep-link`: the macOS Info.plist, the Windows installers, the
//! Linux .desktop file) and at run time on Windows and Linux. macOS sends
//! the original text in the Get URL Apple event. Windows and Linux pass it
//! as the sole argument, which the single-instance plugin forwards when a
//! second launch exits. We take that text before a URL parser can rewrite it.
//!
//! The shell never acts on a link. It keeps the ones with the `brindle`
//! scheme, up to a size, in a short queue and tells the app's page there are
//! some (`EVENT`); the page takes them (`deep_link_take`), checks each one
//! (app/src/lib/deeplink.ts) and opens what it names through the daemon, as
//! the account signed in. The queue holds a link the page isn't there for
//! yet (a cold start, a signed-out app at its sign-in) until it asks.

use std::sync::Mutex;

use tauri::{AppHandle, Emitter, Manager, Runtime};

/// What the page hears when links are waiting: no payload, it takes them.
pub const EVENT: &str = "deep-link";
/// The only scheme passed on.
const SCHEME: &str = "brindle";
const DOC_PREFIX: &str = "brindle://doc/";
const MEDIA_CONNECT_PREFIX: &str = "brindle://media/connect?";
/// The longest link kept: a plan link is well under it.
const MAX_LEN: usize = 512;
// Allow a 2048-character percent-encoded code and Bluesky's issuer hash prefix.
const MAX_MEDIA_CONNECT_LEN: usize = 6400;
/// The most links kept until the page takes them: older ones go first.
const MAX_WAITING: usize = 8;

fn plain_id(id: &str, max: usize) -> bool {
    !id.is_empty()
        && id.len() <= max
        && id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}

// Keep this grammar in sync with parseDocLink in app/src/lib/deeplink.ts.
fn valid_doc_path(path: &str) -> bool {
    match path.split_once('?') {
        Some((doc, query)) => {
            plain_id(doc, 128) && query.strip_prefix("org=").is_some_and(|org| plain_id(org, 64))
        }
        None => plain_id(path, 128),
    }
}

/// Links waiting for the page.
#[derive(Default)]
pub struct DeepLinks(Mutex<Vec<String>>);

impl DeepLinks {
    /// Keep the `brindle://` links among `urls`; true when any was kept.
    pub fn keep(&self, urls: impl IntoIterator<Item = String>) -> bool {
        let mut waiting = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let mut kept = 0;
        for url in urls {
            let max_len = if url.starts_with(MEDIA_CONNECT_PREFIX) { MAX_MEDIA_CONNECT_LEN } else { MAX_LEN };
            if url.len() <= max_len && url.split_once("://").is_some_and(|(scheme, _)| scheme == SCHEME) {
                // Preserve the invalid-link screen while refusing the malformed target.
                let url = match url.strip_prefix(DOC_PREFIX) {
                    Some(path) if !valid_doc_path(path) => DOC_PREFIX.to_owned(),
                    _ => url,
                };
                waiting.push(url);
                kept += 1;
            }
        }
        let extra = waiting.len().saturating_sub(MAX_WAITING);
        waiting.drain(..extra);
        kept > 0
    }

    /// Every link waiting, oldest first; the queue is left empty.
    pub fn take(&self) -> Vec<String> {
        std::mem::take(&mut *self.0.lock().unwrap_or_else(|e| e.into_inner()))
    }
}

/// Links arrived: kept for the page, which is told and brought to the front.
fn arrived<R: Runtime>(
    app: &AppHandle<R>,
    urls: impl IntoIterator<Item = String>,
    #[cfg(target_os = "macos")] request_activation: impl FnOnce(bool),
) -> bool {
    if !app.state::<DeepLinks>().keep(urls) {
        return false;
    }
    let window = app.get_webview_window("main");
    if let Some(window) = &window {
        let _ = window.unminimize();
        let _ = window.show();
        // macOS focuses the window once the link's Apple event is done (macos::bring_to_front).
        #[cfg(not(target_os = "macos"))]
        let _ = window.set_focus();
    }
    #[cfg(target_os = "macos")]
    request_activation(window.is_some());
    // The app's page only: a visual's child webview never hears of a link.
    let _ = app.emit_to("main", EVENT, ());
    true
}

/// The links waiting, for the app's page (only_main guards it like every command).
#[tauri::command]
pub fn deep_link_take(links: tauri::State<'_, DeepLinks>) -> Vec<String> {
    links.take()
}

/// Windows and Linux register the scheme even for an AppImage or a portable copy.
#[cfg(any(target_os = "windows", target_os = "linux"))]
pub fn register<R: Runtime>(app: &tauri::App<R>) {
    use tauri_plugin_deep_link::DeepLinkExt;

    let _ = app.deep_link().register_all();
}

/// The OS launches the app with a single URL argument. Treat any other invocation as a normal launch.
#[cfg(any(target_os = "windows", target_os = "linux"))]
pub fn from_args<R: Runtime>(app: &AppHandle<R>, args: impl IntoIterator<Item = String>) -> bool {
    let mut args = args.into_iter().skip(1);
    match (args.next(), args.next()) {
        (Some(url), None) => arrived(app, [url]),
        _ => false,
    }
}

#[cfg(target_os = "macos")]
pub mod macos {
    use std::cell::Cell;

    use dispatch2::DispatchQueue;
    use objc2::rc::Retained;
    use objc2::runtime::{AnyObject, Bool};
    use objc2::{class, define_class, msg_send, sel, DefinedClass, MainThreadMarker, MainThreadOnly};
    use objc2_foundation::{
        ns_string, NSAppleEventDescriptor, NSAppleEventManager, NSNotification, NSNotificationCenter, NSObject,
    };
    use tauri::{AppHandle, Manager};

    // Get URL uses 'GURL' as both the event class and the event ID.
    const GET_URL: u32 = u32::from_be_bytes(*b"GURL");
    const DIRECT_OBJECT: u32 = u32::from_be_bytes(*b"----");

    fn url_text(event: &NSAppleEventDescriptor) -> Option<String> {
        // SAFETY: The direct object is addressed by a four-byte keyword and returned as a descriptor.
        let text: Option<Retained<NSAppleEventDescriptor>> =
            unsafe { msg_send![event, paramDescriptorForKeyword: DIRECT_OBJECT] };
        text?.stringValue().map(|text| text.to_string())
    }

    /// When a link's arrival brings the app forward.
    #[derive(Debug, PartialEq, Eq)]
    enum Activation {
        /// No main window yet (a cold start): once the app is ready.
        WhenReady,
        /// After the Get URL handler returns. A request made inside it, while the browser's
        /// open is still in flight, is refused on current macOS; LaunchServices only brings
        /// the app forward itself when it launches it, so a running app stayed behind.
        AfterThisEvent,
    }

    fn activation_for(has_window: bool) -> Activation {
        if has_window {
            Activation::AfterThisEvent
        } else {
            Activation::WhenReady
        }
    }

    /// A Get URL event's links: kept, and the app's activation marked for when it is ready or
    /// handed to `enqueue`, which runs it on the main queue once the handler has returned.
    fn link_arrived<R: tauri::Runtime, A: FnOnce()>(
        app: &tauri::AppHandle<R>,
        urls: impl IntoIterator<Item = String>,
        pending: &Cell<bool>,
        activate: A,
        enqueue: impl FnOnce(A),
    ) -> bool {
        super::arrived(app, urls, |has_window| match activation_for(has_window) {
            // The launch Apple event can arrive before Tauri creates the main window.
            Activation::WhenReady => pending.set(true),
            Activation::AfterThisEvent => {
                pending.set(false);
                enqueue(activate);
            }
        })
    }

    /// Activate the app and raise its main window above the active app's windows.
    fn bring_to_front(app: &AppHandle, _mtm: MainThreadMarker) {
        let window = app.get_webview_window("main").and_then(|window| window.ns_window().ok());
        // SAFETY: AppKit is called on the main thread with the declared selectors and types, and
        // `window` is the main window's live NSWindow, which Tauri retains while the window exists.
        unsafe {
            let ns_app: Retained<AnyObject> = msg_send![class!(NSApplication), sharedApplication];
            let supports_activate: Bool = msg_send![&*ns_app, respondsToSelector: sel!(activate)];
            if supports_activate.as_bool() {
                // Cooperative: honoured when the browser yielded activation to us.
                let _: () = msg_send![&*ns_app, activate];
            }
            // Deprecated but still honoured for an app answering another app's open request.
            let _: () = msg_send![&*ns_app, activateIgnoringOtherApps: Bool::YES];
            if let Some(window) = window.and_then(|window| (window as *const AnyObject).as_ref()) {
                let _: () = msg_send![window, makeKeyAndOrderFront: None::<&AnyObject>];
                // Raises the window even if activation is refused: the link's page is in sight.
                let _: () = msg_send![window, orderFrontRegardless];
            }
        }
    }

    pub struct ListenerState {
        app: AppHandle,
        activation_pending: Cell<bool>,
    }

    define_class!(
        // SAFETY: NSObject has no subclassing requirements and Listener has no Drop implementation.
        #[unsafe(super = NSObject)]
        #[thread_kind = MainThreadOnly]
        #[ivars = ListenerState]
        pub struct Listener;

        impl Listener {
            #[unsafe(method(brindleWillFinishLaunching:))]
            fn will_finish_launching(&self, _notification: &NSNotification) {
                let manager = NSAppleEventManager::sharedAppleEventManager();
                // SAFETY: The selector below implements the Get URL handler's two-descriptor signature.
                let _: () = unsafe {
                    msg_send![&*manager, setEventHandler: self, andSelector: sel!(brindleGetUrl:reply:),
                              forEventClass: GET_URL, andEventID: GET_URL]
                };
            }

            #[unsafe(method(brindleGetUrl:reply:))]
            fn get_url(&self, event: &NSAppleEventDescriptor, _reply: Option<&NSAppleEventDescriptor>) {
                let state = self.ivars();
                let app = state.app.clone();
                let activate = move || {
                    let mtm = MainThreadMarker::new().expect("the main queue runs on the main thread");
                    bring_to_front(&app, mtm);
                };
                link_arrived(&state.app, url_text(event), &state.activation_pending, activate, |activate| {
                    DispatchQueue::main().exec_async(activate)
                });
            }
        }
    );

    impl Listener {
        pub fn activate_if_pending(&self) {
            if self.ivars().activation_pending.replace(false) {
                bring_to_front(&self.ivars().app, self.mtm());
            }
        }
    }

    /// Observe AppKit's will-finish notification before running the event loop. At that point
    /// AppKit's default handlers are installed, and the cold-start URL is still waiting.
    pub fn listen(app: &AppHandle) -> Retained<Listener> {
        let mtm = MainThreadMarker::new().expect("macOS launches the app on the main thread");
        let listener = Listener::alloc(mtm).set_ivars(ListenerState {
            app: app.clone(),
            activation_pending: Cell::new(false),
        });
        // SAFETY: NSObject's initializer and the notification selector have their declared signatures.
        unsafe {
            let listener: Retained<Listener> = msg_send![super(listener), init];
            NSNotificationCenter::defaultCenter().addObserver_selector_name_object(
                &listener,
                sel!(brindleWillFinishLaunching:),
                Some(ns_string!("NSApplicationWillFinishLaunchingNotification")),
                None,
            );
            listener
        }
    }

    #[cfg(test)]
    #[test]
    fn a_running_app_is_brought_forward_after_each_link_event_not_inside_it() {
        use std::cell::RefCell;
        use std::collections::VecDeque;

        let app = tauri::test::mock_builder()
            .manage(super::DeepLinks::default())
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        tauri::WebviewWindowBuilder::new(&app, "main", tauri::WebviewUrl::default()).build().unwrap();
        let pending = Cell::new(false);
        let activated = Cell::new(0);
        // Stands in for the main queue: activations run when it is drained, after the handler.
        let queue: RefCell<VecDeque<Box<dyn FnOnce() + '_>>> = RefCell::default();
        // Every later click finds the window: activating inside the handler left it behind.
        for link in ["brindle://plan/b/dsl_one", "brindle://plan/b/dsl_two"] {
            let activate = || activated.set(activated.get() + 1);
            assert!(link_arrived(app.handle(), [link.into()], &pending, activate, |activate| {
                queue.borrow_mut().push_back(Box::new(activate))
            }));
            assert_eq!(activated.get(), 0, "activation ran inside the Get URL handler");
            assert!(!pending.get());
        }
        assert_eq!(queue.borrow().len(), 2);
        while let Some(request) = queue.borrow_mut().pop_front() {
            request();
        }
        assert_eq!(activated.get(), 2);
    }

    #[cfg(test)]
    #[test]
    fn get_url_event_keeps_the_original_document_path() {
        use objc2::ClassType;

        let malformed = ns_string!("brindle://doc/discard/%2e%2e/doc_1?org=org_acme");
        let text = NSAppleEventDescriptor::descriptorWithString(malformed);
        // Construct the same descriptor as Launch Services, without posting an event.
        let event: Retained<NSAppleEventDescriptor> = unsafe {
            msg_send![NSAppleEventDescriptor::class(), appleEventWithEventClass: GET_URL,
                      eventID: GET_URL, targetDescriptor: None::<&NSAppleEventDescriptor>,
                      returnID: -1_i16, transactionID: 0_i32]
        };
        let _: () = unsafe { msg_send![&*event, setParamDescriptor: &*text, forKeyword: DIRECT_OBJECT] };
        assert_eq!(url_text(&event).unwrap(), malformed.to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "macos")]
    #[test]
    fn a_link_arrival_requests_app_activation_before_the_main_window_exists() {
        let app = tauri::test::mock_builder()
            .manage(DeepLinks::default())
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        let mut activation_window = None;
        assert!(arrived(app.handle(), ["brindle://org/org_acme".into()], |has_window| {
            activation_window = Some(has_window);
        }));
        assert_eq!(activation_window, Some(false));
    }

    #[test]
    fn only_brindle_links_of_a_plain_size_are_kept_and_taken_once() {
        let links = DeepLinks::default();
        let plan = "brindle://plan/b/dsl_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA".to_string();
        let long = format!("brindle://plan/b/{}", "a".repeat(MAX_LEN));
        let kept = links.keep([
            "https://plans.pawdelta.com/b/dsl_x".to_string(),
            "file:///etc/passwd".to_string(),
            "brindle-visual://localhost/x".to_string(),
            long,
            plan.clone(),
        ]);
        assert!(kept);
        assert_eq!(links.take(), [plan]);
        assert!(links.take().is_empty());
        assert!(!links.keep(["javascript:alert(1)".to_string()]));
    }

    #[test]
    fn a_media_callback_can_carry_a_percent_encoded_network_code() {
        let links = DeepLinks::default();
        let state = "s".repeat(128);
        let issuer = "a".repeat(64);
        let code = "%2F".repeat(2048);
        let callback = format!("{MEDIA_CONNECT_PREFIX}state={state}&code={issuer}~{code}");
        assert!(links.keep([callback.clone()]));
        assert_eq!(links.take(), [callback]);
    }

    #[test]
    fn a_page_that_never_asks_keeps_only_the_newest() {
        let links = DeepLinks::default();
        links.keep((0..MAX_WAITING + 3).map(|n| format!("brindle://plan/b/{n}")));
        let waiting = links.take();
        assert_eq!(waiting.len(), MAX_WAITING);
        assert_eq!(waiting.last().unwrap(), &format!("brindle://plan/b/{}", MAX_WAITING + 2));
    }

    #[test]
    fn native_ingress_rejects_a_document_path_that_would_normalize_to_a_valid_link() {
        let links = DeepLinks::default();
        let valid = "brindle://doc/doc_1?org=org_acme";
        let malformed = "brindle://doc/discard/%2e%2e/doc_1?org=org_acme";
        assert_eq!(tauri::Url::parse(malformed).unwrap().as_str(), valid);
        assert!(links.keep([malformed.into(), valid.into()]));
        assert_eq!(links.take(), ["brindle://doc/", valid]);
    }
}
