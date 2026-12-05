//! Notifications a click on brings brindle forward (Windows).
//!
//! The notification plugin shows a Windows toast through notify-rust and
//! tauri-winrt-notification, whose toast names nothing for Windows to launch:
//! only the in-process `Activated` event can hear a click, and the plugin
//! listens for it only while the page has an `onAction` listener (none until
//! its first PR notification). Nothing hears a click from the notification
//! centre at all: an unpackaged app has no COM activator for Windows to call.
//!
//! So on Windows the app shows its toasts itself (`notification_show`, which
//! the page calls; `show` for the shell's own). Each carries a token, and a
//! click launches `brindle://notification/<token>` (protocol activation: the
//! scheme deep_links registers), from the toast on screen or from the
//! notification centre. The single-instance plugin hands that link to the
//! running app (`from_args`); the toast's `Activated` event, when Windows
//! raises it too, gets there first. Either way the click is taken once
//! (`Notifications::click`): the main window comes forward, and a PR's link
//! opens in the browser; any other notification shows the Inbox (only its
//! session's items when it has one) through the page's deep links. A token
//! this app never showed (a toast from an earlier run) only brings the window
//! forward. The toast is the app's own, by its identifier, so it shows
//! brindle's name and icon (the Start Menu shortcut's, taskbar.rs).
//!
//! macOS and Linux keep the plugin's notifications.

#![cfg_attr(not(target_os = "windows"), allow(dead_code))]

use std::collections::hash_map::RandomState;
use std::collections::VecDeque;
use std::hash::{BuildHasher, Hasher};
use std::sync::Mutex;

use tauri::{AppHandle, Emitter, Manager, Runtime};

use crate::deep_links::{DeepLinks, EVENT as DEEP_LINK_EVENT};

/// The link a click on a toast launches the app with, before its token.
const LINK_PREFIX: &str = "brindle://notification/";
/// The page's Inbox, as a deep link (app/src/lib/deeplink.ts).
const INBOX_LINK: &str = "brindle://inbox";
/// The most notifications whose clicks are remembered: older ones only bring the window forward.
const KEPT: usize = 64;

/// What a notification is about.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct About {
    /// The page it is about (an opened PR), opened in the browser.
    pub link: Option<String>,
    /// The session (its root id) whose Inbox items it is about.
    pub session: Option<String>,
}

/// What a click on a notification does, besides bringing the main window forward.
#[derive(Debug, PartialEq)]
pub enum Click {
    /// Open this page in the browser.
    Open(String),
    /// Show the Inbox, only this session's items when there is one.
    Inbox(Option<String>),
    /// Nothing more: a notification already clicked, or one this app never showed.
    Focus,
}

fn plain_id(id: &str) -> bool {
    !id.is_empty() && id.len() <= 64 && id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}

impl About {
    /// Where a click on it takes the person: its web page, else its session's Inbox, else the Inbox.
    pub fn click(&self) -> Click {
        if let Some(link) = self.link.as_ref().filter(|l| l.starts_with("https://") || l.starts_with("http://")) {
            return Click::Open(link.clone());
        }
        Click::Inbox(self.session.clone().filter(|s| plain_id(s)))
    }
}

/// The deep link the page opens the Inbox at for `session`.
fn inbox_link(session: Option<&str>) -> String {
    match session {
        Some(session) => format!("{INBOX_LINK}?session={session}"),
        None => INBOX_LINK.to_owned(),
    }
}

/// The notifications this app showed, by token; one that was clicked keeps its token, without its subject.
pub struct Notifications(Mutex<Shown>);

struct Shown {
    /// Makes the tokens of this run unguessable: a link from outside can't click one.
    salt: RandomState,
    next: u64,
    kept: VecDeque<(String, Option<About>)>,
}

impl Default for Notifications {
    fn default() -> Self {
        Notifications(Mutex::new(Shown { salt: RandomState::new(), next: 0, kept: VecDeque::new() }))
    }
}

impl Notifications {
    /// Remember a notification about `about`; its token, for the link a click on it launches.
    pub fn remember(&self, about: About) -> String {
        let mut shown = self.0.lock().unwrap_or_else(|e| e.into_inner());
        shown.next += 1;
        let mut hasher = shown.salt.build_hasher();
        hasher.write_u64(shown.next);
        let token = format!("{:016x}{}", hasher.finish(), shown.next);
        shown.kept.push_back((token.clone(), Some(about)));
        let extra = shown.kept.len().saturating_sub(KEPT);
        shown.kept.drain(..extra);
        token
    }

    /// A click on the notification `token`: where it takes the person the first time, `Focus` after.
    pub fn click(&self, token: &str) -> Click {
        let mut shown = self.0.lock().unwrap_or_else(|e| e.into_inner());
        match shown.kept.iter_mut().find(|(kept, _)| kept == token).and_then(|(_, about)| about.take()) {
            Some(about) => about.click(),
            None => Click::Focus,
        }
    }
}

/// XML text, escaped for an element or an attribute.
fn escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            c => out.push(c),
        }
    }
    out
}

