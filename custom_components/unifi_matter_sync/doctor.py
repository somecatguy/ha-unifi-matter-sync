"""Setup doctor: a read only preflight of the whole chain (issue 7).

Every check returns a status (ok, warning, problem, skipped), a short detail
and a fix hint with the matching docs page. Rules, all enforced here and by
tests:

- Read only. UniFi is asked only through the client's existing read methods
  (sysinfo, the active client list, the Matter node list, the Thread
  networks), which may log in the way every report does. The drift checks
  compare those same lists and the Matter server's cache; they read
  nothing more. Nothing is added, no commissioning window is opened, no
  device is read (the Matter side comes from the Matter server's cache), no
  repair issue is created or deleted, and the store, the options, the
  debounce and the coordinators are left alone.
- Nothing secret. A detail holds counts, fixed words, a sanitised UniFi
  Network version or a reason keyword, and for a failure only the error class
  name: never a host, username, password, fingerprint, code, address, id,
  name or exception text.
- Bounded. Each UniFi read has STEP_TIMEOUT and the whole run BUDGET; what
  does not fit is reported as skipped.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
import logging
import re
from typing import Any, Final

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.hass_dict import HassKey

from . import matter_source
from .autosync import auto_interval, sanitize_code
from .const import (
    CONF_FINGERPRINT,
    CONF_WRITE_MODE,
    DOCTOR_NOTIFICATION_ID,
    DOMAIN,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
)
from .drift import DriftSummary, HaThreadReport, compute_drift, ha_network_counts
from .models import SyncReport
from .scope import SCOPE_REQUIRED, SCOPE_SHARED, entry_ids, scope_view
from .store import MappingStore
from .unifi.api import (
    MatterNode,
    ThreadNetwork,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiClientProtocol,
    UnifiControllerInfo,
    UnifiRateLimited,
    UnifiThreadClient,
    UnifiWriteUnsupported,
)
from .unifi.client import normalize_fingerprint
from .unifi.endpoints import CONTRACT_CHECKED_NETWORK_VERSIONS, TESTED_NETWORK_VERSIONS

_LOGGER = logging.getLogger(__name__)

# One UniFi read (the client already caps a request at 15 seconds and may
# retry a read once), and the whole run.
STEP_TIMEOUT: Final = 20.0
BUDGET: Final = 60.0

DOCS: Final = "https://github.com/somecatguy/ha-unifi-matter-sync/blob/main/docs/"
NOTIFICATION_TITLE: Final = "UniFi Matter Sync setup doctor"

_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_doctor_lock")
_VERSION = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,6}){0,3}")
_REASON = re.compile(r"[A-Za-z0-9_]{1,40}")


class CheckStatus(StrEnum):
    """Outcome of one check."""

    OK = "ok"
    WARNING = "warning"
    PROBLEM = "problem"
    SKIPPED = "skipped"


# Worst first; skipped never decides the overall result.
_SEVERITY: Final = (CheckStatus.PROBLEM, CheckStatus.WARNING, CheckStatus.OK)

# Every check, in the order it is reported, with its notification title.
CHECKS: Final[dict[str, str]] = {
    "integration": "Integration loaded",
    "matter_integration": "Matter integration",
    "matter_fabric": "Matter fabric",
    "thread_nodes": "Thread nodes in Home Assistant",
    "unifi_reachable": "UniFi reachable",
    "unifi_login": "UniFi login",
    "certificate": "Pinned certificate",
    "network_version": "UniFi Network version",
    "client_list": "UniFi Thread client list",
    "matter_node_list": "UniFi Matter node list",
    "thread_networks": "UniFi Thread networks",
    "thread_scope": "Thread network scope",
    "unifi_drift": "UniFi list drift",
    "ha_thread_dataset": "Thread network seen by Home Assistant",
    "unifi_role": "UniFi role",
    "write_mode": "Write mode",
    "automatic_sync": "Automatic sync",
    "site_admin_credential": "Site Admin credential",
    "stale_fabric": "Stale UniFi fabrics",
}


@dataclass(frozen=True, slots=True)
class Check:
    """One check result. `docs` is a page (and anchor) below docs/."""

    key: str
    status: CheckStatus
    detail: str
    hint: str | None = None
    docs: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the service response form."""
        return {
            "key": self.key,
            "status": self.status.value,
            "detail": self.detail,
            "hint": self.hint,
            "docs": DOCS + self.docs if self.docs else None,
        }


