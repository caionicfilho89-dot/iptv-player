"""Painel que fica no lugar do vídeo enquanto o filme passa na TV: capa, nome, nota/ano/duração, sinopse,
direção e elenco, e uma fileira "Mais como este" (clicar abre a página do título no Início)."""
import html

from PyQt6.QtCore import QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from . import catalog as cat
from .browse import CardRow, draw_cover, draw_placeholder
from .catalog import CatalogNode, display_title, media_is_video
from .metadata import split_cast
from .theme import T

POSTER_W, POSTER_H = 220, 330


class TvInfoPanel(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.page = win.home
        self.ch = None
        self.setObjectName("tvPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"#tvPanel {{ background: {T['bg']}; }}")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 24, 20, 12)
        outer.setSpacing(16)

        self.status = QLabel("", objectName="heroKicker")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)

        top = QHBoxLayout()
        top.setSpacing(28)
        self.poster = QLabel()
        self.poster.setFixedSize(POSTER_W, POSTER_H)
        left = QVBoxLayout()
        left.addWidget(self.poster)
        left.addStretch(1)
        top.addLayout(left)

        info = QVBoxLayout()
        info.setSpacing(8)
        self.kicker = QLabel("", objectName="heroKicker")
        self.title = QLabel("", objectName="h1")
        self.title.setWordWrap(True)
        self.meta = QLabel("", objectName="heroMeta")
        self.meta.setWordWrap(True)
        self.plot = QLabel("", objectName="detailPlot")
        self.credits = QLabel("", objectName="muted")
        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 8, 0)
        bl.setSpacing(10)
        for lbl in (self.plot, self.credits):
            lbl.setWordWrap(True)
            lbl.setMaximumWidth(820)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            bl.addWidget(lbl)
        self.credits.setTextFormat(Qt.TextFormat.RichText)
        bl.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(box)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        self.scroll = scroll
        for w in (self.kicker, self.title, self.meta):
            info.addWidget(w)
        info.addSpacing(6)
        info.addWidget(scroll, 1)
        self.tips = QLabel("", objectName="muted")
        self.tips.setWordWrap(True)
        info.addWidget(self.tips)
        top.addLayout(info, 1)
        outer.addLayout(top, 1)

        self.more = CardRow(self.page, "Mais como este")
        self.more.view.clicked.disconnect()
        self.more.view.clicked.connect(lambda idx: self._open(idx.data(Qt.ItemDataRole.UserRole)))
        outer.addWidget(self.more)

        self._redo = QTimer(self, singleShot=True, interval=150, timeout=self.refresh)
        self.page.posters.loaded.connect(lambda _u: self._later())
        self.page.meta.movie_ready.connect(lambda *_a: self._later())
        self.page.meta.series_ready.connect(lambda *_a: self._later())

    def _later(self):
        if self.isVisible() and self.ch is not None:
            self._redo.start()

    # --- conteúdo
    def show_for(self, ch, status, tips):
        changed = ch is not self.ch
        self.ch = ch
        self.status.setText("📺  " + status)
        self.tips.setText(tips)
        self.refresh(changed)

    def refresh(self, reset_scroll=False):
        ch, page = self.ch, self.page
        if ch is None:
            return
        catalog = page.catalog
        path = catalog.path_of(ch) if catalog is not None else ()
        info = (page.info_of(ch) if catalog is not None else None) or {}
        self.kicker.setText((path[1] if len(path) > 1 else "Passando na TV").upper())
        name = display_title(ch.name)
        if len(path) >= 3 and cat.is_title_level(path[:2]):
            name = f"{display_title(path[2])}  ·  {display_title(ch.name)}"
        self.title.setText(name)
        year = info.get("year") or (str(cat.year_of(ch.name)) if cat.year_of(ch.name) else "")
        parts = [f"★ {float(info['rating']):.1f}" if _num(info.get("rating")) else "", year,
                 _duration(info.get("duration", "")), info.get("genre", "")]
        self.meta.setText("   ·   ".join(p for p in parts if p))
        plot = info.get("plot", "")
        self.plot.setText(plot or ("Carregando a sinopse…" if media_is_video(ch) and not info else ""))
        bits = []
        if info.get("director"):
            bits.append(f"<b>Direção:</b> {html.escape(info['director'])}")
        names = split_cast(info.get("cast"))[:10]
        if names:
            bits.append(f"<b>Elenco:</b> {html.escape(', '.join(names))}")
        self.credits.setText("<br><br>".join(bits))
        self.credits.setVisible(bool(bits))
        if reset_scroll:
            self.scroll.verticalScrollBar().setValue(0)
        self._paint_poster(name)
        self.more.set_items(self._suggestions(ch, plot, path), ctx="Mais como este")
        self.update()

    def _suggestions(self, ch, plot, path):
        page = self.page
        if page.catalog is None:
            return []
        try:
            more = page.allowed(page.similar_entries(plot, exclude=ch))
        except Exception:  # noqa: BLE001 — sugestão nunca pode derrubar a tela da TV
            more = []
        if len(more) < 6 and len(path) >= 2:   # pouca coisa parecida: o resto da mesma pasta
            seen = {id(e) for e in more} | {id(ch)}
            folder = path[:3] if len(path) >= 3 and cat.is_title_level(path[:2]) else path[:2]
            mine = set(_genres((page.info_of(ch, fetch=False) or {}).get("genre")))
            rest = [e for e in page.allowed(page.catalog.items(folder))
                    if id(e) not in seen and getattr(e, "url", None) != ch.url
                    and (isinstance(e, CatalogNode) or media_is_video(e))]   # link de site não é sugestão

            def shared(e):   # mesmo gênero primeiro (terror com terror)
                info = page.info_of(e, fetch=False) or {}
                return -len(mine & set(_genres(info.get("genre"))))
            more += sorted(rest, key=shared)[:30 - len(more)]
        return more

    def _open(self, e):
        if e is None:
            return
        self.page.activate(e, "Mais como este" if not isinstance(e, CatalogNode) else None)
        self.win.go_home()

    def _paint_poster(self, title):
        pm = self.page.posters.get(self.page.image_of(self.ch)) if self.page.catalog is not None else None
        out = QPixmap(self.poster.size() * 2)
        out.setDevicePixelRatio(2)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = QRect(0, 0, POSTER_W, POSTER_H)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(r), 14, 14)
        p.setClipPath(clip)
        if pm:
            draw_cover(p, r, pm)
        else:
            draw_placeholder(p, r, title, self.font())
        p.end()
        self.poster.setPixmap(out)

    def paintEvent(self, e):
        """Capa (ou imagem larga) apagada no fundo, como na página do filme."""
        super().paintEvent(e)
        if self.ch is None or self.page.catalog is None:
            return
        page = self.page
        url = page.backdrop_of(self.ch) or page.image_of(self.ch)
        pm = page.posters.get(url) if url else None
        if pm is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        r = QRect(0, 0, self.width(), min(self.height(), 460))
        p.setOpacity(0.22)
        draw_cover(p, r, pm, 0.25)
        p.setOpacity(1)
        fade = QLinearGradient(0, r.top(), 0, r.bottom())
        fade.setColorAt(0, _rgba(T["bg"], 60))
        fade.setColorAt(1, QColor(T["bg"]))
        p.fillRect(r, fade)


def _rgba(hex_color, alpha):
    c = QColor(hex_color)
    c.setAlpha(alpha)
    return c


def _genres(text):
    return [g.strip().lower() for g in str(text or "").replace("/", ",").replace("&", ",").split(",") if g.strip()]


def _num(v):
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


def _duration(text):
    """"01:38:21" -> "1h 38min"; "98 min" fica como está."""
    try:
        h, m, _s = (int(x) for x in str(text).split(":"))
    except ValueError:
        return str(text or "")
    return f"{h}h {m:02d}min" if h else f"{m} min"
