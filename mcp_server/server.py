#!/usr/bin/env python3
"""RoadTrip Navigator data tools and planning guidance over stdio or Streamable HTTP."""

import argparse
import datetime
import math
import sys
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.responses import JSONResponse

# --------------------------------------------------------------------------- #
# Layout resolution: repo checkout vs installed wheel
# --------------------------------------------------------------------------- #
# A wheel vendors our clients. An unrelated site-packages/tools is not a checkout.
_HERE = Path(__file__).resolve().parent
_ANCHOR = ("tools", "border_client.py")
_VENDOR = _HERE / "_vendor"
_ROOT = _VENDOR if _VENDOR.joinpath(*_ANCHOR).is_file() else _HERE.parent
if not _ROOT.joinpath(*_ANCHOR).is_file():
    raise ImportError("roadtrip-mcp cannot locate its tools/ from %s "
                      "(broken install or moved checkout)" % _HERE)

if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools import (  # noqa: E402
    border_client,
    charging_client,
    customs_client,
    fuel_client,
    google_routes,
    lodging_client,
    parks_client,
    places_client,
    routing_client,
    weather_client,
    web_search,
)


_FALLBACK_NOTE = ("If the result has source:'fallback', the live source was "
                  "unavailable — run its searchQueries with your own web-search "
                  "tool instead of treating the call as failed.")


class _Server(FastMCP):
    """FastMCP whose argument errors name each field and what is wrong with it,
    but never repeat the value given: it can be the position of someone's home."""

    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as error:
            if not isinstance(error.__cause__, ValidationError):
                raise
            problems = "; ".join(
                "%s: %s" % (".".join(str(part) for part in e["loc"]) or "arguments", e["msg"])
                for e in error.__cause__.errors(
                    include_url=False, include_context=False, include_input=False))
            raise ToolError("Error executing tool %s: invalid arguments: %s"
                            % (name, problems)) from None


_POINT_SHAPES = '[lat, lng], [lat, lng, "label"] or {"lat": ..., "lng": ..., "label": ...}'


def _degrees(value, limit):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and -limit <= value <= limit)


def _point(item):
    """One JSON point -> ((lat, lng) or (lat, lng, label), None), or (None, problem)."""
    if isinstance(item, dict):
        lat, lng, label = item.get("lat"), item.get("lng"), item.get("label")
    elif isinstance(item, (list, tuple)) and len(item) >= 2:
        lat, lng, label = item[0], item[1], (item[2] if len(item) > 2 else None)
    else:
        return None, "is not a point"
    if not (_degrees(lat, 90) and _degrees(lng, 180)):
        return None, "needs lat from -90 to 90 and lng from -180 to 180, as numbers"
    if label is not None and not isinstance(label, str):
        return None, "has a label that is not text"
    point = (float(lat), float(lng))
    return (point + (label,) if label else point), None


def _points(items, field):
    """JSON points -> ([(lat, lng) or (lat, lng, label)], None), or (None, error).

    A point is [lat, lng], [lat, lng, label] or {lat, lng, label}; the label is
    optional text, and array elements after it are ignored. The error names the
    point by its 0-based position and never repeats what was given."""
    points = []
    for index, item in enumerate(items):
        point, problem = _point(item)
        if problem:
            return None, {"source": "error", "reason": "%s[%d] %s. Give each point as %s."
                                                       % (field, index, problem, _POINT_SHAPES)}
        points.append(point)
    return points, None


mcp = _Server(
    "roadtrip-navigator",
    instructions=(
        "Road-trip data tools for North America. Before planning a multi-day trip, "
        "call get_planning_guide for the workflow. Validate every user-supplied place "
        "name with validate_place before routing around it. " + _FALLBACK_NOTE),
)


# --------------------------------------------------------------------------- #
# Step 1 — place validation
# --------------------------------------------------------------------------- #
@mcp.tool()
def validate_place(name: str, na_bias: bool = True, limit: int = 8) -> dict:
    """Check that a user-supplied place name is a real place (OpenStreetMap via
    the free Photon geocoder) BEFORE planning around it.

    Verdicts: 'match' (canonical name + lat/lng; outsideNA=True when outside
    US/CA/MX), 'did-you-mean' (confirm suggestions with the user), 'no-match'
    (looks nonexistent — ask, never plan around it), 'unverified' (geocoder
    unreachable — web-search fallback shape; do NOT read as fake).
    na_bias prefers a US/CA/MX match over an equally-scored one elsewhere
    ("Paris" -> Paris, Texas).
    """
    return places_client.validate_place(name, na_bias=na_bias, limit=limit)


