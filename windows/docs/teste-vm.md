# Item 9: install on a clean Windows 10 and Windows 11 PC

CI already installs the program silently on a Windows Server runner and checks
the service (`packaging/fumaca.py`). What only a person can check is the path a
laundromat owner takes: a desktop Windows, a real A1, a real VendPago login, a
real nota's chave, his phone's authenticator. Do it once on Windows 10 and once
on Windows 11, each a fresh VM or PC, in **homologação** (nothing is ever
emitted there, CONTRACT §4.2c).

Have at hand: the A1 `.pfx` and its password, the VendPago login, the chave of a
nota issued at the Emissor Nacional, a phone with an authenticator app.

## Steps and what to look for

1. Copy `AutoNF-<versão>-instalador.exe` from the CI artifact (or run
   `install.ps1` once a release host exists) and run it.
   - Unsigned: Windows shows "editor desconhecido". Expected in Phase 1.
2. The wizard opens in a console window. Go through every step.
   - The certificate picker opens; the CNPJ and validity shown are right.
   - The Receita data shown matches the company.
   - The chave import shows the codes from his own nota; a 0,00 alíquota is red.
   - The unit list shows his shops by name, and nothing is pre-selected.
   - The sales count matches what VendPago shows for those three days.
   - The TOTP QR scans and the code is accepted.
3. After "Instalar e começar a homologação?":
   - `services.msc`: "AutoNF (notas fiscais)" running, automatic,
     log on as `NT SERVICE\AutoNF`.
   - The tray icon appears; hover reads "[homologação, nenhuma nota real] …".
   - Within ~2 minutes it turns green (or yellow with a readable reason).
4. Tray → "Abrir painel": the login page; log in with password + code.
   - `/comecar`: certificado, login, termo, feed, fiscal, portal green;
     alíquota red until confirmed on its page; cutover says homologação.
   - Confirm the alíquota on its page; the item goes green.
   - `/emissao`: the example notas show his CNPJ, código, NBS and alíquota.
5. Make a real sale at the laundromat (or wait for one). Within a few minutes the
   audit shows it, with no nota issued (homologação).
6. Reboot the PC. Without logging in, the service is running again
   (`sc query AutoNF` from another admin session, or check the log
   `C:\ProgramData\AutoNF\dados\logs\daemon.log` afterwards).
7. As a **non-admin** Windows user: the tray works; opening
   `C:\ProgramData\AutoNF\dados` is refused.
8. Start menu → "Diagnóstico para suporte": the report has no CNPJ, names,
   logins or amounts.
9. Uninstall from Settings → Apps. The service is gone; `C:\ProgramData\AutoNF` is
   still there (it is the fiscal record once in produção).

Record for each OS: Windows version, date, pass/fail per step, anything said on
screen that was confusing.
