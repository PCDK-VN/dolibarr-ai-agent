---
name: dolibarr-agent
description: >-
  Project-level engineering guidelines and architectural rules for NLCNPM23CS-09
  (Dolibarr AI Agent). Use this skill whenever planning, implementing,
  refactoring, reviewing, or testing any code or configuration in this
  workspace (FastAPI Harness, ReAct Loop, LangGraph workflows, Dolibarr REST API
  tools, Pydantic schemas, or Docker configs).
---

# Dolibarr AI Agent — Project Skill (`NLCNPM23CS-09`)

Follow these project rules on every task in this workspace.

## 1. Language Policy

- **User communication:** Always communicate, explain architectural decisions, review findings, and summarize changes in clear **Vietnamese**.
- **Technical fidelity:** Keep code, identifiers, filenames, CLI commands, and standard English technical terms intact (e.g., `Harness`, `Loop`, `Graph`, `Pydantic`, `REST API`, `HITL`, `RBAC`, `FastAPI`, `LangGraph`, `ReAct`, `Docker`).

## 2. 3-Layer Architecture Separation

Maintain strict separation of responsibilities across the three core layers (with `dolibarr_tools.py` serving solely as the low-level Dolibarr HTTP adapter):

| Layer | File | Responsibility | Strict Boundaries |
| :--- | :--- | :--- | :--- |
| **Harness** | `harness_service.py` | FastAPI/Dolibarr API gateway (`POST /api/chat`), RBAC & policy boundary (`TOOL_REGISTRY`, `ALLOWED_MODULES`), input & argument validation, and mandatory **HITL** confirmation before any write operation. | Never accept `DOLAPIKEY` from chat requests. Never allow arbitrary callables, unregistered modules, or `DELETE` methods. Never mix LLM reasoning prompts here. |
| **Loop** | `agent_loop.py` | Logical reasoning, ReAct planning, intent routing, and task decomposition (`google-genai`). | Bound retries and loop turns. Do not enforce RBAC policy here or hardcode Dolibarr credentials; delegate tool execution/writes through approved interfaces. |
| **Graph** | `agent_graph.py` | Stateful multi-step workflow execution (`LangGraph` `StateGraph`) calling Dolibarr RESTful APIs via `dolibarr_tools.py`. | Keep `AgentState` explicitly typed. Enforce checkpointer + `interrupt_before=["human_approval"]` and verify `user_approved is True` before any write node (e.g., `execute_reply`). |
| **Adapter** | `dolibarr_tools.py` | Thin Dolibarr REST API wrappers (`products`, `orders`, `invoices`, `tickets`). | Keep all Dolibarr HTTP calls centralized here—do not scatter raw `requests`/`httpx` calls across Harness, Loop, or Graph. |

## 3. Dolibarr REST API & Security Standards

1. **Zero Hardcoded Secrets:**
   - Never hardcode `DOLAPIKEY`, `GEMINI_API_KEY`, or MariaDB/Dolibarr passwords in Python source files.
   - Always load configuration and secrets from environment variables / `.env` (never commit `.env`; keep `.env.example` with placeholder values only).
   - When touching legacy scripts (`dolibarr_tools.py`, `tool.py`, `test_api.py`), replace any hardcoded keys with `os.getenv(...)` lookups.
2. **Pydantic v2 Enforcement:**
   - Use Pydantic v2 syntax exclusively (`@field_validator`, `@model_validator`, `ConfigDict`, `model_validate`, `model_dump`).
   - Do not introduce or leave deprecated Pydantic v1 APIs (`@validator`, `class Config`, `.dict()`).
3. **Safe Read & Write Handling:**
   - **Reads** (sales reports via `/orders` & `/invoices`, inventory lookup via `/products`, support queue via `/tickets`): enforce bounded `limit` parameters, explicit HTTP timeouts, sanitized path/query inputs, and structured JSON error envelopes without leaking internal tracebacks or credentials.
   - **Writes** (e.g., `reply_ticket` via `POST /tickets/{id}/messages`): validate target IDs and text length limits, require explicit **HITL** confirmation in Harness (`pending_confirmation` → explicit `confirmation=True`) or Graph (`interrupt_before=["human_approval"]`), and block all `DELETE` operations by default.

## 4. Verification Protocol

After every code modification, run verification using the workspace virtual environment (`.venv\Scripts\python.exe`) before reporting completion:

1. **Syntax Check:**
   ```powershell
   .\.venv\Scripts\python.exe -m py_compile harness_service.py agent_loop.py agent_graph.py dolibarr_tools.py
   ```
   *(Include any newly added or edited `.py` files.)*
2. **Unit / API Tests:**
   - Run the project test suite (e.g., `.\.venv\Scripts\python.exe -m pytest -W error::DeprecationWarning`) when test files exist, or execute targeted FastAPI `TestClient` / module import checks covering modified paths (including RBAC blocks, Pydantic v2 validation, and HITL confirmation flows).
   - Verify no Pydantic deprecation warnings or unhandled exceptions occur.
3. **Report Results (in Vietnamese):** State the exact verification commands run and their pass/fail outcome.
