; Rift Live installer (Inno Setup 7).
; Build:  "%LOCALAPPDATA%\Programs\Inno\ISCC.exe" installer\RiftLive.iss
; Test build without UAC:  ISCC.exe /DPriv=lowest /DNoFirewall installer\RiftLive.iss

#define AppName "Rift Live"
#define AppVersion "0.8.2"
#define AppExe "RiftLive.exe"

#ifndef Priv
  #define Priv "admin"
#endif

[Setup]
AppId={{C4A1F3D2-8E27-4B6A-9C51-7D0E2B6F9A34}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Adham
AppComments=League of Legends companion: live stats, timers and minimap on your phone and TV.
VersionInfoVersion=0.8.2.0
VersionInfoProductName={#AppName}
VersionInfoCompany=Adham
VersionInfoDescription=Rift Live Setup
DefaultDirName={localappdata}\Programs\Rift Live
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired={#Priv}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\icon\riftlive.ico
UninstallDisplayIcon={app}\RiftLive.exe
UninstallDisplayName={#AppName}
OutputDir=..
OutputBaseFilename=RiftLive-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
WizardImageFile=wizard.bmp
WizardSmallImageFile=wizard_small.bmp
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a Desktop shortcut for Rift Live"; GroupDescription: "Shortcuts:"
Name: "startup"; Description: "Start Rift Live automatically when Windows starts"; GroupDescription: "Startup:"
Name: "phoneapk"; Description: "Put the phone app (Rift Live for Android) on the Desktop"; GroupDescription: "Phone app:"
Name: "phoneusb"; Description: "Install the Rift Live app on a USB-connected phone now (USB debugging allowed on the phone)"; GroupDescription: "Phone app:"

[Files]
Source: "..\RiftLive.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\android\riftlive.apk"; DestDir: "{app}"; DestName: "RiftLive.apk"; Flags: ignoreversion
Source: "phone.txt"; DestDir: "{app}"; DestName: "How to connect your phone.txt"; Flags: ignoreversion
Source: "install-phone.bat"; DestDir: "{app}"; DestName: "Install to phone.bat"; Flags: ignoreversion
Source: "adb\adb.exe"; DestDir: "{app}\adb"; Flags: ignoreversion
Source: "adb\AdbWinApi.dll"; DestDir: "{app}\adb"; Flags: ignoreversion
Source: "adb\AdbWinUsbApi.dll"; DestDir: "{app}\adb"; Flags: ignoreversion
Source: "adb\NOTICE.txt"; DestDir: "{app}\adb"; Flags: ignoreversion
Source: "..\cache\champions.json"; DestDir: "{app}\cache"; Flags: ignoreversion skipifsourcedoesntexist
Source: "..\cache\icons\*"; DestDir: "{app}\cache\icons"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "..\cache\items\*"; DestDir: "{app}\cache\items"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist

[Icons]
Name: "{group}\Rift Live"; Filename: "{app}\RiftLive.exe"; WorkingDir: "{app}"; IconFilename: "{app}\RiftLive.exe"
Name: "{group}\Uninstall Rift Live"; Filename: "{uninstallexe}"
Name: "{group}\Install app to USB phone"; Filename: "{app}\Install to phone.bat"; WorkingDir: "{app}"; IconFilename: "{app}\RiftLive.exe"
Name: "{autodesktop}\Rift Live"; Filename: "{app}\RiftLive.exe"; WorkingDir: "{app}"; IconFilename: "{app}\RiftLive.exe"; Tasks: desktopicon
Name: "{userstartup}\Rift Live"; Filename: "{app}\RiftLive.exe"; WorkingDir: "{app}"; Tasks: startup
Name: "{autodesktop}\Rift Live phone app"; Filename: "{sys}\explorer.exe"; Parameters: "/select,""{app}\RiftLive.apk"""; IconFilename: "{app}\RiftLive.exe"; Tasks: phoneapk

[Run]
#ifndef NoFirewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Rift Live bridge"""; Flags: runhidden waituntilterminated; StatusMsg: "Opening firewall port 8080..."
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Rift Live bridge"" dir=in action=allow protocol=TCP localport=8080 profile=private,public"; Flags: runhidden waituntilterminated; StatusMsg: "Opening firewall port 8080..."
#endif
Filename: "{app}\RiftLive.exe"; Description: "Launch Rift Live now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM RiftLive.exe"; Flags: runhidden waituntilterminated; RunOnceId: "StopBridge"
#ifndef NoFirewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Rift Live bridge"""; Flags: runhidden waituntilterminated; RunOnceId: "DelFirewall"
#endif

[UninstallDelete]
Type: filesandordirs; Name: "{app}\cache"

[Code]
var
  PhoneMsg: String;

function InstallToPhone(const AppDir: String): String;
var
  Bat: String;
  RC: Integer;
begin
  Bat := AppDir + '\Install to phone.bat';
  if not FileExists(Bat) then
  begin
    Result := 'Phone app: the USB installer file is missing.';
    exit;
  end;
  if Assigned(WizardForm.StatusLabel) then
  begin
    WizardForm.StatusLabel.Caption := 'Checking for a phone on USB...';
    WizardForm.Refresh;
  end;
  Exec(ExpandConstant('{cmd}'), '/C call "' + Bat + '" /quiet', AppDir, SW_HIDE, ewWaitUntilTerminated, RC);
  case RC of
    0: Result := 'Phone app: Rift Live was installed on your USB phone and opened.';
    1: Result := 'Phone app: no phone found over USB. Copy RiftLive.apk to your phone (Desktop shortcut "Rift Live phone app").';
    2: Result := 'Phone app: the phone is connected but not allowed yet. Unlock it, tap "Allow" on the USB debugging prompt, then run "Install app to USB phone" from the Start Menu.';
    3: Result := 'Phone app: the phone is offline. Reconnect the USB cable and run "Install app to USB phone" from the Start Menu.';
    4: Result := 'Phone app: installing on the phone failed. Run "Install app to USB phone" from the Start Menu to see the phone''s error.';
  else
    Result := 'Phone app: could not run the USB installer (code ' + IntToStr(RC) + ').';
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  { stop a running bridge so the exe can be replaced }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM RiftLive.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Lnk: string;
  Wsh, Sc: Variant;
begin
  if CurStep = ssPostInstall then
  begin
    { the bridge opens a console window; keep the login start quiet }
    Lnk := ExpandConstant('{userstartup}\Rift Live.lnk');
    if FileExists(Lnk) then
      try
        Wsh := CreateOleObject('WScript.Shell');
        Sc := Wsh.CreateShortcut(Lnk);
        Sc.WindowStyle := 7;
        Sc.Save;
      except
      end;

    if WizardIsTaskSelected('phoneusb') then
    begin
      PhoneMsg := InstallToPhone(ExpandConstant('{app}'));
      Log('Phone install: ' + PhoneMsg);
    end;
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and (PhoneMsg <> '') and Assigned(WizardForm.FinishedLabel) then
    WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption + #13#10#13#10 + PhoneMsg;
end;
