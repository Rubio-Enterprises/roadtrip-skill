# Develop and verify the server

Every command runs in the repository's dev image through `just`; the host needs Docker,
Compose, just and git. In a fresh checkout run `just build-dev`, then `just setup`. The
package needs Python 3.10+ and the MCP SDK; no credentials are needed for these checks.

    just check
    just test
    just exec uv run --frozen roadtrip-mcp --help
    just exec uv build

`just test` writes a JUnit report to `reports/test/`; `uv build` writes the wheel to `dist/`.

Data clients live in `tools/`; Hatch copies them into `mcp_server/_vendor/tools/`
in the wheel. The two guide documents live in the package itself. When changing
packaging, open `just shell` and run `uvx --from /absolute/path/to/candidate.whl roadtrip-mcp`
from a directory outside the checkout through a stdio MCP client. Initialize, list tools,
read each guide and call a keyless tool. Checkout-only tests cannot detect missing wheel
contents.

`tests/test_mcp_server.py` checks tool schemas and delegation. The transport tests
start real stdio and Streamable HTTP subprocesses and exercise both the legacy
`initialize` handshake and modern `server/discover`. They also verify the HTTP
Host and Origin allowlists, gateway-owned authentication boundary, and health endpoint. For networked client tests, use fixtures at the HTTP boundary
(see `tests/fakenet.py`).
