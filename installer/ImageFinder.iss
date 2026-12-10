; Installer Image Finder — cài cho user hiện tại, KHÔNG cần quyền Administrator.
;   * Cài vào %LOCALAPPDATA%\Programs\ImageFinder
;   * Dữ liệu (index, cấu hình, model tải thêm) ở %LOCALAPPDATA%\ImageFinder
;   * Khởi động cùng Windows qua HKCU\...\Run (registry của user)
;   * Tuỳ chọn kế thừa bản portable cũ: ghi đường dẫn vào %LOCALAPPDATA%\ImageFinder\
;     legacy_import.txt (UTF-8 — INI do Inno ghi là ANSI, hỏng đường dẫn có dấu);
;     launcher nhập index (dùng tại chỗ) + cài đặt ở lần mở đầu tiên.
;     Cài im lặng: /LEGACYDIR="D:\ImageFinder"
; Build: ISCC /DAppVersion=2.1.0 installer\ImageFinder.iss   (sau khi đã chạy PyInstaller)

#ifndef AppVersion
  #define AppVersion "2.1.0"
#endif
#define AppName "Yet Another Image Finder"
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
AppPublisher=Yet Another Image Finder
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
vietnamese.TaskAutostart=Tự chạy Yet Another Image Finder khi đăng nhập Windows (ẩn dưới khay hệ thống)
vietnamese.TaskAutoWeb=Tự bật Web tìm kiếm để tìm ảnh được ngay
vietnamese.TaskAutoIndex=Tự cập nhật index cho ảnh mới (chạy nền)
vietnamese.LaunchApp=Mở Yet Another Image Finder ngay
vietnamese.AskDeleteData=Xoá luôn dữ liệu của Yet Another Image Finder (index ảnh, cài đặt, model đã tải)?%n%n%1%n%nChọn "No" để giữ lại (cài lại sẽ dùng tiếp được).
vietnamese.StartupNote=Có thể bật/tắt lại bất kỳ lúc nào trong app: tab "Khởi động cùng Windows".
vietnamese.LegacyTitle=Dữ liệu từ bản portable cũ
vietnamese.LegacyDesc=Đã dùng bản portable (run_portable.bat) trước đây?
vietnamese.LegacySub=Có thể dùng tiếp index ảnh và cài đặt của bản cũ, không phải index lại từ đầu.
vietnamese.LegacyNo=Không — cài mới
vietnamese.LegacyYes=Có — chọn thư mục bản cũ để kế thừa
vietnamese.LegacyDirTitle=Thư mục bản portable cũ
vietnamese.LegacyDirDesc=Chọn thư mục chứa run_portable.bat / imagefinder_config.ini của bản cũ.
vietnamese.LegacyDirSub=Lần mở đầu tiên, Yet Another Image Finder sẽ dùng tại chỗ index cũ và nhập danh sách thư mục ảnh, cài đặt. Có thể sao chép sang thư mục dữ liệu sau, trong app: Bảo trì index › Nhập từ bản cũ.
vietnamese.LegacyDirLabel=Thư mục bản cũ:
vietnamese.LegacyDirMissing=Thư mục không tồn tại:%n%1
vietnamese.LegacyNotFound=Không thấy imagefinder_config.ini hay thư mục index trong:%n%1%n%nVẫn dùng thư mục này?
english.GroupShortcuts=Shortcuts:
english.TaskDesktop=Create a desktop icon
english.GroupStartup=Start with Windows (this account only, no admin rights needed):
english.TaskAutostart=Start Yet Another Image Finder when I sign in (hidden in the system tray)
english.TaskAutoWeb=Start the search web page automatically
english.TaskAutoIndex=Update the index for new images in the background
english.LaunchApp=Launch Yet Another Image Finder
english.AskDeleteData=Also delete Yet Another Image Finder data (image index, settings, downloaded models)?%n%n%1%n%nChoose "No" to keep it for a later reinstall.
english.StartupNote=You can change this any time in the app: "Start with Windows" tab.
english.LegacyTitle=Data from the old portable version
english.LegacyDesc=Have you used the portable version (run_portable.bat) before?
english.LegacySub=Its image index and settings can be reused, no need to index everything again.
english.LegacyNo=No — fresh install
english.LegacyYes=Yes — choose the old folder to reuse
english.LegacyDirTitle=Old portable folder
english.LegacyDirDesc=Choose the folder containing run_portable.bat / imagefinder_config.ini.
english.LegacyDirSub=On first launch Yet Another Image Finder reuses the old index in place and imports the image folders and settings. You can copy it later in the app: Index maintenance › Import from old version.
english.LegacyDirLabel=Old folder:
english.LegacyDirMissing=Folder does not exist:%n%1
english.LegacyNotFound=No imagefinder_config.ini or index folder found in:%n%1%n%nUse this folder anyway?

[Tasks]
Name: "desktopicon"; Description: "{cm:TaskDesktop}"; GroupDescription: "{cm:GroupShortcuts}"
Name: "autostart"; Description: "{cm:TaskAutostart}"; GroupDescription: "{cm:GroupStartup}"
Name: "autostart\web"; Description: "{cm:TaskAutoWeb}"
Name: "autostart\index"; Description: "{cm:TaskAutoIndex}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{localappdata}\ImageFinder"

