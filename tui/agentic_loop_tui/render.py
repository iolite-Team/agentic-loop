"""Render the redacted TUI status/control as terminal text."""
from __future__ import annotations

from .contract import redact


def redact_value(value, secrets):
    """Deep-copy and redact every string in a status/control structure."""
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v, secrets) for v in value]
    return value


def _ts(value) -> str:
    if value is None:
        return "none"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return str(value)


def render_status(status, control=None, secrets=()) -> str:
    if status is None:
        return "No loop status (missing or unreadable loop state)."
    if control is not None:
        control = redact_value(control, secrets)
    s = redact_value(status, secrets)
    lines: list[str] = []
    lines.append(f"Agentic Loop TUI (loop v{s.get('version', '?')})")
    loop = s.get("loop") or {}
    state = loop.get("state")
    if state is None:
        lines.append("Loop: unknown (no cycle status)")
    elif state == "running":
        lines.append(f"Loop: running (pid={loop.get('pid')})")
    elif state == "stale":
        lines.append("Loop: stale (recorded as running but the process is gone)")
    else:
        lines.append("Loop: idle")
    lines.append("  phase=%s started_at=%s updated_at=%s finished_at=%s current_work=%s activity=%s provider=%s" % (
        loop.get("phase") or "none", _ts(loop.get("started_at")),
        _ts(loop.get("updated_at")), _ts(loop.get("finished_at")),
        loop.get("current_work") or "none", loop.get("activity") or "none",
        loop.get("provider") or "none"))
    cycle = s.get("cycle") or {}
    lines.append("Cycle: mode=%s started=%s ended=%s elapsed=%s" % (
        cycle.get("mode") or "none", _ts(cycle.get("started_at")),
        _ts(cycle.get("ended_at")),
        cycle.get("elapsed_seconds") if cycle.get("elapsed_seconds") is not None else "none"))
    ctx = s.get("context") or {}
    lines.append("Context: org=%s repo=%s issue=%s pr=%s" % (
        ctx.get("org") or "none", ctx.get("repo") or "none",
        ctx.get("issue") if ctx.get("issue") is not None else "none",
        ctx.get("pr") or "none"))
    prov = s.get("provider") or {}
    selected = prov.get("selected")
    if selected:
        lines.append(f"Provider: selected={selected}")
    health = prov.get("health") or {}
    if health:
        lines.append("Provider health: " + ", ".join(
            f"{n}={'ok' if h.get('available') else 'unavailable'}"
            for n, h in sorted(health.items())))
    cooldown = prov.get("cooldown") or {}
    if cooldown:
        lines.append("Cooldown: " + ", ".join(
            f"{n}:{'cooling_down' if c.get('state') == 'cooling_down' else 'available'}"
            for n, c in sorted(cooldown.items())))
    test = s.get("test") or {}
    lines.append("Test: result=%s command=%s" % (test.get("result") or "unknown",
                                                  test.get("command") or "none"))
    mutation = s.get("mutation") or {}
    lines.append(f"Mutation: {mutation.get('state') or 'idle'}")
    st = s.get("state") or {}
    lines.append("Loop state: exhausted=%s blocked=%s idle=%s" % (
        st.get("exhausted", False), st.get("blocked", False), st.get("idle", False)))
    actions = s.get("actions") or []
    if actions:
        lines.append("Actions:")
        for a in actions:
            lines.append(f"  - {a}")
    else:
        lines.append("Actions: none")
    if control is not None:
        lines.append("Control:")
        lines.append(f"  work_mode={control.get('work_mode')} repo={control.get('repo')} "
                     f"issue={control.get('issue')}")
        for key in ("goal", "work_spec"):
            v = control.get(key)
            lines.append(f"  {key}={v if v else '(unset)'}")
        lines.append("  read_only=" + ", ".join(
            f"{k}={v}" for k, v in (control.get("read_only") or {}).items()))
    last_cycle = s.get("last_cycle")
    if last_cycle is not None:
        lines.append("Last cycle: outcome=%s finished_at=%s" % (
            last_cycle.get("outcome") or "unknown", _ts(last_cycle.get("finished_at"))))
        if last_cycle.get("actions"):
            lines.append("  last actions: " + "; ".join(str(a) for a in last_cycle["actions"]))
    return "\n".join(lines)


def render_control(control, secrets=()) -> str:
    if control is None:
        return "Control: none (missing control file)"
    c = redact_value(control, secrets)
    lines = ["Control:"]
    lines.append(f"  work_mode={c.get('work_mode')}")
    lines.append(f"  repo={c.get('repo')}")
    lines.append(f"  issue={c.get('issue')}")
    for key in ("goal", "work_spec"):
        v = c.get(key)
        lines.append(f"  {key}={v if v else '(unset)'}")
    lines.append("  read_only=" + ", ".join(f"{k}={v}" for k, v in (c.get("read_only") or {}).items()))
    return "\n".join(lines)
