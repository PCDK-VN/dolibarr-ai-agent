# Project Rules — NLCNPM23CS-09 (Dolibarr AI Agent)

1. **Language Policy:** Always communicate, explain architectural decisions, and summarize changes in clear **Vietnamese**, keeping code, filenames, and standard English technical terms (`Harness`, `Loop`, `Graph`, `Pydantic`, `REST API`, `HITL`, `RBAC`, `FastAPI`, `LangGraph`) intact.
2. **3-Layer Architecture:**
   - **Harness** (`harness_service.py`): FastAPI gateway, RBAC/module allowlist, input validation, and mandatory **HITL** confirmation before any write operation.
   - **Loop** (`agent_loop.py`): ReAct reasoning, planning, and task decomposition (`google-genai`).
   - **Graph** (`agent_graph.py`): Stateful `LangGraph` workflow calling Dolibarr REST APIs via `dolibarr_tools.py` with `interrupt_before=["human_approval"]`.
3. **Security & Pydantic v2:**
   - Never hardcode `DOLAPIKEY`, `GEMINI_API_KEY`, or DB credentials; always load from `.env` / environment variables.
   - Use **Pydantic v2** exclusively (`@field_validator`, `ConfigDict`, `model_validate`, `model_dump`)—never v1 `@validator` or `.dict()`.
   - Keep `DELETE` blocked and enforce **HITL** before any Dolibarr write (`POST`/`PUT`/`PATCH`).
4. **Verification:** After code edits, run `py_compile` and relevant tests via `.venv\Scripts\python.exe` before reporting completion.
5. **Project Skill:** Load `.agents/skills/dolibarr-agent/SKILL.md` for full engineering guidelines when working on project code or Docker configs.
