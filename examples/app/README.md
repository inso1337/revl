# The example web app

A small notes service written in revl: typed HTTP routes, a persistence
driver behind one service, routes that need a validated principal, and an
audit of what each route can reach. Commands below run from the repository
root with `revl` on the path (`pip install -e .`); the runtime commands need
the cordis-py runtime (`sh backends/python/setup.sh`).

## Files

| file | what it is |
| --- | --- |
| `notes.rvl` | public routes (`GET /notes/{id}`, `GET /notes`, `POST /notes`) over the memory driver, plus the hot-swappable ranker and the console that registers the frontend |
| `notes_sqlite.rvl` | the same public routes, handlers and model over the sqlite driver |
| `private_notes.rvl` | authorized routes (`GET /private/notes/{id}`, `GET /private/notes`) over the memory driver; compose it with `stdlib/auth.rvl` |
| `private_notes_sqlite.rvl` | the same authorized routes over the sqlite driver |
| `AUDIT.md` | generated: each route, its credential, its capabilities and what its handler reaches |
| `frontend/` | the Vite/Vue console and the TypeScript client derived from `NotesApi` |

## What it demonstrates

- **Typed routes.** One `route` clause per operation; routing, request
  validation and the response status are derived from the signature. A bad
  `limit` is a 400 naming the field before the handler runs, and an
  `Err(ApiError)` sets the status from its type.
- **The authorization step, enforced.** The private store's verbs take a
  `Principal`, and the only way to get one is `Auth.validate`. Remove the
  validate step from a handler and the program is refused at admission
  (`tests/test_app_private_notes_2703.py` does exactly that). Another owner's
  note is answered with the same 404 as an absent one.
- **A driver swap with no model or handler change.** The sqlite files carry
  the same model, services, routes and handlers as the memory files, byte for
  byte, and the same route assertions run against both
  (`tests/test_app_notes_sqlite_2703.py`). Every write is a revertible effect,
  so a composition that is unloaded or aborted leaves no row behind. Every
  sqlite write is declared `acquire` with its inverse, except the public
  driver's INSERT: it runs inside a provide method, where revl admits no
  `acquire`, so it is declared `pure` with its inverse at the call site
  (#3838). `AUDIT.md` shows it that way.
- **The audit per route.** `AUDIT.md` lists, for every route, the credential
  it binds, the capabilities it may emit under and the host code it can reach
  through the providers it requires.

## What it does not demonstrate

- The TypeScript binding of `Auth`: the authorized routes run on the py tier
  only.
- A create route behind a principal: `emit` is not allowed inside a match
  arm, so the authorized surface is read-only.
- Other tiers: the shipped `Auth` provider has py bodies only, so the
  authorized compositions run on the py tier. The owner is read with the
  extern-free `auth.subject(who)` (#2951), so private_notes.rvl is admitted
  under the untrusted-author profile when `Auth` is granted. The sqlite
  driver is `@py` externs, so both sqlite files run on the py tier only.
- Composing one HTTP component with a driver chosen from another file: a
  document holds one provider per key and components are not importable, so
  each sqlite file carries its own copy of the handlers, held identical by a
  test.
- Asset provenance and live audit panels.

## Run the tests

```sh
python3 -m pytest -q tests/test_app_notes_725.py tests/test_app_private_notes_2703.py \
    tests/test_app_notes_sqlite_2703.py tests/test_app_audit_2703.py
revl test examples/app/notes_sqlite.rvl
revl test examples/app/private_notes_sqlite.rvl stdlib/auth.rvl
```

## Serve it

Public routes on the sqlite driver:

```sh
revl serve --http --port 8080 examples/app/notes_sqlite.rvl
curl -s -X POST localhost:8080/notes -H 'Content-Type: application/json' \
    -d '{"title": "first", "body": "hello"}'
curl -s localhost:8080/notes
```

Authorized routes, with the documented any-token dev validator standing in for
the HS256 check (a non-blank bearer token is that subject; never set it in
production):

```sh
REVL_AUTH_INSECURE_DEV_STUB=1 revl serve --http --port 8081 \
    examples/app/private_notes_sqlite.rvl stdlib/auth.rvl
curl -s localhost:8081/private/notes -H 'Authorization: Bearer alice'
curl -s -o /dev/null -w '%{http_code}\n' localhost:8081/private/notes
```

The first request lists alice's note; the second, with no credential, is 401.

## Develop with the frontend

```sh
(cd examples/app/frontend && npm ci)
revl dev examples/app/notes.rvl
```

`revl dev` boots the app and the Vite frontend under one command and prints
the URL the frontend serves on. `revl dev --once --no-frontend
examples/app/notes.rvl` boots only the app, proves its teardown leaves no
residue, and exits.

## Deploy

Two commands: bundle the composition, and check a deploy map.

```sh
revl bundle examples/app/notes_sqlite.rvl --backend py --out /tmp/notes.revlbundle
printf '[processes.app]\ncomponents = ["SqliteStore", "NotesHttp"]\n' > /tmp/deploy.toml
revl deploy /tmp/deploy.toml --dry-run
```

The two commands are not linked. The dry run checks only the map's processes
and their placement (a map with no `[deploy]` table runs every process as a
local child). It does not read the bundle or the source, so it does not check
that the component names exist: a map naming `["NoSuchThing"]` is admitted
too (#3857).

The step that ties the map to the bundle is
`revl deploy /tmp/deploy.toml --bundle /tmp/notes.revlbundle --key <verify key>`:
admission re-hashes the bundle against its signed attestation and refuses an
unsigned one. No command signs a bundle yet (#3852); it is signed through the
Python API (`revl.deploy.make_deploy_attestation`), see `docs/deploy.md`.

## The audit

```sh
revl audit examples/app/notes_sqlite.rvl
revl audit examples/app/private_notes_sqlite.rvl stdlib/auth.rvl
python3 tests/test_app_audit_2703.py --write    # regenerate AUDIT.md
```

Audit one composition at a time: the memory and sqlite files provide the same
`store` key, so loading two of them together is refused (G2).
