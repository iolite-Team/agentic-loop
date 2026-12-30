## Linked issue

Closes #<!-- issue id, e.g. 42 -->

## What changed / why

<!-- Describe the root cause and the fix. -->

## Agent attribution (delete this section only if no agent was involved)

Agent: <!-- name/model, e.g. claude-sonnet · task/run link if any -->
Operator: @<!-- github user running the agent -->

## Test evidence

<!-- Include the reproduction/regression test and exact commands with results. -->

```
<command> → <result>
```

## Token impact (language/spec changes only)

<!-- Before → after token count if measured, else "n/a". -->

## Checklist

- [ ] Branch: `<type>/<issue-id>-<slug>`, target `development`
- [ ] PR title + commits: `<type>(<scope>): summary (#<issue-id>)`
- [ ] `Closes #<id>` filled in above
- [ ] Regression test covers the reported failure
- [ ] Diff is one issue only, no unrelated churn, no secrets
- [ ] Not merging my own PR — awaiting ≥1 approval, threads resolved
