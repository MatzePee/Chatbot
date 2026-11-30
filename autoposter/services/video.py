"""Prepare local MP4 uploads for the media library."""
import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

MAX_BYTES = 50_000_000
LOCAL_MP4 = ['-protocol_whitelist', 'file,pipe', '-f', 'mov']


def _streams(probe, source):
    result = subprocess.run(
        [probe, '-v', 'error', *LOCAL_MP4, '-show_streams', '-of', 'json', str(source)],
        capture_output=True, timeout=20, check=True,
    )
    return json.loads(result.stdout)['streams']


def _primary(streams, kind):
    candidates = [s for s in streams if s['codec_type'] == kind
                  and not s.get('disposition', {}).get('attached_pic')]
    return max(candidates, key=lambda s: s.get('disposition', {}).get('default', 0), default=None)


def prepare(filename, data):
    from . import media, video_tools
    if not data or len(data) > MAX_BYTES or data[4:8] != b'ftyp':
        raise ValueError('Video: nur lokale MP4-Dateien bis 50 MB.')
    tools = video_tools.paths()
    if not all(tools.values()):
        raise ValueError('MP4-Import benötigt ffmpeg und ffprobe. Unter Einstellungen → Status & Wartung installieren.')

    asset_id = uuid.uuid4()
    directory = media.asset_dir(asset_id)
    try:
        with tempfile.TemporaryDirectory(prefix='autoposter-video-') as tmp:
            source = Path(tmp) / 'input.mp4'
            source.write_bytes(data)
            streams = _streams(tools['ffprobe'], source)
            video = _primary(streams, 'video')
            if not video:
                raise ValueError('Diese MP4-Datei enthält keine Videospur.')
            w, h = video['width'], video['height']
            if w <= 0 or h <= 0 or w*h > 16_777_216:
                raise ValueError('MP4: ungültige/zu große Auflösung (max. 16 Megapixel).')
            args = ['-map', f"0:{video['index']}"]
            if video['codec_name'] == 'h264':
                args += ['-c:v', 'copy']
            else:
                args += ['-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast', '-crf', '23',
                         '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2', '-pix_fmt', 'yuv420p']
            audio = _primary(streams, 'audio')
            if audio:
                args += ['-map', f"0:{audio['index']}"]
                args += ['-c:a', 'copy'] if audio['codec_name'] == 'aac' else ['-c:a', 'aac', '-ac', '2', '-b:a', '128k']

            directory.mkdir(parents=True, exist_ok=True)
            original = directory / 'original.mp4'
            ffmpeg = [tools['ffmpeg'], '-v', 'error', '-nostdin', *LOCAL_MP4]
            subprocess.run([*ffmpeg, '-threads', '2', '-i', str(source), *args, '-map_metadata', '-1',
                            '-map_chapters', '-1', '-movflags', '+faststart', '-fs', str(MAX_BYTES + 65536),
                            str(original)], capture_output=True, timeout=180, check=True)
            if original.stat().st_size > MAX_BYTES:
                raise ValueError('MP4: maximal 50 MB nach Aufbereitung.')
            output = _streams(tools['ffprobe'], original)[0]
            thumb = Path(tmp) / 'frame.jpg'
            subprocess.run([*ffmpeg, '-i', str(original), '-frames:v', '1', '-vf',
                            'scale=512:512:force_original_aspect_ratio=decrease', str(thumb)],
                           capture_output=True, timeout=30, check=True)
            frame = thumb.read_bytes()
            normalized = original.read_bytes()
            media._write_thumbnails(directory, frame)
            return media.PreparedImage(asset_id, filename[:255], str(original.relative_to(media.media_root())),
                                       media.sha256_of(normalized), media._phash(frame), output['width'],
                                       output['height'], len(normalized), 'video/mp4')
    except Exception as exc:
        shutil.rmtree(directory, ignore_errors=True)
        if isinstance(exc, ValueError):
            raise
        if isinstance(exc, subprocess.TimeoutExpired):
            raise ValueError('Die Videoverarbeitung hat das Zeitlimit überschritten.') from None
        raise ValueError('Die MP4-Datei konnte nicht gelesen oder umgewandelt werden.') from None