# --------------------------------------------------------------------------- #
# Step 2/3 — routing
# --------------------------------------------------------------------------- #
@mcp.tool()
def route(waypoints: list) -> dict:
    """Real driving distance and time through 2+ waypoints: TomTom when the
    server has TOMTOM_API_KEY, else OSRM (no key).

    waypoints: ordered points, each [lat, lng], [lat, lng, "label"] or
    {lat, lng, label}; labels are ignored here. Returns {source, miles, driveTime
    "XhYYm", hours}. Read source: 'tomtom' times are typical-traffic and close
    to a maps app; 'osrm' times run about 19-34% long (its public server drives
    at 80% of every posted limit), so trust its miles and discount its hours.
    Neither engine knows road closures — a pass shut for the season routes as
    open — so check closures separately. When neither engine answers it falls
    back to great-circle x 1.25 road factor and includes web-search queries —
    grade that result as an estimate, not verified. Use this instead of
    guessing distances: it is the basis for daily-drive segmentation.
    """
    pts, error = _points(waypoints, "waypoints")
    if error:
        return error
    return routing_client.route([p[:2] for p in pts])


@mcp.tool()
def route_legs(waypoints: list,
               traffic: Literal["none", "live"] = "none",
               depart_at: str = "",
               path_tolerance_m: float = 10.0,
               max_intermediates: int = 10,
               roads: bool = False) -> dict:
    """Which road Google takes between stops: each leg's metres, seconds and
    path from Google's Routes API, the engine behind the Google Maps app.

    waypoints: ordered points with a stop at each, each [lat, lng],
    [lat, lng, "label"] or {lat, lng, label}. Returns {source: 'google',
    traffic, requests, tier, meters, seconds, warnings, legs: [{meters,
    seconds, path: [[lat, lng], ...], from_label?, to_label?, roads?}]}, one
    leg per pair of neighbours. A label is your name for a stop: it comes back on the
    legs that start or end there and is never sent to Google. Use it to check
    that a route follows a chosen road (compare each path with the road's
    line), or for Google's own drive times.

    warnings is the list of alerts Google attaches to the route, in its own
    words and each given once (tolls, private or restricted roads). Google
    does not say which leg a warning is about: to find it, ask again for part
    of the route. An empty list means Google attached none.

    roads=True adds roads to each leg: [{road, meters}], the roads the leg
    drives on in order, with the metres on each, e.g. [{road: 'I-40 W',
    meters: 81200}, {road: null, meters: 400}, {road: 'Historic Rte 66', ...}].
    The names are Google's own, read from its English turn instructions;
    road null is a stretch whose instruction names no road (a ramp, an
    unnamed road, a turn 'toward' a road). Cost: Google does not count turn
    instructions as a Pro feature, so the tier and price per request stay the
    same; the answer grows by a few entries per leg. Off by default.

    traffic='none' gives Google's typical time with no live traffic, and is
    the mode to check roads with. traffic='live' is the app's own mode:
    today's traffic, or the forecast for depart_at (RFC 3339, in the future).
    path_tolerance_m thins each path (0 keeps every point; a long leg is
    thousands of points). Google bills per request: one request carries
    max_intermediates + 1 legs, and more than 10, or traffic='live', is billed
    at the Pro rate. Read `requests` and `tier` in the answer.

    There is no other engine behind this tool. Without GOOGLE_ROUTES_API_KEY
    on the server, or when Google refuses, it returns {source: 'error',
    reason}: use `route` for a drive time, and say the road was not checked.
    Like `route`, it does not know a road closed for the season.
    """
    pts, error = _points(waypoints, "waypoints")
    if error:
        return error
    return google_routes.route_legs(
        pts, traffic=traffic, depart_at=depart_at or None,
        path_tolerance_m=path_tolerance_m, max_intermediates=max_intermediates,
        roads=roads)


