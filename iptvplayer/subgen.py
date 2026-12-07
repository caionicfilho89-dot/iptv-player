"""Legenda em português para um vídeo do PC: ouve o filme inteiro com o Whisper (no próprio PC), traduz
pelo Google Tradutor e grava um .srt com o mesmo nome do vídeo, ao lado dele.

Com o .srt ao lado, o player do PC já mostra a legenda sozinho, e o "mandar pra TV" manda a legenda junto.
Diferente da legenda ao vivo (que escuta o som do PC), funciona também quando o filme está passando na TV.

Uso pela linha de comando:  python -m iptvplayer.subgen "C:\\...\\filme.mkv"
"""
import os
import sys
import time
from pathlib import Path

from .captions import MODEL_DIR, is_garbage, translate
from .log import log

TARGET = "pt"
BATCH = 25            # frases por pedido ao tradutor (separadas por linha)
MAX_LINE = 42         # caracteres por linha da legenda
MIN_SHOW, MAX_SHOW = 1.5, 7.0   # segundos que cada legenda fica na tela


def srt_path(video):
    return Path(video).with_suffix(".srt")


def _clock(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _wrap(text):
    """Quebra em até 2 linhas, no espaço mais perto do meio."""
    text = " ".join(text.split())
    if len(text) <= MAX_LINE:
        return text
    mid = len(text) // 2
    cut = min((i for i, c in enumerate(text) if c == " "), key=lambda i: abs(i - mid), default=-1)
    return text if cut < 0 else text[:cut] + "\n" + text[cut + 1:]


def _translate_all(lines, src, progress=None):
    """Traduz em lotes (bem mais rápido que frase a frase); se o lote voltar embaralhado, faz uma a uma."""
    out = []
    for i in range(0, len(lines), BATCH):
        chunk = lines[i:i + BATCH]
        got = []
        for _ in range(3):
            joined = translate("\n".join(chunk), src, TARGET)
            got = [g.strip() for g in joined.split("\n")] if joined else []
            if len(got) == len(chunk):
                break
            if not joined:
                time.sleep(20)   # sem internet: o tradutor fica 20 s em pausa
        if len(got) != len(chunk):
            got = [translate(t, src, TARGET) or t for t in chunk]
        out += got
        if progress:
            progress(min(len(lines), i + BATCH), len(lines))
    return out


def original_audio(streams):
    """Com mais de um áudio (ex.: dublagem italiana + inglês), o inglês, que costuma ser o original; senão o 1º."""
    for s in streams:
        if (s.metadata.get("language") or "").lower() in ("eng", "en"):
            return s
    return streams[0]


def audio_languages(video):
    """Idiomas das faixas de áudio do arquivo (["ita", "eng"]), ou [] se não der para ler."""
    try:
        import av
        with av.open(str(video), mode="r") as container:
            return [(s.metadata.get("language") or "").lower() for s in container.streams.audio]
    except Exception:  # noqa: BLE001
        return []


def decode_audio(video, rate=16000):
    """Áudio do vídeo em mono 16 kHz (float32), lido com o PyAV. A função do próprio faster-whisper usa uma opção
    que a versão instalada do PyAV não tem."""
    import av
    import numpy as np
    chunks = []
    with av.open(str(video), mode="r") as container:
        stream = original_audio(container.streams.audio)
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=rate)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    audio = np.concatenate(chunks) if chunks else np.zeros(0, np.int16)
    return audio.astype(np.float32) / 32768.0


def load_model():
    from faster_whisper import WhisperModel
    path = MODEL_DIR / "small"
    if not (path / "model.bin").exists():
        from faster_whisper.utils import download_model
        path.mkdir(parents=True, exist_ok=True)
        download_model("small", output_dir=str(path))
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count():
            from .captions import _enable_cuda_dirs, cuda_ready
            if cuda_ready():
                _enable_cuda_dirs()
                return WhisperModel(str(path), device="cuda", compute_type="int8_float16"), "placa de vídeo"
    except Exception:  # noqa: BLE001 - sem as DLLs da placa: usa o processador
        pass
    threads = max(2, (os.cpu_count() or 4) - 2)
    return WhisperModel(str(path), device="cpu", compute_type="int8", cpu_threads=threads), f"processador ({threads} núcleos)"


