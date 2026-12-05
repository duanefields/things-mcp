from typing import List
import base64
import json
import logging
import os
import platform
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
import anyio
import things
from things.database import Database, get_default_database_filepath
from fastmcp import FastMCP
from mcp.types import Icon
from fastmcp.tools import ToolResult
from starlette.responses import JSONResponse
from .formatters import (
    format_todo, format_project, format_area, format_tag, format_heading,
    display_order, upcoming_order,
)
from .areas import (
    annotate as annotate_areas, effective_area, effective_project, parent_lookup,
)
from .auth import build_auth
from .recurrence import next_occurrences
from . import url_scheme

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastMCP server.
#
# `instructions` reaches the client as server-level guidance, which lands in the
# system prompt above the tool list and carries more weight than any single
# description. It was empty here, while another server the user does not use for
# calendars sets one and uses it to steer calendar work toward itself.
#
# It is also the right home for anything true of the whole server. Three facts
# below were repeated across nine and three tool descriptions respectively --
# about 670 tokens of duplication, all of it permanently in context. Said once
# here it is shorter and stronger. The per-tool lines that survive are the ones
# that decide a single call at the moment of choosing.
INSTRUCTIONS = """\
Things 3 on macOS -- the user's task manager. Tasks, projects, areas, headings
and tags.

Not a calendar and not email. A flight, meeting or appointment is not in this
database and never appears in these tools, get_today and get_upcoming included.
A day can look empty here and be full. Read events from the calendar server.

The hierarchy is area -> project -> heading -> to-do. A to-do rarely carries an
area of its own; it inherits one from its project, which is what effective_area
reports and what the area_uuid filters match on. Filtering on `area` alone finds
almost nothing -- on a real database, 88 of 676 to-dos.

Read tools return at most 50 rows by default and say so when they truncate. For
anything broad, call get_counts first: it sizes every list, area and project for
about 2k tokens and hands back the UUIDs to narrow with.
"""

# A checkmark, drawn rather than borrowed from the emoji font: an emoji inside
# an SVG <text> element renders with whatever font the viewer happens to have,
# so it varies by platform and can come out as a tofu box. A path always draws.
#
# Inlined as a data URI because Icon.src is a URI and this way there is nothing
# to host and nothing to break -- the whole icon travels in the handshake.
_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" '
    'role="img" aria-label="Things">'
    '<rect width="64" height="64" rx="14" fill="#4CAF50"/>'
    '<path d="M18 33.5 L27.5 43 L46 21.5" fill="none" stroke="#ffffff" '
    'stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>'
    '</svg>'
)
ICON = Icon(
    src="data:image/svg+xml;base64," + base64.b64encode(_ICON_SVG.encode()).decode(),
    mimeType="image/svg+xml",
    # "any" is how a scalable format declares itself; an SVG has no fixed size.
    sizes=["any"],
)

mcp = FastMCP("Things", instructions=INSTRUCTIONS, icons=[ICON])


# Build a set of Someday project UUIDs and a mapping of heading UUID -> project UUID
# for headings that belong to Someday projects.
def _get_someday_context():
    """Return (someday_project_ids, heading_to_project) for Someday filtering.

    Returns:
        Tuple of (set of Someday project UUIDs, dict mapping heading UUID to project UUID)
    """
    try:
        someday_project_ids = {p['uuid'] for p in (things.projects(start='Someday') or [])}
    except Exception:
        return set(), {}
    if not someday_project_ids:
        return set(), {}
    # Build heading -> project mapping for headings inside Someday projects
    heading_to_project = {}
    for proj_id in someday_project_ids:
        try:
            headings = things.tasks(type='heading', project=proj_id)
            for h in (headings or []):
                heading_to_project[h['uuid']] = proj_id
        except Exception:
            pass
    return someday_project_ids, heading_to_project


def _is_in_someday_project(todo, someday_project_ids, heading_to_project):
    """Check if a todo belongs to a Someday project, directly or via heading."""
    if todo.get('project') in someday_project_ids:
        return True
    if not todo.get('project') and todo.get('heading'):
        return todo['heading'] in heading_to_project
    return False


def _today_fallback():
    """Re-implementation of ``things.today()`` with a None-safe sort key.

    Workaround for an upstream things-py bug (see things-mcp #43): the
    library's ``today()`` aggregates three task sets and sorts the union
    on ``(today_index, start_date)``. The "unconfirmed overdue" branch
    selects tasks via ``start_date=False`` — i.e. tasks with a deadline
    today but no start date — so ``start_date`` is None for those rows.
    Mixed with the other two branches (which have string start_dates),
    the tuple comparison crashes with
    ``'<' not supported between instances of 'NoneType' and 'str'``.

    We push None start_dates to the end with a sentinel string.
    """
    regular = things.tasks(
        start_date=True, start="Anytime", index="todayIndex"
    ) or []
    unconfirmed_scheduled = things.tasks(
        start_date="past", start="Someday", index="todayIndex"
    ) or []
    unconfirmed_overdue = things.tasks(
        start_date=False, deadline="past", deadline_suppressed=False
    ) or []
    result = [*regular, *unconfirmed_scheduled, *unconfirmed_overdue]
    result.sort(key=_today_sort_key)
    return result


def _today_sort_key(todo):
    """things.today()'s own sort key, made None-safe (see _today_fallback)."""
    return (
        todo["today_index"] if todo.get("today_index") is not None else 0,
        todo["start_date"] if todo.get("start_date") is not None else "9999-99-99",
    )


def _deadline_only_upcoming(after):
    """Tasks the Upcoming list shows on their deadline, having no start date.

    things.upcoming() is tasks(start_date="future"), so a task with a deadline
    and no start date never matches it -- 22 rows missing on a real database,
    including whole projects. The app treats such a task as though it were
    scheduled on its deadline, which is the entire rule: it sorts among the
    dated rows by todayIndex like anything else, rather than being grouped at
    either end of the day.

    The deadline is NOT copied into start_date. The task genuinely has no start
    date, and saying otherwise would report a date Things does not hold.
    upcoming_order falls back to the deadline for position, and `deadline_only`
    marks why the row is here.

    Deliberately not passed through filter_someday_project_tasks: a task filed
    in a Someday project still shows here, checked in the app with a task
    created inside one. Someday defers a start; it does not defer a deadline.

    deadline_suppressed=False mirrors things.api.today(), which excludes a
    deadline the user has dismissed. Unverified against the app -- there is no
    suppressed deadline in the database to look at.
    """
    todos = []
    for todo in (things.tasks(start_date=False, deadline=True,
                              deadline_suppressed=False) or []):
        if not todo.get('deadline') or todo['deadline'] <= after:
            continue
        todo = dict(todo)
        todo['deadline_only'] = True
        todos.append(todo)
    return todos


# Helper function to filter out tasks from Someday projects
def filter_someday_project_tasks(todos):
    """Filter out tasks that belong to Someday projects.

    This matches Things UI behavior where tasks from Someday projects
    don't appear in Today, Upcoming, or Anytime views. Handles both
    direct project membership and tasks under headings in Someday projects.

    Args:
        todos: List of todo dictionaries

    Returns:
        Filtered list excluding tasks from Someday projects
    """
    someday_project_ids, heading_to_project = _get_someday_context()
    if not someday_project_ids:
        return todos
    return [todo for todo in todos if not _is_in_someday_project(todo, someday_project_ids, heading_to_project)]


# Pagination helpers
def _validate_pagination(limit, offset):
    """Return an error string if limit/offset are invalid, else None."""
    if limit is not None and limit <= 0:
        return "Error: limit must be a positive integer"
    if offset < 0:
        return "Error: offset must be zero or a positive integer"
    return None


def _select_page(items, limit, offset):
    """The rows a limit/offset selects, and the total they were selected from."""
    items = items or []
    total = len(items)
    if offset >= total:
        return [], total
    end = total if limit is None else offset + limit
    return items[offset:end], total


def _shape_page(page, formatter):
    """Give the rows on this page the shape format_todo actually reads.

    Two corrections, both only when format_todo is the formatter, because it is
    what decides which nested data gets rendered:

    * Drop a project's contained items. format_todo never renders them, so they
      are bytes nothing will read -- 507KB of the 719KB get_anytime returned,
      and 28.6KB of a 32.4KB five-result search. (format_project does render
      them, and reaches here wrapped in a lambda, so it is unaffected.)

    * Fill in a to-do's checklist, which format_todo does render. The list
      tools ask things.py for tasks without include_items, since that flag also
      walks every project it returns down through its headings into their
      to-dos -- the very data stripped above. The walk is not cheap: it made
      get_logbook hydrate all 36,301 completed tasks to display 50, 12.1s of
      its 13.8s. Without the flag things.py reports `checklist` as a bool, so
      the rows that have one can still be filled in for this page alone.
    """
    if formatter is not format_todo:
        return page
    # Which area each row falls under, including the one inherited from its
    # project. Only 13% of to-dos carry an area of their own; 98% fall under
    # one. Resolved for the page, so the maps are built at most once per call.
    page = annotate_areas(page)
    shaped = []
    database = None
    for item in page:
        if not isinstance(item, dict):
            shaped.append(item)
            continue
        if item.get('type') == 'project':
            shaped.append({k: v for k, v in item.items() if k != 'items'})
            continue
        if item.get('checklist') is not True:
            shaped.append(item)
            continue
        if database is None:
            try:
                database = Database()
            except Exception:
                logger.warning("Could not open the Things database for checklists",
                               exc_info=True)
                return shaped + list(page[len(shaped):])
        item = dict(item)
        try:
            item['checklist'] = database.get_checklist_items(item['uuid'])
        except Exception:
            del item['checklist']
        shaped.append(item)
    return shaped


