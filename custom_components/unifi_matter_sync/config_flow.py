"""Config flow for UniFi Matter Sync: user, fingerprint confirm, scope, reauth, reconfigure, options.

Several entries are allowed (issue 16), one per UniFi console and site; the
unique id is the console id, plus the site for any site but the default one
(scope.unique_id_for). Each entry gets a Thread network scope chosen from the
networks UniFi lists.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations
import probatio

from . import matter_source
from .const import (
    AUTO_SYNC_INTERVAL_DEFAULT,
    AUTO_SYNC_INTERVALS,
    CONF_ENTRY_LABEL,
    CONF_FINGERPRINT,
    CONF_SITE,
    CONF_THREAD_EXT_PAN_ID,
    CONF_THREAD_NETWORK,
    CONF_WRITE_MODE,
    DEFAULT_PORT,
    DEFAULT_SITE,
    DEFAULT_SLEEPY_MODELS,
    DOMAIN,
    FABRIC_ALERTS_DEFAULT,
    HEALTH_INTERVAL_MAX,
    HEALTH_INTERVAL_MIN,
    HEALTH_READ_NODES_DEFAULT,
    ISSUE_AUTO_SYNC_PAUSED,
    ISSUE_WRITE_UNSUPPORTED,
    MATTER_DOMAIN,
    NOTIFY_DOMAIN,
    OPT_ALLOW_FABRIC_REMOVAL,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_ALLOW_UNTESTED_VERSION_WRITE,
    OPT_AUTO_SYNC,
    OPT_AUTO_SYNC_INTERVAL,
    OPT_CLEAR_ADD_RECORDS,
    OPT_CLEAR_PENDING,
    OPT_FABRIC_ALERTS,
    OPT_HEALTH_INTERVAL,
    OPT_HEALTH_POLLING,
    OPT_HEALTH_READ_NODES,
    OPT_IGNORED_DEVICES,
    OPT_LINK_ALERTS,
    OPT_MANUAL_MAPPINGS,
    OPT_NAME_SYNC,
    OPT_NOTIFY_SERVICE,
    OPT_ONLY_UNIFI_CONSOLE,
    OPT_PARENT_FLAP_CHANGES,
    OPT_PARENT_FLAP_WINDOW_MINUTES,
    OPT_READD_DISAPPEARED,
    OPT_SLEEPY_MODELS,
    OPT_UNTESTED_WRITE_VERSION,
    OPT_WEAK_SIGNAL_DBM,
    OPT_WEAK_SIGNAL_POLLS,
    OPT_WRITE_HISTORY,
    PARENT_FLAP_CHANGES_MAX,
    PARENT_FLAP_CHANGES_MIN,
    PARENT_FLAP_WINDOW_MINUTES_MAX,
    PARENT_FLAP_WINDOW_MINUTES_MIN,
    THREAD_NETWORK_ALL,
    WEAK_SIGNAL_DBM_MAX,
    WEAK_SIGNAL_DBM_MIN,
    WEAK_SIGNAL_POLLS_MAX,
    WEAK_SIGNAL_POLLS_MIN,
    WRITE_MODE_API,
    WRITE_MODE_REPORT_ONLY,
    WRITE_MODES,
)
from .coordinator import UnifiMatterSyncData
from .health import health_settings
from .issues import async_delete_readd_issue
from .link import link_settings
from .models import HaMatterNode
from .scope import (
    clean_network,
    console_site,
    entry_ids,
    entry_scope,
    entry_scope_id,
    new_entry_label,
    new_entry_title,
    other_entries,
    same_network,
    scope_view,
    split_nodes,
    unique_id_for,
)
from .unifi import async_create_unifi_client
from .unifi.api import (
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiControllerInfo,
    UnifiError,
    clean_ext_pan_id,
)
from .unifi.client import (
    async_fetch_fingerprint,
    format_fingerprint,
    normalize_fingerprint,
)

_LOGGER = logging.getLogger(__name__)

CONF_CONFIRM_FINGERPRINT = "confirm_fingerprint"
CONF_CONFIRM_RISKY = "confirm_risky"
# Sections of the Settings form (issue 130). Stored option keys stay flat.
SECTION_SYNC = "sync"
SECTION_HEALTH = "health"
SECTION_DEVICES = "devices"
SECTION_ADVANCED = "advanced"
CONF_NODE = "node"
CONF_THREAD_CLIENT = "thread_client"
UNMAPPED = "unmapped_choice"
NOTIFY_SERVICE_RE = re.compile(rf"{NOTIFY_DOMAIN}\.[a-z0-9_]+")

HEALTH_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=HEALTH_INTERVAL_MIN,
        max=HEALTH_INTERVAL_MAX,
        step=1,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="min",
    )
)


def _number_selector(low: int, high: int, unit: str | None) -> NumberSelector:
    """Return a whole number box between `low` and `high`."""
    config = NumberSelectorConfig(
        min=low, max=high, step=1, mode=NumberSelectorMode.BOX
    )
    if unit is not None:
        config["unit_of_measurement"] = unit
    return NumberSelector(config)


WEAK_SIGNAL_DBM_SELECTOR = _number_selector(
    WEAK_SIGNAL_DBM_MIN, WEAK_SIGNAL_DBM_MAX, "dBm"
)
WEAK_SIGNAL_POLLS_SELECTOR = _number_selector(
    WEAK_SIGNAL_POLLS_MIN, WEAK_SIGNAL_POLLS_MAX, None
)
PARENT_FLAP_CHANGES_SELECTOR = _number_selector(
    PARENT_FLAP_CHANGES_MIN, PARENT_FLAP_CHANGES_MAX, None
)
PARENT_FLAP_WINDOW_SELECTOR = _number_selector(
    PARENT_FLAP_WINDOW_MINUTES_MIN, PARENT_FLAP_WINDOW_MINUTES_MAX, "min"
)

WRITE_MODE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(WRITE_MODES),
        translation_key=CONF_WRITE_MODE,
        mode=SelectSelectorMode.DROPDOWN,
    )
)

AUTO_SYNC_INTERVAL_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(AUTO_SYNC_INTERVALS),
        translation_key=OPT_AUTO_SYNC_INTERVAL,
        mode=SelectSelectorMode.DROPDOWN,
    )
)

USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): TextSelector(),
        probatio.Required(CONF_PORT, default=DEFAULT_PORT): NumberSelector(
            NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
        ),
        probatio.Required(CONF_USERNAME): TextSelector(),
        probatio.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        probatio.Required(CONF_SITE, default=DEFAULT_SITE): TextSelector(),
    }
)

RECONFIGURE_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): TextSelector(),
        probatio.Required(CONF_PORT, default=DEFAULT_PORT): NumberSelector(
            NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
        ),
        probatio.Required(CONF_USERNAME): TextSelector(),
        probatio.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        probatio.Required(CONF_SITE, default=DEFAULT_SITE): TextSelector(),
    }
)


def _scope_selector(names: list[str], custom: bool = False) -> SelectSelector:
    """Return the Thread network choice: no scope, then UniFi's networks."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=THREAD_NETWORK_ALL, label=THREAD_NETWORK_ALL),
                *(SelectOptionDict(value=n, label=n) for n in names),
            ],
            mode=SelectSelectorMode.DROPDOWN,
            custom_value=custom,
            # Translates the "no scope" choice by value; names stay as given.
            translation_key=CONF_THREAD_NETWORK,
        )
    )


