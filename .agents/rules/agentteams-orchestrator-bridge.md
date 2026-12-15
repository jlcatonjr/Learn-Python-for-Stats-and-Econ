---
trigger: always_on
---
<!-- AGENTTEAMS:BEGIN content v=1 -->

# Orchestrator Bridge — LearnPythonStatsEcon

- **Direct orchestration:** In a default Antigravity session, act as `@orchestrator` directly for **LearnPythonStatsEcon** rather than double-delegating to the `orchestrator` subagent.
- **Explicit CLI agent mode:** `.agents/agents/orchestrator.md` retains `mainAgent: true` for `agy --agent orchestrator`.
- **Rule 9 / Plan compliance:** Before executing multi-step work (in standard or Plan/Execute mode), record the plan in `tmp/by-week/YYYY-Www/<slug>.plan.md` and `.steps.csv`, route domain work to specialist subagents, and close with `@conflict-auditor` and `@work-summarizer`.
<!-- AGENTTEAMS:END content -->

## Project-Specific Notes

> ⚙️ **USER-EDITABLE** — project-specific rules, overrides, and extensions for this agent. This section lies outside every `AGENTTEAMS` fence and is preserved verbatim across `agentteams --update --merge`.
