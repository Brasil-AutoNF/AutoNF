; Inno Setup script for AutoNF (spec §4).
;
; What it does: copies the PyInstaller folder to Program Files, adds the menu
; and the tray at logon, and runs the setup wizard. It does NOT create the
; service: the wizard does that only after he confirms (spec §5.5), so an
; abandoned wizard leaves a program installed and nothing running.
;
; What it never does: touch %ProgramData%\AutoNF. Not on upgrade,
; not on uninstall. In produção that folder is the fiscal record and the DPS
; sequence; deleting it with the program, then reinstalling, is the
; restore-double-declare failure (CONTRACT §4.2b).
;
; UNSIGNED in Phase 1 (operator, 2026-11-29). SignTool lines go here once the
; code-signing certificate exists (spec §13).
;
; Build: iscc /DVersao=0.1.0 packaging\autonf.iss  (from the repository root)

#ifndef Versao
  #define Versao "0.0.0"
#endif

[Setup]
AppId={{851AE401-FC25-4DB6-AFE8-55D618D3CA98}
AppName=AutoNF
AppVersion={#Versao}
AppPublisher=AutoNF
DefaultDirName={autopf}\AutoNF
DefaultGroupName=AutoNF
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=AutoNF-{#Versao}-instalador
SetupIconFile=autonf.ico
UninstallDisplayIcon={app}\autonf.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "ptbr"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Files]
Source: "..\dist\autonf\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
; AGPL-3.0: the licence travels with every copy of the program.
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{group}\AutoNF"; Filename: "{app}\autonf-janela.exe"; Parameters: "janela"
Name: "{group}\Assistente de instalação"; Filename: "{app}\autonf-configurar.exe"; Parameters: "configurar"
Name: "{group}\Diagnóstico para suporte"; Filename: "{sys}\cmd.exe"; Parameters: "/k ""{app}\autonf.exe"" diagnostico"
Name: "{commonstartup}\AutoNF"; Filename: "{app}\autonf-janela.exe"; Parameters: "bandeja"

[Run]
; The wizard, in its own window, elevated like the installer. Skipped in a
; silent install (CI), which configures the installation itself, and on an
; upgrade, which has nothing to configure. `runascurrentuser` is required: a
; postinstall entry otherwise runs as the original, unelevated user, and
; Windows refuses a requireAdministrator exe from there with error 740 (0.1.6
; test on the owner's PC).
Filename: "{app}\autonf-configurar.exe"; Parameters: "configurar"; Description: "Configurar o AutoNF agora"; Flags: postinstall runascurrentuser waituntilterminated; Check: (not WizardSilent) and (not ServicoExiste)
; An upgrade re-registers a service the wizard created earlier: it points
; the service at autonf-servico.exe (0.1.3), re-applies the folder ACLs
; (0.1.3 added `pedidos`), and starts it.
Filename: "{app}\autonf.exe"; Parameters: "instalar-servico"; Flags: runhidden waituntilterminated; Check: ServicoExiste
Filename: "{app}\autonf-janela.exe"; Parameters: "bandeja"; Flags: postinstall nowait runasoriginaluser skipifsilent

[UninstallRun]
Filename: "{app}\autonf.exe"; Parameters: "remover-servico"; Flags: runhidden waituntilterminated; RunOnceId: "RemoverServico"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM autonf-janela.exe"; Flags: runhidden; RunOnceId: "FecharBandeja"

[Code]
function ServicoExiste(): Boolean;
var
  Codigo: Integer;
begin
  Result := Exec(ExpandConstant('{sys}\sc.exe'), 'query AutoNF', '',
                 SW_HIDE, ewWaitUntilTerminated, Codigo) and (Codigo = 0);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Codigo: Integer;
begin
  { Stop the service and the tray before their files are replaced. The
    supervisor terminates its children; a nota in flight is settled by
    resolve_pending on the next start (CONTRACT §4.2). }
  if ServicoExiste() then
  begin
    Exec(ExpandConstant('{sys}\sc.exe'), 'stop AutoNF', '', SW_HIDE,
         ewWaitUntilTerminated, Codigo);
    Sleep(5000);
  end;
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM autonf-janela.exe', '',
       SW_HIDE, ewWaitUntilTerminated, Codigo);
  Result := '';
end;


procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Pasta, Par: String;
begin
  { 0.1.6 test: the data folder used to stay behind with no word, holding the
    A1 copy, the VendPago credentials, the panel password and the database.
    Now a normal uninstall asks, with "keep" (Não) as the default button; a
    silent one never deletes (SuppressibleMsgBox answers IDNO there too, and
    the CI smoke test checks the folder survives /VERYSILENT). Keeping is the
    default because in produção the database is the nota sequence: losing it
    and installing again declares notas twice. It runs after [UninstallRun],
    so the service is already gone and holds no file open. }
  if CurUninstallStep <> usPostUninstall then
    Exit;
  Pasta := ExpandConstant('{commonappdata}\AutoNF');
  if UninstallSilent() or (not DirExists(Pasta)) then
    Exit;
  { No line may start with "#": ISPP reads it as a directive. }
  Par := #13#10 + #13#10;
  if SuppressibleMsgBox(
       'Apagar também os dados do AutoNF?' + Par +
       'A pasta ' + Pasta + ' guarda a cópia do certificado digital A1, ' +
       'o login da VendPago, a senha do painel e o banco de notas.' + Par +
       'Se o AutoNF estava em produção, não apague: o banco é a sequência ' +
       'das notas, e sem ele uma nova instalação pode declarar notas duas ' +
       'vezes.' + Par +
       'Sim: apaga a pasta. Não: mantém a pasta (recomendado se for ' +
       'instalar de novo).',
       mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) <> IDYES then
    Exit;
  if not DelTree(Pasta, True, True, True) then
    MsgBox('Não foi possível apagar tudo em ' + Pasta + '. Apague a pasta ' +
           'manualmente, como administrador.', mbError, MB_OK);
end;
