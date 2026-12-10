"""Tests for mcp_server/server.py — the MCP adapter layer.

The client functions themselves are covered by their own test files; here we
test what the adapter adds: tool registration/schemas, input conversion,
delegation, and the planning guides.
Every network-touching client function is monkeypatched — no test hits the
network.
"""

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip(
    'mcp', reason='mcp SDK not installed; run the dev suite described in DEVELOPMENT.md'
)

from mcp.server.fastmcp.exceptions import ToolError

from mcp_server import server as srv
from tests.fakenet import FakeNetwork

EXPECTED_TOOLS = {
    'validate_place',
    'route',
    'route_legs',
    'route_matrix',
    'weather_forecast',
    'weather_climatology',
    'park_info',
    'reservation_countdown',
    'chargers_near',
    'ev_corridor',
    'border_crossing',
    'customs_exemption',
    'fuel_cost',
    'lodging_quote',
    'get_planning_guide',
}


def call(name, args) -> Any:
    """Invoke a tool through the MCP layer and decode the result payload."""
    res: Any = asyncio.run(srv.mcp.call_tool(name, args))
    content = res[0] if isinstance(res, tuple) else res  # (content, structured) on newer SDKs
    text = content[0].text
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


def list_tools():
    return asyncio.run(srv.mcp.list_tools())


class TestRegistry:
    def test_exactly_the_expected_tools(self):
        assert {t.name for t in list_tools()} == EXPECTED_TOOLS

    def test_every_tool_has_a_description(self):
        for t in list_tools():
            assert t.description and len(t.description) > 40, t.name

    @pytest.mark.parametrize(
        'tool,required',
        [
            ('route', 'waypoints'),
            ('route_legs', 'waypoints'),
            ('ev_corridor', 'legs'),
            ('ev_corridor', 'usable_range_miles'),
            ('border_crossing', 'crossings'),
            ('reservation_countdown', 'arrival_date'),
        ],
    )
    def test_required_params_in_schema(self, tool, required):
        t = next(t for t in list_tools() if t.name == tool)
        assert required in t.inputSchema.get('properties', {})
        assert required in t.inputSchema.get('required', [])

    def test_no_nullable_or_union_schemas(self):
        """Cross-host hardening: some MCP hosts mishandle anyOf/null schemas
        (Optional[...] params), so every input schema must stay plain-typed."""
        for t in list_tools():
            s = json.dumps(t.inputSchema)
            assert '"anyOf"' not in s, t.name
            assert '"null"' not in s, t.name

    def test_lodging_tier_is_schema_enforced(self):
        t = next(t for t in list_tools() if t.name == 'lodging_quote')
        tier = t.inputSchema['properties']['tier']
        assert set(tier.get('enum', [])) == {
            'budget',
            'midrange',
            'upscale',
            'campground',
            'rv-site',
            'in-park-lodge',
        }

    def test_prompt_and_resources_registered(self):
        assert {str(r.uri) for r in asyncio.run(srv.mcp.list_resources())} == {
            'roadtrip://skill.md',
            'roadtrip://reference.md',
        }
        assert [p.name for p in asyncio.run(srv.mcp.list_prompts())] == ['plan_road_trip']