/// The toast: its title and body; a click on it, or on its "Open on GitHub" button when it has a
/// `link`, launches `brindle://notification/<token>`.
fn toast_xml(title: &str, body: &str, token: &str, link: bool) -> String {
    let launch = escape(&format!("{LINK_PREFIX}{token}"));
    let actions = if link {
        format!(r#"<actions><action content="Open on GitHub" arguments="{launch}" activationType="protocol"/></actions>"#)
    } else {
        String::new()
    };
    format!(
        r#"<toast launch="{launch}" activationType="protocol"><visual><binding template="ToastGeneric"><text>{}</text><text>{}</text></binding></visual>{actions}</toast>"#,
        escape(title),
        escape(body),
    )
}

/// Bring the main window forward, restored if minimised.
fn bring_forward<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// A click on the notification `token`: the window comes forward and goes to what it is about.
pub fn clicked<R: Runtime>(app: &AppHandle<R>, token: &str) {
    let click = app.state::<Notifications>().click(token);
    bring_forward(app);
    match click {
        Click::Open(url) => {
            if let Err(e) = crate::open_url(url) {
                eprintln!("brindle: notification click: {e}");
            }
        }
        Click::Inbox(session) => {
            if app.state::<DeepLinks>().keep([inbox_link(session.as_deref())]) {
                // The app's page only, as deep_links tells it.
                let _ = app.emit_to("main", DEEP_LINK_EVENT, ());
            }
        }
        Click::Focus => {}
    }
}

/// Whether a launch's arguments (program name first) are a click on a notification: then it is
/// taken here, and is no link for the page.
pub fn from_args<R: Runtime, S: AsRef<str>>(app: &AppHandle<R>, args: impl IntoIterator<Item = S>) -> bool {
    let mut args = args.into_iter().skip(1);
    match (args.next(), args.next()) {
        (Some(arg), None) => match arg.as_ref().strip_prefix(LINK_PREFIX) {
            Some(token) => {
                clicked(app, token.trim_end_matches('/'));
                true
            }
            None => false,
        },
        _ => false,
    }
}

/// Show a notification whose click brings the window forward to what it is about (Windows only;
/// elsewhere an error, and the caller uses the notification plugin).
pub fn show<R: Runtime>(app: &AppHandle<R>, title: &str, body: &str, about: About) -> Result<(), String> {
    #[cfg(target_os = "windows")]
    {
        let link = about.link.is_some();
        let token = app.state::<Notifications>().remember(about);
        let xml = toast_xml(title, body, &token, link);
        let handle = app.clone();
        win::show(&app.config().identifier, &xml, move || clicked(&handle, &token)).map_err(|e| e.to_string())
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, title, body, about);
        Err("brindle shows its own notifications only on Windows".into())
    }
}

/// The page's notification on Windows (app/src/screens/Inbox/notify.ts): `link`, the page it is
/// about (an opened PR); `session`, the session whose Inbox item it is.
#[tauri::command]
pub fn notification_show<R: Runtime>(
    app: AppHandle<R>,
    title: String,
    body: String,
    link: Option<String>,
    session: Option<String>,
) -> Result<(), String> {
    show(&app, &title, &body, About { link, session })
}

#[cfg(target_os = "windows")]
mod win {
    use windows::core::{Result, HSTRING};
    use windows::Data::Xml::Dom::XmlDocument;
    use windows::Foundation::TypedEventHandler;
    use windows::UI::Notifications::{ToastNotification, ToastNotificationManager};

    /// Show the toast `xml` as the app `app_id`; `on_click` runs when Windows reports a click on it
    /// to this process (the toast on screen).
    pub fn show(app_id: &str, xml: &str, on_click: impl Fn() + Send + 'static) -> Result<()> {
        let doc = XmlDocument::new()?;
        doc.LoadXml(&HSTRING::from(xml))?;
        let toast = ToastNotification::CreateToastNotification(&doc)?;
        toast.Activated(&TypedEventHandler::new(move |_, _| {
            on_click();
            Ok(())
        }))?;
        ToastNotificationManager::CreateToastNotifierWithId(&HSTRING::from(app_id))?.Show(&toast)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_notification_click_opens_its_pr_else_its_sessions_inbox_once() {
        let shown = Notifications::default();
        let pr = shown.remember(About { link: Some("https://github.com/o/r/pull/408".into()), session: Some("sup1".into()) });
        let item = shown.remember(About { link: None, session: Some("sup1".into()) });
        let plain = shown.remember(About::default());
        let odd = shown.remember(About { link: Some("file:///c:/x".into()), session: Some("../x".into()) });
        assert_eq!(shown.click(&pr), Click::Open("https://github.com/o/r/pull/408".into()));
        assert_eq!(shown.click(&item), Click::Inbox(Some("sup1".into())));
        assert_eq!(shown.click(&plain), Click::Inbox(None));
        assert_eq!(shown.click(&odd), Click::Inbox(None));
        // The toast's own event and its launched link are one click: the second only brings the window forward.
        assert_eq!(shown.click(&pr), Click::Focus);
        // A toast of an earlier run, or a token made up outside.
        assert_eq!(shown.click("0000000000000000"), Click::Focus);
        let other = Notifications::default().remember(About::default());
        assert_eq!(shown.click(&other), Click::Focus);
        // The page's deep link for a session's Inbox (deeplink.ts parseInboxLink).
        assert_eq!(inbox_link(Some("sup1")), "brindle://inbox?session=sup1");
        // The click launches the token's link from the toast and its button, its text kept as text.
        let xml = toast_xml("A <b> & \"c\"", "body", &pr, true);
        assert_eq!(xml.matches(&format!("\"{LINK_PREFIX}{pr}\"")).count(), 2, "{xml}");
        assert!(xml.contains("<text>A &lt;b&gt; &amp; &quot;c&quot;</text>"), "{xml}");
    }
}
