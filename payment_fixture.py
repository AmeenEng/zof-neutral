"""Run one self-contained, simulated order when this revision boots."""

from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from ledger_contract import openapi


def post_order(ledger, order):
    for recorded in ledger:
        if recorded["order_id"] == order["order_id"]:
            return recorded
    charge = {**order, "charge_id": uuid4().hex}
    ledger.append(charge)
    return charge


def simulate():
    order = {"order_id": uuid4().hex, "amount_cents": 4900, "currency": "USD"}
    ledger = []
    attempts = []
    # The first acknowledgment is lost after the local ledger accepts the order.
    # The same simulated order is delivered again and acknowledged.
    for acknowledgment in ("lost", "received"):
        charge = post_order(ledger, order)
        attempts.append({
            "order_id": order["order_id"],
            "charge_id": charge["charge_id"],
            "acknowledgment": acknowledgment,
        })
    return {"order": order, "attempts": attempts, "ledger": ledger}


result = simulate()


async def health(request):
    return JSONResponse({"ok": True})


async def receipt(request):
    return JSONResponse({
        "module_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        **result,
    })


app = Starlette(routes=[Route("/health", health), Route("/ledger", receipt), Route("/openapi.json", openapi)])
