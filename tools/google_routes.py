#!/usr/bin/env python3
"""
google_routes.py — what Google routes between a list of stops, leg by leg.

Asks Google's Routes API (computeRoutes) for the driving route through the
waypoints as stops and returns each leg's metres, seconds and path. The path
is what `route` cannot give: it shows which road each leg takes, so a caller
can check that a route stays on a chosen road. The answer also carries the
warnings Google attaches to the route (tolls, private roads and the like).
On request, each leg also lists the roads it drives on, read from the road
names in Google's own turn instructions.

Needs GOOGLE_ROUTES_API_KEY in the environment. Without it, or when Google
refuses, the answer is {"source": "error", "reason": ...}: there is no other
engine to fall back to, because the point is Google's own choice of road.

Google bills per request, and a request with more than 10 stops between its
ends, or with live traffic, is billed at the Pro rate instead of Essentials.
The answer names the tier and the number of requests it took.

route_matrix asks Google's Route Matrix API (computeRouteMatrix) for the drive
from every origin to every destination. It is billed per element, one per
pair, at the price of one route request of the same tier.

CLI:
    GOOGLE_ROUTES_API_KEY=xxx python3 google_routes.py [--roads | --matrix] \
        35.1983,-111.6513 35.2495,-112.1910
"""

import contextlib
import itertools
import json
import math
import os
import re
from typing import Any
from urllib.request import Request, urlopen

URL = 'https://routes.googleapis.com/directions/v2:computeRoutes'
FIELDS = ','.join(
    ['routes.warnings']
    + [
        'routes.legs.' + f
        for f in ('distanceMeters', 'duration', 'staticDuration', 'polyline.encodedPolyline')
    ]
)
# Each turn's metres and instruction. Not a Pro or Enterprise feature in Google's
# SKU list, so asking for them keeps the request's tier.
STEP_FIELDS = 'routes.legs.steps.distanceMeters,routes.legs.steps.navigationInstruction'
ROADS_LANGUAGE = 'en-US'  # road_name reads English instructions
MAX_INTERMEDIATES = 25  # Google's limit per request
ESSENTIALS_INTERMEDIATES = 10
TRAFFIC = {'none': 'TRAFFIC_UNAWARE', 'live': 'TRAFFIC_AWARE_OPTIMAL'}

MATRIX_URL = 'https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix'
# Without status in the mask, every element would look OK.
MATRIX_FIELDS = 'originIndex,destinationIndex,status,condition,distanceMeters,duration'
MATRIX_PER_REQUEST = {'none': 625, 'live': 100}  # Google's element limits a request
MATRIX_PER_MINUTE = 3000  # and a minute
EARTH_M = 6371008.8


