"""Capa e sinopse dos filmes baixados (Filmes › Meus filmes), sem precisar de chave de API.

Acha o filme no Wikidata pelo nome e pelo ano, pega diretor, elenco, gênero e duração de lá, a sinopse
da Wikipédia em português (ou a inglesa, traduzida) e a capa do artigo, que fica salva em minha_lista/capas.
O resultado vai para minha_lista/info.json, que o Pudim lê (metadata.MetaService._local_info), e o item
da lista ganha o nome em português e a capa."""
import difflib
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import REPO
from .sources import EXTRAS_DIR

LIST_FILE = EXTRAS_DIR / "Meus filmes.m3u"
INFO_FILE = EXTRAS_DIR / "info.json"
COVERS = EXTRAS_DIR / "capas"
# a Wikimedia pede um nome de programa com contato; sem isso responde 429/403
UA = f"PudimPlayer/1.0 (https://github.com/{REPO}; capas dos filmes baixados)"
FILM_TYPES = {"Q11424", "Q24862", "Q506240", "Q202866", "Q1054574", "Q17123180"}  # filme, curta, telefilme, animação…
PLOT_HEADINGS = ("sinopse", "enredo", "trama", "premissa", "resumo", "argumento", "história", "plot", "premise",
                 "synopsis")
PLOT_MAX = 1100
RETRY_AFTER = 7 * 86400   # filme que não foi achado: procura de novo depois de uma semana
EXTINF_RE = re.compile(r'^#EXTINF:[^,]*,(.*)$')
TITLE_YEAR_RE = re.compile(r"^(.*?)\s*\((?:[^()]*,\s*)?((?:19|20)\d\d)\)\s*$")


def _get(url, params=None, raw=False):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for wait in (0, 5, 20):
        time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
            return data if raw else json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                raise
    raise RuntimeError("Wikimedia ocupada (429)")


def _wd(**params):
    return _get("https://www.wikidata.org/w/api.php", {"format": "json", **params})


def _wiki(lang, **params):
    return _get(f"https://{lang}.wikipedia.org/w/api.php", {"format": "json", "formatversion": 2, **params})


def _year_of(claims, prop="P577"):
    for c in claims.get(prop, []):
        t = (((c.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}).get("time", "")
        m = re.match(r"[+-](\d{4})", t)
        if m:
            return int(m.group(1))
    return None


def _ids(claims, prop):
    out = []
    for c in claims.get(prop, []):
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("id"):
            out.append(v["id"])
    return out


def _norm(text):
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text)).strip()


def _similar(a, b):
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def find_film(title, year=None):
    """Item do Wikidata do filme (entidade completa), ou None."""
    ids = []
    # busca no texto só entre filmes (acha "Evolution" de 2015 no meio de mil "Evolution" e ignora a pontuação)
    words = re.sub(r"[^\w\s']", " ", title).strip()
    res = _wd(action="query", list="search", srsearch=f"{words} haswbstatement:P31=Q11424", srlimit=20)
    ids += [r["title"] for r in res.get("query", {}).get("search", [])]
    for lang in ("en", "pt"):
        res = _wd(action="wbsearchentities", search=title, language=lang, type="item", limit=10)
        ids += [r["id"] for r in res.get("search", []) if r["id"] not in ids]
    if not ids:
        return None
    ids = list(dict.fromkeys(ids))[:50]
    ents = _wd(action="wbgetentities", ids="|".join(ids), props="claims|sitelinks|labels",
               languages="pt-br|pt|en").get("entities", {})
    best = None
    want = _norm(title)
    for qid in ids:
        e = ents.get(qid) or {}
        claims = e.get("claims", {})
        if not FILM_TYPES & set(_ids(claims, "P31")):
            continue
        names = [v.get("value", "") for v in e.get("labels", {}).values()]
        names += [re.sub(r"\s*\([^)]*\)\s*$", "", s.get("title", "")) for s in e.get("sitelinks", {}).values()]
        if not any(_similar(want, _norm(n)) for n in names if n):
            continue   # a busca no texto também devolve filmes que só citam essas palavras
        y = _year_of(claims)
        if year and y and abs(y - year) > 1:
            continue
        score = (2 if year and y == year else 1 if year and y else 0) + (1 if "ptwiki" in e.get("sitelinks", {}) else 0)
        if best is None or score > best[0]:
            best = (score, e)
    return best[1] if best else None


