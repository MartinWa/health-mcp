"""The settings pages' HTML, kept out of the Django views.

Two pages share this module: `/sources` holds the four source entries and how reachable
each one is, `/settings` holds the categories that account serves, the per-day source
order and the writes block. Each page saves its own section and carries the other's over,
so neither can be saved from stale data the other page owns. Both edit the signed-in
account's settings row; neither writes a file.
"""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Mapping
from typing import Any

from fastmcp import FastMCP

from health_mcp import priority, runtime
from health_mcp.config import (
    CONTEXT_BLOCKS,
    SOURCE_DISPLAY,
    SOURCE_FIELDS,
    WRITE_COLLECTIONS,
    SettingsDocument,
    load_settings,
)
from health_mcp.sources import MODULES, Plan, plan_sources
from health_mcp.web.source_config import (
    get_all_source_configs,
    get_source_config,
    set_source_config,
)

log = logging.getLogger(__name__)

UNKNOWN = "unknown"
UNREACHABLE = "unreachable"
REACHABLE = "reachable"
SAVED_NOTICE = (
    '<p class="notice ok" role="status">Applied. '
    "Reconnect the client if it still shows the old tools.</p>"
)
NOT_CONFIGURED = "not configured"
OFF = "off"
TOKEN_NOT_SET = "not set"
TOKEN_SET = "set"
# Said instead of "set" when the row holds something this key ring cannot open, so a
# rotated-away key shows up on the page rather than at the first request to the source.
UNREADABLE_WITH_KEY = "unreadable with this key"
# A source that cannot be reached is retried upstream, which can take longer than a
# browser or a healthcheck will wait; the checklist reads "unknown" rather than blocking
# the one page an operator opens when a source is broken.
AVAILABILITY_BUDGET = 2.0

SOURCE_LABELS = {
    "url": "URL",
    "token": "Token",
    "user_id": "User ID",
    "owner_id": "Owner ID",
}

# The fields a source cannot run without: an enabled source must have all of them.
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "omron": ("url", "token"),
    "openwearables": ("url", "token", "user_id"),
    "strong": ("url", "token"),
    "records": ("url", "token"),
}


def _stored(name: str, entry: Any) -> dict[str, Any]:
    """The source's values in the document, `None` where it has none. The token is not one."""
    return {key: getattr(entry, key, None) for key in SOURCE_FIELDS[name] if key != "token"}


def _missing(name: str, values: Mapping[str, Any], has_token: bool) -> list[str]:
    """The required fields this source still needs, by the label the page shows."""
    return [
        SOURCE_LABELS[key]
        for key in REQUIRED_FIELDS[name]
        if not (has_token if key == "token" else values.get(key))
    ]


def stored_tokens(user: Any) -> dict[str, str]:
    """How that account's stored token reads, by source name, for the card to show.

    `set` means the row decrypts with the key ring this process holds, so a wrong or
    rotated-away key reads as unreadable instead of looking healthy.
    """
    states: dict[str, str] = {}
    for name, row in get_all_source_configs(user).items():
        if not row.has_token:
            states[name] = TOKEN_NOT_SET
        elif row.token_readable:
            states[name] = TOKEN_SET
        else:
            states[name] = UNREADABLE_WITH_KEY
    return states


def plan(user: Any) -> Plan:
    """The sources that account will actually run, as the server itself decides.

    The loader degrades a token this key ring cannot open to a missing one, per source, so
    the page needs no fallback of its own and a healthy source is never hidden by another's
    token.
    """
    return plan_sources(load_settings(user))


