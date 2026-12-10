"""Itens da lista que são páginas de site (Apple TV, Prime Video, JustWatch…), não vídeo:
o player não toca, então abrem no navegador."""
import re
from urllib.parse import urlsplit

# sites de streaming/loja que só tocam dentro do próprio site ou app
WEB_HOSTS = (
    "tv.apple.com", "primevideo.com", "amazon.com", "amazon.com.br", "justwatch.com",
    "watch.plex.tv", "app.plex.tv", "netflix.com", "disneyplus.com", "max.com", "hbomax.com",
    "globoplay.globo.com", "paramountplus.com", "play.google.com", "filmow.com",
    "adorocinema.com", "imdb.com", "pluto.tv", "tubitv.com", "crunchyroll.com",
)
_MEDIA_EXT = re.compile(r"\.(m3u8?|mpd|ts|mp4|mkv|avi|mov|webm|flv|mp3|aac)$", re.IGNORECASE)


def is_web_page(url):
    """True para link de página de site (abre no navegador) em vez de vídeo."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return False
    parts = urlsplit(url)
    if _MEDIA_EXT.search(parts.path or ""):
        return False
    host = (parts.hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in WEB_HOSTS)