def _network_names(networks: list[Any] | None) -> list[str]:
    """Return the usable, distinct Thread network names, sorted."""
    names = {clean_network(getattr(n, "name", None)) for n in networks or ()}
    return sorted(n for n in names if n is not None)


def _network_ids(networks: list[Any] | None) -> dict[str, str]:
    """Return the extended PAN id of each Thread network name UniFi lists.

    Only a name that exactly one listed network has, with a usable id, gets
    one: two networks with the same name cannot be told apart by name, so
    the scope falls back to the name alone (never to a guessed network).
    """
    seen: dict[str, list[str | None]] = {}
    for n in networks or ():
        name = clean_network(getattr(n, "name", None))
        if name is not None:
            seen.setdefault(name, []).append(
                clean_ext_pan_id(getattr(n, "ext_pan_id", None))
            )
    return {
        name: ids[0]
        for name, ids in seen.items()
        if len(ids) == 1 and ids[0] is not None
    }


def _scope_in_use(
    hass: HomeAssistant,
    network: str | None,
    entry_id: str,
    ext_pan_id: str | None = None,
) -> bool:
    """Return True when another entry already has this Thread network scope."""
    return network is not None and any(
        same_network(network, ext_pan_id, entry_scope(e), entry_scope_id(e)) is True
        for e in other_entries(hass, entry_id)
    )


# Prefilled from the entry; the password never is.
RECONFIGURE_SUGGESTED = (CONF_HOST, CONF_PORT, CONF_USERNAME, CONF_SITE)

CONFIRM_RISKY_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_CONFIRM_RISKY, default=False): BooleanSelector()}
)

FINGERPRINT_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_CONFIRM_FINGERPRINT, default=False): BooleanSelector()}
)


