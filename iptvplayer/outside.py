"""Quando a busca não acha o título no Pudim: onde assistir oficialmente (JustWatch) e filmes liberados
(domínio público) do Internet Archive, que tocam no próprio Pudim e vão para a TV.

Só coleções do Internet Archive que reúnem filmes em domínio público ou liberados pelos donos — nada de
vídeos enviados por qualquer pessoa ("community video")."""
import json
import threading
import urllib.parse
import urllib.request

from PyQt6.QtCore import QObject, pyqtSignal

from .log import log

UA = "Mozilla/5.0 (Pudim)"
TIMEOUT = 15
ROWS = 6
FREE_COLLECTIONS = ("feature_films", "Film_Noir", "SciFi_Horror", "silent_films", "comedy_films",
                    "classic_tv", "classic_cartoons", "film_chest_vintage_cartoons", "moviesandfilms")
VIDEO_EXT = (".mp4", ".m4v", ".mkv", ".avi", ".ogv", ".mpeg", ".mpg")


def justwatch_url(query):
    return "https://www.justwatch.com/br/busca?q=" + urllib.parse.quote(query.strip())


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def archive_search(query):
    """[(identificador, título, ano)] de filmes liberados com esse nome, os mais baixados primeiro."""
    words = " ".join(w for w in query.replace('"', " ").split() if w)
    if not words:
        return []
    q = f"title:({words}) AND mediatype:movies AND collection:({' OR '.join(FREE_COLLECTIONS)})"
    params = urllib.parse.urlencode([("q", q), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "year"),
                                     ("rows", ROWS), ("sort[]", "downloads desc"), ("output", "json")])
    data = _get_json("https://archive.org/advancedsearch.php?" + params)
    out = []
    for d in data.get("response", {}).get("docs", []):
        if d.get("identifier") and d.get("title"):
            out.append((d["identifier"], str(d["title"]), str(d.get("year") or "")))
    return out


def archive_video(identifier):
    """Link do melhor arquivo de vídeo do item (mp4 primeiro: é o que a TV toca melhor), ou ""."""
    data = _get_json("https://archive.org/metadata/" + urllib.parse.quote(identifier))
    files = [f for f in data.get("files", []) if str(f.get("name", "")).lower().endswith(VIDEO_EXT)]
    if not files:
        return ""

    def rank(f):
        name = f["name"].lower()
        mp4 = name.endswith((".mp4", ".m4v"))
        return (mp4, "h.264" in str(f.get("format", "")).lower(), int(f.get("size") or 0))
    best = max(files, key=rank)
    return f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(best['name'])}"


class OutsideLookup(QObject):
    """Procura em segundo plano; responde por found(token, resultados) só para a busca mais recente."""
    found = pyqtSignal(int, list)
    video = pyqtSignal(str, str, str)   # identificador, título, link ("" se não achou)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.token = 0

    def search(self, query):
        self.token += 1
        token = self.token

        def work():
            try:
                res = archive_search(query)
            except Exception as e:  # noqa: BLE001 - sem internet / site fora: só não mostra nada
                log.info("Internet Archive: busca falhou (%s)", e)
                res = []
            self.found.emit(token, res)
        threading.Thread(target=work, name="busca-fora", daemon=True).start()
        return token

    def cancel(self):
        self.token += 1

    def resolve(self, identifier, title):
        def work():
            try:
                url = archive_video(identifier)
            except Exception as e:  # noqa: BLE001
                log.info("Internet Archive: não achei o vídeo de %s (%s)", identifier, e)
                url = ""
            self.video.emit(identifier, title, url)
        threading.Thread(target=work, name="busca-fora-video", daemon=True).start()
