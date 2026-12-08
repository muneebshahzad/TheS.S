import asyncio
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import digidokaan


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, content_type=None):
        return self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return FakeResponse(*next(self.responses))


class DigiDokaanTrackingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        digidokaan._status_cache.clear()
        digidokaan._inflight.clear()
        digidokaan._payments_cache.clear()

    def test_requires_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(digidokaan.configuration())

    async def test_concurrent_requests_are_deduplicated_and_cached(self):
        async def delayed_status(*args):
            await asyncio.sleep(0)
            return "Delivered"

        environment = {
            "DIGIDOKAAN_PHONE": "923000000000",
            "DIGIDOKAAN_PASSWORD": "secret",
        }
        with patch.dict(os.environ, environment, clear=True), patch.object(
            digidokaan, "_fetch_status", AsyncMock(side_effect=delayed_status)
        ) as fetch:
            statuses = await asyncio.gather(
                digidokaan.fetch_tracking_status(object(), "223 22367960798"),
                digidokaan.fetch_tracking_status(object(), "22322367960798"),
            )
            cached = await digidokaan.fetch_tracking_status(object(), "22322367960798")

        self.assertEqual(statuses, ["Delivered", "Delivered"])
        self.assertEqual(cached, "Delivered")
        fetch.assert_awaited_once()

    async def test_detail_history_wins_over_stale_search_status(self):
        config = {
            "base_url": "https://digidokaan.example",
            "phone": "923000000000",
            "password": "secret",
            "gateway_id": "5",
        }
        session = FakeSession(
            [
                ({"data": [{
                    "tracking_no": "22315868148789",
                    "order_id": "PK2924A01",
                    "courier_status": "Delivery In Transit",
                }]},),
                ({"data": {"tracking_response": {"data": [
                    {"status": "Shipment - Delivery Unsuccessful", "date_time": "26/09/2026 02:13 PM"},
                    {"status": "Shipment - Out for Delivery", "date_time": "26/09/2026 11:28 AM"},
                ]}}},),
            ]
        )
        with patch.object(digidokaan, "_access_token", AsyncMock(return_value="token")):
            status = await digidokaan._fetch_status(session, "22315868148789", config)

        self.assertEqual(status, "Delivery Unsuccessful")

    async def test_search_status_is_fallback_when_detail_is_unavailable(self):
        config = {
            "base_url": "https://digidokaan.example",
            "phone": "923000000000",
            "password": "secret",
            "gateway_id": "5",
        }
        session = FakeSession(
            [
                ({"data": [{
                    "tracking_no": "22315868148789",
                    "order_id": "PK2924A01",
                    "courier_status": "Delivery In Transit",
                }]},),
                ({"message": "temporarily unavailable"}, 503),
            ]
        )
        with patch.object(digidokaan, "_access_token", AsyncMock(return_value="token")):
            status = await digidokaan._fetch_status(session, "22315868148789", config)

        self.assertEqual(status, "Delivery In Transit")

    async def test_tracking_search_retries_without_gateway_for_tcs(self):
        config = {
            "base_url": "https://digidokaan.example",
            "phone": "923000000000",
            "password": "secret",
            "gateway_id": "5",
        }
        session = FakeSession([
            ({"data": []},),
            ({"data": [{
                "tracking_no": "173018543246",
                "order_id": "TCS-1",
                "courier_status": "In Transit",
            }]},),
            ({"data": {"tracking_response": {"data": [
                {"status": "Shipment - In Transit", "date_time": "12/10/2026 01:00 PM"},
            ]}}},),
        ])
        with patch.object(digidokaan, "_access_token", AsyncMock(return_value="token")):
            status = await digidokaan._fetch_status(session, "173018543246", config)

        self.assertEqual(status, "In Transit")
        self.assertEqual(session.calls[0][1]["json"]["gateway_id"], "5")
        self.assertNotIn("gateway_id", session.calls[1][1]["json"])

    async def test_tcs_tracking_discovers_secondary_gateway(self):
        config = {
            "base_url": "https://digidokaan.example", "phone": "923000000000",
            "password": "secret", "gateway_id": "5",
        }
        session = FakeSession([
            ({"data": []},), ({"data": []},), ({"data": []},),
            ({"data": [{"tracking_no": "173018543246", "order_id": "TCS-1", "courier_status": "Out for Delivery"}]},),
            ({"data": {"tracking_response": {"data": [{"status": "Shipment - Out for Delivery"}]}}},),
        ])
        with patch.dict(os.environ, {"DIGIDOKAAN_TCS_GATEWAY_IDS": "1,8"}), patch.object(
            digidokaan, "_access_token", AsyncMock(return_value="token")
        ):
            status = await digidokaan._fetch_status(session, "173018543246", config)

        self.assertEqual(status, "Out for Delivery")
        self.assertEqual(session.calls[2][1]["json"]["gateway_id"], "1")
        self.assertEqual(session.calls[3][1]["json"]["gateway_id"], "8")

    async def test_tcs_tracking_falls_back_to_direct_detail_lookup(self):
        config = {
            "base_url": "https://digidokaan.example", "phone": "923000000000",
            "password": "secret", "gateway_id": "5",
        }
        empty_searches = [({"data": []},)] * 4
        session = FakeSession(empty_searches + [({"data": {"tracking_response": {
            "courier_status": "Out for Delivery",
            "data": [{"status": "Shipment - Out for Delivery"}],
        }}},)])
        with patch.dict(os.environ, {"DIGIDOKAAN_TCS_GATEWAY_IDS": "1,8"}), patch.object(
            digidokaan, "_access_token", AsyncMock(return_value="token")
        ):
            status = await digidokaan._fetch_status(session, "173018543246", config)

        self.assertEqual(status, "Out for Delivery")
        self.assertEqual(session.calls[-1][1]["json"]["order_no"], "173018543246")

    def test_payment_record_separates_active_cod_from_settlement(self):
        record = digidokaan._payment_record(
            {
                "order_id": "10498383",
                "external_reference_no": "PK2924A01",
                "tracking_no": "22315868148789",
                "courier_status": "Delivery In Transit",
                "created_at": "2026-09-25 14:15:00",
                "price": "11950",
            },
            {"data": {
                "order_detail": {"amount": "11950", "payment_mode": "COD", "payment_status": "0"},
                "tracking_response": {
                    "data": [{"status": "Shipment - Delivery Unsuccessful", "date_time": "26/09/2026 02:13 PM"}],
                    "delivery_charges": "307",
                    "other_charges": "0",
                    "reserve_amount": "0",
                    "total_cod_amount": "11643",
                    "amount_paid": "0",
                    "settlement_id": "",
                },
            }},
        )

        self.assertEqual(record["order_id"], "PK2924A01")
        self.assertEqual(record["shipment_status"], "Delivery Unsuccessful")
        self.assertEqual(record["payment_status"], "Awaiting delivery")
        self.assertEqual(record["net_cod"], 11643.0)
        self.assertEqual(record["amount_paid"], 0.0)

    def test_payment_record_marks_only_final_payment_states(self):
        base_order = {"order_id": "1", "tracking_no": "2231", "price": "10000"}
        delivered = digidokaan._payment_record(base_order, {"data": {
            "order_detail": {"amount": "10000", "payment_status": "0"},
            "tracking_response": {"data": [{"status": "Shipment - Delivered"}], "total_cod_amount": "9500", "amount_paid": "0"},
        }})
        returned = digidokaan._payment_record(base_order, {"data": {
            "order_detail": {"amount": "10000", "payment_status": "0"},
            "tracking_response": {"data": [{"status": "Shipment - Returned to Shipper"}], "total_cod_amount": "9500", "amount_paid": "0"},
        }})
        settled = digidokaan._payment_record(base_order, {"data": {
            "order_detail": {"amount": "10000", "payment_status": "1"},
            "tracking_response": {"data": [{"status": "Shipment - Delivered"}], "total_cod_amount": "9500", "amount_paid": "9500", "settlement_id": "SET-1"},
        }})

        self.assertEqual(delivered["payment_status"], "Pending settlement")
        self.assertEqual(returned["payment_status"], "Not payable")
        self.assertEqual(settled["payment_status"], "Settled")

    def test_negative_amount_paid_is_a_charge_not_a_payment(self):
        record = digidokaan._payment_record(
            {"order_id": "1", "tracking_no": "2231", "price": "10000"},
            {"data": {
                "order_detail": {"amount": "10000", "payment_status": "0"},
                "tracking_response": {
                    "data": [{"status": "Shipment - In Transit"}],
                    "delivery_charges": "307", "total_cod_amount": "9693", "amount_paid": "-307",
                },
            }},
        )
        self.assertEqual(record["amount_paid"], 0)
        self.assertEqual(record["outstanding"], 9693)

    def test_payment_summary_does_not_treat_active_shipments_as_due(self):
        records = [
            {"order_amount": 10000, "delivery_charges": 500, "other_charges": 0, "reserve_amount": 0, "net_cod": 9500, "amount_paid": 0, "outstanding": 9500, "payment_status": "Awaiting delivery"},
            {"order_amount": 12000, "delivery_charges": 500, "other_charges": 0, "reserve_amount": 0, "net_cod": 11500, "amount_paid": 0, "outstanding": 11500, "payment_status": "Pending settlement"},
        ]

        summary = digidokaan.summarize_payment_records(records)

        self.assertEqual(summary["expected_net_cod"], 21000.0)
        self.assertEqual(summary["awaiting_delivery"], 9500.0)
        self.assertEqual(summary["pending_settlement"], 11500.0)