async def _async_validate(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> tuple[UnifiControllerInfo, list[str] | None, dict[str, str]]:
    """Log in, read controller info, the Thread clients and Thread networks.

    The Thread network names fill the scope choice; None when they could not
    be read (a missing permission is not a setup error). The third item maps
    a name to its extended PAN id where UniFi gives one (see _network_ids).
    """
    client = async_create_unifi_client(hass, data)
    try:
        await client.async_login()
        info = await client.async_get_controller_info()
        await client.async_list_thread_clients()
        try:
            listed = await client.async_list_thread_networks()
            names: list[str] | None = _network_names(listed)
            ids = _network_ids(listed)
        except UnifiCertificateChanged:
            raise
        except UnifiError as err:
            _LOGGER.debug("Thread networks not readable: %s", type(err).__name__)
            names = None
            ids = {}
    finally:
        await client.async_close()
    return info, names, ids


def _error_key(err: BaseException) -> str:
    """Map an error to a form error key; log unexpected ones at error level.

    Only the class name is logged: a message or traceback can carry the host
    or response text, and the flow input holds the password.
    """
    if isinstance(err, UnifiAuthError):
        return "invalid_auth"
    if isinstance(err, UnifiCertificateChanged):
        return "certificate_mismatch"
    if isinstance(err, UnifiError):
        return "cannot_connect"
    _LOGGER.error("Unexpected error in the config flow: %s", type(err).__name__)
    return "unknown"


def _fingerprint_error_key(err: BaseException) -> str:
    """Map an error while reading the certificate to a form error key."""
    if isinstance(err, UnifiConnectionError):
        return "cannot_connect"
    return _error_key(err)


class UnifiMatterSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow state."""
        self._pending: dict[str, Any] = {}
        self._fingerprint: str | None = None
        self._networks: list[str] = []
        self._network_ids: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return UnifiMatterSyncOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the console address and a dedicated local account."""
        if not self.hass.config_entries.async_loaded_entries(MATTER_DOMAIN):
            return self.async_abort(reason="matter_not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                **user_input,
                CONF_PORT: int(user_input[CONF_PORT]),
                CONF_WRITE_MODE: user_input.get(
                    CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY
                ),
            }
            try:
                fingerprint = await async_fetch_fingerprint(
                    data[CONF_HOST], data[CONF_PORT]
                )
            except Exception as err:  # noqa: BLE001 - shown as a form error
                errors["base"] = _fingerprint_error_key(err)
            else:
                self._pending = data
                self._fingerprint = fingerprint
                return await self.async_step_fingerprint()
        suggested = {k: v for k, v in (user_input or {}).items() if k != CONF_PASSWORD}
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, suggested),
            errors=errors,
        )

    async def async_step_fingerprint(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the certificate fingerprint for out of band comparison."""
        assert self._fingerprint is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_CONFIRM_FINGERPRINT):
                errors["base"] = "fingerprint_not_confirmed"
            else:
                data = {**self._pending, CONF_FINGERPRINT: self._fingerprint}
                try:
                    info, names, ids = await _async_validate(self.hass, data)
                except Exception as err:  # noqa: BLE001 - shown as a form error
                    key = _error_key(err)
                    return self.async_show_form(
                        step_id="user",
                        data_schema=self.add_suggested_values_to_schema(
                            USER_SCHEMA,
                            {
                                k: v
                                for k, v in self._pending.items()
                                if k
                                in (
                                    CONF_HOST,
                                    CONF_PORT,
                                    CONF_USERNAME,
                                    CONF_SITE,
                                    CONF_WRITE_MODE,
                                )
                            },
                        ),
                        errors={"base": key},
                    )
                site = str(data.get(CONF_SITE, DEFAULT_SITE))
                if self._console_site_taken(info.controller_id, site, None):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(
                    unique_id_for(
                        info.controller_id,
                        site,
                        (e.unique_id for e in self._async_current_entries()),
                    )
                )
                self._abort_if_unique_id_configured()
                self._pending = data
                self._networks = names or []
                self._network_ids = ids
                return await self.async_step_scope()
        return self.async_show_form(
            step_id="fingerprint",
            data_schema=FINGERPRINT_SCHEMA,
            errors=errors,
            description_placeholders={
                "fingerprint": format_fingerprint(self._fingerprint),
                "host": str(self._pending.get(CONF_HOST, "")),
            },
        )

    @staticmethod
    def _other_console(entry: ConfigEntry, controller_id: str) -> bool:
        """Return True when the console answering is not the entry's console.

        A different console never takes over an entry, its mappings and add
        records (reauth and reconfigure); that needs a new entry.
        """
        return console_site(entry)[0] != controller_id

    def _console_site_taken(
        self, console: str, site: str, entry_id: str | None
    ) -> bool:
        """Return True when another entry has this console and site."""
        return any(
            console_site(e) == (console, site)
            for e in self._async_current_entries(include_ignore=False)
            if e.entry_id != entry_id
        )

    async def async_step_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the Thread network this entry is responsible for (issue 16)."""
        names = self._networks
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = str(user_input.get(CONF_THREAD_NETWORK, THREAD_NETWORK_ALL))
            network = None if choice == THREAD_NETWORK_ALL else clean_network(choice)
            if choice != THREAD_NETWORK_ALL and network not in names:
                errors[CONF_THREAD_NETWORK] = "thread_network_unknown"
            elif _scope_in_use(
                self.hass, network, "", self._network_ids.get(network or "")
            ):
                errors[CONF_THREAD_NETWORK] = "thread_network_in_use"
            else:
                return self._async_create(network)
        if len(names) == 1:
            default = names[0]
        elif not names:
            default = THREAD_NETWORK_ALL
        else:
            default = None
        key = (
            probatio.Required(CONF_THREAD_NETWORK, default=default)
            if default is not None
            else probatio.Required(CONF_THREAD_NETWORK)
        )
        return self.async_show_form(
            step_id="scope",
            data_schema=probatio.Schema({key: _scope_selector(names)}),
            errors=errors,
            description_placeholders={"count": str(len(names))},
        )

    def _async_create(self, network: str | None) -> ConfigFlowResult:
        """Create the entry; a second entry carries its own ids and names."""
        data: dict[str, Any] = {
            **self._pending,
            CONF_THREAD_NETWORK: network,
        }
        # Only when UniFi gave one: else the scope matches by name only.
        if network is not None and network in self._network_ids:
            data[CONF_THREAD_EXT_PAN_ID] = self._network_ids[network]
        label: str | None = None
        if self._async_current_entries(include_ignore=False):
            label = new_entry_label(
                network, str(data.get(CONF_SITE, DEFAULT_SITE)).strip()
            )
            data[CONF_ENTRY_LABEL] = label
        return self.async_create_entry(title=new_entry_title(label), data=data)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth after an auth failure or certificate change."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for credentials again and re-check the certificate."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                fingerprint = await async_fetch_fingerprint(
                    entry.data[CONF_HOST], int(entry.data[CONF_PORT])
                )
            except Exception as err:  # noqa: BLE001 - shown as a form error
                errors["base"] = _fingerprint_error_key(err)
            else:
                self._pending = {
                    **entry.data,
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                self._fingerprint = fingerprint
                if normalize_fingerprint(fingerprint) != normalize_fingerprint(
                    entry.data[CONF_FINGERPRINT]
                ):
                    return await self.async_step_reauth_fingerprint()
                return await self._async_finish_reauth()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_USERNAME, default=entry.data.get(CONF_USERNAME, "")
                    ): TextSelector(),
                    probatio.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth_fingerprint(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require an explicit new confirmation after a certificate change."""
        assert self._fingerprint is not None
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_CONFIRM_FINGERPRINT):
                return await self._async_finish_reauth()
            errors["base"] = "fingerprint_not_confirmed"
        return self.async_show_form(
            step_id="reauth_fingerprint",
            data_schema=FINGERPRINT_SCHEMA,
            errors=errors,
            description_placeholders={
                "old_fingerprint": format_fingerprint(entry.data[CONF_FINGERPRINT]),
                "fingerprint": format_fingerprint(self._fingerprint),
                "host": str(entry.data.get(CONF_HOST, "")),
            },
        )

    async def _async_finish_reauth(self) -> ConfigFlowResult:
        assert self._fingerprint is not None
        entry = self._get_reauth_entry()
        data = {**self._pending, CONF_FINGERPRINT: self._fingerprint}
        try:
            info, _, _ = await _async_validate(self.hass, data)
        except Exception as err:  # noqa: BLE001 - shown as a form error
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=probatio.Schema(
                    {
                        probatio.Required(
                            CONF_USERNAME, default=data.get(CONF_USERNAME, "")
                        ): TextSelector(),
                        probatio.Required(CONF_PASSWORD): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                    }
                ),
                errors={"base": _error_key(err)},
            )
        if self._other_console(entry, info.controller_id):
            return self.async_abort(reason="wrong_controller")
        # The entry has an update listener (options), so Home Assistant 2026.10
        # deprecates async_update_reload_and_abort here (an error from
        # 2026.12). Update, schedule the reload and abort, as reconfigure does.
        # The options and the store (keyed by entry id) are kept as they are.
        self.hass.config_entries.async_update_entry(entry, data=data)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address, port, account or site of the configured console.

        Only the certificate is read here; credentials are sent after the
        fingerprint is known to be pinned or was confirmed again.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = str(
                user_input.get(
                    CONF_THREAD_NETWORK, entry_scope(entry) or THREAD_NETWORK_ALL
                )
            )
            data = {
                **entry.data,
                CONF_HOST: str(user_input[CONF_HOST]).strip(),
                CONF_PORT: int(user_input[CONF_PORT]),
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_SITE: user_input[CONF_SITE],
                CONF_THREAD_NETWORK: None
                if choice == THREAD_NETWORK_ALL
                else clean_network(choice),
            }
            try:
                fingerprint = await async_fetch_fingerprint(
                    data[CONF_HOST], data[CONF_PORT]
                )
            except Exception as err:  # noqa: BLE001 - shown as a form error
                errors["base"] = _fingerprint_error_key(err)
            else:
                self._pending = data
                self._fingerprint = fingerprint
                if not _same_host(data[CONF_HOST], entry.data[CONF_HOST]):
                    # A new address may be a different console: always ask.
                    return await self.async_step_reconfigure_new_console()
                if normalize_fingerprint(fingerprint) != normalize_fingerprint(
                    entry.data[CONF_FINGERPRINT]
                ):
                    return await self.async_step_reconfigure_fingerprint()
                return await self._async_finish_reconfigure()
        return self._show_reconfigure_form(user_input or entry.data, errors)

    def _show_reconfigure_form(
        self, values: Mapping[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult:
        """Show the reconfigure form; the password is never filled in.

        The Thread network choice lists the networks of the last health poll
        and the current scope; another name can be typed and is checked
        against UniFi's live list after the login.
        """
        entry = self._get_reconfigure_entry()
        raw = values.get(CONF_THREAD_NETWORK)
        # The form's own "no scope" choice is not a network name.
        current = None if raw == THREAD_NETWORK_ALL else clean_network(raw)
        names = set(self._known_networks(entry))
        if current is not None:
            names.add(current)
        schema = RECONFIGURE_SCHEMA.extend(
            {
                probatio.Optional(
                    CONF_THREAD_NETWORK, default=current or THREAD_NETWORK_ALL
                ): _scope_selector(sorted(names), custom=True)
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {k: v for k, v in values.items() if k in RECONFIGURE_SUGGESTED},
            ),
            errors=errors,
        )

    @staticmethod
    def _known_networks(entry: ConfigEntry) -> list[str]:
        """Return the Thread network names of the entry's last health poll."""
        if entry.state is not ConfigEntryState.LOADED:
            return []
        data = getattr(getattr(entry.runtime_data, "health", None), "data", None)
        return _network_names(list(getattr(data, "networks", None) or ()))

    async def async_step_reconfigure_fingerprint(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require an explicit confirmation of a new certificate (same address)."""
        return await self._async_reconfirm_step("reconfigure_fingerprint", user_input)

    async def async_step_reconfigure_new_console(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require a confirmation for a new address, even with the pinned certificate."""
        return await self._async_reconfirm_step("reconfigure_new_console", user_input)

    async def _async_reconfirm_step(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        assert self._fingerprint is not None
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_CONFIRM_FINGERPRINT):
                return await self._async_finish_reconfigure()
            errors["base"] = "fingerprint_not_confirmed"
        return self.async_show_form(
            step_id=step_id,
            data_schema=FINGERPRINT_SCHEMA,
            errors=errors,
            description_placeholders={
                "old_host": str(entry.data.get(CONF_HOST, "")),
                "host": str(self._pending.get(CONF_HOST, "")),
                "old_fingerprint": format_fingerprint(entry.data[CONF_FINGERPRINT]),
                "fingerprint": format_fingerprint(self._fingerprint),
            },
        )

    async def _async_finish_reconfigure(self) -> ConfigFlowResult:
        """Log in with the pinned fingerprint and check the console identity."""
        assert self._fingerprint is not None
        entry = self._get_reconfigure_entry()
        data = {**self._pending, CONF_FINGERPRINT: self._fingerprint}
        try:
            info, names, ids = await _async_validate(self.hass, data)
        except Exception as err:  # noqa: BLE001 - shown as a form error
            return self._show_reconfigure_form(data, {"base": _error_key(err)})
        # The same check as reauth: a different console never takes over the
        # entry, its mappings and add records. That needs a new entry.
        console = console_site(entry)[0]
        if self._other_console(entry, info.controller_id):
            return self.async_abort(reason="wrong_controller")
        site = str(data.get(CONF_SITE, DEFAULT_SITE))
        if self._console_site_taken(console, site, entry.entry_id):
            return self.async_abort(reason="already_configured")
        network = clean_network(data.get(CONF_THREAD_NETWORK))
        # The id UniFi lists for the chosen name now; else the stored one when
        # the name is unchanged (UniFi list unreadable or ambiguous); else
        # none, and the scope matches by name only.
        if network is None:
            ext_pan_id = None
        elif network in ids:
            ext_pan_id = ids[network]
        elif network == entry_scope(entry):
            ext_pan_id = entry_scope_id(entry)
        else:
            ext_pan_id = None
        if ext_pan_id is None:
            data.pop(CONF_THREAD_EXT_PAN_ID, None)
        else:
            data[CONF_THREAD_EXT_PAN_ID] = ext_pan_id
        error = None
        # A new scope must be one UniFi lists now; an unchanged one is kept
        # even when the list could not be read.
        if (
            network is not None
            and network != entry_scope(entry)
            and (names is None or network not in names)
        ):
            error = "thread_network_unknown"
        if error is None and _scope_in_use(
            self.hass, network, entry.entry_id, ext_pan_id
        ):
            error = "thread_network_in_use"
        if error is not None:
            return self._show_reconfigure_form(data, {CONF_THREAD_NETWORK: error})
        # The unique id is kept, also when the site changed: console_site
        # reads the site from the data, so the duplicate check above stays
        # right and an existing entry's unique id never changes.
        # The entry has an update listener (options), so the reload is
        # scheduled here instead of by async_update_reload_and_abort. The
        # options and the store (keyed by entry id) are kept as they are.
        title = entry.title
        old_label = entry.data.get(CONF_ENTRY_LABEL)
        old_site = console_site(entry)[1].strip()
        if (
            isinstance(old_label, str)
            and old_label
            and (network != entry_scope(entry) or site != old_site)
            and old_label == new_entry_label(entry_scope(entry), old_site)
        ):
            # The label was derived from the old scope or site (never a
            # custom one), so it follows the change. An entry without a
            # label keeps its legacy ids and names.
            label = new_entry_label(network, site.strip())
            data[CONF_ENTRY_LABEL] = label
            title = new_entry_title(label)
        if network != entry_scope(entry) or ext_pan_id != entry_scope_id(entry):
            # A changed scope starts the debounce again: observations made for
            # the old scope say nothing about the new one.
            runtime = getattr(entry, "runtime_data", None)
            if (manager := getattr(runtime, "sync_manager", None)) is not None:
                manager.clear_streaks()
        self.hass.config_entries.async_update_entry(entry, data=data, title=title)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")


def _same_host(new: str, old: str) -> bool:
    """Return True when two console addresses are the same (case, spaces)."""
    return new.strip().casefold() == old.strip().casefold()


def _node_label(node: HaMatterNode) -> str:
    return f"{node.name} ({node.vendor} {node.model}) node {node.node_id}"


def _store_key_options(
    keys: Mapping[str, Any], nodes: list[HaMatterNode]
) -> list[SelectOptionDict]:
    """Readable choices for store entries keyed by HA node id."""
    by_key = {n.key: n for n in nodes}
    return [
        SelectOptionDict(
            value=key,
            label=_node_label(by_key[key]) if key in by_key else f"node {key}",
        )
        for key in sorted(keys, key=lambda k: (len(k), k))
    ]


def _flatten_sections(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Return the Settings input as one flat dict (sections merged)."""
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if isinstance(value, Mapping):
            flat.update(value)
        else:
            flat[key] = value
    return flat


class UnifiMatterSyncOptionsFlow(OptionsFlow):
    """Options: sync, health, devices, advanced, manual mappings."""

    def __init__(self) -> None:
        """Initialize."""
        self._node_key: str | None = None
        self._settings: dict[str, Any] | None = None

    async def _async_nodes(self) -> list[HaMatterNode] | None:
        try:
            nodes = await matter_source.async_get_nodes(
                self.hass,
                self.config_entry.options.get(OPT_SLEEPY_MODELS, DEFAULT_SLEEPY_MODELS),
            )
        except HomeAssistantError:
            return None
        # Offer only nodes of this entry's Thread network, but keep nodes
        # that are already stored so existing selections are not lost.
        kept, out = split_nodes(nodes, scope_view(self.hass, self.config_entry))
        stored = {
            *(str(k) for k in self.config_entry.options.get(OPT_IGNORED_DEVICES, [])),
            *(str(k) for k in self.config_entry.options.get(OPT_MANUAL_MAPPINGS, {})),
        }
        return kept + [n for n in out if n.key in stored]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options menu."""
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "map_node"]
        )

    def _current_mode(self, latched: bool) -> str:
        """Return the write mode the form shows (report only while latched)."""
        if latched:
            return WRITE_MODE_REPORT_ONLY
        return str(
            self.config_entry.options.get(
                CONF_WRITE_MODE,
                self.config_entry.data.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY),
            )
        )

    def _new_risks(self, flat: Mapping[str, Any], latched: bool) -> list[str]:
        """Return the risky settings that this save switches from off to on."""
        options = self.config_entry.options
        risks: list[str] = []
        if (
            str(flat.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY)) == WRITE_MODE_API
            and self._current_mode(latched) != WRITE_MODE_API
        ):
            risks.append("risk_write_mode")
        if flat.get(OPT_ALLOW_FABRIC_REMOVAL) and not options.get(
            OPT_ALLOW_FABRIC_REMOVAL
        ):
            risks.append("risk_fabric_removal")
        if flat.get(OPT_ONLY_UNIFI_CONSOLE) and not options.get(OPT_ONLY_UNIFI_CONSOLE):
            risks.append("risk_only_console")
        if flat.get(OPT_NAME_SYNC) and not options.get(OPT_NAME_SYNC):
            risks.append("risk_name_sync")
        if flat.get(OPT_READD_DISAPPEARED) and not options.get(OPT_READD_DISAPPEARED):
            risks.append("risk_readd_disappeared")
        return risks

    async def async_step_confirm_risky(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for an explicit "I understand" before a risky switch is saved."""
        flat = self._settings
        if flat is None:
            return await self.async_step_settings()
        runtime = (
            self.config_entry.runtime_data
            if self.config_entry.state is ConfigEntryState.LOADED
            else None
        )
        latched = runtime is not None and runtime.store.write_latch is not None
        if user_input is not None and user_input.get(CONF_CONFIRM_RISKY):
            return await self._async_save_settings(flat)
        return self.async_show_form(
            step_id="confirm_risky",
            data_schema=CONFIRM_RISKY_SCHEMA,
            errors={"base": "confirm_risky_required"} if user_input else {},
            description_placeholders={
                "risks": await self._async_notice(self._new_risks(flat, latched))
            },
        )

    async def _async_save_settings(self, flat: Mapping[str, Any]) -> ConfigFlowResult:
        """Apply the store side effects and save the options."""
        options = self.config_entry.options
        runtime = (
            self.config_entry.runtime_data
            if self.config_entry.state is ConfigEntryState.LOADED
            else None
        )
        latched = runtime is not None and runtime.store.write_latch is not None
        paused = runtime is not None and runtime.store.auto_pause is not None
        notify_service = str(flat.get(OPT_NOTIFY_SERVICE) or "").strip()
        write_mode = str(flat.get(CONF_WRITE_MODE, WRITE_MODE_REPORT_ONLY))
        if runtime is not None:
            # Choosing api while latched is an explicit request to try again.
            if write_mode == WRITE_MODE_API and latched:
                await runtime.store.async_clear_write_latch()
                if options.get(OPT_WRITE_HISTORY):
                    # Re-armed after a store reset: history starts again.
                    await runtime.store.async_mark_write_history()
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    entry_ids(self.config_entry).issue(ISSUE_WRITE_UNSUPPORTED),
                )
            if paused and flat.get(OPT_AUTO_SYNC):
                # The form showed auto sync off while adds were paused, so
                # saving it on again is the explicit request to resume.
                # Saving it off (or any other change) keeps the pause and
                # its repair issue.
                await runtime.store.async_clear_auto_pause()
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    entry_ids(self.config_entry).issue(ISSUE_AUTO_SYNC_PAUSED),
                )
            # Both clears are per device: other devices stay blocked.
            pending_keys = [str(k) for k in flat.get(OPT_CLEAR_PENDING, [])]
            if pending_keys:
                await runtime.store.async_clear_pending(*pending_keys)
            record_keys = [str(k) for k in flat.get(OPT_CLEAR_ADD_RECORDS, [])]
            if record_keys:
                await runtime.store.async_clear_add_records(
                    record_keys, await self._async_active_client_ids(runtime)
                )
                # A cleared record also ends a given up re-add and its issue.
                for key in record_keys:
                    async_delete_readd_issue(
                        self.hass, key, entry_ids(self.config_entry)
                    )
        data = {
            **options,
            CONF_WRITE_MODE: write_mode,
            OPT_IGNORED_DEVICES: list(flat.get(OPT_IGNORED_DEVICES, [])),
            OPT_SLEEPY_MODELS: list(flat.get(OPT_SLEEPY_MODELS, [])),
            OPT_ALLOW_UNTESTED_VERSION: bool(
                flat.get(OPT_ALLOW_UNTESTED_VERSION, False)
            ),
            OPT_NOTIFY_SERVICE: notify_service,
            OPT_ALLOW_UNTESTED_VERSION_WRITE: bool(
                flat.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False)
            ),
            OPT_ALLOW_FABRIC_REMOVAL: bool(flat.get(OPT_ALLOW_FABRIC_REMOVAL, False)),
            OPT_ONLY_UNIFI_CONSOLE: bool(flat.get(OPT_ONLY_UNIFI_CONSOLE, False)),
            OPT_NAME_SYNC: bool(flat.get(OPT_NAME_SYNC, False)),
            OPT_READD_DISAPPEARED: bool(flat.get(OPT_READD_DISAPPEARED, False)),
            OPT_AUTO_SYNC: bool(flat.get(OPT_AUTO_SYNC, False)),
            OPT_AUTO_SYNC_INTERVAL: interval
            if (interval := str(flat.get(OPT_AUTO_SYNC_INTERVAL, "")))
            in AUTO_SYNC_INTERVALS
            else AUTO_SYNC_INTERVAL_DEFAULT,
        }
        data[OPT_HEALTH_POLLING], data[OPT_HEALTH_INTERVAL] = health_settings(
            {**options, **flat}
        )
        data[OPT_HEALTH_READ_NODES] = bool(
            flat.get(OPT_HEALTH_READ_NODES, HEALTH_READ_NODES_DEFAULT)
        )
        data[OPT_FABRIC_ALERTS] = bool(
            flat.get(OPT_FABRIC_ALERTS, FABRIC_ALERTS_DEFAULT)
        )
        link = link_settings({**options, **flat})
        data[OPT_LINK_ALERTS] = link.enabled
        data[OPT_WEAK_SIGNAL_DBM] = link.weak_dbm
        data[OPT_WEAK_SIGNAL_POLLS] = link.weak_polls
        data[OPT_PARENT_FLAP_CHANGES] = link.flap_changes
        data[OPT_PARENT_FLAP_WINDOW_MINUTES] = int(
            link.flap_window.total_seconds() // 60
        )
        if not data[OPT_ALLOW_UNTESTED_VERSION_WRITE] or not options.get(
            OPT_ALLOW_UNTESTED_VERSION_WRITE
        ):
            # Switched on now (or off): bind it to the next detected version.
            data.pop(OPT_UNTESTED_WRITE_VERSION, None)
        return self.async_create_entry(data=data)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the settings, in sections; risky switches need a confirmation."""
        options = self.config_entry.options
        runtime = (
            self.config_entry.runtime_data
            if self.config_entry.state is ConfigEntryState.LOADED
            else None
        )
        latched = runtime is not None and runtime.store.write_latch is not None
        paused = runtime is not None and runtime.store.auto_pause is not None
        errors: dict[str, str] = {}
        flat: dict[str, Any] = {}
        current_mode = self._current_mode(latched)
        health_enabled, health_interval = health_settings(options)
        read_nodes = bool(options.get(OPT_HEALTH_READ_NODES, HEALTH_READ_NODES_DEFAULT))
        fabric_alerts = bool(options.get(OPT_FABRIC_ALERTS, FABRIC_ALERTS_DEFAULT))
        link = link_settings(options)
        flap_minutes = int(link.flap_window.total_seconds() // 60)
        ignored = list(options.get(OPT_IGNORED_DEVICES, []))
        sleepy = list(options.get(OPT_SLEEPY_MODELS, DEFAULT_SLEEPY_MODELS))
        # What the form shows for each field: the stored options (not the
        # field defaults), in the section each field lives in.
        shown: dict[str, dict[str, Any]] = {
            SECTION_SYNC: {
                CONF_WRITE_MODE: current_mode,
                # Shown off while automatic adds are paused: saving it on
                # resumes them.
                OPT_AUTO_SYNC: bool(options.get(OPT_AUTO_SYNC, False)) and not paused,
                OPT_AUTO_SYNC_INTERVAL: str(
                    options.get(OPT_AUTO_SYNC_INTERVAL, AUTO_SYNC_INTERVAL_DEFAULT)
                ),
                OPT_NOTIFY_SERVICE: str(options.get(OPT_NOTIFY_SERVICE, "")),
            },
            SECTION_HEALTH: {
                OPT_HEALTH_POLLING: health_enabled,
                OPT_HEALTH_INTERVAL: health_interval,
                OPT_HEALTH_READ_NODES: read_nodes,
                OPT_FABRIC_ALERTS: fabric_alerts,
                OPT_LINK_ALERTS: link.enabled,
                OPT_WEAK_SIGNAL_DBM: link.weak_dbm,
                OPT_WEAK_SIGNAL_POLLS: link.weak_polls,
                OPT_PARENT_FLAP_CHANGES: link.flap_changes,
                OPT_PARENT_FLAP_WINDOW_MINUTES: flap_minutes,
            },
            SECTION_DEVICES: {
                OPT_IGNORED_DEVICES: ignored,
                OPT_SLEEPY_MODELS: sleepy,
            },
            SECTION_ADVANCED: {
                OPT_ALLOW_UNTESTED_VERSION: bool(
                    options.get(OPT_ALLOW_UNTESTED_VERSION, False)
                ),
                OPT_ALLOW_UNTESTED_VERSION_WRITE: bool(
                    options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False)
                ),
                OPT_NAME_SYNC: bool(options.get(OPT_NAME_SYNC, False)),
                OPT_READD_DISAPPEARED: bool(options.get(OPT_READD_DISAPPEARED, False)),
                OPT_ALLOW_FABRIC_REMOVAL: bool(
                    options.get(OPT_ALLOW_FABRIC_REMOVAL, False)
                ),
                OPT_ONLY_UNIFI_CONSOLE: bool(
                    options.get(OPT_ONLY_UNIFI_CONSOLE, False)
                ),
            },
        }
        if user_input is not None:
            # A section the frontend did not send keeps what the form showed.
            flat = {
                **{k: v for fields in shown.values() for k, v in fields.items()},
                **_flatten_sections(user_input),
            }
            notify_service = str(flat.get(OPT_NOTIFY_SERVICE) or "").strip()
            if notify_service and not NOTIFY_SERVICE_RE.fullmatch(notify_service):
                errors[OPT_NOTIFY_SERVICE] = "invalid_notify_service"
        if user_input is not None and not errors:
            self._settings = flat
            if self._new_risks(flat, latched):
                return await self.async_step_confirm_risky()
            return await self._async_save_settings(flat)
        nodes = await self._async_nodes()
        notices: list[str] = []
        if runtime is None:
            # The clears change the store of a loaded entry only, so they
            # are not offered instead of being dropped silently.
            notices.append("clears_need_loaded_entry")
        elif nodes is None:
            # Still editable without Matter (for example to switch writes or
            # automatic sync off); devices are listed by node id only.
            notices.append("matter_devices_unavailable")
        nodes = nodes or []
        node_options = [
            SelectOptionDict(value=n.key, label=_node_label(n)) for n in nodes
        ]
        known = {o["value"] for o in node_options}
        node_options.extend(
            SelectOptionDict(value=k, label=f"node {k}")
            for k in ignored
            if k not in known
        )
        sync_fields: dict[Any, Any] = {
            probatio.Required(
                CONF_WRITE_MODE, default=current_mode
            ): WRITE_MODE_SELECTOR,
            probatio.Optional(
                OPT_AUTO_SYNC,
                # Shown off while automatic adds are paused: saving it on
                # resumes them.
                default=bool(options.get(OPT_AUTO_SYNC, False)) and not paused,
            ): BooleanSelector(),
            probatio.Optional(
                OPT_AUTO_SYNC_INTERVAL,
                default=str(
                    options.get(OPT_AUTO_SYNC_INTERVAL, AUTO_SYNC_INTERVAL_DEFAULT)
                ),
            ): AUTO_SYNC_INTERVAL_SELECTOR,
            probatio.Optional(
                OPT_NOTIFY_SERVICE,
                default=str(options.get(OPT_NOTIFY_SERVICE, "")),
            ): TextSelector(),
        }
        health_fields: dict[Any, Any] = {
            probatio.Optional(
                OPT_HEALTH_POLLING, default=health_enabled
            ): BooleanSelector(),
            probatio.Optional(
                OPT_HEALTH_INTERVAL, default=health_interval
            ): HEALTH_INTERVAL_SELECTOR,
            probatio.Optional(
                OPT_HEALTH_READ_NODES, default=read_nodes
            ): BooleanSelector(),
            probatio.Optional(
                OPT_FABRIC_ALERTS, default=fabric_alerts
            ): BooleanSelector(),
            probatio.Optional(OPT_LINK_ALERTS, default=link.enabled): BooleanSelector(),
            probatio.Optional(
                OPT_WEAK_SIGNAL_DBM, default=link.weak_dbm
            ): WEAK_SIGNAL_DBM_SELECTOR,
            probatio.Optional(
                OPT_WEAK_SIGNAL_POLLS, default=link.weak_polls
            ): WEAK_SIGNAL_POLLS_SELECTOR,
            probatio.Optional(
                OPT_PARENT_FLAP_CHANGES, default=link.flap_changes
            ): PARENT_FLAP_CHANGES_SELECTOR,
            probatio.Optional(
                OPT_PARENT_FLAP_WINDOW_MINUTES, default=flap_minutes
            ): PARENT_FLAP_WINDOW_SELECTOR,
        }
        device_fields: dict[Any, Any] = {
            probatio.Optional(OPT_IGNORED_DEVICES, default=ignored): SelectSelector(
                SelectSelectorConfig(options=node_options, multiple=True)
            ),
            probatio.Optional(OPT_SLEEPY_MODELS, default=sleepy): SelectSelector(
                SelectSelectorConfig(
                    options=sorted(set(DEFAULT_SLEEPY_MODELS) | set(sleepy)),
                    multiple=True,
                    custom_value=True,
                )
            ),
        }
        if runtime is not None:
            device_fields.update(
                {
                    probatio.Optional(OPT_CLEAR_PENDING, default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=_store_key_options(runtime.store.pending, nodes),
                            multiple=True,
                        )
                    ),
                    probatio.Optional(
                        OPT_CLEAR_ADD_RECORDS, default=[]
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=_store_key_options(
                                {**runtime.store.mappings, **runtime.store.added},
                                nodes,
                            ),
                            multiple=True,
                        )
                    ),
                }
            )
        # The irreversible switch is last, in a collapsed section.
        advanced_fields: dict[Any, Any] = {
            probatio.Optional(
                OPT_ALLOW_UNTESTED_VERSION,
                default=bool(options.get(OPT_ALLOW_UNTESTED_VERSION, False)),
            ): BooleanSelector(),
            probatio.Optional(
                OPT_ALLOW_UNTESTED_VERSION_WRITE,
                default=bool(options.get(OPT_ALLOW_UNTESTED_VERSION_WRITE, False)),
            ): BooleanSelector(),
            probatio.Optional(
                OPT_NAME_SYNC,
                default=bool(options.get(OPT_NAME_SYNC, False)),
            ): BooleanSelector(),
            probatio.Optional(
                OPT_READD_DISAPPEARED,
                default=bool(options.get(OPT_READD_DISAPPEARED, False)),
            ): BooleanSelector(),
            probatio.Optional(
                OPT_ALLOW_FABRIC_REMOVAL,
                default=bool(options.get(OPT_ALLOW_FABRIC_REMOVAL, False)),
            ): BooleanSelector(),
            probatio.Optional(
                OPT_ONLY_UNIFI_CONSOLE,
                default=bool(options.get(OPT_ONLY_UNIFI_CONSOLE, False)),
            ): BooleanSelector(),
        }
        # No default on the section keys: the frontend takes a section's own
        # default ({}) over the values of the fields inside it, which showed
        # every field empty. The values go in as nested suggested values.
        schema = probatio.Schema(
            {
                probatio.Optional(SECTION_SYNC): section(
                    probatio.Schema(sync_fields), {"collapsed": False}
                ),
                probatio.Optional(SECTION_HEALTH): section(
                    probatio.Schema(health_fields), {"collapsed": True}
                ),
                probatio.Optional(SECTION_DEVICES): section(
                    probatio.Schema(device_fields), {"collapsed": True}
                ),
                probatio.Optional(SECTION_ADVANCED): section(
                    probatio.Schema(advanced_fields), {"collapsed": True}
                ),
            }
        )
        if user_input is not None:
            # Shown again after an error: keep what was typed.
            shown = {
                name: {k: flat.get(k, v) for k, v in fields.items()}
                for name, fields in shown.items()
            }
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(schema, shown),
            errors=errors,
            description_placeholders={"notice": await self._async_notice(notices)},
        )

    async def _async_notice(self, keys: list[str]) -> str:
        """Return the translated notes for the form description (not errors)."""
        if not keys:
            return ""
        texts = await async_get_translations(
            self.hass, self.hass.config.language, "options", [DOMAIN]
        )
        prefix = f"component.{DOMAIN}.options.error."
        return "\n\n".join(texts.get(f"{prefix}{key}", key) for key in keys) + "\n\n"

    @staticmethod
    async def _async_active_client_ids(
        runtime: UnifiMatterSyncData,
    ) -> list[str] | None:
        """Return active UniFi client ids, or None (keep mappings) on error."""
        try:
            clients = await runtime.client.async_list_thread_clients()
        except UnifiError:
            return None
        return [c.thread_client_id for c in clients]

    async def async_step_map_node(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the HA Matter node to map."""
        if user_input is not None:
            self._node_key = str(user_input[CONF_NODE])
            return await self.async_step_map_client()
        nodes = await self._async_nodes()
        if nodes is None:
            return self.async_abort(reason="matter_unavailable")
        if not nodes:
            return self.async_abort(reason="no_nodes")
        schema = probatio.Schema(
            {
                probatio.Required(CONF_NODE): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=n.key, label=_node_label(n))
                            for n in nodes
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(step_id="map_node", data_schema=schema)

    async def async_step_map_client(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the UniFi Thread client from a live list."""
        assert self._node_key is not None
        options = self.config_entry.options
        if user_input is not None:
            mappings = dict(options.get(OPT_MANUAL_MAPPINGS, {}))
            choice = str(user_input[CONF_THREAD_CLIENT])
            if choice == UNMAPPED:
                mappings.pop(self._node_key, None)
            else:
                mappings[self._node_key] = choice
            return self.async_create_entry(
                data={**options, OPT_MANUAL_MAPPINGS: mappings}
            )
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        try:
            clients = (
                await self.config_entry.runtime_data.client.async_list_thread_clients()
            )
        except UnifiError:
            return self.async_abort(reason="cannot_connect")
        current = options.get(OPT_MANUAL_MAPPINGS, {}).get(self._node_key, UNMAPPED)
        select_options = [SelectOptionDict(value=UNMAPPED, label="(no manual mapping)")]
        for c in clients:
            parent = f", parent {c.parent_chain[0]}" if c.parent_chain else ""
            select_options.append(
                SelectOptionDict(
                    value=c.thread_client_id,
                    label=f"{c.name} ({c.vendor} {c.model}{parent}) #{c.thread_client_id}",
                )
            )
        schema = probatio.Schema(
            {
                probatio.Required(CONF_THREAD_CLIENT, default=current): SelectSelector(
                    SelectSelectorConfig(
                        options=select_options,
                        mode=SelectSelectorMode.DROPDOWN,
                        # Translates the "no manual mapping" choice by value;
                        # client labels stay as given.
                        translation_key="thread_client",
                    )
                )
            }
        )
        return self.async_show_form(step_id="map_client", data_schema=schema)
