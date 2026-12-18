"""Public's adapter against the models of Public's official Python SDK (github.com/PublicDotCom/
publicdotcom-py, Apache 2.0; ``pip install publicdotcom-py``), the only machine-readable description
of its API that needs no account. Skipped when the SDK is not installed.

* every order body the adapter sends must be accepted by the SDK's own ``OrderRequest`` and
  ``PreflightRequest`` (which also hold the SDK's rules on quantities and prices);
* every fixture that stands for a Public answer must be accepted by the SDK's response models;
* the adapter's status table must name every status of the SDK's ``OrderStatus``.
"""

from __future__ import annotations

import glob
import json
import os

import pytest

pytest.importorskip("public_api_sdk")
from public_api_sdk.models.account import AccountsResponse
from public_api_sdk.models.order import (
    Order,
    OrderRequest,
    OrderStatus,
    PreflightRequest,
    PreflightResponse,
)
from public_api_sdk.models.portfolio import Portfolio
from test_live_public import FIX, PublicHarness

from tradewind.live.public import STATUS


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        data = json.load(fh)
    data.pop("_source", None)
    return data


@pytest.mark.parametrize("name,model", [("accounts.json", AccountsResponse), ("portfolio.json", Portfolio),
                                        ("order.json", Order), ("preflight.json", PreflightResponse)])
def test_fixtures_are_accepted_by_the_sdk_models(name, model):
    model.model_validate(fixture(name))


def test_every_fixture_is_covered():
    covered = {"accounts.json", "portfolio.json", "order.json", "preflight.json", "place_ok.json", "token.json",
               "error_400.json", "error_401.json"}
    assert {os.path.basename(p) for p in glob.glob(os.path.join(FIX, "*.json"))} <= covered


def test_the_status_table_names_every_status_of_the_sdk():
    assert {s.value for s in OrderStatus} - set(STATUS) <= {"UNKNOWN"}, "a status the SDK lists is not mapped"
    assert set(STATUS) <= {s.value for s in OrderStatus}, "the adapter maps a status the SDK does not know"


SHAPES = [
    {"quantity": 10}, {"quantity": -10}, {"quantity": 10, "order_type": "LMT", "limit_price": 199.5},
    {"quantity": 10, "order_type": "STP", "stop_price": 190.0},
    {"quantity": 10, "order_type": "STP LMT", "limit_price": 199.5, "stop_price": 200},
    {"quantity": -10, "tif": "GTD", "good_till": 1_797_000_000 * 10**9},
]


@pytest.mark.parametrize("shape", SHAPES)
def test_every_order_body_is_valid_for_the_sdk(shape):
    h = PublicHarness()
    h.adapter.connect()
    qty = shape.pop("quantity")
    h.adapter.place(h.request("c-1", qty, **shape))
    (sent,) = [json.loads(s) for s in h.orders_sent()]
    OrderRequest.model_validate(sent)                          # by alias: orderId, orderSide, ...
    sent.pop("orderId")
    PreflightRequest.model_validate(sent)
    h.adapter.preview(h.request("c-2", qty, **shape))
    PreflightRequest.model_validate(h.venue.preflights[-1])