def test_sleek_space_routes_digidokaan_tracking(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    assert main.is_digidokaan_tracking("22322367960798")
    assert main.courier_label_for_tracking("", "22322367960798") == "DigiDokaan"
    assert not main.is_digidokaan_tracking("LE123456")
    assert main.is_digidokaan_tracking("173018543246", "TCS")
    assert main.is_digidokaan_tracking("173018543246")
    assert main.is_tcs_tracking("173018543246")
    assert main.courier_label_for_tracking("TCS", "173018543246") == "TCS"
    assert main.courier_label_for_tracking("Call Courier", "173018543246") == "TCS"


def test_tcs_fulfillment_uses_digidokaan_tracking(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    expected = [{"ProcessDescForPortal": "In Transit"}]

    async def history(_session, tracking_number):
        assert tracking_number == "173018543246"
        return expected

    async def no_direct_history(_session, tracking_number):
        assert tracking_number == "173018543246"
        return []

    monkeypatch.setattr(main, "fetch_digidokaan_tracking_history", history)
    monkeypatch.setattr(main, "fetch_tcs_tracking_history", no_direct_history)
    result = asyncio.run(main.fetch_tracking_data(object(), "173018543246", "TCS"))
    assert result == expected


def test_newer_direct_tcs_history_wins_over_stale_digidokaan(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    async def digidokaan_history(_session, _tracking_number):
        return [{"TransactionDate": "26/11/2026 10:00 AM", "ProcessDescForPortal": "Booked"}]

    async def direct_history(_session, tracking_number):
        assert tracking_number == "173020509890"
        return [{
            "TransactionDate": "Saturday Nov 28, 2026 16:15",
            "ProcessDescForPortal": "Delivered",
            "TrackingSource": "TCS Direct",
        }]

    monkeypatch.setattr(main, "fetch_digidokaan_tracking_history", digidokaan_history)
    monkeypatch.setattr(main, "fetch_tcs_tracking_history", direct_history)
    result = asyncio.run(main.fetch_tracking_data(object(), "173020509890", "TCS"))
    assert result[-1]["ProcessDescForPortal"] == "Delivered"
    assert result[-1]["TrackingSource"] == "TCS Direct"


def test_newer_direct_trax_history_wins_over_digidokaan(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    async def digidokaan_history(_session, _tracking_number):
        return [{"TransactionDate": "27/10/2026 10:00 AM", "ProcessDescForPortal": "In Transit"}]

    async def direct_history(_session, _tracking_number):
        return [{"TransactionDate": "2026-10-28 12:00:00", "ProcessDescForPortal": "Shipment - Delivered"}]

    monkeypatch.setattr(main, "fetch_digidokaan_tracking_history", digidokaan_history)
    monkeypatch.setattr(main, "fetch_public_tracking_history", direct_history)
    result = asyncio.run(main.fetch_tracking_data(object(), "22322660078220", "DigiDokaan"))
    assert result[-1]["ProcessDescForPortal"] == "Shipment - Delivered"


def test_digidokaan_stays_primary_when_direct_trax_is_older(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    expected = [{"TransactionDate": "28/10/2026 01:00 PM", "ProcessDescForPortal": "Delivered"}]

    async def digidokaan_history(_session, _tracking_number):
        return expected

    async def direct_history(_session, _tracking_number):
        return [{"TransactionDate": "2026-10-28 12:00:00", "ProcessDescForPortal": "Shipment - In Transit"}]

    monkeypatch.setattr(main, "fetch_digidokaan_tracking_history", digidokaan_history)
    monkeypatch.setattr(main, "fetch_public_tracking_history", direct_history)
    result = asyncio.run(main.fetch_tracking_data(object(), "22322660078220", "DigiDokaan"))
    assert result == expected


def test_tracking_page_uses_cached_status_when_live_lookup_fails(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("temporary courier failure")

    monkeypatch.setattr(main, "fetch_tracking_data", unavailable)
    monkeypatch.setattr(main, "get_tracking_summary_cache_only", lambda _tracking: {
        "status": "Out For Delivery",
        "name": "Customer",
        "city": "Lahore",
    })
    monkeypatch.setattr(main, "find_shopify_order_by_tracking_number", lambda _tracking: None)
    main.app.testing = True
    with main.app.test_client() as client:
        response = client.get("/track/173019191169")
    assert response.status_code == 200
    assert b"Out For Delivery" in response.data
    assert b"Internal Server Error" not in response.data


def test_digidokaan_delivery_exceptions_need_attention(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    for status in (
        "Shipment - Shipper Advise Requested",
        "Shipment - Shipper Advice Requested",
        "Shipment - Reason Validation Required",
        "Shipment - Delivery Unsuccessful",
        "Shipment - Delivery Failed",
    ):
        assert main.is_need_attention_status(status)
        assert main.aggregate_order_status([
            {"status": status, "tracking_number": "22325168148793"}
        ]) == "Need Attention"

    assert main.aggregate_order_status([
        {"status": "Shipment - In Transit", "tracking_number": "22325168148793"}
    ]) == "In Transit"


def test_digidokaan_shipment_prefix_is_removed_before_pending_classification():
    import main

    assert main.normalize_status_bucket("Shipment - Booked") == "Booked"
    assert main.normalize_status_bucket("Shipment – Booked") == "Booked"
    assert main.normalize_courier_status_label("Shipment Delivered") == "Delivered"
    assert main.normalize_status_bucket("Shipment Delivered") == "Delivered"
    assert main.is_pending_line_item_status("Shipment - Booked")
    assert main.aggregate_order_status([
        {"status": "Shipment - Booked", "tracking_number": "22317268166527"}
    ]) == "Booked"


def test_return_statuses_are_split_into_mutually_exclusive_dashboard_buckets():
    import main

    returned_to_shipper = (
        "Return Submitted",
        "RETURN SUBMISSION",
        "Return To Sender - STAFF",
        "Returned to Sender",
        "Return to Shipper",
        "Returned to Shipper",
        "Return - Delivered to Shipper",
    )
    being_return = (
        "Out for Return",
        "OUT FOR RETURN SUBMISSION",
        "Return to Origin",
        "Return - In Transit",
        "Return - Arrived at Origin",
        "Being Return",
    )

    for status in returned_to_shipper:
        assert main.normalize_status_bucket(status) == "RETURNED TO SHIPPER"
    for status in being_return:
        assert main.normalize_status_bucket(status) == "Being Return"

    assert main.aggregate_order_status([
        {"status": "Return To Sender - STAFF", "tracking_number": "LE123"}
    ]) == "RETURNED TO SHIPPER"
    assert main.aggregate_order_status([
        {"status": "Shipment - Return - Arrived at Origin", "tracking_number": "223123"}
    ]) == "Being Return"


def test_payments_page_is_private_and_api_returns_digidokaan_ledger(monkeypatch):
    monkeypatch.setenv("INITIALIZE_APP", "false")
    import main

    client = main.app.test_client()
    response = client.get("/payments")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/admin_portal?next=/payments")

    record = {
        "order_id": "PK2924A01",
        "digidokaan_order_id": "10498383",
        "tracking_number": "22315868148789",
        "created_at": "2026-09-25 14:15:00",
        "shipment_status": "Shipment - Delivery Unsuccessful",
        "payment_mode": "COD",
        "payment_status": "Awaiting delivery",
        "raw_payment_status": "0",
        "order_amount": 11950.0,
        "delivery_charges": 307.0,
        "other_charges": 0.0,
        "reserve_amount": 0.0,
        "net_cod": 11643.0,
        "amount_paid": 0.0,
        "outstanding": 11643.0,
        "settlement_id": "",
    }
    monkeypatch.setattr(main, "load_digidokaan_payments_sync", lambda force=False: [record])
    with client.session_transaction() as session:
        session[main.ADMIN_PORTAL_SESSION_KEY] = True

    assert client.get("/payments").status_code == 200
    payload = client.get("/api/payments").get_json()
    assert payload["records"] == [record]
    assert payload["summary"]["awaiting_delivery"] == 11643.0
    assert payload["summary"]["pending_settlement"] == 0.0


def test_legacy_payment_feed_populates_alkaramat_dashboard_without_treating_failed_delivery_as_delivered():
    import main

    records = [
        {
            "order_id": "PK2924A01",
            "digidokaan_order_id": "10498383",
            "tracking_number": "22315868148789",
            "created_at": "2026-09-25 14:15:00",
            "shipment_status": "Shipment - Delivery Unsuccessful",
            "payment_status": "Awaiting delivery",
            "order_amount": 11950.0,
            "delivery_charges": 307.0,
            "net_cod": 11643.0,
            "amount_paid": 0.0,
            "outstanding": 11643.0,
        },
        {
            "order_id": "PK2925A01",
            "tracking_number": "22315868148790",
            "shipment_status": "Shipment - Delivered",
            "payment_status": "Pending settlement",
            "order_amount": 10000.0,
            "delivery_charges": 300.0,
            "net_cod": 9700.0,
            "amount_paid": 0.0,
            "outstanding": 9700.0,
        },
    ]

    dashboard = main.build_legacy_digidokaan_payment_dashboard(records)
    cards = {card["label"]: card for card in dashboard["cards"]}

    assert cards["Gross COD"]["value"] == 21950.0
    assert cards["Total shipments"]["value"] == 2
    assert cards["Delivered COD"]["value"] == 9700.0
    assert cards["Delivered COD"]["count"] == 1
    assert cards["Ready for payout"]["value"] == 9700.0
    assert len(dashboard["shipments"]) == 2


def test_official_payment_dashboard_reconciles_non_ledger_order_inventory():
    import main

    payments = {
        "balance": {"deliver_orders_payments": 950},
        "ledger": {"total_balance": 950, "data": [
            {"tracking_no": "T1", "order_no": "O1", "payment_type": "COD", "amount": 1000},
        ]},
        "cheques": [],
        "records": [
            {"order_id": "O1", "digidokaan_order_id": "D1", "tracking_number": "T1", "created_at": "2026-09-29", "shipment_status": "Delivered", "payment_status": "Pending settlement", "payment_mode": "COD", "order_amount": 1000, "delivery_charges": 50, "other_charges": 0, "reserve_amount": 0, "net_cod": 950, "amount_paid": 0},
            {"order_id": "O2", "digidokaan_order_id": "D2", "tracking_number": "T2", "created_at": "2026-09-30", "shipment_status": "In Transit", "payment_status": "Awaiting delivery", "payment_mode": "COD", "order_amount": 2000, "delivery_charges": 100, "other_charges": 0, "reserve_amount": 0, "net_cod": 1900, "amount_paid": 0},
        ],
    }
    dashboard = main.build_digidokaan_payment_dashboard(payments)
    cards = {card["label"]: card for card in dashboard["cards"]}
    rows = {row["tracking_no"]: row for row in dashboard["shipments"]}

    assert len(rows) == 2
    assert cards["Gross COD"]["value"] == 3000
    assert cards["Total shipments"]["value"] == 2
    assert cards["Outstanding payment"]["value"] == 1000
    assert rows["T2"]["order_status"] == "In Transit"


def test_official_payment_dashboard_includes_delivered_unpaid_tcs_record():
    import main

    payments = {
        "balance": {"deliver_orders_payments": 0},
        "ledger": {"total_balance": 0, "data": []},
        "cheques": [],
        "records": [{
            "order_id": "PK3083A01",
            "tracking_number": "173019191169",
            "shipment_status": "Delivered",
            "payment_status": "Pending settlement",
            "order_amount": 35449,
            "delivery_charges": 250,
            "net_cod": 35199,
            "outstanding": 35199,
        }],
    }
    dashboard = main.build_digidokaan_payment_dashboard(payments)
    cards = {card["label"]: card for card in dashboard["cards"]}

    assert cards["Ready for payout"]["count"] is None
    assert cards["Ready for payout"]["value"] == 0
    assert cards["Outstanding payment"]["value"] == 35449
    assert dashboard["shipments"][0]["tracking_no"] == "173019191169"


def test_outstanding_is_delivered_unpaid_while_ledger_balance_includes_all_unpaid():
    import main

    payments = {
        "balance": {"deliver_orders_payments": 950},
        "ledger": {"total_balance": 2850, "data": [
            {"tracking_no": "T1", "order_no": "O1", "order_status": "Delivered", "payment_type": "COD", "amount": 1000},
            {"tracking_no": "T1", "order_no": "O1", "order_status": "Delivered", "payment_type": "DC", "sub_amount": 50},
            {"tracking_no": "T2", "order_no": "O2", "order_status": "In Transit", "payment_type": "COD", "amount": 2000},
            {"tracking_no": "T2", "order_no": "O2", "order_status": "In Transit", "payment_type": "DC", "sub_amount": 100},
        ]},
        "cheques": [],
    }
    cards = {card["label"]: card for card in main.build_digidokaan_payment_dashboard(payments)["cards"]}

    assert cards["Outstanding payment"]["value"] == 1000
    assert cards["Outstanding payment"]["count"] == 1
    assert cards["Settlement API balance"]["value"] == 2850
    assert cards["Settlement API balance"]["count"] is None


def test_deduction_cheque_does_not_mark_customer_cod_paid():
    import main

    payments = {
        "balance": {},
        "ledger": {"data": [
            {"tracking_no": "173020134578", "order_status": "Delivered", "price": 4950, "payment_type": "COD", "amount": 4950},
            {"tracking_no": "173020134578", "order_status": "Delivered", "payment_type": "DC", "sub_amount": 198, "cheque_no": "DC-CHEQUE"},
        ]},
        "cheques": [{"cheque_no": "DC-CHEQUE", "status": "Paid", "shipments": {"data": []}}],
    }

    shipment = main.build_digidokaan_payment_dashboard(payments)["shipments"][0]
    assert shipment["payment_status"] == "Not paid"
    assert shipment["cheque_no"] == ""


def test_cod_cheque_and_deduction_breakdown_match_alkaramat():
    import main

    payments = {
        "balance": {},
        "ledger": {"data": [
            {"tracking_no": "22322370234394", "order_status": "Delivered", "price": 4648, "payment_type": "COD", "amount": 4648, "cheque_no": "PAYMENT-CHEQUE"},
            {"tracking_no": "22322370234394", "order_status": "Delivered", "payment_type": "DC", "sub_amount": 152, "cheque_no": "DC-CHEQUE"},
            {"tracking_no": "22322370234394", "order_status": "Delivered", "payment_type": "WHT SALES TAX", "sub_amount": 92.96, "cheque_no": "TAX-CHEQUE"},
        ]},
        "cheques": [
            {"cheque_no": "PAYMENT-CHEQUE", "status": "Paid", "shipments": {"data": []}},
            {"cheque_no": "DC-CHEQUE", "status": "Paid", "shipments": {"data": []}},
            {"cheque_no": "TAX-CHEQUE", "status": "Paid", "shipments": {"data": []}},
        ],
    }

    dashboard = main.build_digidokaan_payment_dashboard(payments)
    shipment = dashboard["shipments"][0]
    cards = {card["label"]: card for card in dashboard["cards"]}
    assert shipment["payment_status"] == "Paid"
    assert shipment["cheque_no"] == "PAYMENT-CHEQUE"
    assert shipment["courier_deductions"] == 152
    assert shipment["withholding_tax"] == 92.96
    assert cards["Courier deductions"]["value"] == 152
    assert cards["Withholding tax"]["value"] == 92.96
    assert cards["Total deductions"]["value"] == 244.96


def test_direct_delivery_exposes_stale_digidokaan_status():
    import main

    payments = {
        "balance": {},
        "ledger": {"data": [{
            "tracking_no": "22331570686328", "order_status": "Delivery In Transit",
            "price": 7499, "payment_type": "COD", "amount": 7499,
        }]},
        "cheques": [],
    }
    dashboard = main.build_digidokaan_payment_dashboard(
        payments,
        live_tracking_statuses={"22331570686328": "Delivered"},
    )
    card = next(card for card in dashboard["cards"] if card["label"] == "Delivered actual, DigiDokaan stale")
    assert card["count"] == 1
    assert card["value"] == 7499


def test_shopify_tracking_fills_capped_digidokaan_inventory_without_duplicates():
    import main

    payload = {"records": [{"tracking_number": "22300000000001", "order_amount": 1000}]}
    orders = [{
        "order_id": "PK1",
        "created_at": "2026-09-30T10:00:00",
        "total_price": 3000,
        "line_items": [
            {"tracking_number": "22300000000001", "status": "In Transit", "line_total": 1000},
            {"tracking_number": "22300000000002", "status": "Booked", "line_total": 2000},
        ],
    }]

    merged = main.merge_shopify_digidokaan_payment_records(payload, orders)
    records = {row["tracking_number"]: row for row in merged["records"]}
    assert len(records) == 2
    assert records["22300000000001"]["order_amount"] == 1000
    assert records["22300000000002"]["order_amount"] == 2000
    assert records["22300000000002"]["inventory_source"] == "shopify_fallback"
