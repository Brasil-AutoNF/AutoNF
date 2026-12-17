"""Operator login for the admin surface — password **and** TOTP, both required.

This is the gate §4.9 said had to land before `audit-serve` may bind anything
but loopback. The page behind it shows every sale, every pendência and the
shop's declared revenue, and the surface planned on top of it uploads a
certificate that can sign real invoices, so one factor is not enough.

Three decisions worth keeping:

- **The credentials live in the .env, next to `AMBIENTE` and `EMIT_SINCE`, and
  no web form may ever change them** (§4.9's SSH-only list). A page that can
  re-enrol its own second factor has one factor. `washfiscal admin-senha`
  prints the lines to paste; nothing in this package writes them.
- **Sessions are in-memory, not a database table.** No admin path writes
  `washfiscal.db` (§4.9) and this is not the file to break that on. A restart
  logs the operator out, which for one person and one browser is a feature.
- **Failed logins slow down; they do not lock out.** A geometric delay makes
  online guessing hopeless without handing a stranger a switch that padlocks
  the operator out of their own audit page. Two things make that true rather
  than merely intended. The counter is keyed on the address cloudflared
  reports, not on the socket — behind the tunnel every request arrives from
  127.0.0.1, so keying on the socket made one stranger's failures delay and
  then *block* the operator, including the certificate window, which is the
  exact denial this paragraph claims to refuse. And the per-client ceiling is
  paired with a much higher global one, because the address the tunnel reports
  is a header: forging it splits your own bucket, and the global count is what
  still stops a bot burning the box's CPU on scrypt.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("washfiscal.auth")

# scrypt at the interactive-login end of the scale: ~100 ms on the box, which
# is nothing for one login a day and a wall for anyone with the .env's hash.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
SCRYPT_LEN = 32

TOTP_DIGITS, TOTP_PERIOD = 6, 30
TOTP_SKEW = 1          # accept the neighbouring step: phones drift, ±30 s

COOKIE = "wf_admin"
SESSION_IDLE = 60 * 60          # an hour untouched and the session is gone
SESSION_ABSOLUTE = 12 * 60 * 60  # …and 12 hours regardless of activity

THROTTLE_WINDOW = 15 * 60
THROTTLE_FREE = 2               # typos are free
THROTTLE_MAX_DELAY = 8.0
THROTTLE_CEILING = 40           # per client: far above anything ten typos reach
# Everyone together. The only ceiling a forged client address cannot split, so
# this is the one actually guarding the box's CPU; it sits high enough that
# reaching it means a flood rather than a person (see the module docstring).
THROTTLE_GLOBAL_CEILING = 200
THROTTLE_GLOBAL = "*"           # reserved key: never a client address


# --- password ---------------------------------------------------------------

def hash_password(password: str) -> str:
    """`scrypt$n$r$p$salt$hash`, all base64 — one .env line, self-describing.

    The parameters ride along with the hash so raising them later does not
    invalidate the password already in the operator's .env.
    """
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                        p=SCRYPT_P, dklen=SCRYPT_LEN, maxmem=64 * 1024 * 1024)
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(dk)}"


def verify_password(stored: str, password: str) -> bool:
    """Constant-time check. A malformed hash is a failed login, never a crash:
    a typo in the .env must not take the page down, and must not open it."""
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.strip().split("$")
        if scheme != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(hash_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r),
                            p=int(p), dklen=len(expected),
                            maxmem=64 * 1024 * 1024)
    except Exception:
        log.warning("WASHFISCAL_ADMIN_PASSWORD_HASH is not a hash this "
                    "version can read — no password will be accepted")
        return False
    return hmac.compare_digest(dk, expected)


# --- TOTP (RFC 6238, SHA-1/6/30 — what every authenticator app assumes) -----

def new_totp_secret() -> str:
    """160 bits, base32, no padding — the length RFC 4226 specifies for SHA-1."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_at(secret: str, counter: int) -> str:
    padded = secret.strip().replace(" ", "").upper()
    padded += "=" * (-len(padded) % 8)
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{code % 10 ** TOTP_DIGITS:0{TOTP_DIGITS}d}"


