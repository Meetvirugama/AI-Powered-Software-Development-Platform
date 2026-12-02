"""backend/agent/specialized/dispatcher.py

Intelligent multi-agent dispatcher routing tasks and execution steps
to specialized engineering roles based on intent, file patterns, and action types.
Part of Phase 3 (Specialized Multi-Agent Architecture).
"""

from __future__ import annotations

import logging

from agent.specialized.base import SpecializedAgentRole, SpecializedAgentSpec
from agent.specialized.backend_agent import create_backend_agent_spec
from agent.specialized.frontend_agent import create_frontend_agent_spec
from agent.specialized.database_agent import create_database_agent_spec
from agent.specialized.testing_agent import create_testing_agent_spec
from ai.services.intent_router import TaskIntent

logger = logging.getLogger(__name__)


class AgentDispatcher:
    """Dispatches execution steps to the most appropriate specialized agent."""

    def __init__(self) -> None:
        self._specs: dict[SpecializedAgentRole, SpecializedAgentSpec] = {
            SpecializedAgentRole.BACKEND: create_backend_agent_spec(),
            SpecializedAgentRole.FRONTEND: create_frontend_agent_spec(),
            SpecializedAgentRole.DATABASE: create_database_agent_spec(),
            SpecializedAgentRole.TESTING: create_testing_agent_spec(),
        }

    def get_agent(self, role: SpecializedAgentRole) -> SpecializedAgentSpec:
        """Retrieve the agent specification for a designated role."""
        if role not in self._specs:
            return self._specs[SpecializedAgentRole.BACKEND]
        return self._specs[role]

    def _classify_file_domain(self, path_lower: str) -> SpecializedAgentRole:
        if (
            "/test" in path_lower
            or path_lower.startswith("test")
            or path_lower.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".test.js", "_test.py"))
        ):
            return SpecializedAgentRole.TESTING
        if (
            "alembic" in path_lower
            or "migrations/" in path_lower
            or "/models/" in path_lower
            or path_lower.startswith("models/")
            or "database" in path_lower
        ):
            return SpecializedAgentRole.DATABASE
        if path_lower.startswith("frontend/") or path_lower.endswith(
            (".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".html")
        ):
            return SpecializedAgentRole.FRONTEND
        return SpecializedAgentRole.BACKEND

    def _build_coordinator_spec(self, roles: set[SpecializedAgentRole]) -> SpecializedAgentSpec:
        specs = [self._specs[r] for r in sorted(roles, key=lambda r: r.value) if r in self._specs]
        allowed_patterns: list[str] = []
        forbidden_patterns: list[str] = []
        allowed_tools: list[str] = []
        rules: list[str] = []
        for s in specs:
            for p in s.allowed_file_patterns:
                if p not in allowed_patterns:
                    allowed_patterns.append(p)
            for p in s.forbidden_file_patterns:
                if p not in forbidden_patterns:
                    forbidden_patterns.append(p)
            for t in s.allowed_tools:
                if t not in allowed_tools:
                    allowed_tools.append(t)
            for q in s.quality_gate_rules:
                if q not in rules:
                    rules.append(q)
        role_names = ", ".join(s.name for s in specs)
        return SpecializedAgentSpec(
            role=SpecializedAgentRole.COORDINATOR,
            name="CoordinatorAgent",
            system_prompt=(
                f"You are coordinating a cross-layer step spanning: {role_names}. "
                "Preserve API/schema contracts across backend, database, frontend, and tests."
            ),
            allowed_file_patterns=allowed_patterns,
            forbidden_file_patterns=forbidden_patterns or [".env*", "*.pem", "*.key", "id_rsa*"],
            allowed_tools=allowed_tools,
            quality_gate_rules=rules,
        )

    def dispatch_for_files(self, file_paths: list[str]) -> SpecializedAgentSpec:
        """Route to an agent based on targeted file paths."""
        if not file_paths:
            return self._specs[SpecializedAgentRole.BACKEND]

        norm_paths = [f.replace("\\", "/").lower().strip() for f in file_paths if f.strip()]
        if not norm_paths:
            return self._specs[SpecializedAgentRole.BACKEND]

        domains = {self._classify_file_domain(p) for p in norm_paths}
        if len(domains) > 1:
            return self._build_coordinator_spec(domains)

        only_domain = next(iter(domains))
        return self._specs[only_domain]

    def dispatch_for_step(
        self,
        action_type: str,
        expected_files: list[str] | None = None,
        task_intent: TaskIntent | str | None = None,
    ) -> SpecializedAgentSpec:
        """Select the optimal specialized agent for an execution step.

        Evaluates step action type, target files, and global task intent.
        """
        files = expected_files or []
        act = action_type.lower().strip()

        # Step 1: Explicit test execution actions
        if act in ("test", "run_test", "run_tests", "pytest", "vitest", "add_test", "verify"):
            return self._specs[SpecializedAgentRole.TESTING]

        # Step 2: Database migration actions
        if act in ("migrate", "migration", "upgrade_db", "alembic"):
            return self._specs[SpecializedAgentRole.DATABASE]

        # Step 3: Analyze file paths if present
        if files:
            file_agent = self.dispatch_for_files(files)
            # If files pinpointed a specific non-backend role, respect it
            if file_agent.role != SpecializedAgentRole.BACKEND:
                return file_agent

        # Step 4: Fall back to task intent if provided
        if task_intent is not None:
            intent_val = task_intent.value if isinstance(task_intent, TaskIntent) else str(task_intent).lower()
            if intent_val == TaskIntent.FRONTEND.value:
                return self._specs[SpecializedAgentRole.FRONTEND]
            if intent_val == TaskIntent.DATABASE.value:
                return self._specs[SpecializedAgentRole.DATABASE]
            if intent_val == TaskIntent.TESTING.value:
                return self._specs[SpecializedAgentRole.TESTING]

        # Step 5: Default to backend agent
        return self._specs[SpecializedAgentRole.BACKEND]

    def validate_agent_can_modify(
        self,
        agent: SpecializedAgentSpec,
        file_paths: list[str],
    ) -> tuple[bool, str | None]:
        """Verify whether the designated agent is authorized to modify the specified files."""
        for file_path in file_paths:
            if not agent.can_touch_file(file_path):
                return (
                    False,
                    f"Agent '{agent.name}' (role: {agent.role.value}) is not authorized to touch '{file_path}'.",
                )
        return True, None
