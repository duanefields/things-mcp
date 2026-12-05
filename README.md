# Things MCP Server

This [Model Context Protocol (MCP)](https://modelcontextprotocol.io/introduction) server lets you use ChatGPT, Codex, Claude Desktop, and other MCP clients to interact with your task management data in [Things 3](https://culturedcode.com/things) from Cultured Code. You can ask your assistant to create tasks, analyze projects, help manage priorities, and more.

This server leverages the [Things.py](https://github.com/thingsapi/things.py) library and the [Things URL Scheme](https://culturedcode.com/things/help/url-scheme/). 

## Support the Project

If you find this project helpful, consider supporting its development:

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/haldick)

## Features

- Access to all major Things lists (Inbox, Today, Upcoming, etc.)
- Project and area management
- Tag operations
- Advanced search capabilities
- Recent items
- Detailed item information including checklists
- Support for nested data (projects within areas, todos within projects)
- Someday project filtering: tasks in Someday projects are automatically excluded from Today, Upcoming, and Anytime views, matching Things UI behavior


## Installation

### Prerequisites
- macOS (Things 3 is Mac-only)
- Things 3 app with "Enable Things URLs" turned on (Settings → General)
- An MCP client, such as the ChatGPT desktop app, Codex, Claude Desktop, or Claude Code
- [uv](https://docs.astral.sh/uv/) Python package manager: `brew install uv`

### Install via uvx (Any MCP Client)

Things MCP is published on PyPI and can be run directly with `uvx`:

```bash
uvx things-mcp
```

Configure your MCP client to use `uvx` with `things-mcp` as the argument.

### Claude Desktop

#### Option 1: One-Click Install (Recommended)

1. Download the latest file from the [releases page](https://github.com/hald/things-mcp/releases)
2. Double-click the `.mcpb` file
3. Done!

#### Option 2: Manual Config

1. Go to **Claude → Settings → Developer → Edit Config**
2. Add the Things server:

```json
{
  "mcpServers": {
    "things": {
      "command": "uvx",
      "args": ["things-mcp"]
    }
  }
}
```

3. Save and restart Claude Desktop

### Claude Code

```bash
claude mcp add-json things '{"command":"uvx","args":["things-mcp"]}'
```

To make it available globally (across all projects), add `-s user`:
```bash
claude mcp add-json -s user things '{"command":"uvx","args":["things-mcp"]}'
```

### ChatGPT Desktop and Codex

The ChatGPT desktop app, Codex CLI, and Codex IDE extension share the same local MCP configuration. The quickest way to add Things MCP is with the Codex CLI:

```bash
codex mcp add things -- uvx things-mcp
```

Confirm that the server is configured:

```bash
codex mcp list
```

You can also configure it in the ChatGPT desktop app:

1. Open **Settings → MCP servers**
2. Select **Add server**
3. Enter `things` as the name, choose **STDIO**, and enter the result of `which uvx` as the command to launch (should look similar to /opt/homebrew/bin/uvx)
4. Enter `things-mcp` under arguments
5. Save the server and select **Restart**

> [!IMPORTANT]
> When using the ChatGPT desktop client, you must use **Work** mode to access Things MCP. Select **ChatGPT** from the top-left menu, then choose **Work** from the toggle at the top of the page. Regular **Chat** mode does not use locally configured MCP tools. You can also select the separate **Codex** view, which shares the same MCP configuration.

In ChatGPT Work or Codex, type `/mcp` to check that the Things server is connected, then try asking, "What's in my Things inbox?"

This local setup does not work in ChatGPT on the web because the web client does not read local Codex MCP configuration. See [OpenAI's MCP documentation](https://developers.openai.com/codex/mcp/) and [ChatGPT Work and Codex](https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex) for current availability and interface details.

### Verify it's working

After installation:
- If using Claude Desktop, you should see "Things MCP" in the "Search and tools" list
- If using ChatGPT Work or Codex, type `/mcp` and confirm that the Things server is connected
- Try asking: "What's in my Things inbox?"

### Sample Usage with Claude Desktop
* "What's on my todo list today?"
* "Create a todo to pack for my beach vacation next week, include a packing checklist."
* "Evaluate my current todos using the Eisenhower matrix."
* "Help me conduct a GTD-style weekly review using Things."
* "Show me tasks that haven't been modified in over a month."

#### Tips
* Create a project in Claude with custom instructions that explains how you use Things and organize areas, projects, tags, etc. Tell Claude what information you want included when it creates a new task (eg asking it to include relevant details in the task description might be helpful).
* Try adding another MCP server that gives Claude access to your calendar. This will let you ask Claude to block time on your calendar for specific tasks, create todos from upcoming calendar events (eg prep for a meeting), etc.
* Use task ages to identify stale items: "Which tasks in my Anytime list are older than 2 weeks?"


## Available Tools

### List Views
- `get-inbox` - Get todos from Inbox
- `get-today` - Get todos due today
- `get-upcoming` - Get upcoming todos
- `get-anytime` - Get todos from Anytime list
- `get-someday` - Get todos from Someday list, including tasks in Someday projects
- `get-logbook` - Get completed and canceled todos, optionally for one project
- `get-trash` - Get trashed todos

### Basic Operations
- `add-todos` - Create several todos at once, preserving the order given
- `get-item` - Get a single item by its ID: todo, project, area, heading, or tag
- `get-todos` - Get todos, optionally filtered by project
- `get-projects` - Get all projects
- `get-areas` - Get all areas

### Tag Operations
- `get-tags` - Get all tags
- `get-tagged-items` - Get items with a specific tag
- `get-tag-usage` - Report how many items use each tag, sorted by usage; flag unused tags for cleanup
- `add-tag` - Create a new tag (via AppleScript; Things URL scheme has no add-tag command)

### Search Operations
- `search-todos` - Ranked search by title/notes; terms match in any order
- `search-advanced` - Advanced search with multiple filters

### Time-based Operations
- `get-recent` - Get open items created within a rolling time window
- `get-deadlines` - Get incomplete items that have a deadline, earliest first (overdue first)

### Things URL Scheme Operations
- `add-todo` - Create a new todo
- `add-project` - Create a new project, optionally with headings and todos in order (`items`)
- `add-area` - Create a new Area (via AppleScript; Things URL scheme has no add-area command)
- `update-area` - Update an existing Area: rename or set tags (via AppleScript)
- `update-todo` - Update an existing todo
- `bulk-update-todos` - Apply the same update to many todos in a single operation
- `update-project` - Update an existing project
- `trash-item` - Move a to-do or project to the Trash (via AppleScript; recoverable)
- `show-item` - Show a specific item or list in Things
- `search-items` - Search for items in Things

## Tool Parameters

### Pagination (most read tools)
The list/search read tools (`get-inbox`, `get-today`, `get-upcoming`, `get-anytime`, `get-someday`, `get-logbook`, `get-trash`, `get-todos`, `get-projects`, `get-areas`, `get-tags`, `get-tagged-items`, `get-headings`, `search-todos`, `search-advanced`, `get-recent`, `get-deadlines`) accept optional pagination:
- `limit` - Maximum number of items to return (default: all; `get-logbook` defaults to 50)
- `offset` - Number of items to skip from the start (default: 0)

When neither is set, output is unchanged. When set, a `Showing X-Y of Z items` header is prepended so you know how much more there is. An `offset` past the end is reported distinctly from an empty result.

These same read tools also return **structured content** alongside the human-readable text: MCP clients receive the raw item dicts plus `count`/`total`/`offset`/`limit` under `structured_content`, so data can be consumed programmatically without parsing the formatted text.

### Ordering (project, area, and Upcoming reads)

`get-todos` (for a project), `get-upcoming`, and an area's contents come back in the order the Things app displays them, rather than raw database order. Two rules compose.

**Scheduling groups.** Anytime items first, then scheduled items by date, then Someday items. Things stores a scheduled ("Upcoming") item as `start=Someday` *with* a `start_date`, and a true Someday item as `start=Someday` with none, so `index` alone interleaves all three.

**Manual position within a group,** which is not the same column for each:

| Group | Ordered by |
|-------|------------|
| Anytime | `index` |
| Scheduled | `start_date`, then `todayIndex` |
| Someday | `index` |

A to-do scheduled for *today* is `start=Anytime` with a `start_date`, and keeps its place in the Anytime block — its date does not sort it.

**Inside a project,** todos are additionally grouped by heading: those before any heading first, then each heading's todos, headings themselves in `index` order. A todo's `index` is relative to its own heading, so sorting everything on `index` together does not reproduce the display order. Headings are not returned as items; each to-do carries `heading` and `heading_title`.

**Inside an area,** projects and to-dos are one list, not two sections, and projects sort above to-dos *within* each group — so a Someday project heads the Someday section rather than floating to the top with the Anytime projects.

`get-inbox`, `get-today`, `get-anytime` and `get-someday` are each a single scheduling group already, and keep the order things.py returns (`get-today` uses `todayIndex`). `get-anytime` excludes headings, which `things.anytime()` returns alongside real tasks.

### get-item
- `id` (required) - UUID of the item
- `include_items` (optional, default: true) - Include contained items: a todo's checklist, a project's todos, an area's projects, a tag's tagged items

The read counterpart to the create tools, which return the new item's ID. Works for todos, projects, areas, headings, and tags. Returns the same `structured_content` shape as the list tools, with a single item in `items`.

### get-todos
- `project_uuid` (optional) - Filter todos by project
- `include_items` (optional, default: true) - Include checklist items

### get-projects / get-areas / get-tags
- `include_items` (optional, default: false) - Include contained items

### add-tag
- `title` (required) - Name of the tag

Things silently drops tag names that do not already exist from `add-todo`, `add-todos` and `add-project` — an invented tag vanishes with no error — so create the tag first. Creating a tag that already exists is a no-op: Things hands back the existing tag rather than making a duplicate.

### trash-item
- `id` (required) - UUID of the to-do or project

Recoverable. The item sits in the Trash until you empty it in Things, which this server deliberately cannot do — AppleScript's `delete` is the same operation as this one, and Things has no permanent per-item delete. Trashing a project trashes everything inside it, exactly as in the Things UI. Areas cannot be trashed, by the same design that leaves out an area delete.

### search-todos
- `query` - Search terms

Terms match in any order, so `dentist call` finds "Call dentist". Every term must appear in the item's title or notes. Results are ranked: whole-word beats prefix beats mid-word, a title hit outweighs a notes hit, and a contiguous hit on the whole query outranks scattered terms.

Items are **not** matched by the name of their area. things.py searches the parent area's title too, which meant searching `Work` returned every task in the Work area. Use `search-advanced` with `area` to search by area.

### search-advanced
- `status` - Filter by status (incomplete/completed/canceled)
- `start_date` - Filter by start date (YYYY-MM-DD)
- `deadline` - Filter by deadline (YYYY-MM-DD)
- `tag` - Filter by tag
- `area` - Filter by area UUID
- `stop_date` - Filter by completion/cancellation date (YYYY-MM-DD, optionally with an operator such as '>=2024-01-01', or 'past'/'future')
- `project` - Filter by project UUID (includes items under the project's headings)
- `type` - Filter by item type (to-do/project/heading)
- `last` - Filter by creation date (e.g., '3d' for last 3 days, '1w' for last week)

### get-deadlines
- `within_days` (optional) - Only items due within this many days from today; overdue items are always included. Default: every deadline.

Includes projects as well as todos, sorted earliest deadline first, so overdue items come first.

### get-recent
- `period` (required) - Rolling window back from now (e.g., '1d' = the last 24 hours, '1w', '2m', '1y'); months ≈ 30 days, years ≈ 365 days. Returns open (incomplete) items only, newest first

### get-logbook
- `period` (optional, default: '7d') - Look-back window by completion date. Accepts `d`/`w`/`m`/`y` (e.g., '3d', '1w', '2m', '1y'); months ≈ 30 days, years ≈ 365 days
- `limit` (optional, default: 50) - Maximum number of items to return
- `project_uuid` (optional) - Only return items from this project, including items under its headings

Returns both completed and canceled items; each item's `status` tells them apart.

### get-tag-usage
- `only_unused` (optional, default: false) - Return only tags that no item references (cleanup candidates)

### update-todo / update-project (notes)
- `notes` - Replace the notes entirely
- `prepend_notes` - Add text above the existing notes, leaving them intact
- `append_notes` - Add text below the existing notes, leaving them intact

`append-notes` and `prepend-notes` are documented Things URL scheme parameters, so appending no longer means read, concatenate, write back.

### update-todo (checklist & tags)
- `tags` - Replace all tags on the todo
- `add_tags` - Append tags without removing existing ones
- `checklist_items` - Replace the entire checklist with this list; pass an empty list (`[]`) to clear it. Omit it to leave the checklist unchanged
- `prepend_checklist_items` - Add these items to the top of the checklist
- `append_checklist_items` - Add these items to the bottom of the checklist

### add-todos (batch create)

Creates several todos in one operation, **in the order given**.

This is not only a speed optimization. Creating todos one at a time puts each new
item at the top of the Inbox, so a sequence of single creates ends up in reverse
order. A batch is sent as a single payload and keeps the order you supply, in the
Inbox and in projects alike. (Projects happen to append rather than prepend, so
sequential creates look correct there — the Inbox is where it bites.)

It is also much faster, because one confirmation wait covers the whole batch
rather than one per item. Twenty todos resolve in roughly the time a single
create takes.

- `todos` (required) - List of objects, in the order they should appear. Each
  needs a `title` and may include `notes`, `when`, `deadline`, `tags`,
  `checklist_items`, `list_id`, `list_title`, `heading`, `heading_id`.
- `list_id` / `list_title` / `heading` / `heading_id` - Defaults applied to every
  todo; a value on an individual todo wins.
- `wait_ms` - See below.

### add-project with headings (`items`)

`items` builds a project's structure — headings and todos, in the order given — in one call:

```json
[
  {"type": "heading", "title": "Design"},
  {"type": "todo", "title": "Wireframes", "when": "today"},
  {"type": "heading", "title": "Build"},
  {"type": "todo", "title": "Scaffold API", "notes": "FastAPI"}
]
```

**This is the only way to create a heading.** Things cannot add one to a project that
already exists, so a project's headings have to be set up as it is created. Returns the
id of the project and of every item, in the order supplied, so a heading id can be passed
straight to `add-todos` as `heading_id`.

A todo here may carry `notes`, `when`, `deadline`, `tags` and `checklist_items`. A
heading takes only a title.

**Tags must already exist** in Things, or they are silently dropped. This is general
Things behavior, not specific to `items`.

Use `todos` instead when the project needs no headings; it takes a plain list of titles.
Passing both is an error.

### Returned IDs (add-todo, add-todos, add-project)

Create tools return the new item's ID in their structured content, so it can be
fed straight into `update-todo`, `show-item`, `bulk-update-todos`, or used as the
`list_id` of a follow-up create. Without this, the only way to act on something
you just made was to search for it by title.

The Things URL scheme accepts no caller-supplied ID and reports nothing back, so
the ID is found by watching the database for the new rows. That takes roughly
half a second.

- `wait_ms` - How long to wait for the ID. Omit for the default (1500ms), or pass
  `0` to return immediately with a null ID when you do not need it.
- `id_resolved` - True means the item was found in the database and definitely
  exists. False means it could **not be confirmed** — the URL scheme never
  acknowledges a write, so a slow create and a lost one look identical. Search
  for the title before creating it again.

### bulk-update-todos
Applies the same change to every todo in `ids` in a single operation. Requires the Things auth token to be enabled (Things → Settings → General → Enable Things URLs → Manage); the server reads it automatically.
- `ids` (required) - List of todo UUIDs to update
- `list` / `list_id` - Move all into a project/area (by title or UUID)
- `tags` / `add_tags` - Replace or append tags on all
- `when` - Reschedule all (keyword or YYYY-MM-DD)
- `deadline` - Set deadline on all (YYYY-MM-DD)
- `heading` / `heading_id` - Move all under a heading (by title or UUID)
- `completed` / `canceled` - Mark all completed or canceled

### Scheduling with Reminders (add-todo, add-project, update-todo, update-project)
- `when` - Accepts multiple formats:
  - Keywords: `today`, `tomorrow`, `evening`, `anytime`, `someday`
  - Date: `YYYY-MM-DD` (e.g., `2024-01-15`)
  - DateTime with reminder: `YYYY-MM-DD@HH:MM` (e.g., `2024-01-15@14:30`)

## Troubleshooting

If it's not working:

1. **Make sure Things 3 is installed and has been opened at least once**
   - The Things database needs to exist for the server to work

2. **Check that "Enable Things URLs" is turned on**
   - Open Things → Settings → General → Enable Things URLs

3. **Claude Desktop can't find `uvx`**
   - Install uv globally with Homebrew (`brew install uv`) 
   - **Alternative**: Use the full path to `uvx` in your config. Find it with `which uvx` (typically `/Users/USERNAME/.local/bin/uvx`)

## Development

### Running Tests

The project includes a comprehensive unit test suite for the URL scheme and formatter modules.

```bash
# Install test dependencies
uv sync --extra test

# Run all tests
uv run pytest

# Run tests with verbose output
uv run pytest -v

# Run a specific test file
uv run pytest tests/test_url_scheme.py

# Run tests matching a pattern
uv run pytest -k "test_add_todo"
```

### MCP Integration Test

The project includes an integration test plan that can be executed by Claude (via Claude Cowork or Claude Code) to verify all MCP tools work correctly against a live Things database.

See [`docs/mcp_integration_test_plan.md`](docs/mcp_integration_test_plan.md) for the full test plan.

### Project Structure

```
things-mcp/
├── src/things_mcp/      # Main package
│   ├── __init__.py      # Package exports
│   ├── __main__.py      # Entry point for python -m
│   ├── server.py        # MCP server implementation
│   ├── url_scheme.py    # Things URL scheme implementation
│   └── formatters.py    # Data formatting utilities
├── tests/               # Unit tests
│   ├── conftest.py      # Test fixtures and configuration
│   ├── test_url_scheme.py
│   ├── test_formatters.py
│   ├── test_someday_filtering.py
│   └── test_mcp_server_filtering.py
├── docs/                # Documentation
│   └── mcp_integration_test_plan.md  # Claude-executable integration test
├── manifest.json        # MCPB package manifest
├── build_mcpb.sh        # MCPB package build script
├── pyproject.toml       # Project dependencies, build config, and pytest config
├── .env.example         # Sample environment configuration
└── run.sh               # Convenience runner script
```

### HTTP Transport

By default, the server uses stdio transport for communication with MCP clients. For remote access scenarios, you can run the server with HTTP transport.

#### Configuration

Set these environment variables to enable HTTP transport:

| Variable | Default | Description |
|----------|---------|-------------|
| `THINGS_MCP_TRANSPORT` | `stdio` | Transport type: `stdio` or `http` |
| `THINGS_MCP_HOST` | `127.0.0.1` | HTTP server bind address |
| `THINGS_MCP_PORT` | `8000` | HTTP server port |

#### Example

```bash
# Using uvx
THINGS_MCP_TRANSPORT=http THINGS_MCP_HOST=0.0.0.0 THINGS_MCP_PORT=8000 uvx things-mcp

# Or from source
THINGS_MCP_TRANSPORT=http THINGS_MCP_HOST=0.0.0.0 THINGS_MCP_PORT=8000 uv run things-mcp
```

See `.env.example` for a sample configuration file.

#### Health endpoint

HTTP mode serves `GET /health`, which reports whether Things 3 is running, how
long ago its database was last written, and the outcome of the most recent write
dispatch:

```json
{
  "status": "ok",
  "things_running": true,
  "database_wal_age_seconds": 12.4,
  "last_write_dispatch": { "at": "2026-01-15T09:31:02", "ok": true, "error": null }
}
```

This exists because the two most likely failures are silent. If Things 3 is not
running, writes are dispatched into nothing and appear to succeed. If the
database stops being updated, reads keep working and quietly return stale data.
The endpoint is intentionally unauthenticated so a monitor can poll it without
holding a token, so it must expose no task data. `error` is deliberately a
summary — an exception type and exit status — rather than the exception text:
`str(CalledProcessError)` embeds the whole command line, and a Things URL
carries the auth-token along with the title and notes of the item being
written. The full exception goes to the log instead.

### Authentication

Authentication applies to the HTTP transport only. Stdio is secured by local
execution and is unaffected.

It is off by default, which is correct when the server is bound to `127.0.0.1`
or reachable only on a trusted network. Turn it on when the server is exposed to
the internet.

| Variable | Default | Description |
|----------|---------|-------------|
| `THINGS_MCP_AUTH` | `none` | `none` or `password` |
| `THINGS_MCP_PASSWORD` | — | Shared password; required for `password` mode |
| `THINGS_MCP_BASE_URL` | — | Public URL clients reach the server on; required for `password` mode |
| `THINGS_MCP_STATE_DIR` | `~/.things-mcp` | Where registered clients and tokens are stored |

#### Password mode

Remote MCP clients are typically given nothing but a URL — there is no field for
an API key or a custom header — so the only way they can authenticate is to
discover OAuth for themselves. `password` mode therefore runs a self-contained
OAuth 2.1 authorization server whose single credential is a shared password. No
third-party identity provider is involved.

Clients register themselves, get redirected to a password page, and receive a
token. Authorization codes use PKCE, access tokens last an hour, and refresh
tokens rotate on use. Registered clients and tokens are persisted, so restarting
the server does not force clients to authorize again.

```bash
THINGS_MCP_TRANSPORT=http \
THINGS_MCP_PORT=8000 \
THINGS_MCP_AUTH=password \
THINGS_MCP_PASSWORD="$(python3 -c 'import uuid; print(uuid.uuid4())')" \
THINGS_MCP_BASE_URL=https://things.example.com \
  uv run things-mcp
```

Then give the client `https://things.example.com/mcp` and nothing else.

Two things are worth getting right:

- **`THINGS_MCP_BASE_URL` must match exactly what clients dial**, including the
  scheme and with no trailing path. It becomes the OAuth issuer, and a mismatch
  produces a `401` that does not explain itself. If you put the server behind a
  reverse proxy or tunnel, this is the public URL, not the local one.
- **Use a long random password.** It is the only credential protecting the
  server, and a public hostname will start receiving automated probes within
  hours of its certificate appearing in transparency logs. Failed attempts are
  logged with the source address.

Choosing the hostname is close to a one-way door: clients bind their
registration to the issuer, so changing it later means removing and re-adding
the connection on every client.
