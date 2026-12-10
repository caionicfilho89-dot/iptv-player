"""'Chegaram agora': filmes e séries que entraram há pouco na assinatura.

A lista M3U (get.php) não diz quando cada item entrou; a API Xtream da mesma conta diz (filmes: "added";
séries: "last_modified", que muda quando sai episódio novo). Aqui só se baixa essa data, 1× por dia, e
os itens são achados no catálogo: filme pelo número no link, série pelo nome."""
import json
import re
import threading
import time
import urllib.parse

from . import catalog as cat
from . import xtream
from .log import log
from .paths import CACHE

DAYS = 30           # o que entrou nestes últimos dias
REFRESH = 86400     # datas conferidas de novo depois de 1 dia
FILE = CACHE / "chegaram_agora.json"
_MOVIE_ID_RE = re.compile(r"/movie/[^/]+/[^/]+/(\d+)\.")


def account_url(list_url):
    """Link get.php de uma assinatura -> player_api.php da mesma conta (ou o próprio, se já for), ou None."""
    if xtream.is_api_url(list_url):
        return list_url
    p = urllib.parse.urlsplit(list_url)
    if not p.path.endswith("/get.php"):
        return None
    q = urllib.parse.parse_qs(p.query)
    if "username" not in q or "password" not in q:
        return None
    return xtream.api_url(list_url, q["username"][0], q["password"][0])


def series_key(name):
    """Nome da série sem ano/marcas, igual para a API e para o título do catálogo."""
    return cat.catalog_fold(cat.display_title(name))


class Arrivals:
    def __init__(self):
        self.movies, self.series, self.fetched = {}, {}, 0
        self._busy = False
        self._built_for, self._items = None, []
        try:
            d = json.loads(FILE.read_text(encoding="utf-8"))
            self.movies, self.series, self.fetched = d["movies"], d["series"], d["t"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def due(self):
        return time.time() - self.fetched > REFRESH

    def refresh(self, list_urls, done):
        """Baixa as datas numa tarefa; done() é chamado (na tarefa) quando houver novidade."""
        accounts = [a for a in (account_url(u) for u in list_urls) if a]
        if self._busy or not accounts:
            return
        self._busy = True

        def work():
            cutoff = time.time() - DAYS * 86400
            movies, series = {}, {}
            try:
                for acc in accounts:
                    for s in xtream._items(acc, "get_vod_streams", "filmes"):
                        t = xtream._num(s.get("added"))
                        if t >= cutoff and s.get("stream_id") is not None:
                            movies[str(s["stream_id"])] = t
                    for s in xtream._items(acc, "get_series", "séries"):
                        t = xtream._num(s.get("last_modified")) or xtream._num(s.get("added"))
                        k = series_key(str(s.get("name") or ""))
                        if t >= cutoff and k:
                            series[k] = max(t, series.get(k, 0))
            except xtream.XtreamError as e:
                log.warning("Chegaram agora: não deu para conferir as datas: %s", e)
                self._busy = False
                return
            self.movies, self.series, self.fetched = movies, series, time.time()
            self._built_for = None
            try:
                FILE.write_text(json.dumps({"t": self.fetched, "movies": movies, "series": series}), encoding="utf-8")
            except OSError:
                pass
            log.info("Chegaram agora: %d filmes e %d séries nos últimos %d dias", len(movies), len(series), DAYS)
            self._busy = False
            done()
        threading.Thread(target=work, daemon=True, name="chegaram-agora").start()

    def items(self, catalog):
        """Filmes (Channel) e séries (CatalogNode) do catálogo que chegaram há pouco, os mais novos primeiro."""
        if catalog is None:
            return []
        if self._built_for is catalog:
            return self._items
        cutoff = time.time() - DAYS * 86400
        found, seen = [], set()
        if self.movies:
            for c in catalog.channels:
                m = _MOVIE_ID_RE.search(c.url)
                t = self.movies.get(m.group(1), 0) if m else 0
                if t >= cutoff:
                    key = ("m", series_key(c.name))   # mesmo filme dublado e legendado: aparece uma vez
                    if key not in seen:
                        seen.add(key)
                        found.append((t, c))
        if self.series:
            for path, node in catalog.nodes.items():
                if len(path) == 3 and path[0] == cat.SERIES:
                    t = self.series.get(series_key(path[2]), 0)
                    key = ("s", series_key(path[2]))
                    if t >= cutoff and key not in seen:
                        seen.add(key)
                        found.append((t, node))
        found.sort(key=lambda x: -x[0])
        self._built_for, self._items = catalog, [e for _t, e in found]
        return self._items
