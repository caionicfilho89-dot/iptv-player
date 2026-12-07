"""Buscar pelo que foi falado: a IA (Whisper, no próprio PC) ouve as gravações e os vídeos baixados, guarda o
texto com a hora de cada fala, e a busca ("quando falaram de pênalti") pula direto para aquele momento.

O texto de cada vídeo fica num arquivo escondido ao lado dele: "Jogo_2026-12-06.ts.fala.json".
Cada gravação nova é ouvida sozinha quando termina (dá para desligar em fala_auto). As antigas, pelo botão
"Ouvir gravações" da janela de busca. A IA ouve em blocos de 10 min (não lota a memória) e espera quando a
legenda ao vivo, a dublagem ou a legenda de filme estão usando a IA.
"""
import ctypes
import json
import os
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout,
)

from .log import log

VIDEO_EXT = {".ts", ".mp4", ".mkv", ".avi", ".m4v", ".mov", ".webm", ".mpg", ".mpeg"}
SUFFIX = ".fala.json"
CHUNK = 600            # segundos de áudio por bloco
RATE = 16000
MAX_RESULTS = 200
MIN_AGE = 30           # arquivo mexido há menos que isso ainda está sendo gravado/baixado


# ---------------------------------------------------------------- arquivos
def index_path(video):
    video = Path(video)
    return video.with_name(video.name + SUFFIX)


def is_indexed(video):
    try:
        return index_path(video).stat().st_mtime >= Path(video).stat().st_mtime
    except OSError:
        return False


def video_folders(cfg):
    """Pastas onde ficam as gravações (Vídeos\\IPTV Player) e os downloads."""
    from .recorder import _user_dir
    dirs = [_user_dir("videos")]
    dl = cfg.get("dl_dir") or ""
    dirs.append(Path(dl) if dl else _user_dir("videos", "PudimFlix Downloads"))
    return [d for d in dict.fromkeys(dirs) if d.is_dir()]


def all_videos(cfg):
    out = []
    for d in video_folders(cfg):
        for root, _dirs, files in os.walk(d):
            for f in files:
                if Path(f).suffix.lower() in VIDEO_EXT:
                    out.append(Path(root) / f)
    out.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return out


def _hide(path):
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)   # escondido
        except Exception:  # noqa: BLE001
            pass


def save_index(video, data):
    out = index_path(video)
    tmp = out.with_name(out.name + ".part")
    if sys.platform == "win32" and out.exists():
        try:  # arquivo escondido não deixa sobrescrever no Windows: tira o atributo antes
            ctypes.windll.kernel32.SetFileAttributesW(str(out), 0x80)
        except Exception:  # noqa: BLE001
            pass
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out)
    _hide(out)


_cache = {}   # índice já lido: {caminho: (mtime, dados)} — a busca roda a cada letra digitada


