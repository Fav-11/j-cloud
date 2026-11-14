; JCloudServer NSIS Installer Script
; Build with: makensis installer.nsi
; Requires NSIS 3.0+ (https://nsis.sourceforge.io/Download)

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"

;---------------------------------------------------------------
; General Settings
;---------------------------------------------------------------
Name "J-Cloud Laptop Server"
OutFile "JCloudServer-Setup.exe"
InstallDir "$LOCALAPPDATA\\Programs\\J-Cloud"
InstallDirRegKey HKCU "Software\\J-Cloud" "InstallDir"
RequestExecutionLevel user

; Installer + uninstaller application icon (J-Cloud logo, multi-resolution .ico)
Icon "assets\\jc_logo.ico"
UninstallIcon "assets\\jc_logo.ico"
ShowInstDetails show
ShowUninstDetails show

;---------------------------------------------------------------
; Modern UI Settings (no external bitmaps)
;---------------------------------------------------------------
!define MUI_ABORTWARNING
!define MUI_ICON "assets\\jc_logo.ico"
!define MUI_UNICON "assets\\jc_logo.ico"

!define MUI_WELCOMEPAGE_TITLE "Welcome to the J-Cloud Laptop Server Setup"
!define MUI_WELCOMEPAGE_TEXT "This wizard will install J-Cloud Laptop Server on your computer.$\n$\nClick Next to continue."
!define MUI_FINISHPAGE_TITLE "Setup Complete"
!define MUI_FINISHPAGE_TEXT "J-Cloud Laptop Server has been installed.$\n$\nClick Finish to close this wizard."
!define MUI_FINISHPAGE_RUN "$INSTDIR\\JCloudServer.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Launch J-Cloud Laptop Server"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "LICENSE.txt"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_WELCOME
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "English"

;---------------------------------------------------------------
; Version Information
;---------------------------------------------------------------
!define APP_VERSION "1.0.1"

VIProductVersion "1.0.1.0"
VIAddVersionKey "ProductName" "J-Cloud"
VIAddVersionKey "CompanyName" "J-Cloud"
VIAddVersionKey "LegalCopyright" "Copyright © 2024 J-Cloud"
VIAddVersionKey "FileDescription" "J-Cloud Laptop Server"
VIAddVersionKey "FileVersion" "1.0.1.0"
VIAddVersionKey "ProductVersion" "1.0.1.0"
VIAddVersionKey "ProductDescription" "J-Cloud Laptop Server - Secure file access from your phone"
VIAddVersionKey "Publisher" "J-Cloud"
VIAddVersionKey "PublisherURL" "https://j-cloud.example.com"

;---------------------------------------------------------------
; Installer Sections
;---------------------------------------------------------------
Section "MainApplication" SEC_MAIN
    SetOutPath "$INSTDIR"

    ; Copy the executable and _internal folder
    File /r "dist\\JCloudServer\\*.*"

    ; Write uninstaller
    WriteUninstaller "$INSTDIR\\Uninstall.exe"

    ; Write installation directory to registry (for detection/updates)
    WriteRegStr HKCU "Software\\J-Cloud" "InstallDir" "$INSTDIR"
    WriteRegStr HKCU "Software\\J-Cloud" "Version" "${APP_VERSION}"

    ; ====== Add/Remove Programs entry ======
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "DisplayName" "J-Cloud Laptop Server"
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "UninstallString" '"$INSTDIR\\Uninstall.exe"'
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "DisplayIcon" "$INSTDIR\\JCloudServer.exe"
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "Publisher" "J-Cloud"
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "Version" "${APP_VERSION}"
    WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "InstallLocation" "$INSTDIR"
    WriteRegDWORD HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "NoModify" 1
    WriteRegDWORD HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud" "NoRepair" 1
    ; =======================================

    ; Create Start Menu shortcuts
    CreateDirectory "$SMPROGRAMS\\J-Cloud"
    CreateShortCut "$SMPROGRAMS\\J-Cloud\\J-Cloud Laptop Server.lnk" "$INSTDIR\\JCloudServer.exe" "" "$INSTDIR\\JCloudServer.exe" 0
    CreateShortCut "$SMPROGRAMS\\J-Cloud\\Uninstall.lnk" "$INSTDIR\\Uninstall.exe" "" "$INSTDIR\\Uninstall.exe" 0

    ; Create Desktop shortcut (automatic, for the installing user)
    CreateShortCut "$DESKTOP\\J-Cloud.lnk" "$INSTDIR\\JCloudServer.exe" "" "$INSTDIR\\JCloudServer.exe" 0
SectionEnd

;---------------------------------------------------------------
; Uninstaller Section
;---------------------------------------------------------------
Section "Uninstall"
    ; Warn if the server is running; locked files cannot be removed.
    ; The user should quit via the tray icon before uninstalling.
    ${If} ${FileExists} "$INSTDIR\\JCloudServer.exe"
        MessageBox MB_OKCANCEL "Close the J-Cloud server (tray icon -> Quit) before uninstalling.$\n$\nClick OK to continue anyway, or Cancel to quit the installer." IDOK ContinueUninstall
        Abort
    ContinueUninstall:
    ${EndIf}

    ; Remove Start Menu shortcuts
    Delete "$SMPROGRAMS\\J-Cloud\\J-Cloud Laptop Server.lnk"
    Delete "$SMPROGRAMS\\J-Cloud\\Uninstall.lnk"
    RMDir "$SMPROGRAMS\\J-Cloud"

    ; Remove Desktop shortcut created by this installer
    Delete "$DESKTOP\\J-Cloud.lnk"

    ; Remove Desktop shortcut (backward compatibility with older installs)
    Delete "$DESKTOP\\J-Cloud Laptop Server.lnk"

    ; Remove installed files (preserves %LOCALAPPDATA%\J-Cloud user data)
    RMDir /r "$INSTDIR"

    ; Remove registry keys
    DeleteRegKey HKCU "Software\\J-Cloud"
    DeleteRegKey HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\J-Cloud"
SectionEnd

;---------------------------------------------------------------
; Functions
;---------------------------------------------------------------
Function .onInit
    ; Check if already installed; compare versions and offer upgrade
    ReadRegStr $R0 HKCU "Software\\J-Cloud" "InstallDir"
    StrCmp $R0 "" Done NotInstalled

NotInstalled:
    ; Read the installed version and compare with this installer's version
    ReadRegStr $R1 HKCU "Software\\J-Cloud" "Version"
    StrCmp $R1 "" Done UnknownVersion

    ; Compare installed version vs new version (simple string compare works
    ; because both are canonical x.y.z dotted-decimal strings).
    ${If} ${APP_VERSION} == $R1
        DetailPrint "Same version already installed ($R1). Reinstalling."
    ${ElseIf} ${APP_VERSION} > $R1
        DetailPrint "Upgrading J-Cloud Laptop Server from $R1 to ${APP_VERSION}."
    ${Else}
        DetailPrint "Downgrading J-Cloud Laptop Server from $R1 to ${APP_VERSION}."
    ${EndIf}

    ; Warn if a previous version is running; locked files cannot be overwritten.
    ${If} ${FileExists} "$R0\\JCloudServer.exe"
        MessageBox MB_OKCANCEL "Close the J-Cloud server (tray icon -> Quit) before upgrading.$\n$\nClick OK to continue anyway, or Cancel to quit the installer." IDOK ContinueInstall
        Abort
    ContinueInstall:
    ${EndIf}

    Goto Done

UnknownVersion:
    DetailPrint "J-Cloud Laptop Server is already installed (version unknown)."

Done:
FunctionEnd

Function un.onInit
    ; Read the install dir so the uninstaller can stop the server first.
    ReadRegStr $R0 HKCU "Software\\J-Cloud" "InstallDir"
    Goto Done

Done:
FunctionEnd

Function un.onUninstSuccess
    ; Hide the success message box
    HideWindow
FunctionEnd