def _source_card(
    name: str,
    entry: Any,
    availability: Mapping[str, str],
    csrf: str,
    token_state: str,
    plan: Plan,
    *,
    expanded: bool,
) -> str:
    """One source card: a head row always, and the form only while `?edit=` names it.

    Collapsed is the resting state, so the page does not grow a form per source and an
    owner can see at a glance which sources run. Editing is a link, not a tick, so the
    enable control and the reveal are separate: the box inside the form says whether the
    source runs, and nothing about the box hides or shows a field. After a save the card
    comes back collapsed on purpose. The name is plain text, and the project address is a
    reference link inside the form, because a link hidden in a heading reads as neither.
    """
    slug = f"src-{name}"
    display, home = SOURCE_DISPLAY[name]
    stored = _stored(name, entry)
    has_token = token_state != TOKEN_NOT_SET
    running = name in plan.names
    enabled = entry.enabled if entry is not None else True
    switched_off = entry is not None and not entry.enabled
    badge = availability.get(name, UNKNOWN) if running else OFF if switched_off else NOT_CONFIGURED

    heading = f'<h3 id="{slug}">{html.escape(display)}</h3>'
    badge_html = f'<span class="badge{"" if running else " off"}">{html.escape(badge)}</span>'

    if not expanded:
        return "".join(
            [
                f'<section class="card source-card" aria-labelledby="{slug}">',
                '<div class="card-head">',
                heading,
                badge_html,
                f'<a class="action" href="/sources?edit={html.escape(name)}">Edit</a>',
                "</div>",
                "</section>",
            ]
        )

    field_parts: list[str] = []
    for key in SOURCE_FIELDS[name]:
        target = f"sources.{name}.{key}"
        ident = f"{slug}-{key.replace('_', '-')}"
        label = SOURCE_LABELS.get(key, key)
        value = stored.get(key)
        if key == "token":
            shown = (
                f'<input id="{ident}" name="{target}" type="password" placeholder="{token_state}" '
                'autocomplete="off" autocapitalize="none" spellcheck="false" value="">'
            )
        else:
            shown = f'<input id="{ident}" name="{target}" value="{html.escape(str(value or ""))}">'
        field_parts.append(f'<div class="field"><label for="{ident}">{label}</label>{shown}</div>')
        if key == "token" and has_token:
            field_parts.append(
                f'<label class="check" for="{ident}-clear">'
                f'<input id="{ident}-clear" type="checkbox" name="{target}.clear">'
                " Clear the stored token</label>"
            )

    parts: list[str] = [
        f'<section class="card source-card expanded" aria-labelledby="{slug}">',
        f'<div class="card-head">{heading}{badge_html}</div>',
        # The edit parameter stays on the action, so a refused save reopens the same card.
        f'<form class="source-form" method="post" action="/sources?edit={html.escape(name)}">',
        f'<input type="hidden" name="csrfmiddlewaretoken" value="{html.escape(csrf)}">',
        f'<input type="hidden" name="source" value="{html.escape(name)}">',
        '<input type="hidden" name="field" value="all">',
        f'<p class="project"><a class="action" href="{html.escape(home)}" target="_blank" '
        f'rel="noopener noreferrer">Project page</a></p>',
        f'<label class="check" for="{slug}-enabled">'
        f'<input id="{slug}-enabled" type="checkbox" name="sources.{name}.enabled"'
        f"{' checked' if enabled else ''}> Enabled</label>",
        f'<div class="source-fields" id="{slug}-fields">',
    ]
    parts.extend(field_parts)
    parts.append('<div class="field-actions">')
    parts.append('<button class="primary" type="submit">Save</button>')
    parts.append('<a class="action" href="/sources">Cancel</a>')
    parts.append("</div>")
    parts.append("</div>")
    parts.append("</form>")
    parts.append("</section>")
    return "".join(parts)


