import importlib
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from kinde_sdk.auth.portals import PortalPage, PortalTab, Portals

portals_module = importlib.import_module("kinde_sdk.auth.portals")


def _portals_with_token(token="test-access-token"):
    portals = Portals()
    token_manager = MagicMock()
    token_manager.get_access_token.return_value = token
    portals._get_token_manager = MagicMock(return_value=token_manager)
    return portals


def _mock_client(response_json):
    response = MagicMock()
    response.is_success = True
    response.json.return_value = response_json
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


async def _requested_query(**kwargs):
    portals = _portals_with_token()
    cm, client = _mock_client({"url": "https://example.kinde.com/portal_redirect?key=abc"})
    # Patch through the module object: kinde_sdk.auth also exports a
    # `portals` instance, which a dotted patch target finds before the
    # module on Python 3.10 and older.
    with patch.object(portals_module.httpx, "AsyncClient", return_value=cm):
        result = await portals.generate_portal_url(
            "example.kinde.com", "https://myapp.com/return", **kwargs
        )
    assert result == {"url": "https://example.kinde.com/portal_redirect?key=abc"}
    requested = client.get.call_args.args[0]
    parsed = urlparse(requested)
    assert parsed.path == "/account_api/v1/portal_link"
    return parse_qs(parsed.query)


async def test_sends_subnav_parameter_name():
    query = await _requested_query(sub_nav=PortalPage.ORGANIZATION_DETAILS)
    assert query["subnav"] == ["organization_details"]
    assert "sub_nav" not in query
    assert query["return_url"] == ["https://myapp.com/return"]
    assert "tab" not in query


async def test_defaults_to_profile():
    query = await _requested_query()
    assert query["subnav"] == ["profile"]


async def test_billing_with_tab():
    query = await _requested_query(
        sub_nav=PortalPage.ORGANIZATION_BILLING, tab=PortalTab.INVOICES
    )
    assert query["subnav"] == ["organization_billing"]
    assert query["tab"] == ["invoices"]


async def test_accepts_plain_string_values():
    query = await _requested_query(sub_nav="billing", tab="billing_information")
    assert query["subnav"] == ["billing"]
    assert query["tab"] == ["billing_information"]


@pytest.mark.parametrize(
    "tab", ["not-a-tab", "paymentMethods", "", None],
    ids=["unknown", "camel_case", "empty", "none"],
)
async def test_ignores_unknown_tab_on_billing_page(tab):
    query = await _requested_query(sub_nav=PortalPage.ORGANIZATION_BILLING, tab=tab)
    assert query["subnav"] == ["organization_billing"]
    assert "tab" not in query


async def test_ignores_tab_when_page_is_not_billing():
    query = await _requested_query(
        sub_nav=PortalPage.PROFILE, tab=PortalTab.BILLING_INFORMATION
    )
    assert query["subnav"] == ["profile"]
    assert "tab" not in query


@pytest.mark.parametrize("page", [PortalPage.BILLING, PortalPage.ORGANIZATION_BILLING])
@pytest.mark.parametrize("tab", list(PortalTab))
async def test_sends_every_tab_on_both_billing_pages(page, tab):
    query = await _requested_query(sub_nav=page, tab=tab)
    assert query["subnav"] == [page.value]
    assert query["tab"] == [tab.value]


def test_portal_page_values_match_account_api():
    values = {page.value for page in PortalPage}
    for expected in (
        "profile",
        "organization_details",
        "organization_billing",
        "organization_payment_details",
        "organization_plan_selection",
        "billing",
        "payment_details",
        "plan_details",
        "plan_selection",
    ):
        assert expected in values
    assert {tab.value for tab in PortalTab} == {
        "invoices", "payment_methods", "billing_information"
    }


def test_generated_client_sends_tab():
    from kinde_sdk.frontend.api.self_serve_portal_api import SelfServePortalApi

    api_client = MagicMock()
    api_client.param_serialize.return_value = ("GET", "url", {}, None, [])
    api = SelfServePortalApi(api_client)
    api._get_portal_link_serialize(
        subnav="billing",
        return_url="https://myapp.com/return",
        tab="invoices",
        _request_auth=None,
        _content_type=None,
        _headers=None,
        _host_index=0,
    )
    query = api_client.param_serialize.call_args.kwargs["query_params"]
    assert ("subnav", "billing") in query
    assert ("tab", "invoices") in query