class TestDelegation:
    """Wrappers convert JSON-shaped input to what the clients expect."""

    def test_route_converts_pairs_to_tuples(self, monkeypatch):
        seen = {}

        def fake_route(pts, timeout=8):
            seen['pts'] = pts
            return {'source': 'osrm', 'miles': 158.7, 'driveTime': '2h39m', 'hours': 2.65}

        monkeypatch.setattr(srv.routing_client, 'route', fake_route)
        out = call('route', {'waypoints': [[36.1699, -115.1398], [37.2982, -113.0263]]})
        assert out['miles'] == 158.7
        assert seen['pts'] == [(36.1699, -115.1398), (37.2982, -113.0263)]

    def test_route_reports_tomtom_and_never_the_key(self, monkeypatch):
        from tests.fakenet import FakeNetwork

        net = FakeNetwork(
            {
                'api.tomtom.com': {
                    'routes': [
                        {'summary': {'lengthInMeters': 929314, 'travelTimeInSeconds': 29046}}
                    ]
                }
            }
        )
        monkeypatch.setattr(srv.routing_client, 'urlopen', net)
        monkeypatch.setenv('TOMTOM_API_KEY', 'test-key-0123456789')
        out = call('route', {'waypoints': [[35.0841, -106.65099], [36.16743, -115.14841]]})
        assert out == {'source': 'tomtom', 'miles': 577.5, 'driveTime': '8h04m', 'hours': 8.07}
        assert net.hosts() == ['api.tomtom.com']

    def test_route_legs_passes_options_and_tuples_through(self, monkeypatch):
        seen = {}

        def fake_legs(pts, **options):
            seen.update(pts=pts, **options)
            return {'source': 'google', 'legs': []}

        monkeypatch.setattr(srv.google_routes, 'route_legs', fake_legs)
        out = call(
            'route_legs',
            {
                'waypoints': [[35.19, -111.65], [35.25, -112.19]],
                'traffic': 'live',
                'max_intermediates': 25,
                'roads': True,
            },
        )
        assert out['source'] == 'google'
        assert seen == {
            'pts': [(35.19, -111.65), (35.25, -112.19)],
            'traffic': 'live',
            'depart_at': None,
            'path_tolerance_m': 10.0,
            'max_intermediates': 25,
            'roads': True,
        }

    def test_route_legs_leaves_roads_off_by_default(self, google):
        out = call('route_legs', {'waypoints': [[35.19, -111.65], [35.25, -112.19]]})
        assert 'roads' not in out['legs'][0]
        assert 'steps' not in google.requests[0].get_header('X-goog-fieldmask')

    def test_route_legs_without_a_server_key_says_so(self, monkeypatch):
        monkeypatch.delenv('GOOGLE_ROUTES_API_KEY', raising=False)
        out = call('route_legs', {'waypoints': [[35.19, -111.65], [35.25, -112.19]]})
        assert out == {'source': 'error', 'reason': 'the server has no GOOGLE_ROUTES_API_KEY'}

    def test_route_legs_rejects_malformed_waypoint(self):
        assert call('route_legs', {'waypoints': [[35.19]]})['source'] == 'error'

    def test_route_rejects_malformed_waypoint(self):
        out = call('route', {'waypoints': [[36.17]]})
        assert out['source'] == 'error'

    def test_validate_place_passes_options_through(self, monkeypatch):
        seen = {}

        def fake_validate(name, na_bias=True, limit=8):
            seen.update(name=name, na_bias=na_bias, limit=limit)
            return {'source': 'photon', 'verdict': 'match', 'query': name}

        monkeypatch.setattr(srv.places_client, 'validate_place', fake_validate)
        out = call('validate_place', {'name': 'Zzyzx, CA', 'na_bias': False, 'limit': 3})
        assert out['verdict'] == 'match'
        assert seen == {'name': 'Zzyzx, CA', 'na_bias': False, 'limit': 3}

    def test_weather_forecast_delegates(self, monkeypatch):
        monkeypatch.setattr(
            srv.weather_client,
            'forecast',
            lambda lat, lng: {'source': 'nws', 'units': 'F', 'days': []},
        )
        assert call('weather_forecast', {'lat': 37.3, 'lng': -113.0})['source'] == 'nws'

    def test_climatology_none_becomes_standard_fallback(self, monkeypatch):
        monkeypatch.setattr(srv.weather_client, 'climatology', lambda *a, **k: None)
        out = call('weather_climatology', {'lat': 37.3, 'lng': -113.0, 'month': 9, 'day': 15})
        assert out['source'] == 'fallback'
        assert out['searchQueries'] and out['suggestedSources']

    def test_chargers_near_passes_filters(self, monkeypatch):
        seen = {}

        def fake_chargers(lat, lng, distance_mi=25, min_kw=50, limit=8):
            seen.update(distance_mi=distance_mi, min_kw=min_kw, limit=limit)
            return {'source': 'openchargemap', 'chargers': []}

        monkeypatch.setattr(srv.charging_client, 'chargers_near', fake_chargers)
        call(
            'chargers_near',
            {'lat': 37.1, 'lng': -113.6, 'distance_mi': 10, 'min_kw': 150, 'limit': 2},
        )
        assert seen == {'distance_mi': 10, 'min_kw': 150, 'limit': 2}


# A made-up point standing in for a private one, such as a family home.
PRIVATE = (36.11111, -115.22222)
PRIVATE_TEXT = ('36.11', '115.22')
GOOGLE_LEG = {
    'distanceMeters': 260,
    'duration': '79s',
    'polyline': {'encodedPolyline': 'u}xxEtcreS@CTw@zBf@`@Hv@PARKtBG`B'},
}


