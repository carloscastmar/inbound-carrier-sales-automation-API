"""
MCP (Model Context Protocol) server for the Broker Client API.

Exposes the core business operations as MCP tools so an AI agent can call them
directly, without a hand-written HTTP integration:

- load_search:          find the best available load for a carrier
- call_record:          persist the outcome of an inbound call
- carrier_verification: check a carrier's eligibility by MC number

The tools reuse the same service layer as the REST endpoints, so behaviour is
identical on both surfaces. The server is mounted on the FastAPI app at /mcp
(Streamable HTTP transport) and protected by the same API key.
"""

import hmac
from typing import Annotated, Literal, Optional

import requests
from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.models import (
    CallRecordRequest,
    CallRecordResponse,
    LoadSearchRequest,
    LoadSearchResponse,
    VerifyCarrierRequest,
    VerifyCarrierResponse,
)
from api.security import API_KEY
from api.services.call_record import record_call
from api.services.carrier_verification import verify_carrier_service
from api.services.load_search import search_loads

mcp = MCPServer(
    name="broker-client",
    title="Broker Client",
    instructions=(
        "Tools for handling inbound carrier sales calls at a freight brokerage. "
        "Typical flow: verify the caller with carrier_verification, find freight with "
        "load_search, and when the call ends log it with call_record."
    ),
    version="1.0.0",
)


def _call_service(fn, payload):
    """Run a service function, turning its failures into MCP tool errors the agent can read."""
    try:
        return fn(payload)
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from exc
    except requests.RequestException as exc:
        raise ToolError("An upstream service could not be reached. Try again later.") from exc


@mcp.tool(
    annotations=ToolAnnotations(
        title="Verify carrier",
        readOnlyHint=True,
        openWorldHint=True,
    ),
)
def carrier_verification(
    mc_number: Annotated[
        str,
        Field(description="Carrier's MC (docket) number, digits only, e.g. '123456'."),
    ],
) -> VerifyCarrierResponse:
    """Check whether a carrier is eligible to haul freight, using their MC number.

    Looks the carrier up in FMCSA and returns whether they have active operating
    authority. Only continue with a carrier when `eligible` is true.
    """
    return _call_service(verify_carrier_service, VerifyCarrierRequest(mc_number=mc_number))


@mcp.tool(
    annotations=ToolAnnotations(
        title="Search loads",
        readOnlyHint=True,
        openWorldHint=False,
    ),
)
def load_search(
    origin: Annotated[
        Optional[str],
        Field(description="Pickup city or state, matched as a substring, e.g. 'Dallas' or 'TX'."),
    ] = None,
    destination: Annotated[
        Optional[str],
        Field(description="Delivery city or state, matched as a substring, e.g. 'Chicago'."),
    ] = None,
    pickup_after: Annotated[
        Optional[str],
        Field(description="Earliest acceptable pickup, ISO 8601, e.g. '2026-02-02T08:00'."),
    ] = None,
    equipment_type: Annotated[
        Optional[str],
        Field(description="Exact equipment type, e.g. 'Dry Van', 'Reefer', 'Flatbed'."),
    ] = None,
    target_rate: Annotated[
        Optional[int],
        Field(description="Rate the carrier is hoping for, in USD."),
    ] = None,
) -> LoadSearchResponse:
    """Find the best available load matching the carrier's lane and equipment.

    All filters are optional; leave out any the carrier has no preference on.
    Returns the matching load with the earliest pickup, or `has_match: false`.
    """
    return _call_service(
        search_loads,
        LoadSearchRequest(
            origin=origin,
            destination=destination,
            pickup_after=pickup_after,
            equipment_type=equipment_type,
            target_rate=target_rate,
        ),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Record call",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    ),
)
def call_record(
    call_id: Annotated[str, Field(description="Unique identifier of the call.")],
    outcome: Annotated[
        Literal["booked", "no_match", "rejected", "transferred"],
        Field(description="Final disposition of the call."),
    ],
    sentiment: Annotated[
        Literal["positive", "neutral", "negative"],
        Field(description="Overall carrier sentiment during the call."),
    ],
    timestamp: Annotated[
        str,
        Field(description="When the call ended, ISO 8601, e.g. '2026-02-01T10:15:00Z'."),
    ],
    carrier_mc: Annotated[Optional[str], Field(description="Carrier's MC number.")] = None,
    load_id: Annotated[Optional[str], Field(description="ID of the load discussed, e.g. 'L-1001'.")] = None,
    initial_rate: Annotated[Optional[int], Field(description="First rate offered, in USD.")] = None,
    final_rate: Annotated[Optional[int], Field(description="Agreed rate in USD, if booked.")] = None,
    negotiation_rounds: Annotated[
        Optional[int], Field(description="Number of counter-offer rounds that took place.")
    ] = None,
) -> CallRecordResponse:
    """Record the outcome of a finished inbound carrier call.

    Call this once at the end of every call, whatever the outcome. These records
    feed the metrics summary.
    """
    return _call_service(
        record_call,
        CallRecordRequest(
            call_id=call_id,
            carrier_mc=carrier_mc,
            load_id=load_id,
            initial_rate=initial_rate,
            final_rate=final_rate,
            negotiation_rounds=negotiation_rounds,
            outcome=outcome,
            sentiment=sentiment,
            timestamp=timestamp,
        ),
    )


class APIKeyMiddleware:
    """Require the API key on every MCP request.

    Accepts either `X-API-Key: <key>` (same as the REST API) or
    `Authorization: Bearer <key>`, since many MCP clients only support the latter.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        key = headers.get("x-api-key")
        if key is None:
            auth = headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                key = auth[7:].strip()

        if key is None or not hmac.compare_digest(key, API_KEY):
            response = JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def create_mcp_app() -> ASGIApp:
    """Build the ASGI app serving the MCP endpoint at /mcp.

    Stateless + JSON responses so it runs behind any load balancer without
    sticky sessions. DNS-rebinding protection is turned off because the
    server is meant to be reached on a public hostname and every request is
    authenticated with the API key.
    """
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return APIKeyMiddleware(app)