@mcp.tool()
def route_matrix(places: list = [], origins: list = [], destinations: list = [],
                 traffic: Literal["none", "live"] = "none",
                 depart_at: str = "") -> dict:
    """Google's drive seconds and metres between many places in one call:
    every ordered pair of `places`, or every origin to every destination.
    From Google's Route Matrix API, with the key route_legs uses.

    Give places (2 or more), or origins and destinations (1 or more each).
    Each point is [lat, lng], [lat, lng, "label"] or {lat, lng, label}.
    Returns {source: 'google', traffic, requests, elements, tier,
    origin_labels?, destination_labels?, seconds: [[...]], meters: [[...]],
    no_route: [[i, j], ...]}. seconds[i][j] and meters[i][j] are the drive
    from origin i to destination j (with places, from place i to place j);
    null, and listed in no_route, where Google found no road. Labels come
    back in order when any point has one, and are never sent to Google.

    Cost: Google bills per element, one per origin-destination pair, at the
    price of one route_legs request of the same tier. places gives n x n
    elements, a place to itself included: 20 places are 400. tier is
    'essentials' with traffic='none' and 'pro' with traffic='live'. For one
    chain of stops in order, route_legs is cheaper (up to 11 legs a request).
    Read requests, elements and tier in the answer.

    Limits: Google computes at most 3,000 elements a minute, so a call over
    3,000 is refused with an error that says so: split the origins and call
    a minute apart. The server sends at most 625 elements a request (100 with
    traffic='live'), Google's own limits. If Google fails part way, the
    answer is {source: 'error', reason, requests, elements, ...} with the
    seconds and meters already received (null where not yet asked).

    traffic and depart_at work as in route_legs. Without
    GOOGLE_ROUTES_API_KEY on the server, or when Google refuses at once, it
    returns {source: 'error', reason}: use `route` for single drive times.
    """
    if places and (origins or destinations):
        return {"source": "error",
                "reason": "give places, or origins and destinations, not both"}
    if places:
        if len(places) < 2:
            return {"source": "error", "reason": "places needs 2 or more points"}
        pts, error = _points(places, "places")
        if error:
            return error
        return google_routes.route_matrix(pts, pts, traffic=traffic,
                                          depart_at=depart_at or None)
    if not origins or not destinations:
        return {"source": "error", "reason": "give places (2 or more), or origins and "
                                              "destinations (1 or more each)"}
    from_pts, error = _points(origins, "origins")
    if error:
        return error
    to_pts, error = _points(destinations, "destinations")
    if error:
        return error
    return google_routes.route_matrix(from_pts, to_pts, traffic=traffic,
                                      depart_at=depart_at or None)


# --------------------------------------------------------------------------- #
# Weather
# --------------------------------------------------------------------------- #
@mcp.tool()
def weather_forecast(lat: float, lng: float) -> dict:
    """Real per-day weather forecast for a point: NWS (US, ~7 days) first,
    Open-Meteo (global, ~16 days — covers Canada/Mexico legs) second.

    Returns {source, units:'F', days:[{date, high, low, icon, summary,
    precipProb?, windMph?}]}. Use for trips departing within the forecast
    window; for far-future dates use weather_climatology instead.
    """
    return weather_client.forecast(lat, lng)


@mcp.tool()
def weather_climatology(lat: float, lng: float, month: int, day: int,
                        span_days: int = 7) -> dict:
    """'Typical for the season' weather for a calendar date beyond any forecast
    window (Open-Meteo archive, same week last year). NOT a forecast — a
    climatological hint for seasonal risk (snow closures, monsoon, heat).

    Returns {high, low, icon, summary, wetShare (fraction of sampled days with
    precip), year} or {source:'unavailable'} when the archive can't be reached.
    """
    res = weather_client.climatology(lat, lng, month, day, span_days=span_days)
    if res is None:
        return web_search.fallback(
            "climatology archive unreachable or returned no data",
            ["typical weather %02d-%02d near %.3f,%.3f" % (int(month), int(day), lat, lng)],
            ["https://open-meteo.com", "https://www.usclimatedata.com"])
    return res


# --------------------------------------------------------------------------- #
# Parks & reservations
# --------------------------------------------------------------------------- #
@mcp.tool()
def park_info(query: str) -> dict:
    """Official national-park info via the NPS API: name, states, entrance fee
    (entranceFeeTitle says whether it is per vehicle or per person),
    coordinates, description, nps.gov URL. Up to 3 parks, best name match first.

    Needs the free NPS_API_KEY env var on the server; without it (or on API
    failure) returns the web-search fallback shape pointing at nps.gov.
    """
    return parks_client.park_info(query)


@mcp.tool()
def reservation_countdown(arrival_date: str,
                          items: list[dict] = []) -> dict:
    """Work BACKWARDS from an arrival date (YYYY-MM-DD) to 'book by' deadlines —
    the reservation-countdown discipline that separates an executable trip from
    a wish list.

    items: [{item, rule, where}] where rule is one of: campground
    (Recreation.gov ~T-180d), timed-entry (~T-7d), wilderness-permit (~T-90d),
    in-park-lodge (~T-395d), one-way-rental (~T-60d). An empty list (the
    default) uses a generic park set. Deadlines already past clamp to today
    ('book ASAP'). Windows are starting points — confirm the exact rule per
    park/system.
    """
    try:
        datetime.date.fromisoformat(arrival_date)
    except (TypeError, ValueError):
        return {"source": "error",
                "reason": "arrival_date must be YYYY-MM-DD, got %r" % (arrival_date,)}
    valid = sorted(parks_client.RELEASE_RULES)
    tuples = None
    if items:
        tuples = []
        for it in items:
            rule = (it or {}).get("rule")
            if rule not in parks_client.RELEASE_RULES:
                return {"source": "error",
                        "reason": "unknown rule %r — valid rules: %s"
                                  % (rule, ", ".join(valid))}
            tuples.append((it.get("item") or it.get("label") or rule,
                           rule, it.get("where") or ""))
    return parks_client.countdown(arrival_date, tuples)