def clean_version(value: object) -> str:
    """Return a Network version made of digits and dots, else a fixed word."""
    if isinstance(value, str) and _VERSION.fullmatch(value):
        return value
    return "unrecognised"


def clean_reason(value: object) -> str:
    """Return a stored reason keyword, OTHER for anything else.

    An unknown status latch reads unknown_status:<STATUS>; only the keyword
    before the colon is kept.
    """
    if isinstance(value, str):
        value = value.split(":", 1)[0]
        if _REASON.fullmatch(value):
            return value
    return "OTHER"


def overall(checks: list[Check]) -> CheckStatus:
    """Return the worst status, ok when every check was skipped."""
    statuses = {c.status for c in checks}
    return next((s for s in _SEVERITY if s in statuses), CheckStatus.OK)


def summarize(checks: list[Check]) -> dict[str, Any]:
    """Return the service response."""
    return {
        "overall": overall(checks).value,
        "counts": {
            status.value: sum(1 for c in checks if c.status is status)
            for status in CheckStatus
        },
        "checks": [c.as_dict() for c in checks],
    }


def render(checks: list[Check]) -> str:
    """Render the notification as Markdown. Only fixed text and counts."""
    counts = summarize(checks)["counts"]
    lines = [
        f"Overall: **{overall(checks).value}**. {counts['ok']} ok, "
        f"{counts['warning']} warning, {counts['problem']} problem, "
        f"{counts['skipped']} skipped. Nothing was changed.",
        "",
    ]
    for check in checks:
        line = f"- **{CHECKS[check.key]}**: {check.status.value}. {check.detail}"
        if check.status in (CheckStatus.WARNING, CheckStatus.PROBLEM) and check.hint:
            line += f" Fix: {check.hint}"
        if check.docs and check.status is not CheckStatus.OK:
            line += f" [Docs]({DOCS}{check.docs})"
        lines.append(line)
    return "\n".join(lines)


def _write_mode(entry: ConfigEntry) -> str:
    return str(
        entry.options.get(
            CONF_WRITE_MODE, entry.data.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY)
        )
    )


