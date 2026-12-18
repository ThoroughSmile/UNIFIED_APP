This fixture mirrors the production Workspace MCP source and tests for cross-platform app integration CI.

Upstream repository: https://github.com/ThoroughSmile/WorkspaceMCP
Upstream source checkpoint: da44710c4605db72701ee17c407d674faeaea10e

Source file revisions:
- server.mjs: 461e71e738435f5841b85faa6ad18774645e630b
- workspace.mjs: bcaaf67350434748a87c1ebd666a8a873e82f70d
- workspace-core.mjs: 093ffcfbcca184195f2ee0d3e56aaac0bcc88a9b

Test file revisions:
- tests/protocol.test.mjs: a0bee0ff924f0b9e80791cb46e3e9334800341e7
- tests/workspace.test.mjs: 21dc06f5a12b0298c45a543089ca1fbfda695fbd

When WorkspaceMCP implementation or tests change, refresh these files and this provenance note together. The fixture exists so app CI executes the actual MCP protocol, search, large-workspace and cancellation tests even when the standalone WorkspaceMCP Actions workflow cannot initialize its runners.
