"""Named calibration sessions and full-frame dark sampling for the web console."""
import base64
from datetime import datetime
import json
from pathlib import Path
import re
import uuid
import zlib

import numpy as np

from .instrument_profile import calibration_binding_matches, dark_matches, read_profile, write_profile


def encode_dark(mean, deviation):
    data = np.stack((mean, deviation)).astype('<f4')
    return base64.b64encode(zlib.compress(data.tobytes(), level=1)).decode('ascii')


def decode_dark(dark, binding):
    shape = (2, binding['height'], binding['width'])
    size = 4 * int(np.prod(shape))
    decoder = zlib.decompressobj()
    raw = decoder.decompress(base64.b64decode(dark['image'], validate=True), size + 1)
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        raise ValueError('暗场图像尺寸不匹配')
    data = np.frombuffer(raw, dtype='<f4').reshape(shape)
    if not np.isfinite(data).all():
        raise ValueError('暗场图像包含无效数据')
    return data


class CalibrationHistory:
    SNAPSHOT_PREFIX = 'saved:'

    def __init__(self, data_dir, binding, demo=False, archive_dir=None):
        self.binding = binding
        data_dir = Path(data_dir)
        self.directory = data_dir / ('demo-calibrations' if demo else 'calibrations')
        self.snapshot_directory = self.directory / 'saved'
        self.archive_dir = Path(archive_dir) if archive_dir is not None and not demo else None
        prefix = 'demo-' if demo else ''
        self.legacy = {
            'legacy': data_dir / (prefix + 'instrument-profile.json'),
            'previous': data_dir / (prefix + 'instrument-profile.previous.json'),
        }
        self.legacy_wave = data_dir / (prefix + 'calibration.json')
        self.legacy_reference = data_dir / (prefix + 'halogen-reference.json')
        self._scan_cache = {}

    @staticmethod
    def _path_component(value):
        if (not value or len(value) > 80 or value != value.strip()
                or value.endswith('.') or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)
                or re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])', value.split('.')[0])):
            raise ValueError('文件名或保存位置不合法，请使用普通名称及相对目录')
        return value

    def _snapshot_path(self, relative):
        parts = relative.split('/')
        if len(relative) > 310 or len(parts) > 9 or not parts[-1].endswith('.json'):
            raise ValueError('无效的校正文件路径')
        for part in [*parts[:-1], parts[-1][:-5]]:
            self._path_component(part)
        path = self.snapshot_directory
        for item in ('', *parts):
            path = path / item
            if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
                raise ValueError('保存位置不能包含目录链接')
        if not path.resolve().is_relative_to(self.directory.resolve() / 'saved'):
            raise ValueError('保存位置必须在历史校正目录内')
        return path

    def save_snapshot(self, data, name, location):
        if not isinstance(location, str) or not location.strip():
            raise ValueError('请手动填写保存位置（相对目录，根目录填 .）')
        if not isinstance(name, str):
            raise ValueError('文件名必须为文字')
        name = name.strip()
        if name.lower().endswith('.json'):
            name = name[:-5]
            self._path_component(name)
        if not name:
            name = datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:-3]
        location = location.strip()
        relative = name + '.json' if location == '.' else f'{location}/{name}.json'
        path = self._snapshot_path(relative)
        payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = path.open('xb')
        except FileExistsError as exc:
            raise ValueError('保存位置已有同名记录，请换一个文件名') from exc
        try:
            with handle:
                handle.write(payload)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return self.SNAPSHOT_PREFIX + relative, relative

    def source_path(self, path):
        if self.archive_dir is not None and not path.exists():
            return self.archive_dir / path.relative_to(self.directory.parent)
        return path

    def _profile_path(self, key):
        if not isinstance(key, str):
            raise ValueError('请先选择历史记录')
        if key in self.legacy:
            path = self.legacy[key]
        elif key.startswith(self.SNAPSHOT_PREFIX):
            return self._snapshot_path(key[len(self.SNAPSHOT_PREFIX):])
        elif re.fullmatch(r'cal-\d{8}-\d{6}-[0-9a-f]{8}', key):
            path = self.directory / (key + '.json')
        else:
            raise ValueError('无效的校正记录名称')
        return self.source_path(path)

    def read(self, key):
        data = read_profile(self._profile_path(key), self.binding)
        if data is None:
            raise ValueError('找不到所选校正记录')
        if key in self.legacy:
            data['roi_saved'] = True
            if key == 'legacy':
                data['wavelength'] = self._legacy_read(self.legacy_wave)
                data['reference'] = self._legacy_read(self.legacy_reference)
        return data

    def _legacy_read(self, path):
        try:
            data = json.loads(self.source_path(path).read_text(encoding='utf-8'))
            if calibration_binding_matches(data.get('binding'), self.binding):
                return data
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def scan(self):
        entries = []
        cache = {}
        keys = {path.stem for path in self.directory.glob('cal-*.json')}
        if self.archive_dir is not None:
            keys.update(path.stem for path in (self.archive_dir / self.directory.name).glob('cal-*.json'))
        snapshots = self.snapshot_directory
        files = (sorted(path.relative_to(snapshots).as_posix() for path in snapshots.rglob('*.json'))
                 if not snapshots.is_symlink() else [])
        for key in [*(self.SNAPSHOT_PREFIX + path for path in files), *sorted(keys, reverse=True), *self.legacy]:
            try:
                stamp = None
                if key not in self.legacy:
                    path = self._profile_path(key)
                    info = path.stat()
                    stamp = (path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    previous = self._scan_cache.get(key)
                    if previous is not None and previous[0] == stamp:
                        cache[key] = previous
                        entries.append(dict(previous[1]))
                        continue
                data = self.read(key)
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                continue
            settings = data['settings']
            compatible = dark_matches(data.get('dark'), self.binding, settings['roi'],
                                      settings['processing'], settings['controls'])
            entry = {
                'dark_compatible': compatible,
                'id': key, 'name': (key[len(self.SNAPSHOT_PREFIX):] if key.startswith(self.SNAPSHOT_PREFIX)
                                    else self.legacy[key].name if key in self.legacy else key + '.json'),
                'dark': bool(data.get('dark')), 'roi': bool(data.get('roi_saved')),
                'peaks': bool(data.get('wavelength')), 'reference': bool(data.get('reference')),
            }
            if stamp is not None:
                cache[key] = (stamp, entry)
            entries.append(dict(entry))
        self._scan_cache = cache
        return entries

    def save(self, data, key=None):
        if key is None or key in self.legacy or key.startswith(self.SNAPSHOT_PREFIX):
            key = 'cal-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
        path = self.directory / (key + '.json')
        write_profile(path, data, keep_previous=False)
        return key, path.name