# --------------------------------------------------------------------------- #
# EV charging
# --------------------------------------------------------------------------- #
@mcp.tool()
def chargers_near(lat: float, lng: float, distance_mi: float = 25,
                  min_kw: int = 50, limit: int = 8) -> dict:
    """DC fast chargers near a point via Open Charge Map (free; OCM_API_KEY env
    var recommended). Returns {chargers:[{name, town, lat, lng, powerKW}]}
    filtered to >= min_kw. Falls back to PlugShare/ABRP search queries.
    """
    return charging_client.chargers_near(lat, lng, distance_mi=distance_mi,
                                         min_kw=min_kw, limit=limit)


@mcp.tool()
def ev_corridor(legs: list[dict], usable_range_miles: float,
                start_soc: float = 90, min_soc: float = 10,
                buffer_soc: float = 10, max_charge_soc: float = 90,
                winter_derate: float = 0.0) -> dict:
    """Simulate EV state-of-charge along an ordered route and flag legs that
    won't make it on the planned charge (linear model — planning aid, not a
    substitute for ABRP/the car).

    legs: [{to, miles, charger (bool: charger at that stop), chargerKW}].
    winter_derate: fraction of range lost to cold (e.g. 0.25). Returns per-leg
    depart/arrive SoC, charge-to targets at stops, and warnings for gaps —
    run it whenever the vehicle is an EV.
    """
    return charging_client.corridor(legs, usable_range_miles,
                                    start_soc=start_soc, min_soc=min_soc,
                                    buffer_soc=buffer_soc,
                                    max_charge_soc=max_charge_soc,
                                    winter_derate=winter_derate)


# --------------------------------------------------------------------------- #
# Cross-border
# --------------------------------------------------------------------------- #
@mcp.tool()
def border_crossing(crossings: list[dict]) -> dict:
    """Checklist for US/Canada/Mexico land crossings: documents, vehicle papers,
    insurance validity (Mexican liability insurance is mandatory in MX), customs
    notes, unit/currency switches, and live wait-time sources.

    crossings: ordered [{from, to, rental}] with ISO country codes US|CA|MX and
    rental=True when driving a rental across (rental contracts often forbid or
    restrict it). Rules-based, not live data — confirm with CBP/CBSA/Banjercito.
    """
    tuples = []
    for c in crossings:
        c = c or {}
        tuples.append((str(c.get("from", "")), str(c.get("to", "")),
                       bool(c.get("rental", False))))
    return border_client.trip_section(tuples)


@mcp.tool()
def customs_exemption(residence: str, hours_abroad: float,
                      used_within_30_days: bool = False) -> dict:
    """Duty-free personal exemption for a US/CA/MX resident RE-ENTERING their
    home country, keyed by the 24h/48h thresholds a model should never recall
    from memory (US: $800 at 48h+; CA: none <24h / CAD 200 / CAD 800; MX: $300
    by land).

    hours_abroad ~= (return-crossing day - outbound day) x 24.
    used_within_30_days (US only): True drops the exemption to USD 200.
    English + Chinese strings; rules change — verify against CBP/CBSA/SAT.
    """
    return customs_client.personal_exemption(residence, hours_abroad,
                                             used_within_30_days)


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #
@mcp.tool()
def fuel_cost(miles: float, vehicle: Literal["gas", "ev"] = "gas",
              mpg: float = 26.0, region: str = "us",
              price_per_gal: float = -1, mi_per_kwh: float = -1,
              price_per_kwh: float = -1, place: str = "") -> dict:
    """Trip fuel or charging cost estimate for the budget (graded 'estimate' —
    no free live price API exists; override the price when you have a fresher
    figure).

    vehicle='gas': uses mpg + price_per_gal (or a regional prior: west,
    california, southwest, mountain, midwest, south, northeast, pacificnw, us).
    vehicle='ev': uses mi_per_kwh (default 3.3) + price_per_kwh (default $0.40
    DC fast-charge). Leave a price/efficiency at its -1 default to use the
    prior; any value <= 0 means "auto". place (non-empty) adds a GasBuddy
    live-price link for that town.
    """
    if vehicle == "ev":
        out = fuel_client.ev_cost(
            miles,
            mi_per_kwh if mi_per_kwh > 0 else fuel_client.EV_MI_PER_KWH,
            price_per_kwh if price_per_kwh > 0 else fuel_client.EV_PRICE_PER_KWH)
    else:
        out = fuel_client.gas_cost(
            miles, mpg, price_per_gal if price_per_gal > 0 else None, region)
    if place:
        out["gasbuddySearch"] = fuel_client.gasbuddy_link(place)
    return out


