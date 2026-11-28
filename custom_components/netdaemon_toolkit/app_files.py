"""Keeps the bundled toolkit apps in apps/_toolkit in step with this integration's version.

A file is replaced on update only if nobody changed it since the toolkit wrote it: its content
must match what the toolkit last wrote there (remembered in HA's own storage), or any version the
toolkit ever shipped (legacy_app_hashes.json, for installs from before that was remembered).
Anything else counts as customized and is left alone; a repair issue then offers to overwrite it,
keeping a .bak copy. Whenever files were replaced, NetDaemon is rebuilt (compiled mode) or
reloaded (source-deploy) as soon as it is connected again, so the new apps actually run.
"""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import (
    APPLY_HEARTBEAT_TIMEOUT,
    APPLY_SUBSCRIBE_GRACE,
    APP_FILES_STORE_KEY,
    APP_FILES_STORE_VERSION,
    CUSTOMIZED_ISSUE_ID,
    DOMAIN,
    EXPECTED_APPLICATION_ASSEMBLY,
    REBUILD_EVENT,
    REBUILD_RESULT_REL,
    REBUILD_TIMEOUT,
    RELOAD_EVENT,
    STATUS_REL,
    TOOLKIT_APPS_FILES,
    TOOLKIT_APPS_REL,
)

_LOGGER = logging.getLogger(__name__)

_BUNDLED_DIR = Path(__file__).parent / "netdaemon_apps"
_LEGACY_HASHES = Path(__file__).parent / "legacy_app_hashes.json"

_APPLY_FAILED = {
    "en": {
        "title": "NetDaemon Toolkit: rebuild after update failed",
        "message": "The toolkit apps in `{directory}` were updated, but {what}. Use Rebuild in the panel once NetDaemon is running.",
        "timeout": "NetDaemon didn't come back within {minutes} minutes, so nothing was triggered",
        "failed": "the rebuild failed: {reason}",
    },
    "de": {
        "title": "NetDaemon Toolkit: Neubau nach Update fehlgeschlagen",
        "message": "Die Toolkit-Apps in `{directory}` wurden aktualisiert, aber {what}. Starte Rebuild im Panel, sobald NetDaemon läuft.",
        "timeout": "NetDaemon war nach {minutes} Minuten nicht wieder da, deshalb wurde nichts ausgelöst",
        "failed": "der Neubau ist fehlgeschlagen: {reason}",
    },
}


@dataclass
class SyncResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    customized: list[str] = field(default_factory=list)

    @property
    def first_install(self) -> bool:
        return len(self.created) == len(TOOLKIT_APPS_FILES)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path: Path) -> str:
    # Universal-newline read, same as the legacy hashes were computed with: a CRLF copy of an
    # untouched file must not count as customized.
    return path.read_text(encoding="utf-8")


def _load_legacy() -> dict[str, set[str]]:
    data = json.loads(_LEGACY_HASHES.read_text(encoding="utf-8"))
    return {name: set(hashes) for name, hashes in data.items()}


def _store(hass: HomeAssistant) -> Store:
    return Store(hass, APP_FILES_STORE_VERSION, APP_FILES_STORE_KEY)


async def async_sync_app_files(hass: HomeAssistant, directory: str) -> SyncResult:
    """Install missing toolkit apps and replace untouched outdated ones; report customized ones."""
    store = _store(hass)
    stored = await store.async_load() or {}
    written: dict[str, str] = dict(stored.get(directory, {}))
    dst_dir = Path(directory) / TOOLKIT_APPS_REL

    def _do() -> SyncResult:
        legacy = _load_legacy()
        result = SyncResult()
        for name in TOOLKIT_APPS_FILES:
            bundled = _read(_BUNDLED_DIR / name)
            dst = dst_dir / name
            if not dst.exists():
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst.write_text(bundled, encoding="utf-8")
                result.created.append(name)
            else:
                on_disk = _hash(_read(dst))
                if on_disk == _hash(bundled):
                    pass
                elif on_disk == written.get(name) or on_disk in legacy.get(name, ()):
                    dst.write_text(bundled, encoding="utf-8")
                    result.updated.append(name)
                else:
                    result.customized.append(name)
                    continue
            written[name] = _hash(bundled)
        return result

    result = await hass.async_add_executor_job(_do)
    stored[directory] = written
    await store.async_save(stored)

    for name in result.created:
        _LOGGER.info("Installed missing NetDaemon app %s into %s", name, dst_dir)
    for name in result.updated:
        _LOGGER.info("Updated unmodified NetDaemon app %s in %s", name, dst_dir)
    _report_customized(hass, directory, result.customized)
    return result


