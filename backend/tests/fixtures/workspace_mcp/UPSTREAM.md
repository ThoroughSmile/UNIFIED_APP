This fixture mirrors the production Workspace MCP source and tests for cross-platform app integration CI.

Upstream repository: https://github.com/ThoroughSmile/WorkspaceMCP
Upstream source checkpoint: a47f4ff37e0028fd4d23fd13371cec9e1bcff08f

Source file revisions:
- server.mjs: 461e71e738435f5841b85faa6ad18774645e630b
- workspace.mjs: ba7dd899e006f4ab9d8cc38220bbd1f4e7ea37ec
- workspace-core.mjs: 093ffcfbcca184195f2ee0d3e56aaac0bcc88a9b

Test file revisions:
- tests/protocol.test.mjs: a0bee0ff924f0b9e80791cb46e3e9334800341e7
- tests/workspace.test.mjs: c82cde7816ed8cd8e41df9a5204e49a472a3e0e3

The mirrored search implementation preserves the pre-diagnosis Workspace behavior. Search-level timeouts, parallel scanning, and search-level cancellation are not part of this fixture. The server still handles protocol cancellation notifications; the search implementation itself is unchanged. The app end-to-end test separately exercises search through the real MCP child process and the real HTTP chat stream.
