!define PREVIEW_PRODUCT_KEY "Software\ohyes-wang\jkxt-public"
!define PREVIEW_UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\jkxt-public"
Var PreviewInstallDir
Var MigratePreview

!macro NSIS_HOOK_PREINSTALL
  StrCpy $MigratePreview "0"
  ReadRegStr $PreviewInstallDir SHCTX "${PREVIEW_PRODUCT_KEY}" ""
  ReadRegStr $R0 SHCTX "${PREVIEW_UNINSTALL_KEY}" "Publisher"
  ReadRegStr $R1 SHCTX "${PREVIEW_UNINSTALL_KEY}" "MainBinaryName"

  ${If} $PreviewInstallDir != ""
  ${AndIf} $R0 == "${MANUFACTURER}"
  ${AndIf} $R1 == "${MAINBINARYNAME}.exe"
  ${AndIf} ${FileExists} "$PreviewInstallDir\${MAINBINARYNAME}.exe"
  ${AndIf} ${FileExists} "$PreviewInstallDir\uninstall.exe"
    ${If} $INSTDIR == "$LOCALAPPDATA\${PRODUCTNAME}"
    ${OrIf} $INSTDIR == $PreviewInstallDir
      StrCpy $MigratePreview "1"
      StrCpy $INSTDIR $PreviewInstallDir
      SetOutPath $INSTDIR
    ${EndIf}
  ${EndIf}
!macroend

!macro MigratePreviewShortcut folder
  !insertmacro IsShortcutTarget "${folder}\jkxt-public.lnk" "$INSTDIR\${MAINBINARYNAME}.exe"
  Pop $R0
  ${If} $R0 == 1
    ${If} ${FileExists} "${folder}\${PRODUCTNAME}.lnk"
      !insertmacro IsShortcutTarget "${folder}\${PRODUCTNAME}.lnk" "$INSTDIR\${MAINBINARYNAME}.exe"
      Pop $R0
      ${If} $R0 == 1
        Delete "${folder}\jkxt-public.lnk"
      ${EndIf}
    ${Else}
      Rename "${folder}\jkxt-public.lnk" "${folder}\${PRODUCTNAME}.lnk"
    ${EndIf}
  ${EndIf}
!macroend

!macro BindShortcutIcon folder
  !insertmacro IsShortcutTarget "${folder}\${PRODUCTNAME}.lnk" "$INSTDIR\${MAINBINARYNAME}.exe"
  Pop $R0
  ${If} $R0 == 1
    !insertmacro ComHlpr_CreateInProcInstance ${CLSID_ShellLink} ${IID_IShellLink} r0 ""
    ${If} $0 P<> 0
      ${IUnknown::QueryInterface} $0 '("${IID_IPersistFile}",.r1)'
      ${If} $1 P<> 0
        ${IPersistFile::Load} $1 '("${folder}\${PRODUCTNAME}.lnk", ${STGM_READWRITE})'
        ${IShellLink::SetIconLocation} $0 '(w "$INSTDIR\business-monitor-desktop.ico", i 0)'
        ${IPersistFile::Save} $1 '("${folder}\${PRODUCTNAME}.lnk",1)'
        ${IUnknown::Release} $1 ""
      ${EndIf}
      ${IUnknown::Release} $0 ""
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ${If} $MigratePreview == "1"
    !insertmacro MigratePreviewShortcut "$SMPROGRAMS"
    !insertmacro MigratePreviewShortcut "$DESKTOP"
    DeleteRegKey SHCTX "${PREVIEW_UNINSTALL_KEY}"
    DeleteRegKey SHCTX "${PREVIEW_PRODUCT_KEY}"
  ${EndIf}
  !insertmacro BindShortcutIcon "$SMPROGRAMS"
  !insertmacro BindShortcutIcon "$DESKTOP"
!macroend
