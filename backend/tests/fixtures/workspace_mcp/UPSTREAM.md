This fixture mirrors the production Workspace MCP source and tests for cross-platform app integration CI.

Upstream repository: https://github.com/ThoroughSmile/WorkspaceMCP
Upstream source checkpoint: a48d624b56391edb8d189d2f469c682ffe51e8b0

File revisions:
- package.json: 1951afc0940b92e25e752ce39bcc5dde8628eed1
- server.mjs: ca28a1a23fe895b311a0a965445a831f94cefe4e
- workspace.mjs: e4ca5b4f7de0ff4232bed046a088d23d7f68f288
- workspace-core.mjs: c052b099dac08b550808333bff7ed95fdb56de05
- tests/protocol.test.mjs: 23e10ea0b4cffbe092a7e54cceeba6ca1587c2ce
- tests/web-search.test.mjs: 7d9cf3382b130a58cc713c70c2423e7d19637a5f
- tests/workspace.test.mjs: c15cc18c1fabdbe3ab6672b0264b9b1e28d30519

The fixture is synchronized from the upstream main branch at the checkpoint above. Keep these files in sync when WorkspaceMCP changes so application CI exercises the standalone implementation, not a stale copy.