def _report_customized(hass: HomeAssistant, directory: str, customized: list[str]) -> None:
    if not customized:
        ir.async_delete_issue(hass, DOMAIN, CUSTOMIZED_ISSUE_ID)
        return
    _LOGGER.warning("Not updating customized NetDaemon apps in %s: %s", directory, ", ".join(customized))
    ir.async_create_issue(
        hass,
        DOMAIN,
        CUSTOMIZED_ISSUE_ID,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=CUSTOMIZED_ISSUE_ID,
        translation_placeholders={
            "directory": str(Path(directory) / TOOLKIT_APPS_REL),
            "files": ", ".join(customized),
        },
        data={"directory": directory, "files": customized},
    )


async def async_overwrite_customized(hass: HomeAssistant, directory: str, files: list[str]) -> None:
    """Replace customized toolkit apps with the bundled ones, keeping each as <name>.bak."""
    store = _store(hass)
    stored = await store.async_load() or {}
    written: dict[str, str] = dict(stored.get(directory, {}))
    dst_dir = Path(directory) / TOOLKIT_APPS_REL

    def _do() -> None:
        for name in files:
            bundled = _read(_BUNDLED_DIR / name)
            dst = dst_dir / name
            if dst.exists():
                dst.replace(dst_dir / f"{name}.bak")
            dst.write_text(bundled, encoding="utf-8")
            written[name] = _hash(bundled)

    await hass.async_add_executor_job(_do)
    stored[directory] = written
    await store.async_save(stored)
    _LOGGER.info("Overwrote customized NetDaemon apps in %s (backups: *.bak): %s", dst_dir, ", ".join(files))


def _heartbeat(base: Path) -> tuple[int | None, str | None]:
    try:
        data = json.loads((base / STATUS_REL).read_text(encoding="utf-8"))
        return int(data.get("ts")), data.get("applicationAssembly")
    except (OSError, ValueError, TypeError):
        return None, None


def _rebuild_result(base: Path, since: int) -> dict | None:
    try:
        data = json.loads((base / REBUILD_RESULT_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if data.get("ts", 0) >= since - 1 else None


async def async_apply_when_connected(hass: HomeAssistant, directory: str) -> None:
    """Rebuild (compiled mode) or reload (source-deploy) NetDaemon once it is connected again.

    After a HACS update HA restarts, so NetDaemon is disconnected and its apps unloaded while this
    runs; an event fired now would reach nobody. A heartbeat written after this point means the
    apps are loaded again; the grace period lets RebuildApp/ControlApp subscribe too.
    """
    from .websocket import _lang, _read_current_mode

    base = Path(directory)
    since = int(time.time())
    deadline = since + APPLY_HEARTBEAT_TIMEOUT
    application_assembly = None
    while time.time() < deadline:
        ts, application_assembly = await hass.async_add_executor_job(_heartbeat, base)
        if ts is not None and ts > since:
            break
        await asyncio.sleep(5)
    else:
        _notify_failed(hass, directory, "timeout", minutes=APPLY_HEARTBEAT_TIMEOUT // 60)
        return

    await asyncio.sleep(APPLY_SUBSCRIBE_GRACE)
    mode = await hass.async_add_executor_job(_read_current_mode, base)
    if mode != "compiled" or application_assembly != EXPECTED_APPLICATION_ASSEMBLY:
        _LOGGER.info("Toolkit apps updated, reloading NetDaemon (source-deploy)")
        hass.bus.async_fire(RELOAD_EVENT, {})
        return

    _LOGGER.info("Toolkit apps updated, rebuilding NetDaemon")
    fired = int(time.time())
    hass.bus.async_fire(REBUILD_EVENT)
    deadline = fired + REBUILD_TIMEOUT + 10
    while time.time() < deadline:
        data = await hass.async_add_executor_job(_rebuild_result, base, fired)
        if data is not None:
            if not data.get("success"):
                _notify_failed(hass, directory, "failed", reason=data.get("reason") or "?")
            return
        await asyncio.sleep(5)
    _notify_failed(hass, directory, "failed", reason={"en": "no result", "de": "kein Ergebnis"}[_lang(hass)])


def _notify_failed(hass: HomeAssistant, directory: str, what: str, **kwargs) -> None:
    from .websocket import _lang

    strings = _APPLY_FAILED[_lang(hass)]
    _LOGGER.warning("Toolkit apps updated in %s, but applying them failed (%s)", directory, what)
    persistent_notification.async_create(
        hass,
        strings["message"].format(directory=directory, what=strings[what].format(**kwargs)),
        title=strings["title"],
        notification_id="netdaemon_toolkit_apply_failed",
    )
