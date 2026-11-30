"""Ponto de entrada."""
import logging
import os
import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

from . import APP_VERSION
from .config import Config
from .log import log, setup as setup_log
from .theme import apply_theme, build_style
from .vlcload import VLC_MISSING_MSG, vlc


def use_windows_tls():
    """HTTPS do Qt pela segurança do próprio Windows (Schannel). O Qt 6.11 foi feito para o OpenSSL 3.5, mas o
    pacote leva o OpenSSL 3.2 do Python: funções que faltam viravam ponteiro nulo e o programa fechava sozinho
    alguns minutos depois de abrir (ao baixar logos, testar canais ou listas)."""
    from PyQt6.QtNetwork import QSslSocket
    if "schannel" in QSslSocket.availableBackends() and QSslSocket.setActiveBackend("schannel"):
        return
    log.warning("HTTPS: Schannel indisponível, usando %s", QSslSocket.activeBackend())


INSTANCE_NAME = "pudimflix-instancia"


def _send_to_running(msg):
    """Manda um pedido para o Pudim que já está aberto. True se havia um aberto."""
    from PyQt6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE_NAME)
    if not sock.waitForConnected(500):
        return False
    sock.write(msg.encode())
    sock.flush()
    sock.waitForBytesWritten(500)
    sock.disconnectFromServer()
    return True


def _listen(w):
    """Recebe pedidos de outra abertura do programa (ex.: atalho do controle pelo celular)."""
    from PyQt6.QtNetwork import QLocalServer
    QLocalServer.removeServer(INSTANCE_NAME)
    server = QLocalServer(w)
    if not server.listen(INSTANCE_NAME):
        return

    def chegou():
        sock = server.nextPendingConnection()

        def ler():
            if bytes(sock.readAll()).decode(errors="ignore").strip() == "controle":
                w.showNormal() if w.isMinimized() else None
                w.raise_()
                w.activateWindow()
                QTimer.singleShot(0, lambda: w.open_remote(turn_on=True))
        sock.readyRead.connect(ler)
        if sock.bytesAvailable():   # a mensagem pode ter chegado junto com a conexão
            ler()
    server.newConnection.connect(chegou)


def main():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("iptvplayer.app")
    setup_log(APP_VERSION)
    if "--autoteste" in sys.argv:
        from .selftest import run
        sys.exit(0 if run() else 1)
    app = QApplication(sys.argv)
    controle = "--controle" in sys.argv
    if controle and _send_to_running("controle"):
        sys.exit(0)  # o Pudim já está aberto: ele mesmo mostra o QR do controle
    use_windows_tls()
    app.setStyle("Fusion")
    cfg = Config()
    if cfg["only_my_lists"]:
        from . import sources
        sources.only_my_lists()
    apply_theme(cfg["theme"], cfg["accent"])
    app.setStyleSheet(build_style())
    if vlc is None:
        log.error("VLC não encontrado")
        QMessageBox.critical(None, "Pudim", VLC_MISSING_MSG)
        sys.exit(1)
    from .pudim import PudimWindow
    w = PudimWindow(cfg)
    w.showMaximized() if w.start_maximized else w.show()
    _listen(w)
    if controle:
        QTimer.singleShot(1500, lambda: w.open_remote(turn_on=True))
    code = app.exec()
    log.info("Programa fechado")
    # tudo já foi salvo no closeEvent. Sair direto evita a finalização do Python com downloads em andamento
    # (listas, guia): uma tarefa no meio de uma conexão HTTPS derrubava o programa ao fechar.
    logging.shutdown()
    os._exit(code)
