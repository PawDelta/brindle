; brindle's steps in its Windows uninstaller, hooked into Tauri's NSIS template
; (bundle.windows.nsis.installerHooks in tauri.windows.conf.json). Written
; against @tauri-apps/cli 2.12.3's installer.nsi, whose Section Uninstall
; inserts NSIS_HOOK_PREUNINSTALL first, then closes the app, deletes the files
; the last installer listed (not an older build's engine\<BUILD>\ folder),
; removes the app's own data when $DeleteAppDataCheckboxState is 1, and
; inserts NSIS_HOOK_POSTUNINSTALL last.
;
; Nothing here runs on an update ($UpdateMode): the old build's daemon and
; psmux servers keep running through one (scripts/build_engine_windows.py).
; What it does is scripts/uninstall_windows.py's (installed as
; $INSTDIR\uninstall_windows.py), run with the Python of the engine build that
; engine\BUILD names.

!macro NSIS_HOOK_PREUNINSTALL
  ${If} $UpdateMode <> 1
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
