//! The taskbar button's menu (Windows).
//!
//! On Windows the app has one icon: its taskbar button. There is no tray icon,
//! which Windows 11 would only keep in the hidden-icons overflow beside the
//! button. The button's own right-click menu already has "Pin to taskbar" and
//! "Close window"; the app adds a "Quit brindle" task to it (a jump list,
//! `add_quit_task`). The task starts the app's own executable with `QUIT_FLAG`:
//! the running instance gets those arguments through the single-instance
//! plugin and quits as its app menu would (`wants_quit`). Started with only
//! that flag and no instance running, the app exits without a window.
//!
//! The jump list belongs to an AppUserModelID: the process takes the app's
//! identifier as its own (`set_app_id`), the ID the NSIS installer gives its
//! Start Menu shortcut and notifications use, so the running window, the
//! shortcut, a pinned button and the list are one app to the shell.

#![cfg_attr(not(target_os = "windows"), allow(dead_code))]

/// The argument the "Quit brindle" task starts the app with.
pub const QUIT_FLAG: &str = "--quit";

/// Whether a launch's arguments (program name first) ask the running app to
/// quit: the quit flag and nothing else, so a brindle:// link or any other
/// launch never quits it.
pub fn wants_quit<S: AsRef<str>>(args: impl IntoIterator<Item = S>) -> bool {
    let mut args = args.into_iter().skip(1);
    matches!((args.next(), args.next()), (Some(flag), None) if flag.as_ref() == QUIT_FLAG)
}

#[cfg(target_os = "windows")]
pub use win::{add_quit_task, set_app_id};

#[cfg(target_os = "windows")]
mod win {
    use std::mem::ManuallyDrop;
    use std::path::Path;

    use windows::core::{Interface, Result, HSTRING};
    use windows::Win32::Storage::EnhancedStorage::PKEY_Title;
    use windows::Win32::System::Com::StructuredStorage::{PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PROPVARIANT_0_0_0};
    use windows::Win32::System::Com::{CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED};
    use windows::Win32::System::Variant::VT_LPWSTR;
    use windows::Win32::UI::Shell::Common::{IObjectArray, IObjectCollection};
    use windows::Win32::UI::Shell::PropertiesSystem::IPropertyStore;
    use windows::Win32::UI::Shell::{
        DestinationList, EnumerableObjectCollection, ICustomDestinationList, IShellLinkW, SHStrDupW,
        SetCurrentProcessExplicitAppUserModelID, ShellLink,
    };

    use super::QUIT_FLAG;

    /// The task's label in the taskbar button's menu.
    const QUIT_TITLE: &str = "Quit brindle";

    /// Take `app_id` as the process's AppUserModelID. Before any window exists:
    /// a window takes the process's ID when it is made.
    pub fn set_app_id(app_id: &str) -> Result<()> {
        // SAFETY: a plain call with a string that outlives it.
        unsafe { SetCurrentProcessExplicitAppUserModelID(&HSTRING::from(app_id)) }
    }

    /// COM for this thread while the list is written; the thread's own
    /// apartment kept when it already has one (tao's, on the main thread).
    struct Com(bool);

    impl Com {
        fn enter() -> Self {
            // SAFETY: balanced by Drop when it succeeded (S_FALSE included).
            Com(unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }.is_ok())
        }
    }

    impl Drop for Com {
        fn drop(&mut self) {
            if self.0 {
                // SAFETY: pairs the CoInitializeEx that succeeded in `enter`.
                unsafe { CoUninitialize() };
            }
        }
    }

    /// A VT_LPWSTR value (what the shell reads a link's title as), its string
    /// on the COM heap so PROPVARIANT's Drop (PropVariantClear) frees it.
    fn text_value(text: &str) -> Result<PROPVARIANT> {
        // SAFETY: SHStrDupW copies the string into CoTaskMemAlloc'd memory, owned by the value.
        let text = unsafe { SHStrDupW(&HSTRING::from(text))? };
        Ok(PROPVARIANT {
            Anonymous: PROPVARIANT_0 {
                Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                    vt: VT_LPWSTR,
                    wReserved1: 0,
                    wReserved2: 0,
                    wReserved3: 0,
                    Anonymous: PROPVARIANT_0_0_0 { pwszVal: text },
                }),
            },
        })
    }

    /// Write the taskbar button's jump list for `app_id`: one task, "Quit
    /// brindle", which starts `exe` with `QUIT_FLAG`. Replaces the list a
    /// previous run wrote.
    pub fn add_quit_task(app_id: &str, exe: &Path) -> Result<()> {
        let _com = Com::enter();
        let exe = HSTRING::from(exe);
        // SAFETY: COM calls on interfaces this function creates and holds.
        unsafe {
            let link: IShellLinkW = CoCreateInstance(&ShellLink, None, CLSCTX_INPROC_SERVER)?;
            link.SetPath(&exe)?;
            link.SetArguments(&HSTRING::from(QUIT_FLAG))?;
            link.SetIconLocation(&exe, 0)?;
            let props: IPropertyStore = link.cast()?;
            props.SetValue(&PKEY_Title, &text_value(QUIT_TITLE)?)?;
            props.Commit()?;

            let tasks: IObjectCollection = CoCreateInstance(&EnumerableObjectCollection, None, CLSCTX_INPROC_SERVER)?;
            tasks.AddObject(&link)?;

            let list: ICustomDestinationList = CoCreateInstance(&DestinationList, None, CLSCTX_INPROC_SERVER)?;
            list.SetAppID(&HSTRING::from(app_id))?;
            let mut min_slots = 0u32;
            // The items the person removed from the old list: tasks can't be removed, so none to honour.
            let _removed: IObjectArray = list.BeginList(&mut min_slots)?;
            if let Err(e) = list.AddUserTasks(&tasks) {
                let _ = list.AbortList();
                return Err(e);
            }
            list.CommitList()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn taskbar_quit_flag_is_recognised_alone_and_nothing_else_quits() {
        assert!(wants_quit(["brindle.exe", QUIT_FLAG]));
        for args in [
            // A plain launch, a brindle:// link (deep_links::from_args), the flag among others.
            vec!["brindle.exe"],
            vec!["brindle.exe", "brindle://open/inbox"],
            vec!["brindle.exe", "brindle://open?q=--quit"],
            vec!["brindle.exe", QUIT_FLAG, "brindle://open/inbox"],
            vec!["brindle.exe", "--version"],
            // The program name alone is never the flag.
            vec![QUIT_FLAG],
        ] {
            assert!(!wants_quit(&args), "{args:?}");
        }
    }
}
