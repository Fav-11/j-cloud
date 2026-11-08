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
InstallDir "$PROGRAMFILES64\J-Cloud"
InstallDirRegKey HKLM "Software\J-Cloud" "InstallDir"
RequestExecutionLevel admin

; Installer + uninstaller application icon (J-Cloud logo, multi-resolution .ico)
Icon "assets\jc_logo.ico"
UninstallIcon "assets\jc_logo.ico"
ShowInstDetails show
ShowUninstDetails show

;---------------------------------------------------------------
; Modern UI Settings (no external bitmaps)
;---------------------------------------------------------------
!define MUI_ABORTWARNING
!define MUI_ICON "assets\jc_logo.ico"
!define MUI_UNICON "assets\jc_logo.ico"

!define MUI_WELCOMEPAGE_TITLE "Welcome to the J-Cloud Laptop Server Setup"
!define MUI_WELCOMEPAGE_TEXT "This wizard will install J-Cloud Laptop Server on your computer.$\n$\nClick Next to continue."
!define MUI_FINISHPAGE_TITLE "Setup Complete"
!define MUI_FINISHPAGE_TEXT "J-Cloud Laptop Server has been installed.$\n$\nClick Finish to close this wizard."
!define MUI_FINISHPAGE_RUN "$INSTDIR\JCloudServer.exe"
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
VIProductVersion "1.0.1.0"
VIAddVersionKey "ProductName" "J-Cloud Laptop Server"
VIAddVersionKey "CompanyName" "J-Cloud"
VIAddVersionKey "LegalCopyright" "Copyright © 2024"
VIAddVersionKey "FileDescription" "J-Cloud Laptop Server Installer"
VIAddVersionKey "FileVersion" "1.0.1.0"
VIAddVersionKey "ProductVersion" "1.0.1.0"

;---------------------------------------------------------------
; Installer Sections
;---------------------------------------------------------------
Section "MainApplication" SEC_MAIN
    SetOutPath "$INSTDIR"
    
    ; Copy the executable and _internal folder
    File /r "dist\JCloudServer\*.*"
    
    ; Write uninstaller
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    
    ; Write installation directory to registry (for detection/updates)
    WriteRegStr HKLM "Software\J-Cloud" "InstallDir" "$INSTDIR"
    WriteRegStr HKLM "Software\J-Cloud" "Version" "1.0.1"
    
    ; Create Start Menu shortcuts
    CreateDirectory "$SMPROGRAMS\J-Cloud"
    CreateShortCut "$SMPROGRAMS\J-Cloud\J-Cloud Laptop Server.lnk" "$INSTDIR\JCloudServer.exe" "" "$INSTDIR\JCloudServer.exe" 0
    CreateShortCut "$SMPROGRAMS\J-Cloud\Uninstall.lnk" "$INSTDIR\Uninstall.exe" "" "$INSTDIR\Uninstall.exe" 0
    
    ; Create Desktop shortcut (optional - ask user)
    ; CreateShortCut "$DESKTOP\J-Cloud Laptop Server.lnk" "$INSTDIR\JCloudServer.exe" "" "$INSTDIR\JCloudServer.exe" 0
SectionEnd

;---------------------------------------------------------------
; Uninstaller Section
;---------------------------------------------------------------
Section "Uninstall"
    ; Remove Start Menu shortcuts
    Delete "$SMPROGRAMS\J-Cloud\J-Cloud Laptop Server.lnk"
    Delete "$SMPROGRAMS\J-Cloud\Uninstall.lnk"
    RMDir "$SMPROGRAMS\J-Cloud"
    
    ; Remove Desktop shortcut (if created)
    Delete "$DESKTOP\J-Cloud Laptop Server.lnk"
    
    ; Remove installed files
    RMDir /r "$INSTDIR"
    
    ; Remove registry keys
    DeleteRegKey HKLM "Software\J-Cloud"
    
    ; Remove uninstaller entry from Windows
    DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\J-Cloud"
SectionEnd

;---------------------------------------------------------------
; Functions
;---------------------------------------------------------------
Function .onInit
    ; Check if already installed and offer upgrade
    ReadRegStr $0 HKLM "Software\J-Cloud" "InstallDir"
    StrCmp $0 "" 0 AlreadyInstalled
    Goto Done
    
    AlreadyInstalled:
    MessageBox MB_YESNO "J-Cloud Laptop Server is already installed.$\nDo you want to reinstall/upgrade?" IDYES Done
    Abort
    
    Done:
FunctionEnd

Function un.onInit
    ; Ensure we're running as admin for proper cleanup
    UserInfo::GetAccountType
    Pop $0
    StrCmp $0 "Admin" 0 NotAdmin
    Goto Done
    
    NotAdmin:
    MessageBox MB_ICONSTOP "Uninstallation requires administrator privileges.$\nPlease run as administrator."
    Abort
    
    Done:
FunctionEnd

Function un.onUninstSuccess
    ; Hide the success message box
    HideWindow
FunctionEnd