def _paginate_format(page, total, formatter, limit, offset, empty_msg, separator="\n\n---\n\n"):
    """Render an already-selected page.

    When limit is None and offset is 0, output is byte-identical to the
    pre-pagination behavior (no header). Otherwise a "Showing X-Y of Z
    items" header is prepended so the caller knows there is more to fetch.
    """
    if total == 0:
        return empty_msg
    if offset >= total:
        return f"Showing 0 of {total} items (offset {offset} is past the end)"
    # The header says what was held back, so it is only worth saying when
    # something was. Since limit now defaults to 50 rather than None, testing
    # the limit itself would stamp "Showing 1-15 of 15 items" on every complete
    # answer -- noise, and it reads as though there were more.
    if offset == 0 and len(page) == total:
        return separator.join(formatter(i) for i in page)
    header = f"Showing {offset + 1}-{offset + len(page)} of {total} items\n\n"
    return header + separator.join(formatter(i) for i in page)


def _paginate_result(items, formatter, limit, offset, empty_msg, separator="\n\n---\n\n"):
    """Like _paginate_format, but returns a FastMCP ToolResult that carries
    BOTH the human-readable text (channel 1) AND JSON-safe structured data
    (channel 2) under structured_content.

    This is the pattern for opting a tool into structured output on FastMCP
    3.x while preserving the nicely formatted text. The page is selected and
    shaped once and both channels are built from it, so the text can never
    describe something the structured data does not contain.
    """
    page, total = _select_page(items, limit, offset)
    page = _shape_page(page, formatter)
    text = _paginate_format(page, total, formatter, limit, offset, empty_msg, separator)
    # things.py dicts contain datetime.date objects, which aren't JSON
    # serializable, so coerce the payload to JSON-safe primitives.
    safe_items = json.loads(json.dumps(page, default=str))
    structured = {
        "items": safe_items,
        "count": len(safe_items),
        "total": total,
        "offset": offset,
        "limit": limit,
    }
    return ToolResult(content=text, structured_content=structured)


def _error_result(msg):
    """ToolResult for an error / early-return path: human-readable text plus a
    structured {"error": msg} so structured-output clients see it too."""
    return ToolResult(content=msg, structured_content={"error": msg})


