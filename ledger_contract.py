"""The response contract for the one fixed order in this local simulation."""

from starlette.responses import JSONResponse


IDENTIFIER = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
ORDER = {
    "type": "object",
    "required": ["order_id", "amount_cents", "currency"],
    "properties": {
        "order_id": IDENTIFIER,
        "amount_cents": {"type": "integer", "const": 4900},
        "currency": {"type": "string", "const": "USD"},
    },
}
CHARGE = {
    "type": "object",
    "required": [*ORDER["required"], "charge_id"],
    "properties": {**ORDER["properties"], "charge_id": IDENTIFIER},
}
ATTEMPT = {
    "type": "object",
    "required": ["order_id", "charge_id", "acknowledgment"],
    "properties": {
        "order_id": IDENTIFIER,
        "charge_id": IDENTIFIER,
        "acknowledgment": {"type": "string", "enum": ["lost", "received"]},
    },
}
SNAPSHOT = {
    "type": "object",
    "required": ["order", "ledger", "attempts", "module_sha256"],
    "properties": {
        "order": ORDER,
        "ledger": {"type": "array", "minItems": 1, "maxItems": 1, "items": CHARGE},
        "attempts": {"type": "array", "minItems": 2, "maxItems": 2, "items": ATTEMPT},
        "module_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    },
}


async def openapi(request):
    return JSONResponse({
        "openapi": "3.1.0",
        "info": {"title": "Fixed order ledger", "version": "1"},
        "paths": {
            "/ledger": {
                "get": {
                    "operationId": "readFixedLedger",
                    "responses": {
                        "200": {
                            "description": "One USD 49 charge for the fixed local order",
                            "content": {"application/json": {"schema": SNAPSHOT}},
                        },
                    },
                },
            },
        },
    })
