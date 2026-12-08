import concurrent.futures
import importlib
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
import requests

from PyQt6.QtCore import (
    QObject,
    QRunnable,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    pyqtSignal,
)
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
DEFAULT_REPO_BASE = r"E:\Bibliotecas\Documents\Meus Aplicativos IA\Desktop Version\DownloadVideos"
DEFAULT_CONFIG = {
    "repo_path": DEFAULT_REPO_BASE,
    "output_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
    "dark_mode": True,
    "max_concurrent": 3,
    "auto_remove_completed": False,
    "allow_playlists": False,
}

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
RATE_LIMIT_PATTERNS = (
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
    "throttl",
    "503",
    "temporarily unavailable",
)


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text or "").strip()


def is_rate_limit_error(message: str) -> bool:
    low = (message or "").lower()
    return any(pattern in low for pattern in RATE_LIMIT_PATTERNS)


def locate_yt_dlp_root(base_path: str) -> str | None:
    """Encontra o diretório raiz que contém o pacote 'yt_dlp'."""
    candidates = [
        base_path,
        os.path.join(base_path, "yt-dlp"),
    ]
    for path in candidates:
        init_file = os.path.join(path, "yt_dlp", "__init__.py")
        if os.path.isfile(init_file):
            return path
    return None


def pick_best_thumbnail_url(info: dict) -> str | None:
    """Prefere miniaturas JPG/PNG com fallback para a miniatura padrão."""
    thumbnails = info.get("thumbnails") or []
    jpg_candidates = [
        t.get("url")
        for t in thumbnails
        if t.get("url") and any(ext in t.get("url", "").lower() for ext in (".jpg", ".jpeg", ".png"))
    ]
    if jpg_candidates:
        return jpg_candidates[-1]
    return info.get("thumbnail")


def resolve_entry_url(entry: dict, source_url: str) -> str | None:
    """Normaliza a URL de uma entrada retornada por extract_flat."""
    raw = entry.get("webpage_url") or entry.get("url") or entry.get("id")
    if not raw:
        return None
    if isinstance(raw, str) and raw.startswith(("http://", "https://")):
        return raw

    ie_key = (entry.get("ie_key") or "").lower()
    if "youtube" in ie_key or "youtube.com" in source_url.lower() or "youtu.be" in source_url.lower():
        return f"https://www.youtube.com/watch?v={raw}"
    return None


class DownloadCancelled(Exception):
    pass


# --- Workers em segundo plano ---

class UrlExpandSignals(QObject):
    resolved = pyqtSignal(list)   # lista de URLs finais para enfileirar
    status = pyqtSignal(str)
    finished = pyqtSignal()


class UrlExpandTask(QRunnable):
    """Expande links de playlists em vídeos individuais quando habilitado."""

    def __init__(self, urls: list[str], allow_playlists: bool, ytdlp_module):
        super().__init__()
        self.urls = urls
        self.allow_playlists = allow_playlists
        self.ytdlp = ytdlp_module
        self.signals = UrlExpandSignals()

    def run(self):
        resolved_urls: list[str] = []

        if not self.allow_playlists:
            self.signals.resolved.emit(self.urls)
            self.signals.finished.emit()
            return

        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "noplaylist": False,
            "ignoreerrors": True,
            "skip_download": True,
        }

        for url in self.urls:
            self.signals.status.emit("Analisando links / expandindo playlist...")
            try:
                with self.ytdlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)

                if info and info.get("_type") == "playlist" and info.get("entries"):
                    count_added = 0
                    for entry in info["entries"]:
                        if not entry:
                            continue
                        entry_url = resolve_entry_url(entry, url)
                        if entry_url:
                            resolved_urls.append(entry_url)
                            count_added += 1
                    if count_added == 0:
                        resolved_urls.append(url)
                else:
                    resolved_urls.append(url)
            except Exception:
                resolved_urls.append(url)

        self.signals.resolved.emit(resolved_urls)
        self.signals.finished.emit()


class MetadataSignals(QObject):
    loaded = pyqtSignal(str, str, bytes)  # item_id, title, thumb_bytes
    failed = pyqtSignal(str, str)         # item_id, error_msg