async def _availability(mcp: FastMCP) -> dict[str, str]:
    """Per source availability for the checklist, from each source's own `status()`.

    `get_status` already gathers every built source's `status()` and turns one that
    raises into `{"ok": False, "error": ...}`, so a source that is down reads
    "unreachable" here and only a reading that never came back reads "unknown", instead
    of either failing the page.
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
    """One word answering "can this source be used right now", the same for every source.

    A count a source happens to report belongs in `get_status` and the quality tool, not
    in a badge that would then read differently per source.
    """
    if not isinstance(status, Mapping):
        return UNKNOWN
    if status.get("ok") is True:
        return REACHABLE
    return UNREACHABLE if status.get("ok") is False and status.get("error") else UNKNOWN


def _owners(code: str) -> tuple[str, ...]:
    """The sources that can fill a category, best first: a choice, or the one owner."""
    order = priority.ORDER.get(code)
    if order:
        return order
    tools = {tool for tool, owner in priority.TOOL_CATEGORY.items() if owner == code}
    return tuple(spec.name for spec in MODULES if tools & set(spec.exposure))


def _provided(code: str, availability: Mapping[str, str]) -> bool:
    """Whether a source that can fill `code` is not skipped right now.

    A skipped source reads "not configured" for either reason it will not run — no token,
    or the switch off — while an unreachable one is configured and fills its categories
    again once it answers. A category whose owner this build cannot name is left alone
    rather than switched off on a guess, and so is one read before `get_status` answered.
    """
    owners = _owners(code)
    return not owners or any(availability.get(name) != NOT_CONFIGURED for name in owners)


def _enabled(document: SettingsDocument) -> set[str]:
    """The sources the document switches on; an absent entry counts as on."""
    return {
        name
        for name in SOURCE_FIELDS
        if (entry := document.sources.get(name)) is None or entry.enabled
    }


def _choices(code: str, document: SettingsDocument) -> list[str]:
    """The sources a metric can rank, best first: a switched-off source is not one of them.

    `priority.ORDER` is the per-metric capability list, so a name the stored order holds
    that is no longer in it cannot fill the metric: it gets no rank, and the next save
    drops it.
    """
    enabled = _enabled(document)
    return [name for name in priority.ORDER.get(code) or () if name in enabled]


def sources_form(
    document: SettingsDocument,
    availability: Mapping[str, str],
    csrf: str,
    user: Any,
    edit: str | None = None,
    saved: str | None = None,
) -> str:
    """`/sources`: every card collapsed but the one `?edit=` names; an unknown one is ignored.

    `saved` is the marker a successful save redirected with: it renders the confirmation and
    nothing else, so a refresh of this GET changes nothing.
    """
    tokens = stored_tokens(user)
    running = plan(user)
    opened = edit if edit in SOURCE_FIELDS else None
    parts: list[str] = [
        SAVED_NOTICE if saved in SOURCE_FIELDS else "",
        '<div class="page-head"><h1>Sources</h1></div>',
    ]
    for name in SOURCE_FIELDS:
        parts.append(
            _source_card(
                name,
                document.sources.get(name),
                availability,
                csrf,
                tokens.get(name, TOKEN_NOT_SET),
                running,
                expanded=name == opened,
            )
        )
    return "".join(parts)


def _timezone(document: SettingsDocument) -> str:
    """The account's own day: blank takes health-info's zone, or the deployment's `TZ`."""
    stored = document.tz or ""
    return "".join(
        [
            '<section class="card" aria-labelledby="tz-h">',
            '<h2 id="tz-h">Day</h2>',
            '<div class="field"><label for="tz">Timezone</label>'
            f'<input id="tz" name="tz" value="{html.escape(stored)}" placeholder="Europe/Berlin" '
            'autocapitalize="none" spellcheck="false" autocomplete="off"></div>',
            '<p class="hint">Every date in this account\'s answers is a calendar date in this '
            "zone. Leave it blank to use the zone health-info keeps for this account, or the "
            "installation's TZ when that cannot be read.</p>",
            "</section>",
        ]
    )


def _categories(document: SettingsDocument, availability: Mapping[str, str]) -> str:
    parts: list[str] = [
        '<section class="group" aria-labelledby="categories-h">'
        '<h2 id="categories-h">Categories</h2>'
        '<p class="lede">Unticked means intentionally not recorded: the tools that answer '
        "only that category refuse, and its keys are dropped from every other answer, so "
        "the agent stops asking.</p>"
    ]
    for heading, codes in priority.GROUPS:
        parts.append(
            f'<fieldset class="categories"><legend>{html.escape(heading)}</legend>'
            '<div class="checks">'
        )
        for code in codes:
            off = code in document.categories.disabled
            checked = "" if off else " checked"
            ident = f"category-{code}"
            label = f"<span>{html.escape(code)}</span></label>"
            if _provided(code, availability):
                parts.append(
                    f'<label class="check" for="{ident}">'
                    f'<input id="{ident}" type="checkbox" name="category" value="{code}"{checked}>'
                    f"{label}"
                )
                continue
            # Shown clear, because nothing fills it now, and a browser omits a disabled
            # box: a hidden one carries the state the row holds, so the category comes
            # back ticked with its source instead of being switched off by a save. The
            # reason sits on the label, because a disabled control takes no tooltip.
            parts.append("" if off else f'<input type="hidden" name="category" value="{code}">')
            parts.append(
                f'<label class="check" for="{ident}" '
                'title="No source that fills this is available">'
                f'<input id="{ident}" type="checkbox" name="category" value="{code}" disabled>'
                f"{label}"
            )
        parts.append("</div></fieldset>")
    parts.append("</section>")
    return "".join(parts)


