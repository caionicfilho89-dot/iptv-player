"""Janela principal do IPTV Player."""
import json
import math
import os
import random
import re
import threading
import time
import unicodedata
from collections import deque
from dataclasses import replace
from html import escape as html_escape
from pathlib import Path

from PyQt6.QtCore import QByteArray, QEvent, QFileSystemWatcher, QPoint, QRect, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (QColor, QCursor, QDesktopServices, QFont, QGuiApplication, QImage, QKeySequence, QPixmap,
                         QShortcut)
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply
from PyQt6.QtWidgets import (
    QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDialog, QDockWidget, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListView,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QSizePolicy,
    QSlider, QSpinBox, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)

from . import APP_NAME, APP_VERSION, REPO
from . import catchup
from . import sources as src
from . import xtream
from . import youtube
from . import weblinks
from . import catalog as cat
from .arrivals import Arrivals
from . import sports
from . import recap
from .recommend import Recommender
from .audio import AudioEngine
from .dub import Dubber
from .captions import CaptionWorker, SubtitleOverlay, missing_deps, video_rect_global
from .config import DEAD_TTL, Config
from .discovery import MAX_ALT_TRIES, ExploredSet, LinkIndex, NewChannels, ScanProgress, list_urls
from .discovery import _norm_name as norm_channel_name
from .dialogs import AddListDialog, GuideDialog, KidsDialog, SeriesDialog, SettingsDialog, pin_hash
from .epg import EpgManager, country_guides, wanted
from .fala import FalaDialog, FalaIndexer
from .netspeed import SpeedTester, fmt_mbps, need_for, quality_of
from .epggrid import EpgGridDialog
from .health import Health
from .browse import BrowsePage
from .catalog import ContentCatalog, as_vod, catalog_fold, display_title, media_is_video, series_parts
from . import themes
from .log import log
from .metadata import MetaService
from .m3u import Channel, header_epg_urls, is_brazilian, parse_m3u
from .mosaic import MosaicWindow
from .net import BACKUP_FILE, ListDownloader, LogoLoader, Scanner, make_request
from .pip import PipWindow
from .trailer import TrailerWindow
from .recorder import Recorder, clip_path, snapshot_path
from .offline import OfflineLibrary
from .paths import CACHE
from .timeshift import LIVE_DELAY_OPT, START_WAIT_MS, Timeshift, supports as timeshift_supports
from .remote import RemoteServer, qr_pixmap
from .semantic import SemanticIndex
from .goals import GoalWatcher, describe as describe_game, same_team
from .voice import VoiceControl, parse_command
from .adbreak import LogoDetector
from .tvcast import TvCast
from .assistant import ChatPanel
from .blackout import Blackout, sleep_pc
from .compare import CompareWindow
from .updater import UpdateDownloader, can_self_update, run_installer, setup_asset
from .theme import T, app_icon, app_icon_pixmap, apply_theme, build_style, icon
from .vlcload import vlc
from .widgets import (
    ChannelModel, FullscreenOverlay, GridDelegate, ListDelegate, SeekSlider, VideoFrame, make_btn, refresh_icons,
    set_btn_icon,
)

AUTO_SCAN_EVERY = 6 * 3600   # teste automático de todos os canais (as marcas de offline duram 6 h)
CONNECT_TIMEOUT = 15         # segundos para o canal começar a tocar
STALL_TIMEOUT = 12           # segundos sem avançar = travado
VOD_CONNECT_TIMEOUT = 30     # filmes e o que já passou demoram mais para abrir
TV_VOLUME_SCALE = 0.4        # cada ponto do volume do PC mexe 0,4 no da TV (100 na TV é altíssimo)
TV_VOLUME_MAX = 60
TV_SLEEP_SECONDS = 60        # "dormir quando o filme acabar": tempo para cancelar antes de o PC dormir
VOD_REFRESH = 3 * 86400      # filmes e séries de uma conta Xtream são baixados de novo depois de 3 dias
ARRIVED_REFRESH = 86400      # em "Chegaram agora" o catálogo de filmes e séries é conferido 1× por dia
MAX_CONSECUTIVE_FAILS = 25   # evita loop infinito pulando canais
LIST_MAX_AGE = 86400          # atualização automática das listas (1× por dia)
UPDATE_CHECK_EVERY = 12 * 3600
COMPACT_BELOW = 1080         # largura da janela abaixo da qual a barra lateral vira só ícones
LABEL_ROLE = Qt.ItemDataRole.UserRole + 1
THEME_PREFIX = "tema:"       # categorias montadas pela tela Início (um tema com canais de todas as listas)
BRASIL_ROW = THEME_PREFIX + "brasil"
# modo madrugada: compressor de dinâmica + normalizador de volume do VLC.
# o compressor levanta os diálogos baixos; o normvol segura os estouros (explosões, trilha alta) pra
# ninguém levar susto de madrugada. mais agressivo que antes pra realmente dar pra notar.
NIGHT_AUDIO_OPTS = (":audio-filter=compressor:normvol",
                    ":compressor-threshold=-30.0", ":compressor-ratio=8.0", ":compressor-makeup-gain=12.0",
                    ":compressor-attack=20.0", ":compressor-release=250.0", ":compressor-knee=2.5",
                    ":norm-buff-size=20", ":norm-max-level=1.6")


