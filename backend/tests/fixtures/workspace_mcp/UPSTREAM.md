This fixture mirrors the production Workspace MCP source and tests for cross-platform app integration CI.

Upstream repository: https://github.com/ThoroughSmile/WorkspaceMCP
Upstream source checkpoint: 37bc3f04d1e178106202a1a1f694bd8aa6abaaf5

Source file revisions:
- server.mjs: 461e71e738435f5841b85faa6ad18774645e630b
- workspace.mjs: 93ca1f01e55b63706b507fea95d9953d29e9788d
- workspace-core.mjs: 093ffcfbcca184195f2ee0d3e56aaac0bcc88a9b

Test file revisions:
- tests/protocol.test.mjs: a0bee0ff924f0b9e80791cb46e3e9334800341e7
- tests/workspace.test.mjs: c82cde7816ed8cd8e41df9a5204e49a472a3e0e3
- tests/web-search.test.mjs: 7d9cf3382b130a58cc713c70c2423e7d19637a5f

The fixture mirrors the unchanged Workspace search implementation plus its first-party web_search handler and protocol tests. The web_search handler converts timeouts and provider connectivity failures into structured MCP error results; it does not expose raw JavaScript object coercions. The app orchestrator interprets standard MCP isError results as failed tool calls and extracts their text content.