def decode_polyline(text):
    """Google's encoded polyline -> [[lat, lng], ...] at five decimal places."""
    points, index, lat, lng = [], 0, 0, 0
    while index < len(text):
        for axis in (0, 1):
            shift = result = 0
            while True:
                byte = ord(text[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if axis == 0:
                lat += delta
            else:
                lng += delta
        points.append([lat / 1e5, lng / 1e5])
    return points


def simplify(points, tolerance_m):
    """Drop path points that lie within tolerance_m of the line through their
    kept neighbours (Douglas-Peucker). Both ends are always kept."""
    if tolerance_m <= 0 or len(points) < 3:
        return points
    lat0 = math.radians(points[0][0])
    kx = EARTH_M * math.cos(lat0) * math.pi / 180.0
    ky = EARTH_M * math.pi / 180.0
    xy = [(lng * kx, lat * ky) for lat, lng in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last - first < 2:
            continue
        ax, ay = xy[first]
        bx, by = xy[last]
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        worst, worst_at = -1.0, None
        for i in range(first + 1, last):
            px, py = xy[i]
            if length_sq == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > worst:
                worst, worst_at = d, i
        if worst_at is not None and worst > tolerance_m:
            keep[worst_at] = True
            stack.append((first, worst_at))
            stack.append((worst_at, last))
    return list(itertools.compress(points, keep))


# Google's English instructions name the road a step drives on after "onto",
# "stay on", "continue on", "continue to follow" or "Head <way> on", and end
# the name before "toward", "via", a comma, "(" or "and".
_ROAD = re.compile(
    r'(?:\bonto|\b(?:stay|continue) on|\bcontinue to follow|^head [\w-]+ on)\s+'
    r'(.+?)(?=\s+toward\b|\s+via\b|\s*,|\s*\(|\s+and\b|$)',
    re.IGNORECASE,
)


def road_name(instructions):
    """The road a step drives on, from the first line of Google's English
    instruction: "Merge onto I-40 W via the ramp to ..." -> "I-40 W". None
    when the instruction names no road: a ramp ("Take exit 12", "onto the
    ramp to ..."), a turn "toward" a road, or an unnamed road."""
    first = (instructions or '').split('\n', 1)[0].strip()
    names = _ROAD.findall(first)
    name = names[-1].strip() if names else ''
    return name if name and not name.startswith('the ') else None


def roads_of(steps):
    """A leg's steps -> [{"road", "meters"}] in driving order, with neighbouring
    steps on the same road (or on no named road) joined."""
    stretches = []
    for step in steps:
        road = road_name((step.get('navigationInstruction') or {}).get('instructions'))
        meters = int(step.get('distanceMeters') or 0)
        if stretches and stretches[-1]['road'] == road:
            stretches[-1]['meters'] += meters
        else:
            stretches.append({'road': road, 'meters': meters})
    return stretches


def _waypoint(point):
    return {'location': {'latLng': {'latitude': point[0], 'longitude': point[1]}}}


def _seconds(text):
    return round(float(str(text or '0s').rstrip('s')))


def _ask(points, key, preference, depart_at, timeout, roads=False):
    body = {
        'origin': _waypoint(points[0]),
        'destination': _waypoint(points[-1]),
        'intermediates': [_waypoint(p) for p in points[1:-1]],
        'travelMode': 'DRIVE',
        'routingPreference': preference,
        'polylineQuality': 'HIGH_QUALITY',
    }
    if depart_at:
        body['departureTime'] = depart_at
    if roads:
        body['languageCode'] = ROADS_LANGUAGE
    request = Request(
        URL,
        data=json.dumps(body).encode(),
        headers={
            'Content-Type': 'application/json',
            'X-Goog-Api-Key': key,
            'X-Goog-FieldMask': FIELDS + (',' + STEP_FIELDS if roads else ''),
        },
    )
    with urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode())
    routes = data.get('routes') or []
    if not routes:
        raise ValueError('Google returned no route')
    legs = routes[0].get('legs') or []
    if len(legs) != len(points) - 1:
        raise ValueError(f'Google returned {len(legs)} legs for {len(points)} stops')
    return legs, routes[0].get('warnings') or []


def _failure(error, key):
    """What went wrong, with Google's own message when it sent one and never
    the key."""
    text = str(error)
    read = getattr(error, 'read', None)
    if read:
        with contextlib.suppress(Exception):  # not JSON, already read, or no body
            detail = json.loads(read().decode()).get('error', {})
            text = '{}: {}'.format(text, detail.get('message') or detail.get('status') or '')
    return text.replace(key, '***')


def _labels(points):
    return [point[2] if len(point) > 2 else None for point in points]


def route_legs(
    waypoints,
    traffic='none',
    depart_at=None,
    path_tolerance_m=10.0,
    max_intermediates=ESSENTIALS_INTERMEDIATES,
    roads=False,
    timeout=30,
) -> dict:
    """waypoints: list of (lat, lng) or (lat, lng, label), driven in order with
    a stop at each. A label is the caller's name for the stop: it is returned
    on the legs as from_label / to_label and never sent to Google.

    Returns {"source": "google", "traffic", "requests", "tier", "meters",
    "seconds", "warnings": [text, ...], "legs": [{"meters", "seconds",
    "path": [[lat, lng], ...], "from_label"?, "to_label"?, "roads"?}]}, one
    leg per pair of neighbouring waypoints. roads=True adds each leg's
    [{"road", "meters"}] (see roads_of) at the same billing tier.
    "warnings" is Google's own wording, each given once; Google does not say
    which leg a warning is about. "seconds" follows `traffic`:
    "none" is Google's typical time with no live traffic, "live" is the app's
    own mode (today's traffic, or the forecast for depart_at, an RFC 3339 time
    in the future). path_tolerance_m thins each path; 0 keeps every point.
    """
    if len(waypoints) < 2:
        return {'source': 'error', 'reason': 'need >= 2 waypoints'}
    if traffic not in TRAFFIC:
        return {'source': 'error', 'reason': "traffic must be 'none' or 'live'"}
    if depart_at and traffic != 'live':
        return {'source': 'error', 'reason': "depart_at needs traffic='live'"}
    key = os.environ.get('GOOGLE_ROUTES_API_KEY', '').strip()
    if not key:
        return {'source': 'error', 'reason': 'the server has no GOOGLE_ROUTES_API_KEY'}

    labels = _labels(waypoints)
    per_request = max(0, min(int(max_intermediates), MAX_INTERMEDIATES)) + 1
    legs, warnings, requests = [], [], 0
    for start in range(0, len(waypoints) - 1, per_request):
        points = waypoints[start : start + per_request + 1]
        try:
            answer, warned = _ask(points, key, TRAFFIC[traffic], depart_at, timeout, roads)
        except Exception as error:  # bad key / quota / network blocked / no route
            return {
                'source': 'error',
                'requests': requests,
                'reason': f'Google unavailable: {_failure(error, key)}',
            }
        requests += 1
        warnings += [text for text in warned if text not in warnings]
        for leg in answer:
            encoded = (leg.get('polyline') or {}).get('encodedPolyline') or ''
            out = {
                'meters': int(leg.get('distanceMeters') or 0),
                'seconds': _seconds(leg.get('duration')),
                'path': simplify(decode_polyline(encoded), path_tolerance_m),
            }
            for name, label in (
                ('from_label', labels[len(legs)]),
                ('to_label', labels[len(legs) + 1]),
            ):
                if label is not None:
                    out[name] = label
            if roads:
                out['roads'] = roads_of(leg.get('steps') or [])
            legs.append(out)
    pro = traffic == 'live' or per_request - 1 > ESSENTIALS_INTERMEDIATES
    return {
        'source': 'google',
        'traffic': traffic,
        'requests': requests,
        'tier': 'pro' if pro else 'essentials',
        'meters': sum(leg['meters'] for leg in legs),
        'seconds': sum(leg['seconds'] for leg in legs),
        'warnings': warnings,
        'legs': legs,
    }


def _ask_matrix(origins, destinations, key, preference, depart_at, timeout):
    body = {
        'origins': [{'waypoint': _waypoint(p)} for p in origins],
        'destinations': [{'waypoint': _waypoint(p)} for p in destinations],
        'travelMode': 'DRIVE',
        'routingPreference': preference,
    }
    if depart_at:
        body['departureTime'] = depart_at
    request = Request(
        MATRIX_URL,
        data=json.dumps(body).encode(),
        headers={
            'Content-Type': 'application/json',
            'X-Goog-Api-Key': key,
            'X-Goog-FieldMask': MATRIX_FIELDS,
        },
    )
    with urlopen(request, timeout=timeout) as response:
        elements = json.loads(response.read().decode())
    if not isinstance(elements, list):
        raise ValueError('Google returned no matrix')
    return elements


def _blocks(rows, columns, limit):
    """Cut a rows x columns matrix into blocks of at most `limit` elements:
    (first row, end row, first column, end column) for each."""
    width = min(columns, limit)
    height = max(1, limit // width)
    for top in range(0, rows, height):
        for left in range(0, columns, width):
            yield top, min(top + height, rows), left, min(left + width, columns)


def route_matrix(origins, destinations, traffic='none', depart_at=None, timeout=60) -> dict:
    """origins, destinations: lists of (lat, lng) or (lat, lng, label).

    Returns {"source": "google", "traffic", "requests", "elements", "tier",
    "origin_labels"?, "destination_labels"?, "seconds": [[...]], "meters":
    [[...]], "no_route": [[i, j], ...]}. seconds[i][j] and meters[i][j] are
    Google's drive from origins[i] to destinations[j], None where Google found
    no route. Labels are returned when any point has one, and never sent.

    Google bills per element (origin x destination) and answers at most 625
    elements a request (100 with live traffic) and 3,000 a minute. A larger
    call is split into requests; one over 3,000 elements is refused. When a
    request fails part way, the answer is an error that keeps the seconds and
    meters already received.
    """
    if not origins or not destinations:
        return {'source': 'error', 'reason': 'need >= 1 origin and >= 1 destination'}
    if traffic not in TRAFFIC:
        return {'source': 'error', 'reason': "traffic must be 'none' or 'live'"}
    if depart_at and traffic != 'live':
        return {'source': 'error', 'reason': "depart_at needs traffic='live'"}
    rows, columns = len(origins), len(destinations)
    if rows * columns > MATRIX_PER_MINUTE:
        return {
            'source': 'error',
            'reason': (
                f'{rows} origins x {columns} destinations is {rows * columns} elements; '
                f'Google computes at most {MATRIX_PER_MINUTE} a minute, so ask for fewer '
                'origins at a time, a minute apart'
            ),
        }
    key = os.environ.get('GOOGLE_ROUTES_API_KEY', '').strip()
    if not key:
        return {'source': 'error', 'reason': 'the server has no GOOGLE_ROUTES_API_KEY'}

    seconds: list[list[int | None]] = [[None] * columns for _ in range(rows)]
    meters: list[list[int | None]] = [[None] * columns for _ in range(rows)]
    requests = elements = 0
    failure = None
    for top, bottom, left, right in _blocks(rows, columns, MATRIX_PER_REQUEST[traffic]):
        try:
            answer = _ask_matrix(
                origins[top:bottom],
                destinations[left:right],
                key,
                TRAFFIC[traffic],
                depart_at,
                timeout,
            )
        except Exception as error:  # bad key / quota / network blocked
            failure = f'Google unavailable: {_failure(error, key)}'
            break
        requests += 1
        elements += (bottom - top) * (right - left)
        for element in answer:
            if (element.get('status') or {}).get('code') or element.get(
                'condition'
            ) != 'ROUTE_EXISTS':
                continue
            # Google leaves out a field whose value is 0, an index among them.
            i = top + int(element.get('originIndex') or 0)
            j = left + int(element.get('destinationIndex') or 0)
            seconds[i][j] = _seconds(element.get('duration'))
            meters[i][j] = int(element.get('distanceMeters') or 0)

    if failure is not None and not requests:
        return {'source': 'error', 'requests': 0, 'reason': failure}
    out: dict[str, Any] = (
        {'source': 'google'} if failure is None else {'source': 'error', 'reason': failure}
    )
    out.update(
        traffic=traffic,
        requests=requests,
        elements=elements,
        tier='pro' if traffic == 'live' else 'essentials',
    )
    for name, points in (('origin_labels', origins), ('destination_labels', destinations)):
        labels = _labels(points)
        if any(label is not None for label in labels):
            out[name] = labels
    out.update(seconds=seconds, meters=meters)
    if failure is None:
        out['no_route'] = [
            [i, j] for i in range(rows) for j in range(columns) if seconds[i][j] is None
        ]
    return out


def _parse(text):
    lat, lng = text.split(',')
    return (float(lat), float(lng))


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(
        description="Google's legs through lat,lng stops, or the drive between every pair."
    )
    parser.add_argument('stops', nargs='*', type=_parse, metavar='LAT,LNG')
    parser.add_argument('--roads', action='store_true', help='name the roads of each leg')
    parser.add_argument('--matrix', action='store_true', help='every pair of the stops')
    args = parser.parse_args()
    stops = args.stops
    if len(stops) < 2:
        stops = [(35.1983, -111.6513), (35.2495, -112.1910)]  # Flagstaff -> Williams
    out = route_matrix(stops, stops) if args.matrix else route_legs(stops, roads=args.roads)
    print(json.dumps(out, indent=2))
