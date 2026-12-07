$ErrorActionPreference = 'Stop'
$appId = 'JCloud.Server.Tray'
try {
    Add-Type -AssemblyName 'System.Runtime.WindowsRuntime'
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    $signature = @'
using System;
using System.Runtime.InteropServices;
public class JCloudToastAumid {
    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    public static extern int SetCurrentProcessExplicitAppUserModelID(string value);
}
'@
    if (-not ('JCloudToastAumid' -as [type])) {
        Add-Type -TypeDefinition $signature | Out-Null
    }
    if ('JCloudToastAumid' -as [type]) {
        [void][JCloudToastAumid]::SetCurrentProcessExplicitAppUserModelID($appId)
    }
    $title = 'J-Cloud'
    $body = 'J-Cloud has started running, right click the icon for more settings'
    $xml = '<toast><visual><binding template="ToastText02"><text id="1">J-Cloud</text><text id="2">J-Cloud has started running, right click the icon for more settings</text></binding></visual></toast>'
    $document = New-Object -TypeName 'Windows.Data.Xml.Dom.XmlDocument'
    [void]$document.LoadXml($xml)
    $toast = New-Object -TypeName 'Windows.UI.Notifications.ToastNotification' -ArgumentList $document
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
    $notifier.Show($toast)
} catch {
    Write-Error $_
    exit 1
}