class _Doctor:
    """One doctor run for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._checks: dict[str, Check] = {}
        self._loaded = entry.state is ConfigEntryState.LOADED
        self._write_mode = _write_mode(entry)
        self._deadline = 0.0
        # Filled by the Matter and UniFi checks for the scope check.
        self._matter: matter_source.MatterPreflight | None = None
        self._unifi_networks: frozenset[str] | None = None
        # The lists the UniFi checks read, for the drift checks.
        self._clients: list[UnifiThreadClient] | None = None
        self._nodes: list[MatterNode] | None = None
        self._networks: list[ThreadNetwork] | None = None
        self._non_thread_ids: frozenset[str] = frozenset()

    def _add(
        self,
        key: str,
        status: CheckStatus,
        detail: str,
        hint: str | None = None,
        docs: str | None = None,
    ) -> None:
        self._checks[key] = Check(key, status, detail, hint, docs)

    def _skip(self, key: str, detail: str) -> None:
        self._add(key, CheckStatus.SKIPPED, detail)

    @property
    def _store(self) -> MappingStore | None:
        return self._entry.runtime_data.store if self._loaded else None

    async def async_run(self) -> list[Check]:
        loop = asyncio.get_running_loop()
        self._deadline = loop.time() + BUDGET
        self._check_integration()
        self._check_matter()
        await self._check_unifi()
        self._check_scope()
        self._check_drift()
        self._check_ha_thread()
        self._check_settings()
        self._check_stale_fabric()
        return [self._checks[key] for key in CHECKS if key in self._checks]

    # ------------------------------------------------------------ integration

    def _check_integration(self) -> None:
        if self._loaded:
            self._add("integration", CheckStatus.OK, "The entry is loaded.")
            return
        self._add(
            "integration",
            CheckStatus.PROBLEM,
            f"The entry is not loaded (state {self._entry.state.value}).",
            "Open the integration under Settings, Devices and services, and "
            "follow the message or the re-authentication it shows.",
            "troubleshooting.md#the-password-address-or-certificate-changed",
        )

    # ----------------------------------------------------------------- matter

    def _check_matter(self) -> None:
        matter = matter_source.preflight(self._hass)
        self._matter = matter
        if not matter.readable:
            detail = (
                "The Matter client did not list its nodes."
                if matter.client
                else "The Matter integration is loaded, but its client is not "
                "reachable."
                if matter.loaded
                else "The Matter integration is not loaded."
            )
            self._add(
                "matter_integration",
                CheckStatus.PROBLEM,
                detail,
                "Set up the Matter integration and make sure its Matter server "
                "is running, then run the doctor again.",
                "known-limitations.md",
            )
            for key in ("matter_fabric", "thread_nodes"):
                self._skip(key, "Not checked: the Matter client is not available.")
            return
        self._add(
            "matter_integration",
            CheckStatus.OK,
            "The Matter integration is loaded and its client lists nodes.",
        )
        self._check_fabric(matter)
        self._check_thread_nodes(matter)

    def _check_fabric(self, matter: matter_source.MatterPreflight) -> None:
        store = self._store
        kept = store.other_fabric_count if store is not None else 0
        kept_text = (
            f" Records of {kept} earlier fabric(s) are kept and not applied."
            if kept
            else ""
        )
        if matter.fabric is None:
            self._add(
                "matter_fabric",
                CheckStatus.PROBLEM
                if self._write_mode == WRITE_MODE_API
                else CheckStatus.WARNING,
                "Home Assistant's Matter fabric is unknown: reports work, but "
                "nothing is stored and every write run is blocked." + kept_text,
                "Check that the Matter server is running and remove devices "
                "of an old Matter server from the device registry.",
                "known-limitations.md",
            )
            return
        if (
            store is not None
            and store.fabric is not None
            and (store.fabric != matter.fabric)
        ):
            self._add(
                "matter_fabric",
                CheckStatus.WARNING,
                "Home Assistant's Matter fabric differs from the one the stored "
                "records belong to (Matter server reset or reinstall). The next "
                "report keeps them aside and switches write mode off." + kept_text,
                "Review the manual mappings and ignored devices in the options.",
                "safety-model.md",
            )
            return
        self._add(
            "matter_fabric",
            CheckStatus.OK,
            "Home Assistant's Matter fabric is known." + kept_text,
        )

    def _check_thread_nodes(self, matter: matter_source.MatterPreflight) -> None:
        total, ipv6, offline = (
            matter.thread_nodes,
            matter.ipv6_nodes,
            matter.unavailable,
        )
        detail = (
            f"{total} Matter Thread node(s), {ipv6} with IPv6 evidence, "
            f"{offline} unavailable."
        )
        if total == 0:
            self._add(
                "thread_nodes",
                CheckStatus.WARNING,
                "No Matter Thread nodes found in Home Assistant.",
                "Commission a Thread device in Home Assistant first. Wi-Fi "
                "devices are not part of the comparison.",
                "how-it-works.md",
            )
        elif ipv6 == 0:
            self._add(
                "thread_nodes",
                CheckStatus.WARNING,
                detail + " Matching falls back to mappings and names.",
                "Identical devices then need a manual mapping.",
                "matching.md#what-ipv6-matching-needs",
            )
        else:
            self._add("thread_nodes", CheckStatus.OK, detail)

    # ------------------------------------------------------------------ unifi

    async def _read[T](
        self, call: Callable[[], Awaitable[T]]
    ) -> tuple[T | None, BaseException | None]:
        """Run one UniFi read within its step timeout and the budget."""
        loop = asyncio.get_running_loop()
        remaining = self._deadline - loop.time()
        if remaining <= 0:
            return None, TimeoutError()
        try:
            async with asyncio.timeout(min(STEP_TIMEOUT, remaining)):
                return await call(), None
        except Exception as err:  # noqa: BLE001 - reported by class name only
            return None, err

    def _unifi_skipped(self, detail: str, *keys: str) -> None:
        for key in keys:
            self._skip(key, detail)

    async def _check_unifi(self) -> None:
        reads = (
            "network_version",
            "client_list",
            "matter_node_list",
            "thread_networks",
            "unifi_role",
        )
        if not self._loaded:
            self._unifi_skipped(
                "Not checked: the integration is not loaded.",
                "unifi_reachable",
                "unifi_login",
                "certificate",
                *reads,
            )
            return
        client: UnifiClientProtocol = self._entry.runtime_data.client
        info, err = await self._read(client.async_get_controller_info)
        if not self._connection(info, err):
            self._unifi_skipped("Not checked: UniFi was not read.", *reads)
            return
        assert info is not None
        self._check_version(info)
        if not await self._check_lists(client):
            return
        self._certificate_ok()

    def _connection(
        self, info: UnifiControllerInfo | None, err: BaseException | None
    ) -> bool:
        """Report reachability, login and certificate from the sysinfo read."""
        if info is not None:
            self._add("unifi_reachable", CheckStatus.OK, "UniFi answered.")
            self._add(
                "unifi_login",
                CheckStatus.OK,
                "The account is signed in and may read the Network version.",
            )
            return True
        name = type(err).__name__
        if isinstance(err, UnifiCertificateChanged):
            self._add("unifi_reachable", CheckStatus.OK, "UniFi answered.")
            self._certificate_changed()
            self._skip("unifi_login", "Not checked: the certificate changed.")
            return False
        if isinstance(err, UnifiAuthError):
            self._add("unifi_reachable", CheckStatus.OK, "UniFi answered.")
            self._add(
                "unifi_login",
                CheckStatus.PROBLEM,
                f"UniFi refused the account ({name}).",
                "Check the username and password with Reconfigure, and that "
                "the local account has Network View Only or higher.",
                "unifi-account-permissions.md",
            )
            self._certificate_ok()
            return False
        if isinstance(err, UnifiRateLimited):
            self._add("unifi_reachable", CheckStatus.OK, "UniFi answered.")
            self._add(
                "unifi_login",
                CheckStatus.WARNING,
                f"Logins are throttled right now ({name}).",
                "Wait a minute, or 15 minutes after the console rate limited a "
                "login, and run the doctor again.",
                "safety-model.md",
            )
            self._certificate_ok()
            return False
        self._add(
            "unifi_reachable",
            CheckStatus.PROBLEM,
            f"UniFi did not answer as expected ({name}).",
            "Check that the console is on and reachable from Home Assistant at "
            "the configured address and port. Use Reconfigure if it changed.",
            "troubleshooting.md#the-password-address-or-certificate-changed",
        )
        self._skip("unifi_login", "Not checked: UniFi was not reached.")
        self._skip("certificate", "Not checked: UniFi was not reached.")
        return False

    def _certificate_changed(self) -> None:
        self._add(
            "certificate",
            CheckStatus.PROBLEM,
            "The console certificate no longer matches the pinned fingerprint. "
            "All traffic to UniFi is stopped.",
            "Re-authenticate and compare the new fingerprint with your browser "
            "before you confirm it. If you did not replace the certificate, do "
            "not confirm.",
            "troubleshooting.md#the-password-address-or-certificate-changed",
        )

    def _certificate_ok(self) -> None:
        try:
            normalize_fingerprint(str(self._entry.data.get(CONF_FINGERPRINT, "")))
        except ValueError:
            self._add(
                "certificate",
                CheckStatus.PROBLEM,
                "No valid pinned fingerprint is stored.",
                "Reconfigure the integration and confirm the fingerprint.",
                "configuration.md#changing-the-connection-reconfigure",
            )
            return
        self._add(
            "certificate",
            CheckStatus.OK,
            "Pinned, and the console still presents the same certificate.",
        )

    def _check_version(self, info: UnifiControllerInfo) -> None:
        version = clean_version(info.version)
        if info.version in TESTED_NETWORK_VERSIONS:
            self._add(
                "network_version",
                CheckStatus.OK,
                f"UniFi Network {version} is a tested version.",
            )
            return
        if info.version in CONTRACT_CHECKED_NETWORK_VERSIONS:
            self._add(
                "network_version",
                CheckStatus.OK,
                f"UniFi Network {version} was checked automatically: reads, "
                "statuses and the add request behave as on a tested version. "
                "Adding a real device was not tested on it.",
                None,
                "compatibility.md#checked-automatically",
            )
            return
        options = self._entry.options
        reports = bool(options.get(OPT_ALLOW_UNTESTED_VERSION, False))
        writes = bool(options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False))
        detail = (
            f"UniFi Network {version} is untested. Reports are "
            f"{'allowed' if reports else 'paused'}, writes are "
            f"{'allowed' if writes else 'blocked'} on it."
        )
        self._add(
            "network_version",
            CheckStatus.WARNING if reports else CheckStatus.PROBLEM,
            detail,
            "Enable 'Allow reports on an untested UniFi Network version' in the "
            "options to run reports, and please report the version.",
            "compatibility.md",
        )

    async def _check_lists(self, client: UnifiClientProtocol) -> bool:
        """Read the three lists. False when the certificate changed."""
        clients, err = await self._read(client.async_list_thread_clients)
        if isinstance(err, UnifiCertificateChanged):
            return self._stop_on_certificate()
        self._clients = clients
        if clients is not None:
            self._non_thread_ids = client.non_thread_client_ids()
            self._add(
                "client_list",
                CheckStatus.OK if clients else CheckStatus.WARNING,
                f"Readable, {len(clients)} Thread client(s) listed.",
                None
                if clients
                else "Check that UniFi has a Thread network with devices on it.",
                None if clients else "thread-health.md",
            )
        else:
            self._add(
                "client_list",
                CheckStatus.PROBLEM,
                f"Not readable ({type(err).__name__}).",
                "The account needs Network View Only or higher. Run the doctor "
                "again if UniFi was restarting.",
                "unifi-account-permissions.md#permissions-by-mode",
            )
        nodes, err = await self._read(client.async_list_matter_nodes)
        if isinstance(err, UnifiCertificateChanged):
            return self._stop_on_certificate()
        self._nodes = nodes
        self._check_node_list(nodes, err)
        networks, err = await self._read(client.async_list_thread_networks)
        if isinstance(err, UnifiCertificateChanged):
            return self._stop_on_certificate()
        self._networks = networks
        if networks is not None:
            self._unifi_networks = frozenset(n.name for n in networks)
            routers = sum(n.border_routers_online for n in networks)
            self._add(
                "thread_networks",
                CheckStatus.OK if networks else CheckStatus.WARNING,
                f"Readable, {len(networks)} Thread network(s), {routers} border "
                "router(s) online.",
                None if networks else "UniFi lists no Thread network.",
                None if networks else "thread-health.md",
            )
        else:
            self._add(
                "thread_networks",
                CheckStatus.WARNING,
                f"Not readable ({type(err).__name__}). Only the Thread health "
                "sensors need it.",
                "Check the account role; run the doctor again if UniFi was restarting.",
                "thread-health.md",
            )
        return True

    def _stop_on_certificate(self) -> bool:
        self._certificate_changed()
        for key in ("client_list", "matter_node_list", "thread_networks", "unifi_role"):
            if key not in self._checks:
                self._skip(key, "Not checked: the certificate changed.")
        return False

    def _check_node_list(
        self, nodes: list[Any] | None, err: BaseException | None
    ) -> None:
        api = self._write_mode == WRITE_MODE_API
        if nodes is not None:
            self._add(
                "matter_node_list",
                CheckStatus.OK,
                f"Readable, {len(nodes)} Matter node(s) in UniFi.",
            )
            self._add(
                "unifi_role",
                CheckStatus.OK,
                "The role may read the Matter node list. Whether it may add "
                "devices (Site Admin) is not tested: the doctor never writes."
                if api
                else "The role may read the Matter node list. Report only mode "
                "needs nothing more.",
            )
            return
        reason = err.reason if isinstance(err, UnifiWriteUnsupported) else None
        denied = reason in ("http_403", "http_404", "http_405")
        detail = (
            f"Not readable ({type(err).__name__}, "
            f"{clean_reason(reason) if reason else 'no reason'})."
        )
        self._add(
            "matter_node_list",
            CheckStatus.WARNING,
            detail + " Reports still work, but missing devices are not confirmed.",
            "Raise the account role if you want confirmed reports or write mode.",
            "unifi-account-permissions.md#permissions-by-mode",
        )
        if not denied:
            self._add(
                "unifi_role",
                CheckStatus.WARNING if api else CheckStatus.SKIPPED,
                "Cannot be told: the node list read failed for another reason "
                "than a refusal.",
                "Run the doctor again." if api else None,
                "unifi-account-permissions.md#permissions-by-mode" if api else None,
            )
        elif api:
            self._add(
                "unifi_role",
                CheckStatus.PROBLEM,
                "The role may not read the Matter node list, so it is too low "
                "for write mode.",
                "Give the account Network Site Admin while you add devices, or "
                "set write mode to report_only.",
                "unifi-account-permissions.md#permissions-by-mode",
            )
        else:
            self._add(
                "unifi_role",
                CheckStatus.WARNING,
                "The role may not read the Matter node list (probably View "
                "Only). Enough for reports, not for write mode.",
                "Nothing to do for report only mode.",
                "unifi-account-permissions.md#permissions-by-mode",
            )

    # ------------------------------------------------------------------ scope

    def _check_scope(self) -> None:
        """Report the entry's Thread network scope (issue 16). Counts only."""
        view = scope_view(self._hass, self._entry)
        block = view.write_block()
        hint = (
            "Open the integration, choose Reconfigure and pick this entry's "
            "own Thread network."
        )
        docs = "multiple-consoles.md"
        if block == SCOPE_REQUIRED:
            self._add(
                "thread_scope",
                CheckStatus.PROBLEM,
                "More than one UniFi entry is set up and this one has no Thread "
                "network scope: missing devices are not reported and nothing "
                "is added by this entry.",
                hint,
                docs,
            )
            return
        if block == SCOPE_SHARED:
            self._add(
                "thread_scope",
                CheckStatus.PROBLEM,
                "Another UniFi entry has the same Thread network scope: devices "
                "on that network are not reported missing or added by either.",
                hint,
                docs,
            )
            return
        if view.own is None:
            self._add(
                "thread_scope",
                CheckStatus.OK,
                "One UniFi entry without a scope: every Matter Thread node is "
                "compared.",
            )
            return
        matter = self._matter
        counts = (
            f" {matter.networks.get(view.own, 0)} Matter Thread node(s) report "
            f"it, {matter.no_network} report no Thread network name."
            if matter is not None and matter.readable
            else ""
        )
        if self._unifi_networks is not None and view.own not in self._unifi_networks:
            self._add(
                "thread_scope",
                CheckStatus.WARNING,
                "UniFi does not list the Thread network this entry is scoped "
                "to." + counts,
                hint,
                docs,
            )
            return
        self._add(
            "thread_scope",
            CheckStatus.OK,
            "Scoped to one Thread network." + counts,
        )

    # ------------------------------------------------------------------ drift

    def _ha_reports(self) -> tuple[HaThreadReport, ...] | None:
        matter = self._matter
        if matter is None or not matter.readable:
            return None
        return matter.thread_reports

    def _check_drift(self) -> None:
        """Compare the UniFi lists read above. Counts only."""
        if self._clients is None or self._nodes is None:
            self._skip(
                "unifi_drift",
                "Not checked: the UniFi client list and Matter node list were "
                "not both read.",
            )
            return
        drift = compute_drift(
            self._nodes,
            self._clients,
            self._networks,
            None,
            self._non_thread_ids,
        )
        detail = _drift_detail(drift)
        if drift.total:
            self._add(
                "unifi_drift",
                CheckStatus.WARNING,
                detail,
                "Compare the Matter devices and the Thread network page in the "
                "UniFi UI; a node without a client is often a device that "
                "left the network or a leftover record.",
                "thread-health.md#drift",
            )
            return
        self._add("unifi_drift", CheckStatus.OK, detail)

    def _check_ha_thread(self) -> None:
        """Compare the Thread network the Matter nodes report with UniFi's."""
        reports = self._ha_reports()
        if reports is None or self._networks is None:
            self._skip(
                "ha_thread_dataset",
                "Not checked: the Matter nodes or the UniFi Thread networks "
                "were not read.",
            )
            return
        unknown, unlisted, channel = ha_network_counts(reports, self._networks)
        reporting = len(reports) - unknown
        if reporting == 0:
            self._skip(
                "ha_thread_dataset",
                "Not checked: no Matter Thread node reports its Thread network.",
            )
            return
        detail = (
            f"{reporting} Matter Thread node(s) report a Thread network: "
            f"{unlisted} on a network UniFi does not list, {channel} on "
            f"another channel than UniFi lists. {unknown} report none."
        )
        if unlisted or channel:
            self._add(
                "ha_thread_dataset",
                CheckStatus.WARNING,
                detail,
                "Home Assistant's Matter devices may be on another Thread "
                "network than the one UniFi runs. Compare the Thread network "
                "in Home Assistant's Thread settings with UniFi's.",
                "thread-health.md#drift",
            )
            return
        self._add("ha_thread_dataset", CheckStatus.OK, detail)

    # --------------------------------------------------------------- settings

    def _check_settings(self) -> None:
        options = self._entry.options
        store = self._store
        api = self._write_mode == WRITE_MODE_API
        latch = store.write_latch if store is not None else None
        if latch is not None:
            self._add(
                "write_mode",
                CheckStatus.PROBLEM if api else CheckStatus.WARNING,
                f"Write mode is {'api' if api else 'report_only'}, latched off "
                f"(reason {clean_reason(latch.get('reason'))}).",
                "Read the write_unsupported repair issue, fix the cause, then "
                "choose write mode api in the options to re-arm it.",
                "safety-model.md",
            )
        elif api:
            self._add(
                "write_mode",
                CheckStatus.OK,
                "Write mode is api and armed."
                if store is not None
                else "Write mode is api (the latch is not known while the "
                "entry is not loaded).",
            )
        else:
            self._add("write_mode", CheckStatus.OK, "Write mode is report_only.")

        auto = bool(options.get(OPT_AUTO_SYNC, False))
        minutes = int(auto_interval(options).total_seconds() // 60)
        pause = store.auto_pause if store is not None else None
        if not auto:
            self._add("automatic_sync", CheckStatus.OK, "Automatic sync is off.")
        elif pause is not None:
            self._add(
                "automatic_sync",
                CheckStatus.WARNING,
                f"Automatic sync is on every {minutes} minutes, adds are paused "
                f"(reason {clean_reason(sanitize_code(pause.get('reason')))}).",
                "Read the auto_sync_paused repair issue and resume in the "
                "options when the cause is fixed.",
                "automatic-sync.md#resuming",
            )
        else:
            adds = api and latch is None
            self._add(
                "automatic_sync",
                CheckStatus.OK,
                f"Automatic sync is on every {minutes} minutes, "
                f"{'adds missing devices' if adds else 'reports only'}.",
            )

        if api and auto:
            self._add(
                "site_admin_credential",
                CheckStatus.WARNING,
                "Automatic adds keep a Site Admin password in Home Assistant "
                "and its backups, used unattended.",
                "Prefer manual write runs with a temporary role raise, encrypt "
                "backups, and switch automatic adds off when you do not need "
                "them.",
                "automatic-sync.md#standing-site-admin-credential",
            )
        elif api:
            self._add(
                "site_admin_credential",
                CheckStatus.OK,
                "No standing automatic adds. Lower the role and write mode "
                "again when you are done adding devices.",
            )
        else:
            self._add(
                "site_admin_credential",
                CheckStatus.OK,
                "Report only mode needs no Site Admin role.",
            )

    def _check_stale_fabric(self) -> None:
        report: SyncReport | None = (
            self._entry.runtime_data.coordinator.data if self._loaded else None
        )
        evidence = report.fabric_evidence if report is not None else None
        if evidence is None:
            self._skip(
                "stale_fabric",
                "No report with fabric evidence yet. Run the report first.",
            )
            return
        detail = (
            f"From the last report: fabric table readable on {evidence.readable} "
            f"of {evidence.nodes_total} Matter node(s), stale UniFi fabric on "
            f"{evidence.stale}."
        )
        if evidence.stale:
            self._add(
                "stale_fabric",
                CheckStatus.WARNING,
                detail,
                "Remove only the stale Ubiquiti fabric under Manage fabrics on "
                "the device page, then run the report again.",
                "stale-fabric.md#the-manual-fix-in-home-assistant",
            )
        else:
            self._add("stale_fabric", CheckStatus.OK, detail)


def _drift_detail(drift: DriftSummary) -> str:
    """Return the drift counts as one sentence. Counts only."""
    not_commissioned = sum(drift.not_commissioned.values())
    return (
        f"{drift.commissioned} of {drift.nodes_total} UniFi Matter node(s) "
        f"commissioned, {drift.clients_total} Thread client(s). "
        f"{drift.commissioned_without_client} commissioned without a Thread "
        f"client, {drift.device_count_mismatch} network(s) whose device count "
        f"differs from the client list, {drift.channel_mismatch} on another "
        f"channel. {not_commissioned} not commissioned, "
        f"{drift.controller_other} commissioned by another controller, "
        f"{drift.controller_unknown} with an unknown controller."
    )


def _entry(hass: HomeAssistant) -> ConfigEntry:
    """Return the only entry; refuse when there is none or several."""
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    if len(entries) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="entry_ambiguous"
        )
    return entries[0]


async def async_run_doctor(
    hass: HomeAssistant, entry: ConfigEntry | None = None
) -> list[Check]:
    """Run every check once and post the summary notification.

    Refused while another doctor run is in progress. Never raises for a
    failed check.
    """
    entry = entry if entry is not None else _entry(hass)
    lock = hass.data.setdefault(_LOCK, asyncio.Lock())
    if lock.locked():
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="doctor_running"
        )
    async with lock:
        checks = await _Doctor(hass, entry).async_run()
    ids = entry_ids(entry)
    persistent_notification.async_create(
        hass,
        render(checks),
        title=ids.notification_title(NOTIFICATION_TITLE),
        notification_id=ids.notification(DOCTOR_NOTIFICATION_ID),
    )
    counts: Mapping[str, int] = summarize(checks)["counts"]
    _LOGGER.debug(
        "Setup doctor: %s ok, %s warning, %s problem, %s skipped",
        counts["ok"],
        counts["warning"],
        counts["problem"],
        counts["skipped"],
    )
    return checks
