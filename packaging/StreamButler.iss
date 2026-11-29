; Установщик Stream Butler (Inno Setup 6).
; Сборка: packaging\build.bat (сначала .exe через PyInstaller, потом этот файл).
; Ставится без прав администратора в выбранную папку. Данные программы
; (настройки, токен Twitch, модели речи) лежат в её подпапке data, путь к ней
; запоминается в %APPDATA%\StreamButler\location.txt. Позже папку данных
; можно перенести из панели. При удалении программы данные остаются.

#define AppName "Stream Butler"
#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{3E8F2C71-9B4D-4A6E-8D15-C2F07A9B6E43}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=JoyfullRonnin
AppPublisherURL=https://github.com/JoyfullRonnin/Stream-butler
AppSupportURL=https://github.com/JoyfullRonnin/Stream-butler/issues
DefaultDirName={localappdata}\Programs\StreamButler
DisableDirPage=no
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=StreamButler-Setup-{#AppVersion}
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\StreamButler.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
ru.DirNote=Сюда же, в подпапку data, попадут настройки, токен Twitch и модели распознавания речи (до 100 МБ на язык). Папку данных потом можно перенести в панели программы (вкладка OBS).
en.DirNote=Settings, the Twitch token and speech models (up to 100 MB per language) go to the data subfolder here. You can move the data folder later in the app panel (OBS tab).

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\StreamButler\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\StreamButler.exe"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\StreamButler.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\StreamButler.exe"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
; обновление из программы: тихая установка с /RELAUNCH запускает её снова
Filename: "{app}\StreamButler.exe"; Flags: nowait; Check: ShouldRelaunch

[Code]
function ShouldRelaunch: Boolean;
begin
  Result := WizardSilent and (Pos('/RELAUNCH', UpperCase(GetCmdTail)) > 0);
end;

function PointerFile: String;
begin
  Result := ExpandConstant('{userappdata}\StreamButler\location.txt');
end;

procedure InitializeWizard;
var
  Note: TNewStaticText;
begin
  Note := TNewStaticText.Create(WizardForm);
  Note.Parent := WizardForm.SelectDirPage;
  Note.Left := WizardForm.DirEdit.Left;
  Note.Top := WizardForm.DirEdit.Top + WizardForm.DirEdit.Height + ScaleY(16);
  Note.Width := WizardForm.SelectDirPage.ClientWidth - Note.Left;
  Note.AutoSize := False;
  Note.WordWrap := True;
  Note.Height := ScaleY(60);
  Note.Caption := CustomMessage('DirNote');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Lines: TArrayOfString;
begin
  // папку данных запоминаем только при первой установке: если её уже
  // переносили из панели или ставили раньше, не трогаем
  if (CurStep = ssPostInstall) and not FileExists(PointerFile) then
  begin
    ForceDirectories(ExtractFileDir(PointerFile));
    ForceDirectories(ExpandConstant('{app}\data'));
    SetArrayLength(Lines, 1);
    Lines[0] := ExpandConstant('{app}\data');
    SaveStringsToUTF8File(PointerFile, Lines, False);
  end;
end;
