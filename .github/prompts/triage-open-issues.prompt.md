---
description: Add existing labels and milestones to all current open issues
---

Triage every open issue in `${input:repository:current repository}`.

Before changes:
1. List open issues, existing labels, and open milestones.
2. Detect duplicates and stale or contradictory metadata.
3. Apply only existing labels.
4. Preserve human-assigned labels unless clearly wrong.
5. Add at most one priority label.
6. Assign a milestone only when the issue clearly belongs to an existing milestone or current release.
7. Do not create milestones or labels unless a repository maintainer explicitly requests it.

For each issue, report:
`#NN -> labels: ... -> milestone: ... -> reason: ...`

Then apply the approved triage mutations. Do not close issues or change assignees.