def _labels(ids):
    if not ids:
        return {}
    ents = _wd(action="wbgetentities", ids="|".join(ids[:50]), props="labels", languages="pt-br|pt|en")
    out = {}
    for qid, e in ents.get("entities", {}).items():
        lb = e.get("labels", {})
        name = (lb.get("pt-br") or lb.get("pt") or lb.get("en") or {}).get("value")
        if name:
            out[qid] = name
    return out


def _duration(claims):
    for c in claims.get("P2047", []):
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}
        unit = v.get("unit", "").rsplit("/", 1)[-1]
        per = {"Q7727": 1, "Q11574": 1 / 60, "Q25235": 60}.get(unit, 1)   # minuto, segundo, hora
        try:
            minutes = int(round(float(v.get("amount", "0")) * per))
        except ValueError:
            continue
        if minutes > 0:
            return f"{minutes // 60:02d}:{minutes % 60:02d}:00"
    return ""


def _plot(lang, page):
    """Começo da seção de sinopse do artigo (sem chegar no fim do filme), ou a introdução."""
    text = (_wiki(lang, action="query", prop="extracts", explaintext=1, exsectionformat="wiki", redirects=1,
                  titles=page).get("query", {}).get("pages") or [{}])[0].get("extract", "")
    parts = re.split(r"\n==+\s*(.*?)\s*==+\n", text)
    body = ""
    for i in range(1, len(parts) - 1, 2):
        if parts[i].strip().lower() in PLOT_HEADINGS:
            body = parts[i + 1]
            break
    if not body:
        body = parts[0]
    paras = [p.strip() for p in body.split("\n") if len(p.strip()) > 40]
    out = ""
    for p in paras:
        if out and len(out) + len(p) > PLOT_MAX:
            break
        out = (out + "\n\n" + p).strip()
    if len(out) > PLOT_MAX:   # um parágrafo só e enorme: corta numa frase
        cut = out[:PLOT_MAX]
        out = cut[:cut.rfind(". ") + 1] or cut
    return out


def _poster(lang, page, slug):
    """Baixa a imagem principal do artigo (o cartaz) para minha_lista/capas; devolve o caminho ou ""."""
    # pilicense=any: o cartaz é imagem "não livre" e sem isso a API não devolve
    pages = _wiki(lang, action="query", prop="pageimages", piprop="original|thumbnail", pithumbsize=500,
                  pilicense="any", redirects=1, titles=page).get("query", {}).get("pages") or [{}]
    img = (pages[0].get("thumbnail") or pages[0].get("original") or {}).get("source", "")
    if not img:
        return ""
    ext = Path(urllib.parse.urlsplit(img).path).suffix.lower() or ".jpg"
    COVERS.mkdir(parents=True, exist_ok=True)
    dest = COVERS / f"{slug}{ext}"
    dest.write_bytes(_get(img, raw=True))
    return str(dest)


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:60] or "filme"


def _pt_title(entity):
    page = entity.get("sitelinks", {}).get("ptwiki", {}).get("title", "")
    if page:
        return re.sub(r"\s*\((filme|telefilme)[^)]*\)\s*$", "", page).strip()
    lb = entity.get("labels", {})
    return (lb.get("pt-br") or lb.get("pt") or lb.get("en") or {}).get("value", "")


