"""Exercise MCP over real stdio pipes and a loopback Streamable HTTP socket."""

import asyncio
import json
import socket
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from mcp import Client, MCPDeprecationWarning, MCPError, StdioServerParameters
from mcp.types import TextContent, TextResourceContents

from mcp_server.server import mcp
from tests.test_mcp_server import EXPECTED_TOOLS
from tools import customs_client

ROOT = Path(__file__).resolve().parents[1]
SERVER = [sys.executable, '-m', 'mcp_server.server']
LEGACY = '2025-11-25'
MODERN = '2026-07-28'


def server_env(cwd):
    return {'HOME': str(cwd), 'PYTHONPATH': str(ROOT)}


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def http(url, body=None, **extra_headers):
    headers = {'Accept': 'application/json, text/event-stream', **extra_headers}
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
    try:
        with build_opener(ProxyHandler({})).open(
            Request(url, data=data, headers=headers), timeout=10
        ) as r:
            return r.status, r.headers, r.read().decode()
    except HTTPError as e:
        return e.code, e.headers, e.read().decode()


def rpc(method, params, id=1):
    return {'jsonrpc': '2.0', 'id': id, 'method': method, 'params': params}


def modern_request(method, params, name=None):
    headers = {'MCP-Protocol-Version': MODERN, 'Mcp-Method': method}
    if name is not None:
        headers['Mcp-Name'] = name
    meta = {
        'io.modelcontextprotocol/protocolVersion': MODERN,
        'io.modelcontextprotocol/clientCapabilities': {},
    }
    return rpc(method, {**params, '_meta': meta}), headers


INITIALIZE = rpc(
    'initialize',
    {
        'protocolVersion': '2025-06-18',
        'capabilities': {},
        'clientInfo': {'name': 'test', 'version': '0'},
    },
)


def rpc_result(text):
    for line in text.splitlines():
        if line.startswith('data:'):
            return json.loads(line[5:])
    return json.loads(text)


def tool_payload(result):
    [content] = result.content
    assert isinstance(content, TextContent)
    return json.loads(content.text)


@pytest.fixture(scope='module')
def base(tmp_path_factory):
    cwd = tmp_path_factory.mktemp('http-server-cwd')
    port = free_port()
    proc = subprocess.Popen(
        [
            *SERVER,
            '--http',
            '--port',
            str(port),
            '--allowed-host',
            'gateway.test',
            '--allowed-host',
            'ported.test:9443',
        ],
        cwd=cwd,
        env=server_env(cwd),
        stdout=subprocess.DEVNULL,
    )
    url = f'http://127.0.0.1:{port}'
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if http(url + '/health')[0] == 200:
                    break
            except URLError:
                pass
            assert proc.poll() is None, f'server exited with {proc.returncode}'
            assert time.monotonic() < deadline, 'server did not answer /health within 30s'
            time.sleep(0.1)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture
def endpoint(base):
    return base + '/mcp'


@pytest.fixture(params=['stdio', 'http'])
def target(request, tmp_path, monkeypatch):
    if request.param == 'http':
        monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
        return request.getfixturevalue('endpoint')
    return StdioServerParameters(
        command=SERVER[0], args=SERVER[1:], env=server_env(tmp_path), cwd=str(tmp_path)
    )


@pytest.mark.parametrize(('mode', 'version'), [('legacy', LEGACY), ('auto', MODERN)])
def test_protocol_session(target, mode, version):
    async def run():
        async with Client(target, mode=mode, read_timeout_seconds=10) as client:
            assert client.protocol_version == version
            assert (
                client.server_info is not None and client.server_info.name == 'roadtrip-navigator'
            )
            assert 'call get_planning_guide' in (client.instructions or '')
            caps = client.server_capabilities
            assert caps is not None and caps.tools and caps.resources and caps.prompts
            assert not caps.resources.subscribe and not caps.tools.list_changed
            if mode == 'legacy':
                with pytest.warns(MCPDeprecationWarning, match='ping is removed'):
                    await client.send_ping()

            tools = await client.list_tools()
            resources = await client.list_resources()
            templates = await client.list_resource_templates()
            prompts = await client.list_prompts()
            for listing in (tools, resources, templates, prompts):
                assert listing.next_cursor is None
            assert {t.name for t in tools.tools} == EXPECTED_TOOLS
            assert tools.tools == await mcp.list_tools()
            assert not templates.resource_templates
            assert [p.name for p in prompts.prompts] == ['plan_road_trip']

            guides = {
                'roadtrip://skill.md': 'workflow.md',
                'roadtrip://reference.md': 'tool-guide.md',
            }
            assert {r.uri for r in resources.resources} == set(guides)
            for uri, file in guides.items():
                expected = (ROOT / 'mcp_server' / file).read_text(encoding='utf-8')
                resource = await client.read_resource(uri)
                [content] = resource.contents
                assert isinstance(content, TextResourceContents)
                assert content.uri == uri and content.text == expected
            prompt = await client.get_prompt('plan_road_trip', {'request': 'A day trip'})
            assert isinstance(prompt.messages[0].content, TextContent)
            assert prompt.messages[0].content.text.endswith('Trip request: A day trip')

            fuel = await client.call_tool(
                'fuel_cost', {'miles': 100, 'mpg': 25, 'price_per_gal': 5}
            )
            assert not fuel.is_error and tool_payload(fuel)['cost'] == 20.0
            assert fuel.structured_content is None
            outside_bounds = await client.call_tool(
                'route_legs', {'waypoints': [[91, -106], [36, -107]]}
            )
            assert tool_payload(outside_bounds)['source'] == 'error'
            missing_key = await client.call_tool(
                'route_legs', {'waypoints': [[35, -106], [36, -107]]}
            )
            assert tool_payload(missing_key) == {
                'source': 'error',
                'reason': 'the server has no GOOGLE_ROUTES_API_KEY',
            }

            invalid = await client.call_tool(
                'weather_forecast', {'lat': '36.11111,-115.22222', 'lng': 0}
            )
            [message] = invalid.content
            assert isinstance(message, TextContent)
            assert invalid.is_error and 'invalid arguments: lat: ' in message.text
            assert not any(
                text in message.text for text in ('36.11', '115.22', 'input_value', 'Traceback')
            )
            assert (await client.call_tool('weather_forecast', {'lat': 0})).is_error
            assert (await client.call_tool('no_such_tool')).is_error
            with pytest.raises(MCPError):
                await client.read_resource('roadtrip://missing.md')
            with pytest.raises(MCPError):
                await client.get_prompt('no_such_prompt')

    asyncio.run(run())


