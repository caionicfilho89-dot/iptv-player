"""Estado do PC no Início: processador, memória, disco e placa de vídeo (NVIDIA), ao lado do tempo.

Sem dependência nova: no Windows lê tudo pela própria API do sistema (ctypes); a placa de vídeo vem do
nvidia-smi, que já vem com o driver da NVIDIA. Fora do Windows usa o psutil, se estiver instalado.
A temperatura do processador não aparece: no Windows ela só sai com o programa rodando como
administrador ou com um programa à parte (LibreHardwareMonitor).
"""
import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QMenu, QPushButton

from .log import log
from .netspeed import best_for, fmt_mbps

EVERY_MS = 3000        # processador, memória e disco
GPU_EVERY = 10         # placa de vídeo a cada N leituras (o nvidia-smi demora uns décimos de segundo)
WARN_PCT, WARN_TEMP = 85, 80
WIN = sys.platform == "win32"


# ---------------------------------------------------------------- leituras
class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    def value(self):
        return (self.hi << 32) | self.lo


class _MEMSTATUS(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64)]


class CpuMeter:
    """Uso do processador (%) entre duas leituras."""

    def __init__(self):
        self._last = self._times()

    @staticmethod
    def _times():
        if WIN:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
            return idle.value(), kernel.value() + user.value()   # kernel já inclui o ocioso
        try:
            import psutil
            t = psutil.cpu_times()
            return t.idle, sum(t)
        except ImportError:
            return None

    def percent(self):
        now = self._times()
        if not now or not self._last:
            return None
        di, dt = now[0] - self._last[0], now[1] - self._last[1]
        self._last = now
        return max(0.0, min(100.0, 100.0 * (1 - di / dt))) if dt > 0 else None


def memory():
    """(usado %, usado GB, total GB) ou None."""
    if WIN:
        m = _MEMSTATUS()
        m.dwLength = ctypes.sizeof(m)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        used = m.ullTotalPhys - m.ullAvailPhys
        return 100.0 * used / m.ullTotalPhys, used / 2**30, m.ullTotalPhys / 2**30
    try:
        import psutil
        v = psutil.virtual_memory()
        return v.percent, (v.total - v.available) / 2**30, v.total / 2**30
    except ImportError:
        return None


def disk(path=None):
    """(usado %, livre GB, total GB) do disco do sistema."""
    path = path or (os.environ.get("SystemDrive", "C:") + "\\" if WIN else "/")
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return 100.0 * u.used / u.total, u.free / 2**30, u.total / 2**30


def uptime():
    """Segundos desde que o PC ligou (ou acordou do zero)."""
    if WIN:
        ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_uint64
        return ctypes.windll.kernel32.GetTickCount64() / 1000
    try:
        import psutil
        return time.time() - psutil.boot_time()
    except ImportError:
        return None