[InstallDelete]
; Dọn shortcut tên cũ "Image Finder" (v2.0.x) khi nâng cấp lên "Yet Another Image Finder"
Type: files; Name: "{autoprograms}\Image Finder.lnk"
Type: files; Name: "{autodesktop}\Image Finder.lnk"

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; Khởi động cùng Windows — cùng tên giá trị với nút bật/tắt trong app.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "{#AppRunName}"; ValueData: """{app}\{#AppExe}"" --autostart"; \
  Flags: uninsdeletevalue; Tasks: autostart; Check: ShouldWriteStartupIni
; Xoá cờ "Disabled" (nếu user từng tắt trong Task Manager) để lựa chọn mới có hiệu lực.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"; \
  ValueType: none; ValueName: "{#AppRunName}"; Flags: deletevalue uninsdeletevalue; Tasks: autostart; Check: ShouldWriteStartupIni

[INI]
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "start_minimized"; String: "true"; Check: ShouldWriteStartupIni
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "start_search_server"; String: "{code:TaskFlag|autostart\web}"; Check: ShouldWriteStartupIni
Filename: "{localappdata}\ImageFinder\imagefinder_config.ini"; Section: "STARTUP"; Key: "auto_index_on_start"; String: "{code:TaskFlag|autostart\index}"; Check: ShouldWriteStartupIni

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchApp}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#AppExe}"; Flags: nowait skipifnotsilent; Check: WantsRelaunch

[UninstallRun]
; Chỉ dừng tiến trình của chính user (không cần quyền Admin).
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM {#AppExe}"; Flags: runhidden; RunOnceId: "KillApp"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM ImageFinderWorker.exe"; Flags: runhidden; RunOnceId: "KillWorker"

[Code]
var
  LegacyAskPage: TInputOptionWizardPage;
  LegacyDirPage: TInputDirWizardPage;

function TaskFlag(Param: String): String;
begin
  if WizardIsTaskSelected(Param) then
    Result := 'true'
  else
    Result := 'false';
end;

function WantsRelaunch(): Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCH|0}') = '1';
end;

function ShouldWriteStartupIni(): Boolean;
begin
  Result := not WantsRelaunch();
end;

function HasExistingInstalledData(): Boolean;
var
  DataDir: String;
begin
  DataDir := ExpandConstant('{localappdata}\ImageFinder');
  Result := RegKeyExists(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{8C1E7B0E-5B7A-4B8E-9F2C-7E1B3D2A9F10}_is1')
    or FileExists(DataDir + '\imagefinder_config.ini')
    or DirExists(DataDir + '\index\global')
    or DirExists(DataDir + '\index\objects');
end;

function LegacyLooksValid(Dir: String): Boolean;
begin
  Dir := AddBackslash(Dir);
  Result := FileExists(Dir + 'imagefinder_config.ini') or DirExists(Dir + 'index\global')
    or DirExists(Dir + 'index\objects') or DirExists(Dir + 'global');
end;

{ Thư mục bản cũ: tham số /LEGACYDIR= (cài im lặng) hoặc lựa chọn trên trang. }
function LegacyDir(): String;
begin
  Result := Trim(ExpandConstant('{param:LEGACYDIR|}'));
  if (Result = '') and (LegacyAskPage <> nil) and LegacyAskPage.Values[1] then
    Result := Trim(LegacyDirPage.Values[0]);
  if (Length(Result) > 3) and (Result[Length(Result)] = '\') then
    Result := Copy(Result, 1, Length(Result) - 1);
end;

procedure InitializeWizard();
begin
  LegacyAskPage := CreateInputOptionPage(wpSelectTasks, CustomMessage('LegacyTitle'),
    CustomMessage('LegacyDesc'), CustomMessage('LegacySub'), True, False);
  LegacyAskPage.Add(CustomMessage('LegacyNo'));
  LegacyAskPage.Add(CustomMessage('LegacyYes'));
  LegacyAskPage.Values[0] := True;
  LegacyDirPage := CreateInputDirPage(LegacyAskPage.ID, CustomMessage('LegacyDirTitle'),
    CustomMessage('LegacyDirDesc'), CustomMessage('LegacyDirSub'), False, '');
  LegacyDirPage.Add(CustomMessage('LegacyDirLabel'));
  if DirExists('D:\ImageFinder') then
    LegacyDirPage.Values[0] := 'D:\ImageFinder'
  else
    LegacyDirPage.Values[0] := ExpandConstant('{userdocs}');
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (PageID = LegacyAskPage.ID) and ((ExpandConstant('{param:LEGACYDIR|}') <> '') or HasExistingInstalledData()) then
    Result := True;
  if (PageID = LegacyDirPage.ID) and ((ExpandConstant('{param:LEGACYDIR|}') <> '') or HasExistingInstalledData() or not LegacyAskPage.Values[1]) then
    Result := True;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = LegacyDirPage.ID then
  begin
    if not DirExists(LegacyDirPage.Values[0]) then
    begin
      MsgBox(FmtMessage(CustomMessage('LegacyDirMissing'), [LegacyDirPage.Values[0]]), mbError, MB_OK);
      Result := False;
    end
    else if not LegacyLooksValid(LegacyDirPage.Values[0]) then
      Result := MsgBox(FmtMessage(CustomMessage('LegacyNotFound'), [LegacyDirPage.Values[0]]),
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
  end;
end;

procedure WriteLegacyMarker();
var
  Dir: String;
  Lines: TArrayOfString;
begin
  Dir := LegacyDir();
  if (Dir = '') or not DirExists(Dir) then
    Exit;
  SetArrayLength(Lines, 1);
  Lines[0] := Dir;
  if SaveStringsToUTF8File(ExpandConstant('{localappdata}\ImageFinder\legacy_import.txt'), Lines, False) then
    Log('Legacy portable folder: ' + Dir)
  else
    Log('Cannot write legacy_import.txt');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    { Bỏ chọn "Khởi động cùng Windows" khi cài lại/nâng cấp thủ công -> gỡ mục cũ. }
    if (not WantsRelaunch()) and (not WizardIsTaskSelected('autostart')) then
      RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#AppRunName}');
    WriteLegacyMarker();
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
