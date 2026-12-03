"""backend/agent/specialized/base.py

Base contracts for Specialized Multi-Agent Engineering Architecture.
Part of Phase 3 (task.md §5 & 17 / TASK_PLANNER_IMPLEMENTATION_PLAN.md Phase 3).
"""

from __future__ import annotations

from enum import Enum
import fnmatch
from pathlib import PurePosixPath
from pydantic import BaseModel, ConfigDict, Field


class SpecializedAgentRole(str, Enum):
    """Specialized engineering disciplines for multi-agent code modification."""

    BACKEND = "backend"
    FRONTEND = "frontend"
    DATABASE = "database"
    TESTING = "testing"
    COORDINATOR = "coordinator"


class SpecializedAgentSpec(BaseModel):
    """Configuration, capabilities, and system instructions for a specialized agent."""

    model_config = ConfigDict(extra="ignore")

    role: SpecializedAgentRole = Field(..., description="Engineering specialization discipline.")
    name: str = Field(..., description="Identifier name of the specialized agent.")
    system_prompt: str = Field(..., description="Role-specific system prompt enforcing engineering invariants.")
    allowed_file_patterns: list[str] = Field(
        default_factory=list,
        description="Glob patterns of files this agent is permitted to inspect or modify.",
    )
    forbidden_file_patterns: list[str] = Field(
        default_factory=lambda: [".env*", "*.pem", "*.key", "id_rsa*"],
        description="Glob patterns strictly prohibited from modification.",
    )
    allowed_tools: list[str] = Field(
        default_factory=list,
        description="Whitelisted tool identifiers permitted for this agent role.",
    )
    quality_gate_rules: list[str] = Field(
        default_factory=list,
        description="Mandatory validation rules before an agent can declare a step completed.",
    )

    def is_forbidden_file(self, file_path: str) -> bool:
        """Return True if file_path matches any forbidden file glob pattern."""
        norm = file_path.replace("\\", "/").strip().lstrip("./").lower()
        name = PurePosixPath(norm).name
        if name in (".env.example", ".env.sample", ".env.template", ".env.dist", ".env.default"):
            return False
        for forbidden in self.forbidden_file_patterns:
            pat = forbidden.lower()
            if fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(norm, f"*/{pat}"):
                return True
        return False

    def format_prompt_guidance(self) -> str:
        """Render compact role instructions and quality rules for edit synthesis prompts."""
        rules = "\n".join(f"- {r}" for r in self.quality_gate_rules)
        return (
            f"ACTIVE SPECIALIZED AGENT ROLE: {self.name} ({self.role.value})\n"
            f"{self.system_prompt.strip()}\n"
            + (f"QUALITY GATES:\n{rules}\n" if rules else "")
        )

    def can_touch_file(self, file_path: str) -> bool:
        """Evaluate whether a file path falls within the agent's specialization domain."""
        if self.is_forbidden_file(file_path):
            return False
        if not self.allowed_file_patterns:
            return True

        norm = file_path.lower().replace("\\", "/").strip().lstrip("./")
        for pat in self.allowed_file_patterns:
            p_clean = pat.lower()
            if fnmatch.fnmatch(norm, p_clean) or fnmatch.fnmatch(norm, f"*/{p_clean.lstrip('/')}"):
                return True
            clean_sub = pat.strip("*").lower()
            if clean_sub and clean_sub in norm:
                return True
        return False
