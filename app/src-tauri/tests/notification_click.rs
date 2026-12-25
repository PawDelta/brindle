//! What a click on one of the app's Windows notifications resolves to
//! (src/notifications.rs): the pure part, without a toast or a window.

use brindle_desktop_lib::notifications::{About, Click, Notifications};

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
    // A chat message's link goes to the page, not the browser.
    let chat = "brindle://chat/o_acme/c_general?seq=4";
    let message = shown.remember(About { link: Some(chat.into()), session: None });
    assert_eq!(shown.click(&message), Click::Chat(chat.into()));
}
