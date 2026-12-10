# Agent context

## Commands

Run every project command through `just`, which runs it in this repository's dev image; the host carries no project toolchain.

In a fresh checkout: `just build-dev`, then `just setup`. `just --list` shows the recipes.

Single test: `just exec uv run --frozen pytest tests/test_mcp_server.py::TestRegistry`.
Tests need no API keys or network. Wheel and packaging checks are in
[DEVELOPMENT.md](DEVELOPMENT.md).

## Working on RoadTrip Navigator MCP

The project is an MCP server of road-trip data tools; [CONTEXT.md](CONTEXT.md) says what the
fork is for.

- Keep `mcp_server/server.py` a thin adapter: convert inputs and delegate; put data
  access and calculations in `tools/`. Clients use the Python 3.8+ standard library,
  not the MCP SDK, and remain importable and runnable as standalone scripts.
- Tool names, schemas, units, source markers, fallback payloads and error responses are
  public contracts. Never substitute an engine for Google in `route_legs`. Read keys
  only from the environment; offline tests must not require them.
- For a client change, test success and degradation at the network boundary. For a
  registration change, check the registry and both transports. Include new client files
  in the wheel's force-include table.
- Keep the packaged [workflow](mcp_server/workflow.md), [tool guide](mcp_server/tool-guide.md)
  and [tool list](mcp_server/README.md) in sync with runtime behavior. The caller owns the trip.
- Create task branches from the fork's main unless another base is specified. Target the
  same base in pull requests and use Conventional Commits.
- **Architecture decisions**: an ADR records why a rule exists. Before changing a decision, check
  `docs/adr/` for an accepted ADR; reversing one needs a superseding ADR. Write one only if a
  person approved it: in the session, or in an approved plan or `spec:agent` issue that
  names the ADR. Otherwise the PR description is the record. Follow
  [the format](docs/adr/0001-record-architecture-decisions.md), which states the ADR test.
