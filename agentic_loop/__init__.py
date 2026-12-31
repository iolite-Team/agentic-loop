"""Agentic loop for the iolite-Team org.

1. Sync/discover every org repo into LOOP_HOME
2. Pick an issue from any repo (assign self, next milestone)
3. Code it via rotating opencode/kilo providers (keys from .env)
4. Tests must pass → commit → PR → review feedback loop → merge
"""

__all__ = ["config", "github", "providers", "state", "prompts", "targeting",
           "workflow", "main", "status", "cli", "registry", "tui"]
__version__ = "0.1.0"