def _nvidia_smi():
    exe = shutil.which("nvidia-smi")
    if not exe and WIN:
        for p in (r"C:\Windows\System32\nvidia-smi.exe",
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
            if os.path.exists(p):
                return p
    return exe


def gpu():
    """{name, temp, load, mem_used, mem_total} da placa NVIDIA, ou None."""
    exe = _nvidia_smi()
    if not exe:
        return None
    flags = 0x08000000 if WIN else 0   # CREATE_NO_WINDOW: sem piscar janela preta
    out = subprocess.run([exe, "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total",
                          "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5,
                         creationflags=flags).stdout.strip().splitlines()
    if not out:
        return None
    name, temp, load, used, total = [x.strip() for x in out[0].split(",")]
    num = lambda x: float(x) if x.replace(".", "", 1).isdigit() else None  # noqa: E731
    return {"name": name, "temp": num(temp), "load": num(load), "mem_used": num(used), "mem_total": num(total)}


def fmt_uptime(s):
    if s is None:
        return "—"
    d, h, m = int(s // 86400), int(s % 86400 // 3600), int(s % 3600 // 60)
    return (f"{d} dia{'s' if d > 1 else ''} " if d else "") + (f"{h} h " if h or d else "") + f"{m} min"


# ---------------------------------------------------------------- monitor e chip
class PcMonitor(QObject):
    changed = pyqtSignal()
    _gpu_done = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cpu_meter = CpuMeter()
        self.cpu = self.mem = self.disk = self.gpu = self.uptime = None
        self.has_gpu = True       # vira False se não achar placa NVIDIA (para de tentar)
        self._tick = 0
        self._gpu_busy = False
        self._gpu_done.connect(self._on_gpu)
        self.timer = QTimer(self, interval=EVERY_MS, timeout=self.sample)

    def start(self):
        if not self.timer.isActive():
            self.timer.start()
            QTimer.singleShot(500, self.sample)

    def stop(self):
        self.timer.stop()

    def sample(self):
        try:
            self.cpu, self.mem, self.uptime = self.cpu_meter.percent(), memory(), uptime()
            if self._tick % 10 == 0:
                self.disk = disk()
        except Exception as e:  # noqa: BLE001 — leitura do sistema falhou: tenta de novo na próxima
            log.info("Estado do PC: leitura falhou: %s", e)
        if self.has_gpu and self._tick % GPU_EVERY == 0 and not self._gpu_busy:
            self._gpu_busy = True
            threading.Thread(target=self._gpu_work, name="pc-gpu", daemon=True).start()
        self._tick += 1
        self.changed.emit()

    def _gpu_work(self):
        try:
            self._gpu_done.emit(gpu() or False)
        except Exception as e:  # noqa: BLE001
            log.info("Estado do PC: nvidia-smi falhou: %s", e)
            self._gpu_done.emit(None)

    def _on_gpu(self, g):
        self._gpu_busy = False
        if g is False:
            self.has_gpu = False
            g = None
        self.gpu = g
        self.changed.emit()


class PcChip(QPushButton):
    """"🖥️ CPU 23% · RAM 61% · GPU 54°" na barra do Início. Mouse em cima: detalhes. Clique: menu."""

    def __init__(self, win):
        super().__init__(objectName="pcChip")
        self.win = win
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton#pcChip { border: none; padding: 4px 8px; font-size: 10pt; }")
        self.mon = PcMonitor(self)
        self.mon.changed.connect(self.refresh)
        self.clicked.connect(self._menu)
        self._lines = []
        self.speed = None          # teste de internet (netspeed.SpeedTester), ligado pela janela
        self._testing = False
        self.setText("🖥️ PC")
        self.apply_setting()

    def attach_speed(self, tester):
        self.speed = tester
        tester.started.connect(lambda: self._set_testing(True))
        tester.result.connect(lambda _r: self._set_testing(False))

    def _set_testing(self, on):
        self._testing = on
        self.refresh()

    def apply_setting(self):
        on = bool(self.win.cfg["pc_status"])
        self.setVisible(on)
        self.mon.start() if on else self.mon.stop()

    # leitura só enquanto a tela está visível (não gasta nada com o player em tela cheia)
    def showEvent(self, e):
        super().showEvent(e)
        if self.win.cfg["pc_status"]:
            self.mon.start()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.mon.stop()

    def refresh(self):
        m = self.mon
        parts, warn = [], False
        if m.cpu is not None:
            parts.append(f"CPU {m.cpu:.0f}%")
            warn |= m.cpu >= WARN_PCT
        if m.mem:
            parts.append(f"RAM {m.mem[0]:.0f}%")
            warn |= m.mem[0] >= WARN_PCT
        if m.gpu and m.gpu["temp"] is not None:
            parts.append(f"GPU {m.gpu['temp']:.0f}°")
            warn |= m.gpu["temp"] >= WARN_TEMP
        if m.disk and m.disk[1] < 10:
            warn = True
        net = self.speed.last if self.speed else None
        if self._testing:
            parts.append("📶 testando…")
        elif net:
            parts.append(f"📶 {fmt_mbps(net['mbps'])} Mb/s")
            warn |= net["mbps"] < 5
        self.setText(("⚠️ " if warn else "🖥️ ") + " · ".join(parts) if parts else "🖥️ PC")

        lines = []
        if m.cpu is not None:
            lines.append(f"Processador: {m.cpu:.0f}% em uso")
        if m.mem:
            lines.append(f"Memória: {m.mem[1]:.1f}".replace(".", ",") + f" de {m.mem[2]:.0f} GB ({m.mem[0]:.0f}%)")
        if m.disk:
            low = "  ⚠️ pouco espaço" if m.disk[1] < 10 else ""
            lines.append(f"Disco do sistema: {m.disk[1]:.0f} GB livres de {m.disk[2]:.0f} GB{low}")
        if m.gpu:
            g = m.gpu
            vram = (f" · memória {g['mem_used'] / 1024:.1f}".replace(".", ",") + f" de {g['mem_total'] / 1024:.0f} GB"
                    if g["mem_used"] is not None and g["mem_total"] else "")
            temp = f"{g['temp']:.0f}°C" if g["temp"] is not None else "—"
            load = f" · {g['load']:.0f}% em uso" if g["load"] is not None else ""
            lines.append(f"Placa de vídeo ({g['name']}): {temp}{load}{vram}")
        if self._testing:
            lines.append("Internet: medindo a velocidade…")
        elif net:
            best = best_for(net["mbps"])
            fits = f"dá para canal {best}" if best else "pouca até para canal SD"
            ping = f" · ping {net['ping']:.0f} ms" if net.get("ping") else ""
            mins = int((time.time() - net["at"]) // 60)
            when = "agora" if mins < 2 else (f"há {mins} min" if mins < 120 else f"há {mins // 60} h")
            lines.append(f"Internet: {fmt_mbps(net['mbps'])} Mb/s ({fits}){ping} · medida {when}")
        lines.append(f"Ligado há {fmt_uptime(m.uptime)}")
        self._lines = lines
        self.setToolTip("<br>".join(lines) + "<br><br><i>Clique para testar a internet ou abrir o Gerenciador de "
                        "Tarefas</i>")

    def _menu(self):
        menu = QMenu(self)
        for line in self._lines:
            menu.addAction(line).setEnabled(False)
        menu.addSeparator()
        if self.speed:
            a = menu.addAction("Testar a internet agora", lambda: self.speed.run("manual"))
            a.setEnabled(not self.speed.running)
        if WIN:
            menu.addAction("Abrir o Gerenciador de Tarefas", lambda: subprocess.Popen(["taskmgr.exe"]))
        menu.exec(self.mapToGlobal(self.rect().bottomLeft()))