def _priority(document: SettingsDocument) -> str:
    """One rank per source that can win a day, best first, with no empty rank to post.

    A switched-off source is not a choice, so a metric it alone fills leaves the page
    rather than offering a rank nothing can take. Every select holds a source, so the
    browser posts a full order and `settings_from_form` is what refuses a short one.
    """
    parts: list[str] = [
        '<section class="group" aria-labelledby="priority-h">'
        '<h2 id="priority-h">Priority</h2>'
        '<p class="lede">The first source that has a value for a day wins it '
        "(applied live to body_weight, body_fat_pct and blood_pressure).</p>"
    ]
    for code in priority.ORDER:
        choices = _choices(code, document)
        if not choices:
            continue
        stored = [name for name in document.priority.get(code) or () if name in choices]
        ranked = stored + [name for name in choices if name not in stored]
        parts.append(f'<div class="priority"><p class="metric-name">{html.escape(code)}</p>')
        parts.append('<div class="ranks">')
        for rank, chosen in enumerate(ranked, start=1):
            ident = f"priority-{code}-{rank}"
            options = "".join(
                f'<option value="{source}"{" selected" if source == chosen else ""}>'
                f"{source}</option>"
                for source in choices
            )
            parts.append(
                f'<label for="{ident}">{rank}</label>'
                f'<select id="{ident}" name="priority.{code}.{rank}">{options}</select>'
            )
        parts.append("</div></div>")
    parts.append("</section>")
    return "".join(parts)


def _context(document: SettingsDocument) -> str:
    """The health-info blocks the agent is served: a ticked box is one, and none is off.

    Polarity is the opposite of the writes card on purpose: a read cannot lose data, so an
    install that upgrades with no `context` key serves every block.
    """
    off = set(document.context.disabled)
    parts: list[str] = [
        '<section class="group" aria-labelledby="context-h">'
        '<h2 id="context-h">Context</h2>'
        '<p class="lede">What get_profile and the per-day tools read from health-info. '
        "Unticked means switched off: the block says so with a reason instead of making "
        "the request.</p>"
        '<div class="checks" role="group" aria-labelledby="context-h">',
    ]
    for name in CONTEXT_BLOCKS:
        ident = f"context-{name}"
        checked = "" if name in off else " checked"
        parts.append(
            f'<label class="check" for="{ident}">'
            f'<input id="{ident}" type="checkbox" name="context.block" value="{name}"{checked}>'
            f"<span>{html.escape(name)}</span></label>"
        )
    parts.append("</div></section>")
    return "".join(parts)


def _writes(document: SettingsDocument) -> str:
    """The collections `health_info_create` may fill: a ticked box is one, and none is off.

    A proposal is not limited to this list: it names a row that already exists, so unticking
    a collection does not hide that collection's rows from an ask to retract one.
    """
    chosen = set(document.writes.collections)
    parts: list[str] = [
        '<section class="card" aria-labelledby="writes-h">'
        '<h2 id="writes-h">Allowed writes</h2>'
        '<div class="checks" role="group" aria-labelledby="writes-h">',
    ]
    for name in WRITE_COLLECTIONS:
        ident = f"writes-{name}"
        checked = " checked" if name in chosen else ""
        parts.append(
            f'<label class="check" for="{ident}">'
            f'<input id="{ident}" type="checkbox" name="writes.collection" value="{name}"{checked}>'
            f"<span>{html.escape(name)}</span></label>"
        )
    parts.append("</div>")
    parts.append(
        '<p class="hint">A retraction proposal is a request, not a write: the agent may name '
        "a row in any collection above, ticked or not, and nothing is removed until you click "
        "it on health-info&#39;s own /proposals page.</p>"
    )
    parts.append("</section>")
    return "".join(parts)