class MetadataTask(QRunnable):
    """Busca título e miniatura do vídeo de forma assíncrona usando yt-dlp."""

    def __init__(self, item_id: str, url: str, ytdlp_module):
        super().__init__()
        self.item_id = item_id
        self.url = url
        self.ytdlp = ytdlp_module
        self.signals = MetadataSignals()

    def run(self):
        try:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "ignoreerrors": False,
            }
            with self.ytdlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False)

            if not info:
                raise RuntimeError("Não foi possível obter metadados do vídeo.")

            title = info.get("title") or self.url
            thumb_url = pick_best_thumbnail_url(info)
            thumb_bytes = b""

            if thumb_url:
                try:
                    resp = requests.get(thumb_url, timeout=10)
                    if resp.status_code == 200:
                        thumb_bytes = resp.content
                except Exception:
                    pass

            self.signals.loaded.emit(self.item_id, title, thumb_bytes)
        except Exception as exc:
            self.signals.failed.emit(self.item_id, str(exc))


class DownloadWorker(QThread):
    """Executa downloads concorrentes (até 10) com redução adaptativa se o site limitar."""

    item_started = pyqtSignal(str)
    item_progress = pyqtSignal(str, int, str)       # item_id, percent, status
    item_finished = pyqtSignal(str, bool, str)      # item_id, success, message
    concurrency_adjusted = pyqtSignal(int)          # novo limite efetivo
    all_finished = pyqtSignal(bool)                 # was_cancelled

    def __init__(
        self,
        queue: list[tuple[str, str]],
        output_dir: str,
        ytdlp_module,
        max_concurrent: int,
    ):
        super().__init__()
        self.queue = queue
        self.output_dir = output_dir
        self.ytdlp = ytdlp_module
        self.max_concurrent = max(1, min(10, int(max_concurrent)))

        self._cancel_event = threading.Event()
        self._cond = threading.Condition()
        self._active_count = 0
        self._effective_limit = self.max_concurrent
        self._cooldown_until = 0.0

    def cancel(self):
        self._cancel_event.set()
        with self._cond:
            self._cond.notify_all()

    def _acquire_slot(self) -> bool:
        with self._cond:
            while not self._cancel_event.is_set():
                now = time.monotonic()
                if now < self._cooldown_until:
                    self._cond.wait(timeout=min(0.5, self._cooldown_until - now))
                    continue
                if self._active_count < self._effective_limit:
                    self._active_count += 1
                    return True
                self._cond.wait(timeout=0.5)
            return False

    def _release_slot(self):
        with self._cond:
            self._active_count = max(0, self._active_count - 1)
            self._cond.notify_all()

    def _register_site_throttle(self) -> int:
        with self._cond:
            if self._effective_limit > 1:
                self._effective_limit -= 1
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + 5.0)
            new_limit = self._effective_limit
            self._cond.notify_all()
        self.concurrency_adjusted.emit(new_limit)
        return new_limit

    def _download_single(self, item_id: str, url: str, has_ffmpeg: bool):
        max_attempts = 3

        for attempt in range(1, max_attempts + 1):
            if not self._acquire_slot():
                self.item_finished.emit(item_id, False, "Cancelado")
                return

            try:
                if attempt == 1:
                    self.item_started.emit(item_id)
                else:
                    self.item_progress.emit(item_id, 0, f"Tentativa {attempt}/{max_attempts}...")

                def progress_hook(d):
                    if self._cancel_event.is_set():
                        raise DownloadCancelled("Download cancelado pelo usuário.")

                    status = d.get("status")
                    if status == "downloading":
                        downloaded = d.get("downloaded_bytes") or 0
                        total = d.get("total_bytes") or d.get("total_bytes_estimate")

                        if total and total > 0:
                            percent = int(min(100, (downloaded / total) * 100))
                        elif d.get("fragment_count") and d.get("fragment_index"):
                            percent = int(min(100, (d["fragment_index"] / d["fragment_count"]) * 100))
                        else:
                            raw_pct = strip_ansi(d.get("_percent_str", "0%")).replace("%", "")
                            try:
                                percent = int(float(raw_pct))
                            except ValueError:
                                percent = 0

                        speed = strip_ansi(d.get("_speed_str", ""))
                        eta = strip_ansi(d.get("_eta_str", ""))
                        details = [f"Baixando: {percent}%"]
                        if speed and speed != "Unknown B/s":
                            details.append(speed)
                        if eta and eta != "Unknown":
                            details.append(f"ETA {eta}")

                        self.item_progress.emit(item_id, percent, " • ".join(details))

                    elif status == "finished":
                        msg = "Mesclando vídeo e áudio (FFmpeg)..." if has_ffmpeg else "Finalizando arquivo..."
                        self.item_progress.emit(item_id, 100, msg)

                def pp_hook(d):
                    if d.get("status") == "started":
                        pp_name = d.get("postprocessor") or "FFmpeg"
                        self.item_progress.emit(item_id, 100, f"Processando ({pp_name})...")

                ydl_opts = {
                    "outtmpl": os.path.join(self.output_dir, "%(title)s [%(id)s].%(ext)s"),
                    "noplaylist": True,
                    "quiet": True,
                    "no_warnings": True,
                    "retries": 5,
                    "fragment_retries": 5,
                    "extractor_retries": 3,
                    "progress_hooks": [progress_hook],
                    "postprocessor_hooks": [pp_hook],
                }

                if has_ffmpeg:
                    ydl_opts["format"] = "bv*+ba/b"
                    ydl_opts["merge_output_format"] = "mp4"
                else:
                    ydl_opts["format"] = "b[ext=mp4]/b"

                with self.ytdlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])

                self.item_finished.emit(item_id, True, "Concluído")
                return

            except DownloadCancelled:
                self.item_finished.emit(item_id, False, "Cancelado")
                return

            except Exception as exc:
                raw_err = strip_ansi(str(exc))
                short_err = raw_err.splitlines()[0] if raw_err else "Erro desconhecido"

                if is_rate_limit_error(raw_err) and attempt < max_attempts and not self._cancel_event.is_set():
                    new_limit = self._register_site_throttle()
                    self.item_progress.emit(
                        item_id,
                        0,
                        f"Limite do site detectado (simultâneos → {new_limit}). Aguardando...",
                    )
                    continue

                self.item_finished.emit(item_id, False, f"Erro: {short_err}")
                return

            finally:
                self._release_slot()

    def run(self):
        has_ffmpeg = shutil.which("ffmpeg") is not None

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_concurrent) as executor:
            futures = [
                executor.submit(self._download_single, item_id, url, has_ffmpeg)
                for item_id, url in self.queue
            ]
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass

        self.all_finished.emit(self._cancel_event.is_set())


