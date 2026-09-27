; Installer Image Finder — cài cho user hiện tại, KHÔNG cần quyền Administrator.
;   * Cài vào %LOCALAPPDATA%\Programs\ImageFinder
;   * Dữ liệu (index, cấu hình, model tải thêm) ở %LOCALAPPDATA%\ImageFinder
;   * Khởi động cùng Windows qua HKCU\...\Run (registry của user)
; Build: ISCC /DAppVersion=2.0.0 installer\ImageFinder.iss   (sau khi đã chạy PyInstaller)

#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#define AppName "Image Finder"
#define AppExe "ImageFinder.exe"
#define AppRunName "ImageFinder"
#ifndef SourceDir
  #define SourceDir "..\dist\ImageFinder"
#endif

[Setup]
AppId={{8C1E7B0E-5B7A-4B8E-9F2C-7E1B3D2A9F10}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Image Finder
DefaultDirName={autopf}\ImageFinder
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
; --- quan trọng: chạy hoàn toàn với quyền user thường ---
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=
UsedUserAreasWarning=no
; ---
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
OutputDir=..\dist
OutputBaseFilename=ImageFinder-Setup-{#AppVersion}
Compression=lzma2/normal
SolidCompression=yes
LZMAUseSeparateProcess=yes
CloseApplications=yes
RestartApplications=no
ShowLanguageDialog=auto

[Languages]
Name: "vietnamese"; MessagesFile: "Languages\Vietnamese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
vietnamese.GroupShortcuts=Lối tắt:
vietnamese.TaskDesktop=Tạo biểu tượng trên Desktop
vietnamese.GroupStartup=Khởi động cùng Windows (chỉ cho tài khoản này, không cần Admin):
vietnamese.TaskAutostart=Tự chạy Image Finder khi đăng nhập Windows (ẩn dưới khay hệ thống)
vietnamese.TaskAutoWeb=Tự bật Web tìm kiếm để tìm ảnh được ngay
vietnamese.TaskAutoIndex=Tự cập nhật index cho ảnh mới (chạy nền)
vietnamese.LaunchApp=Mở Image Finder ngay
vietnamese.AskDeleteData=Xoá luôn dữ liệu của Image Finder (index ảnh, cài đặt, model đã tải)?%n%n%1%n%nChọn "No" để giữ lại (cài lại sẽ dùng tiếp được).
vietnamese.StartupNote=Có thể bật/tắt lại bất kỳ lúc nào trong app: tab "Khởi động cùng Windows".
english.GroupShortcuts=Shortcuts:
english.TaskDesktop=Create a desktop icon
english.GroupStartup=Start with Windows (this account only, no admin rights needed):
english.TaskAutostart=Start Image Finder when I sign in (hidden in the system tray)
english.TaskAutoWeb=Start the search web page automatically
english.TaskAutoIndex=Update the index for new images in the background
english.LaunchApp=Launch Image Finder
english.AskDeleteData=Also delete Image Finder data (image index, settings, downloaded models)?%n%n%1%n%nChoose "No" to keep it for a later reinstall.
english.StartupNote=You can change this any time in the app: "Start with Windows" tab.

[Tasks]
Name: "desktopicon"; Description: "{cm:TaskDesktop}"; GroupDescription: "{cm:GroupShortcuts}"
Name: "autostart"; Description: "{cm:TaskAutostart}"; GroupDescription: "{cm:GroupStartup}"
Name: "autostart\web"; Description: "{cm:TaskAutoWeb}"
Name: "autostart\index"; Description: "{cm:TaskAutoIndex}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{localappdata}\ImageFinder"

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
; Khởi động cùng Windows — cùng tên giá trị với nút bật/tắt trong app.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "{#AppRunName}"; ValueData: """{app}\{#AppExe}"" --autostart"; \
  Flags: uninsdeletevalue; Tasks: autostart
; Xoá cờ "Disabled" (nếu user từng tắt trong Task Manager) để lựa chọn mới có hiệu lực.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"; \
  ValueType: none; ValueName: "{#AppRunName}"; Flags: deletevalue uninsdeletevalue; Tasks: autostart

[INI]
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "start_minimized"; String: "true"
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "start_search_server"; String: "{code:TaskFlag|autostart\web}"
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "auto_index_on_start"; String: "{code:TaskFlag|autostart\index}"

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchApp}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Chỉ dừng tiến trình của chính user (không cần quyền Admin).
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM {#AppExe}"; Flags: runhidden; RunOnceId: "KillApp"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM ImageFinderWorker.exe"; Flags: runhidden; RunOnceId: "KillWorker"

[Code]
function TaskFlag(Param: String): String;
begin
  if WizardIsTaskSelected(Param) then
    Result := 'true'
  else
    Result := 'false';
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    { Bỏ chọn "Khởi động cùng Windows" khi cài lại/nâng cấp -> gỡ mục cũ. }
    if not WizardIsTaskSelected('autostart') then
      RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppRunName}');
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    { App có thể đã tự bật khởi động (registry hoặc shortcut Startup) -> luôn dọn. }
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppRunName}');
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run', '{#AppRunName}');
    DeleteFile(ExpandConstant('{userstartup}\{#AppRunName}.lnk'));
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\ImageFinder');
    if DirExists(DataDir) and not UninstallSilent then
      if MsgBox(FmtMessage(CustomMessage('AskDeleteData'), [DataDir]), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
