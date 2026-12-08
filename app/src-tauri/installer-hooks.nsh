; brindle's steps in its Windows installer and uninstaller, hooked into Tauri's
; NSIS template (bundle.windows.nsis.installerHooks in tauri.windows.conf.json).
; Written against @tauri-apps/cli 2.12.3's installer.nsi, whose Section Install
; inserts NSIS_HOOK_PREINSTALL right after SetOutPath $INSTDIR, then closes the
; app; and whose Section Uninstall inserts NSIS_HOOK_PREUNINSTALL first, then
; closes the app, deletes the files the last installer listed (not an older
; build's engine\<BUILD>\ folder), removes the app's own data when
; $DeleteAppDataCheckboxState is 1, and inserts NSIS_HOOK_POSTUNINSTALL last.
;
; Of the uninstaller's steps, none runs on an update ($UpdateMode): the old
; build's daemon and psmux servers keep running through one
; (scripts/build_engine_windows.py).
; What it does is scripts/uninstall_windows.py's (installed as
; $INSTDIR\uninstall_windows.py), run with the Python of the engine build that
; engine\BUILD names.
;
; Before the template closes a running app (CheckIfAppIsRunning, with Windows'
; Restart Manager), a silent or passive run closes the app where Restart
; Manager can't: in another Windows session (close-app-in-other-sessions.ps1).
; If it can't either, the run stops saying why, rather than with the
; template's bare exit code 2.

; This file's folder, read here at the top level: a macro's body expands where it is inserted, in
; Tauri's generated installer.nsi, where ${__FILEDIR__} would name another folder.
!define BRINDLE_HOOKS_DIR "${__FILEDIR__}"

!macro BRINDLE_CLOSE_APP_IN_OTHER_SESSIONS
  ${If} ${Silent}
  ${OrIf} $PassiveMode = 1
    InitPluginsDir
    File "/oname=$PLUGINSDIR\close-app-in-other-sessions.ps1" "${BRINDLE_HOOKS_DIR}\close-app-in-other-sessions.ps1"
    ; Through the environment: the path is never parsed as part of a command line.
    System::Call 'kernel32::SetEnvironmentVariable(t "BRINDLE_SETUP_APP", t "$INSTDIR\${MAINBINARYNAME}.exe")'
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\close-app-in-other-sessions.ps1"'
    Pop $R8
    Pop $R9
    ; Only the script's own verdict (3: the app still runs in another session) stops the run. Anything
    ; else, PowerShell not running ("error") or the script failing, leaves it to the template's own check.
    ${If} $R8 == "3"
      StrCpy $R6 $R9 1 -1
      ${IfThen} $R6 == "$\n" ${|} StrCpy $R9 $R9 -1 ${|}
      StrCpy $R6 $R9 1 -1
      ${IfThen} $R6 == "$\r" ${|} StrCpy $R9 $R9 -1 ${|}
      StrCpy $R7 "${PRODUCTNAME} is open in another Windows session (session $R9) and could not be closed from this one. Close ${PRODUCTNAME} there, or run this from that session, then try again."
      System::Call 'kernel32::AttachConsole(i -1)i.r0'
      ${If} $0 != 0
        System::Call 'kernel32::GetStdHandle(i -11)i.r0'
        FileWrite $0 "$R7$\r$\n"
      ${EndIf}
      Abort $R7
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro BRINDLE_CLOSE_APP_IN_OTHER_SESSIONS
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ${If} $UpdateMode <> 1
    !insertmacro BRINDLE_CLOSE_APP_IN_OTHER_SESSIONS
    ; The app first, as the template does next (asking, unless silent): a running app would start the daemon again.
    !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
    ClearErrors
    FileOpen $R8 "$INSTDIR\engine\BUILD" r
    ${IfNot} ${Errors}
      FileRead $R8 $R9
      FileClose $R8
      StrCpy $R8 $R9 1 -1
      ${IfThen} $R8 == "$\n" ${|} StrCpy $R9 $R9 -1 ${|}
      StrCpy $R8 $R9 1 -1
      ${IfThen} $R8 == "$\r" ${|} StrCpy $R9 $R9 -1 ${|}
      ${If} ${FileExists} "$INSTDIR\engine\$R9\python\python.exe"
      ${AndIf} ${FileExists} "$INSTDIR\uninstall_windows.py"
        StrCpy $R8 ""
        ${IfThen} $DeleteAppDataCheckboxState = 1 ${|} StrCpy $R8 " --delete-data" ${|}
        nsExec::ExecToLog '"$INSTDIR\engine\$R9\python\python.exe" -I -B "$INSTDIR\uninstall_windows.py" --install "$INSTDIR" --profile "$PROFILE"$R8'
        Pop $R8
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    ; The engine folder whole, with what no installer listed: older builds' folders, .sweep-* leftovers.
    RMDir /r /REBOOTOK "$INSTDIR\engine"
    RMDir /REBOOTOK "$INSTDIR"
  ${EndIf}
!macroend