def load_index(video):
    path = index_path(video)
    try:
        mtime = path.stat().st_mtime
        hit = _cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_folded"] = [fold(t) for _a, _b, t in data.get("segs") or []]
        _cache[path] = (mtime, data)
        return data
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- busca
def fold(text):
    """"Pênalti!" -> "penalti" (sem acento, minúsculo, só letras e números)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^0-9a-z]+", " ", t).strip()


def clock(s):
    s = int(s)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def search(cfg, query, videos=None):
    """[(vídeo, segundo, trecho, nota)] das falas que têm todas as palavras da busca; a frase exata vem antes."""
    q = fold(query)
    words = q.split()
    if not words:
        return []
    hits = []
    for video in (videos if videos is not None else all_videos(cfg)):
        data = load_index(video)
        if not data:
            continue
        segs = data.get("segs") or []
        folded = data["_folded"]
        last = -1e9
        for i, (start, _end, text) in enumerate(segs):
            # junta com a fala seguinte: a frase pode ter ficado partida entre duas
            window = folded[i] + " " + (folded[i + 1] if i + 1 < len(segs) else "")
            if not all(w in window for w in words):
                continue
            if not any(w in folded[i] for w in words):
                continue   # tudo na fala seguinte: ela mesma vai aparecer
            if start - last < 20:
                continue   # várias falas seguidas sobre o mesmo: um resultado só
            last = start
            score = (2 if q in window else 1) + sum(w in folded[i] for w in words) / len(words)
            snippet = text if q in folded[i] or i + 1 >= len(segs) else f"{text} {segs[i + 1][2]}"
            hits.append((video, float(start), snippet, score))
    hits.sort(key=lambda h: -h[3])
    return hits[:MAX_RESULTS]


def highlight(text, query):
    """Trecho em HTML com as palavras da busca em negrito (ignorando acento)."""
    import html
    words = fold(query).split()
    out = []
    for tok in re.split(r"(\s+)", text):
        f = fold(tok)
        out.append(f"<b>{html.escape(tok)}</b>" if f and any(w in f for w in words) else html.escape(tok))
    return "".join(out)


# ---------------------------------------------------------------- a IA ouvindo
def _chunks(video, seconds=CHUNK):
    """Áudio do vídeo em mono 16 kHz, em blocos de `seconds`: [(início em s, ndarray float32)]."""
    import av
    import numpy as np
    from .subgen import original_audio
    with av.open(str(video), mode="r") as container:
        if not container.streams.audio:
            return
        stream = original_audio(container.streams.audio)
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=RATE)
        buf, n, offset = [], 0, 0.0

        def flush():
            audio = np.concatenate(buf).astype(np.float32) / 32768.0
            return offset, audio
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                a = out.to_ndarray().reshape(-1)
                buf.append(a)
                n += len(a)
            if n >= seconds * RATE:
                yield flush()
                offset += n / RATE
                buf, n = [], 0
        for out in resampler.resample(None):
            buf.append(out.to_ndarray().reshape(-1))
            n += len(buf[-1])
        if n:
            yield flush()


class FalaIndexer(QObject):
    """Fila de vídeos para a IA ouvir, um de cada vez, numa tarefa em segundo plano."""
    status = pyqtSignal(str)          # texto para a janela de busca
    indexed = pyqtSignal(str)         # vídeo que acabou de ficar pesquisável

    def __init__(self, cfg, busy=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.busy = busy or (lambda: False)   # True enquanto outra coisa usa a IA (legenda ao vivo, dublagem…)
        self.queue = []
        self.current = None
        self.progress = 0.0
        self._model = None
        self._lock = threading.Lock()
        self._thread = None
        self._stop = False

    def add(self, video, front=False):
        video = Path(video)
        with self._lock:
            if video in self.queue or video == self.current:
                return
            self.queue.insert(0, video) if front else self.queue.append(video)
        self._kick()

    def add_pending(self):
        """Põe na fila todos os vídeos das pastas que ainda não foram ouvidos. Devolve quantos."""
        n = 0
        for v in all_videos(self.cfg):
            if not is_indexed(v):
                self.add(v)
                n += 1
        return n

    def pending_count(self):
        return len(self.queue) + (1 if self.current else 0)

    def stop(self):
        self._stop = True

    def _kick(self):
        if not self._thread or not self._thread.is_alive():
            self._stop = False
            self._thread = threading.Thread(target=self._run, name="fala-ia", daemon=True)
            self._thread.start()

    def _load_model(self):
        if self._model is None:
            from .subgen import load_model
            self.status.emit("Carregando a IA que ouve as gravações…")
            self._model, where = load_model()
            log.info("Busca por fala: IA no %s", where)
        return self._model

    def _run(self):
        while not self._stop:
            with self._lock:
                if not self.queue:
                    self.current = None
                    break
                video = self.queue.pop(0)
                self.current = video
            try:
                if not video.exists() or is_indexed(video):
                    continue
                if time.time() - video.stat().st_mtime < MIN_AGE:   # ainda sendo gravado: tenta depois
                    time.sleep(MIN_AGE)
                    with self._lock:
                        self.queue.append(video)
                    continue
                self._index(video)
                self.indexed.emit(str(video))
            except Exception as e:  # noqa: BLE001 — um vídeo com defeito não para a fila
                log.warning("Busca por fala: não deu para ouvir %s: %s", video.name, e)
                self.status.emit(f"Não deu para ouvir “{video.stem}”: {e}")
        self.current = None
        self.status.emit("")

    def _index(self, video):
        model = self._load_model()
        try:
            import av
            with av.open(str(video), mode="r") as c:
                total = float(c.duration or 0) / 1_000_000
        except Exception:  # noqa: BLE001
            total = 0.0
        segs, lang, t0 = [], "", time.monotonic()
        for offset, audio in _chunks(video):
            while self.busy() and not self._stop:   # legenda/dublagem usando a IA: espera a vez
                self.status.emit("Busca por fala em pausa: a IA está ocupada com a legenda ou a dublagem")
                time.sleep(5)
            if self._stop:
                return
            parts, info = model.transcribe(audio, vad_filter=True, beam_size=1, condition_on_previous_text=False,
                                           language=lang or None)
            lang = lang or info.language
            for s in parts:
                text = s.text.strip()
                if text and len(fold(text)) > 1:
                    segs.append([round(offset + s.start, 1), round(offset + s.end, 1), text])
            done = min(1.0, (offset + len(audio) / RATE) / total) if total else 0
            self.progress = done
            left = (time.monotonic() - t0) / max(done, 1e-6) * (1 - done) if done else 0
            more = f" · faltam ~{left / 60:.0f} min" if left > 90 else ""
            extra = f" (+{len(self.queue)} na fila)" if self.queue else ""
            self.status.emit(f"Ouvindo “{video.stem}”: {done:.0%}{more}{extra}")
        save_index(video, {"video": video.name, "lang": lang, "duration": total, "segs": segs,
                           "made": time.time()})
        log.info("Busca por fala: %s pronto (%d falas, %s)", video.name, len(segs), lang)


# ---------------------------------------------------------------- janela
class FalaDialog(QDialog):
    """Ctrl+Shift+F: digita o que foi dito e pula para aquele momento da gravação."""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.idx = win.fala
        self.setWindowTitle("Buscar pelo que foi falado")
        self.resize(760, 560)
        lay = QVBoxLayout(self)
        self.box = QLineEdit(placeholderText="O que foi dito? Ex.: pênalti, “gol do Corinthians”, previsão do tempo…")
        self.box.setClearButtonEnabled(True)
        self.box.returnPressed.connect(self.run)
        self.box.textChanged.connect(lambda t: len(t.strip()) >= 3 and self.run())
        lay.addWidget(self.box)
        self.summary = QLabel("", objectName="muted")
        lay.addWidget(self.summary)
        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.itemActivated.connect(self._open)
        self.list.itemDoubleClicked.connect(self._open)
        lay.addWidget(self.list, 1)
        bottom = QHBoxLayout()
        self.state = QLabel("", objectName="muted")
        self.state.setWordWrap(True)
        bottom.addWidget(self.state, 1)
        self.auto = QCheckBox("Ouvir sozinho cada gravação nova")
        self.auto.setChecked(bool(win.cfg["fala_auto"]))
        self.auto.toggled.connect(self._toggle_auto)
        bottom.addWidget(self.auto)
        self.index_btn = QPushButton("Ouvir gravações")
        self.index_btn.setToolTip("A IA ouve as gravações e downloads que ainda não foram ouvidos")
        self.index_btn.clicked.connect(self._index_all)
        bottom.addWidget(self.index_btn)
        lay.addLayout(bottom)
        self.idx.status.connect(self._on_status)
        self.idx.indexed.connect(self._on_indexed)
        self._refresh_state()
        self.box.setFocus()

    def _toggle_auto(self, on):
        self.win.cfg["fala_auto"] = on
        self.win.cfg.save()

    def _refresh_state(self):
        vids = all_videos(self.win.cfg)
        done = sum(1 for v in vids if is_indexed(v))
        self._videos = vids
        pend = len(vids) - done
        txt = f"{done} de {len(vids)} vídeos já pesquisáveis"
        if self.idx.pending_count():
            txt += f" · ouvindo agora ({self.idx.pending_count()} na fila)"
        elif pend:
            txt += f" · {pend} ainda não ouvidos"
        self.state.setText(txt)
        self.index_btn.setEnabled(pend > 0 and not self.idx.pending_count())

    def _on_indexed(self, _video):
        self._refresh_state()
        if self.box.text().strip():
            self.run()

    def _on_status(self, text):
        if text:
            self.state.setText(text)
        else:
            self._refresh_state()

    def _index_all(self):
        n = self.idx.add_pending()
        self.state.setText(f"A IA vai ouvir {n} vídeo(s). Pode fechar esta janela: continua em segundo plano."
                           if n else "Tudo já foi ouvido.")
        self.index_btn.setEnabled(False)

    def run(self):
        q = self.box.text().strip()
        self.list.clear()
        if not q:
            self.summary.setText("")
            return
        hits = search(self.win.cfg, q, getattr(self, "_videos", None))
        if not hits:
            self.summary.setText("Ninguém falou isso nas gravações já ouvidas.")
            return
        files = len({h[0] for h in hits})
        self.summary.setText(f"{len(hits)} momento(s) em {files} vídeo(s) — dois cliques para assistir dali")
        for video, start, snippet, _score in hits:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, (str(video), start))
            label = QLabel(f"<b>{Path(video).stem.replace('_', ' ')}</b> &nbsp;"
                           f"<span style='color:gray'>{clock(start)}</span><br>“{highlight(snippet, q)}”")
            label.setWordWrap(True)
            label.setContentsMargins(6, 4, 6, 4)
            item.setSizeHint(label.sizeHint())
            self.list.addItem(item)
            self.list.setItemWidget(item, label)

    def _open(self, item):
        video, start = item.data(Qt.ItemDataRole.UserRole)
        self.win.play_spoken(video, start)
        self.close()

    def done(self, r):
        for sig, slot in ((self.idx.status, self._on_status), (self.idx.indexed, self._on_indexed)):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        super().done(r)
