"""Resolve system tools or install a verified FFmpeg bundle for this server."""
import logging
import platform
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

TOOLS = ("ffmpeg", "ffprobe")
_install_lock = threading.Lock()


def _directory():
    root = Path(__file__).resolve().parents[2]
    return root / "data" / "video-tools" / f"9.0.2-{platform.system()}-{platform.machine()}"


def paths():
    bundled = str(_directory())
    return {name: shutil.which(name, path=bundled) or shutil.which(name) for name in TOOLS}


def install():
    with _install_lock:
        if all(paths().values()):
            return
        try:
            from portable_ffmpeg.config import DOWNLOAD_URLS
            from portable_ffmpeg.enums import Architectures, OperatingSystems
        except ImportError as exc:
            raise ValueError("Das Installationsmodul fehlt. Bitte die Server-Abhängigkeiten aus requirements.txt aktualisieren.") from exc

        try:
            build = DOWNLOAD_URLS[OperatingSystems.from_current_system()][Architectures.from_current_architecture()]
        except (ValueError, KeyError):
            raise ValueError("Für dieses Betriebssystem ist kein FFmpeg-Paket verfügbar.") from None

        dest = _directory()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                stage = Path(tmp) / "bundle"
                stage.mkdir()
                build.download_files(stage)
                for binary in (build.ffmpeg_name, build.ffprobe_name):
                    subprocess.run([str(stage / binary), "-version"], check=True,
                                   capture_output=True, timeout=10)
                try:
                    stage.rename(dest)
                except OSError:
                    if not all(paths().values()):
                        raise
        except Exception as exc:
            logging.getLogger(__name__).exception("FFmpeg installation failed")
            raise ValueError("Installation fehlgeschlagen. Internetverbindung, Speicherplatz und Schreibrechte des Servers prüfen. Details stehen im Serverprotokoll.") from exc