def totp_now(secret: str, at: float | None = None) -> str:
    return _totp_at(secret, int((at if at is not None else time.time()) // TOTP_PERIOD))


def verify_totp(secret: str, code: str, at: float | None = None) -> int | None:
    """Return the time step the code belongs to, or None.

    The *step* is the return value rather than a bool because the caller has to
    refuse a replay: a six-digit code stays valid for up to 90 seconds here,
    and one shoulder-surfed from the operator's phone must not log a second
    person in during that window.
    """
    code = code.strip().replace(" ", "")
    if not code.isdigit() or len(code) != TOTP_DIGITS:
        return None
    now = int((at if at is not None else time.time()) // TOTP_PERIOD)
    for step in range(now - TOTP_SKEW, now + TOTP_SKEW + 1):
        try:
            candidate = _totp_at(secret, step)
        except Exception:
            log.warning("WASHFISCAL_ADMIN_TOTP_SECRET is not valid base32 — "
                        "no second factor can be accepted")
            return None
        if hmac.compare_digest(candidate, code):
            return step
    return None


def otpauth_uri(user: str, secret: str, issuer: str = "WashFiscal") -> str:
    from urllib.parse import quote
    label = quote(f"{issuer}:{user}")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}")


# Named on the login page and by `admin-senha`, because "the code from your
# authenticator app" is not an answer to a tenant who has never installed one.
# Both are free, exist for Android and iPhone, and store a TOTP seed without
# demanding a phone number or an account first. The list is a *suggestion*, not
# a requirement, and the pages must say so: the secret above is plain RFC 6238,
# so a tenant already using 1Password, Bitwarden, Aegis or their bank's app
# keeps using it. Naming none was the state that sent people looking; naming
# one would read as the only one that works.
APLICATIVOS: tuple[tuple[str, str], ...] = (
    ("Google Authenticator",
     "https://support.google.com/accounts/answer/1066447"),
    ("Microsoft Authenticator",
     "https://www.microsoft.com/security/mobile-authenticator-app"),
)


# --- credentials ------------------------------------------------------------

# The "step" `check` returns when this deployment has no second factor. Real
# TOTP steps are `time // 30`, so a negative number can never collide with one,
# and `UsedCodes.claim` recognises it and does not try to spend it.
SEM_SEGUNDO_FATOR = -1

# Where a tenant's own enrolment lands (`admin/inscricao.py`). It sits in the
# data dir beside the other markers, 0600, and it is the ONE file in this
# package that holds a credential the environment did not provide. Reading it
# is here; writing it is `inscricao.gravar` and nowhere else — §4.9's SSH-only
# rule survives as "no page may *change* a login", and enrolment is the single
# narrow exception that requires the login's absence.
ADMIN_MARKER = "config-admin.json"


# Shown wherever a form would otherwise ask a password-only tenant for six
# digits from an authenticator nobody has given them. One string, because the
# same sentence has to be true on every page that asks to be confirmed.
SEM_FATOR_NOTA = ("Este acesso ainda não tem aplicativo autenticador, "
                  "então a senha basta. Cadastrar um depois é um pedido a "
                  "quem instalou o sistema, e ele passa a ser obrigatório "
                  "antes de passar para produção.")


def sem_segundo_fator(data_dir) -> bool:
    """A password with no authenticator behind it.

    The single source of truth for *whether to render the code field*, on every
    panel form that asks to be confirmed. It reads the same source the server
    authenticates against, so a tenant who enrolled password-only through
    `/inscrever` is treated like one provisioned that way over SSH.

    **This decides rendering and never checking.** `Credentials.check` branches
    on whether a secret is *enrolled*, never on whether a code was submitted
    (§4.9) — keying that on the input would let anyone skip the second factor
    by leaving the field empty. So hiding the input cannot walk past an
    authenticator that exists, and if the two ever disagreed the check is the
    half that decides.

    The defect it exists to prevent is not cosmetic. `/credenciais` is the step
    that connects the sales feed, which is what makes a homologação deployment
    do anything at all; a tenant who had just been told the authenticator was
    optional met a field there they could not fill and read it as a wall. The
    save had worked all along on the password alone.
    """
    creds = Credentials.load(data_dir)
    return creds.configured and not creds.dois_fatores


@dataclass(frozen=True)
class Credentials:
    user: str
    password_hash: str | None
    totp_secret: str | None

    @property
    def configured(self) -> bool:
        """Enough to serve a login at all: a password.

        This used to require both factors — *"half a login is not a login"* —
        and for a single produção box that was right. It became the wrong rule
        for a franchise fleet: the second factor is enrolled by passing a
        base32 seed from the fleet operator's terminal to the tenant's phone,
        so requiring it up front put the hardest step of onboarding first, on
        a deployment that at that moment holds nothing.

        The requirement did not go away, it moved to where it bites: see
        `exige_segundo_fator`. Password-only is a legitimate state of a
        homologação install and a **refusal** in produção.
        """
        return bool(self.password_hash)

    @property
    def dois_fatores(self) -> bool:
        """Whether the second factor is actually enrolled."""
        return bool(self.password_hash and self.totp_secret)

    @classmethod
    def from_env(cls) -> "Credentials":
        return cls(
            user=os.environ.get("WASHFISCAL_ADMIN_USER", "operador").strip(),
            password_hash=os.environ.get("WASHFISCAL_ADMIN_PASSWORD_HASH", "").strip() or None,
            totp_secret=os.environ.get("WASHFISCAL_ADMIN_TOTP_SECRET", "").strip() or None,
        )

    @classmethod
    def load(cls, data_dir: Path | None) -> "Credentials":
        """The marker if a tenant enrolled themselves, otherwise the .env.

        Same precedence as every other `Grupo` (§4.4d): a marker written from
        the panel wins over the environment. It is deliberately *not* a merge —
        a login is one indivisible thing, and a marker holding a password while
        the environment holds a TOTP secret would be a second factor whose
        first factor came from somewhere else.

        `from_env` stays as the fallback so a deployment provisioned the old
        way — `washfiscal admin-senha`, two lines pasted into .env, which is
        still how the first deployment works — is untouched by this existing.

        An unreadable or malformed marker falls back to the environment
        **loudly**. Failing closed is not available here: this is the only
        credential the panel has, so treating a corrupt file as "no login"
        would hand the deployment to `/inscrever`, i.e. to whoever can read
        the log. Falling back to the .env keeps the login the operator already
        had, and the log line is what says the file needs attention.
        """
        if data_dir is None:
            return cls.from_env()
        path = Path(data_dir) / ADMIN_MARKER
        try:
            from .. import segredo
            raw = segredo.ler_texto(path)   # plaintext, or sealed on Windows
        except FileNotFoundError:
            return cls.from_env()
        except OSError as exc:
            log.warning("Could not read %s (%s); falling back to the .env",
                        path, exc)
            return cls.from_env()
        try:
            d = json.loads(raw)
            senha = (d.get("password_hash") or "").strip() or None
            if not senha:
                raise ValueError("no password_hash")
            return cls(
                user=(d.get("user") or "operador").strip(),
                password_hash=senha,
                totp_secret=(d.get("totp_secret") or "").strip() or None,
            )
        except (ValueError, AttributeError, TypeError) as exc:
            log.warning("%s is not a usable login (%s); falling back to the "
                        ".env", path, exc)
            return cls.from_env()

    def check(self, user: str, password: str, code: str) -> int | None:
        """The factors this deployment has, all of them, or nothing.

        Every factor is evaluated even once one has failed, so the time this
        takes says nothing about which one was wrong.

        The code is checked **whenever a secret is enrolled**, and the branch
        is on `self.totp_secret`, never on whether the caller sent a code:
        keying it on the submitted value would let anyone skip the second
        factor by leaving the field empty, which is the whole attack this
        guards.
        """
        if not self.configured:
            return None
        ok_user = hmac.compare_digest(user.strip().casefold(), self.user.casefold())
        ok_pass = verify_password(self.password_hash or "", password)
        if not self.totp_secret:
            return SEM_SEGUNDO_FATOR if (ok_user and ok_pass) else None
        step = verify_totp(self.totp_secret, code)
        return step if (ok_user and ok_pass and step is not None) else None


# Set by the AutoNF Windows service (`autonf.instalacao.ambiente_processo`),
# never by a file the tenant edits: the panel there binds 127.0.0.1 and no
# tunnel ever points at it (the Muse tunnel reaches `mcp-serve` only).
PAINEL_LOCAL_ENV = "WASHFISCAL_PAINEL_LOCAL"


def painel_local() -> bool:
    """This panel is reachable only from the PC it runs on (AutoNF Windows).

    There the authenticator is the tenant's choice, made in the installer or
    later on `/acesso`, and recorded the only way that cannot be bypassed:
    whether a secret is *enrolled*. `Credentials.check` keeps demanding the
    code whenever one is, in every ambiente (§4.9).
    """
    return os.environ.get(PAINEL_LOCAL_ENV, "").strip() == "1"


SEM_FATOR_NOTA_LOCAL = ("Este acesso não usa aplicativo autenticador, então a "
                        "senha basta. Você pode ligá-lo em Configuração › "
                        "Acesso.")


def nota_sem_fator() -> str:
    return SEM_FATOR_NOTA_LOCAL if painel_local() else SEM_FATOR_NOTA


def exige_segundo_fator(ambiente: str) -> bool:
    """Whether this ambiente refuses to run the panel on a password alone.

    Produção does. What the panel reaches there is the A1 upload window, the
    alíquota printed on every future nota, whose CPF appears on a client's
    nota, and what is subtracted from the monthly statement — and it reaches
    them from the public internet, behind a per-IP throttle keyed on an
    unvalidated `CF-Connecting-IP` header (`audit_view._who`). The global
    ceiling that remains is a flood guard, not a brute-force guard, so on that
    surface the second factor is what a password is actually resting on.

    Homologação does not: the same panel there holds test notas with no fiscal
    value, and that is exactly the deployment a tenant is trying to get
    working for the first time.

    Nor does a panel that only this PC can reach (`painel_local`, AutoNF
    Windows, operator 2026-12-16): the reasoning above is about a page served
    to the internet, and there the authenticator is the tenant's choice. It is
    still enforced whenever it is enrolled (`Credentials.check`).
    """
    return ambiente == "producao" and not painel_local()


# --- sessions ---------------------------------------------------------------

@dataclass
class _Session:
    user: str
    created: float
    seen: float


class Sessions:
    """In-memory session table (thread-safe). Tokens are 256 bits of urandom;
    nothing is derived from them, so there is no signing key to leak."""

    def __init__(self, idle: float = SESSION_IDLE,
                 absolute: float = SESSION_ABSOLUTE):
        self.idle, self.absolute = idle, absolute
        self._by_token: dict[str, _Session] = {}
        self._lock = threading.Lock()

    def start(self, user: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sweep(now)
            self._by_token[token] = _Session(user, now, now)
        return token

    def touch(self, token: str | None, now: float | None = None) -> str | None:
        """Return the logged-in user for this token, refreshing its idle clock."""
        if not token:
            return None
        now = time.time() if now is None else now
        with self._lock:
            self._sweep(now)
            s = self._by_token.get(token)
            if s is None:
                return None
            s.seen = now
            return s.user

    def end(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._by_token.pop(token, None)

    def _sweep(self, now: float) -> None:
        for token, s in list(self._by_token.items()):
            if now - s.seen > self.idle or now - s.created > self.absolute:
                del self._by_token[token]


class UsedCodes:
    """Every TOTP step already spent, so a code cannot be replayed inside its
    own validity window. Steps older than the window are forgotten."""

    def __init__(self):
        self._seen: set[int] = set()
        self._lock = threading.Lock()

    def claim(self, step: int) -> bool:
        """Spend a TOTP step, refusing a replay. True if it was unspent.

        `SEM_SEGUNDO_FATOR` is always claimable: there is no code to replay on
        a deployment with no authenticator enrolled, and treating the sentinel
        as an ordinary step would spend it once and then refuse that tenant
        every act on the panel for the life of the process.
        """
        if step == SEM_SEGUNDO_FATOR:
            return True
        with self._lock:
            if step in self._seen:
                return False
            self._seen = {s for s in self._seen if s > step - 4 * (TOTP_SKEW + 1)}
            self._seen.add(step)
            return True


class Throttle:
    """Geometric delay per client after repeated failures (see module docstring
    for why this delays rather than locks out)."""

    def __init__(self, window: float = THROTTLE_WINDOW):
        self.window = window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, who: str, now: float) -> list[float]:
        kept = [t for t in self._fails.get(who, []) if now - t < self.window]
        if kept:
            self._fails[who] = kept
        else:
            self._fails.pop(who, None)
        return kept

    def delay(self, who: str, now: float | None = None) -> float:
        now = time.time() if now is None else now
        with self._lock:
            n = len(self._recent(who, now))
        if n <= THROTTLE_FREE:
            return 0.0
        return min(2.0 ** (n - THROTTLE_FREE - 1), THROTTLE_MAX_DELAY)

    def blocked(self, who: str, now: float | None = None) -> bool:
        """Refuse outright — this client has flooded, or everyone has."""
        now = time.time() if now is None else now
        with self._lock:
            return (len(self._recent(who, now)) >= THROTTLE_CEILING
                    or len(self._recent(THROTTLE_GLOBAL, now))
                    >= THROTTLE_GLOBAL_CEILING)

    def fail(self, who: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            # Sweep every caller, not just this one: otherwise a scanner that
            # tries once and leaves keeps a list here until the process ends.
            for other in list(self._fails):
                self._recent(other, now)
            self._fails.setdefault(who, []).append(now)
            if who != THROTTLE_GLOBAL:
                self._fails.setdefault(THROTTLE_GLOBAL, []).append(now)

    def clear(self, who: str) -> None:
        """A correct login forgives this client — and only this client. The
        global count is evidence of a flood, not of one person's typing, so a
        successful login in the middle of one must not erase it."""
        with self._lock:
            self._fails.pop(who, None)


# --- cookie helpers ---------------------------------------------------------

def read_cookie(header: str | None, name: str = COOKIE) -> str | None:
    """Parse one cookie by hand. http.cookies.SimpleCookie raises on headers a
    browser happily sends, and a malformed cookie must log you out, not 500."""
    for part in (header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value.strip().strip('"') or None
    return None


def set_cookie(token: str, secure: bool) -> str:
    flags = "HttpOnly; SameSite=Strict; Path=/"
    # Secure follows the scheme the *browser* used, which is not the same as
    # the bind address: cloudflared terminates TLS and proxies to 127.0.0.1,
    # so a loopback bind can still be an https page and its cookie must say
    # so. Unconditional Secure is wrong in the other direction — over `ssh -L`
    # the browser drops the cookie in silence and the login loops with no
    # visible error. See `_secure_cookie` in audit_view.
    return f"{COOKIE}={token}; {flags}" + ("; Secure" if secure else "")


def clear_cookie(secure: bool) -> str:
    return set_cookie("", secure) + "; Max-Age=0"
