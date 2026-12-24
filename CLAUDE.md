# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An MCP server and CLI for logging food to Lose It!. Lose It publishes no public API,
so this imitates the iOS app and drives the private protobuf sync API behind it. It can
break whenever Lose It changes that API — see "When Lose It changes the API" below.

Until 2026-12-16 it drove the GWT-RPC endpoint behind Lose It's web app. Lose It ended web
tracking that day and the endpoint now rejects everything; that code is gone (v0.7.0).
Nothing about GWT strong names or policy hashes applies any more.

## Commands

```console
uv sync                                   # install, including dev group
uv run ruff check src tests               # lint
uv run pytest                             # full suite (~540 tests, ~6s)
uv run pytest tests/test_sealed.py        # one file
uv run pytest -k test_name                # one test
uv run pytest --cov=loseit_mcp --cov-report=term-missing
```

The CLI is the fastest way to exercise a change against the real API:

```console
uv run loseit-mcp search "greek yogurt" -n 5
uv run loseit-mcp diary 2026-07-25
uv run loseit-mcp log <food_id> -m lunch -a 120 -u g --dry-run
uv run loseit-mcp serve                   # stdio (default)
uv run loseit-mcp serve --transport streamable-http --port 8000
```

Credentials come from `.env` (gitignored). `--dry-run` previews log math; `--json`
gives machine-readable output.

## Architecture

The layers matter more than the file list, because behaviour is spread across them:

- **`config.py`**: settings resolve CLI flags → environment → `.env` → JSON config →
  defaults.
- **`gateway.py`** is the HTTP layer and the place to start: its docstring names the three
  hosts (login, sync gateway, food catalog) and the request headers the app sends.
- **`auth.py`** logs in at `sync.loseit.com/account/login` like the iOS app (no captcha)
  for a 14-day bearer JWT. Session tokens cache to `~/.config/loseit-mcp/session.json`
  when `persist_session` is set.
- **`wire.py`** is a minimal protobuf codec (no `.proto` files exist publicly).
  **`snapshot.py`** reads the account's SQLite snapshot (all diary/weight/library reads),
  **`records.py`** builds write bundles, **`foods.py`** decodes catalog foods and converts
  portions.
- **`service.py`** is the domain layer — all Lose It operations, built from the above.
- **`server.py`** exposes the service as MCP tools; **`cli.py`** exposes the same
  operations as commands *and* wires the HTTP server together.

`cli.py::_run_serve` is the place to understand the hosted stack. It composes, outermost
first: `ThrottleMiddleware` → `PathTokenMiddleware` → the MCP library's Starlette app.

### Multi-tenancy

In `LOSEIT_MULTI_TENANT` mode the process holds no credentials; each request carries its
own. `tenancy.py` resolves them from `Authorization`/`X-LoseIt-*` headers, or from a
sealed URL token. `tokencache.py` holds sessions in memory and sessions resolve with
`persist_session=False`, so multi-tenant serving writes nothing to disk. When
`LOSEIT_SESSION_STORE_URL`/`_SECRET` are set it also writes each session through to
`sessionstore.py`, **sealed under a key derived from the account's own password**, so the
store holds nothing it can read. This exists because Lose It rate-limits logins per source
address and the container shares its egress address: without it every container wake cost
a login, and on 2026-11-05 that got the address refused (HTTP 429) for hours. A store needs
`LOSEIT_CACHE_SECRET` pinned, since keys and seals derive from it; the app refuses to start
otherwise. Store failures are logged and treated as misses, never as request failures.

### Credential URLs

`sealed.py` encrypts credentials into a URL path; `enroll.py` mints them (verifying
against Lose It first, so a typo fails immediately); `webapp.py::PathTokenMiddleware`
strips `/u/<sealed>` off the path and stashes the token in a `ContextVar` that
`tenancy.py` later reads. There is no database and no account system —
`LOSEIT_URL_SECRET` is the only durable secret, and rotating it is the *only* revocation
mechanism, invalidating every URL ever issued.

### Throttling

`throttle.py` checks two independent buckets per request: one per client address, one per
credential. An address alone is a weak identity behind NAT, hence both.

## Deployment gotchas

Two targets: Azure App Service (`DEPLOYMENT.md`) and Cloudflare Workers + Containers
(`cloudflare/`, deployed by `.github/workflows/deploy-cloudflare.yml`). These bit us, and
are not obvious from reading any single file:

- **`LOSEIT_ALLOWED_HOSTS` must match the Host the app actually receives.** It defaults
  to localhost-only, and a mismatch makes every `/mcp` request `421 Invalid Host header`
  while `/`, `/enroll` and `/healthz` keep answering normally — those routes bypass the
  MCP library's transport-security middleware. **A green `/healthz` proves nothing about
  `/mcp`.** Test both.
