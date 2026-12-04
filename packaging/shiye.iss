; Compile only through build-installer.cmd, which supplies absolute source paths.
#ifndef AppSource
  #error "AppSource is required. Run build-installer.cmd from the project root."
#endif
#ifndef ReleaseDir
  #error "ReleaseDir is required."
#endif
#ifndef AppIcon
  #error "AppIcon is required."
#endif
#ifndef BuildArchitecture
  #define BuildArchitecture "x64"
#endif

#define AppName "拾页 · AI Notes"
#define AppVersion "1.12.0"
#define AppExe "ShiyeNotes.exe"

[Setup]
AppId={{63D04E44-881E-490B-8679-621B41824A79}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=拾页
DefaultDirName=D:\software\ShiyeNotes
DefaultGroupName={#AppName}
UsePreviousAppDir=yes
UsePreviousGroup=yes
UsePreviousTasks=yes
AppComments=覆盖升级保留原安装位置与用户笔记；卸载不删除数据。
DisableDirPage=no
DisableProgramGroupPage=yes
AllowNoIcons=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
MinVersion=10.0.17763
OutputDir={#ReleaseDir}
OutputBaseFilename=ShiyeNotes-{#AppVersion}-windows-{#BuildArchitecture}-setup
SetupIconFile={#AppIcon}
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
WizardResizable=yes
CloseApplications=yes
RestartApplications=no
SetupLogging=no
VersionInfoVersion=1.12.0.0
VersionInfoProductName={#AppName}
VersionInfoDescription={#AppName} 安装程序

[Languages]
Name: "chinesesimp"; MessagesFile: "ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 / Create a desktop shortcut"; GroupDescription: "快捷方式 / Shortcuts:"; Flags: checkedonce

[Files]
Source: "{#AppSource}\*"; DestDir: "{app}"; Excludes: "portable.flag,data\*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "启动拾页 / Launch Shiye Notes"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  { Never silently convert a portable installation and strand its local notes. }
  if FileExists(ExpandConstant('{app}\portable.flag')) then
    Result := '此目录包含拾页便携版。请选择其他安装目录，以保留便携版数据。' + #13#10 +
              'This folder contains a portable copy. Please choose another installation folder.';
end;

{ User data is in LOCALAPPDATA/ShiyeNotes, owned by the application, not Setup.
  Deliberately no UninstallDelete entries: uninstall never deletes users' notes. }