@pytest.fixture
def google(monkeypatch):
    """Google's HTTP API, answering one leg per leg asked for, and a matrix
    whose every drive takes 60 s and 1 km. The client and the server run for
    real."""
    net = FakeNetwork({})

    def matrix(url):
        body = json.loads(net.requests[-1].data.decode())
        return [
            {
                'originIndex': i,
                'destinationIndex': j,
                'status': {},
                'condition': 'ROUTE_EXISTS',
                'duration': '60s',
                'distanceMeters': 1000,
            }
            for i in range(len(body['origins']))
            for j in range(len(body['destinations']))
        ]

    def legs(url):
        body = json.loads(net.requests[-1].data.decode())
        return {'routes': [{'legs': [GOOGLE_LEG] * (len(body['intermediates']) + 1)}]}

    net.answers['computeRouteMatrix'] = matrix
    net.answers['computeRoutes'] = legs
    monkeypatch.setattr(srv.google_routes, 'urlopen', net)
    monkeypatch.setenv('GOOGLE_ROUTES_API_KEY', 'test-key-0123456789')
    return net


def reveals_private_point(answer):
    text = json.dumps(answer)
    return any(part in text for part in PRIVATE_TEXT)


class TestPoints:
    """A point is [lat, lng], [lat, lng, label] or {lat, lng, label}. A wrong one
    is named by its position; its value is never repeated."""

    def test_route_legs_takes_every_point_shape(self, google):
        out = call(
            'route_legs',
            {
                'waypoints': [
                    [35.10, -106.60],
                    [35.20, -106.70, 'Motel'],
                    {'lat': 35.30, 'lng': -106.80, 'label': 'Diner'},
                    {'lat': 35.40, 'lng': -106.90},
                    [35.50, -107.00, 'Gas', None],
                ]
            },
        )
        assert out['source'] == 'google' and len(out['legs']) == 4
        assert [(leg.get('from_label'), leg.get('to_label')) for leg in out['legs']] == [
            (None, 'Motel'),
            ('Motel', 'Diner'),
            ('Diner', None),
            (None, 'Gas'),
        ]
        body = google.requests[0].data.decode()
        assert not any(label in body for label in ('Motel', 'Diner', 'Gas'))
        assert json.loads(body)['intermediates'][1]['location']['latLng'] == {
            'latitude': 35.30,
            'longitude': -106.80,
        }

    @pytest.mark.parametrize(
        'name,field',
        [
            ('route', 'waypoints'),
            ('route_legs', 'waypoints'),
            ('route_matrix', 'places'),
            ('route_matrix', 'origins'),
            ('route_matrix', 'destinations'),
        ],
    )
    def test_points_schema_lets_a_client_send_any_shape(self, name, field):
        tool = next(t for t in list_tools() if t.name == name)
        points = tool.inputSchema['properties'][field]
        assert points['type'] == 'array' and 'type' not in points['items']

    @pytest.mark.parametrize(
        'bad,problem',
        [
            ([PRIVATE[0]], 'is not a point'),
            ('{},{}'.format(*PRIVATE), 'is not a point'),
            ([PRIVATE[0], str(PRIVATE[1])], 'needs lat from -90 to 90'),
            ([PRIVATE[0] + 100, PRIVATE[1]], 'needs lat from -90 to 90'),
            ({'latitude': PRIVATE[0], 'longitude': PRIVATE[1]}, 'needs lat from -90 to 90'),
            ([PRIVATE[0], PRIVATE[1], {'name': "Grandma's"}], 'has a label that is not text'),
        ],
    )
    @pytest.mark.parametrize('tool', ['route_legs', 'route'])
    def test_a_bad_point_is_named_by_position_and_never_repeated(self, google, tool, bad, problem):
        out = call(tool, {'waypoints': [[35.0, -106.0], [35.1, -106.1], bad]})
        assert out['source'] == 'error'
        assert out['reason'].startswith('waypoints[2] ' + problem)
        assert '[lat, lng, "label"]' in out['reason']
        assert not reveals_private_point(out) and 'Grandma' not in out['reason']
        assert google.urls == []

    def test_route_takes_labelled_points_and_sends_only_coordinates(self, monkeypatch):
        seen = {}

        def fake_route(pts, timeout=8):
            seen['pts'] = pts
            return {'source': 'osrm', 'miles': 8.1, 'driveTime': '0h12m', 'hours': 0.2}

        monkeypatch.setattr(srv.routing_client, 'route', fake_route)
        call('route', {'waypoints': [[35.1, -106.6, 'Motel'], {'lat': 35.2, 'lng': -106.7}]})
        assert seen['pts'] == [(35.1, -106.6), (35.2, -106.7)]

    @pytest.mark.parametrize(
        'tool,args',
        [
            ('weather_forecast', {'lat': '{},{}'.format(*PRIVATE), 'lng': 0}),
            ('chargers_near', {'lat': PRIVATE[0], 'lng': f'{PRIVATE[1]}' + ' W'}),
            ('route_legs', {'waypoints': '{},{}'.format(*PRIVATE)}),
            ('route_legs', {'waypoints': [[35.0, -106.0]], 'traffic': f'{PRIVATE[0]}'}),
        ],
    )
    def test_an_argument_error_names_the_field_but_not_the_value(self, tool, args):
        with pytest.raises(ToolError) as raised:
            call(tool, args)
        message = str(raised.value)
        assert message.startswith(f'Error executing tool {tool}: invalid arguments: ')
        assert not any(part in message for part in PRIVATE_TEXT)
        assert 'input_value' not in message and 'errors.pydantic.dev' not in message

    def test_a_tool_failure_that_is_not_an_argument_error_is_unchanged(self, monkeypatch):
        def broken(lat, lng):
            raise RuntimeError('weather service broke')

        monkeypatch.setattr(srv.weather_client, 'forecast', broken)
        with pytest.raises(ToolError, match='weather service broke'):
            call('weather_forecast', {'lat': 35.0, 'lng': -106.0})


