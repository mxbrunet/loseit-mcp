# loseit-mcp

An MCP server and CLI for logging food to [Lose It!](https://www.loseit.com/).

> ⚠️ **Unofficial.** Lose It! publishes no public API. This imitates the Lose It!
> iOS app and talks to the private sync API behind it, so it can break whenever
> they change that API. (Versions before 0.7.0 used the web app's GWT-RPC
> endpoint, which stopped working when Lose It ended web tracking on 2026-12-16.)

## Tools

| Tool | Description |
| --- | --- |
| `search_food` | Search the food database; returns `food_id`s |
| `describe_food` | Full nutrition and serving detail for one food |
| `get_diary` | A day's entries with calories and macros, plus totals |
| `log_food` | Log a database food to a meal |
| `log_custom_food` | Log arbitrary calories/macros with no database match |
| `log_weight` | Record a weigh-in |
| `get_weight_history` | Read weigh-ins over a range, with min/max/change |
| `delete_entry` | Delete a diary entry |
| `whoami` | Show the authenticated account |

`log_custom_food` exists because `updateFoodLogEntry` carries the food's name,
brand, and nutrient map inline — so an entry can describe a food the database
has never heard of. Use it for restaurant meals, homemade dishes, or any
portion where forcing a database match would distort the numbers.

## Setup

```console
uv sync
cp .env.example .env   # then fill in your credentials
```

## Configuration

Settings resolve in priority order: **CLI flags → environment → `.env` → JSON
config file → defaults**.

| Variable | Required | Description |
| --- | --- | --- |
| `LOSEIT_EMAIL` | yes\* | Lose It! account email |
| `LOSEIT_PASSWORD` | yes\* | Lose It! account password |
| `LOSEIT_TOKEN` | no | A Lose It bearer JWT, used instead of email/password |
| `LOSEIT_HOURS_FROM_GMT` | no | UTC offset in whole hours; auto-detected |

\* Not required if `LOSEIT_TOKEN` is set.

`.env` is gitignored. The session token is cached at
`~/.config/loseit-mcp/session.json` with owner-only permissions and refreshes
automatically when it expires.

## Running the server

```console
loseit-mcp serve                                  # stdio (default)
loseit-mcp serve --transport streamable-http --port 8000
```

Register the stdio server with an MCP client:

```json
{
  "mcpServers": {
    "loseit": {
      "command": "uv",
      "args": ["run", "loseit-mcp", "serve"],
      "cwd": "/absolute/path/to/loseit-mcp"
    }
  }
}
```

To host one server for multiple accounts, see [DEPLOYMENT.md](DEPLOYMENT.md).

## CLI

The same operations are available directly, which is the easiest way to test:

```console
loseit-mcp search "greek yogurt" -n 5
loseit-mcp describe <food_id>
loseit-mcp diary 2026-07-25
loseit-mcp log <food_id> -m lunch -a 120 -u g
loseit-mcp log-custom "Caesar Salad" 620 -m lunch -b "Gastrohub" -p 46 -c 18 -f 40
loseit-mcp weigh 199.2
loseit-mcp weights -n 14
loseit-mcp delete <entry_id> -d 2026-07-25
```

Add `--dry-run` to either log command to preview the math without writing, and
`--json` for machine-readable output.

Two more, for hosted deployments:

```console
loseit-mcp gen-secret                      # a secret for LOSEIT_URL_SECRET
loseit-mcp enroll https://<host>           # get a credential URL for a client
```

A hosted deployment also serves a self-service enrollment page at `/`: someone
enters their Lose It! email and password and gets their own MCP URL back, ready
to paste into Claude, ChatGPT, or any other MCP client. Credentials are checked
against Lose It before a URL is issued, so a typo fails immediately instead of
producing a link that silently doesn't work.

The page is a single self-contained document under a strict CSP — no external
scripts, styles, or fonts — so nothing but Lose It ever sees the credentials.
Nothing is stored: the password is used once, in memory, and then encrypted
into the URL itself, which is why there is no database and no account system.

## Notes

- Deleting writes a recoverable copy to local trash before the wire call.
- When Lose It changes their private API, tools return an explanation of what
  broke and what the operator needs to refresh, rather than a decoder
  traceback — see `errors.py`.
- Hosted deployments rate-limit per client address *and* per credential, since
  an address alone is a weak identity behind a NAT pool. Enrollment adds a
  third limit, per email address, so verifying credentials can't be used to
  guess them.
- `/healthz` reports the running version and commit, so you can tell what is
  actually deployed without reading logs.
- Weights carry no unit over the wire; the number is interpreted in whatever
  unit the account displays (lb or kg).
- **Food ids from `search_food` are remembered, not looked up.** Lose It's
  catalog can be searched but not queried by id, so `log_food` finds a catalog
  food among recent search results, or in the account's own library (anything
  it has logged before). If the server restarted in between, search again.
- Diary reads download the account's database snapshot (a few MB, a couple of
  seconds), the same file the phone app syncs. Back-to-back reads share one
  download for 30 seconds.
- Relative dates (`today` / `yesterday`) resolve in the *account's* timezone,
  not the host's, so a server in another region doesn't log to the wrong day.
- Portions convert between any weights or any volumes. Crossing between the two,
  or using a count unit like "slice", needs the food to list such a serving;
  otherwise the request is refused with the units that would work.

## Architecture

Three hosts, all spoken to the way the iOS app does:

- `sync.loseit.com/account/login` exchanges email and password for a 14-day
  bearer token.
- `gateway.loseit.com` serves the account as a SQLite snapshot (reads) and
  accepts protobuf "transaction bundles" (writes).
- `food-search.prod.fitnowinc.com` searches the public food catalog.

The request shapes were worked out by
[fxrouleau/loseit-mcp](https://github.com/fxrouleau/loseit-mcp),
[the-mace/loseit-mcp-local](https://github.com/the-mace/loseit-mcp-local) and
[silvercj/ha-loseit](https://github.com/silvercj/ha-loseit) (all MIT). This is an
independent implementation, checked against the app's own traffic. See
`src/loseit_mcp/gateway.py`.

## License

[0BSD](LICENSE) — the BSD Zero Clause License. Use it, change it, ship it,
sell it. No attribution, no notice, no conditions of any kind.

This is deliberate. **If FitNow (the makers of Lose It!) want any part of this,
they should take it and treat it as their own** — no permission needed, nothing
to negotiate, no obligation to credit me. The same goes for anyone else.

Two things a license cannot do, stated plainly:

- **Trademark is separate.** "Lose It!" is a registered trademark of FitNow,
  Inc. This project is unofficial and unaffiliated; the license grants no rights
  in their marks.
- **Dependencies keep their own terms.** They are all permissive (MIT, BSD-3,
  Apache-2.0).
