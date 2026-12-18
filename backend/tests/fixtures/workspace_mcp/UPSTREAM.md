This fixture mirrors the production Workspace MCP source for cross-platform app integration tests.

Upstream repository: https://github.com/ThoroughSmile/WorkspaceMCP
Upstream main checkpoint: da44710c4605db72701ee17c407d674faeaea10e

Source file revisions:
- server.mjs: 461e71e738435f5841b85faa6ad18774645e630b
- workspace.mjs: bcaaf67350434748a87c1ebd666a8a873e82f70d
- workspace-core.mjs: 093ffcfbcca184195f2ee0d3e56aaac0bcc88a9b

When WorkspaceMCP implementation changes, refresh these three files and this provenance note together. The fixture exists so app CI can execute the real MCP process/protocol/search path even when the standalone WorkspaceMCP Actions workflow fails before its runners initialize.