def settings_form(
    document: SettingsDocument,
    availability: Mapping[str, str],
    csrf: str,
    user: Any,
    edit: str | None = None,
    saved: str | None = None,
) -> str:
    """The settings page: no card to open, and `saved` is the only word it redirects with."""
    parts: list[str] = [
        SAVED_NOTICE if saved == "settings" else "",
        '<form class="stack" method="post" action="/settings">',
        f'<input type="hidden" name="csrfmiddlewaretoken" value="{html.escape(csrf)}">',
        '<div class="page-head"><h1>Settings</h1>'
        '<p class="lede">What this account serves, and which source wins a day. '
        "Saving applies the change to this account's server.</p>"
        '<nav class="jump" aria-label="Sections">'
        '<a class="action" href="#categories-h">Categories</a>'
        '<a class="action" href="#context-h">Context</a>'
        '<a class="action" href="#priority-h">Priority</a>'
        '<a class="action" href="#tz-h">Day</a>'
        '<a class="action" href="#writes-h">Writes</a>'
        "</nav></div>",
        _categories(document, availability),
        _context(document),
        _priority(document),
        _timezone(document),
        _writes(document),
        '<div class="actions"><button class="primary" type="submit">Save changes</button>'
        '<span class="hint">Applies on save.</span></div></form>',
    ]
    return "".join(parts)


def _one_source(name: str, form: Any, entry: Any, field: str, has_token: bool) -> dict[str, Any]:
    """The source with the one field the form named changed, every other value kept."""
    keys = SOURCE_FIELDS[name]
    if field != "enabled" and field not in keys:
        valid = ", ".join(["enabled", *keys])
        raise ValueError(f"Unknown field {field!r} for {name}; valid fields: {valid}")
    source = _stored(name, entry)
    source["enabled"] = entry is not None and entry.enabled
    target = f"sources.{name}.{field}"
    if field == "enabled":
        source["enabled"] = form.get(target) == "on"
    elif field == "token":
        # Nothing to write: a token goes to the database, never to this document.
        pass
    else:
        source[field] = _text(form.get(target)) or None
    missing = _missing(name, source, has_token)
    if source["enabled"] and missing:
        raise ValueError(f"{name} needs {', '.join(missing)} before it can be enabled")
    return source


def _only_enabled(order: Any, enabled: set[str]) -> list[str]:
    return [source for source in order if source in enabled]


def _all_source_fields(name: str, form: Any, entry: Any, has_token: bool) -> dict[str, Any]:
    """Build a source entry with all fields from the form, for the 'all' save action."""
    keys = SOURCE_FIELDS[name]
    target_enabled = f"sources.{name}.enabled"
    # The expanded card always renders the box, and a browser omits an unticked one, so an
    # absent key is "off" — that is how a source is switched off.
    enabled = form.get(target_enabled) == "on"

    source: dict[str, Any] = {"enabled": enabled}

    for key in keys:
        if key == "token":
            continue
        target = f"sources.{name}.{key}"
        source[key] = _text(form.get(target)) or None

    # Validate: if enabled, all required fields must be present
    if source["enabled"]:
        missing = _missing(name, source, has_token)
        if missing:
            raise ValueError(f"{name} needs {', '.join(missing)} before it can be enabled")

    return source


def _token_write(form: Any) -> tuple[str, str | None] | None:
    """The token this save writes: the source name, and its value or `None` to clear it.

    `None` when the save is of another field, because one Save writes one field, and
    when the field is blank: an empty box keeps the token that is already stored.
    """
    name = _text(form.get("source"))
    if name not in SOURCE_FIELDS or _text(form.get("field")) not in ("token", "all"):
        return None
    target = f"sources.{name}.token"
    if form.get(f"{target}.clear"):
        return name, None
    value = _text(form.get(target))
    return (name, value) if value else None


def _has_token_after(name: str, form: Any, user: Any) -> bool:
    """Whether the source holds a token this process can use once the save is done.

    A stored token this key ring cannot open is no token: the source would still be
    skipped afterwards, so counting it as present would let the save answer "Applied."
    for a source that is not configured. A token submitted here is judged as submitted.
    """
    write = _token_write(form)
    if write is not None:
        return write[1] is not None
    row = get_source_config(user, name)
    return row is not None and row.token_readable


def store_token(form: Any, user: Any) -> None:
    """Write the submitted token to that account's row, never to the settings document."""
    write = _token_write(form)
    if write is None:
        return
    set_source_config(user, write[0], token=write[1])


