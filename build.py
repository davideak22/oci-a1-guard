"""Reproducible, uncompressed Python zip application."""
from pathlib import Path
import hashlib
import zipfile

out = Path('installer.pyz')
with zipfile.ZipFile(out, 'w') as archive:
    for source in ('install.py', 'guard.py', 'requirements.lock'):
        name = '__main__.py' if source == 'install.py' else source
        info = zipfile.ZipInfo(name)
        info.create_system = 3
        info.external_attr = 0o100600 << 16
        archive.writestr(info, Path(source).read_bytes())
Path('SHA256SUMS').write_text(hashlib.sha256(out.read_bytes()).hexdigest() + '  installer.pyz\n')
