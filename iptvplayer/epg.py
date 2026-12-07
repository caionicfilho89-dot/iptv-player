"""Guia de programação (XMLTV), baixado e lido em segundo plano."""
import calendar
import gzip
import lzma
import hashlib
import re
import threading
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

from PyQt6.QtCore import QObject, pyqtSignal

from .log import log
from .m3u import is_brazilian
from .paths import EPG_CACHE

MAX_AGE = 12 * 3600          # baixa o guia de novo a cada 12h
KEEP_BEFORE, KEEP_AFTER = 3 * 3600, 36 * 3600
TIMEOUT = 180                # o xmltv.php das operadoras demora para começar a responder

# guia de cada país (epgshare01, atualizado todo dia): entra quando a lista da operadora tem canais dele
EPGSHARE = "https://epgshare01.online/epgshare01/epg_ripper_"
COUNTRY_GUIDES = {
    "br": ("BR1", "BR2"), "pt": ("PT1",), "us": ("US2",), "gb": ("UK1",), "ie": ("IE1",), "ca": ("CA2",),
    "de": ("DE1",), "at": ("AT1",), "ch": ("CH1",), "fr": ("FR1",), "be": ("BE2",), "nl": ("NL1",),
    "es": ("ES1",), "it": ("IT1",), "tr": ("TR1", "TR3"), "za": ("ZA1",), "au": ("AU1",), "nz": ("NZ1",),
    "il": ("IL1",), "ar": ("AR1",), "mx": ("MX1",), "cl": ("CL1",), "co": ("CO1",), "uy": ("UY1",),
    "pe": ("PE1",), "ec": ("EC1",), "pl": ("PL1",), "gr": ("GR1",), "ro": ("RO1",), "in": ("IN1",),
    "ae": ("AE1",), "jp": ("JP1",), "kr": ("KR1",), "se": ("SE1",), "no": ("NO1",), "dk": ("DK1",),
    "fi": ("FI1",),
}
MIN_CHANNELS = 5             # país com menos canais que isso na lista não vale o download do guia