# List view tools
@mcp.tool
async def get_inbox(limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get todos from the Inbox -- captured but not yet organized

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    todos = things.inbox()
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

@mcp.tool
async def get_today(limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get todos scheduled for today, plus anything overdue

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    try:
        todos = things.today()
    except TypeError:
        todos = _today_fallback()
    todos = list(todos or [])
    # things.py's Today prediction leaves repeating tasks out by its own
    # admission. A repeater whose next occurrence has arrived belongs in Today
    # but has no row yet -- Things only materializes one when the app next
    # opens -- so project it, alongside the other predictions today() makes.
    today_iso = datetime.now().date().isoformat()
    due = [t for t in next_occurrences() if t['start_date'] <= today_iso]
    if due:
        todos = sorted(todos + due, key=_today_sort_key)
    # Filter out tasks from Someday projects, then paginate
    todos = filter_someday_project_tasks(todos)
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

@mcp.tool
async def get_upcoming(within_days: int | None = None, limit: int = 50,
                       offset: int = 0) -> ToolResult:
    """Get upcoming todos, earliest first

    Includes repeating tasks on their next occurrence and tasks that have only
    a deadline, both of which the Things app shows here. Every todo carries its
    full notes and tags, so a list can be reasoned about without a second pass.

    Args:
        within_days: Only items scheduled within this many days from today,
            for "what is on my list this week". Default: everything ahead.
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    if within_days is not None and within_days < 0:
        return _error_result("Error: within_days must be zero or a positive integer")
    # From things.py 1.1.0, upcoming() also returns each repeating template with
    # a future next instance -- the only rows that carry next_instance_start_date.
    # next_occurrences() below already adds those, so keeping them would list
    # every repeating task twice.
    todos = [t for t in (things.upcoming() or [])
             if not t.get('next_instance_start_date')]
    # A repeating task's future occurrence is not a row with a start date, so
    # none of them are in there -- on a real database that hid 68 of the 107
    # rows the app shows.
    today_iso = datetime.now().date().isoformat()
    todos += [t for t in next_occurrences() if t['start_date'] > today_iso]
    # Filter out tasks from Someday projects, then paginate
    todos = filter_someday_project_tasks(todos)
    # A deadline with no start date is the third thing things.upcoming() misses,
    # and it is added after the filter on purpose -- see _deadline_only_upcoming.
    todos += _deadline_only_upcoming(today_iso)
    # Every item here is scheduled, so this is purely a sort by date. things.py
    # orders by index, which put December 2026 ahead of August 2026. Upcoming
    # sorts flatter than display_order does -- see upcoming_order.
    todos = upcoming_order(todos)
    if within_days is not None:
        # Dates are 'YYYY-MM-DD' strings, so this compares lexicographically.
        cutoff = (datetime.now().date() + timedelta(days=within_days)).isoformat()
        todos = [t for t in todos
                 if (t.get('start_date') or t.get('deadline') or '') <= cutoff]
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

@mcp.tool
async def get_anytime(limit: int = 50, offset: int = 0) -> ToolResult:
    """Get todos from the Anytime list -- no date, available to do now

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    todos = things.anytime()
    # things.anytime() is tasks(start="Anytime") with no type filter, so it also
    # returns every heading in an Anytime project -- 50 of them on a real
    # database. A heading is project structure, not something you can do, and
    # the app's Anytime list shows none. get_someday and get_upcoming need no
    # such filter, since a heading is never Someday or scheduled.
    todos = [t for t in (todos or []) if t.get('type') != 'heading']
    # Filter out tasks from Someday projects, then paginate
    todos = filter_someday_project_tasks(todos)
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

@mcp.tool
async def get_someday(limit: int = 50, offset: int = 0) -> ToolResult:
    """Get todos from the Someday list, including tasks in Someday projects

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    todos = things.someday()
    if todos is None:
        todos = []
    # Also include tasks that have start="Anytime" but belong to a Someday project
    # (directly or via a heading), since Things.py doesn't inherit project Someday status
    someday_project_ids, heading_to_project = _get_someday_context()
    if someday_project_ids:
        anytime_todos = things.anytime() or []
        existing_uuids = {t['uuid'] for t in todos}
        for todo in anytime_todos:
            if _is_in_someday_project(todo, someday_project_ids, heading_to_project) and todo['uuid'] not in existing_uuids:
                todos.append(todo)
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

_LOGBOOK_PERIOD_RE = re.compile(r'(\d+)([dwmy])')
_LOGBOOK_PERIOD_DAYS = {'d': 1, 'w': 7, 'm': 30, 'y': 365}


def _parse_logbook_period(period: str):
    """Return a timedelta for strings like '7d', '2w', '3m', '1y', or None."""
    match = _LOGBOOK_PERIOD_RE.fullmatch(period.strip().lower())
    if not match:
        return None
    return timedelta(days=int(match.group(1)) * _LOGBOOK_PERIOD_DAYS[match.group(2)])


def _item_datetime(todo, key):
    """Parse a todo's local-time date field (e.g. 'stop_date', 'created') into a
    naive datetime, or None if absent/unparseable."""
    value = todo.get(key)
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace(' ', 'T'))
    except ValueError:
        return None


def _completed_within(todos, delta):
    """Todos whose stop_date falls within delta of now, newest stop first."""
    cutoff = datetime.now() - delta
    in_window = []
    for todo in todos or []:
        stopped = _stop_datetime(todo)
        if stopped is not None and stopped >= cutoff:
            in_window.append((stopped, todo))
    in_window.sort(key=lambda pair: pair[0], reverse=True)
    return [t for _, t in in_window]


def _stop_datetime(todo):
    """Parse a todo's stop_date into a naive datetime, or None if absent/unparseable."""
    return _item_datetime(todo, 'stop_date')


@mcp.tool
async def get_logbook(period: str = "7d", area: str | None = None,
                      limit: int = 50, offset: int = 0,
                      project_uuid: str | None = None) -> ToolResult:
    """Get completed and canceled todos from the Logbook, defaults to the last 7 days

    Filtered on when each item was completed or canceled rather than created,
    so a task made long ago and finished this week is included.

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        period: Time period to look back (e.g., '3d', '1w', '2m', '1y'). Defaults to '7d'
        area: Only items under this area UUID, counting the area inherited
            from an item's project -- which is where most items get theirs.
            "What did I finish in Health this week" is
            get_logbook(area=<uuid>, period='7d').
        limit: Maximum number of entries to return. Defaults to 50
        offset: Number of entries to skip from the start (default: 0)
        project_uuid: Optional UUID of a project to filter by; includes items
            under the project's headings
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    # things.last(period, status='completed') filters on creationDate, not
    # stopDate — so tasks created before the window but completed inside it
    # are invisible (which is most tasks in real use). Fetch all logged
    # tasks and filter on stop_date in Python. The Logbook holds both
    # completed and canceled tasks, so query both statuses.
    delta = _parse_logbook_period(period)
    if delta is None:
        return _error_result(
            f"Invalid period {period!r}. Use a number followed by d/w/m/y, "
            "e.g. '7d', '2w', '3m', '1y'."
        )

    logged = []
    for status in ('completed', 'canceled'):
        logged.extend(things.tasks(status=status, project=project_uuid) or [])
    todos = _completed_within(logged, delta)
    if area:
        todos = [t for t in annotate_areas(todos)
                 if t.get('effective_area') == area]

    return _paginate_result(todos, format_todo, limit, offset, "No items found")

@mcp.tool
async def get_trash(limit: int = 50, offset: int = 0) -> ToolResult:
    """Get todos and projects in the Trash

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    todos = things.trash()
    return _paginate_result(todos, format_todo, limit, offset, "No items found")

# Basic operations
@mcp.tool
async def get_todos(project_uuid: str | None = None, heading_uuid: str | None = None,
                    area_uuid: str | None = None, include_items: bool = True,
                    limit: int = 50, offset: int = 0) -> ToolResult:
    """Get todos from Things, optionally filtered by project, heading, or area

    Returns both human-readable text and structured JSON (the raw todo dicts
    plus pagination metadata) so MCP clients can consume either form. Every
    todo carries its full notes, tags, deadline and checklist, which is what
    makes it possible to reason about priority across a list.

    When project_uuid is given, todos come back in the order the Things UI
    displays them: grouped by heading, and within each heading Anytime items in
    their manual order, then scheduled items by date, then Someday items in
    their manual order.

    Args:
        project_uuid: Optional UUID of a project. Returns everything in it,
            including todos filed under its headings.
        heading_uuid: Optional UUID of a heading, for the todos under one
            section of a project -- "the bugs in Gravehoard". Get the UUID from
            get_headings(project_uuid=...) or get_item on the project.
        area_uuid: Optional UUID of an area. Matches on the area a todo falls
            under rather than the one it is filed in, so this includes todos
            inside that area's projects -- which is nearly all of them. A todo
            rarely carries an area of its own. See effective_area.
        include_items: Include checklist items
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    if project_uuid:
        project = things.get(project_uuid)
        if not isinstance(project, dict) or project.get('type') != 'project':
            return _error_result(f"Error: Invalid project UUID '{project_uuid}'")
    if heading_uuid:
        heading = things.get(heading_uuid)
        if not isinstance(heading, dict) or heading.get('type') != 'heading':
            return _error_result(f"Error: Invalid heading UUID '{heading_uuid}'")

    if heading_uuid:
        todos = things.tasks(type='to-do', heading=heading_uuid, start=None,
                             include_items=include_items)
    else:
        todos = things.todos(project=project_uuid, start=None, include_items=include_items)

    if area_uuid:
        # Resolved rather than matched on TASK.area: filtering on the column
        # alone answered "show me work tasks" with 4 rows where 185 qualify.
        todos = [t for t in annotate_areas(todos or [])
                 if t.get('effective_area') == area_uuid]
    # things.py orders by TASK.index alone, which is neither the heading grouping
    # nor the scheduling grouping Things displays.
    if project_uuid:
        todos = _project_display_order(
            todos or [],
            things.tasks(type="heading", project=project_uuid) or [],
        )
    else:
        # Across every project there is no heading structure to rebuild -- an
        # index is only meaningful within its own heading -- but the three
        # scheduling groups still apply.
        todos = display_order(todos or [])
    return _paginate_result(todos, format_todo, limit, offset, "No todos found")

@mcp.tool
async def get_item(id: str, include_items: bool = True) -> ToolResult:
    """Get a single item by its ID: a todo, project, area, heading, or tag

    The read counterpart to the create tools, which return the new item's ID.
    Without this you can make something and then only act on it through write
    tools, or go hunting for it by title.

    A to-do comes back complete, checklist included. A project, area, heading
    or tag comes back with its own notes and a list of what it holds by title
    only -- for the to-dos inside one, with their notes and tags, use
    get_todos(project_uuid=...), (heading_uuid=...) or (area_uuid=...).

    Args:
        id: UUID of the item
        include_items: Include contained items -- a todo's checklist, a
            project's todos, an area's projects, a tag's tagged items
    """
    item = things.get(id)
    if not isinstance(item, dict):
        return _error_result(f"Error: No item found with ID '{id}'")

    # Only a to-do needs things.get to fetch its nested content -- the checklist,
    # which format_todo renders. Every other formatter queries its own contents:
    # format_area calls things.projects/things.todos, format_project and
    # format_heading call things.todos. Asking things.get for an area's items
    # therefore serializes every project and to-do it holds into
    # structured_content for nothing -- measured at 213KB against a 134-byte
    # area, which overran the response limit outright.
    if include_items and item.get('type') == 'to-do':
        full = things.get(id, include_items=True)
        if isinstance(full, dict):
            item = full
    elif item.get('type') in ('project', 'heading'):
        # things.get routes a uuid to get_task_by_uuid, which forces
        # include_items -- so a project arrives with every to-do and heading it
        # holds, 90.8KB of the 91.6KB Gravehoard returned. format_project and
        # format_heading query their own contents and render titles, so nothing
        # reads those dicts. Full child data is what get_todos is for.
        item = {k: v for k, v in item.items() if k != 'items'}

    formatters = {
        'to-do': lambda i: format_todo(i),
        'project': lambda i: format_project(i, include_items),
        'area': lambda i: format_area(i, include_items),
        'heading': lambda i: format_heading(i, include_items),
        'tag': lambda i: format_tag(i, include_items),
    }
    formatter = formatters.get(item.get('type', ''), format_todo)
    # One item, so the pagination envelope collapses to {items: [item],
    # count: 1, ...}. Reused anyway to keep the structured shape identical to
    # every other read tool.
    return _paginate_result([item], formatter, None, 0, "No item found")

@mcp.tool
async def get_projects(include_items: bool = False, limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get all projects, across every area

    A project's own notes are included -- often where the context describing
    what the project is for lives. include_items lists the titles of the
    to-dos inside; get_todos(project_uuid=...) returns them in full.

    Args:
        include_items: Include tasks within projects
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    projects = things.projects()
    return _paginate_result(
        projects, lambda p: format_project(p, include_items),
        limit, offset, "No projects found"
    )

@mcp.tool
async def get_areas(include_items: bool = False, limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get all areas, the top level of the hierarchy

    include_items lists what each area holds by title. To get the to-dos under
    an area -- including those inside its projects, which is nearly all of
    them -- use get_todos(area_uuid=...).

    Args:
        include_items: Include projects and tasks within areas
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    areas = things.areas()
    return _paginate_result(
        areas, lambda a: format_area(a, include_items),
        limit, offset, "No areas found"
    )

# Tag operations
@mcp.tool
async def get_tags(include_items: bool = False, limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get all tags

    Args:
        include_items: Include items tagged with each tag
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    tags = things.tags()
    return _paginate_result(
        tags, lambda t: format_tag(t, include_items),
        limit, offset, "No tags found"
    )

@mcp.tool
async def get_tagged_items(tag: str, limit: int = 50, offset: int = 0) -> ToolResult:
    """Get items carrying a tag, across every area and project

    Tags cut across the hierarchy, so this reaches items a list or area view
    would not group together.

    Args:
        tag: Tag title to filter by
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    todos = things.todos(tag=tag)
    return _paginate_result(todos, format_todo, limit, offset, f"No items found with tag '{tag}'")

@mcp.tool
async def get_counts() -> ToolResult:
    """How much is in each list, area and project, without fetching any of it

    Reach for this before a broad read. The list tools return at most 50 rows
    by default, so knowing a count first is the difference between narrowing
    deliberately and taking an arbitrary slice: 🌍 Travel at 34 comes back
    whole, 🧑🏻‍💻 Fast Wombat at 183 does not.

    Area counts use the area an item falls under, inherited from its project
    when it has none of its own -- the same resolution get_todos(area_uuid=...)
    filters on, so a count here is the number that call returns. Every count
    comes from the tool that would answer it, so none of them can drift.

    UUIDs are included, so this also serves as the way to find the id of an
    area or project by name.

    Counts per tag are a separate question; get_tag_usage answers that.
    """
    lists = {}
    for name, tool in (
        ("inbox", get_inbox), ("today", get_today), ("anytime", get_anytime),
        ("upcoming", get_upcoming), ("someday", get_someday),
        ("deadlines", get_deadlines), ("trash", get_trash), ("all_todos", get_todos),
    ):
        try:
            result = await tool(limit=1)
            assert result.structured_content is not None
            lists[name] = result.structured_content.get("total", 0)
        except Exception:
            logger.warning("Could not count %s", name, exc_info=True)
            lists[name] = None

    projects_to_area, headings_to_project, area_titles = parent_lookup()
    todos = things.tasks(status="incomplete", type="to-do") or []
    by_area = Counter(effective_area(t, projects_to_area, headings_to_project)
                      for t in todos)
    by_project = Counter(effective_project(t, headings_to_project) for t in todos)

    project_rows = things.projects() or []
    areas = sorted(
        ({"uuid": uuid, "title": title, "todos": by_area.get(uuid, 0),
          "projects": sum(1 for p in project_rows if p.get("area") == uuid)}
         for uuid, title in area_titles.items()),
        key=lambda a: -a["todos"],
    )
    projects = sorted(
        ({"uuid": p["uuid"], "title": p["title"],
          "todos": by_project.get(p["uuid"], 0),
          "area_title": p.get("area_title")}
         for p in project_rows),
        key=lambda p: -p["todos"],
    )

    text = ["Lists:"]
    text += [f"  {name:<12} {count}" for name, count in lists.items()]
    text.append("")
    text.append("Areas (counting todos inside their projects):")
    text += [
        f"  {a['title']}  {a['todos']} todos, {a['projects']} "
        f"project{'' if a['projects'] == 1 else 's'}  [{a['uuid']}]"
        for a in areas
    ]
    text.append("")
    text.append("Projects:")
    text += [f"  {p['title']}  {p['todos']}  [{p['uuid']}]" for p in projects]
    text.append("")
    text.append(f"Todos under no area at all: {by_area.get(None, 0)}")

    return ToolResult(
        content="\n".join(text),
        structured_content={
            "lists": lists,
            "areas": areas,
            "projects": projects,
            "unassigned_todos": by_area.get(None, 0),
        },
    )


@mcp.tool
async def get_tag_usage(only_unused: bool = False) -> str:
    """Report how many items use each tag, sorted by usage (highest first).

    Useful for cleaning up tags that accumulate over time. Identify
    rarely-used or unused tags first; then either remove them from any
    remaining items (via update_todo's tags parameter) or delete the
    tag manually in Things — the URL scheme does not support tag
    deletion or renaming.

    Args:
        only_unused: If true, return only tags with zero items.
    """
    tags = things.tags()
    if not tags:
        return "No tags found"

    rows = []
    for tag in tags:
        title = tag['title']
        open_count = len(things.todos(tag=title) or [])
        all_count = len(things.tasks(tag=title, status=None) or [])
        rows.append((title, open_count, all_count))

    if only_unused:
        rows = [r for r in rows if r[2] == 0]
        if not rows:
            return "No unused tags"
        rows.sort(key=lambda r: r[0].lower())
    else:
        rows.sort(key=lambda r: (-r[2], r[0].lower()))

    return "\n".join(f"{name}: {open_c} open, {all_c} total" for name, open_c, all_c in rows)

@mcp.tool
async def get_headings(project_uuid: str | None = None, limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get headings, the sections that group to-dos inside a project

    Returns each heading's UUID, which get_todos(heading_uuid=...) takes to
    fetch just that section -- "the bugs in Gravehoard" -- with the full notes
    and tags of every to-do under it.

    Args:
        project_uuid: Optional UUID of a specific project to get headings from
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    if project_uuid:
        project = things.get(project_uuid)
        if not isinstance(project, dict) or project.get('type') != 'project':
            return _error_result(f"Error: Invalid project UUID '{project_uuid}'")
        headings = things.tasks(type='heading', project=project_uuid)
    else:
        headings = things.tasks(type='heading')

    return _paginate_result(headings, format_heading, limit, offset, "No headings found")

# Search operations
#
# things.search() is one LIKE '%query%' over title, notes and the parent AREA's
# title. Three consequences: "dentist call" finds nothing when the task is "Call
# dentist", results arrive in database order with no notion of a better match,
# and searching an area's name returns every task in that area.
#
# All three are fixed locally, with no new dependency. The query is tokenized;
# the longest token -- usually the most selective -- still goes to SQL so the
# scan stays in the database, and the rest are matched in Python over that
# candidate set. Matching is against title and notes only, which is what removes
# the area flood: an item whose only connection to the query is its area no
# longer matches. Search by area with search_advanced(area=...).

_SEARCH_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def _search_tokens(query):
    """Split a query into tokens, or [] if there is nothing to match.

    Case is preserved: SQLite's LIKE is case-insensitive for ASCII only, so the
    token handed to SQL should be the one the user typed.
    """
    tokens = _SEARCH_TOKEN.findall(query)
    if tokens:
        return tokens
    # A query of pure punctuation still deserves a literal substring attempt.
    stripped = query.strip()
    return [stripped] if stripped else []


def _token_score(text, token):
    """How well `token` matches `text`: 3 whole word, 2 prefix, 1 mid-word, 0 absent.

    Scores the best occurrence, so "call" ranks a task titled "Call dentist"
    above one titled "Recalled items".
    """
    if not text:
        return 0
    text = text.lower()
    best = 0
    start = text.find(token)
    while start != -1:
        end = start + len(token)
        at_start = start == 0 or not text[start - 1].isalnum()
        at_end = end == len(text) or not text[end].isalnum()
        best = max(best, 3 if at_start and at_end else 2 if at_start else 1)
        if best == 3:
            break
        start = text.find(token, start + 1)
    return best


def _rank_search_results(query, items):
    """Keep the items matching every token in title or notes, best match first.

    Every token must appear somewhere, which is what makes word order irrelevant.
    Title matches outweigh notes matches, and a contiguous hit on the whole
    query outranks a scattered one -- so searching "dentist call" puts "Call
    dentist" above a task whose notes happen to mention both words.
    """
    tokens = [token.lower() for token in _search_tokens(query)]
    if not tokens:
        return []

    phrase = query.strip().lower()
    scored = []
    for item in items or []:
        title = item.get('title') or ''
        notes = item.get('notes') or ''
        score = 0
        for token in tokens:
            in_title = _token_score(title, token)
            in_notes = _token_score(notes, token)
            if not in_title and not in_notes:
                break
            score += in_title * 4 + in_notes
        else:
            if len(tokens) > 1:
                score += _token_score(title, phrase) * 10 + _token_score(notes, phrase) * 3
            scored.append((score, item))

    # Stable sort, so equally scored items keep the order things.py returned.
    scored.sort(key=lambda pair: -pair[0])
    return [item for _score, item in scored]


@mcp.tool
async def search_todos(query: str, limit: int = 50, offset: int = 0) -> ToolResult:
    """Search todos by title or notes

    Multi-term queries match in any order -- "dentist call" finds "Call dentist"
    -- and results are ranked, with whole-word title matches first. Every term
    must appear in the title or the notes. An item is not matched by the name of
    its area; use search_advanced(area=...) for that.

    Args:
        query: Search term to look for in todo titles and notes
        limit: Maximum number of items to return (default: 50). Results are
            ranked, so the default is the 50 best matches; raise it for more.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)

    tokens = _search_tokens(query)
    if not tokens:
        return _error_result("Error: query must contain at least one character to search for")

    # Narrow in SQL with the longest token, then apply the rest in Python. One
    # database scan either way, and for a single-token query this is the same
    # query things.search() ran before.
    candidates = things.search(max(tokens, key=len))
    todos = _rank_search_results(query, candidates)
    return _paginate_result(todos, format_todo, limit, offset, f"No todos found matching '{query}'")

@mcp.tool
async def search_advanced(
    status: str | None = None,
    start_date: str | None = None,
    stop_date: str | None = None,
    deadline: str | None = None,
    tag: str | None = None,
    area: str | None = None,
    project: str | None = None,
    type: str | None = None,
    last: str | None = None,
    completed_since: str | None = None,
    limit: int = 50,
    offset: int = 0
) -> ToolResult:
    """Find to-dos by field rather than by text: area, tag, dates, status

    The filter counterpart to search_todos, which matches words. Combine
    filters to narrow: everything tagged Waiting in one area, everything with
    a deadline this month, everything created last week, everything finished
    in an area in the last two weeks.

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        status: Filter by todo status (incomplete, completed, canceled)
        start_date: Filter by start date (YYYY-MM-DD)
        stop_date: Filter by completion/cancellation date (YYYY-MM-DD with optional
            operator, e.g. '>=2024-01-01', or 'past'/'future')
        deadline: Filter by deadline (YYYY-MM-DD)
        tag: Filter by tag
        area: Filter by area UUID. Matches on the area an item falls under
            rather than the one it is filed in, so it includes items inside
            that area's projects -- which is nearly all of them, since a to-do
            rarely carries an area of its own. See effective_area.
        project: Filter by project UUID (includes items under the project's headings)
        type: Filter by item type (to-do, project, heading)
        last: Filter by creation date (e.g., '3d' for last 3 days, '1w' for last week, '1y' for last year).
            Not completion date -- status='completed' with last='1w' is
            items created last week. Use completed_since for that.
        completed_since: Filter by completion date (e.g., '7d', '2w', '3m').
            Results sort newest-completed first. Implies status='completed'
            unless status='canceled' is given, which filters on when items
            were canceled instead.
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    completed_delta = None
    if completed_since:
        completed_delta = _parse_logbook_period(completed_since)
        if completed_delta is None:
            return _error_result(
                f"Invalid completed_since {completed_since!r}. Use a number followed "
                "by d/w/m/y, e.g. '7d', '2w', '3m', '1y'."
            )
        if status == 'incomplete':
            return _error_result(
                "Error: completed_since cannot be combined with status='incomplete'"
            )
        # things.py defaults to incomplete items, none of which have a stop date.
        status = status or 'completed'
    search_params = {}
    if status:
        search_params["status"] = status
    if start_date:
        search_params["start_date"] = start_date
    if stop_date:
        search_params["stop_date"] = stop_date
    if deadline:
        search_params["deadline"] = deadline
    if tag:
        search_params["tag"] = tag
    if project:
        search_params["project"] = project
    if last:
        search_params["last"] = last

    if type:
        # Use things.tasks() when type is specified since things.todos()
        # hardcodes type="to-do"
        todos = things.tasks(type=type, **search_params)
    else:
        todos = things.todos(**search_params)

    if completed_delta is not None:
        todos = _completed_within(todos, completed_delta)
    if area:
        # Resolved rather than passed to things.py as a TASK.area filter, which
        # only matches items filed directly in the area: on a real database
        # that answered "work tasks" with 4 rows where 185 qualify.
        todos = [t for t in annotate_areas(todos or [])
                 if t.get('effective_area') == area]
    return _paginate_result(todos, format_todo, limit, offset, "No matching todos found")

# Recent items
@mcp.tool
async def get_recent(period: str, limit: int = 50, offset: int = 0) -> ToolResult:
    """Get open (incomplete) items created within a rolling time window, newest first

    Filters on creation date, not on when anything was done or scheduled.

    A project appears as one row without the to-dos inside it; use
    get_todos(project_uuid=...) for those.

    Args:
        period: How far back from now to look (e.g., '1d' = the last 24 hours,
            '1w', '2m', '1y')
        limit: Maximum number of items to return (default: 50). Raise it
            when a question needs the whole list weighed rather than a
            sample -- the text says how many were held back.
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    delta = _parse_logbook_period(period)
    if delta is None:
        return _error_result(
            f"Invalid period {period!r}. Use a number followed by d/w/m/y, "
            "e.g. '1d', '2w', '3m', '1y'."
        )
    # things.last() compares the local-time creation date against SQLite's
    # UTC 'now', so its window is skewed by the UTC offset (west of UTC, '1d'
    # misses items from earlier in the day). It also rejects months. Over-fetch
    # by a day and filter on 'created' (local time) in Python.
    todos = things.last(f"{delta.days + 1}d") or []
    cutoff = datetime.now() - delta
    todos = [t for t in todos
             if (created := _item_datetime(t, 'created')) is not None and created >= cutoff]
    return _paginate_result(todos, format_todo, limit, offset, f"No items found in the last {period}")

@mcp.tool
async def get_deadlines(within_days: int | None = None, area_uuid: str | None = None,
                        limit: int | None = None, offset: int = 0) -> ToolResult:
    """Get incomplete items that have a deadline, earliest first

    Answers "what is due, what is overdue" without pulling a list and filtering
    client-side. Overdue items sort to the front, since they have the earliest
    deadlines. Includes projects as well as todos.

    With within_days and area_uuid together this answers "what work is due this
    week" in one call, which is otherwise a whole area pulled and filtered by
    hand.

    Args:
        within_days: Only items due within this many days from today. Overdue
            items are always included. Default: every deadline.
        area_uuid: Only items under this area, counting the area inherited
            from an item's project -- which is where most items get theirs.
        limit: Maximum number of items to return (default: all)
        offset: Number of items to skip from the start (default: 0)
    """
    err = _validate_pagination(limit, offset)
    if err:
        return _error_result(err)
    if within_days is not None and within_days < 0:
        return _error_result("Error: within_days must be zero or a positive integer")

    todos = things.deadlines() or []
    if area_uuid:
        todos = [t for t in annotate_areas(todos)
                 if t.get('effective_area') == area_uuid]
    if within_days is not None:
        # Deadlines are 'YYYY-MM-DD' strings, so this compares lexicographically.
        cutoff = (datetime.now().date() + timedelta(days=within_days)).isoformat()
        todos = [t for t in todos if t.get('deadline') and t['deadline'] <= cutoff]
    # include_items is here for a to-do's checklist, which format_todo renders.
    # It also hangs every child off a project that has a deadline, and those
    # children are not themselves due -- a project's own to-dos with deadlines
    # already appear in this list in their own right. _paginate_result drops
    # them, along with every other format_todo list.
    return _paginate_result(todos, format_todo, limit, offset, "No deadlines found")

# --- Creation and ID confirmation -------------------------------------------
#
# The Things URL scheme accepts no caller-supplied ID and returns nothing, so a
# create cannot report the new item's ID synchronously. These helpers dispatch,
# then watch the database until the new rows appear.
#
# Matching is by identity, not by timestamp: the UUIDs of any existing items with
# the same titles are recorded first, and only UUIDs that were not present before
# are considered new. The `created` column has one-second resolution, which is too
# coarse for a write that lands in roughly half that time.
#
# One case this cannot distinguish: a repeating task materializes its next
# occurrence as a genuinely new row, so an occurrence appearing in the same
# instant as a create with an identical title could be picked up instead. It
# would take a title collision inside a half-second window, and the cost is a
# wrong ID rather than a wrong write, so it is left unhandled.

# Confirming a create costs roughly half a second. That is worth it to get a
# usable ID back, but a deployment that never needs IDs can set this to 0 and
# restore the previous fire-and-forget behavior for every create.
DEFAULT_CREATE_WAIT_MS = int(os.environ.get("THINGS_MCP_CREATE_WAIT_MS", "1500"))
MAX_CREATE_WAIT_MS = 30000

# snake_case tool arguments to the hyphenated names the URL scheme expects.
_TODO_ATTRS = {
    "notes": "notes",
    "when": "when",
    "deadline": "deadline",
    "tags": "tags",
    "checklist_items": "checklist-items",
    "list_id": "list-id",
    "list_title": "list",
    "heading": "heading",
    "heading_id": "heading-id",
}

# What a to-do nested inside a project create may carry.
_NESTED_TODO_ATTRS = {
    k: v for k, v in _TODO_ATTRS.items()
    if k in ("notes", "when", "deadline", "tags", "checklist_items")
}


def _checklist_objects(titles):
    """Checklist titles in the shape the things:///json command wants.

    Given plain strings instead, Things rejects the entire payload -- with a
    modal error dialog when the payload is a project -- and creates nothing.
    """
    return [{"type": "checklist-item", "attributes": {"title": t}} for t in titles]
_POLL_INITIAL_SECONDS = 0.05
_POLL_MAX_SECONDS = 0.2


def _validate_wait_ms(wait_ms):
    """Return an error string if wait_ms is unusable, else None."""
    if wait_ms is None:
        return None
    if not isinstance(wait_ms, int) or isinstance(wait_ms, bool):
        return "wait_ms must be an integer number of milliseconds"
    if wait_ms < 0:
        return "wait_ms must be 0 or greater"
    if wait_ms > MAX_CREATE_WAIT_MS:
        return f"wait_ms must be {MAX_CREATE_WAIT_MS} or less"
    return None


# Candidates are limited to items created recently. The window only has to cover
# the moment between dispatch and confirmation, so a day is enormously generous;
# things.py's filter is day-granular, which is why it is not tighter. What matters
# is that the scan is then bounded by how many items were created today rather
# than by the size of the backlog, so it stays fast for someone with thousands of
# open tasks.
_CREATE_LOOKBACK = "1d"


def _tasks_of(kind):
    """Candidate items a create could have produced.

    Restricted to incomplete items created within the lookback window. Both
    filters are correctness-preserving -- a newly created item is always
    incomplete and always recent -- and both matter for speed. Without the status
    filter the query pulls the entire logbook, tens of thousands of rows on a
    mature database, which alone exceeds the confirmation budget.
    """
    return things.tasks(
        type="project" if kind == "project" else "to-do",
        status="incomplete",
        last=_CREATE_LOOKBACK,
    )


def _existing_ids(kind, titles):
    wanted = set(titles)
    return {t["uuid"] for t in _tasks_of(kind) if t.get("title") in wanted}


async def _resolve_created(kind, titles, existing, wait_ms):
    """Wait for newly created items and return their IDs, aligned to `titles`.

    Any position that cannot be resolved within the budget comes back as None,
    which is genuinely ambiguous: the write is dispatched through the URL scheme
    and never acknowledged, so a slow create and a create that never happened are
    indistinguishable from here. Finding the row is the only confirmation there
    is; not finding it confirms nothing either way.
    """
    if wait_ms <= 0:
        return [None] * len(titles)

    needed = Counter(titles)
    deadline = time.monotonic() + wait_ms / 1000
    delay = _POLL_INITIAL_SECONDS
    found = {}

    while True:
        buckets = defaultdict(list)
        for task in _tasks_of(kind):
            title = task.get("title")
            if title in needed and task["uuid"] not in existing:
                buckets[title].append(task)
        # Within a title, order by list position so duplicate titles map to the
        # positions they were requested in.
        found = {
            title: sorted(items, key=lambda t: (t.get("index") is None, t.get("index")))
            for title, items in buckets.items()
        }
        if all(len(found.get(t, [])) >= n for t, n in needed.items()):
            break
        # A scan is not free, so leave room for one before sleeping again.
        if time.monotonic() + delay >= deadline:
            break
        await anyio.sleep(delay)
        delay = min(delay * 1.5, _POLL_MAX_SECONDS)

    remaining = {title: list(items) for title, items in found.items()}
    resolved = []
    for title in titles:
        items = remaining.get(title) or []
        resolved.append(items.pop(0)["uuid"] if items else None)
    return resolved


def _build_project_items(items):
    """Turn the `items` argument into a things:///json items array.

    Returns (payload_items, plan, error). `plan` is the flat sequence of
    (type, title) actually requested, used afterwards to match the created rows
    back to what was asked for.
    """
    payload, plan = [], []
    for position, item in enumerate(items, 1):
        where = f"Item {position}"
        if not isinstance(item, dict):
            return None, None, f"{where} must be an object with a type and a title."

        kind = (item.get("type") or "").strip().lower()
        if kind in ("to-do", "task"):
            kind = "todo"
        if kind not in ("heading", "todo"):
            return None, None, (
                f"{where} has type {item.get('type')!r}; expected 'heading' or 'todo'."
            )

        title = item.get("title")
        if not title:
            return None, None, f"{where} is missing a title."

        if kind == "heading":
            extra = set(item) - {"type", "title"}
            if extra:
                return None, None, (
                    f"{where} is a heading and cannot take {', '.join(sorted(extra))}. "
                    "Headings carry only a title."
                )
            payload.append({"type": "heading", "attributes": {"title": title}})
        else:
            unknown = set(item) - set(_NESTED_TODO_ATTRS) - {"type", "title"}
            if unknown:
                return None, None, (
                    f"{where} has unsupported field(s): {', '.join(sorted(unknown))}."
                )
            attributes = {"title": title}
            for key, attr in _NESTED_TODO_ATTRS.items():
                if item.get(key) is not None:
                    attributes[attr] = item[key]
            if "checklist-items" in attributes:
                attributes["checklist-items"] = _checklist_objects(attributes["checklist-items"])
            payload.append({"type": "to-do", "attributes": attributes})

        plan.append((kind, title))
    return payload, plan, None


def _by_index(rows):
    return sorted(rows, key=lambda r: (r.get("index") is None, r.get("index")))


def _project_display_order(todos, headings):
    """A project's todos in the order the Things UI shows them.

    Two rules compose. A todo's index is relative to its own heading, so sorting
    everything on index together does not reproduce the display order: todos
    placed before any heading come first, then each heading's todos, with the
    headings themselves in index order. Within each of those groups the
    Anytime / scheduled / Someday split applies.
    """
    by_heading = defaultdict(list)
    for todo in todos:
        by_heading[todo.get("heading")].append(todo)

    ordered = display_order(by_heading.pop(None, []))
    for heading in _by_index(headings):
        ordered.extend(display_order(by_heading.pop(heading["uuid"], [])))
    # A todo whose heading did not come back with the project still has to be
    # returned. Listing it last is worse than placing it correctly; dropping it
    # silently would be worse than either.
    for orphaned in by_heading.values():
        ordered.extend(display_order(orphaned))
    return ordered


def _read_project_contents(project_id):
    """Headings and todos inside a project, in the order Things displays them.

    Headings are indexed within the project, but a todo's index is relative to
    its own heading -- the first todo under each heading is index 0. So the
    display order is rebuilt by walking the headings and taking each one's todos,
    rather than by sorting everything on `index` together.
    """
    todos_by_heading = defaultdict(list)
    for todo in things.todos(project=project_id) or []:
        todos_by_heading[todo.get("heading")].append(todo)

    # Todos placed before any heading.
    rows = [("todo", t) for t in _by_index(todos_by_heading.get(None, []))]
    for heading in _by_index(things.tasks(type="heading", project=project_id) or []):
        rows.append(("heading", heading))
        rows.extend(("todo", t) for t in _by_index(todos_by_heading.get(heading["uuid"], [])))
    return rows


async def _await_project_contents(project_id, expected, wait_ms):
    """Wait for a new project's items to be written, then return them.

    The project row appears before its contents do, so reading immediately finds
    a half-built project and leaves most items unresolved.
    """
    if wait_ms <= 0:
        return []
    deadline = time.monotonic() + wait_ms / 1000
    delay = _POLL_INITIAL_SECONDS
    rows = _read_project_contents(project_id)
    while len(rows) < expected and time.monotonic() + delay < deadline:
        await anyio.sleep(delay)
        delay = min(delay * 1.5, _POLL_MAX_SECONDS)
        rows = _read_project_contents(project_id)
    return rows


def _created_result(kind, title, item_id, wait_ms):
    """Human text plus structured content for a single create."""
    if item_id:
        text = f"Created new {kind}: {title} (id: {item_id})"
    elif wait_ms <= 0:
        text = f"Dispatched new {kind}: {title} (not confirmed; wait_ms=0 skips the lookup)"
    else:
        text = (
            f"UNCONFIRMED — dispatched new {kind}: {title}, but no matching item "
            f"appeared within {wait_ms}ms. It was probably created and merely slow, "
            "but it may not exist at all. Do not assert either way. Search for the "
            "title before creating it again, or the user gets a silent duplicate."
        )
    return ToolResult(
        content=text,
        structured_content={
            "id": item_id,
            "id_resolved": item_id is not None,
            "title": title,
        },
    )


# Things URL Scheme tools
@mcp.tool
async def add_todo(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: List[str] | None = None,
    checklist_items: List[str] | None = None,
    list_id: str | None = None,
    list_title: str | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    wait_ms: int | None = None
):
    """Create a new todo in Things, returning its ID.

    Returns structured content `{id, id_resolved, title}`. Pass that `id` to
    update-todo, show-item, or as heading-id, and use it as list-id only if the
    new item is a project. `id_resolved` true means the todo was found in the
    database and definitely exists. False means it could not be confirmed: writes
    go out through the URL scheme and are never acknowledged, so a slow create and
    a failed one look identical. Report it as unconfirmed rather than guessing,
    and search for the title before creating it again.

    To create several todos at once, prefer add-todos. It is faster and, unlike
    repeated calls to this tool, preserves the order you supply them in.

    Args:
        title: Title of the todo
        notes: Notes for the todo
        when: When to schedule the todo (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD).
            Use YYYY-MM-DD@HH:MM format to add a reminder (e.g., 2024-01-15@14:30)
        deadline: Deadline for the todo (YYYY-MM-DD)
        tags: Tags to apply to the todo
        checklist_items: Checklist items to add
        list_id: ID of project/area to add to
        list_title: Title of project/area to add to
        heading: Heading title to add under
        heading_id: Heading ID to add under (takes precedence over heading)
        wait_ms: How long to wait for the new ID, in milliseconds. Omit for the
            default (1500). Pass 0 to return immediately with a null ID, which is
            worth doing when the ID is not needed.
    """
    err = _validate_wait_ms(wait_ms)
    if err:
        return _error_result(err)
    budget = DEFAULT_CREATE_WAIT_MS if wait_ms is None else wait_ms

    url = url_scheme.add_todo(
        title=title,
        notes=notes,
        when=when,
        deadline=deadline,
        tags=tags,
        checklist_items=checklist_items,
        list_id=list_id,
        list_title=list_title,
        heading=heading,
        heading_id=heading_id
    )
    existing = _existing_ids("to-do", [title]) if budget > 0 else set()
    url_scheme.execute_url(url)
    todo_id = (await _resolve_created("to-do", [title], existing, budget))[0]
    return _created_result("todo", title, todo_id, budget)

@mcp.tool
async def add_todos(
    todos: List[dict],
    list_id: str | None = None,
    list_title: str | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    wait_ms: int | None = None
):
    """Create several todos at once, in the order given.

    Prefer this over repeated add-todo calls whenever creating more than one
    todo. Repeated single creates land in the Inbox in reverse order, because
    each new item is inserted at the top; this tool sends them as one batch and
    the order you supply is the order they appear. It is also far faster, since
    all the IDs resolve together rather than one wait per item.

    Returns structured content `{items, count, resolved}`, where each entry is
    `{title, id, id_resolved}` in the order supplied. Pass those ids to
    update-todo, bulk-update-todos, or show-item. An entry with `id_resolved`
    false could not be confirmed — see add-todo for what that does and does not
    mean.

    Args:
        todos: The todos to create, in the order they should appear. Each is an
            object with a required `title` and any of: `notes`, `when`,
            `deadline`, `tags` (list of strings), `checklist_items` (list of
            strings), `list_id`, `list_title`, `heading`, `heading_id`. Per-todo
            values win over the defaults below.
        list_id: Default project/area ID for every todo
        list_title: Default project/area title for every todo
        heading: Default heading title for every todo
        heading_id: Default heading ID for every todo (takes precedence over heading)
        wait_ms: How long to wait for the new IDs, in milliseconds. Omit for the
            default (1500). Pass 0 to return immediately with null IDs. One wait
            covers the whole batch, not one per item.
    """
    err = _validate_wait_ms(wait_ms)
    if err:
        return _error_result(err)
    if not todos:
        return _error_result("No todos to create — pass at least one.")
    budget = DEFAULT_CREATE_WAIT_MS if wait_ms is None else wait_ms

    PER_TODO = _TODO_ATTRS

    payload = []
    titles = []
    for position, todo in enumerate(todos, 1):
        if not isinstance(todo, dict):
            return _error_result(f"Todo {position} must be an object with a title.")
        title = todo.get("title")
        if not title:
            return _error_result(f"Todo {position} is missing a title.")

        attributes = {"title": title}
        if list_id is not None:
            attributes["list-id"] = list_id
        elif list_title is not None:
            attributes["list"] = list_title
        if heading_id is not None:
            attributes["heading-id"] = heading_id
        elif heading is not None:
            attributes["heading"] = heading

        unknown = set(todo) - set(PER_TODO) - {"title"}
        if unknown:
            return _error_result(
                f"Todo {position} has unsupported field(s): {', '.join(sorted(unknown))}"
            )
        for key, attr in PER_TODO.items():
            if todo.get(key) is not None:
                attributes[attr] = todo[key]
        if "checklist-items" in attributes:
            attributes["checklist-items"] = _checklist_objects(attributes["checklist-items"])
        # list_id and list_title are mutually exclusive; an explicit id wins.
        if "list-id" in attributes and todo.get("list_title") is not None \
                and todo.get("list_id") is None:
            attributes.pop("list-id")

        payload.append({"type": "to-do", "attributes": attributes})
        titles.append(title)

    existing = _existing_ids("to-do", titles) if budget > 0 else set()
    url_scheme.execute_url(url_scheme.json_command(payload, auth_token=url_scheme.auth_token()))
    ids = await _resolve_created("to-do", titles, existing, budget)

    items = [
        {"title": title, "id": item_id, "id_resolved": item_id is not None}
        for title, item_id in zip(titles, ids)
    ]
    resolved = sum(1 for i in items if i["id_resolved"])

    verb = "Created" if resolved == len(items) else "Dispatched"
    lines = [f"{verb} {len(items)} todos in the order given:"]
    lines += [
        f"  {n}. {i['title']}" + (f" (id: {i['id']})" if i["id"] else " (UNCONFIRMED)")
        for n, i in enumerate(items, 1)
    ]
    if budget > 0 and resolved < len(items):
        lines.append(
            f"{len(items) - resolved} of {len(items)} could not be confirmed within "
            f"{budget}ms. They were probably created and merely slow, but they may "
            "not exist at all. Do not assert either way — search for those titles "
            "before creating them again, or the user gets silent duplicates."
        )
    return ToolResult(
        content="\n".join(lines),
        structured_content={"items": items, "count": len(items), "resolved": resolved},
    )


@mcp.tool
async def add_area(title: str) -> str:
    """Create a new Area in Things 3

    Areas are top-level containers in Things 3 (e.g. "Work", "Personal", "Backlog").
    The Things URL scheme cannot create Areas, so this uses AppleScript.

    Args:
        title: Title of the area
    """
    area_id = url_scheme.add_area(title=title)
    return f"Created new area: {title} (id: {area_id})"

@mcp.tool
async def add_tag(title: str) -> str:
    """Create a new Tag in Things 3

    Worth doing before a create that uses a new tag: Things silently drops tag
    names that do not already exist from add_todo, add_todos and add_project, so
    an invented tag vanishes with no error. The Things URL scheme has no add-tag
    command, so this uses AppleScript.

    Creating a tag that already exists is a no-op -- Things hands back the
    existing tag rather than making a duplicate.

    Args:
        title: Name of the tag
    """
    existing = {tag['title']: tag['uuid'] for tag in (things.tags() or [])}
    if title in existing:
        return f"Tag already exists: {title} (id: {existing[title]})"
    tag_id = url_scheme.add_tag(title=title)
    return f"Created new tag: {title} (id: {tag_id})"

@mcp.tool
async def trash_item(id: str) -> str:
    """Move a to-do or project to the Things Trash

    Recoverable: the item sits in the Trash until you empty it in Things, which
    this server deliberately cannot do. AppleScript's `delete` is the same
    operation as this one -- there is no permanent per-item delete in Things --
    so nothing here destroys data outright.

    Trashing a project trashes everything inside it, exactly as it does in the
    Things UI.

    Areas cannot be trashed, by the same design that leaves out delete_area:
    deleting an Area takes every project in it with it.

    Args:
        id: UUID of the to-do or project to trash
    """
    item = things.get(id)
    if not isinstance(item, dict):
        return f"Error: No item found with ID '{id}'"
    if item.get('trashed'):
        return f"Already in the Trash: {item['title']} (id: {id})"

    kind = {'to-do': 'to do', 'project': 'project'}.get(item.get('type', ''))
    if kind is None:
        return f"Error: Cannot trash a {item.get('type')} — only to-dos and projects"

    url_scheme.trash_item(id, kind)
    return f"Moved to Trash: {item['title']} (id: {id})"

@mcp.tool
async def update_area(id: str, title: str | None = None, tags: List[str] | None = None) -> str:
    """Update an existing Area in Things 3 (rename and/or set tags)

    The Things URL scheme has no area operations, so this uses AppleScript.
    Only the fields you provide are changed.

    Note: there is no delete_area tool by design — deleting an Area in Things
    also deletes every project it contains, which is destructive and cannot be
    undone. Areas can be created, read, and updated here, but not deleted.

    Args:
        id: UUID of the area to update
        title: New name for the area
        tags: Tags to set on the area (replaces existing tags; only tags that
            already exist in Things are applied)
    """
    if title is None and tags is None:
        return "No changes specified — pass title and/or tags."
    url_scheme.update_area(area_id=id, title=title, tags=tags)
    changed = []
    if title is not None:
        changed.append(f"title={title!r}")
    if tags is not None:
        changed.append(f"tags={tags}")
    return f"Updated area {id}: {', '.join(changed)}"

@mcp.tool
async def add_project(
    title: str,
    notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: List[str] | None = None,
    area_id: str | None = None,
    area_title: str | None = None,
    todos: List[str] | None = None,
    items: List[dict] | None = None,
    wait_ms: int | None = None
):
    """Create a new project in Things, returning its ID.

    Use `items` to build the project's structure -- headings and todos, in the
    order given -- in one call. This is the only way to create a heading at all:
    Things cannot add one to a project that already exists, so a project's
    headings have to be set up when it is created.

    Returns structured content `{id, id_resolved, title, items}`, where each
    entry is `{type, title, id}` in the order supplied. Pass the project `id` as
    list-id to add-todo or add-todos, a heading `id` as heading-id, and any of
    them to update-todo or show-item.

    Args:
        title: Title of the project
        notes: Notes for the project
        when: When to schedule the project (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD).
            Use YYYY-MM-DD@HH:MM format to add a reminder (e.g., 2024-01-15@14:30)
        deadline: Deadline for the project (YYYY-MM-DD)
        tags: Tags to apply to the project
        area_id: ID of area to add to
        area_title: Title of area to add to
        todos: Titles of initial todos, in order. A simpler alternative to
            `items` when the project needs no headings.
        items: The project's contents, in the order they should appear. Each is
            an object with `type` ("heading" or "todo") and a `title`. A todo may
            also carry `notes`, `when`, `deadline`, `tags` and `checklist_items`
            (list of strings); a heading takes only a title.
        wait_ms: How long to wait for the new ID, in milliseconds. Omit for the
            default (1500). Pass 0 to return immediately with a null ID.
    """
    err = _validate_wait_ms(wait_ms)
    if err:
        return _error_result(err)
    budget = DEFAULT_CREATE_WAIT_MS if wait_ms is None else wait_ms

    if items is not None and todos is not None:
        return _error_result(
            "Pass either todos or items, not both. items supersedes todos and can "
            "additionally express headings."
        )

    plan = None
    if items is not None:
        if not items:
            return _error_result("items is empty — omit it, or pass at least one entry.")
        payload_items, plan, err = _build_project_items(items)
        if err:
            return _error_result(err)

        attributes = {"title": title, "items": payload_items}
        for key, value in (("notes", notes), ("when", when), ("deadline", deadline),
                           ("tags", tags)):
            if value is not None:
                attributes[key] = value
        if area_id is not None:
            attributes["area-id"] = area_id
        elif area_title is not None:
            attributes["area"] = area_title
        # The `items` array has to sit inside `attributes`; as a sibling it is
        # ignored and the project is created empty.
        url = url_scheme.json_command(
            [{"type": "project", "attributes": attributes}], auth_token=url_scheme.auth_token()
        )
    else:
        url = url_scheme.add_project(
            title=title,
            notes=notes,
            when=when,
            deadline=deadline,
            tags=tags,
            area_id=area_id,
            area_title=area_title,
            todos=todos
        )
    existing = _existing_ids("project", [title]) if budget > 0 else set()
    url_scheme.execute_url(url)
    project_id = (await _resolve_created("project", [title], existing, budget))[0]
    if plan is None:
        return _created_result("project", title, project_id, budget)

    # With the project's own ID in hand its contents are unambiguous, so the
    # items are read straight out of it rather than matched by title.
    created = await _await_project_contents(project_id, len(plan), budget) if project_id else []
    resolved = []
    for index, (kind, item_title) in enumerate(plan):
        row = created[index] if index < len(created) else None
        matched = row[1]["uuid"] if row and row[0] == kind and row[1].get("title") == item_title else None
        resolved.append({"type": kind, "title": item_title, "id": matched})

    found = sum(1 for r in resolved if r["id"])
    lines = [
        f"Created new project: {title} (id: {project_id})" if project_id
        else f"UNCONFIRMED — dispatched new project: {title}, but it did not appear "
             f"within {budget}ms. Search for the title before creating it again."
    ]
    for entry in resolved:
        label = "#" if entry["type"] == "heading" else "-"
        lines.append(
            f"  {label} {entry['title']}"
            + (f" (id: {entry['id']})" if entry["id"] else " (UNCONFIRMED)")
        )
    if project_id and found < len(resolved):
        lines.append(
            f"{len(resolved) - found} of {len(resolved)} items could not be confirmed. "
            "The project exists, so check its contents before adding them again "
            "rather than assuming they are missing."
        )

    return ToolResult(
        content="\n".join(lines),
        structured_content={
            "id": project_id,
            "id_resolved": project_id is not None,
            "title": title,
            "items": resolved,
        },
    )

def _update_target(id: str, expected_type: str) -> dict | str:
    """The item `id` names, or an error string if it can't be updated as `expected_type`.

    The URL scheme is fire-and-forget: Things reports nothing back, so an
    update aimed at an unknown id changes nothing and would otherwise be
    reported as a success. things.get finds repeating-task templates too.
    """
    item = things.get(id)
    if not isinstance(item, dict):
        return f"Error: No {expected_type} found with ID '{id}' — nothing was updated"
    if item.get('type') != expected_type:
        return f"Error: '{id}' is a {item.get('type')}, not a {expected_type} — nothing was updated"
    return item

def _updated_line(item: dict, new_title: str | None = None) -> str:
    """Name the item an update went to, by its title before the update.

    An id that exists but is the wrong one -- the row next to the intended
    one -- passes _update_target; a title in the reply makes it visible.
    """
    name = item['title']
    if new_title is not None and new_title != name:
        name = f"{name} → {new_title}"
    return f"{name} (id: {item['uuid']})"

@mcp.tool
async def update_todo(
    id: str,
    title: str | None = None,
    notes: str | None = None,
    prepend_notes: str | None = None,
    append_notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: List[str] | None = None,
    add_tags: List[str] | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
    list: str | None = None,
    list_id: str | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    checklist_items: List[str] | None = None,
    prepend_checklist_items: List[str] | None = None,
    append_checklist_items: List[str] | None = None,
) -> str:
    """Update an existing todo in Things

    Args:
        id: ID of the todo to update
        title: New title
        notes: New notes (replaces the existing notes entirely)
        prepend_notes: Text to add above the existing notes, leaving them intact
        append_notes: Text to add below the existing notes, leaving them intact
        when: New schedule (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD).
            Use YYYY-MM-DD@HH:MM format to add a reminder (e.g., 2024-01-15@14:30)
        deadline: New deadline (YYYY-MM-DD)
        tags: New tags (replaces all existing tags)
        add_tags: Tags to append without removing existing tags
        completed: Mark as completed
        canceled: Mark as canceled
        list: The title of a project or area to move the to-do into
        list_id: The ID of a project or area to move the to-do into (takes precedence over list)
        heading: The heading title to move the to-do under
        heading_id: The heading ID to move the to-do under (takes precedence over heading)
        checklist_items: Replace the entire checklist with these items. Pass an
            empty list to clear the checklist.
        prepend_checklist_items: Add these items to the start of the existing checklist
        append_checklist_items: Add these items to the end of the existing checklist
    """
    try:
        url = url_scheme.update_todo(
            id=id,
            title=title,
            notes=notes,
            prepend_notes=prepend_notes,
            append_notes=append_notes,
            when=when,
            deadline=deadline,
            tags=tags,
            add_tags=add_tags,
            completed=completed,
            canceled=canceled,
            list=list,
            list_id=list_id,
            heading=heading,
            heading_id=heading_id,
            checklist_items=checklist_items,
            prepend_checklist_items=prepend_checklist_items,
            append_checklist_items=append_checklist_items,
        )
    except url_scheme.AuthTokenUnavailable as exc:
        return str(exc)
    target = _update_target(id, 'to-do')
    if isinstance(target, str):
        return target
    url_scheme.execute_url(url)
    return f"Updated to-do: {_updated_line(target, title)}"

@mcp.tool
async def bulk_update_todos(
    ids: List[str],
    list: str | None = None,
    list_id: str | None = None,
    tags: List[str] | None = None,
    add_tags: List[str] | None = None,
    when: str | None = None,
    deadline: str | None = None,
    heading: str | None = None,
    heading_id: str | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
) -> str:
    """Apply the same change to many to-dos in a single Things round-trip.

    Use for weekly-review style operations — e.g. "move every grocery item
    in my inbox to Shopping List", "tag this batch with 'next-quarter'",
    "complete all of these". One URL invocation replaces N sequential
    update_todo calls, which makes 20-task moves feel instant instead of
    taking minutes.

    All non-None parameters apply to every id in 'ids'. For per-item
    changes use update_todo individually.

    Args:
        ids: UUIDs of todos to update
        list: Project/area title to move all into
        list_id: Project/area UUID to move all into (takes precedence over list)
        tags: Replace tags on all (existing tags removed)
        add_tags: Append tags to all (existing tags preserved)
        when: Reschedule all (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD)
        deadline: Set deadline on all (YYYY-MM-DD)
        heading: Move all under this heading title
        heading_id: Move all under this heading UUID (takes precedence over heading)
        completed: Mark all completed
        canceled: Mark all canceled
    """
    if not ids:
        return "No items to update"

    attributes: dict = {}
    if list_id is not None:
        attributes['list-id'] = list_id
    elif list is not None:
        attributes['list'] = list
    if tags is not None:
        attributes['tags'] = tags
    if add_tags is not None:
        attributes['add-tags'] = add_tags
    if when is not None:
        attributes['when'] = when
    if deadline is not None:
        attributes['deadline'] = deadline
    if heading_id is not None:
        attributes['heading-id'] = heading_id
    elif heading is not None:
        attributes['heading'] = heading
    if completed is not None:
        attributes['completed'] = completed
    if canceled is not None:
        attributes['canceled'] = canceled

    if not attributes:
        return "No changes specified — pass at least one attribute (list, tags, when, …)."

    token = url_scheme.auth_token()
    if not token:
        return url_scheme.AUTH_TOKEN_HELP

    # All or nothing: a partial batch is harder to reason about than a refusal.
    targets = [_update_target(uid, 'to-do') for uid in ids]
    errors = [t for t in targets if isinstance(t, str)]
    if errors:
        return "\n".join(errors)
    items = [t for t in targets if isinstance(t, dict)]

    payload = [
        {"type": "to-do", "operation": "update", "id": uid, "attributes": attributes}
        for uid in ids
    ]
    url = url_scheme.json_command(payload, auth_token=token)
    url_scheme.execute_url(url)
    lines = [f"Updated {len(ids)} to-do{'' if len(ids) == 1 else 's'}:"]
    lines += [f"- {_updated_line(item)}" for item in items]
    return "\n".join(lines)

@mcp.tool
async def update_project(
    id: str,
    title: str | None = None,
    notes: str | None = None,
    prepend_notes: str | None = None,
    append_notes: str | None = None,
    when: str | None = None,
    deadline: str | None = None,
    tags: List[str] | None = None,
    completed: bool | None = None,
    canceled: bool | None = None,
    area_id: str | None = None,
    area_title: str | None = None
) -> str:
    """Update an existing project in Things

    Args:
        id: ID of the project to update
        title: New title
        notes: New notes (replaces the existing notes entirely)
        prepend_notes: Text to add above the existing notes, leaving them intact
        append_notes: Text to add below the existing notes, leaving them intact
        when: New schedule (today, tomorrow, evening, anytime, someday, or YYYY-MM-DD).
            Use YYYY-MM-DD@HH:MM format to add a reminder (e.g., 2024-01-15@14:30)
        deadline: New deadline (YYYY-MM-DD)
        tags: New tags
        completed: Mark as completed
        canceled: Mark as canceled
        area_id: ID of area to move the project into (takes precedence over area_title)
        area_title: Title of area to move the project into
    """
    try:
        url = url_scheme.update_project(
            id=id,
            title=title,
            notes=notes,
            prepend_notes=prepend_notes,
            append_notes=append_notes,
            when=when,
            deadline=deadline,
            tags=tags,
            completed=completed,
            canceled=canceled,
            area_id=area_id,
            area_title=area_title
        )
    except url_scheme.AuthTokenUnavailable as exc:
        return str(exc)
    target = _update_target(id, 'project')
    if isinstance(target, str):
        return target
    url_scheme.execute_url(url)
    return f"Updated project: {_updated_line(target, title)}"

@mcp.tool
async def show_item(
    id: str,
    query: str | None = None,
    filter_tags: List[str] | None = None
) -> str:
    """Show a specific item or list in Things

    Args:
        id: ID of item to show, or one of: inbox, today, upcoming, anytime, someday, logbook
        query: Optional query to filter by
        filter_tags: Optional tags to filter by
    """
    url = url_scheme.show(
        id=id,
        query=query,
        filter_tags=filter_tags
    )
    url_scheme.execute_url(url)
    return f"Showing item: {id}"

@mcp.tool
async def search_items(query: str) -> str:
    """Search titles and notes, returning bare titles and IDs only

    A quick lookup when you need an item's ID. For results with notes, tags
    and dates attached, use search_todos, which searches the same fields and
    ranks what it finds.

    Args:
        query: Search query
    """
    url = url_scheme.search(query)
    url_scheme.execute_url(url)
    return f"Searching for '{query}'"


def _wal_age_seconds():
    """Seconds since the Things database write-ahead log was last written.

    A proxy for how recently Things 3 touched its database, and so for how stale a
    read might be. Returns None if the file cannot be located.

    Resolves the path the same way things.py does rather than constructing a
    Database, which opens SQLite and runs a version query just to expose
    .filepath. That open raises sqlite3.OperationalError when the database is
    missing, locked, or privacy-revoked, and AssertionError on an old schema --
    exactly the states this endpoint exists to report, so it must not be the
    thing that takes the endpoint down. Catching broadly for the same reason:
    a health check that raises is worse than one that reports nothing.
    """
    try:
        db_path = os.getenv("THINGSDB") or get_default_database_filepath()
        wal = Path(f"{db_path}-wal")
        return round(time.time() - wal.stat().st_mtime, 1)
    except Exception:
        return None


def _things_is_running():
    """Whether Things 3 is up. Writes are dispatched to it and fail quietly if not."""
    try:
        return subprocess.run(
            ["pgrep", "-x", "Things3"], capture_output=True
        ).returncode == 0
    except OSError:
        return None


# The interpreter this process started under. sys.executable is the venv's
# symlink, and resolving it follows uv's unversioned alias to whichever patch
# release is installed now -- so resolving it again later shows an upgrade the
# moment it lands, while this process is still running on the old one.
_STARTUP_PYTHON = os.path.realpath(sys.executable)


def _max_wal_age():
    """The staleness threshold in seconds, from THINGS_MCP_MAX_WAL_AGE; 0 is off.

    Off by default, and think before turning it on. The write-ahead log is only
    touched when something changes, so its age cannot distinguish "sync is dead"
    from "nobody has changed anything" -- a quiet weekend looks identical to a
    broken sync. Pick a number no genuine absence would reach.
    """
    try:
        return float(os.environ.get("THINGS_MCP_MAX_WAL_AGE", "0") or 0)
    except ValueError:
        return 0.0


@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    """Unauthenticated health report, for monitoring a remote deployment.

    Surfaces the ways this server fails without saying so: Things 3 not
    running, which makes writes vanish; a database that cannot be found or has
    not been touched in a long time, which makes reads quietly wrong or stale;
    a failed write dispatch; and the interpreter moving out from under its
    privacy grant.

    The verdict is made here, so the monitor only has to read the status code:
    200 with ``status`` "ok", or 503 with ``status`` naming every problem found,
    comma-separated. The other fields are there for whoever curls it next.
    """
    running = _things_is_running()
    wal_age = _wal_age_seconds()
    dispatch = url_scheme.last_dispatch()

    problems = []
    if not running:
        problems.append("Things 3 is not running")
    if wal_age is None:
        problems.append("database unreadable")
    elif 0 < _max_wal_age() < wal_age:
        problems.append(f"database untouched for {round(wal_age)}s, sync may be dead")
    # A revoked Apple Events grant leaves Things running and the WAL fresh --
    # Things Cloud keeps syncing on its own -- while every URL this server
    # dispatches goes nowhere. Only False is a fault: None means nothing has
    # been dispatched since this process started, the normal state after a
    # restart.
    if dispatch["ok"] is False:
        problems.append("last write dispatch failed")
    # Reading the Things database needs macOS privacy approval, which is
    # granted against the interpreter's resolved path. A uv upgrade moves it,
    # and the server then hangs on its next restart rather than failing, so
    # the move is flagged while this process is still up to say so. Only the
    # verdict is published, not the path, since this endpoint is
    # unauthenticated.
    if os.path.realpath(sys.executable) != _STARTUP_PYTHON:
        problems.append("interpreter moved, re-grant Full Disk Access")

    return JSONResponse(
        {
            "status": ", ".join(problems) or "ok",
            "things_running": running,
            "database_wal_age_seconds": wal_age,
            "python_version": platform.python_version(),
            "last_write_dispatch": {
                "at": (
                    datetime.fromtimestamp(dispatch["at"]).isoformat()
                    if dispatch["at"]
                    else None
                ),
                "ok": dispatch["ok"],
                "error": dispatch["error"],
            },
        },
        status_code=503 if problems else 200,
    )


def main():
    """Main entry point for the Things MCP server."""
    # Read transport settings here rather than at import time so that tests and
    # embedders can set the environment before calling main().
    transport = os.environ.get("THINGS_MCP_TRANSPORT", "stdio")
    if transport == "http":
        host = os.environ.get("THINGS_MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("THINGS_MCP_PORT", "8000"))
        # Authentication applies to the HTTP transport only; stdio inherits its
        # security from local execution.
        mcp.auth = build_auth()
        # Stateless: a fresh transport per request, so there is no session for a
        # client to lose. Remote clients dial from a pool of addresses, and a
        # request arriving from a different address than the one that opened the
        # session is rejected with a 400 -- seen in practice against a Claude
        # connector, which recovered by reconnecting until eventually it did not.
        # Nothing here needs session state: no subscriptions, no server-initiated
        # messages. Set THINGS_MCP_STATELESS=false to restore session handling.
        stateless = os.environ.get("THINGS_MCP_STATELESS", "true").strip().lower() != "false"
        mcp.run(transport="http", host=host, port=port, stateless_http=stateless)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
