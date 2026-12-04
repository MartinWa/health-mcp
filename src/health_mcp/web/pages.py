"""The settings page's HTML, kept out of the Django views.

These builders emit the same markup as before the port; a later change can turn them
into templates without touching what the page does.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Mapping
from typing import Any

from fastmcp import FastMCP

from health_mcp import priority, runtime
from health_mcp.config import SOURCE_FIELDS, SettingsFile, environment_owned

UNKNOWN = "unknown"
NOT_CONFIGURED = "not configured"
# A source that cannot be reached is retried upstream, which can take longer than a
# browser or a healthcheck will wait; the checklist reads "unknown" rather than blocking
# the one page an operator opens when a source is broken.
AVAILABILITY_BUDGET = 2.0

SOURCE_LABELS = {
    "url": "URL",
    "token": "Token",
    "user_id": "User ID",
    "owner_id": "Owner ID",
    "cache_ttl_hours": "Cache TTL, hours",
}


def _source_inputs(name: str, entry: Any, availability: Mapping[str, str]) -> str:
    slug = f"src-{name}"
    enabled = entry is None or entry.enabled
    parts: list[str] = [
        f'<section class="card" aria-labelledby="{slug}">',
        f'<div class="card-head"><h3 id="{slug}">{html.escape(name)}</h3>'
        f'<span class="badge">{html.escape(availability.get(name, UNKNOWN))}</span></div>',
        f'<label class="check" for="{slug}-enabled">'
        f'<input id="{slug}-enabled" type="checkbox" name="sources.{name}.enabled"'
        f"{' checked' if enabled else ''}> Enabled</label>",
        '<div class="grid">',
    ]
    for key, field in SOURCE_FIELDS[name].items():
        target = f"sources.{name}.{key}"
        ident = f"{slug}-{key.replace('_', '-')}"
        label = SOURCE_LABELS.get(key, key)
        value = getattr(entry, key, None) if entry is not None else None
        if environment_owned(field):
            parts.append(
                f'<div class="field"><label for="{ident}">{label}</label>'
                f'<input id="{ident}" name="{target}" value="" readonly '
                f'aria-describedby="{ident}-hint">'
                f'<p id="{ident}-hint" class="hint">Set by the environment</p></div>'
            )
            continue
        if key == "token":
            state = "set" if value else "not set"
            parts.append(
                f'<div class="field"><label for="{ident}">{label}</label>'
                f'<input id="{ident}" name="{target}" type="password" placeholder="{state}" '
                'autocomplete="off" autocapitalize="none" spellcheck="false">'
            )
            if value:
                parts.append(
                    f'<label class="check" for="{ident}-clear">'
                    f'<input id="{ident}-clear" type="checkbox" name="{target}.clear">'
                    " Clear the stored token</label>"
                )
            parts.append("</div>")
            continue
        if key == "cache_ttl_hours":
            shown = "" if value is None else str(value)
            parts.append(
                f'<div class="field"><label for="{ident}">{label}</label>'
                f'<input id="{ident}" name="{target}" type="number" min="1" value="{shown}">'
                "</div>"
            )
            continue
        parts.append(
            f'<div class="field"><label for="{ident}">{label}</label>'
            f'<input id="{ident}" name="{target}" value="{html.escape(str(value or ""))}">'
            "</div>"
        )
    parts.append("</div></section>")
    return "".join(parts)


async def _availability(mcp: FastMCP) -> dict[str, str]:
    """Per source availability for the checklist, from each source's own `status()`.

    `get_status` already gathers every built source's `status()` and turns one that
    raises into `{"ok": False}`, so a source that is down, slow or missing reads
    "unknown" here instead of failing the page.
    """
    try:
        result = await asyncio.wait_for(
            mcp.call_tool("get_status", {}, run_middleware=False),
            timeout=AVAILABILITY_BUDGET,
        )
        payload = result.structured_content or {}
        statuses = payload.get("sources")
        skipped = payload.get("skipped")
    except Exception:
        return {}
    if not isinstance(statuses, Mapping):
        return {}
    notes: dict[str, str] = {}
    if isinstance(skipped, Mapping):
        notes.update({str(name): NOT_CONFIGURED for name in skipped})
    notes.update({str(name): _availability_note(status) for name, status in statuses.items()})
    return notes


def _availability_note(status: Any) -> str:
    if not isinstance(status, Mapping) or status.get("ok") is not True:
        return UNKNOWN
    codes = status.get("metric_codes")
    registry = status.get("metric_registry")
    if isinstance(codes, int):
        return f"{codes} metric codes"
    if isinstance(registry, Mapping) and isinstance(registry.get("codes"), int):
        return f"{registry['codes']} metric codes"
    return "reachable"


def _sources_note(code: str, availability: Mapping[str, str]) -> str:
    """`(omron: 12 metric codes; openwearables: reachable)`, for a metric with a choice."""
    order = priority.ORDER.get(code, ())
    if not order:
        return ""
    labels = "; ".join(f"{name}: {availability.get(name, UNKNOWN)}" for name in order)
    return f" ({labels})"


def settings_form(document: SettingsFile, availability: Mapping[str, str], csrf: str) -> str:
    parts: list[str] = [
        '<form class="stack" method="post" action="/settings">',
        f'<input type="hidden" name="csrfmiddlewaretoken" value="{html.escape(csrf)}">',
        '<div class="page-head"><h1>Settings</h1>'
        '<p class="lede">Sources, metrics, and which source wins a day. '
        "Saving applies the change to the running server.</p></div>",
        '<section class="group" aria-labelledby="sources-h">'
        '<h2 id="sources-h">Sources</h2>'
        '<p class="lede">A token shows only whether one is stored. A field that says it is '
        "set by the environment comes from the container and cannot be edited here.</p>",
    ]
    for name in SOURCE_FIELDS:
        parts.append(_source_inputs(name, document.sources.get(name), availability))
    parts.append("</section>")

    parts.append(
        '<section class="group" aria-labelledby="metrics-h">'
        '<h2 id="metrics-h">Metrics</h2>'
        '<p class="lede">Unticked means intentionally not recorded, so the agent stops '
        'asking.</p><fieldset class="metrics">'
        '<legend class="visually-hidden">Recorded metrics</legend>'
    )
    for code in priority.CODES:
        checked = "" if code in document.metrics.disabled else " checked"
        note = _sources_note(code, availability)
        shown = f'<small class="hint">{html.escape(note)}</small>' if note else ""
        ident = f"metric-{code}"
        parts.append(
            f'<label class="check" for="{ident}">'
            f'<input id="{ident}" type="checkbox" name="metric" value="{code}"{checked}>'
            f"<span>{html.escape(code)}{shown}</span></label>"
        )
    parts.append("</fieldset></section>")

    parts.append(
        '<section class="group" aria-labelledby="priority-h">'
        '<h2 id="priority-h">Priority</h2>'
        '<p class="lede">The first source that has a value for a day wins it '
        "(applied live to body_weight).</p>"
    )
    for code, defaults in priority.ORDER.items():
        order = list(document.priority.get(code) or defaults)
        choices = list(dict.fromkeys([*defaults, *order]))
        parts.append(f'<div class="priority"><p class="metric-name">{html.escape(code)}</p>')
        parts.append('<div class="ranks">')
        for rank in range(1, len(choices) + 1):
            chosen = order[rank - 1] if rank <= len(order) else ""
            ident = f"priority-{code}-{rank}"
            options = ['<option value=""></option>']
            for source in choices:
                mark = " selected" if source == chosen else ""
                options.append(f'<option value="{source}"{mark}>{source}</option>')
            parts.append(
                f'<label for="{ident}">{rank}</label>'
                f'<select id="{ident}" name="priority.{code}.{rank}">'
                f"{''.join(options)}</select>"
            )
        parts.append("</div></div>")
    parts.append("</section>")

    parts.append(
        '<section class="card" aria-labelledby="writes-h"><h2 id="writes-h">Writes</h2>'
        '<p class="lede">'
        + ("Enabled" if document.writes.enabled else "Off")
        + " ("
        + html.escape(", ".join(document.writes.collections))
        + "). Edited in the settings file.</p></section>"
    )
    parts.append(
        '<div class="actions"><button class="primary" type="submit">Save changes</button>'
        '<span class="hint">Applies on save.</span></div></form>'
    )
    return "".join(parts)


def document_from_form(form: Any, current: SettingsFile) -> SettingsFile:
    raw: dict[str, Any] = {
        "version": current.version,
        "sources": {},
        "metrics": {
            "disabled": [code for code in priority.CODES if code not in form.getlist("metric")]
        },
        "priority": {},
        "writes": current.writes.model_dump(),
    }
    for name, fields in SOURCE_FIELDS.items():
        entry = current.sources.get(name)
        source: dict[str, Any] = {"enabled": form.get(f"sources.{name}.enabled") == "on"}
        for key, field in fields.items():
            if environment_owned(field):
                source[key] = getattr(entry, key, None)
                continue
            target = f"sources.{name}.{key}"
            if key == "token":
                if form.get(f"{target}.clear"):
                    source["token"] = None
                else:
                    source["token"] = _text(form.get(target)) or (entry.token if entry else None)
                continue
            text = _text(form.get(target))
            if key == "cache_ttl_hours":
                source[key] = int(text) if text else None
            else:
                source[key] = text or None
        raw["sources"][name] = source
    enabled = {name for name, source in raw["sources"].items() if source["enabled"]}
    for code, defaults in priority.ORDER.items():
        slots = max(len(defaults), len(current.priority.get(code) or ()))
        chosen = (_text(form.get(f"priority.{code}.{rank}")) for rank in range(1, slots + 1))
        order = list(dict.fromkeys(name for name in chosen if name in enabled))
        if order:
            raw["priority"][code] = order
    return SettingsFile.model_validate(raw)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _notice(text: str, ok: bool) -> str:
    if not text:
        return ""
    return (
        f'<p class="{"notice ok" if ok else "notice"}" role="{"status" if ok else "alert"}">'
        f"{html.escape(text)}</p>"
    )


async def availability() -> dict[str, str]:
    """Per source availability for the checklist, from the running server's `get_status`."""
    if runtime.mcp is None:
        return {}
    return await _availability(runtime.mcp)