- **`throttle.py` reads `X-Forwarded-For` and nothing else** — not `CF-Connecting-IP`,
  not `X-Real-IP`. A proxy that doesn't set it collapses every caller into one bucket.
  It counts hops from the *right*, per `LOSEIT_TRUSTED_PROXIES`.
- **Enrollment URLs are built per request** from `X-Forwarded-Proto`/`X-Forwarded-Host`
  (`enroll.py::_public_base_url`), not from `LOSEIT_PUBLIC_URL` — which only names where
  to re-enroll in an expiry message. A proxy that omits them mints `http://` URLs.
- **`LOSEIT_ENROLL_SECRET` makes enrollment CLI-only.** It's checked as an
  `x-enroll-secret` header, which the browser page at `/` cannot send.

### Cloudflare specifics

- The wrapper lives in `cloudflare/` **because Wrangler reads a `.env` sitting next to its
  config**, and this repo keeps real credentials in the root `.env`. Its
  `image_build_context` points one level up so the root `Dockerfile` is used unmodified.
- Containers require the **Workers Paid** plan. A CI API token needs **`Containers:Edit`**,
  which is a *separate* permission group from `Cloudchamber:Edit` — having only the latter
  fails at `/accounts/<id>/containers/me`. Permission changes take a few minutes to
  propagate.
- **`wrangler dev` rewrites the request URL and `Host` to the configured custom domain**,
  whatever the client sent, so host-allowlist rejection cannot be reproduced locally.
- **Container deploys roll out gradually** — the old instance keeps serving until it
  cycles. `/healthz` reports the commit stamped via `image_vars`, which is the only
  reliable signal that a new build is live; the deploy workflow polls for it.
- **The session store is the Worker, not the container.** `/_store/<key>` is answered by the
  Worker from the Durable Object's storage and never reaches uvicorn. The container has no
  private channel back to the Worker, so it calls `https://<hostname>/_store/` over the
  public edge with `LOSEIT_STORE_SECRET` as a bearer token. Rotating `LOSEIT_CACHE_SECRET`
  orphans every stored session (they are pruned as they expire; nothing breaks, logins just
  happen once more).
- Cloudflare's WAF 403s some automated user agents (`Python-urllib` among them) before
  they reach the app. Real MCP clients are unaffected.

## When Lose It changes the API

The request shapes were reverse-engineered (credits in `gateway.py`) and checked against
this account's own app traffic. Things that bit us:

- **The gateway answers HTTP 409 with an HTML page when `x-loseit-device-type` is
  missing.** It reads like a sync conflict; it is a header. Keep `app_headers` complete.
- Where the published notes and the app's traffic disagree, the app wins:
  `FoodServingSize` field 2 is base servings and field 3 the amount in the entry's unit;
  `FoodIdentifier` field 5 is the brand. Unknown nutrients are -1 in the fixed fields and
  must be left *out* of the nutrient map (the server refuses -1 there).
- **A write whose sync token is behind the gateway's clock is silently refused**: HTTP 200,
  no acks, and the newer changes sent back in field 3. A host clock running behind (the
  hosted container, 2026-12-22/23) does exactly that, so tokens and record timestamps use
  the gateway's clock as measured from reply field 5 (`clock.py`), never the host's.
- Login is rate-limited per address after a handful of attempts (HTTP 429). When probing,
  log in once and reuse the token.

`errors.py` exists so tools explain what broke and what the operator must check, rather
than surfacing a decoder traceback — keep new failure paths in that style.

## Releasing

Bump the patch on every deploy. The version lives in **two** places that must agree:
`src/loseit_mcp/__init__.py` (`__version__`, what `/healthz` reports) and
`pyproject.toml`. Then lint, test, commit, and tag — see `RELEASING.md`.

## Notes that affect tool behaviour

- **The catalog cannot be queried by id**, only searched. `log_food`/`describe_food` find a
  catalog food in a process-wide cache of recent search hits, else in the account's
  library (anything logged before). After a restart, a catalog id never logged needs a
  fresh search; the error says so. The cache holds only public catalog data.
- Every diary read downloads a snapshot (several MB, ~2-3 s). It is cached for 30 s,
  **keyed by a hash of the bearer token** (the user id is an unverified JWT claim), and
  invalidated by any write. Writes always read fresh, because the day's calorie banner is
  re-sent as an absolute total.
- Writes are confirmed by the server acknowledging each transaction id; an
  unacknowledged write raises instead of being retried, to avoid double-logging.
- Relative dates (`today`/`yesterday`) resolve in the *account's* timezone, not the host's.
- Weights carry no unit over the wire — the number means whatever the account displays.
