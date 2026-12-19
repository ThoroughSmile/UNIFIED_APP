# AI Workspace — Future Updates Roadmap

**Updated:** 18 December 2026  
**Purpose:** Plan and prioritize future improvements before implementation. This replaces the old troubleshooting handoff; its historical contents remain available in Git history.

## Current baseline

The app is now considered generally functional. The MCP approval path was corrected, an independent reference MCP successfully completed an echo call through the app, and WorkspaceMCP successfully read a real 2,007-line file while respecting its compact 100-line default. No app rebuild or broad refactor is currently planned.

This document is a planning log, not authorization to start implementation. Each item should be scoped and agreed upon before code changes begin.

## Planned updates

### 1. Automatic conversation summaries and context continuation

**Priority:** First planned update  
**Status:** Planned — design and requirements only

**Problem**

AI Workspace currently sends the active conversation's full message history with each request. Saved messages do not consume context while sitting in SQLite, but they do consume context when sent back to the model. Long conversations can eventually approach or exceed the loaded model's context limit. The app does not currently summarize or trim old messages automatically.

**Goal**

Allow a conversation to continue for a very long time without losing its history or running out of context. The user should be able to move into a fresh model context while retaining the useful information from earlier in the same conversation.

**Proposed behavior**

1. Monitor the prompt's estimated or measured context usage, including conversation messages, system instructions, available MCP tool definitions, and reserved response space.
2. Before the model reaches its context limit, automatically summarize the older portion of the conversation.
3. Keep the most recent exchanges intact and include them verbatim in the next model request.
4. Carry the summary forward as conversation context, then continue the conversation in a fresh context segment. This should feel like the same conversation to the user rather than forcing them to manually start over.
5. Preserve the complete original transcript in SQLite. Summarization must never delete or overwrite the user's messages or the model's visible replies.
6. Allow the user to manually request a fresh context at any time, with a summary of the prior segment carried forward.
7. Optionally create a final conversation summary when the user deliberately ends or archives a conversation, so it can be reviewed or used when continuing later.

**What a useful summary should preserve**

- The user's goal and relevant requirements.
- Important facts, decisions, preferences, and constraints established in the conversation.
- Work already completed and its verified results.
- Unresolved questions, pending tasks, and the next logical step.
- Important tool results or file references needed to continue the work.

Do not carry forward raw internal reasoning traces. Distinguish confirmed facts from assumptions, and do not turn uncertain model-generated claims into established facts.

**Important distinction between the two actions**

- **New Conversation:** starts with no previous conversation context.
- **Continue in Fresh Context:** keeps the same overall conversation, but carries a compact summary and recent messages into a new context segment.

These must remain separate actions. A rollover summary is conversation-specific context, not permanent personal memory and not a substitute for Memory MCP.

**Initial design proposal**

- Use the currently loaded model to produce the summary initially, avoiding hidden model swaps or requiring users to install another model. A small dedicated summarizer can be evaluated later.
- Base the rollover threshold on the active model's actual context capacity and available runtime information, not a hard-coded message count.
- Reserve room for the next response, reasoning, tool schemas, and a safety margin before triggering a rollover.
- Keep summaries associated with the conversation in the existing database, so they survive app restarts and model changes.
- Provide a way to inspect the saved summary and, ideally, correct or regenerate it.
- If summarization fails, do not silently discard history or send an oversized prompt. Preserve the transcript and explain the issue.

**Acceptance criteria**

- A conversation can continue through multiple context segments without requiring the user to manage token counts.
- The model retains the key requirements, prior decisions, and unfinished tasks after a rollover.
- Recent turns remain available verbatim.
- The original transcript remains complete and can still be reopened and exported.
- The feature works after closing and reopening the app.
- Switching models recalculates context usage against the newly loaded model's capacity.
- A completely new conversation contains no carry-over from an older conversation unless the user explicitly chooses to continue it.
- The user can tell when a summary is being used and can inspect what information was carried forward.

**Design questions to settle before implementation**

- What context-usage signal can be trusted across the supported runtimes: native token counts, tokenizer estimates, or a combination?
- How much recent conversation should remain verbatim after a summary checkpoint?
- Should automatic rollover happen silently with a visible notice, or pause for user approval?
- Should final end-of-conversation summaries be generated automatically for every conversation, or only when a conversation is long enough to justify one?

### 2. Verify fresh-conversation isolation and explain tool availability

**Priority:** High — investigate alongside planning  
**Status:** Unresolved observation; not a confirmed cross-chat memory issue

During a greeting test, the model's reasoning said that the greeting did not require tool usage, even though Memory MCP was disabled. That wording raised the concern that the model might have seen information from another conversation.

Current source inspection shows that the frontend sends the messages from the active conversation, not every saved conversation. The backend can also provide MCP tool definitions and tool-use guidance when other MCP tools are connected. Therefore, mentioning tool usage does not by itself demonstrate that the model saw another chat. A different connected MCP server—or the model's learned tool-use behavior—could explain the wording.

**Planned investigation**

- Trace exactly which messages and system instructions are sent when a new conversation starts.
- Record which MCP tools are offered to the model when Memory MCP is off, both with other MCP servers connected and with all MCP servers disconnected.
- Reproduce the greeting in a genuinely empty conversation and check whether any previous conversation content is included.
- Consider showing the model which tools are available for the current request, so tool awareness is transparent rather than inferred from reasoning text.

**Acceptance criteria**

A new conversation sends no messages, summaries, or hidden context from another conversation unless the user explicitly selects a continuation or a separate memory feature retrieves relevant information.

### 3. Separate conversation summaries from long-term memory

**Priority:** Later  
**Status:** Under consideration

Keep three distinct concepts:

- **Conversation history:** the complete, durable transcript.
- **Conversation summary:** a compact, conversation-specific record used to continue that conversation.
- **Long-term memory:** selected information intentionally retained across unrelated conversations and retrieved when relevant, potentially through Memory MCP.

A conversation summary must not automatically become permanent personal memory. A later design can allow the user or model to propose useful facts for long-term memory, subject to the existing memory controls and permissions.

## Planning and implementation rules

- Do not begin implementation merely because an item appears in this roadmap. First agree on its behavior, scope, and acceptance criteria.
- Prefer focused changes over unrelated refactors. Keep the currently working app and MCP execution path stable.
- Preserve original conversation data; derived summaries must be recoverable or replaceable.
- Validate real user-facing behavior. Mocked tests can support validation but must not be presented as proof of end-to-end functionality.
- Update this roadmap as priorities or decisions change, rather than creating repeated handoff/reset documents.
