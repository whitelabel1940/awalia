"""Local device approvals and single-use pairing codes."""
import hashlib
import secrets
from datetime import timedelta
from pathlib import Path
from threading import Lock
from unicodedata import category

from pydantic import AwareDatetime, BaseModel, Field

from cbs import clock

PAIRING_TTL = 300
MAX_DEVICES = 20
CODE_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'


class _Device(BaseModel):
    id: str = Field(pattern=r'^[a-f0-9]{12}$')
    name: str = Field(min_length=1, max_length=40)
    token_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    created_at: AwareDatetime
    last_seen_at: AwareDatetime

    def public(self):
        return self.model_dump(mode='json', exclude={'token_hash'})


class _DeviceFile(BaseModel):
    version: int
    enabled: bool
    devices: list[_Device] = Field(max_length=MAX_DEVICES)


class RemoteDisabled(Exception):
    pass


class RemoteDeviceStore:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'remote_devices.json'
        self._lock = Lock()
        self._pairing = None
        try:
            state = _DeviceFile.model_validate_json(self.path.read_text(encoding='utf-8'), strict=True)
            if state.version != 1:
                raise ValueError()
            self._state = state
        except (OSError, ValueError):
            self._state = _DeviceFile(version=1, enabled=False, devices=[])
        self._saved_seen = {device.id: device.last_seen_at for device in self._state.devices}

    def _save(self, **changes):
        from cbs.web.settings_api import atomic_write
        state = self._state.model_copy(update=changes)
        atomic_write(self.path, state.model_dump_json(indent=2) + '\n')
        self._state = state
        self._saved_seen = {device.id: device.last_seen_at for device in state.devices}

    def _active_pairing(self):
        if self._pairing and clock.now() >= self._pairing['expires_at']:
            self._pairing = None
        return self._pairing

    def status(self):
        with self._lock:
            pairing = self._active_pairing()
            return self._state.enabled, pairing['expires_at'].isoformat() if pairing else None

    def devices(self):
        with self._lock:
            pairing = self._active_pairing()
            return {
                'enabled': self._state.enabled,
                'devices': [device.public() for device in self._state.devices],
                'pairing': {'active': bool(pairing), 'expires_at': pairing['expires_at'].isoformat() if pairing else None},
            }

    def set_enabled(self, enabled):
        with self._lock:
            self._save(enabled=enabled)
            if not enabled:
                self._pairing = None

    def make_code(self):
        with self._lock:
            if not self._state.enabled:
                raise RemoteDisabled()
            code = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(8))
            expires = clock.now() + timedelta(seconds=PAIRING_TTL)
            self._pairing = {'code': code, 'expires_at': expires, 'failures': 0}
            return {'code': f'{code[:4]}-{code[4:]}', 'expires_at': expires.isoformat(), 'ttl_seconds': PAIRING_TTL}

    def cancel_code(self):
        with self._lock:
            self._pairing = None

    def pair(self, code, name):
        normalized = ''.join(char for char in code if not (char.isspace() or char == '-'))
        normalized = normalized.upper() if normalized.isascii() else ''
        with self._lock:
            if not self._state.enabled:
                raise RemoteDisabled()
            pairing = self._active_pairing()
            if not pairing:
                return None
            if not secrets.compare_digest(normalized, pairing['code']):
                pairing['failures'] += 1
                if pairing['failures'] >= 5:
                    self._pairing = None
                return None
            if len(self._state.devices) >= MAX_DEVICES:
                raise OverflowError()
            token = secrets.token_urlsafe(32)
            name = ''.join(char for char in name if category(char)[0] != 'C').strip()
            now = clock.now()
            device = _Device(id=secrets.token_hex(6), name=name[:40] or 'スマートフォン',
                             token_hash=self._hash(token), created_at=now, last_seen_at=now)
            self._save(devices=[*self._state.devices, device])
            self._pairing = None
            return token, device.public()

    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def _find(self, token):
        if not token:
            return None
        digest = self._hash(token)
        return next((device for device in self._state.devices
                     if secrets.compare_digest(digest, device.token_hash)), None)

    def authenticate(self, token):
        with self._lock:
            device = self._find(token) if self._state.enabled else None
            if device is None:
                return None
            now = clock.now()
            if now <= device.last_seen_at:
                return device.public()
            updated = device.model_copy(update={'last_seen_at': now})
            devices = [updated if item is device else item for item in self._state.devices]
            if (now - self._saved_seen[device.id]).total_seconds() >= 60:
                self._save(devices=devices)
            else:
                self._state = self._state.model_copy(update={'devices': devices})
            return updated.public()

    def revoke_token(self, token):
        with self._lock:
            device = self._find(token)
            if device:
                self._save(devices=[item for item in self._state.devices if item is not device])

    def revoke(self, device_id):
        with self._lock:
            remaining = [device for device in self._state.devices if device.id != device_id]
            if len(remaining) == len(self._state.devices):
                return False
            self._save(devices=remaining)
            return True

    def revoke_all(self):
        with self._lock:
            self._save(devices=[])
            self._pairing = None