def sources_from_form(form: Any, current: SettingsDocument, user: Any) -> SettingsDocument:
    """The sources page's document: one source saved, the others carried over unchanged.

    Handles both single field saves and the 'all' fields save. The token is not in it:
    `store_token` puts that in the database, and the view calls the two together.
    """
    name = _text(form.get("source"))
    if name not in SOURCE_FIELDS:
        raise ValueError(f"Unknown source {name!r}; valid names: {', '.join(SOURCE_FIELDS)}")

    field_name = _text(form.get("field"))
    raw = current.model_dump(mode="json")
    entry = current.sources.get(name)
    has_token = _has_token_after(name, form, user)

    if field_name == "all":
        # Save all fields for this source
        raw["sources"][name] = _all_source_fields(name, form, entry, has_token)
    else:
        # Save a single field (old behavior, still needed for toggle)
        raw["sources"][name] = _one_source(name, form, entry, field_name, has_token)

    enabled = {
        other
        for other in SOURCE_FIELDS
        if (raw["sources"].get(other) or {"enabled": True})["enabled"]
    }
    raw["priority"] = {
        code: kept
        for code, order in raw["priority"].items()
        if (kept := _only_enabled(order, enabled))
    }
    return SettingsDocument.model_validate(raw)


def _checked_order(code: str, chosen: list[str], choices: list[str]) -> list[str]:
    """A metric's ranks as posted, refused unless every source takes exactly one of them."""
    blank = [str(rank) for rank, name in enumerate(chosen, start=1) if not name]
    if blank:
        raise ValueError(f"{code} needs a source at every rank; unset: {', '.join(blank)}")
    unknown = [name for name in chosen if name not in choices]
    if unknown:
        raise ValueError(f"{code} ranks {', '.join(unknown)}, which no enabled source fills")
    twice = [name for name in dict.fromkeys(chosen) if chosen.count(name) > 1]
    if twice:
        raise ValueError(f"{code} ranks {', '.join(twice)} twice; each source takes one rank")
    return chosen


def settings_from_form(form: Any, current: SettingsDocument, user: Any) -> SettingsDocument:
    """The settings page's document: the sources block is carried over unchanged.

    Every metric a source can win is ranked in full: a rank left empty, a source ranked
    twice or one the document switches off is refused, so a save cannot leave a day
    without its order and the stored block never names a source that will not run. The
    writes block and the context blocks are the page's too, so a box the form did not tick
    is dropped here and the document validator is what names an unknown one.
    """
    raw = current.model_dump(mode="json")
    raw["categories"] = {
        "disabled": [code for code in priority.CODES if code not in form.getlist("category")]
    }
    chosen_order: dict[str, list[str]] = {}
    for code in priority.ORDER:
        choices = _choices(code, current)
        if not choices:
            continue
        chosen = [_text(form.get(f"priority.{code}.{rank}")) for rank in range(1, len(choices) + 1)]
        chosen_order[code] = _checked_order(code, chosen, choices)
    raw["priority"] = chosen_order
    ticked = form.getlist("writes.collection")
    raw["writes"] = {"collections": [name for name in WRITE_COLLECTIONS if name in ticked]}
    ticked_blocks = form.getlist("context.block")
    raw["context"] = {"disabled": [name for name in CONTEXT_BLOCKS if name not in ticked_blocks]}
    # Blank is not "UTC": it is "whatever health-info says for this account, else the
    # installation's TZ", which is the one answer an account that never touched this field
    # must keep — so the field stays empty rather than being written as the default.
    raw["tz"] = _text(form.get("tz")) or None
    return SettingsDocument.model_validate(raw)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


async def availability(user: Any) -> dict[str, str]:
    """Per source availability for the checklist, from that account's own `get_status`.

    An account created after the server started has no server until its first `/mcp`
    request, so the page builds it here instead of reading every source as unknown.
    """
    mcp = runtime.mcp_for(user)
    if mcp is None and runtime.gateway is not None:
        try:
            # `ensure` answers the ASGI app it wraps; the checklist asks the server itself.
            await runtime.gateway.ensure(user)
        except Exception as exc:
            log.warning("no server for %s yet: %s", getattr(user, "username", "?"), exc)
            return {}
        mcp = runtime.mcp_for(user)
    if mcp is None:
        return {}
    return await _availability(mcp)
