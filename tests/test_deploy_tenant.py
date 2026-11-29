"""The tenant compose file's load-bearing bits (CONTRACT §7, VPS shape).

Infrastructure rather than code, tested here for one reason: the failure is
silent. `certificate.py:_write_secure_temp` writes the A1's decrypted private
key to /tmp on every `load_pfx`, and the tmpfs that keeps it off the host disk
carries two options that stop emission if they are dropped — without an error
anyone would connect to the edit. Parsed as text, not YAML: pyyaml is not a
dependency of this program and adding one to assert five lines would be a
worse trade than a regex.
"""
import re
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
COMPOSE = DEPLOY / "vps" / "tenant" / "docker-compose.yml"
LAUNCHERS = (DEPLOY / "vps" / "tenant" / "run.sh",
             DEPLOY / "addon" / "washfiscal" / "run.sh")


@pytest.fixture(scope="module")
def tmpfs_line() -> str:
    texto = COMPOSE.read_text(encoding="utf-8")
    linhas = [l.strip().lstrip("- ").strip()
              for l in texto.splitlines() if "/tmp:" in l and "#" not in l]
    assert linhas, (
        "the tenant container no longer mounts a tmpfs at /tmp: the A1's "
        "decrypted private key is being persisted to the host disk again")
    return linhas[0]


def test_tmp_is_world_writable_or_the_daemon_stops_signing(tmpfs_line):
    """uid 10001 must be able to write /tmp.

    Docker's own default is 1777, so this reads as redundant — it is pinned
    because of what happens if a future default (or a hand-edit) is not:
    mkstemp fails inside load_pfx, run.sh's cert_ready reports "no usable
    certificate", and emission stops while /certificado still shows an
    installed, valid A1. Nothing in the logs names /tmp.
    """
    assert "mode=1777" in tmpfs_line


def test_tmp_is_bounded_because_tmpfs_is_charged_to_the_cgroup(tmpfs_line):
    """tmpfs pages count against this container's memory, and the fleet has no
    swap (~107 MiB anon per tenant, ceiling ~40). Unbounded, one tenant's
    dr-rebuild rehearsal snapshot could take the host's other laundromats with
    it."""
    tamanho = re.search(r"size=(\d+)([mg])", tmpfs_line)
    assert tamanho, f"no size cap on the /tmp tmpfs: {tmpfs_line!r}"
    megabytes = int(tamanho.group(1)) * (1024 if tamanho.group(2) == "g" else 1)
    # Floor: dr.py:640 copies the whole database into /tmp for a rehearsal
    # (4 MB on the box after a month). Ceiling: see the docstring.
    assert 16 <= megabytes <= 256, (
        f"{megabytes} MiB leaves either dr-rebuild or the host at risk")


def test_the_env_mount_stays_read_only():
    """/config holds EMIT_SINCE and AMBIENTE (§4.9). A writable mount would put
    the produção cutover within reach of a web form."""
    texto = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"\.env:/config/\.env:ro", texto), (
        "the tenant .env mount is no longer read-only")


# --- launchers must not spin on a guard that fails closed --------------------

@pytest.mark.parametrize("launcher", LAUNCHERS, ids=lambda p: p.parent.name)
def test_no_launcher_still_starts_the_removed_webhook(launcher):
    """The Pix half went on 2026-08-14 (§4.6), and `webhook-serve` no longer
    exists as a command. A launcher that still invoked it would restart a
    failing process every 15 s — the exact crash loop the guard it used to
    carry was written to avoid."""
    texto = launcher.read_text(encoding="utf-8")
    assert "webhook-serve" not in texto
    assert "WASHFISCAL_WEBHOOK_SECRET" not in texto


@pytest.mark.parametrize("launcher", LAUNCHERS, ids=lambda p: p.parent.name)
def test_a_declined_service_says_why(launcher):
    """A service that silently does not run is worse than one that fails: the
    operator published a URL and gets a connection refused with no reason.
    The audit view is the remaining gated service."""
    texto = launcher.read_text(encoding="utf-8")
    bloco = texto.split("WASHFISCAL_ADMIN_PASSWORD_HASH", 1)[1]
    assert "NOTE:" in bloco or "AVISO" in bloco






# --- the installer must not leave a laxer copy of a secret behind ------------

INSTALADOR = DEPLOY / "install-on-box.sh"


@pytest.mark.parametrize("sidecar", [".env.new", "certificado.pfx.new"])
def test_the_bundle_sidecars_are_not_world_readable(sidecar):
    """`install-on-box.sh` keeps the box's own .env and A1 and parks the
    bundle's copies alongside them. `cp` gives those the *bundle's* mode —
    0644 off a dev checkout — so the pair landed world-readable in /share: an
    A1 private key and, beside it, the password that opens it. Silent, and
    only visible in an `ls` nobody runs."""
    texto = INSTALADOR.read_text(encoding="utf-8")
    depois = texto.split(f"{sidecar}\"", 1)
    assert len(depois) > 1, f"{sidecar} is no longer written by the installer"
    assert re.search(r"^\s*chmod 600 ", depois[1].split("\n", 2)[1]), (
        f"{sidecar} is copied without a chmod 600 on the next line")