class TestRouteMatrix:
    def test_places_gives_every_pair_with_labels_in_order(self, google):
        out = call(
            'route_matrix',
            {
                'places': [
                    [35.10, -106.60, 'Motel'],
                    {'lat': 35.20, 'lng': -106.70},
                    [35.30, -106.80],
                ]
            },
        )
        assert out['source'] == 'google'
        assert (out['requests'], out['elements'], out['tier']) == (1, 9, 'essentials')
        assert out['seconds'] == [[60] * 3] * 3 and out['meters'] == [[1000] * 3] * 3
        assert out['origin_labels'] == out['destination_labels'] == ['Motel', None, None]
        body = json.loads(google.requests[0].data.decode())
        assert body['origins'] == body['destinations'] and len(body['origins']) == 3
        assert 'Motel' not in google.requests[0].data.decode()

    def test_origins_to_destinations_with_live_traffic(self, google):
        out = call(
            'route_matrix',
            {
                'origins': [[35.1, -106.6]],
                'destinations': [[35.2, -106.7], [35.3, -106.8]],
                'traffic': 'live',
                'depart_at': '2026-12-24T15:00:00Z',
            },
        )
        assert (out['source'], out['elements'], out['tier']) == ('google', 2, 'pro')
        assert out['seconds'] == [[60, 60]]
        body = json.loads(google.requests[0].data.decode())
        assert body['routingPreference'] == 'TRAFFIC_AWARE_OPTIMAL'
        assert body['departureTime'] == '2026-12-24T15:00:00Z'

    @pytest.mark.parametrize(
        'args,reason',
        [
            ({}, 'give places (2 or more), or origins and destinations (1 or more each)'),
            (
                {'origins': [[35.1, -106.6]]},
                'give places (2 or more), or origins and destinations (1 or more each)',
            ),
            ({'places': [[35.1, -106.6]]}, 'places needs 2 or more points'),
            (
                {'places': [[35.1, -106.6], [35.2, -106.7]], 'origins': [[35.1, -106.6]]},
                'give places, or origins and destinations, not both',
            ),
        ],
    )
    def test_needs_places_or_origins_and_destinations(self, google, args, reason):
        assert call('route_matrix', args) == {'source': 'error', 'reason': reason}
        assert google.urls == []

    @pytest.mark.parametrize('field', ['places', 'origins', 'destinations'])
    def test_a_bad_point_is_named_by_list_and_position(self, google, field):
        good = [[35.1, -106.6], [35.2, -106.7]]
        args = {'places': []} if field == 'places' else {'origins': good, 'destinations': good}
        args[field] = [*good, [PRIVATE[0], f'{PRIVATE[1]}']]
        out = call('route_matrix', args)
        assert out['source'] == 'error' and out['reason'].startswith(field + '[2] needs lat')
        assert not reveals_private_point(out) and google.urls == []

    def test_without_a_server_key_says_so(self, google, monkeypatch):
        monkeypatch.delenv('GOOGLE_ROUTES_API_KEY')
        out = call('route_matrix', {'places': [[35.1, -106.6], [35.2, -106.7]]})
        assert out == {'source': 'error', 'reason': 'the server has no GOOGLE_ROUTES_API_KEY'}