def lookup(title, year=None, log=print):
    """{name, plot, genre, director, cast, year, duration, cover} do filme, ou None se não achar."""
    e = find_film(title, year)
    if not e:
        log(f"  capa/sinopse: não achei \"{title}\" no Wikidata")
        return None
    claims = e.get("claims", {})
    directors, cast, genres = _ids(claims, "P57")[:2], _ids(claims, "P161")[:6], _ids(claims, "P136")[:3]
    names = _labels(directors + cast + genres)
    y = _year_of(claims) or year
    site = e.get("sitelinks", {})
    lang, page = ("pt", site["ptwiki"]["title"]) if "ptwiki" in site else ("en", site.get("enwiki", {}).get("title"))
    plot, cover = "", ""
    if page:
        try:
            plot = _plot(lang, page)
        except Exception as exc:  # noqa: BLE001
            log(f"  sinopse: {exc}")
        if plot and lang != "pt":
            try:
                from .captions import translate
                plot = translate(plot, "en", "pt") or plot
            except Exception:  # noqa: BLE001 - sem tradutor fica em inglês mesmo
                pass
        # o cartaz costuma estar só na Wikipédia inglesa (imagem não livre)
        for lg, pg in (("en", site.get("enwiki", {}).get("title")), (lang, page)):
            if pg and not cover:
                try:
                    cover = _poster(lg, pg, _slug(f"{title} {y or ''}"))
                except Exception as exc:  # noqa: BLE001
                    log(f"  capa: {exc}")
    pt = _pt_title(e) or title
    return {
        "name": f"{pt} ({y})" if y else pt,
        "plot": plot,
        "genre": ", ".join(names[g] for g in genres if g in names).capitalize(),
        "director": ", ".join(names[d] for d in directors if d in names),
        "cast": ", ".join(names[c] for c in cast if c in names),
        "year": str(y or ""),
        "duration": _duration(claims),
        "cover": Path(cover).as_uri() if cover else "",
    }


def _split(name):
    m = TITLE_YEAR_RE.match(name)
    return (m.group(1).strip(), int(m.group(2))) if m else (name.strip(), None)


def _load_info():
    try:
        return json.loads(INFO_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def fill_missing(log=print, only=None, force=False):
    """Completa capa e sinopse dos filmes de Meus filmes que ainda não têm (only = só estes links;
    force = procura de novo também os que não foram achados há pouco)."""
    if not LIST_FILE.exists():
        return 0
    info = _load_info()
    lines = LIST_FILE.read_text(encoding="utf-8").splitlines()
    done, changed = 0, False
    for i, line in enumerate(lines[:-1]):
        m = EXTINF_RE.match(line)
        # o link é a próxima linha que não é opção (#EXTVLCOPT:audio-language=eng…)
        url = next((x.strip() for x in lines[i + 1:] if x.strip() and not x.startswith("#EXTVLCOPT")), "")
        if (not m or 'group-title="Filmes' not in line or "Adulto" in line or url.startswith("#")
                or (only and url not in only)):
            continue
        have = info.get(url) or {}
        if have.get("plot") and str(have.get("cover", "")).startswith("file:"):
            continue
        if not force and time.time() - have.get("tried", 0) < RETRY_AFTER:
            continue
        title, year = _split(m.group(1))
        # nome em português que não está no Wikidata ("Joe Sujo 2: …"): tenta o nome original do arquivo
        tries = [(title, year)]
        if not url.lower().startswith(("http://", "https://")):
            from .autoadd import nice_name
            alt = _split(nice_name(Path(url).stem)[0])
            if alt[0].lower() != title.lower():
                tries.append(alt)
        got = None
        try:
            for t, y in tries:
                got = lookup(t, y or year, log=log)
                if got:
                    break
        except Exception as exc:  # noqa: BLE001 - sem internet: tenta de novo no próximo download
            log(f"  capa/sinopse de {m.group(1)}: {exc}")
            continue
        if not got:
            info[url] = have | {"tried": int(time.time())}   # não acha: só procura de novo daqui a uns dias
            changed = True
            continue
        name = got.pop("name")
        entry = {k: v for k, v in got.items() if v} | {k: v for k, v in have.items() if v and k != "cover"}
        entry["cover"] = got["cover"] or have.get("cover", "")
        info[url] = entry
        if not have.get("plot"):    # sinopse escrita à mão: mantém o nome que já estava
            lines[i] = line.split(",", 1)[0] + "," + name
        if entry["cover"]:
            lines[i] = re.sub(r'\s*tvg-logo="[^"]*"', "", lines[i]).replace(
                "#EXTINF:-1", f'#EXTINF:-1 tvg-logo="{entry["cover"]}"', 1)
        done += 1
        changed = True
        log(f"  capa/sinopse: {m.group(1)} → {name}{'' if entry['cover'] else ' (sem capa)'}")
        time.sleep(1)   # devagar com a Wikimedia
    if changed:
        _save(INFO_FILE, json.dumps(info, ensure_ascii=False, indent=1))
        _save(LIST_FILE, "\n".join(lines) + "\n")
    return done


if __name__ == "__main__":
    fill_missing()