def fold(text):
    """Minúsculas e sem acento, para buscar "noticias" e achar "Notícias"."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


RESUME_MAX = 400
# séries que já começam depois da abertura (segundos); muda pelo menu do episódio (botão direito)
SKIP_INTRO_DEFAULTS = {"uma familia da pesada": 35, "familia da pesada": 35, "family guy": 35}             # filmes/episódios começados guardados (os já assistidos nunca são esquecidos)


def trim_resume(resume):
    """Esquece os começados mais antigos; os marcados como assistidos (-1) ficam para sempre."""
    started = [k for k, v in resume.items() if not v or v[0] != -1]
    for k in sorted(started, key=lambda k: resume[k][2] if resume[k] else 0)[:max(0, len(started) - RESUME_MAX)]:
        resume.pop(k)


def version_tuple(s):
    return tuple(int(x) for x in re.findall(r"\d+", s or "")[:3]) or (0,)


class MainWindow(QMainWindow):
    _library_built = pyqtSignal(object)  # biblioteca da tela Início montada numa tarefa
    _arrivals_ready = pyqtSignal()       # datas do "Chegaram agora" baixadas (numa tarefa)
    _missed_ready = pyqtSignal(str)      # resumo do "O que eu perdi?" pronto (feito numa tarefa)

    def __init__(self, cfg=None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        avail = QGuiApplication.primaryScreen().availableGeometry()
        self.resize(min(1440, avail.width() - 40), min(860, avail.height() - 40))
        self.start_maximized = avail.width() < 1500 or avail.height() < 900
        self.cfg = cfg or Config()

        self.logos = LogoLoader(self)
        self.logos.loaded.connect(self._on_logo)
        self.scanner = Scanner(self)
        self.scanner.result.connect(self._on_scan_result)
        self.scanner.progress.connect(lambda d, t: self.count_lbl.setText(f"Testando… {d}/{t}"))
        self.scanner.finished.connect(self._on_scan_finished)
        # teste automático de todos os canais (devagar, em segundo plano)
        self.auto_scanner = Scanner(self, max_active=6)
        self.auto_scanner.result.connect(self._on_auto_scan_result)
        self.auto_scanner.finished.connect(self._on_auto_scan_finished)
        self._auto_counts = [0, 0]
        self.scan_progress = ScanProgress()
        self.health = Health()  # quais canais costumam abrir e não travar
        self.epg_hits = {}      # busca na programação: url -> programa encontrado
        QTimer(self, interval=5 * 60 * 1000, timeout=self.health.save).start()
        QTimer.singleShot(3 * 60 * 1000, self._maybe_auto_scan)
        self.downloader = ListDownloader(self)
        self.downloader.one_done.connect(self._on_list_done)
        self.downloader.progress.connect(lambda d, t: self._side_status(f"Atualizando listas… {d}/{t}"))
        self.downloader.finished.connect(self._on_lists_finished)
        self.epg = EpgManager(self)
        self.epg.updated.connect(self._on_epg_updated)
        self.epg.status.connect(self._side_status)
        self.nam = QNetworkAccessManager(self)

        self.playlists = {}          # chave -> (canais, cabeçalho)
        self.category = None
        self.all_channels, self.visible, self.numbers = [], [], {}
        self.current = None
        self.session_status = {}     # url -> ok/loading/dead
        self._dead_checked = time.time()
        self.fail_streak = 0
        self.fullscreen = False
        self.vod = None  # filme, episódio ou programa que já passou tocando (ver play_ondemand)
        self.confirmed = False
        self.started_at = 0.0
        self._status = ("", "muted")
        self._epg_urls_loaded = set()
        self._dl_all = False
        self.pip = None
        self.mosaic = None
        self._mosaic_prev = None
        self.num_buffer = ""
        self.sleep_deadline = None
        self._sleep_warned = False
        self._last_mouse = QPoint()
        self._overlay_until = 0.0
        self._compact = False
        self._was_maximized = False
        self._side_btns = []
        self._banner_tag = ""
        self.links = LinkIndex()     # outros links do mesmo canal, para quando um cair
        self.newch = NewChannels()   # canais que chegaram nas últimas atualizações
        self._arrived_fetched = set()  # catálogos de filmes/séries já baixados nesta sessão p/ "Chegaram agora"
        self.explored = ExploredSet()
        self.stream = None           # (url, opções) realmente tocando; pode ser um link alternativo
        self.yt = youtube.Resolver(self)  # lives do YouTube: o yt-dlp acha o vídeo, o VLC toca
        self.yt.resolved.connect(self._yt_resolved)
        self.yt.failed.connect(self._yt_failed)
        self._yt_pending = None
        self._alt_tried = set()
        pos = self.cfg["explore_pos"]
        self.explore_cat, self.explore_idx = (pos[0], pos[1]) if len(pos) == 2 else (None, -1)
        self.library = []            # (antiga tela Início por temas; os temas ainda montam as categorias "tema:")
        self.catalog = None          # tela Início: a lista organizada em Ao vivo, Filmes, Séries… (catalog.py)
        self.catalog_path = None     # pasta do catálogo que está na lista do player
        self.meta = MetaService(self)  # sinopse, nota e capas de filmes e séries (API da conta)
        self.semantic = SemanticIndex(self)   # busca pelo sentido e "Mais como este"
        self.heard_log = deque(maxlen=600)    # (hora, fala) do canal atual, para o "O que eu perdi?"
        self.ads = LogoDetector()             # "Pular intervalo": percebe o comercial pela marca do canal
        self._ad_muted = False
        self._ad_timer = QTimer(self, interval=2000, timeout=self._ad_tick)
        self._memory = False                  # a IA ouvindo em silêncio (sem legenda na tela) para resumir depois
        self.voice = VoiceControl(self)       # controle por voz (Ctrl+Espaço)
        self.voice.status.connect(self._on_voice_status)
        self.voice.heard.connect(self._on_voice)
        self._missed_ready.connect(self._show_missed)
        self.goals = GoalWatcher(self)        # placar ao vivo: alerta de gol e placar no "Jogos de hoje"
        self.goals.goal.connect(self._on_goal)
        self.goals.scores.connect(lambda _s: self.home.banner.refresh() if hasattr(self, "home") else None)
        if self.cfg["goal_alerts"]:
            self.goals.start()
        self._lib_building = False
        self._library_built.connect(self._on_library_built)
        self.arrivals = Arrivals()
        self._arrivals_ready.connect(lambda: self.home.refresh_arrivals())
        self._guide_known = {}       # url -> o canal tem programação no guia (sobe nas fileiras)

        self.instance = vlc.Instance(["--no-video-title-show", "--network-caching=1500", "--quiet",
                                      "--sub-source=marq"])
        self.player = self.instance.media_player_new()
        self._trailer = None     # janela do trailer (criada quando pedem a primeira vez)
        self.recorder = Recorder(self.instance)
        # busca pelo que foi falado (fala.py): a IA ouve as gravações; espera quando a legenda/dublagem usa a IA
        self.fala = FalaIndexer(self.cfg, busy=lambda: bool(self.captions or self.dubber or
                                                            (self._subjob and self._subjob.running)), parent=self)
        # teste de internet (netspeed.py): sozinho só com nada tocando; também quando um canal trava
        self.speed = SpeedTester(is_playing=lambda: bool(self.player.is_playing() or self.tvcast.active
                                                         or self.recorder.active), parent=self)
        self.tvcast = TvCast(self.cfg, self)    # "Mandar pra TV": o canal passa na TV Samsung pela rede de casa
        self.tvcast.status.connect(self._on_tvcast_status)
        self.tvcast.progress.connect(self._on_tvcast_progress)
        self._tv_muted = False
        self._tv_pc_vol0 = 100    # volume do PC quando começou a passar na TV
        self._tv_played = (0.0, 0.0)   # (posição, duração) da última vez que a TV estava tocando
        self._tv_saved_at = 0.0
        self._sleep_timer = QTimer(self, singleShot=True, interval=TV_SLEEP_SECONDS * 1000,
                                   timeout=self._tv_sleep_now)
        self._build_ui()
        self.overlay = FullscreenOverlay()
        self._wire_overlay()
        self.updater = None          # download da versão nova (atualização com um clique)
        for item in self.cfg["schedule"]:
            if item.get("state") == "recording":
                item["state"] = "waiting"  # o programa fechou no meio: volta a gravar se ainda estiver passando
        self.timeshift = Timeshift(self.cfg["timeshift_minutes"], self.instance, self,
                                   conns=self.cfg["net_conns"], keep_prev=self.cfg["keep_prev"])
        self.timeshift.ready.connect(self._ts_ready)
        self.timeshift.failed.connect(self._ts_failed)
        self.timeshift.exported.connect(self._clip_saved)
        self.remote = RemoteServer(self.cfg["remote_key"], self)
        self.cfg["remote_key"] = self.remote.key  # a mesma chave sempre: o QR lido continua valendo
        self.remote.command.connect(self._remote_cmd)
        if self.cfg["remote"]:
            self.remote.start()
        self._ts_sid = None          # sessão do buffer do canal atual (None = tocando direto)
        self._ts_origin = 0.0        # início (s) do pedaço em que a mídia atual do VLC começou
        self._paused_at = None       # ponto (ms) em que a pausa com buffer começou
        self.audio = AudioEngine()   # som tocado pelo programa enquanto a dublagem está ligada
        self.dubber = None
        self.captions = None         # IA de legendas (carregada na primeira vez que é ligada)
        self.subs = SubtitleOverlay(self)
        self._apply_caption_prefs()
        self.subs_timer = QTimer(self, interval=250, timeout=self._subs_tick)
        self.player.set_hwnd(int(self.video.winId()))
        self.player.video_set_mouse_input(False)
        self.player.video_set_key_input(False)
        self.player.audio_set_volume(self.cfg["volume"])

        self.monitor = QTimer(self, interval=500, timeout=self._monitor_tick)
        self.monitor.start()
        self.clock = QTimer(self, interval=1000, timeout=self._clock_tick)
        self.clock.start()
        self.fs_timer = QTimer(self, interval=200, timeout=self._fs_mouse_tick)
        self.num_timer = QTimer(self, singleShot=True, interval=1600, timeout=self._commit_number)
        self.search_debounce = QTimer(self, singleShot=True, interval=180, timeout=self._apply_filter)
        self.zap_left = 0

        if self.cfg["sort_mode"] != "list":
            self.sort_btn.setProperty("icon_color", "accent")
            set_btn_icon(self.sort_btn, "sort")
        self._shortcuts()
        QApplication.instance().installEventFilter(self)
        self._set_compact(self._narrow_screen())
        if self.cfg.data.get("geometry"):
            self.restoreGeometry(QByteArray.fromHex(self.cfg["geometry"].encode()))
            self.start_maximized = False
        self._set_view_mode(self.cfg["view_mode"])
        self._kids_button_text()
        self._select_category(self.cfg["last_category"])
        self.go_home()
        QTimer.singleShot(200, self._rebuild_library)
        self._watch_mylist()
        QTimer.singleShot(1500, lambda: self._reload_epg())
        QTimer.singleShot(4000, self._auto_update_lists)
        self.list_timer = QTimer(self, interval=3600 * 1000, timeout=self._auto_update_lists)
        self.list_timer.start()  # app aberto por muito tempo também recebe os links novos
        QTimer.singleShot(3000, self._check_updates)
        if self.cfg["captions"]:
            QTimer.singleShot(2500, lambda: self.cc_btn.setChecked(True))

    # ================================================================ interface
    def _build_ui(self):
        root = QWidget(objectName="root")
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # --- barra lateral
        self.sidebar = QWidget(objectName="sidebar")
        self.sidebar.setFixedWidth(224)
        sl = QVBoxLayout(self.sidebar)
        sl.setContentsMargins(0, 0, 0, 10)
        sl.setSpacing(2)
        self.brand = QLabel(objectName="brand")
        sl.addWidget(self.brand)
        sl.addSpacing(6)
        self.nav = QListWidget(objectName="nav")
        self.nav.setIconSize(QSize(18, 18))
        self.nav.currentItemChanged.connect(self._nav_changed)
        self.nav.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.nav.customContextMenuRequested.connect(self._nav_menu)
        sl.addWidget(self.nav, 1)
        self.update_banner = make_btn("download", "", self._update_clicked, kind="banner", icon_color="white",
                                      icon_size=16)
        self.update_banner.hide()
        for name, text, slot in (("smile", "Modo infantil", self.toggle_kids),
                                 ("phone", "Controle pelo celular", self.open_remote),
                                 ("plus", "Adicionar lista", self.add_list),
                                 ("refresh", "Atualizar canais", lambda: self.update_lists()),
                                 ("settings", "Configurações", self.open_settings),
                                 ("power", "Reiniciar o Pudim (F5)", self.restart_app)):
            b = make_btn(name, "", slot, kind="flat", text="  " + text, icon_color="muted", icon_size=17)
            self._side_btns.append((b, text))
            wrap = QHBoxLayout()
            wrap.setContentsMargins(8, 0, 8, 0)
            wrap.addWidget(b)
            sl.addLayout(wrap)
            if name == "refresh":
                self.upd_btn = b
        self.side_lbl = QLabel("", objectName="muted")
        self.side_lbl.setWordWrap(True)

        # --- lista de canais
        self.chan_panel = QWidget(objectName="channels")
        self.chan_panel.setMinimumWidth(290)
        cl = QVBoxLayout(self.chan_panel)
        cl.setContentsMargins(10, 14, 6, 10)
        cl.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(make_btn("home", "Voltar ao Início (Esc)", self.go_home, kind="tool", icon_size=18))
        self.cat_title = QLabel("", objectName="nowTitle")
        head.addWidget(self.cat_title, 1)
        self.view_btn = make_btn("grid", "Ver em grade", self._toggle_view_mode, kind="tool", icon_size=18)
        self.sort_btn = make_btn("sort", "Ordem da lista", self._sort_menu, kind="tool", icon_size=18)
        head.addWidget(self.sort_btn)
        self.grid_guide_btn = make_btn("guide", "Grade de programação de todos os canais desta lista (Ctrl+Shift+G)",
                                       self.open_grid, kind="tool", icon_size=18)
        head.addWidget(self.grid_guide_btn)
        head.addWidget(self.view_btn)
        cl.addLayout(head)
        self.search = QLineEdit(placeholderText="Buscar canal ou programa…  (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self._search_action = self.search.addAction(icon("search", "muted", 16),
                                                    QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(lambda: self.search_debounce.start())
        cl.addWidget(self.search)
        row = QHBoxLayout()
        self.group_box = QComboBox()
        self.group_box.currentIndexChanged.connect(lambda: self._apply_filter())
        row.addWidget(self.group_box, 1)
        self.hide_dead_cb = QCheckBox("Ocultar offline")
        self.hide_dead_cb.setChecked(self.cfg["hide_dead"])
        self.hide_dead_cb.toggled.connect(lambda v: (self.cfg.__setitem__("hide_dead", v), self._apply_filter()))
        row.addWidget(self.hide_dead_cb)
        cl.addLayout(row)
        self.model = ChannelModel(self)
        self.view = QListView()
        self.view.setModel(self.model)
        self.view.setMouseTracking(True)
        self.view.setUniformItemSizes(True)
        self.view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.view.verticalScrollBar().setSingleStep(24)
        self.list_delegate = ListDelegate(self)
        self.grid_delegate = GridDelegate(self)
        self.view.clicked.connect(lambda idx: self.play(idx.data(Qt.ItemDataRole.UserRole)))
        self.view.activated.connect(lambda idx: self.play(idx.data(Qt.ItemDataRole.UserRole)))
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        cl.addWidget(self.view, 1)
        bottom = QHBoxLayout()
        self.count_lbl = QLabel("", objectName="count")
        bottom.addWidget(self.count_lbl, 1)
        self.scan_btn = make_btn("check", "Verifica em segundo plano quais canais desta lista estão no ar",
                                 self._toggle_scan, kind="", text="  Testar lista", icon_size=16)
        bottom.addWidget(self.scan_btn)
        cl.addLayout(bottom)

        # --- player
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        self.video = VideoFrame()
        self.video.doubleClicked.connect(self.toggle_fullscreen)
        rl.addWidget(self.video, 1)
        self._player_lay = rl        # o painel "Passando na TV" entra aqui, no lugar do vídeo
        self.tv_panel = None
        self.zap_bar = QProgressBar(textVisible=False)
        self.zap_bar.setVisible(False)
        rl.addWidget(self.zap_bar)
        self.controls = self._build_controls()
        rl.addWidget(self.controls)

        self.splitter = QSplitter()
        self.splitter.addWidget(self.chan_panel)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setChildrenCollapsible(False)
        lay.addWidget(self.sidebar)
        lay.addWidget(self.splitter, 1)
        self.sidebar.hide()  # o menu antigo saiu: as categorias ficam na tela Início (botão Fontes)
        self.recommender = Recommender(self)          # dicas pelo seu gosto (fileiras do Início, dica do dia)
        self.offline = OfflineLibrary(self.cfg, self)   # filmes/episódios baixados (assistir sem internet)
        self.home = BrowsePage(self)
        self.offline.changed.connect(self.home.downloads_changed)
        self.offline.online_changed.connect(self._online_changed)
        self.offline.start()
        self._sports, self._sports_at = [], 0.0       # agenda de jogos: [(Game, [canais das listas])]
        self.announcer = sports.Announcer(self)       # anúncios falados dos jogos
        self.announcer.speaking.connect(self._duck_for_announce)
        self._duck_vol = None
        self._build_home_bar()
        self.stack = QStackedWidget()
        self.stack.addWidget(self.home)
        self.stack.addWidget(root)
        self.setCentralWidget(self.stack)
        self.chat = ChatPanel(self)                  # Pudinho: o assistente, num painel à direita
        self.blackout = Blackout()                   # apagar a tela do PC enquanto o filme passa na TV
        self.compare = CompareWindow(self)           # títulos lado a lado (o Pudinho abre aqui)
        self.chat_dock = QDockWidget(self)
        self.chat_dock.setObjectName("chatDock")
        self.chat_dock.setTitleBarWidget(QWidget())
        self.chat_dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        self.chat_dock.setWidget(self.chat)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.chat_dock)
        self.chat_dock.hide()
        self._paint_brand()
        self._build_nav()

    def _build_controls(self):
        w = QWidget(objectName="controls")
        v = QVBoxLayout(w)
        v.setContentsMargins(16, 10, 16, 12)
        v.setSpacing(8)

        # barra de tempo do buffer (pausar e voltar a TV ao vivo): só aparece quando o canal tem buffer
        self.seek_row = QWidget()
        sr = QHBoxLayout(self.seek_row)
        sr.setContentsMargins(0, 0, 0, 0)
        self.seek_pos_lbl = QLabel("", objectName="muted")
        self.seek = SeekSlider(Qt.Orientation.Horizontal)
        self.seek.setToolTip("Arraste ou clique para ir a qualquer ponto do que foi guardado")
        self.seek.sliderMoved.connect(self._seek_preview)
        self.seek.sliderPressed.connect(lambda: self._seek_preview(self.seek.value()))
        self.seek.sliderReleased.connect(self._seek_released)
        self.seek_end_lbl = QLabel("", objectName="muted")
        sr.addWidget(self.seek_pos_lbl)
        sr.addWidget(self.seek, 1)
        sr.addWidget(self.seek_end_lbl)
        self.seek_row.hide()
        v.addWidget(self.seek_row)

        info_row = QHBoxLayout()
        self.now_logo = QLabel()
        self.now_logo.setFixedSize(76, 48)
        self.now_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        info_row.addWidget(self.now_logo)
        info = QVBoxLayout()
        info.setSpacing(1)
        self.now_title = QLabel("Nenhum canal", objectName="nowTitle")
        self.now_status = QLabel("", objectName="muted")
        self.now_epg = QLabel("", objectName="epg")
        for lbl in (self.now_title, self.now_status, self.now_epg):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            info.addWidget(lbl)
        self.epg_bar = QProgressBar(objectName="epgbar", textVisible=False)
        self.epg_bar.setRange(0, 1000)
        self.epg_bar.setFixedHeight(3)
        self.epg_bar.hide()
        info.addWidget(self.epg_bar)
        info_row.addLayout(info, 1)
        v.addLayout(info_row)
        top = QHBoxLayout()

        self.fav_btn = make_btn("star", "Favoritar (Ctrl+D)", self.toggle_fav_current)
        top.addWidget(self.fav_btn)
        top.addSpacing(8)
        top.addWidget(make_btn("prev", "Canal anterior (PgUp)", lambda: self.step(-1)))
        self.play_btn = make_btn("play", "Assistir / pausar", self.toggle_pause, kind="play",
                                 icon_color="white", icon_size=22)
        top.addWidget(self.play_btn)
        top.addWidget(make_btn("next", "Próximo canal (PgDn)", lambda: self.step(+1)))
        top.addWidget(make_btn("stop", "Parar", self.stop))
        top.addSpacing(8)
        self.back_btn = make_btn("back", "Voltar 30 segundos (Ctrl+←)", lambda: self.seek_relative(-30))
        self.fwd_btn = make_btn("forward", "Avançar 30 segundos (Ctrl+→)", lambda: self.seek_relative(+30))
        self.live_btn = make_btn("live", "Ir para o ao vivo (Ctrl+End)", self.go_live)
        self.clip_btn = make_btn("film", "Salvar em vídeo o que acabou de passar", self._clip_menu)
        for b in (self.back_btn, self.fwd_btn, self.live_btn, self.clip_btn):
            b.setEnabled(False)
            top.addWidget(b)
        top.addStretch(1)
        self.mute_btn = make_btn("volume", "Mudo (Ctrl+M)", self.toggle_mute)
        top.addWidget(self.mute_btn)
        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 125)
        self.vol.setFixedWidth(104)
        self.vol.setValue(self.cfg["volume"])
        self.vol.valueChanged.connect(self._set_volume)
        top.addWidget(self.vol)
        top.addSpacing(6)
        top.addWidget(make_btn("fullscreen", "Tela cheia (F11 / duplo clique)", self.toggle_fullscreen))
        v.addLayout(top)

        self._tools_box = QWidget(w)  # botões guardados: aparecem pelo menu "Mais"
        auto = QHBoxLayout(self._tools_box)
        auto.setSpacing(6)
        self.skip_cb = QCheckBox("Pular offline")
        self.skip_cb.setChecked(self.cfg["skip_dead"])
        self.skip_cb.setToolTip(f"Se o canal não abrir em {CONNECT_TIMEOUT}s ou travar, vai para o próximo sozinho")
        self.skip_cb.toggled.connect(lambda val: self.cfg.__setitem__("skip_dead", val))
        auto.addWidget(self.skip_cb)
        auto.addSpacing(6)
        self.zap_btn = make_btn("shuffle", "Troca de canal sozinho a cada intervalo (Ctrl+Z)", kind="",
                                text="  Zapping", checkable=True, icon_size=17)
        self.zap_btn.toggled.connect(self._toggle_zap)
        auto.addWidget(self.zap_btn)
        self.minute_btn = make_btn("next", "Rolagem automática: passa para o próximo canal da lista "
                                   "a cada 1 minuto (Ctrl+Shift+Z)", kind="", text=" 1 min",
                                   checkable=True, icon_size=15)
        self.minute_btn.toggled.connect(self._toggle_minute)
        auto.addWidget(self.minute_btn)
        self.zap_spin = QSpinBox()
        self.zap_spin.setRange(5, 3600)
        self.zap_spin.setSuffix(" s")
        self.zap_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.zap_spin.setFixedWidth(64)
        self.zap_spin.setToolTip("Intervalo do zapping (role o mouse ou digite)")
        self.zap_spin.setValue(self.cfg["zap_interval"])
        self.zap_spin.valueChanged.connect(lambda val: self.cfg.__setitem__("zap_interval", val))
        self.zap_spin.valueChanged.connect(lambda val: val != 60 and self._uncheck_minute())
        auto.addWidget(self.zap_spin)
        self.zap_mode = QComboBox()
        self.zap_mode.addItems(["Sequencial", "Aleatório"])
        self.zap_mode.setFixedWidth(112)
        self.zap_mode.setCurrentIndex(1 if self.cfg["zap_random"] else 0)
        self.zap_mode.currentIndexChanged.connect(lambda i: self.cfg.__setitem__("zap_random", i == 1))
        self.zap_mode.currentIndexChanged.connect(lambda i: i != 0 and self._uncheck_minute())
        auto.addWidget(self.zap_mode)
        self.zap_favs_cb = make_btn("star", "Zapping só pelos favoritos", kind="tool", checkable=True, icon_size=17)
        self.zap_favs_cb.setChecked(self.cfg["zap_favs"])
        self.zap_favs_cb.toggled.connect(lambda val: self.cfg.__setitem__("zap_favs", val))
        auto.addWidget(self.zap_favs_cb)
        self.explore_btn = make_btn("compass", "Explorar: passa sozinho por todos os canais de todas as listas, "
                                    "pulando os offline e os que você já viu (Ctrl+E)", kind="",
                                    text="  Explorar", checkable=True, icon_size=17)
        self.explore_btn.toggled.connect(self._toggle_explore)
        auto.addWidget(self.explore_btn)
        self.last_btn = make_btn("refresh", "Voltar ao último canal assistido (Ctrl+B)", self.last_channel,
                                 kind="", text="  Último", icon_size=16)
        auto.addWidget(self.last_btn)
        self.surprise_btn = make_btn("smile", "Surpreenda-me: toca um canal aleatório (Ctrl+Shift+S)",
                                     self.surprise, kind="", text="  Surpresa", icon_size=16)
        auto.addWidget(self.surprise_btn)
        self.zap_lbl = QLabel("", objectName="muted")
        self.zap_lbl.setMinimumWidth(30)
        self.info_lbl = QLabel("", objectName="muted")
        self.info_lbl.setOpenExternalLinks(False)   # os links são ações internas (joinha, pular abertura)
        self.info_lbl.linkActivated.connect(self._info_link)
        self.info_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.info_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.info_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.cc_btn = make_btn("cc", "Legendas traduzidas por IA (Ctrl+T)", kind="tool", checkable=True,
                               icon_size=18)
        self.cc_btn.toggled.connect(self._toggle_captions)
        self.dub_btn = make_btn("dub", "Dublagem por IA: fala a tradução em português por cima do som "
                                "original (Ctrl+U)", kind="tool", checkable=True, icon_size=18)
        self.dub_btn.toggled.connect(self._toggle_dub)
        self.tracks_btn = make_btn("tracks", "Áudio e legenda do canal (Ctrl+Shift+A)", self._tracks_menu,
                                   kind="tool", icon_size=18)
        self.guide_btn = make_btn("guide", "Guia de programação (Ctrl+G)", self.open_guide, kind="tool", icon_size=18)
        self.snap_btn = make_btn("camera", "Tirar foto da tela (Ctrl+S)", self.snapshot, kind="tool", icon_size=18)
        self.rec_btn = make_btn("record", "Gravar canal (Ctrl+R)", self.toggle_record, kind="tool",
                                checkable=True, icon_size=18)
        self.pip_btn = make_btn("pip", "Janela flutuante (Ctrl+P)", self.enter_pip, kind="tool", icon_size=18)
        self.mosaic_btn = make_btn("mosaic", "Mosaico: vários canais ao mesmo tempo", self.open_mosaic,
                                   kind="tool", icon_size=18)
        self.sleep_btn = make_btn("timer", "Timer para desligar", self._sleep_menu, kind="tool", icon_size=18)
        self.stats_btn = make_btn("trophy", "Retrospectiva: seus canais mais vistos e conquistas (Ctrl+Shift+H)",
                                  self.open_stats, kind="tool", icon_size=18)
        self.adskip_btn = make_btn("next", "Pular intervalo: tira o som no comercial e devolve quando o programa "
                                   "volta (pela marca do canal no canto da tela)", kind="tool", checkable=True,
                                   icon_size=18)
        self.adskip_btn.toggled.connect(self._toggle_adskip)
        for b in (self.dub_btn, self.tracks_btn, self.snap_btn, self.pip_btn, self.mosaic_btn, self.sleep_btn,
                  self.stats_btn, self.adskip_btn):
            auto.addWidget(b)
        self._tools_box.hide()
        self.more_btn = make_btn("settings", "Mais: zapping, explorar, dublagem, foto, mosaico, timer…",
                                 self._more_menu, kind="", text="  Mais", icon_size=17)
        fs = top.itemAt(top.count() - 1).widget()  # tela cheia fica por último
        top.removeWidget(fs)
        self.tv_btn = make_btn("tv", "Mandar pra TV: o canal passa na TV Samsung pela rede de casa (Ctrl+Shift+T)",
                               kind="tool", checkable=True, icon_size=18)
        self.tv_btn.clicked.connect(self.toggle_tv)
        self.chat_btn = make_btn("chat", "Pudinho, o assistente: indica filmes, explica o app, conta dos jogos "
                                 "(Ctrl+J)", self.toggle_chat, kind="tool", icon_size=18)
        self.dark_btn = make_btn("moon", "Apagar a tela do PC (Ctrl+Shift+B): fica preta e a luz do monitor "
                                 "desliga enquanto você vê na TV; qualquer tecla volta", lambda: self.blackout.start(),
                                 kind="tool", icon_size=18)
        for b in (self.cc_btn, self.tv_btn, self.dark_btn, self.chat_btn, self.guide_btn, self.rec_btn):
            top.addWidget(b)
        top.addSpacing(6)
        top.addWidget(self.more_btn)
        top.addWidget(fs)
        self.sleep_lbl = QLabel("", objectName="muted")
        status = QHBoxLayout()
        status.setContentsMargins(0, 0, 0, 0)
        status.addWidget(self.info_lbl, 1)
        status.addWidget(self.zap_lbl)
        status.addWidget(self.sleep_lbl)
        v.addLayout(status)
        return w

    # ================================================================ tela Início (estilo Netflix)
    def _build_home_bar(self):
        self.home.pc.attach_speed(self.speed)
        self.speed.result.connect(self._on_speed_result)
        bar = self.home.extra_bar
        self.side_lbl.setMaximumWidth(280)
        bar.addWidget(self.side_lbl)
        bar.addWidget(self.update_banner)
        self.home_menu_btn = make_btn("list", "Menu: listas, atualizar, controle pelo celular…", self._home_menu,
                                      kind="tool", icon_size=18)
        bar.addWidget(self.home_menu_btn)
        self.home_chat_btn = make_btn("chat", "Pudinho, o assistente: indica filmes, explica o app, conta dos jogos "
                                      "(Ctrl+J)", self.toggle_chat, kind="", text="  Pudinho", icon_size=17)
        bar.insertWidget(0, self.home_chat_btn)

    def _menu_pos(self, m):
        """Menus do player abrem em cima do botão Mais (os botões originais ficam guardados)."""
        if self.more_btn.isVisible():
            return self.more_btn.mapToGlobal(QPoint(0, -m.sizeHint().height() - 4))
        return QCursor.pos()

    def _home_menu(self):
        m = QMenu(self)
        m.addAction(icon("refresh", "text", 16), "Atualizar canais", lambda: self.update_lists())
        m.addAction(icon("layers", "text", 16), "Listas e fontes…", self._sources_menu)
        m.addAction(icon("plus", "text", 16), "Adicionar lista ou conta…", self.add_list)
        m.addAction(icon("phone", "text", 16), "Controle pelo celular", self.open_remote)
        m.addAction(icon("trophy", "text", 16), "Retrospectiva", self.open_stats)
        m.addAction(icon("search", "text", 16), "Buscar pelo que foi falado   Ctrl+Shift+F", self.open_fala)
        m.addAction(icon("smile", "text", 16), "Sair do modo infantil" if self.cfg["kids"] else "Modo infantil",
                    self.toggle_kids)
        m.addSeparator()
        m.addAction(icon("settings", "text", 16), "Configurações", self.open_settings)
        m.addAction(icon("power", "text", 16), "Reiniciar o Pudim (F5)", self.restart_app)
        m.exec(self.home_menu_btn.mapToGlobal(QPoint(0, self.home_menu_btn.height() + 4)))

    def _sources_menu(self):
        if self._kids_block():
            return
        m = QMenu(self)
        entries = {k: (label, ic) for k, label, ic in src.builtin_entries()}

        def add(menu, k):
            if k in entries:
                label, ic = entries[k]
                menu.addAction(icon(ic, "text", 16), label, lambda key=k: self.open_category(key))

        for title, keys in src.NAV_GROUPS:
            sub = m.addMenu(title)
            for k in keys:
                add(sub, k)
        fast = m.addMenu("Grátis com propaganda")
        for k in entries:
            if k in src.FAST_KEYS:
                add(fast, k)
        shown = {k for _, keys in src.NAV_GROUPS for k in keys} | src.FAST_KEYS
        others = [k for k in entries if k not in shown]
        if others:
            sub = m.addMenu("Outros")
            for k in others:
                add(sub, k)
        if self.cfg["custom_sources"]:
            sub = m.addMenu("Minhas listas")
            for s in self.cfg["custom_sources"]:
                key = src.custom_key(s)
                one = sub.addMenu(icon("link" if src.is_remote(s["url"]) else "folder", "text", 16), s["name"])
                one.addAction(icon("tv", "text", 16), "Abrir", lambda k=key: self.open_category(k))
                for part, label, ic in src.vod_parts(s):
                    one.addAction(icon(ic, "text", 16), label,
                                  lambda k=src.custom_key(s, part): self.open_category(k))
                if src.download_url(key, self.cfg["custom_sources"]):
                    one.addAction(icon("refresh", "text", 16), "Atualizar", lambda k=key: self.update_lists([k]))
                one.addAction(icon("settings", "text", 16), "Editar…", lambda k=key: self.edit_list(k))
                one.addAction(icon("trash", "bad", 16), "Remover", lambda k=key: self.remove_list(k))
        m.addSeparator()
        m.addAction(icon("star", "text", 16), "Favoritos", lambda: self.open_category(src.FAV_KEY))
        m.addAction(icon("clock", "text", 16), "Recentes", lambda: self.open_category(src.RECENT_KEY))
        m.addAction(icon("sparkle", "text", 16), "Novos", lambda: self.open_category(src.NEW_KEY))
        if src.vod_keys(self.cfg["custom_sources"]):
            m.addAction(icon("film", "text", 16), "Chegaram agora", lambda: self.open_category(src.ARRIVED_KEY))
        m.exec(self.home_menu_btn.mapToGlobal(QPoint(0, self.home_menu_btn.height() + 4)))

    def _more_menu(self):
        """Tudo que saiu da barra do player: modos de assistir e ferramentas."""
        m = QMenu(self)

        def act(menu, b, text, ic):
            a = menu.addAction(icon(ic, "text", 16), text, b.click)
            a.setEnabled(b.isEnabled())
            if b.isCheckable():
                a.setCheckable(True)
                a.setChecked(b.isChecked())
            return a

        act(m, self.last_btn, "Voltar ao último canal   Ctrl+B", "refresh")
        act(m, self.surprise_btn, "Surpreenda-me   Ctrl+Shift+S", "shuffle")
        m.addSeparator()
        act(m, self.zap_btn, "Zapping: troca de canal sozinho   Ctrl+Z", "shuffle")
        act(m, self.minute_btn, "Rolagem: próximo canal a cada 1 minuto", "next")
        act(m, self.explore_btn, "Explorar todos os canais   Ctrl+E", "compass")
        z = m.addMenu(icon("timer", "text", 16), "Ajustes do zapping")
        for secs, label in ((10, "A cada 10 segundos"), (30, "A cada 30 segundos"), (60, "A cada 1 minuto"),
                            (120, "A cada 2 minutos"), (300, "A cada 5 minutos")):
            a = z.addAction(label, lambda v=secs: self.zap_spin.setValue(v))
            a.setCheckable(True)
            a.setChecked(self.zap_spin.value() == secs)
        z.addSeparator()
        a = z.addAction("Ordem aleatória", lambda: self.zap_mode.setCurrentIndex(1 - self.zap_mode.currentIndex()))
        a.setCheckable(True)
        a.setChecked(self.zap_mode.currentIndex() == 1)
        act(z, self.zap_favs_cb, "Só pelos favoritos", "star")
        a = z.addAction("Pular canais que não abrem", self.skip_cb.toggle)
        a.setCheckable(True)
        a.setChecked(self.skip_cb.isChecked())
        m.addSeparator()
        act(m, self.tv_btn, "Mandar pra TV   Ctrl+Shift+T", "tv")
        local = self._local_video()
        a = m.addAction(icon("chat", "text", 16), "Gerar legenda em português (filme do PC)", self.generate_subtitles)
        a.setEnabled(bool(local) and not (self._subjob and self._subjob.running))
        if local and os.path.isfile(os.path.splitext(local)[0] + ".srt"):
            a.setText("Gerar a legenda em português de novo (já tem uma)")
        m.addAction(icon("chat", "text", 16), "Pudinho, o assistente   Ctrl+J", self.toggle_chat)
        m.addAction(icon("search", "text", 16), "Buscar pelo que foi falado   Ctrl+Shift+F", self.open_fala)
        m.addAction(icon("moon", "text", 16), "Apagar a tela do PC   Ctrl+Shift+B", lambda: self.blackout.start())
        a = m.addAction(icon("timer", "text", 16), "Dormir quando o filme na TV acabar")
        a.setCheckable(True)
        a.setChecked(self.cfg["sleep_after_tv"])
        a.toggled.connect(self._toggle_sleep_after_tv)
        a = m.addAction(icon("moon", "text", 16), "Modo madrugada (áudio sem estouros)")
        a.setCheckable(True)
        a.setChecked(self.cfg["night_audio"])
        a.toggled.connect(self._toggle_night_audio)
        m.addAction(icon("guide", "text", 16), "O que eu perdi?   Ctrl+Shift+R", self.what_did_i_miss)
        act(m, self.adskip_btn, "Pular intervalo (sem som no comercial)", "next")
        act(m, self.dub_btn, "Dublagem por IA   Ctrl+U", "dub")
        act(m, self.tracks_btn, "Áudio e legenda do canal", "tracks")
        act(m, self.snap_btn, "Tirar foto da tela   Ctrl+S", "camera")
        act(m, self.pip_btn, "Janela flutuante   Ctrl+P", "pip")
        act(m, self.mosaic_btn, "Mosaico: vários canais juntos", "mosaic")
        act(m, self.sleep_btn, "Timer para desligar", "timer")
        m.addAction(icon("guide", "text", 16), "Grade de programação desta lista", self.open_grid)
        act(m, self.stats_btn, "Retrospectiva", "trophy")
        m.exec(self._menu_pos(m))

    def go_home(self):
        if self.fullscreen:
            self.toggle_fullscreen()
        self.stack.setCurrentWidget(self.home)
        self.home.refresh_light()

    def show_player(self):
        self.stack.setCurrentIndex(1)

    def open_category(self, key):
        self._select_category(key, from_nav=True)
        self.show_player()

    def _region_entries(self):
        """Canais da biblioteca por temas (categorias "tema:" de versões antigas)."""
        allowed = themes.REGION_SET.get(self.cfg["region"])
        return [e for e in self.library if (allowed is None or e.country in allowed)
                and self.status_of(e.ch.url) != "dead"]

    def _theme_channels(self, key):
        theme = key[len(THEME_PREFIX):]
        ents = self._region_entries()
        if theme == "brasil":
            return [e.ch for e in ents if e.country == "BR"]
        return [e.ch for e in ents if e.theme == theme]

    def refresh_home(self):
        if hasattr(self, "home"):
            self.home.refresh()

    # --- catálogo: as listas do usuário organizadas em Ao vivo, Filmes, Séries…
    def _catalog_channels(self):
        """Itens de todas as listas do usuário (ou da categoria aberta, se não houver lista própria)."""
        custom = self.cfg["custom_sources"]
        if not custom:
            return self._open_channels()
        out = []
        for s in custom:
            key = src.custom_key(s)
            if key in self.playlists:
                out += self.playlists[key][0]
                continue
            path = src.file_for(key, custom)
            if path:
                try:
                    out += parse_m3u(path)[0]
                except OSError:
                    pass
            if key == src.main_key(custom):   # a minha_lista entra junto com a principal
                out += self._extra_channels()
        return out

    def _open_channels(self):
        """Sem lista própria: todas as listas abertas, sem repetir canal, agrupadas por país e tema
        (o Início ganha fileiras como "Brasil · Esportes" e "Notícias do mundo")."""
        files = [(k, p) for k, *_ in src.builtin_entries() if (p := src.file_for(k, []))]
        if not files:
            return list(self.all_channels)
        out = []
        for e in themes.build_library(files, self.health.score, themes.load_ai_cache()):
            if media_is_video(e.ch) or re.search(r"\[xxx\]|\badultos?\b|18\+|xxx", f"{e.ch.group} {e.ch.name}", re.I):
                continue   # vídeos soltos e conteúdo adulto não entram nas fileiras de TV ao vivo
            label = themes.THEME_LABEL.get(e.theme, "Variedades")
            group = f"Canais|{label}" if e.country == "BR" else label
            out.append(replace(e.ch, group=group, country=e.country or e.ch.country))
        return out or list(self.all_channels)

    def _rebuild_library(self):
        """Monta o catálogo numa tarefa (com 300 mil itens leva alguns segundos)."""
        if self._lib_building:
            self._lib_dirty = True
            return
        self._lib_building = True
        self._lib_dirty = False

        def work():
            try:
                chans = self._catalog_channels()
                lib = ContentCatalog(chans) if chans else None
            except Exception:  # noqa: BLE001
                log.exception("Catálogo da tela Início")
                lib = None
            self._library_built.emit(lib)
        threading.Thread(target=work, daemon=True, name="catalogo").start()

    def _on_library_built(self, catalog):
        self._lib_building = False
        if catalog is not None:
            self.catalog = catalog
            log.info("Catálogo: %d itens, %d grupos da lista", catalog.root.count, len(catalog.group_counts))
            self.scan_btn.hide()   # testar centenas de milhares de links de uma conta pode bloqueá-la
            self.meta.start(catalog.channels)
        self.home.set_catalog(self.catalog)
        if catalog is not None and self.arrivals.due():
            self.arrivals.refresh([s["url"] for s in self.cfg["custom_sources"]], self._arrivals_ready.emit)
        if catalog is not None:
            QTimer.singleShot(20000, self._daily_tip)
            # depois de abrir tudo: calcula (só as novas) as sinopses para a busca pelo sentido
            QTimer.singleShot(90000, lambda: self.meta.account and self.meta.movies and
                              self.semantic.build(self.meta.movies, self.meta.series))
        if self._lib_dirty:
            QTimer.singleShot(0, self._rebuild_library)

    def open_catalog_list(self, path, channels=None):
        """A lista do player passa a ser uma pasta do catálogo (próximo/anterior andam dentro dela)."""
        custom = self.cfg["custom_sources"]
        if custom:
            self.category = src.custom_key(custom[0])
        self.catalog_path = tuple(path)
        self.all_channels = list(channels if channels is not None else self.catalog.items(path))
        self.merged = 0
        self.numbers = {c.url: i + 1 for i, c in enumerate(self.all_channels)}
        self.cat_title.setText(path[-1] if path else "Tudo")
        self.group_box.blockSignals(True)
        self.group_box.clear()
        self.group_box.addItem("Todos os grupos")
        self.group_box.addItems(sorted({c.group for c in self.all_channels if c.group}))
        self.group_box.blockSignals(False)
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._apply_filter()

    def play_catalog(self, ch, path, info="", from_start=False):
        """Filme ou canal escolhido na tela Início (info: sinopse que aparece embaixo do título)."""
        path = tuple(path)
        if path != self.catalog_path:
            self.open_catalog_list(path)
        self.show_player()
        if not media_is_video(ch):
            return self.play(ch)
        item = as_vod(ch)
        self.play_ondemand(item, item.url, info, start=0.0 if from_start else self.resume_start(item))

    def play_offline(self, ch):
        """Título da seção Baixados (sem a lista carregada ou sem internet): toca o arquivo do PC."""
        if not self.offline.local_file(ch.url):
            return self._info("Ainda não terminou de baixar.")
        self.show_player()
        item = as_vod(ch)
        self.play_ondemand(item, item.url, start=self.resume_start(item))

    def _online_changed(self, online):
        self.home.set_online(online)
        if not online:
            self._info("Sem internet: os filmes e episódios baixados continuam funcionando (seção Baixados).", 10)
            if self.stack.currentWidget() is self.home and self.home.state == ("home",) and \
                    self.offline.entries():
                self.home.open_section("downloads")

    def play_episode(self, ch, episodes, title):
        """Episódio: a temporada vira a lista do player e os seguintes tocam em sequência."""
        key = ("série", title)
        if self.catalog_path != key:
            self.open_catalog_list(key, episodes)
            self.cat_title.setText(title)
        self.show_player()
        idx = next((i for i, c in enumerate(episodes) if c.url == ch.url), 0)
        queue = [(as_vod(c), "") for c in episodes[idx + 1:]]
        item = as_vod(episodes[idx])
        recap.maybe_recap(self, episodes[idx], lambda: self.play_ondemand(
            item, item.url, start=self.resume_start(item), playlist=queue))

    def resume_start(self, item):
        return self._resume_pos(item.url)

    def resume_of(self, ch):
        """(segundos assistidos, duração, quando) do filme/episódio, ou None."""
        pos = self.cfg["resume"].get(ch.url)
        return (pos[0], pos[1], pos[2]) if pos and pos[0] > 0 else None

    def resume_list(self):
        """Filmes/episódios começados: [(item, segundos, duração, quando)], do mais recente."""
        out = []
        for url, pos in self.cfg["resume"].items():
            i = self.catalog.by_url.get(url) if self.catalog else None
            if i is not None and pos[0] > 0:
                out.append((self.catalog.channels[i], pos[0], pos[1], pos[2]))
        return sorted(out, key=lambda r: -r[3])

    def _paint_brand(self):
        self.home.brand.setText(f"<span style='color:{T['accent']}'>Pudim</span>")
        self.home.brand_icon.setPixmap(app_icon_pixmap(64).scaled(
            38, 38, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        if self._compact:
            self.brand.setText(f"<span style='color:{T['accent']}'>▶</span>")
        else:
            self.brand.setText(f"▶ IPTV <span style='color:{T['accent']}'>Player</span>")

    def _set_compact(self, compact):
        """Barra lateral só com ícones em janelas estreitas (telas pequenas ou com zoom alto)."""
        if compact == self._compact:
            return
        self._compact = compact
        self.sidebar.setFixedWidth(64 if compact else 224)
        self.zap_btn.setText("" if compact else "  Zapping")
        self.explore_btn.setText("" if compact else "  Explorar")
        for b, text in self._side_btns:
            b.setText("" if compact else "  " + text)
            b.setToolTip(text if compact else "")
        if self._banner_tag:
            self._show_update_banner(self._banner_tag)
        self._paint_brand()
        self._build_nav()
        self.home.set_compact(compact)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_subs()
        if not self.fullscreen:
            self._set_compact(self._narrow_screen() or self.width() < COMPACT_BELOW)

    def _narrow_screen(self):
        screen = self.screen() or QGuiApplication.primaryScreen()
        return screen.availableGeometry().width() < 1120

    def _shortcuts(self):
        def sc(keys, fn):
            QShortcut(QKeySequence(keys), self, activated=fn, context=Qt.ShortcutContext.ApplicationShortcut)
        sc("PgDown", lambda: self.step(+1))
        sc("PgUp", lambda: self.step(-1))
        sc("F11", self.toggle_fullscreen)
        sc("Esc", self._escape)
        sc("Ctrl+F", self._focus_search)
        sc("Ctrl+D", self.toggle_fav_current)
        sc("Ctrl+M", self.toggle_mute)
        sc("Ctrl+Z", self.zap_btn.toggle)
        sc("Ctrl+Shift+Z", self.minute_btn.toggle)
        sc("Ctrl+G", self.open_guide)
        sc("Ctrl+Shift+G", self.open_grid)
        sc("Ctrl+S", self.snapshot)
        sc("Ctrl+R", lambda: self.rec_btn.click())
        sc("F5", self.restart_app)
        sc("Ctrl+P", self.enter_pip)
        sc("Ctrl+L", self._toggle_view_mode)
        sc("Ctrl+T", self.cc_btn.toggle)
        sc("Ctrl+Shift+T", self.tv_btn.click)
        sc("Ctrl+Space", self.voice_command)
        sc("Ctrl+J", self.toggle_chat)
        sc("Ctrl+Shift+B", lambda: self.blackout.start())
        sc("Ctrl+Shift+R", self.what_did_i_miss)
        sc("Ctrl+U", self.dub_btn.toggle)
        sc("Ctrl+Shift+A", self._next_audio_track)
        sc("Ctrl+Left", lambda: self.seek_relative(-30))
        sc("Ctrl+Right", lambda: self.seek_relative(+30))
        sc("Ctrl+End", self.go_live)
        sc("Ctrl+E", self.explore_btn.toggle)
        sc("Ctrl+B", self.last_channel)
        sc("Ctrl+Shift+S", self.surprise)
        sc("Ctrl+Shift+H", self.open_stats)
        sc("Ctrl+Shift+F", self.open_fala)

    def _focus_search(self):
        box = self.home.search if self.stack.currentWidget() is self.home else self.search
        box.setFocus()
        box.selectAll()

    def _escape(self):
        if self.num_buffer:
            self.num_buffer = ""
            self.num_timer.stop()
            self._update_now_info()
        elif self.fullscreen:
            self.toggle_fullscreen()
        elif self.stack.currentWidget() is not self.home:
            self.go_home()
        else:
            self.home.key_back()

    def keyPressEvent(self, e):
        # em tela cheia a lista está oculta: setas também trocam de canal
        if self.fullscreen and e.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Right, Qt.Key.Key_Left):
            self.step(-1 if e.key() in (Qt.Key.Key_Up, Qt.Key.Key_Left) else +1)
        elif self.fullscreen and e.key() == Qt.Key.Key_Space:
            self.toggle_pause()
        else:
            super().keyPressEvent(e)

    # ================================================================ tema
    def apply_theme(self, mode, accent):
        apply_theme(mode, accent)
        QApplication.instance().setStyleSheet(build_style())
        refresh_icons(self)
        self._search_action.setIcon(icon("search", "muted", 16))
        self._paint_brand()
        self._build_nav()
        self.overlay.apply_style()
        if self.pip:
            self.pip.apply_style()
        if self.mosaic:
            self.mosaic.apply_style()
        self._update_now_info()
        self.view.viewport().update()
        self.home.update_views()

    # ================================================================ navegação / categorias
    def _build_nav(self):
        self.nav.blockSignals(True)
        self.nav.clear()

        def add(key, label, ic):
            it = QListWidgetItem(icon(ic, "muted", 18), "" if self._compact else "  " + label)
            it.setData(Qt.ItemDataRole.UserRole, key)
            it.setData(LABEL_ROLE, label)
            if self._compact:
                it.setToolTip(label)
            self.nav.addItem(it)

        def section(title):
            it = QListWidgetItem("" if self._compact else title.upper())
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            f = QFont()
            f.setPointSizeF(7.5)
            f.setBold(True)
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.8)
            it.setFont(f)
            it.setForeground(QColor(T["muted"]))
            it.setSizeHint(QSize(10, 12 if self._compact else 30))
            self.nav.addItem(it)

        if self.cfg["kids"]:
            section("Modo infantil")
            for key, label, ic in self._all_categories():
                if key in self.cfg["kids_cats"]:
                    add(key, label, ic)
        else:
            add(src.FAV_KEY, "Favoritos", "star")
            add(src.RECENT_KEY, "Recentes", "clock")
            add(src.NEW_KEY, f"Novos ({len(self.newch)})" if len(self.newch) else "Novos", "sparkle")
            if src.vod_keys(self.cfg["custom_sources"]):
                add(src.ARRIVED_KEY, "Chegaram agora", "film")
            entries = src.builtin_entries()
            emap = {k: (k, label, ic) for k, label, ic in entries}
            shown = set()
            for title, keys in src.NAV_GROUPS:
                group = [emap[k] for k in keys if k in emap]
                if not group:
                    continue
                section(title)
                for k, label, ic in group:
                    add(k, label, ic)
                    shown.add(k)
            extras = [(k, label, ic) for k, label, ic in entries
                      if k not in shown and k not in src.FAST_KEYS]
            if extras:
                section("Outros")
                for k, label, ic in extras:
                    add(k, label, ic)
            fast = [(k, label, ic) for k, label, ic in entries if k in src.FAST_KEYS]
            if fast:
                section("Grátis com propaganda")
                for k, label, ic in fast:
                    add(k, label, ic)
        if self.cfg["custom_sources"] and not self.cfg["kids"]:
            section("Minhas listas")
            for s in self.cfg["custom_sources"]:
                add(src.custom_key(s), s["name"], "link" if src.is_remote(s["url"]) else "folder")
                for part, label, ic in src.vod_parts(s):
                    add(src.custom_key(s, part), f"{s['name']} · {label}", ic)
        for i in range(self.nav.count()):
            if self.nav.item(i).data(Qt.ItemDataRole.UserRole) == self.category:
                self.nav.setCurrentRow(i)
        self.nav.blockSignals(False)

    def _nav_changed(self, it, _prev=None):
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if key:
            self._select_category(key, from_nav=True)

    def _kids_block(self):
        """No modo infantil, avisa e devolve True (a ação fica bloqueada)."""
        if self.cfg["kids"]:
            self._info("🔒 Bloqueado no modo infantil.", 5)
            return True
        return False

    def _nav_menu(self, pos):
        if self.cfg["kids"]:
            return
        it = self.nav.itemAt(pos)
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if not key or key in src.SPECIAL_KEYS:
            return
        m = QMenu(self)
        custom = self.cfg["custom_sources"]
        if src.download_url(key, custom):
            m.addAction(icon("refresh", "text", 16), "Atualizar esta lista", lambda: self.update_lists([key]))
        if key.startswith(src.CUSTOM_PREFIX) and not src.is_vod_key(key):
            m.addAction(icon("settings", "text", 16), "Editar…", lambda: self.edit_list(key))
            m.addAction(icon("trash", "bad", 16), "Remover lista", lambda: self.remove_list(key))
        if not m.isEmpty():
            m.exec(self.nav.viewport().mapToGlobal(pos))

    def _label_for(self, key):
        if key.startswith(THEME_PREFIX):
            theme = key[len(THEME_PREFIX):]
            return "Do Brasil" if theme == "brasil" else themes.THEME_LABEL.get(theme, theme)
        for i in range(self.nav.count()):
            it = self.nav.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == key:
                return it.data(LABEL_ROLE) or it.text().strip()
        return key

    def _load_category(self, key):
        """Canais da categoria; dispara o download se ainda não houver arquivo local."""
        if key.startswith(THEME_PREFIX):
            return self._theme_channels(key)
        if key == src.FAV_KEY:
            return [Channel.from_dict(f) for f in self.cfg["favorites"]]
        if key == src.RECENT_KEY:
            return [Channel.from_dict(f) for f in self.cfg["recents"]]
        if key == src.NEW_KEY:
            return self.newch.channels()
        if key == src.ARRIVED_KEY:
            return self._arrived_channels()
        if key not in self.playlists:
            path = src.file_for(key, self.cfg["custom_sources"])
            if path is None:
                if src.download_url(key, self.cfg["custom_sources"]):
                    self.update_lists([key])
                    self.count_lbl.setText("Baixando lista…")
                return []
            try:
                self.playlists[key] = parse_m3u(path)
            except OSError:
                self.playlists[key] = ([], {})
            if key == src.main_key(self.cfg["custom_sources"]):
                self.playlists[key][0].extend(self._extra_channels())
            if src.is_vod_key(key) and time.time() - path.stat().st_mtime > VOD_REFRESH:
                QTimer.singleShot(0, lambda: self.update_lists([key]))  # mostra a cópia antiga enquanto baixa
            full, part = self._playlist_epg(key)
            if set(full + part) - self._epg_urls_loaded:
                QTimer.singleShot(0, self._reload_epg)
        return self.playlists[key][0]

    def _watch_mylist(self):
        """Filme novo na pasta minha_lista (download que terminou): aparece no Pudim sem reiniciar."""
        src.EXTRAS_DIR.mkdir(exist_ok=True)
        self._mylist_watch = QFileSystemWatcher(self)
        self._mylist_timer = QTimer(self, singleShot=True, interval=2000, timeout=self._mylist_changed)
        self._mylist_watch.directoryChanged.connect(lambda _p: self._mylist_timer.start())
        self._mylist_watch.fileChanged.connect(lambda _p: self._mylist_timer.start())
        self._mylist_watch.addPath(str(src.EXTRAS_DIR))
        self._mylist_files()

    def _mylist_files(self):
        watched = set(self._mylist_watch.files())
        for f in src.extras_files():
            if str(f) not in watched:
                self._mylist_watch.addPath(str(f))

    def _mylist_changed(self):
        self._mylist_files()   # arquivo regravado sai do watcher: põe de novo
        key = src.main_key(self.cfg["custom_sources"])
        if not key:
            return
        before = len(getattr(self, "_extra_urls", ()) or ())
        self.playlists.pop(key, None)
        if self.category == key:
            self._select_category(key, from_nav=None)
        self._rebuild_library()
        now = len({c.url for c in self._extra_channels()})
        log.info("minha_lista mudou: %d -> %d itens", before, now)
        if now > before:
            self._info("📥 <b>Filme novo na sua lista!</b> Está em Filmes › Meus filmes.", 10)

    def _extra_channels(self):
        """Filmes e séries das listas da pasta minha_lista, que entram dentro da lista principal."""
        out = []
        for f in src.extras_files():
            try:
                out += parse_m3u(f)[0]
            except OSError:
                log.warning("Não consegui ler %s", f.name)
        self._extra_urls = {c.url for c in out}
        return out

    def _arrived_channels(self):
        """Filmes e séries que entraram nas contas Xtream nos últimos dias, os mais novos primeiro."""
        custom = self.cfg["custom_sources"]
        now = time.time()
        cutoff = now - src.ARRIVED_DAYS * 86400
        items, stale = [], []
        for key in src.vod_keys(custom):
            path = src.file_for(key, custom)
            if path is None:
                stale.append(key)
                continue
            if key not in self.playlists:
                try:
                    self.playlists[key] = parse_m3u(path)
                except OSError:
                    self.playlists[key] = ([], {})
            chans = self.playlists[key][0]
            # cópia antiga, ou baixada antes do Pudim guardar a data (uma vez por sessão, p/ não repetir sem fim)
            no_dates = bool(chans) and not any(c.added for c in chans)
            if now - path.stat().st_mtime > ARRIVED_REFRESH or (no_dates and key not in self._arrived_fetched):
                stale.append(key)
            label = "Filmes" if key.endswith("/filmes") else "Séries"
            items += [replace(c, group=label) for c in chans if c.added >= cutoff]
        if stale and not self.downloader.running:
            self._arrived_fetched.update(stale)
            QTimer.singleShot(0, lambda: self.update_lists(stale))
        items.sort(key=lambda c: -c.added)
        return items

    def _select_category(self, key, from_nav=False):
        if self.cfg["kids"] and key not in self.cfg["kids_cats"] and key != THEME_PREFIX + "infantil":
            key = self.cfg["kids_cats"][0]
        if not from_nav:
            for i in range(self.nav.count()):
                if self.nav.item(i).data(Qt.ItemDataRole.UserRole) == key:
                    self.nav.blockSignals(True)
                    self.nav.setCurrentRow(i)
                    self.nav.blockSignals(False)
                    break
        self.category = key
        self.catalog_path = None
        # conta Xtream: testar milhares de links de uma conta paga pode bloqueá-la
        account = src.custom_source(key, self.cfg["custom_sources"])
        paid = bool(account and xtream.is_api_url(account["url"])) or key == src.ARRIVED_KEY
        if paid and self.scanner.running:
            self.scanner.stop()
        self.scan_btn.setEnabled(not paid)
        self.scan_btn.setToolTip("Desligado nas contas de operadora, para não arriscar bloqueio da conta" if paid
                                 else "Verifica em segundo plano quais canais desta lista estão no ar")
        self.all_channels = self._load_category(key)
        if key == "youtube" and not self.scanner.running and self.all_channels:
            # quem está ao vivo muda a toda hora: confere todos de novo (inclusive os marcados fora do ar)
            self.scan_btn.setText("  Parar teste")
            set_btn_icon(self.scan_btn, "stop")
            self.scanner.start(list(self.all_channels))
        self.merged = 0
        if (self.cfg["merge_dupes"] and key not in src.SPECIAL_KEYS and not src.is_vod_key(key)
                and not key.startswith(THEME_PREFIX)):
            self.all_channels, self.merged = self._merge_dupes(self.all_channels)
        self.numbers = {c.url: i + 1 for i, c in enumerate(self.all_channels)}
        if key not in src.SPECIAL_KEYS and not self.cfg["kids"]:
            self.cfg["last_category"] = key
        self.cat_title.setText(self._label_for(key))
        groups = sorted({c.group for c in self.all_channels if c.group})
        prev_group = self.group_box.currentText()
        self.group_box.blockSignals(True)
        self.group_box.clear()
        self.group_box.addItem("Todos os grupos")
        self.group_box.addItems(groups)
        if prev_group in groups and from_nav is None:
            self.group_box.setCurrentText(prev_group)
        self.group_box.blockSignals(False)
        self._apply_filter()

    def _apply_filter(self):
        q = self.search.text().strip().lower()
        grp = self.group_box.currentText() if self.group_box.currentIndex() > 0 else None
        hide = self.hide_dead_cb.isChecked()
        named = [c for c in self.all_channels if not q or q in c.name.lower() or q in c.group.lower()]
        self.epg_hits = {}
        if len(q) >= 3 and self.epg.has_data() and not src.is_vod_key(self.category):
            found = {c.url for c in named}
            self.epg_hits = self._epg_search(q, [c for c in self.all_channels if c.url not in found])
        # nos serviços grátis e nos temas só aparece o que funciona
        hide = hide or self.category in src.LIVE_ONLY_KEYS or (self.category or "").startswith(THEME_PREFIX)
        self.visible = [c for c in self.all_channels
                        if (not q or q in c.name.lower() or q in c.group.lower() or c.url in self.epg_hits)
                        and (not grp or c.group == grp)
                        and not (hide and self.status_of(c.url) == "dead")]
        mode = self.cfg["sort_mode"]
        if self.category == src.ARRIVED_KEY and mode != "name":
            pass  # "Chegaram agora" fica na ordem de chegada (mais novos primeiro)
        elif mode == "brasil":
            # ordenação estável: canais do Brasil sobem para o topo, o resto mantém a ordem original
            self.visible.sort(key=lambda c: not is_brazilian(c))
        elif mode == "stable":
            def rank(c):
                s = self.health.score(c.url)
                return (self.status_of(c.url) == "dead", -(0.5 if s is None else s))
            self.visible.sort(key=rank)
        elif mode == "name":
            self.visible.sort(key=lambda c: fold(c.name))
        self.model.set_channels(self.visible)
        self._select_current_in_view()
        self._update_count()

    def _epg_search(self, q, channels):
        """Canais que estão passando ou vão passar (nas próximas 12 h) um programa com q no título."""
        q, now, hits = fold(q), time.time(), {}
        for c in channels:
            for start, stop, title, _desc in self.epg.schedule(c):
                if stop <= now:
                    continue
                if start > now + 12 * 3600:
                    break
                if q in fold(title):
                    hits[c.url] = ("▶ " if start <= now else f"{hm(start)}  ") + title
                    break
        return hits

    def _sort_menu(self):
        m = QMenu(self)
        for mode, label in (("brasil", "Brasil primeiro"), ("list", "Ordem da lista"),
                            ("stable", "Mais estáveis primeiro"), ("name", "Nome (A–Z)")):
            a = m.addAction(label, lambda md=mode: self._set_sort(md))
            a.setCheckable(True)
            a.setChecked(self.cfg["sort_mode"] == mode)
        m.exec(self.sort_btn.mapToGlobal(QPoint(0, self.sort_btn.height() + 4)))

    def _set_sort(self, mode):
        self.cfg["sort_mode"] = mode
        self.sort_btn.setProperty("icon_color", "text" if mode == "list" else "accent")
        set_btn_icon(self.sort_btn, "sort")
        self._apply_filter()

    def _update_count(self):
        if self.downloader.running and not self.all_channels:
            return
        dead = sum(1 for c in self.visible if self.status_of(c.url) == "dead")
        noun = "itens" if self.catalog_path and self.catalog_path[0] != "Canais ao vivo" else "canais"
        txt = f"{len(self.visible)} {noun}"
        if dead:
            txt += f"  ·  {dead} offline"
        if getattr(self, "merged", 0):
            txt += f"  ·  {self.merged} repetidos juntados"
        if not self.all_channels and self.category == src.FAV_KEY:
            txt = "Sem favoritos ainda — use a estrela ★"
        if not self.all_channels and self.category == src.NEW_KEY:
            txt = "Nenhum canal novo nos últimos 3 dias"
        if not self.all_channels and self.category == src.ARRIVED_KEY:
            txt = ("Conferindo o catálogo da sua conta…" if self.downloader.running
                   else f"Nenhum filme ou série novo nos últimos {src.ARRIVED_DAYS} dias")
        self.count_lbl.setText(txt)

    def _select_current_in_view(self):
        if not self.current:
            return
        for i, c in enumerate(self.visible):
            if c.url == self.current.url:
                idx = self.model.index(i)
                self.view.setCurrentIndex(idx)
                self.view.scrollTo(idx)
                return

    def _set_view_mode(self, mode):
        grid = mode == "grid"
        self.cfg["view_mode"] = mode
        if grid:
            self.view.setViewMode(QListView.ViewMode.IconMode)
            self.view.setItemDelegate(self.grid_delegate)
            self.view.setGridSize(GridDelegate.CARD)
            self.view.setResizeMode(QListView.ResizeMode.Adjust)
            self.view.setMovement(QListView.Movement.Static)
            self.view.setWrapping(True)
        else:
            self.view.setViewMode(QListView.ViewMode.ListMode)
            self.view.setItemDelegate(self.list_delegate)
            self.view.setGridSize(QSize())
            self.view.setWrapping(False)
        self.view.setUniformItemSizes(True)
        # na grade o painel precisa caber pelo menos 2 colunas de cartões
        self.chan_panel.setMinimumWidth(2 * GridDelegate.CARD.width() + 52 if grid else 290)
        set_btn_icon(self.view_btn, "list" if grid else "grid")
        self.view_btn.setToolTip("Ver em lista (Ctrl+L)" if grid else "Ver em grade (Ctrl+L)")
        total = max(self.splitter.width(), 1200)
        left = min(760, int(total * 0.5)) if grid else 400
        self.splitter.setSizes([left, total - left])
        self._select_current_in_view()

    def _toggle_view_mode(self):
        self._set_view_mode("list" if self.cfg["view_mode"] == "grid" else "grid")

    def _on_logo(self, url):
        self.view.viewport().update()
        self.home._repaint.start()
        if self.current and self.current.logo == url:
            self._update_now_info()

    # ================================================================ listas (iptv-org e do usuário)
    def _side_status(self, text):
        if "guia" in text.lower():
            return  # andamento do guia de programação: detalhe técnico, não aparece na tela
        self.side_lbl.setText(text)

    def _auto_update_lists(self):
        if self.cfg["auto_update_lists"] and time.time() - self.cfg["lists_updated"] > LIST_MAX_AGE:
            self.update_lists()
            return
        # categorias que chegaram numa versão nova do programa: baixa já, para entrarem na tela Início
        missing = [k for k, _, _, remote in src.BUILTIN if remote and not src.file_for(k, self.cfg["custom_sources"])]
        if missing:
            self.update_lists(missing)

    def update_lists(self, keys=None):
        if self.downloader.running:
            return
        custom = self.cfg["custom_sources"]
        if keys is None:
            jobs = src.all_update_jobs(custom)
        else:
            jobs = [(k, src.download_url(k, custom), src.cache_path(k, custom))
                    for k in keys if src.download_url(k, custom)]
        self._dl_all = keys is None
        self._new_found = 0
        if jobs:
            self._side_status(f"Atualizando listas… 0/{len(jobs)}")
            self.upd_btn.setEnabled(False)
            self.downloader.start(jobs)

    def _on_list_done(self, key, ok):
        if not ok:
            if key == self.category and not self.all_channels:
                self.count_lbl.setText("Não foi possível baixar a lista (veja o link, ou usuário e senha)")
            return
        old = self.downloader.old_urls.pop(key, None)
        if old is None and not key.startswith(src.CUSTOM_PREFIX):
            old = list_urls(src.BASE / f"{key}.m3u")  # 1ª atualização: compara com a lista que veio no programa
        path = src.cache_path(key, self.cfg["custom_sources"])
        if old and path.exists() and not src.is_vod_key(key):  # filmes novos não viram "canal novo"
            try:
                fresh = [c for c in parse_m3u(path)[0] if c.url not in old]
                self._new_found += self.newch.record(fresh)
            except OSError:
                pass
        self.playlists.pop(key, None)
        if key == self.category or (src.is_vod_key(key) and self.category == src.ARRIVED_KEY):
            self._select_category(self.category, from_nav=None)
            if key in src.FAST_KEYS and not self.scanner.running:
                self._toggle_scan()  # lista nova de serviço grátis: descobre logo o que está no ar
        if key not in {k for k, *_ in src.builtin_entries()} and not key.startswith(src.CUSTOM_PREFIX):
            self._build_nav()

    def _on_lists_finished(self, ok, fail):
        self.upd_btn.setEnabled(True)
        if self._dl_all and ok:
            self.cfg["lists_updated"] = time.time()
            self.cfg.save()
        msg = f"{ok} lista(s) atualizada(s)" if ok else "Não foi possível atualizar (sem internet?)"
        log.info("Listas atualizadas: %d ok, %d com erro", ok, fail)
        if ok and fail:
            msg += f", {fail} com erro"
        if ok:
            self.links.invalidate()
            self._rebuild_library()
            self.newch.save()
            self._build_nav()
            if self.category == src.NEW_KEY:
                self._select_category(src.NEW_KEY, from_nav=None)
        if self._new_found:
            msg += f" · ✨ {self._new_found} canais novos (veja em Novos)"
            self._info(f"✨ <b>{self._new_found} canais novos</b> chegaram nas listas — veja na categoria "
                       "<b>Novos</b>.", 12)
        self._side_status(msg)
        QTimer.singleShot(8000, lambda: self.side_lbl.text() == msg and self._side_status(""))
        self._reload_epg()

    def add_list(self):
        if self._kids_block():
            return
        dlg = AddListDialog(self)
        if dlg.exec():
            name, url = dlg.values()
            s = src.new_custom(name, url)
            self.cfg["custom_sources"].append(s)
            self.cfg.save()
            self._build_nav()
            self._select_category(src.custom_key(s))
            if dlg.account_info():
                self._info(f"{s['name']}: {dlg.account_info()}", 10)

    def edit_list(self, key):
        s = next((x for x in self.cfg["custom_sources"] if src.custom_key(x) == key), None)
        if not s:
            return
        dlg = AddListDialog(self, s["name"], s["url"])
        dlg.setWindowTitle("Editar lista")
        if dlg.exec():
            s["name"], new_url = dlg.values()
            if new_url != s["url"]:
                for f in src.custom_caches(s):
                    f.unlink(missing_ok=True)
                s["url"] = new_url
                for k in [k for k in self.playlists if k == key or k.startswith(key + "/")]:
                    self.playlists.pop(k)
            self.cfg.save()
            self._build_nav()
            self._select_category(key)

    def remove_list(self, key):
        s = next((x for x in self.cfg["custom_sources"] if src.custom_key(x) == key), None)
        if not s or QMessageBox.question(self, "Remover lista", f"Remover a lista “{s['name']}”?") \
                != QMessageBox.StandardButton.Yes:
            return
        self.cfg["custom_sources"] = [x for x in self.cfg["custom_sources"] if x is not s]
        for f in src.custom_caches(s):
            f.unlink(missing_ok=True)
        for k in [k for k in self.playlists if k == key or k.startswith(key + "/")]:
            self.playlists.pop(k)
        self.cfg.save()
        self._build_nav()
        if self.category == key or self.category.startswith(key + "/"):
            self._select_category("melhor_iptv")

    # ================================================================ EPG
    def _playlist_epg(self, key):
        """Guias de uma lista aberta: (inteiros, só com os canais da lista).
        Inteiros: o do cabeçalho #EXTM3U e o do serviço grátis. Filtrados (são grandes): o xmltv.php da
        própria operadora (o get.php vem sem ele no cabeçalho) e o de cada país que a lista tem canais."""
        chans, header = self.playlists.get(key, ([], {}))
        full = header_epg_urls(header) + src.FAST_EPG.get(key, [])
        account = src.custom_source(key, self.cfg["custom_sources"])
        if not account or src.is_vod_key(key):
            return full, []
        part = [u for u in [xtream.xmltv_url(account["url"])] if u] + country_guides(chans)
        return full, part

    def _epg_sources(self):
        """(todos os guias, os que só guardam a programação dos canais das listas da operadora)."""
        if not self.cfg["epg_enabled"]:
            return [], set()
        full, part = list(self.cfg["epg_urls"]), []
        for k in self.playlists:  # guia de cada lista aberta e de cada serviço grátis aberto
            f, p = self._playlist_epg(k)
            full += f
            part += p
        urls = list(dict.fromkeys(full + part))
        return urls, set(part) - set(full)

    def _reload_epg(self, force=False):
        urls, filtered = self._epg_sources()
        self._epg_urls_loaded = set(urls)
        chans = [c for k in self.playlists if src.custom_source(k, self.cfg["custom_sources"])
                 for c in self.playlists[k][0]]
        self.epg.load(urls, force, filtered, wanted(chans) if filtered else None)

    def _on_epg_updated(self):
        self._guide_known.clear()
        QTimer.singleShot(1500, self._sports_rebuild)
        self.view.viewport().update()
        self.home.update_views()
        self._update_now_info()
        QTimer.singleShot(6000, lambda: self.side_lbl.text().startswith("Guia:") and self._side_status(""))

    def open_grid(self):
        """Grade de programação da categoria aberta (canais em linhas, programas numa linha do tempo)."""
        if not self.epg.has_data():
            return self._info("O guia de programação ainda está carregando…" if self.cfg["epg_enabled"]
                              else "O guia de programação está desligado nas configurações.")
        EpgGridDialog(self, self.visible, self._label_for(self.category)).exec()

    def open_guide(self):
        ch = self.vod["live"] if self.vod and self.vod["live"] else self.current
        if not ch:
            return self._info("Escolha um canal para ver o guia.")
        if ch.kind:
            return self._info("Filmes e séries não têm guia de programação.")
        GuideDialog(ch, self.epg.schedule(ch), self, scheduler=self, on_watch=self.watch_program).exec()

    # ================================================================ estado
    def status_of(self, url):
        st = self.session_status.get(url)
        if st not in (None, "dead"):
            return st
        t = self.cfg["dead"].get(url)  # a marca de offline vence sozinha depois de DEAD_TTL
        return "dead" if t and time.time() - t < DEAD_TTL else None

    def _expire_dead(self):
        """Canais cuja marca de offline venceu voltam para a lista (e para o zapping)."""
        if not self.cfg.prune_dead():
            return
        for u in [u for u, st in self.session_status.items() if st == "dead" and u not in self.cfg["dead"]]:
            del self.session_status[u]
        if self.hide_dead_cb.isChecked():
            self._apply_filter()
        else:
            self._update_count()
            self.view.viewport().update()

    def _mark(self, url, st):
        self.session_status[url] = st
        if st == "dead":
            self.cfg["dead"][url] = time.time()
        elif st == "ok":
            self.cfg["dead"].pop(url, None)
        self.view.viewport().update()

    def is_new(self, url):
        return self.newch.is_new(url)

    def is_fav(self, url):
        return any(f["url"] == url for f in self.cfg["favorites"])

    def _info(self, html, seconds=6):
        self.info_lbl.setText(html)
        QTimer.singleShot(seconds * 1000, lambda: self.info_lbl.text() == html and self.info_lbl.setText(""))

    def _info_link(self, href):
        """Cliques nos links da barra de informação (ações internas, não abrem o navegador)."""
        if href == "rate:like":
            self._set_rating(1)
        elif href == "rate:dislike":
            self._set_rating(-1)
        elif href == "skipintro":
            self._skip_intro()
        elif href == "lighter":
            self._try_lighter_link()

    # ---- joinha depois do filme (👍/👎): ajusta as recomendações (recommend.py)
    def _ask_rating(self, item):
        if item is None or item.kind != "movie" or item.url in self.cfg["ratings"]:
            return
        self._rate_url = item.url
        name = html_escape(display_title(item.name))
        a = (f"<a href='{{h}}' style='color:{T['accent']};text-decoration:none;font-weight:700'>{{t}}</a>")
        self._info(f"Gostou de “{name}”?&nbsp;&nbsp;{a.format(h='rate:like', t='👍 Gostei')}"
                   f"&nbsp;&nbsp;{a.format(h='rate:dislike', t='👎 Não curti')}", 20)

    def _set_rating(self, value):
        url = getattr(self, "_rate_url", "")
        if not url:
            return
        self.cfg["ratings"][url] = value
        self.cfg.save()
        self._info("Valeu! Vou usar isso pra te indicar melhor. 🍮" if value > 0
                   else "Anotado! Não indico mais nada parecido com esse. 🍮", 5)

    # ---- pular abertura de série (aprende quando você pula; depois oferece o botão)
    def _series_key(self, item):
        if item is None or item.kind != "episode" or not item.name:
            return None
        return catalog_fold(series_parts(item.name)[0]).strip() or None

    def _offer_skip_intro(self, item):
        """No início do episódio, se já aprendeu a abertura dessa série, oferece pular."""
        key = self._series_key(item)
        secs = self.cfg["intros"].get(key, 0) if key else 0
        if secs and secs > 10:
            self._intro_target = secs
            self._info(f"<a href='skipintro' style='color:{T['accent']};text-decoration:none;font-weight:700'>"
                       f"⏭ Pular abertura ({self._fmt_clock(secs)})</a>", 30)

    def _skip_intro(self):
        if self.vod and self.confirmed and not self.vod["ended"]:
            self.player.set_time(int(getattr(self, "_intro_target", 0) * 1000))
            self.info_lbl.setText("")

    def _maybe_learn_intro(self, old_pos, target):
        """Pulou do começo pra frente num episódio = o tamanho da abertura daquela série."""
        key = self._series_key(self.current)
        if key and old_pos <= 25 and 15 <= target <= 240 and target >= old_pos + 10:
            self.cfg["intros"][key] = int(target)
            self.cfg.save()
            self._info(f"Vou lembrar de pular a abertura dessa série (⏭ {self._fmt_clock(int(target))}).", 5)

    # ================================================================ reprodução
    def open_web(self, ch, url):
        """Item que é página de site (Apple TV, Prime Video…): abre no navegador. True se abriu."""
        if not weblinks.is_web_page(url):
            return False
        log.info("Abrindo no navegador: %s — %s", getattr(ch, "name", ""), url)
        QDesktopServices.openUrl(QUrl(url))
        self._info(f"🌐 “{getattr(ch, 'name', '')}” abre no site — abri no navegador.", 5)
        return True

    def play(self, ch, auto=False, force=False, stream=None):
        """stream = (url, opções) de um link alternativo; sem ele usa o link da lista (ou o que já substituiu)."""
        if ch is None:
            return
        if self.open_web(ch, ch.url):
            return
        self._close_trailer()
        if ch.kind == "series":
            return self.open_series(ch)
        if ch.kind in ("movie", "episode"):
            return self.play_ondemand(ch, ch.url, start=self._resume_pos(ch.url))
        if self.tvcast.active and not ch.kind:   # mandando pra TV: o canal escolhido vai para a TV
            fix = self.cfg["alt_links"].get(ch.url)
            url, opts = stream or ((fix["url"], fix["opts"]) if fix else (ch.url, ch.opts))
            if not self.tvcast.start(ch, url, opts):
                self._info(f"“{ch.name}” não está num formato que a TV abra.", 6)
            return
        if (not force and self.current and ch.url == self.current.url
                and time.monotonic() - self.started_at < 1.5):
            return  # clique duplo não reinicia o canal
        if self.current and self.session_status.get(self.current.url) == "loading":
            self.session_status.pop(self.current.url)
        log.info("Tocando: %s — %s", ch.name, xtream.redact(stream[0] if stream else ch.url))
        if not auto:
            self.fail_streak = 0
        if self.current and self.current.url != ch.url:
            self.heard_log.clear()        # o "O que eu perdi?" é sobre o canal atual
            self._ad_reset()              # a marca do canal novo é outra
            self._record_watch()          # soma o tempo do canal que estava tocando
            self._prev_ch = self.current  # para o botão "voltar ao último canal"
        self.vod = None
        self.current = ch
        self.retried = False
        if stream is None:
            self._alt_tried = set()
            fix = self.cfg["alt_links"].get(ch.url)
            stream = (fix["url"], fix["opts"]) if fix else (ch.url, ch.opts)
        self.stream = stream
        self._open_stream(stream)
        self._begin_playback()
        self._mark(ch.url, "loading")
        self.video.set_message("Conectando…")
        self.cfg["last_url"] = ch.url
        self._add_recent(ch)
        self._set_status("◌ Conectando…", "warn")
        set_btn_icon(self.fav_btn, "star_fill" if self.is_fav(ch.url) else "star",
                     "star" if self.is_fav(ch.url) else "text")
        set_btn_icon(self.play_btn, "pause")
        set_btn_icon(self.overlay.play_btn, "pause")
        self._select_current_in_view()
        self.zap_left = self.zap_spin.value()

    def _begin_playback(self):
        """Zera o que dependia do que estava tocando (legendas, faixas, tempos)."""
        if self.captions:
            self.captions.reset()
        if self.dubber:
            self.dubber.reset()
        self.subs.clear()
        if self.tracks_btn.property("icon_color") == "accent":
            self.tracks_btn.setProperty("icon_color", "text")
            set_btn_icon(self.tracks_btn, "tracks")
        self.started_at = time.monotonic()
        self.confirmed = False
        self.last_time, self.last_progress = -1, time.monotonic()

    # ================================================================ filmes, episódios e o que já passou
    def play_ondemand(self, item, url, info="", start=0.0, live=None, playlist=None):
        """Toca algo com começo e fim: filme, episódio ou programa que já passou (catch-up).
        item: o que aparece como tocando (item.url é a chave para continuar de onde parou);
        live: canal ao vivo do botão "ao vivo"; playlist: próximos episódios [(item, info)]."""
        if self.open_web(item, url):
            return
        self._close_trailer()
        if self.tvcast.active:   # mandando pra TV: o filme/episódio escolhido vai para a TV
            if not self.tvcast.start_vod(item, url, start or 0):
                self._info("Esse vídeo não dá para mandar para a TV.", 6)
            return
        log.info("Tocando sob demanda: %s — %s", item.name, xtream.redact(url))
        if self.current and self.session_status.get(self.current.url) == "loading":
            self.session_status.pop(self.current.url)
        self.explore_btn.setChecked(False)
        self.zap_btn.setChecked(False)
        self.vod = {"url": url, "info": info, "live": live, "next": list(playlist or []), "start": start,
                    "saved_at": 0.0, "ended": False}
        self.current = item
        local = self.offline.local_file(item.url)
        if local:   # baixado: toca do disco (sem internet também); item.url continua a chave do "continuar"
            url = local
            log.info("Tocando o arquivo baixado: %s", local)
        self.stream = (url, list(item.opts))
        self.player.stop()
        self.timeshift.close_all()
        self._ts_sid = None
        self._set_media(url, list(item.opts) + ([f":start-time={int(start)}"] if start > 5 else []))
        self._begin_playback()
        if item.kind in ("movie", "episode"):
            self._add_recent(item)
        self.video.set_message("Abrindo…")
        self._set_status("◌ Abrindo…", "warn")
        set_btn_icon(self.fav_btn, "star_fill" if self.is_fav(item.url) else "star",
                     "star" if self.is_fav(item.url) else "text")
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "pause")
        self._ts_buttons()
        self._select_current_in_view()
        if start > 5 and item.kind == "episode":
            self._show_recap(item, info, start)   # "onde paramos" na série
        elif start > 5:
            self._info(f"Continuando de {self._fmt_clock(start)} — para ver do começo, clique com o botão "
                       "direito no item.", 8)

    def _show_recap(self, item, info, start):
        """Recap "onde paramos": episódio, onde você parou e a sinopse dele."""
        ep = html_escape(display_title(item.name))
        plot = " ".join((info or "").split())[:220]
        msg = f"📺 <b>Onde paramos</b> — {ep}: você parou aos {self._fmt_clock(start)}."
        if plot:
            msg += f"<br><span style='opacity:.85'>{html_escape(plot)}</span>"
        self._info(msg, 13)

    @staticmethod
    def _fmt_clock(sec):
        sec = int(max(0, sec))
        h, rest = divmod(sec, 3600)
        m, s = divmod(rest, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    def _resume_pos(self, key):
        pos = self.cfg["resume"].get(key)
        return float(pos[0]) if pos and pos[0] > 0 else float(self.intro_skip(key))

    def _save_resume(self, final=False):
        """Guarda onde parou no filme/episódio (some quando assiste até o fim)."""
        if not (self.vod and self.current and self.current.kind in ("movie", "episode") and self.confirmed):
            return
        length = self.player.get_length() / 1000
        pos = self.player.get_time() / 1000
        resume = self.cfg["resume"]
        if final or (length > 0 and pos > length - 120 and pos / length > 0.9):
            resume[self.current.url] = [-1, length, time.time()]  # assistido
        elif pos > 60:
            resume[self.current.url] = [pos, length, time.time()]
        else:
            return
        trim_resume(resume)
        self.vod["saved_at"] = time.monotonic()

    def _vod_tick(self):
        st = self.player.get_state()
        now = time.monotonic()
        vod = self.vod
        if vod["ended"]:
            return
        if st == vlc.State.Error or (st == vlc.State.Ended and not self.confirmed):
            return self._vod_failed("o servidor não entregou o vídeo")
        if st == vlc.State.Ended:
            return self._vod_ended()
        if not self.confirmed:
            if st == vlc.State.Playing and (self.player.has_vout() or self.player.get_time() > 800):
                self.confirmed = True
                kind = self.current.kind
                self._set_status({"movie": "▶ Filme", "episode": "▶ Episódio"}.get(kind, "◷ Já passou"),
                                 "ok" if kind else "warn")
                self.video.set_message("")
                self.player.audio_set_volume(self.vol.value())
                self._apply_saved_tracks()
                item = self.current
                QTimer.singleShot(3000, lambda: self.current is item and self._apply_saved_tracks())
                self._ts_buttons()
                self._show_marquee(self.current.name)
                if self.current.kind == "episode":
                    self._offer_skip_intro(self.current)
            elif now - self.started_at > VOD_CONNECT_TIMEOUT:
                self._vod_failed("não respondeu")
            return
        self._vod_seek_update()
        if now - vod["saved_at"] > 15:
            self._save_resume()

    def _vod_failed(self, reason):
        log.warning("Sob demanda falhou: %s (%s)", self.current.name, reason)
        self.player.stop()
        self.vod["ended"] = True
        self._set_status(f"✕ Não abriu ({reason})", "bad")
        self.video.set_message(f"Não foi possível abrir “{self.current.name}”.\n"
                               "Clique em ▶ para tentar de novo.")
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "play")

    def _vod_ended(self):
        self._save_resume(final=True)
        self.vod["ended"] = True
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "play")
        if self.vod["next"]:
            nxt, info = self.vod["next"][0]
            rest, live = self.vod["next"][1:], self.vod["live"]
            self._set_status("■ Terminou", "muted")
            self.video.set_message(f"A seguir: {nxt.name}")
            cur = self.current
            QTimer.singleShot(5000, lambda: self.current is cur and self.play_ondemand(
                nxt, nxt.url, info, start=self._resume_pos(nxt.url), live=live, playlist=rest))
            return
        self._set_status("■ Terminou", "muted")
        self.video.set_message(f"Fim de “{self.current.name}”")
        self._ask_rating(self.current)   # 👍/👎 pra ajustar as recomendações

    def _vod_restart(self):
        """▶ depois de terminar ou falhar: começa de novo (do ponto salvo, se houver)."""
        vod, item = self.vod, self.current
        start = self._resume_pos(item.url) if item.kind in ("movie", "episode") else 0.0
        self.play_ondemand(item, vod["url"], vod["info"], start=start, live=vod["live"], playlist=vod["next"])

    def _vod_seek_update(self):
        if self.seek.isSliderDown():
            return
        length = self.player.get_length() / 1000
        pos = self.player.get_time() / 1000
        self.seek.blockSignals(True)
        self.seek.setRange(0, max(1, int(length)))
        self.seek.setValue(int(min(max(pos, 0), max(length, 0))))
        self.seek.blockSignals(False)
        self.seek_pos_lbl.setText(self._fmt_clock(pos))
        self.seek_end_lbl.setText(self._fmt_clock(length) if length > 0 else "")

    def watch_program(self, ch, prog):
        """Assiste um programa do guia que já passou (ou o atual desde o começo)."""
        start, stop, title, _desc = prog
        url = catchup.url_for(ch, start, stop)
        if not url:
            return self._info("Este canal não permite assistir o que já passou.")
        when = f"{time.strftime('%d/%m', time.localtime(start))} {hm(start)}–{hm(stop)}"
        item = replace(ch, url=url, kind="catchup", catchup="")
        self.play_ondemand(item, url, f"Já passou: <b>{title}</b>  ({when})", live=ch)

    def open_series(self, ch):
        dlg = SeriesDialog(ch, self.cfg["resume"], self)
        if not dlg.exec():
            return
        season, idx, seasons = dlg.choice()
        queue = []
        for s_num, eps in seasons.items():
            for i, (title, url, plot, _dur) in enumerate(eps):
                if (s_num, i) >= (season, idx):
                    name = f"{ch.name} — T{s_num} E{i + 1}: {title}" if not title.startswith(ch.name) else title
                    item = Channel(name=name, url=url, logo=ch.logo, group=ch.group, kind="episode")
                    queue.append((item, plot[:200]))
        first, info = queue[0]
        self.play_ondemand(first, first.url, info, start=self._resume_pos(first.url), playlist=queue[1:])

    # ================================================================ pausar e voltar a TV ao vivo
    def _open_stream(self, stream):
        """Abre o canal pelo buffer local (pausar/voltar) quando dá; senão, direto como antes."""
        self.player.stop()
        self._ts_origin = 0.0
        self._paused_at = None
        self._ts_buttons()
        self._yt_pending = None
        if youtube.is_youtube(stream[0]):
            self._ts_sid = None
            self.timeshift.park()
            self._yt_pending = stream[0]
            self.yt.start(stream[0])
            return
        if self.cfg["timeshift"] and timeshift_supports(stream[0]):
            sid = self._ts_sid = self.timeshift.open(stream[0], stream[1])
            QTimer.singleShot(START_WAIT_MS, lambda: self._ts_too_slow(sid))
        else:
            self._ts_sid = None
            self.timeshift.park()
            self._set_media(stream[0], stream[1])

    def _yt_resolved(self, url, video):
        if self._yt_pending == url and self.stream and self.stream[0] == url:
            self._yt_pending = None
            self._set_media(video, self.stream[1])

    def _yt_failed(self, url, reason):
        if self._yt_pending == url and self.stream and self.stream[0] == url and self.current:
            self._yt_pending = None
            self._on_fail(reason)

    def _set_media(self, url, opts):
        media = self.instance.media_new(url)
        if not any(o.startswith(":network-caching=") for o in opts):
            # cache de rede escolhido nas configurações: mais cache = menos engasgos, abre um pouco depois
            media.add_option(f":network-caching={int(self.cfg['net_cache_ms'])}")
        for o in opts:
            media.add_option(o)
        if self.cfg["night_audio"]:      # modo madrugada: comprime a dinâmica do áudio
            for o in NIGHT_AUDIO_OPTS:
                media.add_option(o)
        self.player.set_media(media)
        self.player.play()

    def _ts_ready(self, sid, url):
        if sid == self._ts_sid and self.current:
            self.started_at = time.monotonic()  # o tempo guardando os primeiros pedaços não conta como demora
            # canal que estava conectado em segundo plano já tem minutos guardados: começa no ao vivo
            live, start = self.timeshift.url_at(self._ts_live_point() - self.timeshift.target())
            if live:
                url, self._ts_origin = live, start
            self._set_media(url, [LIVE_DELAY_OPT])

    def _ts_failed(self, sid):
        if sid != self._ts_sid:
            return
        if self.player.get_media() is None or self.player.get_state() in (vlc.State.Stopped,
                                                                          vlc.State.NothingSpecial):
            # o buffer não deu certo antes de começar: toca direto, como antes
            self._ts_sid = None
            if self.current:
                self._set_media(*self.stream)
        # se já estava tocando, o próprio monitor percebe quando o canal parar

    def _ts_too_slow(self, sid):
        if sid == self._ts_sid and self.player.get_media() is None or (
                sid == self._ts_sid and self.player.get_state() in (vlc.State.Stopped, vlc.State.NothingSpecial)):
            log.info("Timeshift: servidor lento, tocando direto")
            self._ts_sid = None
            self.timeshift.close()
            if self.current:
                self._set_media(*self.stream)

    def _ts_active(self):
        return self._ts_sid is not None and self.confirmed

    def _ts_pos(self):
        """Ponto que está na tela, em segundos desde que o canal abriu."""
        return self._ts_origin + max(0, self.player.get_time()) / 1000

    def _ts_live_point(self):
        """Onde fica o "ao vivo": três pedaços antes do fim do que já foi guardado
        (com menos o VLC fica esperando a lista crescer antes de começar)."""
        _start, end = self.timeshift.span()
        return max(0.0, end - 3 * self.timeshift.target())

    def _ts_behind(self):
        """Segundos atrás do ao vivo (0 = ao vivo)."""
        base = self._paused_at if self._paused_at is not None else self._ts_pos()
        return max(0.0, self._ts_live_point() - base)

    def _ts_open_at(self, pos):
        """Toca a partir do pedaço que contém pos. O VLC começa sempre do início da lista local,
        então nunca precisa reposicionar dentro de um canal ao vivo (o que trava às vezes)."""
        # um pedaço antes: o VLC às vezes começa no segundo pedaço da lista, e assim nada se perde
        url, start = self.timeshift.url_at(pos - self.timeshift.target())
        if not url:
            return
        self._ts_origin = start
        self._paused_at = None
        self._set_media(url, [LIVE_DELAY_OPT])
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "pause")
        QTimer.singleShot(1500, self._ts_status)

    def seek_relative(self, seconds):
        if self.tvcast.playing:   # passando na TV: os botões do PC mandam na TV
            if not self.tvcast.seek_by(seconds):
                self._info("Canal ao vivo na TV: dá para pausar, mas não voltar ou avançar.", 5)
            return
        if self.vod:
            if self.confirmed and not self.vod["ended"]:
                self.player.set_time(max(0, self.player.get_time() + int(seconds * 1000)))
            return
        if not self._ts_active():
            return self._info("Este canal não permite voltar ou avançar." if self.current else "")
        base = self._paused_at if self._paused_at is not None else self._ts_pos()
        start, _end = self.timeshift.span()
        self._ts_open_at(min(max(start, base + seconds), self._ts_live_point()))

    def go_live(self):
        if self.vod:
            if self.vod["live"]:
                self.play(self.vod["live"], force=True)
            return
        if self._ts_active():
            self._ts_open_at(self._ts_live_point())

    def _ts_buttons(self):
        on = self._ts_active()
        vod = bool(self.vod)
        for b in (self.back_btn, self.fwd_btn):
            b.setEnabled(on or vod)
        self.live_btn.setEnabled(on or bool(vod and self.vod["live"]))
        self.clip_btn.setEnabled(on)
        self.seek_row.setVisible(on or vod)
        self.seek.setToolTip("Arraste ou clique para ir a qualquer ponto" if vod else
                             "Arraste ou clique para ir a qualquer ponto do que foi guardado")

    def _clip_menu(self):
        if not self._ts_active():
            return
        start, _end = self.timeshift.span()
        pos = self._paused_at if self._paused_at is not None else self._ts_pos()
        kept = pos - start
        menu = QMenu(self)
        for minutes in (1, 5, 10, 30):
            act = menu.addAction(f"Últimos {minutes} minuto{'s' if minutes > 1 else ''}")
            act.setEnabled(kept >= minutes * 60 * 0.5)
            act.triggered.connect(lambda _c=False, m=minutes: self._save_clip(pos - m * 60, pos))
        menu.addAction(f"Tudo o que foi guardado ({int(kept // 60)} min {int(kept % 60)} s)",
                       lambda: self._save_clip(start, pos))
        menu.exec(QCursor.pos())

    def _save_clip(self, start, end):
        ext = ".mp4" if self.timeshift.fmp4() and not self.timeshift.session.audio else ".ts"
        path = clip_path(self.current, ext)
        self._info("Salvando o trecho…", 4)
        self.timeshift.export(max(0.0, start), end, path)

    def _clip_saved(self, path, error):
        if error:
            return self._info(f"<span style='color:{T['bad']}'>Não deu para salvar o trecho: {error}</span>", 10)
        folder = QUrl.fromLocalFile(str(Path(path).parent)).toString()
        self._info(f"Trecho salvo em Vídeos · <a href='{folder}' style='color:{T['accent']}'>abrir pasta</a>", 10)

    @staticmethod
    def _fmt_behind(sec):
        m, s = divmod(int(max(0, sec)), 60)
        return f"-{m}:{s:02d}" if sec >= 1 else "ao vivo"

    def _seek_update(self):
        """Barra de tempo: do mais antigo guardado (esquerda) até o ao vivo (direita)."""
        if not self._ts_active() or self.seek.isSliderDown():
            return
        start, _end = self.timeshift.span()
        live = self._ts_live_point()
        pos = self._paused_at if self._paused_at is not None else self._ts_pos()
        self.seek.blockSignals(True)
        self.seek.setRange(int(start), max(int(start) + 1, int(live)))
        self.seek.setValue(int(min(max(pos, start), live)))
        self.seek.blockSignals(False)
        self.seek_pos_lbl.setText(self._fmt_behind(live - pos))
        kept = live - start
        self.seek_end_lbl.setText(f"{int(kept // 60)}:{int(kept % 60):02d} guardados")

    def _seek_preview(self, value):
        if self.vod or self.tvcast.playing:
            return self.seek_pos_lbl.setText(self._fmt_clock(value))
        self.seek_pos_lbl.setText(self._fmt_behind(self.seek.maximum() - value))

    def _seek_released(self):
        if self.tvcast.playing:
            self.tvcast.seek_to(float(self.seek.value()))
            return
        if self.vod:
            if self.confirmed and not self.vod["ended"]:
                old = self.player.get_time() / 1000
                target = float(self.seek.value())
                self.player.set_time(int(target * 1000))
                self._maybe_learn_intro(old, target)
            return
        if self._ts_active():
            self._ts_open_at(float(self.seek.value()))

    def _ts_status(self):
        """Mostra "Ao vivo" ou quanto está atrás, e quanto o buffer já guardou."""
        if not self._ts_active():
            return
        kept = self.timeshift.buffered()
        self.live_btn.setToolTip(f"Ir para o ao vivo (Ctrl+End)\nGuardando os últimos "
                                 f"{self.cfg['timeshift_minutes']} min — já tem {int(kept // 60)} min "
                                 f"{int(kept % 60)} s")
        self._seek_update()
        behind = self._ts_behind()
        if self._paused_at is not None:
            m, s = divmod(int(behind), 60)
            self._set_status(f"❚❚ Pausado — {m}:{s:02d} atrás do ao vivo", "warn")
        elif behind > 2 * self.timeshift.target() + 5:  # folga: recarregar leva alguns segundos
            m, s = divmod(int(behind), 60)
            self._set_status(f"◷ {m}:{s:02d} atrás do ao vivo", "warn")
        elif self._status[0].startswith(("◷", "❚❚")):
            self._set_status("● Ao vivo", "ok")

    def _replay(self):
        if self.current:
            self.play(self.current, auto=True, force=True, stream=self.stream)

    def _update_now_info(self):
        ch = self.current
        text, color = self._status
        extra = [x for x in ((ch.group, ch.quality) if ch else ()) if x]
        status_html = (f"<span style='color:{T.get(color, color)}'>{text}</span>"
                       + (f"  <span style='color:{T['muted']}'>·  {'  ·  '.join(extra)}</span>" if extra else ""))
        if self.num_buffer:
            title = f"Canal {self.num_buffer}_"
        else:
            title = ch.name if ch else ("Mosaico aberto" if self.mosaic else "Nenhum canal")
        self.now_title.setText(title)
        self.now_status.setText(status_html if ch else "")
        epg_txt, frac = "", None
        if ch and self.vod:
            epg_txt = self.vod["info"]
        elif ch and self.cfg["epg_enabled"]:
            cur, nxt = self.epg.now_next(ch)
            if cur:
                epg_txt = f"Agora: <b>{cur[2]}</b>  ({hm(cur[0])}–{hm(cur[1])})"
                frac = (time.time() - cur[0]) / max(1, cur[1] - cur[0])
            if nxt:
                epg_txt += ("   ·   " if epg_txt else "") + f"Depois: {nxt[2]} ({hm(nxt[0])})"
        self.now_epg.setText(epg_txt)
        self.now_epg.setVisible(bool(epg_txt))
        self.epg_bar.setVisible(frac is not None)
        if frac is not None:
            self.epg_bar.setValue(int(min(1, max(0, frac)) * 1000))
        pm = self.logos.get(ch.logo) if ch else None
        if pm:
            self.now_logo.setPixmap(pm.scaled(70, 42, Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))
        else:
            self.now_logo.setPixmap(icon("tv", "muted", 26).pixmap(26, 26))
        self.now_logo.setStyleSheet(f"background:{T['logo_bg']};border-radius:8px;")
        # controles da tela cheia e janela flutuante
        self.overlay.title.setText(title)
        self.overlay.status.setText(status_html if ch else "")
        self.overlay.epg.setText(epg_txt)
        self.overlay.epg.setVisible(bool(epg_txt))
        self.overlay.logo.setPixmap(pm.scaled(80, 50, Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation) if pm else
                                    icon("tv", "#b8bfcf", 30).pixmap(30, 30))
        if self.pip:
            self.pip.set_title(title)

    def _set_status(self, text, color):
        self._status = (text, color)
        self._update_now_info()

    def _show_marquee(self, text, size=30, position=5, timeout=4000):
        p = self.player
        M = vlc.VideoMarqueeOption
        p.video_set_marquee_int(M.Enable, 1)
        p.video_set_marquee_int(M.Size, size)
        p.video_set_marquee_int(M.Position, position)  # 5 = topo-esquerda, 6 = topo-direita
        p.video_set_marquee_int(M.X, 24)
        p.video_set_marquee_int(M.Y, 20)
        p.video_set_marquee_int(M.Opacity, 235)
        p.video_set_marquee_int(M.Timeout, timeout)
        p.video_set_marquee_string(M.Text, text)

    def _monitor_tick(self):
        if not self.current:
            return
        if self.vod:
            return self._vod_tick()
        st = self.player.get_state()
        now = time.monotonic()
        if st in (vlc.State.Error, vlc.State.Ended):
            return self._on_fail("sem sinal" if st == vlc.State.Ended else "erro ao abrir")
        if st == vlc.State.Paused:
            self.last_progress = now
            self._ts_status()  # o "atrás do ao vivo" continua aumentando durante a pausa
            return
        t = self.player.get_time()
        if not self.confirmed:
            if st == vlc.State.Playing and (self.player.has_vout() or t > 800):
                self.confirmed = True
                self.fail_streak = 0
                self.health.opened(self.current.url, now - self.started_at)
                self.last_time, self.last_progress = t, now
                self._mark(self.current.url, "ok")
                self._remember_stream()
                if self.explore_btn.isChecked():
                    self.explored.add(self.current.url)
                self._set_status("● Ao vivo", "ok")
                self.video.set_message("")
                self.player.audio_set_volume(self.vol.value())
                self._ts_buttons()
                self._apply_saved_tracks()
                url = self.current.url  # faixas de áudio e legenda às vezes só aparecem depois de alguns segundos
                QTimer.singleShot(3000, lambda: self.current and self.current.url == url and self._apply_saved_tracks())
                num = self.numbers.get(self.current.url)
                self._show_marquee(f"{num}  {self.current.name}" if num else self.current.name)
                self._update_count()
            elif now - self.started_at > CONNECT_TIMEOUT:
                self._on_fail("não respondeu")
            return
        if t != self.last_time:
            self.last_time, self.last_progress = t, now
            if self._status[0].startswith("↻"):
                self._set_status("● Ao vivo", "ok")
            self._ts_status()
        elif now - self.last_progress > STALL_TIMEOUT:
            if not self.retried:  # uma tentativa de reconexão antes de desistir
                self.retried = True
                self.speed.run("travou")   # a culpa é da internet ou do link?
                self.health.stalled(self.current.url)
                self._set_status("↻ Reconectando…", "warn")
                self.player.stop()
                self.player.play()
                self.started_at = now
                self.confirmed = False
            else:
                self._on_fail("travou")

    def _on_fail(self, reason):
        ch = self.current
        log.warning("Canal falhou: %s (%s)", ch.name, reason)
        if self.confirmed:
            self.health.stalled(ch.url)
        else:
            self.health.failed(ch.url)
        if not self.explore_btn.isChecked() and self._try_alternative(ch):
            return
        self._mark(ch.url, "dead")
        if self.explore_btn.isChecked():
            self.player.stop()
            self._set_status(f"✕ Offline ({reason}) — explorando o próximo…", "bad")
            self.video.set_message(f"{ch.name} está offline — indo para o próximo…")
            self.confirmed = True
            self.last_progress = float("inf")
            QTimer.singleShot(350, lambda: self.current is ch and self._explore_next())
            return
        self._update_count()
        self.player.stop()
        self.fail_streak += 1
        pool = self._zap_pool() if self.zap_btn.isChecked() else None
        if self.skip_cb.isChecked() and self.fail_streak < MAX_CONSECUTIVE_FAILS and len(pool or self.visible) > 1:
            self._set_status(f"✕ Offline ({reason}) — pulando…", "bad")
            self.video.set_message(f"{ch.name} está offline — indo para o próximo…")
            self.confirmed = True  # evita reprocessar a falha enquanto espera o pulo
            self.last_progress = float("inf")
            QTimer.singleShot(350, lambda: self.current is ch and self.step(+1, auto=True, pool=pool))
        else:
            if self.fail_streak >= MAX_CONSECUTIVE_FAILS:
                reason += f"; {self.fail_streak} canais seguidos falharam, parei de pular"
            self._set_status(f"✕ Offline ({reason})", "bad")
            self.video.set_message(f"{ch.name} está offline")
            self.current = None
            self._update_now_info()
            self.view.viewport().update()

    # ================================================================ links alternativos
    def _link_files(self):
        keys = [k for k, *_ in src.builtin_entries()] + [src.custom_key(s) for s in self.cfg["custom_sources"]]
        files = [p for p in (src.file_for(k, self.cfg["custom_sources"]) for k in keys) if p]
        return files + [BACKUP_FILE] if BACKUP_FILE.exists() else files

    def _try_alternative(self, ch):
        """Canal caiu: procura o mesmo canal em outro link (de qualquer lista) antes de desistir."""
        self._alt_tried.add(self.stream[0])
        if len(self._alt_tried) > MAX_ALT_TRIES:
            return False
        if self.links.by_key is None:
            self._set_status("↻ Procurando outro link deste canal…", "warn")
            QApplication.processEvents()
            self.links.build(self._link_files())
        alts = self.links.alternatives(ch, self._alt_tried, lambda u: self.status_of(u) == "dead")
        if not alts:
            return False
        alt = alts[0]
        self._alt_tried.add(alt.url)
        self.play(ch, auto=True, force=True, stream=(alt.url, alt.opts))
        self._set_status(f"↻ Link fora do ar — tentando outro ({len(self._alt_tried) - 1}/{MAX_ALT_TRIES})…", "warn")
        return True

    def _remember_stream(self):
        """Guarda o link que funcionou para o canal abrir direto por ele da próxima vez."""
        ch, (url, opts) = self.current, self.stream
        known = self.cfg["alt_links"]
        if url != ch.url:
            if known.get(ch.url, {}).get("url") != url:
                known[ch.url] = {"url": url, "opts": list(opts)}
                self._info(f"Link de <b>{ch.name}</b> estava fora do ar: trocado automaticamente por outro "
                           "que funciona.", 8)
        elif ch.url in known:
            known.pop(ch.url)  # o link original voltou

    def step(self, delta, auto=False, random_pick=False, pool=None):
        seq = pool if pool else self.visible
        if not seq:
            return
        skip = self.skip_cb.isChecked()
        cur_url = self.current.url if self.current else None
        candidates = [c for c in seq if not (skip and self.status_of(c.url) == "dead") or c.url == cur_url]
        if auto and skip:  # troca automática: evita os canais que costumam falhar, se houver outros
            steady = [c for c in candidates if self.health.level(c.url) != 1 or c.url == cur_url]
            if any(c.url != cur_url for c in steady):
                candidates = steady
        if not candidates:
            self._set_status("✕ Nenhum canal disponível nesta lista", "bad")
            return
        if random_pick:
            options = [c for c in candidates if c.url != cur_url] or candidates
            return self.play(random.choice(options), auto=auto, force=True)
        urls = [c.url for c in seq]
        idx = urls.index(cur_url) if cur_url in urls else (-1 if delta > 0 else 0)
        n = len(seq)
        cand_urls = {c.url for c in candidates}
        for k in range(1, n + 1):
            c = seq[(idx + delta * k) % n]
            if c.url in cand_urls and c.url != cur_url:
                return self.play(c, auto=auto, force=True)

    def toggle_pause(self):
        if self.tvcast.playing:
            paused = self.tvcast.toggle_pause()
            for b in (self.play_btn, self.overlay.play_btn):
                set_btn_icon(b, "play" if paused else "pause")
            return
        if not self.current:
            return self.step(+1)
        if self.vod:
            if self.vod["ended"] or self.player.get_state() in (vlc.State.Stopped, vlc.State.Error,
                                                                vlc.State.Ended, vlc.State.NothingSpecial):
                return self._vod_restart()
            paused = self.player.get_state() != vlc.State.Paused
            self.player.pause()
            if paused:
                self._save_resume()
            for b in (self.play_btn, self.overlay.play_btn):
                set_btn_icon(b, "play" if paused else "pause")
            return
        if self.player.get_state() in (vlc.State.Stopped, vlc.State.Error, vlc.State.Ended,
                                       vlc.State.NothingSpecial):
            return self.play(self.current, force=True)
        resuming = self.player.get_state() == vlc.State.Paused
        if self._ts_active():
            # com o buffer: pausa normal; ao continuar, toca de novo a partir do ponto da pausa
            # (despausar um canal ao vivo faria o VLC pular para perto do "agora")
            if resuming and self._paused_at is not None:
                return self._ts_open_at(self._paused_at)
            self._paused_at = self._ts_pos()
            self.player.pause()
            for b in (self.play_btn, self.overlay.play_btn):
                set_btn_icon(b, "play")
            return self._ts_status()
        self.player.pause()
        paused = not resuming
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "play" if paused else "pause")

    def stop(self):
        self._save_resume()
        self._record_watch()
        self.vod = None
        self.player.stop()
        self.timeshift.close_all()
        self._ts_sid = None
        self._ts_buttons()
        self.explore_btn.setChecked(False)
        if self.current and self.session_status.get(self.current.url) == "loading":
            self.session_status.pop(self.current.url)
        self.current = None
        self.zap_btn.setChecked(False)
        self._status = ("", "muted")
        set_btn_icon(self.play_btn, "play")
        self.video.set_message("Escolha um canal na lista")
        self.subs.clear()
        self._update_now_info()
        self.view.viewport().update()

    def _set_volume(self, v):
        if self.tvcast.playing:   # mexe a partir do volume em que a TV estava, sem pulo
            base = self.tvcast.volume0
            if base is None:
                base = round(self._tv_pc_vol0 * TV_VOLUME_SCALE)
            self.tvcast.set_volume(min(TV_VOLUME_MAX, max(0, round(base + (v - self._tv_pc_vol0) * TV_VOLUME_SCALE))))
        self.cfg["volume"] = v
        self.player.audio_set_volume(v)
        self.audio.volume = v / 100
        if v and self.player.audio_get_mute():
            self.player.audio_set_mute(False)
        for b in (self.mute_btn, self.overlay.mute_btn):
            set_btn_icon(b, "mute" if v == 0 else "volume")
        self._caption_sound_notice()
        for s in (self.vol, self.overlay.vol):
            if s.value() != v:
                s.blockSignals(True)
                s.setValue(v)
                s.blockSignals(False)

    def toggle_mute(self):
        if self.tvcast.playing:
            self._tv_muted = not self._tv_muted
            self.tvcast.set_mute(self._tv_muted)
            for b in (self.mute_btn, self.overlay.mute_btn):
                set_btn_icon(b, "mute" if self._tv_muted else "volume")
            return
        m = not (self.audio.muted if self.audio.attached else self.player.audio_get_mute() == 1)
        self.player.audio_set_mute(m)
        self.audio.muted = m
        for b in (self.mute_btn, self.overlay.mute_btn):
            set_btn_icon(b, "mute" if m else "volume")
        self._caption_sound_notice(m)

    # ================================================================ zapping
    def _zap_pool(self):
        if self.zap_favs_cb.isChecked():
            return [Channel.from_dict(f) for f in self.cfg["favorites"]] or None
        return None

    def _toggle_zap(self, on):
        if on and self.explore_btn.isChecked():
            self.explore_btn.setChecked(False)
        self.zap_bar.setVisible(on)
        if self.overlay.zap_btn.isChecked() != on:
            self.overlay.zap_btn.blockSignals(True)
            self.overlay.zap_btn.setChecked(on)
            self.overlay.zap_btn.blockSignals(False)
        if on:
            self.zap_left = self.zap_spin.value()
            if not self.current:
                self.step(+1, auto=True, random_pick=self.zap_mode.currentIndex() == 1, pool=self._zap_pool())
        else:
            self.zap_lbl.setText("")
            self._uncheck_minute()
        self._zap_render()

    def _toggle_minute(self, on):
        """Rolagem automática: zapping sequencial pela lista, trocando a cada 1 minuto."""
        if on:
            self.zap_spin.setValue(60)
            self.zap_mode.setCurrentIndex(0)
            if self.zap_btn.isChecked():
                self.zap_left = 60
                self._zap_render()
            else:
                self.zap_btn.setChecked(True)
        elif self.zap_btn.isChecked():
            self.zap_btn.setChecked(False)

    def _uncheck_minute(self):
        if self.minute_btn.isChecked():
            self.minute_btn.blockSignals(True)
            self.minute_btn.setChecked(False)
            self.minute_btn.blockSignals(False)

    def _zap_tick(self):
        if self.vod:
            return
        exploring = self.explore_btn.isChecked()
        if not (self.zap_btn.isChecked() or exploring) or not self.current or not self.confirmed:
            return  # só conta tempo enquanto o canal está realmente tocando
        if self.player.get_state() == vlc.State.Paused:
            return
        self.zap_left -= 1
        if self.zap_left <= 0:
            if exploring:
                self._explore_next()
            else:
                self.step(+1, auto=True, random_pick=self.zap_mode.currentIndex() == 1, pool=self._zap_pool())
        self._zap_render()

    def _zap_render(self):
        total = self.zap_spin.value()
        self.zap_bar.setRange(0, total)
        self.zap_bar.setValue(max(0, total - self.zap_left))
        if self.zap_btn.isChecked() or self.explore_btn.isChecked():
            self.zap_lbl.setText(f"{max(0, self.zap_left)}s")

    # ================================================================ modo Explorar
    def _toggle_explore(self, on):
        if on and self._kids_block():
            self.explore_btn.setChecked(False)
            return
        if on and self.zap_btn.isChecked():
            self.zap_btn.setChecked(False)
        self.zap_bar.setVisible(on)
        if on:
            self._explore_next()
        else:
            self.zap_lbl.setText("")
            self.info_lbl.setText("")
            self.explored.save()
        self._zap_render()

    def _explore_order(self):
        return [k for k, *_ in src.builtin_entries()] + [src.custom_key(s) for s in self.cfg["custom_sources"]]

    def _explore_next(self, restarted=False):
        """Próximo canal ainda não visto, atravessando todas as listas; a lista rola acompanhando."""
        order = self._explore_order()
        if self.explore_cat not in order:
            self.explore_cat = self.category if self.category in order else order[0]
            self.explore_idx = -1
        first = order.index(self.explore_cat)
        cur_url = self.current.url if self.current else None
        for step_n in range(len(order) + 1):
            key = order[(first + step_n) % len(order)]
            chans = self._load_category(key)
            start = self.explore_idx + 1 if step_n == 0 else 0
            for i in range(start, len(chans)):
                c = chans[i]
                if c.url in self.explored or c.url == cur_url or self.status_of(c.url) == "dead":
                    continue
                self.explore_cat, self.explore_idx = key, i
                self.cfg["explore_pos"] = [key, i]
                if self.category != key or self.search.text() or self.group_box.currentIndex() > 0:
                    self.search.blockSignals(True)
                    self.search.clear()
                    self.search.blockSignals(False)
                    self.group_box.setCurrentIndex(0)
                    self._select_category(key)
                self.play(c, auto=True, force=True)
                self._select_current_in_view()
                self.info_lbl.setText(f"<span style='color:{T['accent']}'>🧭 Explorando</span> "
                                      f"<b>{self._label_for(key)}</b> · canal {i + 1} de {len(chans)} · "
                                      f"{len(self.explored)} já vistos")
                return
        if restarted:
            self.explore_btn.setChecked(False)
            return self._info("Nenhum canal disponível para explorar agora (listas ainda baixando?).")
        self.explored.clear()
        self.explore_cat, self.explore_idx = order[0], -1
        self._info("🎉 Você já explorou todos os canais! Recomeçando do início.", 10)
        self._explore_next(restarted=True)

    # ================================================================ relógio (1s): zapping, timer, gravação, EPG
    def _clock_tick(self):
        self._zap_tick()
        now = time.time()
        if now - self._dead_checked >= 600:
            self._dead_checked = now
            self._expire_dead()
        if self.sleep_deadline:
            rem = self.sleep_deadline - now
            if rem <= 0:
                self.sleep_deadline = None
                self.close()
                return
            self.sleep_lbl.setText(f"{math.ceil(rem / 60)} min" if rem > 60 else f"{int(rem)} s")
            if rem <= 60 and not self._sleep_warned:
                self._sleep_warned = True
                self._show_marquee("Desligando em 1 minuto…", timeout=6000)
                self._info("O timer vai fechar o Pudim em 1 minuto.")
        if self.recorder.active:
            if self.recorder.failed():
                self.rec_btn.setChecked(False)
                self.recorder.stop()
                self._info(f"<span style='color:{T['bad']}'>A gravação falhou (canal fora do ar?)</span>")
            else:
                e = self.recorder.elapsed()
                mb = self.recorder.size() / 1e6
                self.info_lbl.setText(f"<span style='color:{T['bad']}'>● REC</span> {e // 60:02d}:{e % 60:02d}"
                                      f" · {self.recorder.ch.name} · {mb:.0f} MB")
        if int(now) % 5 == 0:
            self._check_schedule(now)
        if int(now) % 30 == 0:
            self._check_games(now)
        if int(now) % 600 == 0:
            self._maybe_auto_scan()
        if self.remote.running:
            self._remote_state()
        if int(now) % 30 == 0:
            self._update_now_info()
            self.view.viewport().update()

    # ================================================================ modo infantil
    def _all_categories(self):
        out = list(src.builtin_entries())
        out += [(src.custom_key(s), s["name"], "folder") for s in self.cfg["custom_sources"]]
        return out

    def _kids_button_text(self):
        text = "Sair do modo infantil" if self.cfg["kids"] else "Modo infantil"
        for b, t in self._side_btns:
            if t in ("Modo infantil", "Sair do modo infantil"):
                b.setText("" if self._compact else "  " + text)
                b.setToolTip(text if self._compact else "")
                self._side_btns[self._side_btns.index((b, t))] = (b, text)
                break

    def toggle_kids(self):
        if self.cfg["kids"]:
            pin, ok = QInputDialog.getText(self, "Sair do modo infantil", "Senha:", QLineEdit.EchoMode.Password)
            if not ok:
                return
            if pin_hash(pin.strip()) != self.cfg["kids_pin"]:
                log.warning("Modo infantil: senha errada")
                return self._info(f"<span style='color:{T['bad']}'>Senha errada.</span>", 5)
            self.cfg["kids"] = False
            log.info("Modo infantil desligado")
        else:
            cats = [(k, label) for k, label, _ic in self._all_categories()]
            if KidsDialog(self.cfg, cats, self).exec() != QDialog.DialogCode.Accepted:
                return
            self.cfg["kids"] = True
            self.explore_btn.setChecked(False)
            log.info("Modo infantil ligado: %s", ", ".join(self.cfg["kids_cats"]))
        self.cfg.save()
        self._kids_button_text()
        self._build_nav()
        self._select_category(self.cfg["kids_cats"][0] if self.cfg["kids"] else self.cfg["last_category"])
        self.home.set_catalog(self.catalog)
        if self.cfg["kids"] and self.current and not any(c.url == self.current.url for c in self.all_channels):
            self.stop()  # o canal que estava tocando não é de uma categoria liberada

    # ================================================================ controle pelo celular
    def open_remote(self):
        from PyQt6.QtWidgets import QDialog, QVBoxLayout
        dlg = QDialog(self)
        dlg.setWindowTitle("Controle pelo celular")
        v = QVBoxLayout(dlg)
        v.setContentsMargins(20, 16, 20, 16)
        on = QCheckBox("Ligar o controle pelo celular")
        on.setChecked(self.remote.running)
        qr = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        url = QLabel(alignment=Qt.AlignmentFlag.AlignCenter, objectName="muted")
        url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        tip = QLabel("Aponte a câmera do celular para o código (o celular precisa estar no mesmo Wi-Fi deste PC). "
                     "Se o Windows perguntar sobre o firewall, permita em <b>redes privadas</b>. Usa VPN (Surfshark, "
                     "NordVPN…)? Ative nela a opção de <b>permitir acesso à rede local</b>.",
                     wordWrap=True, objectName="muted")

        def refresh():
            if self.remote.running:
                qr.setPixmap(qr_pixmap(self.remote.url(), 260))
                text = self.remote.url()
                others = self.remote.other_urls()
                if others:
                    text += "<br><br>Não abriu no celular? Digite um destes no navegador dele:<br>" + "<br>".join(others)
                url.setText(text)
            else:
                qr.setPixmap(QPixmap())
                qr.setText("Desligado")
                url.setText("")

        def toggle(checked):
            ok = self.remote.start() if checked else (self.remote.stop() or True)
            if checked and not ok:
                on.setChecked(False)
                self._info(f"<span style='color:{T['bad']}'>Não foi possível ligar: a porta já está em uso.</span>")
            self.cfg["remote"] = self.remote.running
            refresh()

        def new_key():
            import secrets
            self.remote.key = self.cfg["remote_key"] = secrets.token_urlsafe(6)
            refresh()
        on.toggled.connect(toggle)
        regen = make_btn(None, "O QR antigo para de funcionar (útil se alguém de fora o tiver lido)",
                         new_key, kind="", text="Gerar novo código")
        for w in (on, qr, url, tip, regen):
            v.addWidget(w)
        refresh()
        dlg.exec()

    def _remote_state(self):
        st = self.player.get_state()
        cats = [(src.FAV_KEY, "Favoritos"), (src.RECENT_KEY, "Recentes")]
        cats += [(k, label) for k, label, _ic in self._all_categories()]
        if self.cfg["kids"]:
            cats = [c for c in cats if c[0] in self.cfg["kids_cats"]]
        self.remote.state = {
            "name": self.current.name if self.current else "",
            "url": self.current.url if self.current else "",
            "status": self._status[0],
            "paused": st == vlc.State.Paused,
            "muted": self.audio.muted if self.audio.attached else self.player.audio_get_mute() == 1,
            "volume": self.vol.value(),
            "cc": self.cc_btn.isChecked(),
            "dub": self.dub_btn.isChecked(),
            "cat_key": self.category,
            "cats": cats,
            "channels": [{"name": c.name, "url": c.url, "num": self.numbers.get(c.url, "")}
                         for c in self.visible[:800]],
        }

    def _remote_cmd(self, cmd, arg):
        log.info("Celular: %s %s", cmd, arg)
        if cmd in ("prev", "next"):
            self.step(-1 if cmd == "prev" else +1)
        elif cmd == "pause":
            self.toggle_pause()
        elif cmd in ("back", "fwd"):
            self.seek_relative(-30 if cmd == "back" else 30)
        elif cmd == "live":
            self.go_live()
        elif cmd == "mute":
            self.toggle_mute()
        elif cmd == "vol" and arg.isdigit():
            self.vol.setValue(int(arg))
        elif cmd == "cc":
            self.cc_btn.toggle()
        elif cmd == "dub":
            self.dub_btn.toggle()
        elif cmd == "fullscreen":
            self.toggle_fullscreen()
        elif cmd == "play" and arg.isdigit() and int(arg) < len(self.visible):
            self.play(self.visible[int(arg)])
        elif cmd == "cat" and arg and (not self.cfg["kids"] or arg in self.cfg["kids_cats"]):
            self._select_category(arg)
        self._remote_state()

    # ================================================================ lembretes e gravações agendadas
    REMIND_BEFORE = 60           # aviso 1 min antes
    RECORD_BEFORE = 60           # gravação começa 1 min antes...
    RECORD_AFTER = 120           # ...e termina 2 min depois (programas costumam atrasar)

    def schedule_items(self):
        return sorted(self.cfg["schedule"], key=lambda i: i["start"])

    def scheduled_kinds(self, ch, start):
        return {i["kind"] for i in self.cfg["schedule"] if i["ch"]["url"] == ch.url and i["start"] == start}

    def toggle_schedule(self, kind, ch, start, stop, title):
        items = self.cfg["schedule"]
        found = [i for i in items if i["kind"] == kind and i["ch"]["url"] == ch.url and i["start"] == start]
        if found:
            self.cancel_schedule(found[0])
            return False
        items.append({"kind": kind, "ch": ch.__dict__.copy(), "start": start, "stop": stop, "title": title,
                      "state": "waiting"})
        self.cfg.save()
        log.info("Agendado (%s): %s em %s às %s", kind, title, ch.name, time.strftime("%d/%m %H:%M",
                                                                                  time.localtime(start)))
        return True

    def cancel_schedule(self, item):
        if item.get("state") == "recording" and self.recorder.active:
            self._stop_scheduled_recording(item)
        if item in self.cfg["schedule"]:
            self.cfg["schedule"].remove(item)
            self.cfg.save()

    def _notify(self, title, text, ch=None, action=None):
        """Aviso do Windows (canto da tela); clicar nele leva ao canal (ou faz action)."""
        from PyQt6.QtWidgets import QSystemTrayIcon
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if not getattr(self, "tray", None):
            self.tray = QSystemTrayIcon(app_icon(), self)
            self.tray.setToolTip(APP_NAME)
            self.tray.messageClicked.connect(self._notify_clicked)
            self.tray.show()
        self._notify_ch = ch
        self._notify_action = action
        self.tray.showMessage(title, text, app_icon(), 15000)

    def _notify_clicked(self):
        ch = getattr(self, "_notify_ch", None)
        action = getattr(self, "_notify_action", None)
        if action:
            self.showNormal() if self.isMinimized() else None
            self.raise_()
            self.activateWindow()
            return action()
        if ch:
            self.showNormal() if self.isMinimized() else None
            self.raise_()
            self.activateWindow()
            self.play(ch)

    def _check_schedule(self, now):
        changed = False
        for item in list(self.cfg["schedule"]):
            ch = Channel.from_dict(item["ch"])
            if item["kind"] == "remind":
                if now >= item["start"] - self.REMIND_BEFORE:
                    if now < item["stop"]:
                        self._notify(f"Vai começar: {item['title']}",
                                     f"{ch.name} às {time.strftime('%H:%M', time.localtime(item['start']))}"
                                     " — clique para assistir", ch)
                        self._info(f"🔔 {item['title']} vai começar em {ch.name}", 15)
                    self.cfg["schedule"].remove(item)
                    changed = True
            elif item["state"] == "waiting" and now >= item["start"] - self.RECORD_BEFORE:
                if now >= item["stop"]:
                    self.cfg["schedule"].remove(item)  # o programa já acabou (o programa estava fechado)
                    changed = True
                elif self.recorder.active:
                    log.warning("Gravação agendada de %s não começou: já há outra gravação", item["title"])
                    self._notify("Gravação não começou", f"{item['title']}: já há outra gravação em andamento")
                    self.cfg["schedule"].remove(item)
                    changed = True
                else:
                    self.record_channel(ch)
                    item["state"] = "recording"
                    changed = True
                    log.info("Gravação agendada começou: %s em %s", item["title"], ch.name)
                    self._notify("Gravando", f"{item['title']} em {ch.name}")
            elif item["state"] == "recording" and now >= item["stop"] + self.RECORD_AFTER:
                self._stop_scheduled_recording(item)
                self.cfg["schedule"].remove(item)
                changed = True
        if changed:
            self.cfg.save()

    # ================================================================ jogos (agenda esportiva tirada do guia)
    def _sports_rebuild(self):
        """Refaz os jogos de hoje e amanhã e em quais canais das suas listas cada um passa."""
        now = time.time()
        self._sports, self._sports_at = [], now
        if not self.epg.has_data():
            return
        t0 = time.monotonic()
        games = sports.find_games(self.epg.guide, now - 4 * 3600, now + 40 * 3600)
        keys = {k for g in games for k in g.channels}
        by_key = {}
        pool = self.catalog.items((cat.LIVE,)) if self.catalog else list(self.all_channels)
        for ch in pool:
            if media_is_video(ch):
                continue
            k = self.epg._channel_key(ch)
            if k in keys:
                by_key.setdefault(k, []).append(ch)
        for g in games:
            if g.stop <= now:
                continue
            chs, seen = [], set()
            for k in g.channels:
                for ch in by_key.get(k, []):
                    n = norm_channel_name(ch.name)
                    if n not in seen and self.status_of(ch.url) != "dead":
                        seen.add(n)
                        chs.append(ch)
            self._sports.append((g, chs))
        log.info("Jogos: %d no guia (%d nos seus canais) em %.1f s", len(self._sports),
                 sum(1 for _g, c in self._sports if c), time.monotonic() - t0)
        if self.home.state == ("sports",):
            self.home.sports.refresh()
        self.home.banner.refresh()

    def sport_games(self):
        """[(Game, canais)] que ainda não acabaram."""
        now = time.time()
        if now - self._sports_at > 1800:
            self._sports_rebuild()
        return [(g, c) for g, c in self._sports if g.stop > now]

    def watch_game(self, game, channels):
        if not channels:
            return self._info("Esse jogo passa num canal que não está nas suas listas.")
        ch = channels[0]
        if self.catalog and ch.url in self.catalog.by_url:
            return self.play_catalog(ch, self.catalog.path_of(ch))
        self.show_player()
        self.play(ch)

    def live_score(self, game):
        """(gols casa, gols fora, relógio) do jogo rolando agora, pelo placar ao vivo; None se não achar."""
        for (home, away), score in self.goals.live.items():
            if same_team(game.home, home) and same_team(game.away, away):
                return score
            if same_team(game.home, away) and same_team(game.away, home):
                return score[1], score[0], score[2]
        return None

    def _on_goal(self, e):
        if not self.cfg["goal_alerts"]:
            return
        found = None
        for g, chs in self.sport_games():
            if (same_team(g.home, e["home"]) and same_team(g.away, e["away"])) or \
                    (same_team(g.home, e["away"]) and same_team(g.away, e["home"])):
                found = (g, chs)
                break
        if found is None and self.cfg["sports_mine"]:
            return   # jogo que não passa nos seus canais
        g, chs = found if found else (None, [])
        if self.cfg["sports_mine"] and not chs:
            return
        team = e["home"] if e["scorer_home"] else e["away"]
        score = f"{e['home']} {e['hs']} x {e['as']} {e['away']}"
        who = " ".join(x for x in (e["scorer"], e["minute"]) if x)
        where = f" — {chs[0].name}: clique para ver o lance" if chs else ""
        self._notify(f"⚽ GOL! {score}", (who + " · " if who else "") + (e["league"] or "") + where,
                     action=(lambda: self.watch_goal(g, chs)) if chs else None)
        self._info(f"⚽ <b>GOL do {html_escape(team)}!</b> {html_escape(score)}" + (f" ({html_escape(who)})" if who else ""), 20)
        if self.cfg["sports_voice"]:
            self.announcer.say(f"Gol do {team}! {e['home']} {e['hs']}, {e['away']} {e['as']}.")

    def watch_goal(self, game, channels):
        """Do aviso de gol: já no canal, volta 30 s (com o buffer); senão abre o canal do jogo."""
        if self.current and any(c.url == self.current.url for c in channels):
            self.show_player()
            return self.seek_relative(-30)
        self.watch_game(game, channels)

    def game_alert_on(self, game):
        return game.key in self.cfg["sports_alerts"]

    def toggle_game_alert(self, game):
        alerts = self.cfg["sports_alerts"]
        if game.key in alerts:
            alerts.pop(game.key)
        else:
            alerts[game.key] = game.start
            self._info(f"{game.emoji} Vou avisar {self.cfg['sports_lead']} min antes de {game.teams}.", 6)
        self.cfg.save()

    def _check_games(self, now):
        cfg = self.cfg
        if not cfg["sports_auto"] and not cfg["sports_alerts"]:
            return
        done = cfg["sports_announced"]
        lead = cfg["sports_lead"] * 60
        due = []
        for g, chs in self.sport_games():
            if g.key in done or not now < g.start <= now + lead:
                continue
            if g.key in cfg["sports_alerts"] or (cfg["sports_auto"] and sports.matches_filters(g, cfg)
                                                 and (chs or not cfg["sports_mine"])):
                due.append((g, chs))
                done[g.key] = g.start
        if not due:
            return
        for d in (done, cfg["sports_alerts"]):   # esquece o que já passou
            for k in [k for k, t in d.items() if t < now - 12 * 3600]:
                d.pop(k)
        cfg.save()
        first = next((c[0] for _g, c in due if c), None)
        if len(due) == 1:
            g, chs = due[0]
            where = f" no {chs[0].name}" if chs else ""
            self._notify(f"{g.emoji} Vai começar: {g.teams}",
                         f"{g.competition + ' · ' if g.competition else ''}{hm(g.start)}{where}"
                         + (" — clique para assistir" if chs else ""), first)
        else:
            lines = [f"{hm(g.start)} {g.emoji} {g.teams}" + (f" ({c[0].name})" if c else "") for g, c in due[:4]]
            more = f"\n+{len(due) - 4} jogos" if len(due) > 4 else ""
            self._notify(f"{len(due)} jogos vão começar", "\n".join(lines) + more, first)
        g0 = due[0][0]
        self._info(f"{g0.emoji} Vai começar: <b>{g0.teams}</b>" + (f" e mais {len(due) - 1}" if len(due) > 1 else ""), 15)
        if cfg["sports_voice"]:
            for g, chs in due[:3]:
                self.announcer.say(sports.spoken(g, chs[0].name if chs else "", max(1, round((g.start - now) / 60))))
            if len(due) > 3:
                self.announcer.say(f"E mais {len(due) - 3} jogos. Veja todos na tela Jogos.")

    def _daily_tip(self):
        """Uma vez por dia: avisa uma novidade do catálogo que combina com o que você gosta."""
        cfg = self.cfg
        today = time.strftime("%Y-%m-%d")
        if not cfg["daily_tip"] or cfg["tip_day"] == today or self.catalog is None:
            return
        e = self.recommender.tip(set(cfg["tips_shown"]))
        if e is None:
            return
        from .catalog import CatalogNode, display_title
        name = display_title(e.label if isinstance(e, CatalogNode) else e.name)
        why = self.recommender.reason(e) or "Combina com o que você assiste"
        cfg["tip_day"] = today
        cfg["tips_shown"] = (cfg["tips_shown"] + [self.recommender.tip_key(e)])[-300:]
        cfg.save()
        log.info("Dica do dia: %s (%s)", name, why)

        def open_tip():
            self.go_home()
            self.home.activate(e, None)
        self._notify(f"🍮 Dica do dia: {name}", f"{why} — clique para ver", action=open_tip)
        self._info(f"🍮 Dica do dia: <b>{name}</b> — {why.lower()}. Veja em \"Novidades para você\" no Início.", 12)

    def _duck_for_announce(self, on):
        """Abaixa o som do canal enquanto o anúncio fala."""
        if on and self._duck_vol is None:
            self._duck_vol = self.player.audio_get_volume()
            if self._duck_vol > 0:
                self.player.audio_set_volume(int(self._duck_vol * 0.3))
        elif not on and self._duck_vol is not None:
            if self._duck_vol > 0:
                self.player.audio_set_volume(self._duck_vol)
            self._duck_vol = None

    def _stop_scheduled_recording(self, item):
        path = self.recorder.stop()
        self._recording_done(path)
        self.rec_btn.setChecked(False)
        self.info_lbl.setText("")
        log.info("Gravação agendada terminou: %s (%s)", item["title"], path)
        if path:
            self._notify("Gravação concluída", f"{item['title']} — salvo em Vídeos\\IPTV Player")

    # ================================================================ timer para desligar
    # ================================================================ faixas de áudio e legenda
    def _track_lists(self):
        """Faixas de áudio e de legenda do canal tocando, como [(id, nome)] (sem a opção "desligar")."""
        def names(desc):
            return [(i, n.decode("utf-8", "replace") if isinstance(n, bytes) else str(n))
                    for i, n in (desc or []) if i >= 0]
        if not self.current:
            return [], []
        return names(self.player.audio_get_track_description()), names(self.player.video_get_spu_description())

    def _tracks_menu(self):
        audio, spu = self._track_lists()
        m = QMenu(self)

        def header(text):
            m.addAction(text).setEnabled(False)

        def option(text, checked, fn):
            a = m.addAction(text, fn)
            a.setCheckable(True)
            a.setChecked(checked)

        if len(audio) < 2 and not spu:
            header("Este canal não tem outros áudios nem legendas")
        if len(audio) >= 2:
            header("Áudio")
            cur = self.player.audio_get_track()
            for i, name in audio:
                option(name, i == cur, lambda i=i, n=name: self._set_track("audio", i, n))
        if spu:
            if len(audio) >= 2:
                m.addSeparator()
            header("Legenda do canal")
            cur = self.player.video_get_spu()
            option("Desligada", cur < 0, lambda: self._set_track("spu", -1, ""))
            for i, name in spu:
                option(name, i == cur, lambda i=i, n=name: self._set_track("spu", i, n))
        m.exec(self._menu_pos(m))

    def _set_track(self, kind, track_id, name):
        """Troca a faixa e lembra a escolha para este canal."""
        if kind == "audio":
            self.player.audio_set_track(track_id)
        else:
            self.player.video_set_spu(track_id)
        if self.current:
            self.cfg["tracks"].setdefault(self.current.url, {})[kind] = name
            self.cfg.save()
        self._show_marquee(f"{'Áudio' if kind == 'audio' else 'Legenda'}: {name or 'desligada'}")

    def _next_audio_track(self):
        audio, _ = self._track_lists()
        if len(audio) < 2:
            return self._show_marquee("Este canal só tem um áudio")
        ids = [i for i, _ in audio]
        cur = self.player.audio_get_track()
        i, name = audio[(ids.index(cur) + 1) % len(ids) if cur in ids else 0]
        self._set_track("audio", i, name)

    def _apply_saved_tracks(self):
        """Volta a usar o áudio e a legenda escolhidos da última vez neste canal; destaca o botão
        quando o canal tem outras faixas."""
        audio, spu = self._track_lists()
        self.tracks_btn.setProperty("icon_color", "accent" if len(audio) >= 2 or spu else "text")
        set_btn_icon(self.tracks_btn, "tracks")
        pref = self.cfg["tracks"].get(self.current.url) if self.current else None
        if not pref:
            return
        want = pref.get("audio")
        for i, name in audio:
            if name == want and i != self.player.audio_get_track():
                self.player.audio_set_track(i)
        if "spu" in pref:
            want = pref["spu"]
            target = next((i for i, name in spu if name == want), None) if want else -1
            if target is not None and target != self.player.video_get_spu():
                self.player.video_set_spu(target)

    def _sleep_menu(self):
        m = QMenu(self)
        m.addAction("Desativado", lambda: self._set_sleep(None))
        m.addSeparator()
        for label, minutes in (("15 minutos", 15), ("30 minutos", 30), ("45 minutos", 45), ("1 hora", 60),
                               ("1 hora e meia", 90), ("2 horas", 120)):
            m.addAction(label, lambda mn=minutes: self._set_sleep(time.time() + mn * 60))
        if self.current:
            cur, _ = self.epg.now_next(self.current)
            if cur:
                m.addSeparator()
                m.addAction(f"Ao fim do programa atual ({hm(cur[1])})", lambda end=cur[1]: self._set_sleep(end))
        m.exec(self._menu_pos(m))

    def _set_sleep(self, deadline):
        self.sleep_deadline = deadline
        self._sleep_warned = False
        self.sleep_btn.setProperty("icon_color", "accent" if deadline else "text")
        set_btn_icon(self.sleep_btn, "timer")
        self.sleep_lbl.setText("")
        if deadline:
            self._info(f"O Pudim vai fechar às {hm(deadline)}.")

    # ================================================================ número do canal
    def eventFilter(self, obj, e):
        if (e.type() == QEvent.Type.KeyPress and QApplication.activeWindow() is self
                and 0x30 <= e.key() <= 0x39
                and not e.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
                and not isinstance(QApplication.focusWidget(), (QLineEdit, QAbstractSpinBox, QPlainTextEdit))):
            self._digit(e.key() - 0x30)
            return True
        return super().eventFilter(obj, e)

    def _digit(self, d):
        if len(self.num_buffer) >= 4:
            return
        self.num_buffer += str(d)
        self.num_timer.start()
        self._show_marquee(f"{self.num_buffer}_", size=64, position=6, timeout=1800)
        self._update_now_info()

    def _commit_number(self):
        n, self.num_buffer = int(self.num_buffer or 0), ""
        if 1 <= n <= len(self.all_channels):
            self.play(self.all_channels[n - 1], force=True)
        else:
            self._show_marquee(f"Canal {n} não existe nesta lista", timeout=2500)
            self._update_now_info()

    # ================================================================ buscar pelo que foi falado
    def _recording_done(self, path):
        """Gravação terminou: a IA ouve para ela entrar na busca por fala."""
        if path and self.cfg["fala_auto"]:
            self.fala.add(path)

    def open_fala(self):
        if self._kids_block():
            return
        FalaDialog(self).exec()

    def play_spoken(self, video, start):
        """Da busca por fala: abre a gravação uns segundos antes do momento achado."""
        name = os.path.splitext(os.path.basename(video))[0].replace("_", " ")
        item = Channel(name=name, url=str(video), kind="movie")
        self.play_ondemand(item, str(video), start=max(0.0, start - 3))
        self.show_player()
        self._info(f"🔎 Pulando para {self._fmt_clock(start)} — onde falaram o que você buscou.", 6)

    # ================================================================ teste de internet
    def _on_speed_result(self, res):
        """Teste feito porque o canal travou: diz se a culpa é da internet e oferece um link mais leve."""
        if res.get("reason") != "travou" or not self.current or self.vod or res.get("mbps") is None:
            return
        q = quality_of(self.current)
        need, mbps = need_for(q), res["mbps"]
        if mbps >= need:
            self._info(f"📶 Sua internet está boa ({fmt_mbps(mbps)} Mb/s) — o travamento é do link do canal.", 8)
            return
        self._info(f"📶 Sua internet caiu para {fmt_mbps(mbps)} Mb/s — pouco para canal {q} (precisa uns "
                   f"{need:.0f}). <a href='lighter' style='color:{T['accent']};text-decoration:none;"
                   f"font-weight:700'>Tentar um link mais leve</a>", 25)

    def _try_lighter_link(self):
        """Troca para outro link do mesmo canal que caiba na velocidade medida (o melhor que couber)."""
        ch = self.current
        if not ch or self.vod:
            return
        if self.links.by_key is None:
            self._set_status("↻ Procurando outro link deste canal…", "warn")
            QApplication.processEvents()
            self.links.build(self._link_files())
        mbps = (self.speed.last or {}).get("mbps") or 0
        alts = self.links.alternatives(ch, {self.stream[0]}, lambda u: self.status_of(u) == "dead")
        if not alts:
            return self._info("Não achei outro link deste canal nas suas listas.", 6)
        fits = sorted((a for a in alts if need_for(quality_of(a)) <= mbps), key=lambda a: -need_for(quality_of(a)))
        alt = fits[0] if fits else min(alts, key=lambda a: need_for(quality_of(a)))
        self.play(ch, auto=True, force=True, stream=(alt.url, alt.opts))
        self._info(f"↻ Trocando para um link {quality_of(alt)} deste canal…", 6)

    # ================================================================ foto e gravação
    def snapshot(self):
        if not self.current or not self.confirmed:
            return self._info("Nada tocando para fotografar.")
        path = snapshot_path(self.current)
        if self.player.video_take_snapshot(0, str(path), 0, 0) == 0:
            self._show_marquee("📷 Foto salva", timeout=2000)
            self._info(f"Foto salva · <a href='{QUrl.fromLocalFile(str(path.parent)).toString()}' "
                       f"style='color:{T['accent']}'>abrir pasta</a>", 8)
        else:
            self._info("Não foi possível tirar a foto.")

    def toggle_record(self):
        if self.recorder.active:
            ch, path = self.recorder.ch, self.recorder.stop()
            self.rec_btn.setChecked(False)
            self._recording_done(path)
            if path:
                self._info(f"Gravação de {ch.name} salva · <a href='{QUrl.fromLocalFile(str(path.parent)).toString()}'"
                           f" style='color:{T['accent']}'>abrir pasta</a>", 10)
        elif self.current:
            self.recorder.start(self.current)
            self.rec_btn.setChecked(True)
            self._show_marquee("● Gravando", timeout=2500)
        else:
            self.rec_btn.setChecked(False)
            self._info("Escolha um canal para gravar.")

    def record_channel(self, ch):
        if self.recorder.active:
            self._recording_done(self.recorder.stop())
        if self.current and ch.url == self.current.url and self.stream:
            ch = replace(ch, url=self.stream[0], opts=list(self.stream[1]))  # grava o link que está funcionando
        self.recorder.start(ch)
        self.rec_btn.setChecked(True)

    # ================================================================ favoritos / recentes / menu
    def toggle_fav_current(self):
        if self.current:
            self.toggle_fav(self.current)

    def toggle_fav(self, ch):
        if self.is_fav(ch.url):
            self.cfg["favorites"] = [f for f in self.cfg["favorites"] if f["url"] != ch.url]
        else:
            self.cfg["favorites"].append(ch.__dict__.copy())
        if self.current and self.current.url == ch.url:
            fav = self.is_fav(ch.url)
            set_btn_icon(self.fav_btn, "star_fill" if fav else "star", "star" if fav else "text")
        if self.category == src.FAV_KEY:
            self._select_category(src.FAV_KEY)
        self.view.viewport().update()
        self.cfg.save()

    def is_watched(self, ch):
        """Filme/episódio já assistido até o fim (ou marcado à mão como visto)."""
        pos = self.cfg["resume"].get(ch.url)
        return bool(pos) and pos[0] == -1

    def _mark_watched(self, ch, watched=True):
        """"Já assisti": marca (ou desmarca) um filme/episódio como visto, sem precisar abrir.
        Visto = some das recomendações e da fileira Continuar assistindo."""
        self.mark_watched_many([ch], watched)

    def mark_watched_many(self, items, watched=True):
        """Marca/desmarca vários de uma vez (temporada inteira, "todos até aqui"). Os horários sobem na ordem
        da lista, para o "Continuar" saber qual foi o último visto."""
        items = [ch for ch in items if ch is not None]
        if not items:
            return
        resume, now = self.cfg["resume"], time.time()
        for i, ch in enumerate(items):
            if watched:
                length = (resume.get(ch.url) or [0, 0, 0])[1] or 0
                resume[ch.url] = [-1, length, now + i * 0.001]
            else:
                resume.pop(ch.url, None)
        unmark = getattr(self, "_forget_bookmarks", None)
        if not watched and unmark:
            unmark(items)
        name = display_title(items[0].name)
        if len(items) == 1:
            self._info(f"Marquei “{name}” como já assistido. 🍮" if watched else
                       f"Desmarquei “{name}” — voltou a aparecer nas indicações.", 5)
        else:
            self._info(f"Marquei {len(items)} episódios como já assistidos. 🍮" if watched else
                       f"Desmarquei {len(items)} episódios.", 5)
        self.cfg.save()
        self.view.viewport().update()
        if getattr(self, "home", None) is not None:
            self.home.watched_changed()

    def _add_recent(self, ch):
        rec = [r for r in self.cfg["recents"] if r["url"] != ch.url]
        rec.insert(0, ch.__dict__.copy())
        self.cfg["recents"] = rec[:40]

    # ================================================================ último canal, surpresa e retrospectiva
    def _record_watch(self):
        """Soma o tempo assistido do canal atual na retrospectiva (só canais ao vivo que abriram)."""
        ch = self.current
        if not ch or self.vod or ch.kind in ("movie", "series", "episode"):
            return
        secs = time.monotonic() - getattr(self, "started_at", time.monotonic())
        if secs < 15 or not getattr(self, "confirmed", False):
            return  # ignora zaps rápidos e canais que nem chegaram a abrir
        st = self.cfg["stats"]
        e = st.get(ch.url) or {"name": ch.name, "logo": ch.logo, "secs": 0, "count": 0, "last": 0}
        e["name"], e["logo"] = ch.name, ch.logo
        e["secs"] = int(e.get("secs", 0)) + int(secs)
        e["count"] = int(e.get("count", 0)) + 1
        e["last"] = int(time.time())
        st[ch.url] = e

    def last_channel(self):
        ch = getattr(self, "_prev_ch", None)
        if ch:
            self.play(ch, force=True)
        else:
            self._info("Ainda não há um canal anterior para voltar.")

    def surprise(self):
        """Sorteia um canal da lista atual e já começa a tocar."""
        if not self.visible:
            return self._info("Abra uma lista de canais primeiro.")
        self._info("🎲 Surpresa!", 2)
        self.step(0, random_pick=True)

    def open_stats(self):
        from .dialogs import StatsDialog
        StatsDialog(self.cfg, self).exec()

    def _context_menu(self, pos):
        idx = self.view.indexAt(pos)
        if not idx.isValid():
            return
        ch = idx.data(Qt.ItemDataRole.UserRole)
        m = QMenu(self)
        m.addAction(icon("play", "text", 16), "Assistir", lambda: self.play(ch, force=True))
        if ch.kind == "movie" and self._resume_pos(ch.url):
            m.addAction(icon("refresh", "text", 16), "Assistir do começo",
                        lambda: self.play_ondemand(ch, ch.url, start=0))
        if ch.kind in ("movie", "episode"):
            r = self.cfg["resume"].get(ch.url)
            if r and r[0] == -1:
                m.addAction(icon("refresh", "text", 16), "Marcar como não assistido",
                            lambda: self._mark_watched(ch, False))
            else:
                m.addAction(icon("film", "text", 16), "Marcar como já assistido",
                            lambda: self._mark_watched(ch, True))
        cur = self.epg.now_next(ch)[0] if catchup.supports(ch) else None
        if cur and catchup.available(ch, cur[0]):
            m.addAction(icon("back", "text", 16), f"Assistir do começo: {cur[2][:40]}",
                        lambda: self.watch_program(ch, cur))
        fav = self.is_fav(ch.url)
        m.addAction(icon("star_fill" if fav else "star", "star", 16),
                    "Remover dos favoritos" if fav else "Adicionar aos favoritos", lambda: self.toggle_fav(ch))
        m.addAction(icon("record", "bad", 16), "Gravar este canal", lambda: self.record_channel(ch))
        if self.epg.schedule(ch):
            m.addAction(icon("guide", "text", 16), "Ver guia de programação",
                        lambda: GuideDialog(ch, self.epg.schedule(ch), self, on_watch=self.watch_program).exec())
        m.addSeparator()
        m.addAction(icon("link", "text", 16), "Copiar link", lambda: QGuiApplication.clipboard().setText(ch.url))
        if self.status_of(ch.url) == "dead":
            m.addAction(icon("refresh", "text", 16), "Desmarcar como offline", lambda: (
                self.session_status.pop(ch.url, None), self.cfg["dead"].pop(ch.url, None),
                self.view.viewport().update(), self._update_count()))
        m.exec(self.view.viewport().mapToGlobal(pos))

    # ================================================================ teste de lista
    # ================================================================ canais repetidos e teste automático
    def _merge_dupes(self, channels):
        """Um canal por nome/ID do guia: fica o melhor link; os outros viram reserva automática
        (os links alternativos são procurados pelo mesmo nome/ID quando o canal cai)."""
        def score(c):
            st = self.status_of(c.url)
            q = int(re.sub(r"\D", "", c.quality) or 0)
            return (st == "ok", st != "dead", q)
        extras = getattr(self, "_extra_urls", set())

        def key(c):
            if c.url in extras:  # itens da minha_lista nunca somem por "repetidos"
                return f"extra:{c.group}:{c.url}"
            if c.tvg_id:  # mesma emissora em outra qualidade: AajTak.in@SD = AajTak.in@HD
                base, _, feed = c.tvg_id.lower().partition("@")
                return f"id:{base}@{re.sub(r'(fhd|uhd|hd|sd|4k)$', '', feed)}"
            n = norm_channel_name(c.name)
            return "nome:" + n if len(n) >= 3 else "url:" + c.url
        groups, order = {}, []
        for c in channels:
            k = key(c)
            if k not in groups:
                groups[k] = c
                order.append(k)
            elif score(c) > score(groups[k]):
                groups[k] = c
        return [groups[k] for k in order], len(channels) - len(order)

    def _maybe_auto_scan(self):
        if not self.cfg["auto_scan"] or self.auto_scanner.running:
            return
        resuming = self.scan_progress.active  # rodada interrompida quando o programa foi fechado
        if not resuming and time.time() - self.cfg["last_full_scan"] < AUTO_SCAN_EVERY:
            return
        seen, targets = set(), []
        # contas Xtream ficam de fora: testar milhares de canais de uma conta paga pode bloqueá-la
        keys = [k for k, *_ in src.builtin_entries()] + [src.custom_key(s) for s in self.cfg["custom_sources"]
                                                         if not xtream.is_api_url(s["url"])]
        for key in keys:
            path = src.file_for(key, self.cfg["custom_sources"])
            if not path:
                continue
            try:
                chans = self.playlists[key][0] if key in self.playlists else parse_m3u(path)[0]
            except OSError:
                continue
            for c in chans:
                if c.url not in seen:
                    seen.add(c.url)
                    if c.url not in self.scan_progress and not weblinks.is_web_page(c.url):
                        targets.append(c)
        if not resuming:
            self.scan_progress.begin()
        if not targets:
            self._on_auto_scan_finished()
            return
        log.info("Teste automático: %d canais%s", len(targets),
                 f" (continuando; {len(seen) - len(targets)} já testados)" if resuming else "")
        self._auto_counts = [0, 0]
        self.auto_scanner.start(targets)

    def _on_auto_scan_result(self, url, ok):
        self.scan_progress.add(url)
        self.health.probed(url, ok)
        if self.current and self.current.url == url:
            return
        self._auto_counts[0 if ok else 1] += 1
        self.session_status[url] = "ok" if ok else "dead"
        if ok:
            self.cfg["dead"].pop(url, None)
        else:
            self.cfg["dead"][url] = time.time()
        if sum(self._auto_counts) % 300 == 0:
            self.view.viewport().update()

    def _on_auto_scan_finished(self):
        if self.auto_scanner.cancelled:  # programa fechando: guarda o progresso para continuar depois
            self.scan_progress.save()
            return
        ok, dead = self._auto_counts
        log.info("Teste automático terminou: %d no ar, %d fora do ar", ok, dead)
        self.cfg["last_full_scan"] = time.time()
        self.scan_progress.finish()
        self.cfg.save()
        if not self.cfg["custom_sources"]:
            self.refresh_home()   # as fileiras de canais abertos escondem os que o teste achou fora do ar
        if self.hide_dead_cb.isChecked():
            self._select_category(self.category, from_nav=None)
        else:
            self._update_count()

    def _toggle_scan(self):
        if self.scanner.running:
            self.scanner.stop()
            return
        targets = [c for c in self.visible if self.status_of(c.url) != "ok"]
        if not targets:
            return
        self.scan_btn.setText("  Parar teste")
        set_btn_icon(self.scan_btn, "stop")
        self.scanner.start(targets)

    def _on_scan_result(self, url, ok):
        self.health.probed(url, ok)
        if self.current and self.current.url == url:
            return
        self._mark(url, "ok" if ok else "dead")

    def _on_scan_finished(self):
        self.scan_btn.setText("  Testar lista")
        set_btn_icon(self.scan_btn, "check")
        if self.hide_dead_cb.isChecked():
            self._apply_filter()
        else:
            self._update_count()
        self.cfg.save()

    # ================================================================ tela cheia
    def _wire_overlay(self):
        o = self.overlay
        o.prev.connect(lambda: self.step(-1))
        o.next.connect(lambda: self.step(+1))
        o.play_pause.connect(self.toggle_pause)
        o.exit_fs.connect(self.toggle_fullscreen)
        o.mute.connect(self.toggle_mute)
        o.zap_toggled.connect(self.zap_btn.setChecked)
        o.captions_toggled.connect(self.cc_btn.setChecked)
        o.volume_changed.connect(self.vol.setValue)
        o.vol.setValue(self.vol.value())
        o.back.connect(lambda: self.seek_relative(-30))
        o.forward.connect(lambda: self.seek_relative(+30))
        o.seek.sliderMoved.connect(lambda v: (self.seek.setValue(v), self._seek_preview(v)))
        o.seek.sliderReleased.connect(lambda: (self.seek.setValue(o.seek.value()), self._seek_released()))
        o.apply_style()

    def _sync_overlay_seek(self, *_):
        """Copia a barra de tempo do player para a barra da tela cheia."""
        o = self.overlay
        if o.seek.isSliderDown():
            return
        # na tela cheia os controles do player ficam ocultos: vale se a barra estaria visível neles
        show = self.seek_row.isVisibleTo(self.controls)
        changed = show != o.seek_row.isVisibleTo(o)
        o.set_seek(show, self.seek.minimum(), self.seek.maximum(),
                   self.seek.value(), self.seek_pos_lbl.text(), self.seek_end_lbl.text())
        if changed and self.fullscreen:
            screen = self.screen() or QGuiApplication.primaryScreen()
            o.place(screen.geometry())

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        if self.fullscreen:
            self.show_player()
        for w in (self.chan_panel, self.controls):
            w.setVisible(not self.fullscreen)
        if self.fullscreen:
            self._was_maximized = self.isMaximized()
            self.showFullScreen()
            self.setFocus()
            screen = self.screen() or QGuiApplication.primaryScreen()
            self._sync_overlay_seek()
            self.overlay.place(screen.geometry())
            self._update_now_info()
            self._last_mouse = QCursor.pos()
            self._overlay_until = time.monotonic() + 3
            self.overlay.show()
            self.fs_timer.start()
            if self.current:
                self._show_marquee(self.current.name)
        else:
            self.fs_timer.stop()
            self.overlay.hide()
            self.showMaximized() if self._was_maximized else self.showNormal()

    def _fs_mouse_tick(self):
        self._sync_overlay_seek()
        pos, now = QCursor.pos(), time.monotonic()
        over = self.overlay.isVisible() and self.overlay.geometry().contains(pos)
        if pos != self._last_mouse:
            self._last_mouse = pos
            self._overlay_until = now + 3
            if not self.overlay.isVisible() and self.isActiveWindow():
                self.overlay.show()
        elif self.overlay.isVisible() and not over and (now > self._overlay_until or not self.isActiveWindow()):
            self.overlay.hide()

    # ================================================================ janela flutuante (PiP)
    def enter_pip(self):
        if self.pip:
            return
        if not self.current:
            return self._info("Escolha um canal para abrir na janela flutuante.")
        if self.fullscreen:
            self.toggle_fullscreen()
        self.pip = PipWindow()
        self.pip.restore.connect(lambda: self.exit_pip())
        self.pip.close_stop.connect(lambda: self.exit_pip(stop=True))
        self.pip.prev.connect(lambda: self.step(-1))
        self.pip.next.connect(lambda: self.step(+1))
        self.pip.show()
        self.player.stop()
        self.player.set_hwnd(int(self.pip.video.winId()))
        self._replay()
        self._update_now_info()
        self.hide()

    def show_trailer(self, title, year="", trailer_id=""):
        """Abre a janelinha do trailer por cima da página do filme (player próprio)."""
        if self._trailer is None:
            self._trailer = TrailerWindow(self.instance)
        self._trailer.open(title, year, trailer_id)

    def _close_trailer(self):
        """Fecha a janelinha do trailer (quando o usuário vai assistir algo de verdade)."""
        if self._trailer is not None and self._trailer.isVisible():
            self._trailer.stop()

    def exit_pip(self, stop=False):
        pip, self.pip = self.pip, None
        if not pip:
            return
        self.player.stop()
        self.player.set_hwnd(int(self.video.winId()))
        if self.subs.parentWidget() is pip:  # senão a legenda seria apagada junto com a janela flutuante
            self.subs.set_owner(self)
        pip.closing = True
        pip.close()
        pip.deleteLater()
        self.show()
        self.activateWindow()
        if stop:
            self.stop()
        else:
            self._replay()

    # ================================================================ mosaico
    def open_mosaic(self):
        if self.mosaic:
            self.mosaic.raise_()
            return
        pool = [c for c in self.visible if self.status_of(c.url) != "dead"]
        if self.current:
            pool = [self.current] + [c for c in pool if c.url != self.current.url]
        if len(pool) < 2:
            return self._info("Poucos canais disponíveis nesta lista para o mosaico.")
        if self.zap_btn.isChecked():
            self.zap_btn.setChecked(False)
        self.explore_btn.setChecked(False)
        self.dub_btn.setChecked(False)
        self._mosaic_prev = self.current
        self.player.stop()
        self.timeshift.close_all()
        self._ts_sid = None
        self.current = None
        self.video.set_message("Mosaico aberto em outra janela")
        self.mosaic = MosaicWindow(self.instance, pool, self.cfg["mosaic_size"], self.vol.value())
        self.mosaic.closed.connect(self._mosaic_closed)
        self.mosaic.channel_failed.connect(lambda url: self._mark(url, "dead"))
        self._update_now_info()
        self.mosaic.showMaximized()

    def _mosaic_closed(self, chosen):
        self.cfg["mosaic_size"] = self.mosaic.size
        self.mosaic.deleteLater()
        self.mosaic = None
        ch = chosen or self._mosaic_prev
        self.activateWindow()
        if ch:
            self.play(ch, force=True)
        else:
            self.stop()

    # ================================================================ legendas traduzidas (IA)
    def _toggle_captions(self, on):
        if on and missing_deps():
            self.cc_btn.setChecked(False)
            QMessageBox.information(
                self, "Legendas traduzidas",
                "Esta versão do Pudim não inclui a IA de legendas.\n\n"
                f"Para usar pelo código-fonte, instale:  pip install {' '.join(missing_deps())}")
            return
        for b in (self.cc_btn, self.overlay.cc_btn):
            if b.isChecked() != on:
                b.blockSignals(True)
                b.setChecked(on)
                b.blockSignals(False)
        self.cfg["captions"] = on
        if on:
            if not self.captions:
                self._start_caption_worker()
            self.captions.set_active(True)
            self.subs_timer.start()
            self._place_subs()
            if self._audio_route(True):
                self._replay()
            self._caption_sound_notice()
        else:
            if self.captions and not self.dub_btn.isChecked() and not self._memory:
                self.captions.set_active(False)  # a IA continua carregada para religar na hora
            self.subs_timer.stop()
            self.subs.clear()
            if not self.dub_btn.isChecked() and not self._memory and self._audio_route(False):
                self._replay()

    def _audio_route(self, on):
        """Som tocado pelo programa: a IA ouve direto do player, então legenda e dublagem funcionam
        até com o som no mudo ou sem caixa de som. Devolve True se mudou (o canal precisa recomeçar)."""
        if on == self.audio.attached:
            return False
        self.player.stop()
        if on:
            self.audio.volume = self.vol.value() / 100
            self.audio.muted = self.player.audio_get_mute() == 1
            self.audio.duck_level = self.cfg["dub_duck"]
            self.audio.ai_sink = lambda block: self.captions and self.captions.feed(block)
            self.audio.attach(self.player)
        else:
            self.audio.detach()
            self.player.audio_set_volume(self.vol.value())
        if self.captions:
            self.captions.use_tap(on)
        return True

    # ================================================================ dublagem por IA
    def _toggle_dub(self, on):
        if on and missing_deps():
            self.dub_btn.setChecked(False)
            QMessageBox.information(
                self, "Dublagem por IA",
                "Esta versão do IPTV Player não inclui a IA de legendas, que a dublagem usa.\n\n"
                f"Para usar pelo código-fonte, instale:  pip install {' '.join(missing_deps())}")
            return
        if on == (self.dubber is not None):
            return
        log.info("Dublagem %s", "ligada" if on else "desligada")
        # o som muda de caminho (VLC <-> programa): o canal recomeça para valer
        moved = self._audio_route(on or self.cc_btn.isChecked())
        if on:
            self._new_dubber()
            if not self.captions:
                self._start_caption_worker()
            self.captions.use_tap(True)
            self.captions.set_active(True)
            if not self.cc_btn.isChecked():
                self._info("Dublagem ligada: a IA vai falar a tradução em português. "
                           "Ligue também a legenda (Ctrl+T) se quiser ler.", 8)
        else:
            if self.dubber:
                self.dubber.stop()
                self.dubber = None
            if self.captions:
                self.captions.set_active(self.cc_btn.isChecked())
        if moved:
            self._replay()

    def _new_dubber(self):
        self.dubber = Dubber(self.audio, self.cfg["dub_voice"], self)
        self.dubber.status.connect(lambda t: self._info(t, 8) if t else self.info_lbl.setText(""))

    def _start_caption_worker(self):
        w = CaptionWorker(self.cfg["cap_model"], self.cfg["cap_source"], self.cfg["cap_translator"])
        w.caption.connect(self._on_caption)
        w.partial.connect(lambda _o, t: self.cc_btn.isChecked() and self.subs.set_preview(t))
        w.status.connect(self._on_caption_status)
        w.failed.connect(self._on_caption_failed)
        w.finished.connect(w.deleteLater)
        self.captions = w
        w.use_tap(self.audio.attached)
        w.start()
        w.set_active(self.cc_btn.isChecked() or self.dub_btn.isChecked())

    def _stop_caption_worker(self, wait=False):
        w, self.captions = self.captions, None
        if w:
            for sig in (w.caption, w.partial, w.status, w.failed):
                sig.disconnect()
            w.stop()
            if wait:
                w.wait(4000)

    def _on_caption(self, original, translated, lang, replace):
        self.heard_log.append((time.time(), translated or original))
        if self.cc_btn.isChecked():
            self.subs.add(translated or original, original, replace)
        if self.dubber and translated:
            self.dubber.on_caption(translated, lang, replace)

    def _on_caption_status(self, text):
        if self.cc_btn.isChecked():
            self.subs.set_notice(text)

    def _on_caption_failed(self, msg):
        log.error("Legendas: %s", msg)
        self.dub_btn.setChecked(False)
        self._stop_caption_worker()
        self.cc_btn.setChecked(False)
        self._info(f"<span style='color:{T['bad']}'>{msg}</span>", 12)

    def _caption_sound_notice(self, muted=None):
        if not self.cc_btn.isChecked():
            return
        if self.audio.attached:  # com a dublagem a IA ouve o player direto: o volume não importa
            return self.subs.set_notice("") if self.subs.notice.startswith("Som desligado") else None
        if muted is None:
            muted = self.player.audio_get_mute() == 1
        if muted or self.vol.value() == 0:
            self.subs.set_notice("Som desligado: a IA precisa ouvir o canal para legendar")
        elif self.subs.notice.startswith("Som desligado"):
            self.subs.set_notice("")

    def _apply_caption_prefs(self):
        self.subs.scale = self.cfg["cap_scale"]
        self.subs.show_original = self.cfg["cap_original"]
        self.subs.video_rect = QRect()  # força refazer o layout com o novo tamanho
        self._place_subs()

    def _subs_tick(self):
        self.subs.expire()
        self._place_subs()

    def _place_subs(self):
        if not hasattr(self, "subs") or not self.cc_btn.isChecked():
            return
        if self.pip:
            owner, video = self.pip, self.pip.video
        elif self.mosaic or self.isMinimized() or not self.isVisible():
            return self.subs.place(QRect())
        else:
            owner, video = self, self.video
        if self.subs.parentWidget() is not owner:
            self.subs.set_owner(owner)
        rect = video_rect_global(video)
        margin = 0
        if self.fullscreen and self.overlay.isVisible():  # fica acima dos controles da tela cheia
            margin = rect.bottom() - self.overlay.geometry().top() + 12
        self.subs.place(rect, margin)

    # ================================================================ atualizações do app
    def _check_updates(self):
        if not self.cfg["check_updates"]:
            return
        if version_tuple(self.cfg["latest_version"]) > version_tuple(APP_VERSION):
            self._show_update_banner(self.cfg["latest_version"])
        if time.time() - self.cfg["last_update_check"] < UPDATE_CHECK_EVERY:
            return
        req = make_request(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=10000,
                           user_agent=b"IPTV-Player")
        req.setRawHeader(b"Accept", b"application/vnd.github+json")
        reply = self.nam.get(req)
        reply.finished.connect(lambda: self._on_update_reply(reply))

    def _on_update_reply(self, reply):
        try:
            if reply.error() != QNetworkReply.NetworkError.NoError:
                return
            release = json.loads(bytes(reply.readAll()).decode())
            tag = release.get("tag_name", "")
            self.cfg["last_update_check"] = time.time()
            self.cfg["latest_version"] = tag
            self.cfg["update_url"], self.cfg["update_size"] = setup_asset(release)
            self.cfg.save()
            if version_tuple(tag) > version_tuple(APP_VERSION):
                self._show_update_banner(tag)
        except (ValueError, AttributeError):
            pass
        finally:
            reply.deleteLater()

    def _show_update_banner(self, tag):
        self._banner_tag = tag
        self.update_banner.setText("" if self._compact else f"  Nova versão {tag} disponível")
        self.update_banner.setToolTip("Baixar e instalar agora" if self._one_click_update()
                                      else "Abrir a página de download")
        self.update_banner.show()

    def _one_click_update(self):
        return can_self_update() and bool(self.cfg["update_url"])

    def _update_clicked(self):
        if not self._one_click_update():
            return QDesktopServices.openUrl(QUrl(f"https://github.com/{REPO}/releases/latest"))
        if self.updater and self.updater.running:
            return
        tag = self.cfg["latest_version"]
        mb = self.cfg["update_size"] / 1e6
        if QMessageBox.question(
                self, "Atualizar o Pudim",
                f"Baixar e instalar a versão {tag} agora ({mb:.0f} MB)?\n\n"
                "Quando o download terminar, o programa fecha, instala a versão nova "
                "e abre de novo sozinho. Seus favoritos e configurações continuam.") \
                != QMessageBox.StandardButton.Yes:
            return
        if not self.updater:
            self.updater = UpdateDownloader(self)
            self.updater.progress.connect(self._update_progress)
            self.updater.finished.connect(self._update_downloaded)
        self.update_banner.setEnabled(False)
        self._update_progress(0)
        self.updater.start(self.cfg["update_url"], self.cfg["update_size"])

    def _update_progress(self, pct):
        self.update_banner.setText(f"{pct}%" if self._compact else f"  Baixando atualização… {pct}%")

    def _update_downloaded(self, path):
        self.update_banner.setEnabled(True)
        if not path:
            self._show_update_banner(self.cfg["latest_version"])
            self._info(f"<span style='color:{T['bad']}'>Não foi possível baixar a atualização. "
                       "Tente de novo mais tarde.</span>", 10)
            return
        try:
            run_installer(path)
        except OSError as e:
            log.exception("Atualização: o instalador não abriu")
            self._info(f"<span style='color:{T['bad']}'>O instalador não abriu: {e}</span>", 10)
            return
        self.close()  # libera os arquivos para o instalador substituir

    # ================================================================ configurações
    def open_settings(self):
        if self._kids_block():
            return
        dlg = SettingsDialog(self.cfg, self)
        dlg.theme_changed.connect(self.apply_theme)
        dlg.update_lists.connect(lambda: self.update_lists())
        dlg.reload_epg.connect(lambda: self._reload_epg(force=True))
        old_epg = (self.cfg["epg_enabled"], list(self.cfg["epg_urls"]))
        old_ai = (self.cfg["cap_model"], self.cfg["cap_source"], self.cfg["cap_translator"])
        old_voice = self.cfg["dub_voice"]
        old_merge = self.cfg["merge_dupes"]
        dlg.exec()
        self.timeshift.conns = self.cfg["net_conns"]
        self.timeshift.keep_prev = self.cfg["keep_prev"]
        if not self.cfg["keep_prev"] and self.timeshift.warm:
            self.timeshift.warm.close()
            self.timeshift.warm = None
        if self.cfg["merge_dupes"] != old_merge:
            self._select_category(self.category, from_nav=None)
        self._apply_caption_prefs()
        if self.captions and (self.cfg["cap_model"], self.cfg["cap_source"], self.cfg["cap_translator"]) != old_ai:
            self._stop_caption_worker()
            if self.cc_btn.isChecked() or self.dub_btn.isChecked():
                self._start_caption_worker()
        self.audio.duck_level = self.cfg["dub_duck"]
        if self.dubber and self.cfg["dub_voice"] != old_voice:
            self.dubber.stop()
            self._new_dubber()
        self.apply_theme(self.cfg["theme"], self.cfg["accent"])  # desfaz a prévia se não salvou
        if (self.cfg["epg_enabled"], self.cfg["epg_urls"]) != old_epg:
            self._reload_epg()

    # ================================================================ encerramento
    # ================================================================ controle por voz
    def voice_command(self):
        self.voice.listen()

    def toggle_chat(self):
        show = not self.chat_dock.isVisible()
        self.chat_dock.setVisible(show)
        if show:
            self.chat.focus_input()

    def _on_voice_status(self, text):
        if hasattr(self, "home"):
            self.home.status.setText(text)
            self.home.mic_btn.setProperty("icon_color", "accent" if text.startswith("🎙") else "text")
            set_btn_icon(self.home.mic_btn, "mic", "accent" if text.startswith("🎙") else "text")
        if text:
            self._info(text, 8)

    def _on_voice(self, text, from_chat=False):
        if text and not from_chat and self.chat_dock.isVisible():
            return self.chat.ask(text)   # com o Pudinho aberto, a fala vira pergunta para ele
        action, arg = parse_command(text) if text else (None, None)
        if action is None:
            return
        self._info(f"🎙️ “{html_escape(text)}”", 6)
        if action == "seek":
            self.seek_relative(arg)
        elif action == "pause":
            self.toggle_pause()
        elif action == "stop":
            self.stop()
        elif action == "mute":
            self.toggle_mute()
        elif action == "volume":
            self.vol.setValue(max(0, min(100, self.vol.value() + arg)))
        elif action == "captions":
            self.cc_btn.setChecked(arg)
        elif action == "dub":
            self.dub_btn.setChecked(arg)
        elif action == "tv":
            if not self.tv_btn.isChecked():
                self.tv_btn.click()
        elif action == "home":
            self.go_home()
        elif action == "missed":
            self.what_did_i_miss()
        elif action == "game":
            for g, chs in self.sport_games():
                if same_team(g.home, arg) or same_team(g.away, arg):
                    return self.watch_game(g, chs)
            self._info(f"Não achei jogo do {html_escape(arg)} hoje no guia.", 8)
        elif action == "channel":
            ch = self._find_channel(arg)
            if ch is None:
                return self._voice_search(arg)
            if self.catalog and ch.url in self.catalog.by_url:
                return self.play_catalog(ch, self.catalog.path_of(ch))
            self.show_player()
            self.play(ch)
        elif action == "search":
            self._voice_search(arg)

    # ================================================================ pular intervalo
    def _toggle_adskip(self, on):
        self._ad_reset()
        if on:
            self._ad_timer.start()
            self._info("📺 Pular intervalo ligado: aprendendo a marca deste canal (1 minuto)…", 10)
        else:
            self._ad_timer.stop()

    def _ad_reset(self):
        self.ads.reset()
        if self._ad_muted:
            self._ad_set_mute(False)

    def _ad_set_mute(self, on):
        self._ad_muted = on
        if self.audio.attached:
            self.audio.muted = on
        else:
            self.player.audio_set_mute(on)

    def _ad_tick(self):
        if self.current is None or self.vod or not self.confirmed or self.player.get_state() != vlc.State.Playing:
            return
        shot = CACHE / "quadro.png"
        if shot.exists():   # a foto anterior (o VLC grava em segundo plano)
            img = QImage(str(shot)).convertToFormat(QImage.Format.Format_Grayscale8)
            if not img.isNull():
                import numpy as np
                ptr = img.constBits()
                ptr.setsize(img.sizeInBytes())
                gray = np.frombuffer(ptr, np.uint8).reshape(img.height(), img.bytesPerLine())[:, :img.width()]
                was_learning = self.ads.learning
                ev = self.ads.feed(gray.copy())
                if was_learning and self.ads.failed:
                    self._info("📺 Não achei a marca deste canal no canto da tela: o pular intervalo não funciona "
                               "nele.", 10)
                elif was_learning and not self.ads.learning:
                    self._info("📺 Pular intervalo pronto: achei a marca do canal.", 6)
                if ev == "start":
                    log.info("Intervalo começou em %s", self.current.name)
                    self._ad_set_mute(True)
                    self._show_marquee("📺 Intervalo — tirei o som, volto quando o programa voltar", 22, 5, 8000)
                elif ev == "end":
                    log.info("Intervalo acabou em %s", self.current.name)
                    self._ad_set_mute(False)
                    self._show_marquee("▶ Voltou!", 26, 5, 3000)
        self.player.video_take_snapshot(0, str(shot), 320, 0)

    # ================================================================ "O que eu perdi?"
    def what_did_i_miss(self):
        ch, now = self.current, time.time()
        if ch is None:
            return self._info("Abra um canal e pergunte de novo.", 6)
        for g, chs in self.sport_games():   # jogo rolando neste canal: o placar ao vivo conta tudo
            if g.start - 900 <= now < g.stop + 1800 and any(c.url == ch.url for c in chs):
                e = self.goals.find(g.home, g.away)
                if e:
                    return self._show_missed(describe_game(e))
        lines = [t for when, t in self.heard_log if when > now - 15 * 60]
        if len(lines) >= 3:
            self._info("🧠 Resumindo o que passou…", 10)
            threading.Thread(target=self._summarize, args=(lines,), name="resumo", daemon=True).start()
            return
        if not self._memory:   # ainda não ouviu nada: começa a prestar atenção (sem legenda na tela)
            self._memory = True
            if not self.captions:
                self._start_caption_worker()
            self.captions.set_active(True)
            if self._audio_route(True):
                self._replay()
        self._info("🧠 Comecei a prestar atenção neste canal. Pergunte de novo daqui a alguns minutos "
                   "(Ctrl+Shift+R) que eu conto o que passou.", 12)

    def _summarize(self, lines):
        text = ""
        try:
            from .captions import LLMTranslator, gpu_available, llm_ready
            llm = getattr(self.captions, "_llm", None) if self.captions else None
            if llm is None and llm_ready() and gpu_available():
                llm = self._summary_llm = getattr(self, "_summary_llm", None) or LLMTranslator()
            if llm is not None:
                text = llm.summarize(lines)
        except Exception:  # noqa: BLE001
            log.exception("Resumo do que passou")
        if not text:   # sem a IA da placa de vídeo: as últimas falas
            text = "Últimas falas:\n" + "\n".join(f"• {t}" for t in lines[-5:])
        self._missed_ready.emit(text)

    def _show_missed(self, text):
        log.info("O que eu perdi: %s", text.replace("\n", " | "))
        self._show_marquee(text, size=24, position=5, timeout=20000)
        self._info("🧠 " + html_escape(text).replace("\n", "<br>"), 20)

    def _voice_search(self, query):
        self.go_home()
        self.home.search.setText(query)
        self.home._run_search()

    def _find_channel(self, name):
        """Canal ao vivo com o nome falado ("sportv", "espn 4", "globo"): nome exato, depois o que começa assim."""
        q = sports.fold(name).replace(" ", "")
        if not q or self.catalog is None:
            return None
        best = None
        for ch in self.catalog.channels:
            if ch.kind or media_is_video(ch) or self.status_of(ch.url) == "dead":
                continue
            n = sports.fold(ch.name).replace(" ", "")
            n = re.sub(r"(fhd|hd|sd|4k|h265|\[.*?\]|\(.*?\))", "", n)
            rank = 0 if n == q else 1 if n.startswith(q) else 2 if q in n else None
            if rank is not None and (best is None or (rank, len(n)) < best[0]):
                best = ((rank, len(n)), ch)
                if rank == 0:
                    break
        return best[1] if best else None

    def toggle_tv(self):
        if not self.tv_btn.isChecked():
            return self.tvcast.stop()
        ch, stream = self.current, self.stream
        if ch is not None and self.vod:   # filme/episódio: a TV continua do mesmo ponto
            url, pos = self.vod["url"], max(0, self.player.get_time() // 1000)
            self.stop()
            if not self.tvcast.start_vod(ch, url, pos):
                self.tv_btn.setChecked(False)
                self._info("Esse vídeo não dá para mandar para a TV.", 6)
            return
        if ch is None or ch.kind:
            self.tv_btn.setChecked(False)
            return self._info("Abra um canal, filme ou episódio e aperte de novo para mandar para a TV.", 6)
        self.stop()   # a conta costuma permitir uma conexão só: quem baixa o canal agora é o envio para a TV
        if not self.tvcast.start(ch, *stream):
            self.tv_btn.setChecked(False)
            self._info(f"“{ch.name}” não está num formato que a TV abra.", 6)

    def _on_tvcast_progress(self, pos, dur, state):
        """Passando na TV: a barra de tempo e o ▶/❚❚ do PC mostram o que a TV está fazendo."""
        vod = self.tvcast.vod
        if vod:
            self._tv_track(pos, dur, state)
        self.seek_row.setVisible(vod)
        for b in (self.back_btn, self.fwd_btn):
            b.setEnabled(vod)
        for b in (self.play_btn, self.overlay.play_btn):
            set_btn_icon(b, "play" if state == "PAUSED_PLAYBACK" else "pause")
        if not vod or self.seek.isSliderDown():
            return
        self.seek.blockSignals(True)
        self.seek.setRange(0, max(1, int(dur)))
        self.seek.setValue(int(min(max(pos, 0), max(dur, 0))))
        self.seek.blockSignals(False)
        self.seek_pos_lbl.setText(self._fmt_clock(pos))
        self.seek_end_lbl.setText(self._fmt_clock(dur) if dur > 0 else "")

    def _tv_track(self, pos, dur, state):
        """Filme/episódio na TV: guarda onde parou (para o "Continuar" e a fileira Continuar assistindo) e
        percebe quando acabou."""
        item = self.tvcast.channel
        if item is None or getattr(item, "kind", "") not in ("movie", "episode") or dur <= 0:
            return
        last_pos, last_dur = self._tv_played
        if state == "PLAYING":
            self._tv_played = (pos, dur)
            if time.monotonic() - self._tv_saved_at > 15 and pos > 60:
                self._tv_saved_at = time.monotonic()
                done = pos > dur - 120 and pos / dur > 0.9
                was = self.cfg["resume"].get(item.url)
                if done or (was and was[0] == -1):   # já visto continua visto, mesmo revendo um pedaço
                    if not (was and was[0] == -1):
                        self.cfg["resume"][item.url] = [-1, dur, time.time()]
                        self.cfg.save()
                else:
                    self.cfg["resume"][item.url] = [pos, dur, time.time()]
        elif state == "STOPPED" and last_dur and last_pos >= last_dur - 90:
            self._tv_played = (0.0, 0.0)
            self._tv_finished(item, last_dur)

    def next_unwatched_after(self, ch):
        """Próximo episódio da mesma série que você ainda não viu, depois deste (passa para a próxima
        temporada). None se não for episódio de série ou se já viu todos os seguintes."""
        if self.catalog is None:
            return None
        i = self.catalog.by_url.get(ch.url)
        if i is None:
            return None
        path = self.catalog.path_of(self.catalog.channels[i])
        if len(path) < 3 or not cat.is_title_level(path[:2]):
            return None
        eps = sorted(self.catalog.items(path[:3]), key=cat.episode_order)
        at = next((k for k, c in enumerate(eps) if c.url == ch.url), None)
        if at is None:
            return None
        return next((c for c in eps[at + 1:] if not self.is_watched(c)), None)

    def series_key(self, url):
        """Chave da série de um episódio (nome sem acento/maiúscula), ou "" se não for episódio de série."""
        if self.catalog is None:
            return ""
        i = self.catalog.by_url.get(url)
        if i is None:
            return ""
        path = self.catalog.path_of(self.catalog.channels[i])
        if len(path) < 3 or not cat.is_title_level(path[:2]):
            return ""
        return cat.catalog_fold(path[2])

    def intro_skip(self, url):
        """Segundos da abertura a pular quando o episódio começa do zero (0 = não pula)."""
        key = self.series_key(url)
        if not key:
            return 0
        own = self.cfg.get("skip_intro") or {}
        return int(own[key]) if key in own else SKIP_INTRO_DEFAULTS.get(key, 0)

    def set_intro_skip(self, url, seconds):
        key = self.series_key(url)
        if not key:
            return
        own = dict(self.cfg.get("skip_intro") or {})
        own[key] = int(seconds)
        self.cfg["skip_intro"] = own
        self.cfg.save()
        self._info(f"⏭ Os episódios dessa série vão começar em {seconds // 60}:{seconds % 60:02d}, depois da abertura."
                   if seconds else "Os episódios dessa série vão começar do início, com a abertura.", 7)

    def _tv_finished(self, item, dur):
        log.info("TV: %s terminou", item.name)
        self.cfg["resume"][item.url] = [-1, dur, time.time()]   # assistido
        self.cfg.save()
        if getattr(self, "home", None) is not None:
            self.home.watched_changed()
        if not self.cfg["sleep_after_tv"]:
            nxt = self.next_unwatched_after(item) if getattr(item, "kind", "") == "episode" else None
            if nxt is not None:
                self._tv_next(item, nxt)
            return
        self._sleep_timer.start()
        self.blackout.start(f"“{item.name}” acabou. O PC vai dormir em {TV_SLEEP_SECONDS} segundos.\n"
                            "Aperte qualquer tecla ou clique para cancelar.", on_wake=self._tv_sleep_cancel)

    def _tv_next(self, item, nxt):
        """Episódio acabou na TV: em 5 s o próximo não visto começa lá, do ponto onde parou (se tiver)."""
        m = cat.EPISODE_RE.search(nxt.name)
        label = f"T{int(m.group(1))}:E{int(m.group(2))}" if m else display_title(nxt.name)
        log.info("TV: próximo episódio não visto: %s", nxt.name)
        self._info(f"📺 Próximo episódio que você não viu: {label} — começa na TV em 5 segundos.", 6)
        self._show_marquee(f"Próximo: {label}", timeout=5000)

        def go():
            if self.tvcast.channel is not item:
                return   # parou de mandar pra TV ou escolheu outra coisa nesse meio-tempo
            vod = as_vod(nxt)
            if not self.tvcast.start_vod(vod, vod.url, self.resume_start(vod)):
                self._info("O próximo episódio não dá para mandar para a TV.", 6)
        QTimer.singleShot(5000, go)

    def _tv_sleep_cancel(self):
        if self._sleep_timer.isActive():
            self._sleep_timer.stop()
            self._info("😴 Cancelado: o PC não vai dormir.", 6)

    def _tv_sleep_now(self):
        self.tvcast.stop()
        self.cfg.save()
        self.blackout.on_wake = None
        sleep_pc()

    def _toggle_sleep_after_tv(self, on):
        self.cfg["sleep_after_tv"] = on
        self._info("😴 Quando o filme na TV acabar, a tela apaga e o PC dorme (dá 1 minuto para cancelar)."
                   if on else "O PC não vai mais dormir sozinho no fim do filme.", 8)

    def _toggle_night_audio(self, on):
        """Modo madrugada: liga/desliga o compressor de áudio e reaplica no que está tocando agora."""
        self.cfg["night_audio"] = on
        self.cfg.save()
        self._info("🌙 Modo madrugada ligado: diálogos mais nítidos, sem sustos de volume."
                   if on else "Modo madrugada desligado.", 6)
        if self.tvcast.active:
            # na TV o som é recomprimido pelo PC antes de repassar (precisa do ffmpeg); para não cortar
            # o filme de agora, só vale no próximo que você mandar para a TV.
            self._info("🌙 Na TV, o modo madrugada entra no próximo filme que você mandar (o de agora continua)."
                       if on else "Modo madrugada desligado para o próximo filme na TV.", 7)
            return
        if self.vod and self.confirmed and not self.vod["ended"]:
            pos = max(0.0, self.player.get_time() / 1000)
            self.play_ondemand(self.current, self.vod["url"], self.vod["info"], start=pos,
                               live=self.vod["live"], playlist=self.vod["next"])
        elif self.current and not self.vod and self.stream:
            self._open_stream(self.stream)

    def _on_tvcast_status(self, text, color):
        if hasattr(self, "home"):
            QTimer.singleShot(0, self.home.update_now_btn)   # "Passando na TV" na barra lateral
        from .blackout import keep_pc_awake
        keep_pc_awake(bool(text) and color != "bad")   # se o PC dormir, o filme na TV para
        if not text:
            self.cfg.save()   # onde parou no filme da TV
            self.tv_btn.setChecked(False)
            self.video.set_message("")
            self._show_tv_panel(False)
            self._tv_muted = False
            set_btn_icon(self.play_btn, "play")
            self._ts_buttons()
            return
        self.tv_btn.setChecked(True)
        if color == "ok":
            self._tv_pc_vol0 = self.vol.value()
        if color == "bad":
            self.tv_btn.setChecked(False)
        tips = ("Pause, volte, avance e mude o volume por aqui mesmo. Escolha outro canal para trocar na TV, ou "
                "aperte o botão da TV para parar.  🌙 Apague a tela do PC com Ctrl+Shift+B (qualquer tecla volta)"
                + (" · 😴 o PC dorme quando o filme acabar" if self.cfg["sleep_after_tv"] else "") + ".")
        shown = color == "ok" and self._show_tv_panel(True, text, tips)
        if not shown:
            self._show_tv_panel(False)
            self.video.set_message(text + ("\n" + tips if color == "ok" else ""))
        self._info(text, 8)

    def _show_tv_panel(self, on, status="", tips=""):
        """Passando na TV: no lugar da tela preta do vídeo, capa, nome, sinopse e sugestões do que está na TV."""
        ch = getattr(self.tvcast, "channel", None)
        if on and (ch is None or not hasattr(self, "home")):
            on = False
        if on:
            try:
                if self.tv_panel is None:
                    from .tvpanel import TvInfoPanel
                    self.tv_panel = TvInfoPanel(self)
                    self._player_lay.insertWidget(self._player_lay.indexOf(self.video) + 1, self.tv_panel, 1)
                self.tv_panel.show_for(ch, status, tips)
            except Exception as exc:  # noqa: BLE001 — se o painel falhar, fica a mensagem de sempre
                print("painel da TV:", exc)
                on = False
        if self.tv_panel is not None:
            self.tv_panel.setVisible(on)
        self.video.setVisible(not on)
        return on

    # --- legenda em português para filme do PC (funciona também passando na TV)
    _subjob = None

    def _local_video(self):
        """Caminho do filme do PC que está tocando (aqui ou na TV), ou ""."""
        item = self.tvcast.channel if self.tvcast.active else self.current
        url = str(getattr(item, "url", "") or "")
        return url if url and not url.startswith(("http://", "https://")) and os.path.isfile(url) else ""

    def generate_subtitles(self):
        video = self._local_video()
        if not video or (self._subjob and self._subjob.running):
            return
        from .subgen import SubtitleJob, progress_window
        self._subjob = SubtitleJob(video, self)
        item = self.tvcast.channel if self.tvcast.active else self.current
        self._subwin = progress_window(self._subjob, getattr(item, "name", "") or os.path.basename(video))
        self._subjob.finished.connect(lambda srt, err, v=video: self._subtitles_done(v, srt, err))
        self._info("Gerando a legenda em português: acompanhe pela janelinha (pode continuar assistindo).", 10)
        self._subjob.start()

    def _subtitles_done(self, video, srt, err):
        if err:
            return self._info(f"Não deu para gerar a legenda: {err}", 12)
        if self.tvcast.active and str(getattr(self.tvcast.channel, "url", "")) == video:
            item, pos = self.tvcast.channel, int(self.tvcast.pos or 0)
            self._info("Legenda pronta! Mandando o filme de novo para a TV, agora com legenda, do mesmo ponto.", 10)
            self.tvcast.start_vod(item, video, pos)
            return
        if self.current is not None and str(self.current.url) == video:
            try:
                from pathlib import Path
                self.player.add_slave(0, Path(srt).as_uri(), True)   # 0 = legenda
            except Exception:  # noqa: BLE001
                log.exception("Legenda: não deu para carregar no player")
        self._info("Legenda em português pronta! Da próxima vez que abrir o filme, ela já aparece.", 10)

    def restart_app(self):
        """Fecha salvando tudo e abre de novo: carrega o código e as listas novas sem fechar na mão."""
        if self.tvcast.active and QMessageBox.question(
                self, "Reiniciar o Pudim", "Reiniciar para o vídeo que está passando na TV. Reiniciar mesmo assim?"
        ) != QMessageBox.StandardButton.Yes:
            return
        if self.recorder.active and QMessageBox.question(
                self, "Reiniciar o Pudim", "Uma gravação está em andamento e vai parar. Reiniciar mesmo assim?"
        ) != QMessageBox.StandardButton.Yes:
            return
        self.restart_requested = True
        log.info("Reiniciando a pedido do usuário")
        self.close()
        QApplication.instance().quit()

    def closeEvent(self, e):
        self.tvcast.stop()
        self.meta.save()
        self._save_resume()
        self.health.save(force=True)
        self.scanner.stop()
        self.auto_scanner.stop()
        self.scan_progress.save()
        if self.updater:
            self.updater.cancel()
        self.subs_timer.stop()
        self._stop_caption_worker(wait=True)
        self.subs.close()
        self.fala.stop()
        if self.recorder.active:
            self.recorder.stop()
        if self.mosaic:
            self.mosaic.close()
        if self.pip:
            self.pip.closing = True
            self.pip.close()
        self.overlay.close()
        self.player.stop()
        self.timeshift.shutdown()
        self.offline.shutdown()
        self.remote.stop()
        if self.dubber:
            self.dubber.stop()
        self.audio.detach()
        if self.fullscreen:
            self.showNormal()
        self.explored.save()
        self.newch.save()
        self.cfg["geometry"] = bytes(self.saveGeometry().toHex()).decode()
        self.cfg.save()
        super().closeEvent(e)
