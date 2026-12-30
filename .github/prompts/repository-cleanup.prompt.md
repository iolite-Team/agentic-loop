---
description: Review stale issues, drafts, docs, tests, and maintenance safely
---

Conservative cleanup review for `${input:repository:current repository}`.

Inspect:
- duplicate or superseded open issues;
- stale `agent:needs-info`, `agent:working`, and `agent:deferred` labels;
- issues implemented by already merged PRs;
- stale or abandoned draft PRs;
- broken or redundant documentation;
- test gaps and small, safe maintenance tasks.

Rules:
- Collect evidence before a mutation.
- Do not close issues or PRs, merge PRs, delete branches, or rewrite content unless evidence is definitive.
- Do not open a duplicate issue. Open a new issue only for a real scoped gap.
- Prefer comments that document why an item appears stale.
- Keep source changes separate and minimal.
- Never commit or push secrets and never expose `.env` values.

Return:
1. actions taken;
2. actions skipped and why;
3. follow-up issues or PRs opened.