@mcp.tool()
def lodging_quote(place: str, checkin: str = "", checkout: str = "",
                  tier: Literal["budget", "midrange", "upscale", "campground",
                                "rv-site", "in-park-lodge"] = "midrange") -> dict:
    """Nightly reference price by lodging tier plus deep links to quote live
    (Booking, Airbnb, Google Hotels, KOA, Hipcamp, Recreation.gov; a
    China-domestic place also gets a Ctrip 携程 city-page deep link).

    checkin/checkout (YYYY-MM-DD, both or neither) pre-fill the Booking link.
    The price is graded 'reference' — replace with a live quote when accuracy
    matters.
    """
    return lodging_client.quote(place, checkin, checkout, tier)


# --------------------------------------------------------------------------- #
# Planning guidance
# --------------------------------------------------------------------------- #
@mcp.resource("roadtrip://skill.md")
def skill_doc() -> str:
    """Planning workflow for a North American road trip."""
    return (_HERE / "workflow.md").read_text(encoding="utf-8")


@mcp.resource("roadtrip://reference.md")
def reference_doc() -> str:
    """Tool call order, search sources and fallback handling."""
    return (_HERE / "tool-guide.md").read_text(encoding="utf-8")


@mcp.tool()
def get_planning_guide(topic: Literal["workflow", "tools"] = "workflow") -> str:
    """Read the workflow before planning a multi-day drive. Use topic='tools'
    for the recommended data tools, search sources and fallback contract.
    """
    return skill_doc() if topic == "workflow" else reference_doc()


@mcp.prompt()
def plan_road_trip(request: str = "") -> str:
    """Plan a North American road trip with the RoadTrip Navigator method."""
    return (skill_doc() + "\n\nUse get_planning_guide(topic='tools') for data sources."
            + "\n\nTrip request: " + (request or "Ask for the missing trip requirements."))


# --------------------------------------------------------------------------- #
# Transports
# --------------------------------------------------------------------------- #
@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    """Liveness probe for an orchestrator. Answers whatever the Host header."""
    return JSONResponse({"status": "ok"})


def _http_security(allowed_hosts):
    """Host and Origin values the /mcp endpoint answers to: loopback, plus each
    name given. A name is accepted alone or with any port, which covers both
    `Host: name` (behind a proxy on 80/443) and `Host: name:8000`. A name given
    with a port matches that port only."""
    hosts, origins = [], []
    for name in ["127.0.0.1", "localhost", "[::1]"] + list(allowed_hosts):
        forms = [name, name + ":*"]
        hosts += forms
        origins += [scheme + f for scheme in ("http://", "https://") for f in forms]
    return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                     allowed_hosts=hosts, allowed_origins=origins)


def main(argv=None):
    """Console-script entry point: stdio by default, Streamable HTTP with --http."""
    ap = argparse.ArgumentParser(
        prog="roadtrip-mcp",
        description="RoadTrip Navigator MCP server. Serves stdio unless --http is given.")
    ap.add_argument("--http", action="store_true",
                    help="serve Streamable HTTP at /mcp (stateless, no authentication: "
                         "put it behind a gateway) with a liveness probe at GET /health")
    ap.add_argument("--host", help="with --http: address to bind (default 127.0.0.1)")
    ap.add_argument("--port", type=int, help="with --http: port to bind (default 8000)")
    ap.add_argument("--allowed-host", action="append", default=[], metavar="NAME",
                    help="with --http: a Host header value to answer besides loopback, "
                         "such as the name the gateway calls this server by. Repeatable. "
                         "Any other Host gets HTTP 421.")
    args = ap.parse_args(argv)
    if not args.http:
        if args.host or args.port or args.allowed_host:
            ap.error("--host, --port and --allowed-host need --http")
        mcp.run()
        return

    mcp.settings.host = args.host or "127.0.0.1"
    mcp.settings.port = args.port or 8000
    mcp.settings.stateless_http = True
    mcp.settings.transport_security = _http_security(args.allowed_host)
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
