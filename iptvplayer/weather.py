"""Previsão do tempo no Início: temperatura agora na barra de cima e os próximos dias ao passar o mouse.

Usa o Open-Meteo (grátis, sem chave de API). Baixa em segundo plano a cada 30 min e guarda em
.cache/clima.json, para já abrir com a última previsão (mesmo sem internet). A cidade fica nas
Configurações (weather_city) e pode ser trocada clicando no chip do tempo.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QInputDialog, QMenu, QPushButton

from .log import log
from .paths import CACHE

FORECAST = "https://api.open-meteo.com/v1/forecast"
GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
CACHE_FILE = CACHE / "clima.json"
EVERY_MS = 30 * 60 * 1000
DAYS = 5
WEEKDAYS = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")

# códigos WMO do Open-Meteo -> (emoji de dia, emoji de noite, descrição)
_CODES = [
    ((0,), "☀️", "🌙", "Céu limpo"),
    ((1,), "🌤️", "🌙", "Poucas nuvens"),
    ((2,), "⛅", "☁️", "Parcialmente nublado"),
    ((3,), "☁️", "☁️", "Nublado"),
    ((45, 48), "🌫️", "🌫️", "Neblina"),
    ((51, 53, 55, 56, 57), "🌦️", "🌧️", "Garoa"),
    ((61, 63, 66), "🌧️", "🌧️", "Chuva"),
    ((65, 67), "🌧️", "🌧️", "Chuva forte"),
    ((71, 73, 75, 77, 85, 86), "🌨️", "🌨️", "Neve"),
    ((80, 81), "🌦️", "🌧️", "Pancadas de chuva"),
    ((82,), "⛈️", "⛈️", "Pancadas fortes"),
    ((95,), "⛈️", "⛈️", "Trovoadas"),
    ((96, 99), "⛈️", "⛈️", "Trovoadas com granizo"),
]


def describe(code, day=True):
    """(emoji, descrição) do código do tempo."""
    for codes, sun, moon, text in _CODES:
        if code in codes:
            return (sun if day else moon), text
    return "🌡️", "—"


def _get_json(url, params):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "Mozilla/5.0 Pudim"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def find_city(name):
    """Nome digitado -> {name, lat, lon, label} da primeira cidade encontrada, ou None."""
    data = _get_json(GEOCODE, {"name": name, "count": 1, "language": "pt", "format": "json"})
    res = (data.get("results") or [None])[0]
    if not res:
        return None
    region = res.get("admin1") or res.get("country") or ""
    return {"name": res["name"], "lat": res["latitude"], "lon": res["longitude"],
            "label": f"{res['name']}, {region}" if region else res["name"]}


def fetch_forecast(lat, lon):
    data = _get_json(FORECAST, {
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": DAYS,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,is_day,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
    })
    cur, d = data["current"], data["daily"]
    days = [{"date": d["time"][i], "code": d["weather_code"][i], "max": d["temperature_2m_max"][i],
             "min": d["temperature_2m_min"][i], "rain": d["precipitation_probability_max"][i]}
            for i in range(len(d["time"]))]
    return {"temp": cur["temperature_2m"], "feels": cur["apparent_temperature"],
            "humidity": cur["relative_humidity_2m"], "wind": cur["wind_speed_10m"],
            "code": cur["weather_code"], "day": bool(cur["is_day"]), "days": days}


def day_name(iso, today=None):
    d = date.fromisoformat(iso)
    today = today or date.today()
    if d == today:
        return "Hoje"
    if (d - today).days == 1:
        return "Amanhã"
    return f"{WEEKDAYS[d.weekday()].capitalize()} {d.day:02d}/{d.month:02d}"


class WeatherFeed(QObject):
    changed = pyqtSignal()
    _done = pyqtSignal(object)

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.data = None
        self.updated = 0.0
        self._busy = False
        try:
            saved = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if saved.get("city") == self.cfg["weather_city"]:
                self.data, self.updated = saved.get("data"), saved.get("updated", 0.0)
        except (OSError, ValueError):
            pass
        self._done.connect(self._on_done)
        self.timer = QTimer(self, interval=EVERY_MS, timeout=self.fetch)
        self.timer.start()
        QTimer.singleShot(3000, self.fetch)

    def fetch(self):
        if self._busy or not self.cfg["weather"]:
            return
        self._busy = True
        lat, lon = self.cfg["weather_lat"], self.cfg["weather_lon"]
        threading.Thread(target=self._work, args=(lat, lon), name="clima", daemon=True).start()

    def _work(self, lat, lon):
        try:
            self._done.emit(fetch_forecast(lat, lon))
        except Exception as e:  # noqa: BLE001 — sem internet: fica a última previsão
            log.info("Previsão do tempo não baixou: %s", e)
            self._done.emit(None)

    def _on_done(self, data):
        self._busy = False
        if not data:
            return
        self.data, self.updated = data, time.time()
        try:
            CACHE_FILE.write_text(json.dumps({"city": self.cfg["weather_city"], "updated": self.updated,
                                              "data": data}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        self.changed.emit()


class WeatherChip(QPushButton):
    """"☀️ 27° Bauru" na barra do Início. Mouse em cima: agora + próximos dias. Clique: menu (trocar cidade)."""

    def __init__(self, win):
        super().__init__(objectName="weatherChip")
        self.win = win
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton#weatherChip { border: none; padding: 4px 8px; font-size: 10.5pt; }")
        self._summary = []
        self.feed = WeatherFeed(win.cfg, self)
        self.feed.changed.connect(self.refresh)
        self.clicked.connect(self._menu)
        self.refresh()

    def refresh(self):
        cfg, d = self.win.cfg, self.feed.data
        self.setVisible(bool(cfg["weather"]))
        if not d:
            self.setText(f"🌡️ {cfg['weather_city']}")
            self.setToolTip("Carregando a previsão do tempo…")
            return
        emoji, text = describe(d["code"], d["day"])
        self.setText(f"{emoji} {round(d['temp'])}°  {cfg['weather_city']}")
        lines = [f"<b>{cfg['weather_label'] or cfg['weather_city']}</b> — {text}",
                 f"Agora {round(d['temp'])}°, sensação {round(d['feels'])}° · umidade {d['humidity']}% · "
                 f"vento {round(d['wind'])} km/h", ""]
        for day in d["days"]:
            e, t = describe(day["code"])
            rain = f" · 💧 {day['rain']}%" if day.get("rain") else ""
            lines.append(f"{e} <b>{day_name(day['date'])}</b>: {round(day['max'])}° / {round(day['min'])}° "
                         f"— {t}{rain}")
        self._summary = [re.sub(r"<[^>]+>", "", ln) for ln in lines if ln]
        mins = int((time.time() - self.feed.updated) // 60) if self.feed.updated else 0
        lines += ["", f"<i>Atualizado {'agora' if mins < 2 else f'há {mins} min'} · clique para trocar a cidade</i>"]
        self.setToolTip("<br>".join(lines))

    def _menu(self):
        m = QMenu(self)
        if self.feed.data:
            for line in self._summary:
                m.addAction(line).setEnabled(False)
            m.addSeparator()
        m.addAction("Trocar cidade…", self._change_city)
        m.addAction("Atualizar agora", self.feed.fetch)
        m.exec(self.mapToGlobal(self.rect().bottomLeft()))

    def _change_city(self):
        name, ok = QInputDialog.getText(self, "Previsão do tempo", "Cidade:", text=self.win.cfg["weather_city"])
        name = name.strip()
        if not ok or not name:
            return
        try:
            city = find_city(name)
        except Exception as e:  # noqa: BLE001
            log.info("Cidade do tempo não encontrada (%s): %s", name, e)
            city = None
        if not city:
            self.setToolTip(f"Não achei a cidade “{name}”. Tente “Cidade, Estado”.")
            return
        cfg = self.win.cfg
        cfg["weather_city"], cfg["weather_label"] = city["name"], city["label"]
        cfg["weather_lat"], cfg["weather_lon"] = city["lat"], city["lon"]
        cfg.save()
        self.feed.data = None
        self.refresh()
        self.feed.fetch()
