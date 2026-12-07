"""Teste de velocidade da internet (no chip do PC, no Início) e quanto cada qualidade de canal precisa.

Baixa um arquivo de teste da Cloudflare por no máximo 8 s (ou 25 MB) e mede o ping antes. Roda sozinho
1 min depois de abrir e a cada 2 h, só quando nada está tocando (para não atrapalhar o canal), e quando
um canal trava (para saber se o problema é a sua internet ou o link). Clique no chip: "Testar agora".
"""
import re
import statistics
import threading
import time
import urllib.request

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from .log import log

DOWN_URLS = ("https://speed.cloudflare.com/__down?bytes=25000000",
             "https://proof.ovh.net/files/10Mb.dat")
PING_URL = "https://speed.cloudflare.com/__down?bytes=0"
MAX_SECONDS, MAX_BYTES = 8.0, 25_000_000
AUTO_FIRST_MS, AUTO_EVERY_MS = 60_000, 2 * 3600_000
STALL_GAP = 5 * 60      # depois de um canal travar, no máximo um teste a cada 5 min

# Mbps que um canal precisa para não travar (com folga), da maior para a menor qualidade
NEEDS = (("4K", 25.0), ("Full HD", 10.0), ("HD", 5.0), ("SD", 2.5))


def quality_of(ch):
    """Qualidade do canal pelo que a lista informa ou pelo nome: "4K", "Full HD", "HD" ou "SD"."""
    text = f"{getattr(ch, 'quality', '')} {getattr(ch, 'name', '')}".upper()
    if re.search(r"\b(4K|UHD|2160P?)\b", text):
        return "4K"
    if re.search(r"\b(FHD|FULL ?HD|1080P?)\b", text):
        return "Full HD"
    if re.search(r"\b(HD|720P?)\b", text):
        return "HD"
    return "SD" if re.search(r"\b(SD|480P?|576P?)\b", text) else "HD"   # sem informação: conta como HD


def need_for(quality):
    return dict(NEEDS).get(quality, 5.0)


def best_for(mbps):
    """Maior qualidade que essa velocidade aguenta ("4K"… "SD"), ou "" se nem SD."""
    return next((q for q, need in NEEDS if mbps >= need), "")


def fmt_mbps(mbps):
    return f"{mbps:.0f}" if mbps >= 10 else f"{mbps:.1f}".replace(".", ",")


def _open(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Pudim", "Cache-Control": "no-cache"})
    return urllib.request.urlopen(req, timeout=timeout)


def ping_ms(tries=3):
    times = []
    for _ in range(tries):
        t = time.perf_counter()
        try:
            with _open(PING_URL, timeout=5) as r:
                r.read()
            times.append((time.perf_counter() - t) * 1000)
        except Exception:  # noqa: BLE001
            pass
    return statistics.median(times) if times else None


def download_mbps():
    """Mbps medidos baixando o arquivo de teste (descarta o 1º segundo, que é a conexão abrindo)."""
    for url in DOWN_URLS:
        try:
            with _open(url) as r:
                start = time.perf_counter()
                got, warm_bytes, warm_t = 0, 0, None
                while got < MAX_BYTES:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    got += len(chunk)
                    now = time.perf_counter()
                    if warm_t is None and now - start >= 1.0:
                        warm_t, warm_bytes = now, got
                    if now - start >= MAX_SECONDS:
                        break
                end = time.perf_counter()
            if warm_t and end - warm_t > 0.5:
                return (got - warm_bytes) * 8 / (end - warm_t) / 1e6
            if end > start and got:
                return got * 8 / (end - start) / 1e6
        except Exception as e:  # noqa: BLE001 — tenta o próximo servidor de teste
            log.info("Teste de internet (%s) falhou: %s", url.split("/")[2], e)
    return None


class SpeedTester(QObject):
    """result.emit(dict) com mbps, ping, best, at, reason ("auto", "manual", "travou")."""
    result = pyqtSignal(object)
    started = pyqtSignal()
    _done = pyqtSignal(object)

    def __init__(self, is_playing=None, parent=None):
        super().__init__(parent)
        self.is_playing = is_playing or (lambda: False)
        self.last = None
        self.running = False
        self._last_stall_test = 0.0
        self._done.connect(self._on_done)
        self.timer = QTimer(self, interval=AUTO_EVERY_MS, timeout=lambda: self.run("auto"))
        self.timer.start()
        QTimer.singleShot(AUTO_FIRST_MS, lambda: self.run("auto"))

    def run(self, reason="manual"):
        if self.running:
            return False
        if reason == "auto" and self.is_playing():
            return False   # não rouba banda do canal que está passando
        if reason == "travou":
            if time.time() - self._last_stall_test < STALL_GAP:
                return False
            self._last_stall_test = time.time()
        self.running = True
        self.started.emit()
        threading.Thread(target=self._work, args=(reason,), name="teste-internet", daemon=True).start()
        return True

    def _work(self, reason):
        ping = ping_ms()
        mbps = download_mbps()
        self._done.emit({"mbps": mbps, "ping": ping, "best": best_for(mbps) if mbps else "",
                         "at": time.time(), "reason": reason})

    def _on_done(self, res):
        self.running = False
        if res["mbps"] is None:
            log.info("Teste de internet: sem resposta (sem internet?)")
        else:
            log.info("Teste de internet (%s): %.1f Mbps, ping %s ms", res["reason"], res["mbps"],
                     f"{res['ping']:.0f}" if res["ping"] else "—")
            self.last = res
        self.result.emit(res)