# --- Widget de cada linha da lista ---

class VideoItemWidget(QFrame):
    remove_requested = pyqtSignal(str)

    def __init__(self, item_id: str, url: str):
        super().__init__()
        self.item_id = item_id
        self.url = url
        self.completed = False
        self.setObjectName("VideoCard")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(12)

        # Miniatura 16:9
        self.thumb_label = QLabel("Sem\nMiniatura")
        self.thumb_label.setObjectName("Thumbnail")
        self.thumb_label.setFixedSize(128, 72)
        self.thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.thumb_label)

        # Informações + Barra de Progresso
        info_layout = QVBoxLayout()
        info_layout.setSpacing(4)

        self.title_label = QLabel("Carregando informações do vídeo...")
        self.title_label.setObjectName("VideoTitle")
        self.title_label.setWordWrap(False)

        self.url_label = QLabel(url)
        self.url_label.setObjectName("VideoUrl")

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(14)
        self.progress_bar.setTextVisible(False)

        self.status_label = QLabel("Na fila")
        self.status_label.setObjectName("VideoStatus")

        info_layout.addWidget(self.title_label)
        info_layout.addWidget(self.url_label)
        info_layout.addWidget(self.progress_bar)
        info_layout.addWidget(self.status_label)
        layout.addLayout(info_layout, 1)

        # Botão remover item
        self.remove_btn = QPushButton("✕")
        self.remove_btn.setObjectName("RemoveBtn")
        self.remove_btn.setFixedSize(28, 28)
        self.remove_btn.setToolTip("Remover da lista")
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.item_id))
        layout.addWidget(self.remove_btn, 0, Qt.AlignmentFlag.AlignTop)

    def set_metadata(self, title: str, thumb_bytes: bytes):
        self.title_label.setText(title)
        if thumb_bytes:
            pixmap = QPixmap()
            if pixmap.loadFromData(thumb_bytes):
                scaled = pixmap.scaled(
                    128,
                    72,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                x = max(0, (scaled.width() - 128) // 2)
                y = max(0, (scaled.height() - 72) // 2)
                self.thumb_label.setPixmap(scaled.copy(x, y, 128, 72))

    def set_metadata_error(self, error_msg: str):
        self.title_label.setText(self.url)
        short_err = strip_ansi(error_msg).splitlines()[0] if error_msg else "Erro ao ler metadados"
        self.status_label.setText(f"Aviso (miniatura indisponível): {short_err[:80]}")

    def update_progress(self, percent: int, status_text: str):
        self.progress_bar.setValue(percent)
        self.status_label.setText(status_text)

    def set_done(self, success: bool, message: str):
        self.completed = success
        if success:
            self.progress_bar.setValue(100)
        self.status_label.setText(message)


# --- Estilos ---

DARK_QSS = """
QMainWindow, QWidget { background-color: #121216; color: #EAEAF0; font-family: 'Segoe UI', sans-serif; font-size: 13px; }
QPlainTextEdit, QListWidget { background-color: #1B1B22; border: 1px solid #2D2D38; border-radius: 6px; padding: 6px; color: #EAEAF0; }
QFrame#VideoCard, QFrame#SettingsBar { background-color: #202028; border: 1px solid #2F2F3B; border-radius: 8px; }
QLabel#Thumbnail { background-color: #14141A; border-radius: 6px; color: #7C7C8E; font-size: 11px; }
QLabel#VideoTitle { font-weight: 600; font-size: 13px; color: #FFFFFF; }
QLabel#VideoUrl { color: #8E8EA0; font-size: 11px; }
QLabel#VideoStatus { color: #B5B5C8; font-size: 11px; }
QLabel#BadgeOk { background-color: #143322; color: #4ADE80; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600; }
QLabel#BadgeWarn { background-color: #3B2814; color: #FBBF24; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600; }
QSpinBox { background-color: #14141A; border: 1px solid #3A3A4A; border-radius: 5px; padding: 3px 6px; color: #EAEAF0; min-width: 48px; }
QCheckBox { spacing: 6px; color: #EAEAF0; }
QPushButton { background-color: #282834; border: 1px solid #3A3A4A; border-radius: 6px; padding: 7px 14px; color: #EAEAF0; font-weight: 500; }
QPushButton:hover { background-color: #343444; }
QPushButton:disabled { color: #6A6A7C; }
QPushButton#PrimaryBtn { background-color: #2563EB; border-color: #2563EB; color: #FFFFFF; }
QPushButton#PrimaryBtn:hover { background-color: #1D4ED8; }
QPushButton#DangerBtn { background-color: #DC2626; border-color: #DC2626; color: #FFFFFF; }
QPushButton#DangerBtn:hover { background-color: #B91C1C; }
QPushButton#RemoveBtn { background-color: transparent; border: none; color: #8E8EA0; font-size: 14px; padding: 0; }
QPushButton#RemoveBtn:hover { color: #EF4444; background-color: #2C2C38; }
QProgressBar { background-color: #14141A; border: none; border-radius: 7px; }
QProgressBar::chunk { background-color: #3B82F6; border-radius: 7px; }
"""

LIGHT_QSS = """
QMainWindow, QWidget { background-color: #F4F5F7; color: #1A1A24; font-family: 'Segoe UI', sans-serif; font-size: 13px; }
QPlainTextEdit, QListWidget { background-color: #FFFFFF; border: 1px solid #D4D7DF; border-radius: 6px; padding: 6px; color: #1A1A24; }
QFrame#VideoCard, QFrame#SettingsBar { background-color: #FFFFFF; border: 1px solid #E1E4EC; border-radius: 8px; }
QLabel#Thumbnail { background-color: #ECEEF3; border-radius: 6px; color: #6B7280; font-size: 11px; }
QLabel#VideoTitle { font-weight: 600; font-size: 13px; color: #111827; }
QLabel#VideoUrl { color: #6B7280; font-size: 11px; }
QLabel#VideoStatus { color: #4B5563; font-size: 11px; }
QLabel#BadgeOk { background-color: #DCFCE7; color: #166534; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600; }
QLabel#BadgeWarn { background-color: #FEF3C7; color: #92400E; border-radius: 4px; padding: 3px 8px; font-size: 11px; font-weight: 600; }
QSpinBox { background-color: #F9FAFB; border: 1px solid #CBD0DC; border-radius: 5px; padding: 3px 6px; color: #1A1A24; min-width: 48px; }
QCheckBox { spacing: 6px; color: #1A1A24; }
QPushButton { background-color: #FFFFFF; border: 1px solid #CBD0DC; border-radius: 6px; padding: 7px 14px; color: #1F2937; font-weight: 500; }
QPushButton:hover { background-color: #F3F4F6; }
QPushButton:disabled { color: #9CA3AF; }
QPushButton#PrimaryBtn { background-color: #2563EB; border-color: #2563EB; color: #FFFFFF; }
QPushButton#PrimaryBtn:hover { background-color: #1D4ED8; }
QPushButton#DangerBtn { background-color: #DC2626; border-color: #DC2626; color: #FFFFFF; }
QPushButton#DangerBtn:hover { background-color: #B91C1C; }
QPushButton#RemoveBtn { background-color: transparent; border: none; color: #6B7280; font-size: 14px; padding: 0; }
QPushButton#RemoveBtn:hover { color: #DC2626; background-color: #FEE2E2; }
QProgressBar { background-color: #E5E7EB; border: none; border-radius: 7px; }
QProgressBar::chunk { background-color: #2563EB; border-radius: 7px; }
"""


# --- Janela Principal ---

class VideoDownloaderApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("DownloadVideos — yt-dlp")
        self.resize(920, 730)

        self.config = self._load_config()
        self.dark_mode: bool = bool(self.config["dark_mode"])
        self.repo_path: str = str(self.config["repo_path"])
        self.output_dir: str = str(self.config["output_dir"])
        self.max_concurrent: int = max(1, min(10, int(self.config["max_concurrent"])))
        self.auto_remove_completed: bool = bool(self.config["auto_remove_completed"])
        self.allow_playlists: bool = bool(self.config["allow_playlists"])

        self.ytdlp_module = None
        self.removed_completed_count = 0
        self.active_expand_tasks = 0

        self.thread_pool = QThreadPool()
        self.thread_pool.setMaxThreadCount(4)

        self.download_worker: DownloadWorker | None = None
        self.items_map: dict[str, tuple[QListWidgetItem, VideoItemWidget]] = {}

        self._build_ui()
        self._apply_theme()
        self._load_yt_dlp(self.repo_path)
        self._check_ffmpeg_status()

    # --- Persistência ---

    def _load_config(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        if os.path.isfile(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass
        return cfg

    def _save_config(self):
        data = {
            "repo_path": self.repo_path,
            "output_dir": self.output_dir,
            "dark_mode": self.dark_mode,
            "max_concurrent": self.max_concurrent,
            "auto_remove_completed": self.auto_remove_completed,
            "allow_playlists": self.allow_playlists,
        }
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # --- Interface ---

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(16, 16, 16, 16)
        main_layout.setSpacing(10)

        # Cabeçalho: caminhos + status FFmpeg + tema
        header_layout = QHBoxLayout()
        self.repo_status_label = QLabel("Verificando yt-dlp...")

        self.ffmpeg_badge = QLabel()
        self.repo_btn = QPushButton("Pasta yt-dlp")
        self.repo_btn.clicked.connect(self._choose_repo_folder)

        self.theme_btn = QPushButton("Tema Claro")
        self.theme_btn.clicked.connect(self._toggle_theme)

        header_layout.addWidget(self.repo_status_label, 1)
        header_layout.addWidget(self.ffmpeg_badge)
        header_layout.addWidget(self.repo_btn)
        header_layout.addWidget(self.theme_btn)
        main_layout.addLayout(header_layout)

        # Pasta de destino
        dest_layout = QHBoxLayout()
        self.dest_label = QLabel(f"Salvar em: {self.output_dir}")
        self.dest_btn = QPushButton("Alterar Destino")
        self.dest_btn.clicked.connect(self._choose_output_folder)
        dest_layout.addWidget(self.dest_label, 1)
        dest_layout.addWidget(self.dest_btn)
        main_layout.addLayout(dest_layout)

        # Barra de configurações persistentes
        settings_frame = QFrame()
        settings_frame.setObjectName("SettingsBar")
        settings_layout = QHBoxLayout(settings_frame)
        settings_layout.setContentsMargins(12, 8, 12, 8)
        settings_layout.setSpacing(18)

        concurrent_box = QHBoxLayout()
        concurrent_box.setSpacing(6)
        concurrent_label = QLabel("Downloads simultâneos:")
        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 10)
        self.concurrent_spin.setValue(self.max_concurrent)
        self.concurrent_spin.setToolTip(
            "Máximo de 10 downloads simultâneos. Reduz automaticamente se o site limitar conexões."
        )
        self.concurrent_spin.valueChanged.connect(self._on_concurrent_changed)
        concurrent_box.addWidget(concurrent_label)
        concurrent_box.addWidget(self.concurrent_spin)

        self.auto_remove_chk = QCheckBox("Remover da lista ao concluir")
        self.auto_remove_chk.setChecked(self.auto_remove_completed)
        self.auto_remove_chk.setToolTip(
            "Remove o card da fila automaticamente após o download terminar (não apaga o arquivo baixado)."
        )
        self.auto_remove_chk.toggled.connect(self._on_auto_remove_toggled)

        self.playlists_chk = QCheckBox("Baixar playlists")
        self.playlists_chk.setChecked(self.allow_playlists)
        self.playlists_chk.setToolTip(
            "Expande URLs de playlists adicionando todos os vídeos individualmente na fila."
        )
        self.playlists_chk.toggled.connect(self._on_playlists_toggled)

        settings_layout.addLayout(concurrent_box)
        settings_layout.addWidget(self.auto_remove_chk)
        settings_layout.addWidget(self.playlists_chk)
        settings_layout.addStretch()
        main_layout.addWidget(settings_frame)

        # Área de entrada (1 URL por linha / colar várias linhas / importar .txt)
        input_label = QLabel(
            "Links dos vídeos ou playlists (1 URL por linha — digite, cole várias linhas ou importe um .txt):"
        )
        main_layout.addWidget(input_label)

        self.url_input = QPlainTextEdit()
        self.url_input.setPlaceholderText(
            "https://www.youtube.com/watch?v=exemplo1\n"
            "https://www.youtube.com/playlist?list=exemplo_playlist"
        )
        self.url_input.setFixedHeight(90)
        main_layout.addWidget(self.url_input)

        # Botões de gerenciamento da lista
        input_actions = QHBoxLayout()
        self.add_btn = QPushButton("+ Adicionar à Lista")
        self.add_btn.setObjectName("PrimaryBtn")
        self.add_btn.clicked.connect(self._add_from_textbox)

        self.import_btn = QPushButton("Importar .TXT")
        self.import_btn.clicked.connect(self._import_txt)

        self.clear_btn = QPushButton("Limpar Lista")
        self.clear_btn.clicked.connect(self._clear_list)

        input_actions.addWidget(self.add_btn)
        input_actions.addWidget(self.import_btn)
        input_actions.addStretch()
        input_actions.addWidget(self.clear_btn)
        main_layout.addLayout(input_actions)

        # Lista visual de vídeos
        self.queue_list = QListWidget()
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.queue_list.setSpacing(6)
        main_layout.addWidget(self.queue_list, 1)

        # Rodapé: Iniciar / Cancelar / Status geral
        footer_layout = QHBoxLayout()
        self.summary_label = QLabel("0 vídeo(s) na lista")

        self.cancel_btn = QPushButton("Cancelar")
        self.cancel_btn.setObjectName("DangerBtn")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_downloads)

        self.start_btn = QPushButton("Iniciar Downloads")
        self.start_btn.setObjectName("PrimaryBtn")
        self.start_btn.clicked.connect(self._start_downloads)

        footer_layout.addWidget(self.summary_label, 1)
        footer_layout.addWidget(self.cancel_btn)
        footer_layout.addWidget(self.start_btn)
        main_layout.addLayout(footer_layout)

    # --- Handlers de Configuração ---

    def _apply_theme(self):
        self.setStyleSheet(DARK_QSS if self.dark_mode else LIGHT_QSS)
        self.theme_btn.setText("Tema Claro" if self.dark_mode else "Tema Escuro")

    def _toggle_theme(self):
        self.dark_mode = not self.dark_mode
        self._apply_theme()
        self._save_config()

    def _on_concurrent_changed(self, value: int):
        self.max_concurrent = value
        self._save_config()

    def _on_auto_remove_toggled(self, checked: bool):
        self.auto_remove_completed = checked
        self._save_config()

    def _on_playlists_toggled(self, checked: bool):
        self.allow_playlists = checked
        self._save_config()

    def _check_ffmpeg_status(self):
        ffmpeg_path = shutil.which("ffmpeg")
        if ffmpeg_path:
            self.ffmpeg_badge.setText("FFmpeg: OK")
            self.ffmpeg_badge.setObjectName("BadgeOk")
            self.ffmpeg_badge.setToolTip(f"Detectado em: {ffmpeg_path}")
        else:
            self.ffmpeg_badge.setText("FFmpeg: Ausente")
            self.ffmpeg_badge.setObjectName("BadgeWarn")
            self.ffmpeg_badge.setToolTip("Adicione o FFmpeg ao PATH para qualidade máxima (vídeo + áudio).")
        self.ffmpeg_badge.style().unpolish(self.ffmpeg_badge)
        self.ffmpeg_badge.style().polish(self.ffmpeg_badge)

    def _load_yt_dlp(self, base_path: str):
        root = locate_yt_dlp_root(base_path)
        if not root:
            self.ytdlp_module = None
            self.repo_status_label.setText(f"yt-dlp não encontrado em: {base_path}")
            return

        if root not in sys.path:
            sys.path.insert(0, root)

        try:
            if "yt_dlp" in sys.modules:
                self.ytdlp_module = importlib.reload(sys.modules["yt_dlp"])
            else:
                self.ytdlp_module = importlib.import_module("yt_dlp")
            self.repo_path = root
            self.repo_status_label.setText(f"yt-dlp carregado: {root}")
            self._save_config()
        except Exception as exc:
            self.ytdlp_module = None
            self.repo_status_label.setText(f"Erro ao importar yt-dlp: {exc}")

    def _choose_repo_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Selecionar pasta do yt-dlp", self.repo_path)
        if folder:
            self._load_yt_dlp(folder)

    def _choose_output_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Selecionar pasta de destino", self.output_dir)
        if folder:
            self.output_dir = folder
            self.dest_label.setText(f"Salvar em: {self.output_dir}")
            self._save_config()

    # --- Gerenciamento da Fila ---

    def _add_from_textbox(self):
        raw_text = self.url_input.toPlainText()
        urls = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if not urls:
            return
        self._process_incoming_urls(urls)
        self.url_input.clear()

    def _import_txt(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Importar lista de vídeos (.txt)",
            self.repo_path,
            "Arquivos de Texto (*.txt);;Todos os arquivos (*.*)",
        )
        if not file_path:
            return

        try:
            with open(file_path, "r", encoding="utf-8-sig") as f:
                urls = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
            if urls:
                self._process_incoming_urls(urls)
        except Exception as exc:
            QMessageBox.critical(self, "Erro ao importar", f"Não foi possível ler o arquivo:\n{exc}")

    def _process_incoming_urls(self, urls: list[str]):
        if not self.ytdlp_module:
            QMessageBox.warning(
                self,
                "yt-dlp não encontrado",
                "Clone o repositório yt-dlp ou selecione a pasta correta antes de adicionar vídeos.",
            )
            return

        if not self.allow_playlists:
            self._enqueue_urls(urls)
            return

        self.active_expand_tasks += 1
        self.summary_label.setText("Analisando links e expandindo playlists...")

        task = UrlExpandTask(urls, self.allow_playlists, self.ytdlp_module)
        task.signals.status.connect(lambda msg: self.summary_label.setText(msg))
        task.signals.resolved.connect(self._enqueue_urls)
        task.signals.finished.connect(self._on_expand_finished)
        self.thread_pool.start(task)

    def _on_expand_finished(self):
        self.active_expand_tasks = max(0, self.active_expand_tasks - 1)
        if self.active_expand_tasks == 0:
            self._update_summary()

    def _enqueue_urls(self, urls: list[str]):
        existing_urls = {widget.url for _, widget in self.items_map.values()}

        for url in urls:
            if url in existing_urls:
                continue
            existing_urls.add(url)

            item_id = str(uuid.uuid4())
            widget = VideoItemWidget(item_id, url)
            widget.remove_requested.connect(self._remove_item_manual)

            list_item = QListWidgetItem(self.queue_list)
            list_item.setSizeHint(QSize(0, 96))
            self.queue_list.addItem(list_item)
            self.queue_list.setItemWidget(list_item, widget)

            self.items_map[item_id] = (list_item, widget)

            task = MetadataTask(item_id, url, self.ytdlp_module)
            task.signals.loaded.connect(self._on_metadata_loaded)
            task.signals.failed.connect(self._on_metadata_failed)
            self.thread_pool.start(task)

        self._update_summary()

    def _on_metadata_loaded(self, item_id: str, title: str, thumb_bytes: bytes):
        if item_id in self.items_map:
            _, widget = self.items_map[item_id]
            widget.set_metadata(title, thumb_bytes)

    def _on_metadata_failed(self, item_id: str, error_msg: str):
        if item_id in self.items_map:
            _, widget = self.items_map[item_id]
            widget.set_metadata_error(error_msg)

    def _remove_item_manual(self, item_id: str):
        if self.download_worker and self.download_worker.isRunning():
            return
        self._remove_item_by_id(item_id)

    def _remove_item_by_id(self, item_id: str):
        if item_id in self.items_map:
            list_item, _ = self.items_map.pop(item_id)
            row = self.queue_list.row(list_item)
            if row >= 0:
                self.queue_list.takeItem(row)
            self._update_summary()

    def _clear_list(self):
        if self.download_worker and self.download_worker.isRunning():
            return
        self.queue_list.clear()
        self.items_map.clear()
        self.removed_completed_count = 0
        self._update_summary()

    def _update_summary(self):
        total = len(self.items_map)
        done_in_list = sum(1 for _, w in self.items_map.values() if w.completed)
        total_done = done_in_list + self.removed_completed_count
        self.summary_label.setText(f"{total} vídeo(s) na lista ({total_done} concluído(s))")

    # --- Execução de Downloads ---

    def _start_downloads(self):
        if not self.ytdlp_module:
            QMessageBox.warning(self, "Erro", "O repositório yt-dlp não está carregado.")
            return

        if self.active_expand_tasks > 0:
            QMessageBox.information(
                self,
                "Aguarde",
                "Ainda estamos expandindo uma playlist. Aguarde alguns segundos antes de iniciar.",
            )
            return

        pending = []
        for row in range(self.queue_list.count()):
            list_item = self.queue_list.item(row)
            widget = self.queue_list.itemWidget(list_item)
            if isinstance(widget, VideoItemWidget) and not widget.completed:
                pending.append((widget.item_id, widget.url))

        if not pending:
            QMessageBox.information(self, "Fila vazia", "Não há vídeos pendentes para baixar.")
            return

        os.makedirs(self.output_dir, exist_ok=True)
        self._set_downloading_state(True)

        self.download_worker = DownloadWorker(
            queue=pending,
            output_dir=self.output_dir,
            ytdlp_module=self.ytdlp_module,
            max_concurrent=self.max_concurrent,
        )
        self.download_worker.item_started.connect(self._on_download_started)
        self.download_worker.item_progress.connect(self._on_download_progress)
        self.download_worker.item_finished.connect(self._on_download_finished)
        self.download_worker.concurrency_adjusted.connect(self._on_concurrency_adjusted)
        self.download_worker.all_finished.connect(self._on_all_finished)
        self.download_worker.start()

    def _cancel_downloads(self):
        if self.download_worker and self.download_worker.isRunning():
            self.cancel_btn.setEnabled(False)
            self.download_worker.cancel()

    def _on_download_started(self, item_id: str):
        if item_id in self.items_map:
            _, widget = self.items_map[item_id]
            widget.update_progress(0, "Iniciando download...")

    def _on_download_progress(self, item_id: str, percent: int, status_text: str):
        if item_id in self.items_map:
            _, widget = self.items_map[item_id]
            widget.update_progress(percent, status_text)

    def _on_download_finished(self, item_id: str, success: bool, message: str):
        if item_id in self.items_map:
            _, widget = self.items_map[item_id]
            widget.set_done(success, message)
            if success and self.auto_remove_completed:
                self.removed_completed_count += 1
                self._remove_item_by_id(item_id)
                return
        self._update_summary()

    def _on_concurrency_adjusted(self, new_limit: int):
        self.summary_label.setText(
            f"Site limitou conexões — ajustado automaticamente para {new_limit} simultâneo(s)."
        )

    def _on_all_finished(self, was_cancelled: bool):
        self._set_downloading_state(False)
        if was_cancelled:
            self.summary_label.setText("Downloads cancelados.")
        else:
            self._update_summary()

    def _set_downloading_state(self, running: bool):
        self.start_btn.setEnabled(not running)
        self.add_btn.setEnabled(not running)
        self.import_btn.setEnabled(not running)
        self.clear_btn.setEnabled(not running)
        self.repo_btn.setEnabled(not running)
        self.dest_btn.setEnabled(not running)
        self.concurrent_spin.setEnabled(not running)
        self.playlists_chk.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    def closeEvent(self, event):
        self._save_config()
        if self.download_worker and self.download_worker.isRunning():
            self.download_worker.cancel()
            self.download_worker.wait(2000)
        self.thread_pool.clear()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = VideoDownloaderApp()
    window.show()
    sys.exit(app.exec())