class TestStreamableHttp:
    def test_serves_legacy_sse_at_slash_mcp(self, endpoint):
        status, headers, text = http(endpoint, body=INITIALIZE)
        assert status == 200
        assert headers.get_content_type() == 'text/event-stream'
        result = rpc_result(text)['result']
        assert result['serverInfo']['name'] == 'roadtrip-navigator'
        assert result['protocolVersion'] == '2025-06-18'
        assert headers.get('mcp-session-id') is None

    @pytest.mark.parametrize('version', [LEGACY, MODERN])
    @pytest.mark.parametrize('authorization', [None, 'Bearer invalid-test-token'])
    def test_stateless_calls_leave_authentication_to_the_gateway(
        self, endpoint, version, authorization
    ):
        params = {'name': 'customs_exemption', 'arguments': {'residence': 'CA', 'hours_abroad': 12}}
        if version == MODERN:
            body, headers = modern_request('tools/call', params, name=params['name'])
        else:
            body, headers = rpc('tools/call', params), {'MCP-Protocol-Version': version}
        if authorization:
            headers['Authorization'] = authorization
        status, response_headers, text = http(endpoint, body=body, **headers)
        assert status == 200, text
        assert response_headers.get('mcp-session-id') is None
        assert response_headers.get('WWW-Authenticate') is None
        payload = json.loads(rpc_result(text)['result']['content'][0]['text'])
        assert payload == json.loads(json.dumps(customs_client.personal_exemption('CA', 12, False)))

    @pytest.mark.parametrize(
        'host', ['gateway.test', 'gateway.test:8000', 'ported.test:9443', 'localhost:8000']
    )
    def test_answers_an_allowed_host(self, endpoint, host):
        assert http(endpoint, body=INITIALIZE, Host=host)[0] == 200

    @pytest.mark.parametrize('host', ['other.test', 'ported.test:1', 'gateway.test.evil.test'])
    def test_refuses_other_hosts(self, endpoint, host):
        assert http(endpoint, body=INITIALIZE, Host=host)[0] == 421

    @pytest.mark.parametrize('version', [LEGACY, MODERN])
    def test_origin_allowlist_applies_to_both_protocol_eras(self, endpoint, version):
        if version == MODERN:
            body, headers = modern_request('tools/list', {})
        else:
            body, headers = rpc('tools/list', {}), {'MCP-Protocol-Version': version}
        headers['Host'] = 'gateway.test'
        status, _, text = http(endpoint, body=body, Origin='https://gateway.test:9443', **headers)
        assert status == 200, text
        assert http(endpoint, body=body, Origin='https://other.test', **headers)[0] == 403
        assert http(endpoint, body=body, Origin='https://ported.test:1', **headers)[0] == 403
        assert http(endpoint, body=body, Origin='https://ported.test:9443', **headers)[0] == 200
        assert http(endpoint, body=body, **(headers | {'Host': 'other.test'}))[0] == 421

    def test_rejects_malformed_json_and_unknown_method(self, endpoint):
        status, _, text = http(endpoint, body=b'{')
        assert status == 400
        assert rpc_result(text)['error']['code'] == -32700
        status, _, text = http(endpoint, body=rpc('test/unknown', {}, id=42))
        assert status == 200
        message = rpc_result(text)
        assert message['id'] == 42 and message['error']['code'] == -32601

    def test_http_body_limit(self, endpoint):
        payload = json.dumps(rpc('ping', {})).encode().ljust(4 * 1024 * 1024)
        assert http(endpoint, body=payload)[0] == 200
        address = urlsplit(endpoint)
        conn = HTTPConnection(address.netloc, timeout=10)
        try:
            # The server rejects the size before reading any body bytes.
            conn.request(
                'POST',
                address.path,
                headers={
                    'Expect': '100-continue',
                    'Content-Length': str(len(payload) + 1),
                    'Content-Type': 'application/json',
                    'Accept': 'application/json, text/event-stream',
                },
            )
            with conn.getresponse() as response:
                assert response.status == 413
        finally:
            conn.close()


class TestHealth:
    def test_answers_ok(self, base):
        status, _, text = http(base + '/health')
        assert (status, json.loads(text)) == (200, {'status': 'ok'})

    def test_answers_whatever_the_host_header(self, base):
        assert http(base + '/health', Host='10.42.0.17:8000')[0] == 200


@pytest.mark.parametrize(
    'flags', [['--port', '9000'], ['--host', '0.0.0.0'], ['--allowed-host', 'gateway.test']]
)
def test_http_flags_without_http_are_refused(flags, tmp_path):
    proc = subprocess.run(
        SERVER + flags,
        cwd=tmp_path,
        env=server_env(tmp_path),
        capture_output=True,
        encoding='utf-8',
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 2
    assert 'need --http' in proc.stderr