def generate(video, status=print, progress=None):
    """Gera o .srt em português ao lado do vídeo. Devolve o caminho.
    progress(fração 0-1): ler o áudio 0-5%, ouvir 5-92%, traduzir 92-100%."""
    video = Path(video)
    out = srt_path(video)
    prog = progress or (lambda _f: None)
    prog(0.0)
    status("Carregando a IA de legendas…")
    model, where = load_model()
    status("Lendo o áudio do filme…")
    audio = decode_audio(video)
    prog(0.05)
    status(f"Ouvindo o filme com a IA ({where})…")
    segments, info = model.transcribe(audio, vad_filter=True, beam_size=5, word_timestamps=True,
                                      condition_on_previous_text=False)
    total = info.duration or 0
    src = info.language
    status(f"Idioma do filme: {src} ({info.language_probability:.0%}); duração {total / 60:.0f} min")
    segs, t0, last = [], time.monotonic(), 0.0
    for s in segments:
        text = s.text.strip()
        if text and not is_garbage(text):
            words = [w for w in (s.words or []) if w.word.strip()]
            start, end = (words[0].start, words[-1].end) if words else (s.start, s.end)   # hora exata da fala
            segs.append((start, end, text))
        if total and time.monotonic() - last > 2:
            last = time.monotonic()
            done = min(1.0, s.end / total)
            eta = (time.monotonic() - t0) / max(done, 1e-6) * (1 - done)
            prog(0.05 + 0.87 * done)
            left = f"faltam ~{eta / 60:.0f} min" if eta >= 90 else "falta menos de 2 min"
            status(f"Ouvindo o filme: {done:.0%} ({left})")
    if not segs:
        raise RuntimeError("não ouvi fala nenhuma no filme")
    if src != TARGET:
        status(f"Traduzindo {len(segs)} falas para o português…")
        prog(0.92)

        def tr_step(d, n):
            prog(0.92 + 0.08 * d / max(n, 1))
            status(f"Traduzindo para o português: {d} de {n} falas")
        texts = _translate_all([t for _a, _b, t in segs], src, tr_step)
    else:
        texts = [t for _a, _b, t in segs]
    tmp = out.with_suffix(".srt.part")
    with open(tmp, "w", encoding="utf-8-sig", newline="\r\n") as f:
        for n, ((a, b, _orig), text) in enumerate(zip(segs, texts), 1):
            # a IA às vezes estica a frase por todo o silêncio seguinte: a legenda fica só o tempo de ler
            read = min(MAX_SHOW, max(MIN_SHOW, 1.0 + len(text) / 15))
            end = min(max(b, a + read), a + MAX_SHOW)
            if n < len(segs):
                end = min(end, segs[n][0] - 0.05)
            f.write(f"{n}\n{_clock(a)} --> {_clock(max(end, a + 0.8))}\n{_wrap(text)}\n\n")
    os.replace(tmp, out)
    log.info("Legenda gerada: %s (%d falas, idioma %s)", out.name, len(segs), src)
    prog(1.0)
    status(f"Pronto! {len(segs)} falas em português.")
    return out


try:
    from PyQt6.QtCore import QObject, pyqtSignal
except ImportError:  # pragma: no cover - só a linha de comando
    QObject = object

    def pyqtSignal(*_a):
        return None


class SubtitleJob(QObject):
    """Gera a legenda numa tarefa e avisa a tela: status(texto) e progress(0-1) durante; finished(srt, erro) no fim."""
    status = pyqtSignal(str)
    progress = pyqtSignal(float)
    finished = pyqtSignal(str, str)

    def __init__(self, video, parent=None):
        super().__init__(parent)
        self.video = str(video)
        self.running = False

    def start(self):
        import threading
        self.running = True

        def work():
            try:
                out = generate(self.video, status=self.status.emit, progress=self.progress.emit)
                self.finished.emit(str(out), "")
            except Exception as e:  # noqa: BLE001
                log.exception("Legenda do arquivo")
                self.finished.emit("", str(e))
            finally:
                self.running = False
        threading.Thread(target=work, name="gerar-legenda", daemon=True).start()


def progress_window(job, title):
    """Janelinha com a barra de progresso da legenda (fica por cima, pode continuar usando o PC)."""
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget

    w = QWidget(None, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
    w.setWindowTitle("Legenda em português")
    w.setMinimumWidth(460)
    lay = QVBoxLayout(w)
    name = QLabel(f"<b>{title}</b>")
    name.setWordWrap(True)
    lay.addWidget(name)
    bar = QProgressBar()
    bar.setRange(0, 1000)
    bar.setFormat("%p%")
    bar.setMinimumHeight(26)
    lay.addWidget(bar)
    text = QLabel("Começando…")
    text.setWordWrap(True)
    lay.addWidget(text)
    close = QPushButton("Fechar")
    close.clicked.connect(w.close)
    close.hide()
    lay.addWidget(close)
    job.status.connect(text.setText)
    job.progress.connect(lambda f: bar.setValue(int(f * 1000)))

    def done(srt, err):
        if err:
            text.setText(f"Não deu para gerar a legenda: {err}")
        else:
            bar.setValue(1000)
            text.setText(text.text() + "\nA legenda já aparece no Pudim e vai junto para a TV.")
        close.show()
        QTimer.singleShot(20000, w.close)
    job.finished.connect(done)
    w.show()
    return w


def _say(msg):
    if sys.stdout is not None:   # sem console (pythonw): só a janela mostra o andamento
        print(time.strftime("%H:%M:%S"), msg, flush=True)


if __name__ == "__main__":
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    if "--janela" in sys.argv:   # com a barra de progresso
        from PyQt6.QtWidgets import QApplication
        app = QApplication(sys.argv)
        video = next(a for a in sys.argv[1:] if a != "--janela")
        job = SubtitleJob(video)
        win = progress_window(job, Path(video).stem.replace(".", " "))
        job.status.connect(_say)
        job.finished.connect(lambda *_a: QApplication.instance().setQuitOnLastWindowClosed(True))
        job.start()
        sys.exit(app.exec())
    generate(sys.argv[1], status=_say)