class TestRulesTools:
    """Deterministic clients run for real — no network involved."""

    def test_customs_us_standard_tier(self):
        out = call('customs_exemption', {'residence': 'US', 'hours_abroad': 72})
        assert (out['amount'], out['currency'], out['tier']) == (800, 'USD', 'standard')

    def test_customs_us_reduced_when_used_recently(self):
        out = call(
            'customs_exemption',
            {'residence': 'US', 'hours_abroad': 72, 'used_within_30_days': True},
        )
        assert (out['amount'], out['tier']) == (200, 'reduced')

    def test_customs_ca_under_24h_has_no_exemption(self):
        out = call('customs_exemption', {'residence': 'CA', 'hours_abroad': 20})
        assert (out['amount'], out['tier']) == (0, 'none')

    def test_border_crossing_builds_trip_section(self):
        out = call('border_crossing', {'crossings': [{'from': 'US', 'to': 'CA', 'rental': True}]})
        c = out['crossings'][0]
        assert (c['from'], c['to']) == ('US', 'CA')
        assert any('rental' in d.lower() for d in c['vehicleDocs'])
        assert out['summary'] == 'US→CA'

    def test_ev_corridor_flags_impossible_leg(self):
        out = call(
            'ev_corridor',
            {
                'legs': [
                    {'to': 'Stop A', 'miles': 35, 'charger': True, 'chargerKW': 150},
                    {'to': 'Stop B', 'miles': 250, 'charger': False, 'chargerKW': None},
                ],
                'usable_range_miles': 280,
            },
        )
        assert out['legs'][1]['ok'] is False
        assert out['warnings']

    def test_reservation_countdown_default_items(self):
        out = call('reservation_countdown', {'arrival_date': '2030-09-12'})
        items = out['bookingCountdown']
        assert len(items) == 3
        assert all(it['bookBy'] and it['priority'] for it in items)

    def test_reservation_countdown_rejects_bad_date(self):
        out = call('reservation_countdown', {'arrival_date': '2030-9-1'})
        assert out['source'] == 'error'
        assert 'YYYY-MM-DD' in out['reason']

    def test_reservation_countdown_rejects_unknown_rule(self):
        out = call(
            'reservation_countdown',
            {
                'arrival_date': '2030-09-12',
                'items': [{'item': 'Ferry', 'rule': 'ferry', 'where': 'BC Ferries'}],
            },
        )
        assert out['source'] == 'error'
        assert 'campground' in out['reason']

    def test_fuel_cost_gas_and_ev_modes(self):
        gas = call('fuel_cost', {'miles': 1180, 'mpg': 26, 'region': 'southwest'})
        assert gas['type'] == 'gas' and gas['cost'] > 0
        assert gas['pricePerGal'] == 4.10  # -1 sentinel → regional prior
        ev = call('fuel_cost', {'miles': 500, 'vehicle': 'ev', 'place': 'Kanab, UT'})
        assert ev['type'] == 'charge' and 'gasbuddySearch' in ev

    def test_fuel_cost_explicit_price_wins_over_prior(self):
        out = call('fuel_cost', {'miles': 100, 'mpg': 25, 'price_per_gal': 5.0})
        assert out['pricePerGal'] == 5.0 and out['cost'] == 20.0

    def test_lodging_quote_tier_and_dated_link(self):
        out = call(
            'lodging_quote',
            {
                'place': 'Springdale, UT',
                'tier': 'campground',
                'checkin': '2030-09-12',
                'checkout': '2030-09-14',
            },
        )
        assert out['pricePerNight'] == 35
        assert 'checkin=2030-09-12' in out['links']['booking']

    def test_park_info_fallback_contract_without_key(self, monkeypatch):
        monkeypatch.delenv('NPS_API_KEY', raising=False)
        out = call('park_info', {'query': 'zion'})
        assert out['source'] == 'fallback'
        assert out['searchQueries'] and isinstance(out['suggestedSources'], list)


class TestPlanningGuide:
    def test_workflow_hands_the_plan_to_the_caller(self):
        workflow = call('get_planning_guide', {})
        assert workflow == call('get_planning_guide', {'topic': 'workflow'})
        assert 'Plan by daylight' in workflow
        assert workflow.rstrip().endswith('Hand the plan to the caller.')

    def test_tools_guide_names_every_data_tool(self):
        guide = call('get_planning_guide', {'topic': 'tools'})
        for name in EXPECTED_TOOLS - {'get_planning_guide'}:
            assert f'`{name}`' in guide
        assert 'searchQueries' in guide

    def test_guide_topics(self):
        tool = next(t for t in list_tools() if t.name == 'get_planning_guide')
        assert set(tool.inputSchema['properties']['topic']['enum']) == {'workflow', 'tools'}
