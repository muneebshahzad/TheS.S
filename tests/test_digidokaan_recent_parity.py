import asyncio
from unittest.mock import AsyncMock

import digidokaan


class _PaymentResponse:
    status = 200

    def __init__(self, path):
        self.path = path

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, **_kwargs):
        return {"code": "200", "data": [], "path": self.path}


class _ChequeHistorySession:
    def __init__(self):
        self.requested_cheques = []

    def get(self, url, **_kwargs):
        response = _PaymentResponse(url)
        response.text = AsyncMock(return_value=(
            '<meta name="csrf-token" content="test-token">'
            '<tr class="cheque"><td>08 Dec 2026</td><td>Cheque - 100015243805</td>'
            '<td>DigiCash</td><td>Rs.248,820</td><td>Rs.-33,029</td></tr>'
            '<tr class="cheque"><td>07 Dec 2026</td><td>'
            '<a href="/merchant-ledger/123456789012">Cheque</a></td>'
            '<td>DigiCash</td><td>Rs.100</td><td>Rs.0</td></tr>'
        ))
        response.read = AsyncMock(return_value=b"")
        return response

    def post(self, url, **kwargs):
        response = _PaymentResponse(url)
        if url.endswith("/send-otp"):
            body = {"code": 201}
        elif url.endswith("/login-new-password"):
            body = {"code": 200}
        else:
            self.requested_cheques.append(kwargs["json"]["cheque_no"])
            body = {"data": [{"tracking_no": "example", "payment_type": "COD"}]}
        response.json = AsyncMock(return_value=body)
        return response


def test_cheque_history_imports_numeric_digicash_ids_and_details():
    client = _ChequeHistorySession()
    config = {
        "base_url": "https://api.example",
        "web_url": "https://web.example",
        "phone": "923000000000",
        "password": "test",
    }
    cheques = asyncio.run(digidokaan._fetch_cheque_history(client, config, {}))

    assert client.requested_cheques == ["100015243805", "123456789012"]
    assert cheques[0]["amount"] == 248820
    assert cheques[0]["shipments"]["data"][0]["payment_type"] == "COD"


def test_stale_direct_delivery_counts_as_outstanding_and_values_reconcile():
    import main

    payments = {
        "balance": {},
        "ledger": {"data": [
            {"tracking_no": "D1", "order_status": "Delivered", "price": 5000, "payment_type": "COD", "amount": 5000},
            {"tracking_no": "R1", "order_status": "RETURNED TO SHIPPER", "price": 3000, "payment_type": "COD", "amount": 3000},
            {"tracking_no": "T1", "order_status": "Delivery In Transit", "price": 2000, "payment_type": "COD", "amount": 2000},
        ]},
        "cheques": [],
    }
    dashboard = main.build_digidokaan_payment_dashboard(
        payments,
        live_tracking_statuses={"T1": "Delivered"},
    )
    cards = {card["label"]: card for card in dashboard["cards"]}

    assert cards["Outstanding payment"]["value"] == 7000
    assert cards["Gross COD"]["value"] == 10000
    assert cards["Delivered COD"]["value"] == 5000
    assert cards["Returned value"]["value"] == 3000
    assert cards["Undelivered value"]["value"] == 2000


def test_missing_ready_balance_is_unavailable_not_zero():
    import main

    dashboard = main.build_digidokaan_payment_dashboard({
        "balance": {},
        "ledger": {"data": []},
        "cheques": [],
    })
    cards = {card["label"]: card for card in dashboard["cards"]}
    assert cards["Ready for payout"]["value"] is None


def test_payment_refresh_fetches_direct_courier_truth(monkeypatch):
    import main

    payments = {
        "ledger": {"data": [{
            "tracking_no": "173020509890",
            "order_status": "Booked",
            "payment_type": "COD",
            "amount": 29950,
        }]},
        "cheques": [],
    }

    async def delivered(_client, tracking_number, _courier):
        assert tracking_number == "173020509890"
        return [{"ProcessDescForPortal": "Delivered", "TransactionDate": "2026-11-28 16:15:00"}]

    monkeypatch.setattr(main, "fetch_tracking_data", delivered)
    statuses = asyncio.run(main.fetch_payment_live_tracking_statuses(object(), payments))
    assert statuses == {"173020509890": "Delivered"}


def test_payment_page_refreshes_in_background_and_keeps_last_success(monkeypatch):
    import main

    state = {"dashboard": None, "running": False, "error": "", "retry_at": 0.0}
    dashboard = {"cards": [], "cheques": [], "shipments": []}
    monkeypatch.setattr(main, "payment_refresh_state", state)
    monkeypatch.setattr(main, "admin_portal_is_authenticated", lambda: True)

    class _Thread:
        calls = 0

        def __init__(self, target, daemon):
            self.target = target
            self.daemon = daemon

        def start(self):
            _Thread.calls += 1

    monkeypatch.setattr(main.threading, "Thread", _Thread)
    client = main.app.test_client()
    response = client.get("/payments")
    assert response.status_code == 200
    assert b"Refreshing DigiDokaan payments" in response.data
    assert client.get("/payments").status_code == 200
    assert _Thread.calls == 1

    monkeypatch.setattr(main, "load_payment_dashboard", lambda: dashboard)
    main.refresh_payment_dashboard()
    assert b"Shipment payment ledger" in client.get("/payments").data


def test_pending_page_refreshes_in_background(monkeypatch):
    import main

    state = {"snapshot": None, "running": False, "failed": False, "retry_at": 0.0}
    monkeypatch.setattr(main, "pending_refresh_state", state)
    monkeypatch.setattr(main, "order_tracking_refresh_state", {
        "running": False, "updated_at": 1, "error": "", "shopify_count": 0, "daraz_count": 0,
    })

    class _Thread:
        calls = 0

        def __init__(self, target, daemon):
            self.target = target
            self.daemon = daemon

        def start(self):
            _Thread.calls += 1

    monkeypatch.setattr(main.threading, "Thread", _Thread)
    client = main.app.test_client()
    response = client.get("/pending")
    assert response.status_code == 200
    assert b"Refreshing pending orders" in response.data
    assert _Thread.calls == 1
