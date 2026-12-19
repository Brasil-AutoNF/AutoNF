"""Removing the program from the wizard (plano-0.1.5 §1.4)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from autonf import desinstalacao


def test_the_uninstaller_is_found_next_to_the_program(tmp_path):
    (tmp_path / "autonf.exe").write_bytes(b"")
    (tmp_path / "unins000.exe").write_bytes(b"")
    assert desinstalacao.localizar(tmp_path) == tmp_path / "unins000.exe"


def test_no_uninstaller_means_none(tmp_path):
    (tmp_path / "unins000.dat").write_bytes(b"")     # the log, not the program
    assert desinstalacao.localizar(tmp_path) is None


def test_a_development_checkout_never_offers_removal():
    assert desinstalacao.localizar() is None


def test_the_uninstaller_runs_outside_the_program_folder(tmp_path):
    chamadas = []
    exe = tmp_path / "unins000.exe"
    desinstalacao.iniciar(exe, popen=lambda args, **kw: chamadas.append((args, kw)))
    (args, kw), = chamadas
    assert args == [str(exe)]                  # no /SILENT: it asks him itself
    assert kw["cwd"] == tempfile.gettempdir()
    assert Path(kw["cwd"]) != tmp_path


# --- 0.1.8: uninstall from the panel window (operator 2026-12-18) ----------

import sys
import types

from autonf import janela


class _Menu:
    def __init__(self, titulo, itens):
        self.titulo, self.itens = titulo, itens


class _Acao:
    def __init__(self, titulo, funcao):
        self.titulo, self.funcao = titulo, funcao


class _Janela:
    def __init__(self, resposta):
        self.resposta, self.perguntas, self.fechada = resposta, [], False

    def create_confirmation_dialog(self, titulo, texto):
        self.perguntas.append((titulo, texto))
        return self.resposta

    def destroy(self):
        self.fechada = True


def _webview_falso(monkeypatch):
    menu = types.ModuleType("webview.menu")
    menu.Menu, menu.MenuAction = _Menu, _Acao
    pacote = types.ModuleType("webview")
    pacote.menu = menu
    monkeypatch.setitem(sys.modules, "webview", pacote)
    monkeypatch.setitem(sys.modules, "webview.menu", menu)


def _acao(menus):
    [m] = menus
    [a] = m.itens
    return m, a


def test_the_panel_window_offers_uninstall_when_there_is_an_uninstaller(monkeypatch, tmp_path):
    _webview_falso(monkeypatch)
    exe = tmp_path / "unins000.exe"
    m, a = _acao(janela.menu_desinstalar(lambda: None, localizar=lambda: exe,
                                         iniciar=lambda c: None))
    assert (m.titulo, a.titulo) == ("AutoNF", "Desinstalar o AutoNF…")


def test_no_uninstaller_no_menu(monkeypatch):
    _webview_falso(monkeypatch)
    assert janela.menu_desinstalar(lambda: None, localizar=lambda: None) == []


def test_confirming_starts_the_uninstaller_and_closes_the_window(monkeypatch, tmp_path):
    _webview_falso(monkeypatch)
    exe, iniciados, j = tmp_path / "unins000.exe", [], _Janela(True)
    _, a = _acao(janela.menu_desinstalar(lambda: j, localizar=lambda: exe,
                                         iniciar=iniciados.append))
    a.funcao()
    assert iniciados == [exe] and j.fechada
    titulo, texto = j.perguntas[0]
    assert "ProgramData" in texto and "a menos que você" in texto


def test_cancelling_does_nothing(monkeypatch, tmp_path):
    _webview_falso(monkeypatch)
    iniciados, j = [], _Janela(False)
    _, a = _acao(janela.menu_desinstalar(lambda: j, localizar=lambda: tmp_path / "unins000.exe",
                                         iniciar=iniciados.append))
    a.funcao()
    assert iniciados == [] and not j.fechada


def test_from_the_window_the_uninstaller_goes_through_the_shell_for_uac(tmp_path):
    chamadas = []
    desinstalacao.iniciar_pelo_windows(tmp_path / "unins000.exe",
                                       abrir=lambda c, **kw: chamadas.append((c, kw)))
    [(caminho, kw)] = chamadas
    assert caminho.endswith("unins000.exe")
    assert Path(kw["cwd"]) != tmp_path
