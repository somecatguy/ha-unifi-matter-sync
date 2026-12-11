"""Contract tests: no destructive operations, exact allowlist, no TLS bypass."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
import re

from custom_components.unifi_matter_sync import sync
from custom_components.unifi_matter_sync.unifi import api, endpoints
from custom_components.unifi_matter_sync.unifi.api import (
    MatterShareCode,
    UnifiClientProtocol,
    UnifiThreadClient,
)
from custom_components.unifi_matter_sync.unifi.client import UnifiClient

from .fakes import FAKE_MANUAL_CODE, FAKE_PIN, FAKE_QR_CODE, FakeUnifiClient

PACKAGE = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync"
FORBIDDEN_WORDS = ("delete", "remove", "forget", "unadopt", "rename")


def _public_methods(cls: type) -> list[str]:
    return [name for name, _ in inspect.getmembers(cls) if not name.startswith("__")]


def test_no_destructive_method_names() -> None:
    for cls in (UnifiClientProtocol, UnifiClient, FakeUnifiClient):
        for name in _public_methods(cls):
            assert not any(w in name.lower() for w in FORBIDDEN_WORDS), (cls, name)


def test_protocol_methods_are_exactly_the_contract() -> None:
    expected = {
        "async_login",
        "async_get_controller_info",
        "async_list_thread_clients",
        "non_thread_client_ids",
        "async_list_matter_nodes",
        "async_list_thread_networks",
        "async_probe_write_support",
        "async_add_matter_device",
        "async_set_matter_node_name",
        "async_close",
    }
    names = {n for n in _public_methods(UnifiClientProtocol) if not n.startswith("_")}
    assert names == expected


def test_no_destructive_names_anywhere_in_unifi_package() -> None:
    for path in (PACKAGE / "unifi").glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert not any(w in node.name.lower() for w in FORBIDDEN_WORDS), (
                    path,
                    node.name,
                )


def test_endpoint_allowlist_is_exact() -> None:
    nodes = "/proxy/network/v2/api/site/{site}/matter/nodes"
    node = nodes + "/{node_id}"
    assert {
        ("POST", "/api/auth/login"),
        ("GET", "/proxy/network/api/s/{site}/stat/sysinfo"),
        (
            "GET",
            "/proxy/network/v2/api/site/{site}/clients/active"
            "?includeMatterThreadClients=true",
        ),
        ("GET", nodes),
        ("GET", "/proxy/network/v2/api/site/{site}/thread-networks"),
        ("POST", nodes),
        ("PUT", node),
    } == endpoints.ALLOWED_REQUESTS
    # Exactly three mutating requests: the login, the single Matter add and
    # the single name PUT of one node.
    assert {
        ("POST", endpoints.LOGIN),
        ("POST", nodes),
        ("PUT", node),
    } == endpoints.MUTATING_REQUESTS
    for method, path in endpoints.ALLOWED_REQUESTS:
        assert method == "GET" or (method, path) in endpoints.MUTATING_REQUESTS
    # DELETE and PATCH cannot be expressed at all, and PUT only for the one
    # node path.
    assert frozenset({"GET", "POST", "PUT"}) == endpoints.ALLOWED_METHODS
    assert {m for m, _ in endpoints.ALLOWED_REQUESTS} <= endpoints.ALLOWED_METHODS
    assert [p for m, p in endpoints.ALLOWED_REQUESTS if m == "PUT"] == [node]
    assert [m for m, p in endpoints.ALLOWED_REQUESTS if p == node] == ["PUT"]


def test_exactly_one_name_write_method() -> None:
    # The one rename. Its name avoids the forbidden words on purpose, so this
    # test (not the word list) is what keeps it to one method.
    for cls in (UnifiClientProtocol, UnifiClient, FakeUnifiClient):
        writers = [n for n in _public_methods(cls) if "node_name" in n]
        assert writers == ["async_set_matter_node_name"], cls


def test_client_source_has_no_write_verbs() -> None:
    source = (PACKAGE / "unifi" / "client.py").read_text()
    tree = ast.parse(source)
    strings = {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    for verb in ("PUT", "DELETE", "PATCH"):
        assert verb not in strings


def test_no_tls_bypass_anywhere() -> None:
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text().replace(" ", "")
        assert "ssl=False" not in text, path
        assert "verify_ssl=False" not in text, path


def test_matter_internals_only_in_matter_source() -> None:
    # Only matter_source may call the raw Matter client method; everything else
    # goes through matter_source.async_open_commissioning_window.
    raw_call = re.compile(r"(?<!async_)open_commissioning_window\(")
    for path in PACKAGE.rglob("*.py"):
        if path.name == "matter_source.py":
            continue
        text = path.read_text()
        assert "runtime_data.adapter" not in text, path
        assert not raw_call.search(text), path
        assert "homeassistant.components.matter" not in text, path


def test_no_matter_runtime_data_access() -> None:
    # Another integration's runtime_data is private: the Matter client comes
    # from the public get_matter helper (asked for in the HACS review).
    for path in PACKAGE.rglob("*.py"):
        assert "runtime_data.adapter" not in path.read_text(), path
    source = (PACKAGE / "matter_source.py").read_text()
    assert "runtime_data" not in source
    assert "from homeassistant.components.matter.helpers import get_matter" in source


def test_matching_is_pure() -> None:
    text = (PACKAGE / "matching.py").read_text()
    assert "homeassistant" not in text


def test_share_code_repr_redacted() -> None:
    code = MatterShareCode(FAKE_MANUAL_CODE, FAKE_QR_CODE, FAKE_PIN, 1, 2, 3, None)  # type: ignore[arg-type]
    for text in (repr(code), str(code), f"{code}", f"{code!r}"):
        assert FAKE_MANUAL_CODE not in text
        assert FAKE_QR_CODE not in text
        assert str(FAKE_PIN) not in text


def test_thread_client_raw_excluded_from_repr_and_compare() -> None:
    a = UnifiThreadClient("1", "n", "v", "m", None, None, None, raw={"secret": "x1"})
    b = UnifiThreadClient("1", "n", "v", "m", None, None, None, raw={"other": "y"})
    assert a == b
    assert "x1" not in repr(a)


def test_exceptions_hierarchy() -> None:
    for exc in (
        api.UnifiAuthError,
        api.UnifiConnectionError,
        api.UnifiWriteUnsupported,
        api.UnifiCommissioningFailed,
        api.UnifiCertificateChanged,
        api.UnifiRateLimited,
    ):
        assert issubclass(exc, api.UnifiError)


def test_fake_and_real_client_satisfy_protocol() -> None:
    assert isinstance(FakeUnifiClient(), UnifiClientProtocol)


def test_tested_versions_single_source() -> None:
    assert frozenset({"11.0.104"}) == endpoints.TESTED_NETWORK_VERSIONS
    hits = [
        p
        for p in PACKAGE.rglob("*.py")
        if "11.0.104" in p.read_text() and p.name != "endpoints.py"
    ]
    assert hits == []


def test_contract_checked_versions_format() -> None:
    checked = endpoints._CONTRACT_CHECKED
    for version in checked:
        assert re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,4}", version), version
    assert list(checked) == sorted(
        set(checked), key=lambda v: tuple(int(p) for p in v.split("."))
    )
    assert not endpoints.TESTED_NETWORK_VERSIONS & set(checked)
    assert frozenset(checked) == endpoints.CONTRACT_CHECKED_NETWORK_VERSIONS
    assert (
        endpoints.TESTED_NETWORK_VERSIONS | set(checked)
        == endpoints.ALLOWED_NETWORK_VERSIONS
    )


def test_read_checked_versions_format() -> None:
    checked = endpoints._READ_CHECKED
    for version in checked:
        assert re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,4}", version), version
    assert list(checked) == sorted(
        set(checked), key=lambda v: tuple(int(p) for p in v.split("."))
    )
    assert frozenset(checked) == endpoints.READ_CHECKED_NETWORK_VERSIONS
    # Never in the write set: a reports verified version needs the bound
    # write toggle for every write.
    assert not endpoints.ALLOWED_NETWORK_VERSIONS & set(checked)
    assert not endpoints.TESTED_NETWORK_VERSIONS & set(checked)
    assert not endpoints.CONTRACT_CHECKED_NETWORK_VERSIONS & set(checked)


def test_report_allowed_versions_are_writes_plus_reports_verified() -> None:
    assert (
        sync.report_allowed_versions()
        == endpoints.ALLOWED_NETWORK_VERSIONS | endpoints.READ_CHECKED_NETWORK_VERSIONS
    )


def test_node_status_sets() -> None:
    assert {
        "QUEUED",
        "COMMISSIONING",
        "PROVISIONING",
        "COMMISSIONED",
        "FAILED",
        "UNVERIFIED",
        "REMOVED",
    } == endpoints.KNOWN_NODE_STATUSES
    assert not endpoints.NODE_STATUSES_IN_PROGRESS & endpoints.NODE_STATUSES_ENDED
    assert endpoints.NODE_STATUS_COMMISSIONED not in (
        endpoints.NODE_STATUSES_IN_PROGRESS | endpoints.NODE_STATUSES_ENDED
    )
    assert {
        "COMMISSIONING_REJECTED",
        "MATTER_CONTROLLER_UNREACHABLE",
        "COMMISSIONING_TIMED_OUT",
        "NO_SETUP_CODE",
    } == endpoints.KNOWN_ERROR_CODES