def norm(name):
    """Normaliza nome de canal para comparar lista x guia ("São Paulo/SP  Globo HD" -> "globo")."""
    if "  " in name and "/" in name.split("  ")[0]:
        name = name.split("  ", 1)[1]
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\[.*?\]|\(.*?\)", " ", s)
    s = re.sub(r"\b(hd|fhd|uhd|sd|4k|h265|tv|canal|channel|brasil|brazil)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


_GUIDE_CC_RE = re.compile(r"\.([a-z]{2})$", re.I)         # "DAZN.1.pt" -> pt
_LIST_CC_RE = re.compile(r"^\s*\[([a-z]{2,3})\]", re.I)    # "[FR] DAZN 1" -> fr
_CC_ALIASES = {"usa": "us", "uk": "gb", "eua": "us", "bra": "br", "arg": "ar", "ger": "de", "deu": "de",
               "fra": "fr", "esp": "es", "ita": "it", "can": "ca", "aus": "au", "por": "pt", "tur": "tr",
               "mex": "mx"}
# grupo "Canais | França" -> fr (listas que separam os canais por país)
_COUNTRY_WORDS = {"portugal": "pt", "franca": "fr", "estados unidos": "us", "eua": "us", "usa": "us",
                  "africa do sul": "za", "espanha": "es", "italia": "it", "alemanha": "de", "reino unido": "gb",
                  "inglaterra": "gb", "argentina": "ar", "mexico": "mx", "chile": "cl", "colombia": "co",
                  "uruguai": "uy", "paraguai": "py", "peru": "pe", "canada": "ca", "holanda": "nl", "belgica": "be",
                  "turquia": "tr", "india": "in", "japao": "jp", "polonia": "pl", "grecia": "gr", "arabe": "ae",
                  "brasil": "br", "israel": "il", "australia": "au", "bolivia": "bo", "irlanda": "ie",
                  "suica": "ch", "austria": "at", "suecia": "se", "noruega": "no", "dinamarca": "dk"}


def guide_country(cid):
    """País pelo id do canal no guia ("DAZN.1.pt" -> "pt", "BBC.One.uk" -> "gb"), ou ""."""
    m = _GUIDE_CC_RE.search(cid or "")
    cc = m.group(1).lower() if m else ""
    return _CC_ALIASES.get(cc, cc)


def channel_country(ch):
    """País do canal da lista (tvg-country, "[FR] ..." no id/nome ou o grupo "Canais | França"), ou ""."""
    if ch.country:
        return ch.country.lower()
    for text in (ch.tvg_id, ch.name):
        m = _LIST_CC_RE.match(text or "")
        if m:
            cc = m.group(1).lower()
            return _CC_ALIASES.get(cc, cc[:2])
    for part in (ch.group or "").split("|")[1:]:
        w = unicodedata.normalize("NFKD", part).encode("ascii", "ignore").decode().lower().strip()
        if w in _COUNTRY_WORDS:
            return _COUNTRY_WORDS[w]
    return ""


def _redact(url):
    """Link do guia sem usuário e senha, para o registro."""
    return re.sub(r"((?:username|password)=)[^&]+", r"\1***", url)


def live_channels(channels):
    """Só os canais ao vivo (tira filmes e séries das listas de operadora)."""
    return [c for c in channels if not c.kind and "/movie/" not in c.url and "/series/" not in c.url]


def country_guides(channels):
    """Guias por país para os canais ao vivo de uma lista (os países com MIN_CHANNELS canais ou mais)."""
    count = {}
    for ch in live_channels(channels):
        cc = channel_country(ch) or ("br" if is_brazilian(ch) or (ch.group or "").lower().startswith("canais")
                                     else "")
        if cc:
            count[cc] = count.get(cc, 0) + 1
    urls = []
    for cc, n in sorted(count.items(), key=lambda kv: -kv[1]):
        if n >= MIN_CHANNELS:
            urls += [f"{EPGSHARE}{f}.xml.gz" for f in COUNTRY_GUIDES.get(cc, ())]
    return urls


def wanted(channels):
    """Ids e nomes (normalizados) dos canais ao vivo: guias grandes só guardam a programação destes."""
    ids, names = set(), set()
    for ch in live_channels(channels):
        if ch.tvg_id:
            ids.add(ch.tvg_id.split("@")[0].lower())
        n = norm(ch.name)
        if n:
            names.add(n)
    return ids, names


def parse_time(s):
    s = (s or "").strip()
    try:
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    tz = s[14:].strip()
    if re.fullmatch(r"[+-]\d{4}", tz):
        off = (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60) * (1 if tz[0] == "+" else -1)
        return calendar.timegm(dt.timetuple()) - off
    return time.mktime(dt.timetuple())


class Guide:
    def __init__(self):
        self.progs = {}   # id do canal no guia -> [(início, fim, título, descrição)]
        self.ids = {}     # id normalizado -> id
        self.names = {}   # nome normalizado -> id
        self.name_ids = {}  # nome normalizado -> todos os ids com esse nome (durante a leitura)


class EpgManager(QObject):
    updated = pyqtSignal()
    status = pyqtSignal(str)
    _loaded = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.guide = Guide()
        self._match = {}
        self._busy = False
        self._pending = None
        self._loaded.connect(self._on_loaded)

    # ------------------------------------------------------------ consulta
    def _channel_key(self, ch):
        if ch.url in self._match:
            return self._match[ch.url]
        g, key = self.guide, None
        if ch.tvg_id:
            key = g.ids.get(ch.tvg_id.split("@")[0].lower())
        if not key:
            n = norm(ch.name)
            if n:
                # pelo nome, só vale guia do mesmo país: o "DAZN 1" de Portugal não é o DAZN 1 do Brasil,
                # e "SPORT TV+" (pt) e "Canal+ Sport" (fr) viram o mesmo nome depois de normalizar
                cc = channel_country(ch)
                # sem país marcado: "Canais | DAZN" (listas que só marcam os estrangeiros) ou nome/grupo do Brasil
                if not cc and ((ch.group or "").lower().startswith("canais") or is_brazilian(ch)):
                    cc = "br"
                ids = g.name_ids.get(n) or ([g.names[n]] if n in g.names else [])
                ok = [i for i in ids if not cc or not guide_country(i) or guide_country(i) == cc]
                key = next((i for i in ok if g.progs.get(i)), ok[0] if ok else None)
        self._match[ch.url] = key
        return key

    def schedule(self, ch):
        key = self._channel_key(ch)
        return self.guide.progs.get(key, []) if key else []

    def now_next(self, ch, now=None):
        now = now or time.time()
        cur = nxt = None
        for p in self.schedule(ch):
            if p[0] <= now < p[1]:
                cur = p
            elif p[0] >= now:
                nxt = p
                break
        return cur, nxt

    def has_data(self):
        return bool(self.guide.progs)

    # ------------------------------------------------------------ carga
    def load(self, urls, force=False, filtered=(), want=None):
        """filtered: guias grandes (operadora, países) dos quais só fica a programação dos canais em want."""
        urls = [u for u in dict.fromkeys(urls) if u]
        if self._busy:
            self._pending = (urls, force, filtered, want)
            return
        if not urls:
            self._on_loaded(Guide())
            return
        self._busy = True
        self.status.emit("Carregando guia de programação…")
        threading.Thread(target=self._worker, args=(urls, force, set(filtered), want), daemon=True).start()

    def _worker(self, urls, force, filtered=frozenset(), want=None):
        g = Guide()
        now = time.time()
        t0 = time.time()
        for url in urls:
            path = EPG_CACHE / (hashlib.md5(url.encode()).hexdigest() + ".xml")
            try:
                if force or not path.exists() or now - path.stat().st_mtime > MAX_AGE:
                    try:
                        req = urllib.request.Request(url, headers={"User-Agent": "IPTV-Player"})
                        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                            data = r.read()
                        if not data.strip():
                            raise ValueError("guia vazio")
                        tmp = path.with_suffix(".part")
                        tmp.write_bytes(data)
                        tmp.replace(path)
                    except Exception as e:  # sem internet ou servidor fora: usa a cópia antiga, se tiver
                        log.warning("Guia não baixou (%s): %s", _redact(url), e)
                        if not path.exists():
                            continue
                before = len(g.progs)
                self._parse(path, g, now, want if url in filtered else None)
                log.info("Guia %s: %d canais com programação", _redact(url), len(g.progs) - before)
            except Exception as e:  # guia é opcional: qualquer falha só deixa este guia de fora
                log.warning("Guia com defeito (%s): %s", _redact(url), e)
                continue
        for lst in g.progs.values():
            lst.sort()
        # o mesmo nome pode aparecer em vários canais do guia: fica com o que tem programação
        for n, ids in g.name_ids.items():
            g.names[n] = next((i for i in ids if g.progs.get(i)), ids[0])
        # name_ids fica: com o mesmo nome em países diferentes, a busca escolhe o do país do canal
        log.info("Guia pronto: %d canais com programação em %.1f s", len(g.progs), time.time() - t0)
        self._loaded.emit(g)

    @staticmethod
    def _parse(path, g, now, want=None):
        with open(path, "rb") as f:
            magic = f.read(6)
        if magic[:2] == b"\x1f\x8b":
            stream = gzip.open(path)
        elif magic == b"\xfd7zXZ\x00":  # .xz (guia da M3UPT)
            stream = lzma.open(path)
        else:
            stream = open(path, "rb")
        keep = set()  # com want: canais do guia que existem na lista (o resto é ignorado)
        with stream:
            for _, el in ET.iterparse(stream):
                if el.tag == "channel":
                    cid = el.get("id") or ""
                    key = cid.split("@")[0].lower()
                    names = [n for n in (norm(dn.text or "") for dn in el.findall("display-name")) if n]
                    if want is not None and key not in want[0] and not any(n in want[1] for n in names):
                        el.clear()
                        continue
                    keep.add(cid)
                    g.ids.setdefault(key, cid)
                    for n in names:
                        if cid not in g.name_ids.setdefault(n, []):
                            g.name_ids[n].append(cid)
                    el.clear()
                elif el.tag == "programme":
                    if want is not None and el.get("channel") not in keep:
                        el.clear()
                        continue
                    start, stop = parse_time(el.get("start")), parse_time(el.get("stop"))
                    if start and stop and stop > now - KEEP_BEFORE and start < now + KEEP_AFTER:
                        desc = (el.findtext("desc") or "").strip()
                        g.progs.setdefault(el.get("channel"), []).append(
                            (start, stop, (el.findtext("title") or "").strip(), desc[:400]))
                    el.clear()

    def _on_loaded(self, g):
        self.guide = g
        self._match = {}
        self._busy = False
        n = len(g.progs)
        self.status.emit(f"Guia: {n} canais com programação" if n else "")
        self.updated.emit()
        if self._pending:
            args = self._pending
            self._pending = None
            self.load(*args)
