"""Plain config with hot reload, hash + effective snapshot, secret separation.

- One plain YAML file; editable at any time, no versioning ceremony.
- Changes take effect on the NEXT decision cycle: a cycle grabs `current()`
  once at start and validates against that snapshot for its whole lifetime.
- Secrets live in a separate file, loaded only by broker/telegram connectors;
  they never enter the effective config, its hash, or agent context (§17.3).
"""

from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED_DIR = Path(__file__).resolve().parent / "_defaults"


def default_root() -> Path:
    """Root for relative store/digest paths: the checkout when running from
    source, the working directory when running from an installed wheel (which
    must never write into site-packages)."""
    return _SOURCE_ROOT if (_SOURCE_ROOT / "config" / "config.yaml").is_file() else Path.cwd()


def _default_config_path() -> Path:
    checkout = _SOURCE_ROOT / "config" / "config.yaml"
    if checkout.is_file():
        return checkout
    bundled = _BUNDLED_DIR / "config.yaml"
    return bundled if bundled.is_file() else Path.cwd() / "config" / "config.yaml"


DEFAULT_CONFIG_PATH = _default_config_path()
DEFAULT_SECRETS_PATH = (
    Path.cwd() / "config" / "secrets.yaml"
    if DEFAULT_CONFIG_PATH.parent == _BUNDLED_DIR
    else DEFAULT_CONFIG_PATH.parent / "secrets.yaml"
)


class ConfigError(Exception):
    pass


def _validate_json_native(node: Any, path: Path) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                raise ConfigError(f"config key must be a string, got {key!r}: {path}")
            _validate_json_native(value, path)
    elif isinstance(node, list):
        for item in node:
            _validate_json_native(item, path)
    elif not isinstance(node, (str, int, float, bool, type(None))):
        raise ConfigError(f"config value must be a JSON-native type, got {node!r}: {path}")


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"config root must be a mapping: {path}")
    _validate_json_native(data, path)
    return data


def config_hash(config: dict[str, Any]) -> str:
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ConfigSnapshot:
    """Immutable effective config for one decision cycle (§12)."""

    def __init__(self, values: dict[str, Any]):
        self._values = deepcopy(values)
        self.hash = config_hash(self._values)

    @property
    def values(self) -> dict[str, Any]:
        return deepcopy(self._values)

    def get(self, dotted_key: str, default: Any = None) -> Any:
        node: Any = self._values
        for part in dotted_key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return deepcopy(node)

    def as_dict(self) -> dict[str, Any]:
        """Embeddable snapshot: hash + values. Contains no secrets by construction."""
        return {"hash": self.hash, "values": deepcopy(self._values)}


class ConfigManager:
    """Reloads when the file changes; `current()` is stable within a cycle."""

    def __init__(self, path: Path | str = DEFAULT_CONFIG_PATH):
        self.path = Path(path)
        self._snapshot: ConfigSnapshot | None = None
        self._mtime: float | None = None
        self.reload()

    def reload(self) -> ConfigSnapshot:
        values = _load_yaml(self.path)
        self._snapshot = ConfigSnapshot(values)
        self._mtime = self.path.stat().st_mtime
        return self._snapshot

    def current(self) -> ConfigSnapshot:
        """Hot reload: if the file changed on disk, the new config is effective
        from this call onward (i.e. the next cycle). In-flight cycles keep the
        snapshot object they already hold."""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            log.error("config file missing: %s — keeping last good config", self.path)
            return self._snapshot  # type: ignore[return-value]
        if self._snapshot is None or mtime != self._mtime:
            try:
                snap = self.reload()
                log.info("config reloaded hash=%s", snap.hash[:12])
                return snap
            except (ConfigError, yaml.YAMLError, OSError, TypeError, ValueError) as exc:
                log.error("config reload failed (%s) — keeping last good config", exc)
        return self._snapshot  # type: ignore[return-value]


class Secrets:
    """Loaded separately; never merged into config, hash, snapshots, or context."""

    def __init__(self, path: Path | str = DEFAULT_SECRETS_PATH):
        self.path = Path(path)
        self._values: dict[str, Any] = {}
        if self.path.exists():
            self._values = _load_yaml(self.path)

    def get(self, dotted_key: str, default: Any = None) -> Any:
        node: Any = self._values
        for part in dotted_key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node