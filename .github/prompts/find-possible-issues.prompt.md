---
description: Inspect the repository and open only clear, non-duplicate GitHub issues
---

Inspect `${input:repository:current repository}` for concrete, actionable bugs, missing tests, documentation gaps, maintenance risks, and safe cleanup work.

Rules:
- Review the code, tests, CI, README, issue templates, and open issues before proposing work.
- Do not invent issues; every finding needs repository evidence.
- Skip duplicates and superseded work. If an open issue already covers it, do not open another issue.
- Open at most one issue per problem.
- Use the existing issue template structure:
  - `## Goal`
  - `## Acceptance criteria`
  - `## Context`
  - `## Out of scope`
- Use existing labels and milestones. Assign a milestone only when the issue clearly belongs to it.
- Do not change source files, create commits or branches, or expose secrets.
- Return skipped candidates and the evidence for skipping them.
