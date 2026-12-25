# One light process per session, in Python

Date: 2026-12-24. Status: accepted for the light server; the shared copy and the Rust rewrite were not started.

## Problem

Claude Code starts one copy of the server per session. Each copy used 47–48 MB of private memory and took about 3 s to start, even in sessions that never delegate a task. Six open sessions added up to almost 300 MB.

## What used the memory

| Loaded | Private memory |
| --- | --- |
| Python alone | ~6 MB |
| Standard library needed by a stdio server | ~11 MB |
| Plus pydantic and the orchestrator | ~20 MB |
| Plus the `mcp` SDK (client, `httpx`, `starlette`) | ~45–48 MB |

The SDK was more than half of it, and the server only needs a small part of the protocol.

## Decision

`server.py` speaks the protocol with the standard library and answers the start-up requests from `manifest.json`. Pydantic, the orchestrator and SQLite load on the first tool call.

| Launcher + Python, private memory | Before | After |
| --- | --- | --- |
| Session that never uses the tools | 47–48 MB | 9.6–9.8 MB |
| Session after its first call | 47–48 MB | 22–23 MB |
| Start | 3.1–3.4 s | 0.16–0.25 s |

Measured on Windows 11 with an empty state directory, two runs before and four after. The first call takes 0.5–0.9 s because it loads the rest. With a copy of a real database of 206 tasks, one run each: 49.5 → 10.0 MB idle and 52.6 → 26.8 MB after the first call.

## Alternatives not taken

**One copy shared by every session.** Each session would still need its own stdio process to forward messages, about 8.6 MB, plus one server of about 20 MB. For ten sessions that is an estimate of 106 MB, against about 98 MB for ten idle light copies. It would save memory only when most sessions are delegating at once, and it adds a single point of failure: if that copy stops, the running tasks of every session stop with it. This was calculated from measured parts; no prototype was built.

**Rewriting in Rust.** The rule is to rewrite only for a measured problem that cheaper changes do not solve. An idle copy is now under 10 MB, of which bare Python is about 6 MB. Reconsider it if idle copies become a problem again.

## Consequences

- Results are plain text only: the SDK also sent `structuredContent` and `outputSchema`, which repeated the same text.
- `manifest.json` is generated from `api.py`; a test fails if they differ.
- The `mcp` SDK is now a development dependency: the tests use its client to check the server from the outside.
