"""Download terminou (o qBittorrent chama este programa): os vídeos entram em Filmes › Meus filmes do Pudim
(ou Séries, se o nome tiver S01E02) e ganham legenda em português, com a janelinha de progresso.

O qBittorrent chama:  pythonw ao_terminar_download.py "%F"   (%F = arquivo ou pasta do download)
"""
import re
import sys
import time
from pathlib import Path

from .paths import DATA_DIR
from .sources import EXTRAS_DIR

LIST_FILE = EXTRAS_DIR / "Meus filmes.m3u"
LOG_FILE = DATA_DIR / "downloads_automaticos.log"
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".webm"}
MIN_SIZE = 50 * 1024 * 1024        # menos que isso é amostra/trailer
EPISODE_RE = re.compile(r"\bS(\d{1,2})\s*E(\d{1,3})\b", re.I)
YEAR_RE = re.compile(r"\b(19[2-9]\d|20[0-4]\d)\b")
JUNK_RE = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|hdr|web[- ]?dl|webrip|bluray|brrip|bdrip|dvdrip|hdtv|"
                     r"x264|x265|h\.?264|h\.?265|hevc|aac\d?(\.\d)?|ac3|dts|ddp?\d?(\.\d)?|proper|repack|"
                     r"extended|unrated|remastered|dual|dublado|legendado|nacional)\b.*$", re.I)


def say(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stdout is not None:
        print(line, flush=True)


def videos_in(path):
    """Vídeos do download (o arquivo, ou os da pasta), sem amostras."""
    p = Path(path)
    files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file()) if p.is_dir() else []
    out = []
    for f in files:
        if f.suffix.lower() not in VIDEO_EXT or "sample" in f.stem.lower():
            continue
        try:
            if f.stat().st_size < MIN_SIZE:
                continue
        except OSError:
            continue
        out.append(f)
    return out


def nice_name(stem):
    """"Club.Dread.2004.720p.WEB-DL" -> ("Club Dread (2004)", None); "The.Office.S02E05.720p" -> ("The Office S02E05", ...)."""
    t = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", stem)
    t = re.sub(r"[._]+", " ", t)
    ep = EPISODE_RE.search(t)
    if ep:
        show = JUNK_RE.sub("", t[:ep.start()]).strip(" -")
        show = YEAR_RE.sub("", show).strip(" -()") or "Série"
        return f"{show} S{int(ep.group(1)):02d}E{int(ep.group(2)):02d}", True
    # o ano é o último antes da qualidade (720p…); um ano no começo é parte do título ("2001 Uma Odisseia…"),
    # e "Blade Runner 2049 2017" é o filme de 2017
    clean = JUNK_RE.sub("", t)
    years = [m for m in YEAR_RE.finditer(clean) if m.start() > 0]
    year = years[-1] if years else None
    title = clean[:year.start()] if year else clean
    title = re.sub(r"\s+", " ", title).strip(" -(")
    title = title or stem
    if title.islower():
        title = title.title()
    return (f"{title} ({year.group(1)})" if year else title), False


def add_to_list(video):
    """Põe o vídeo na lista (se ainda não estiver). Devolve o nome que ficou."""
    EXTRAS_DIR.mkdir(exist_ok=True)
    text = LIST_FILE.read_text(encoding="utf-8") if LIST_FILE.exists() else "#EXTM3U\n"
    url = str(video)
    if url in text.splitlines():
        return None
    name, episode = nice_name(video.stem)
    group = "Series | Meus downloads" if episode else "Filmes | Meus filmes"
    if not text.endswith("\n"):
        text += "\n"
    text += f'#EXTINF:-1 group-title="{group}",{name}\n{url}\n'
    tmp = LIST_FILE.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(LIST_FILE)
    return name


def main(path):
    say(f"Download terminou: {path}")
    vids = videos_in(path)
    if not vids:
        say("  nenhum vídeo (ou só amostras): nada a fazer")
        return 0
    added = []
    for v in vids:
        name = add_to_list(v)
        say(f"  {'na lista do Pudim: ' + name if name else 'já estava na lista: ' + v.name}")
        added.append((v, name or v.stem))
    todo = [(v, n) for v, n in added if not v.with_suffix(".srt").exists()]
    if not todo:
        return 0
    # legenda, um vídeo por vez, com a janelinha
    from PyQt6.QtWidgets import QApplication

    from .subgen import SubtitleJob, progress_window
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    queue = list(todo)
    keep = []

    def next_one():
        if not queue:
            app.quit()
            return
        video, name = queue.pop(0)
        title = name + (f"  ({len(todo) - len(queue)} de {len(todo)})" if len(todo) > 1 else "")
        job = SubtitleJob(video)
        keep.append((job, progress_window(job, title)))
        job.finished.connect(lambda srt, err, n=name: (say(f"  legenda de {n}: {'pronta' if srt else 'erro: ' + err}"),
                                                        next_one()))
        job.start()
    next_one()
    app.exec()
    time.sleep(1)
    return 0
