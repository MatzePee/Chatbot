"""Consistent per-SQLite snapshots before additive initialization.

This is an online startup snapshot, not a cross-database stopped-writer barrier.
The privileged updater's stopped-installation backup remains separate.
"""
from pathlib import Path
from contextlib import closing
import sqlite3
import shutil
import datetime
import json
import logging
import re
from tempfile import TemporaryDirectory
from uuid import UUID


logger = logging.getLogger(__name__)
STARTUP_BACKUPS_TO_KEEP = 10
STARTUP_BACKUP_NAME = re.compile(r'creatorpilot-[0-9]{8}-[0-9]{6}-[0-9]{6}')


def _prune_startup_backups(current):
    root = current.parent
    try:
        if root.resolve() != root:
            logger.warning('Bereinigung der Start-Sicherungen übersprungen: verknüpfter Pfad %s', root)
            return
        completed = []
        for path in root.iterdir():
            if not STARTUP_BACKUP_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
                continue
            if path.resolve() == path and not (path / '.incomplete').exists():
                completed.append(path)
    except OSError:
        logger.exception('Start-Sicherungen konnten nicht zur Bereinigung gelesen werden.')
        return

    for path in sorted(completed, reverse=True)[STARTUP_BACKUPS_TO_KEEP:]:
        if path == current:
            continue
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception('Alte Start-Sicherung konnte nicht entfernt werden: %s', path.name)


def repository_root(data_dir):
    data = Path(data_dir).resolve()
    if data.name == 'active' and data.parent.parent.name == 'character-releases':
        root = data.parents[3]
        pointer = json.loads((root/'data/character-active.json').read_text())
        if str(UUID(pointer['id'])) != data.parent.name or pointer.get('version') != 1:
            raise ValueError('Selected generation does not match backup root')
        return root
    return data.parent


def backup(root):
    root = Path(root).resolve()
    relatives = ['data/bot.db', 'data/autoposter/autoposter.db', '.env', 'data/autoposter.env']
    pointer = root/'data/character-active.json'
    required = []
    if pointer.exists():
        value = json.loads(pointer.read_text())
        identity = str(UUID(value['id']))
        if identity != value['id'] or value.get('version') != 1:
            raise ValueError('Invalid active generation')
        generation = Path('data/character-releases')/identity
        active = root/generation/'active'
        required = [generation/'active/bot.db', generation/'active/autoposter.db']
        required.extend(p.relative_to(root) for p in (active/'characters').glob('*/bot.db'))
        for p in required:
            if not (root/p).is_file():raise ValueError('Missing active database: '+str(p))
        relatives += ['data/character-active.json', 'data/character-upgrade.json',
                      str(generation/'active'), str(generation/'configuration')]
    files = {}
    for relative in relatives:
        source = root/relative
        if source.is_symlink() or source.resolve() != source:
            raise ValueError('Unsafe backup source: '+str(relative))
        if not source.exists():continue
        for path in ([source] if source.is_file() else source.rglob('*')):
            if path.is_symlink():raise ValueError('Symlinks in backup input are unsupported')
            if path.is_file() and not path.name.endswith(('-wal','-shm','-journal')):
                files[path.relative_to(root)] = path
    backup_root = root / 'data/backups'
    backup_root.mkdir(parents=True, exist_ok=True)
    name = 'creatorpilot-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    destination = backup_root / name
    # Publish only complete snapshots, even when several starts overlap.
    with TemporaryDirectory(prefix='.creatorpilot-', dir=backup_root, ignore_cleanup_errors=True) as temporary:
        staging = Path(temporary)
        for relative, source in sorted(files.items()):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if source.suffix == '.db':
                with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(target)) as dst:
                    src.backup(dst)
                    if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise RuntimeError('Sicherung ist beschädigt: ' + str(relative))
            else:
                shutil.copy2(source, target)
            target.chmod(0o600)
        if not all((staging / path).is_file() for path in required):
            raise RuntimeError('Active database snapshot incomplete')
        staging.rename(destination)

    if files:
        _prune_startup_backups(destination)
    return destination

if __name__ == '__main__':
    print(backup(Path(__file__).resolve().parents[1]))
