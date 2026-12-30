# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Dependency management (uses uv)
uv sync                    # install production deps
uv sync --dev --frozen     # install all deps (locked)

# Run the API (inside container or with env loaded)
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload

# Run one of the platform's operations by hand (inside the api container)
docker compose exec api deplocker --help

# Lint and format
ruff check .
ruff format .

# Tests (requires PostgreSQL with TEST_DB database running)
pytest tests/ -v
pytest tests/path/to/test.py::test_name -v   # single test

# Run tests in Docker (no local Postgres needed)
docker compose -f docker-compose.test.yml up

# Alembic migrations
alembic upgrade head
alembic revision --autogenerate -m "description"
```

## Environment

Settings come from real environment variables; compose injects them by reading `/etc/deplocker/.env` on the host (`env_file:` in `docker-compose.yml`). `app/core/conf.py` also accepts a dotenv file at `$ENV_FILE`, defaulting to `.env` in the working directory — a fallback for running the app outside compose, since environment variables take precedence. Copy `.env.example` to `/etc/deplocker/.env`. Required variables: Postgres connection, `TEST_DB`, `ENVIRONMENT` (`dev`|`production`), frontend URLs, `SECRET_KEY`/`ALGORITHM`/`ACCESS_TOKEN_EXPIRES_MINUTES`, Redis credentials, and SMTP email credentials.

## Architecture

### Request lifecycle

Routers (`app/routers/`) receive requests and inject dependencies via FastAPI's `Depends`. Simple CRUD is handled directly in routers. Complex domain logic is delegated to service classes (`app/services/`), which accept an `AsyncSession` and encapsulate the DB operations. All database access is async via SQLAlchemy + asyncpg.

### Command line

The `deplocker` command (`app/cli/`) is a second way into the services, beside the routers: each command runs one operation on input given at the terminal and prints the outcome, so every operation can be tried by hand on real samples. A module is the command group of one service (`app/cli/git.py` is `deplocker git`), added to the root `app` in `app/cli/__init__.py`. Like a router, it holds only its commands, and the logic stays in the service. A failed operation prints its error on stderr and exits with status 1.

A coroutine command is wrapped in `async_command` (`app/utils/cli/commands.py`), since Typer calls commands synchronously. A command that reads or writes records opens its sessions from `database_session_factory` (`app/utils/cli/database.py`).

The command is the console script of the backend's package (`[project.scripts]` in `pyproject.toml`), and runs by name in the api container.

### Helpers

Every helper function lives under `app/utils/` — never in a router, model or schema module, even when only one route calls it. Routers keep only path operation functions.

`app/utils/` is split into subdirectories named after the context a helper serves: `app/utils/auth/` holds authentication helpers, one module per concern (`passkeys.py`, `google_oauth.py`, …) with `shared.py` for what several of them use. Put a new helper in the subdirectory of its context, creating it (with an `__init__.py`) when none fits; add no modules at the top level of `app/utils/`. A helper used across contexts goes in a subdirectory named for what it does (e.g. text formatting), not in a catch-all like `common/` or `misc/`.

### Authentication

Auth is **session-cookie based at the API level** — JWT is only used for email account confirmation links. On login, a UUID `session_id` is set as a cookie (`httponly`, `samesite=strict`) and the session data is written to Redis with a 1-day TTL. Every protected route depends on `get_current_session` (`app/utils/auth/shared.py`), which looks the session up.

Four ways in, all ending at `_login_response`: password, Google OAuth2, GitHub OAuth2, and passkeys (WebAuthn). Each has a router module under `app/routers/auth/` and a matching helper module under `app/utils/auth/`; the routers all register on the single `router` defined in `app/routers/auth/__init__.py`.

Passkeys use discoverable credentials, so `POST /auth/passkeys/login` identifies the account from the credential id alone. Registering and logging in each take two calls, options then verification. The challenge between them is held in Redis for 5 minutes and deleted on use, keyed by user id when registering, and by a `passkey_challenge` cookie when logging in, where there is no session yet. `WEBAUTHN_RP_ID` scopes a credential to a domain and defaults to the frontend host; the expected origin is `settings.FRONTEND_URL`.

Both OAuth2 logins send the provider a random `state` and keep a copy in an `oauth_state` cookie for 10 minutes, so only the browser that started a login can finish it; any other callback returns to the login page with `error=invalid_state`. The cookie is `samesite=lax`, since the browser withholds a strict one when the provider sends it back from its own site.

### Data layer

- `Base` (`app/core/database.py`) is the SQLAlchemy declarative base; all models inherit from it and get a `to_dict()` helper.
- Schemas (`app/schemas/`) are Pydantic models used for request validation and response serialization — they are separate from SQLAlchemy models.
- Lists of applications answer with `ApplicationSummary`, which leaves out the environment variables, since one can hold a secret; only `ApplicationResponse`, about one application, carries them.
- The API sends times in UTC, ending in `Z`. The database holds them in UTC without a zone, so code fills them with `func.now()`, never Python's `datetime.now()`, and response schemas type them as `UtcDatetime` (`app/utils/times/utc.py`).
- Slugs are generated by `generate_slug()` (`app/utils/text/slug_generator.py`) when creating projects, applications and organizations. Request schemas type names as `SluggableName`, so a name it rejects is a 422.
- A project's name and slug are unique per organization, an application's per project. An organization's name is a free display label and its slug a global handle; the default organization's gets a numeric suffix on collision.
- An application's domain is unique across all applications. Request schemas type it as `Hostname` (`app/utils/domains/hostnames.py`), which lowercases it and answers 422 for anything but a full hostname.
- Routes that write a name or a domain commit through `commit_unless_name_taken` (`app/utils/naming/conflicts.py`), which turns a taken one into a 409 that names the field, in the shape of a 422. The constraint decides, not a lookup beforehand, so concurrent requests can't race past it. A new name or slug constraint must be added to its `NAME_CONSTRAINTS`, or its violations surface as 500s.
- An application's answers carry two domains: `domain`, the one asked for, and `routed_domain`, the one that leads to it now, which a changed `domain` replaces when the next deployment succeeds. `url` is the full address of `routed_domain`. Both `routed_domain` and `url` are null while no domain leads to the application, and a client cannot set them.

### Domain model

`Project` → `Application` → `Deployment` is the core ownership chain. An application holds the Docker and Git config: git URL, branch, Dockerfile path, port, domain and environment variables, whose values are text, so any other JSON type is a 422, and so is setting `env_vars` to null.

A repository URL carries no credentials: `RepositoryUrl` (`app/utils/git/urls.py`) answers 422 for one with a username, password or token, and `GitService` refuses it too. A token for a private repository belongs in a field of its own, handed to git apart from the URL.

`User` → `Organization` is M2M via `OrganizationMembersModel`. On registration, a default organization is created for the user with the `OWNER` role.

A membership's role ranks `OWNER` over `ADMIN` over `MEMBER`, each holding the powers of those below it:

- `MEMBER` reads everything, deploys and cancels deployments.
- `ADMIN` also creates and updates projects and applications, since an application's config decides what code runs, with which secrets, on which domain.
- `OWNER` also deletes projects, applications and deployments.

Routes reach a resource through `ensure_organization_member` and the `get_member_*` helpers (`app/utils/organizations/membership.py`), which answer 404 outside the caller's organizations and 403 to a member below the `required_role`. A route needing more than membership on the resource in its `{id}` path takes it from the `require_role` dependency (`app/utils/organizations/roles.py`); a create route, whose parent is in the body, passes `required_role` to the helper.

### Deployments

**States.** A deployment goes through `pending → cloning → building → deploying → health_checking → success`, and may end as `failed` or `cancelled` from any phase. `app/utils/deployments/transitions.py` says which status may follow which, and `DeploymentModel` raises `InvalidTransitionError` on any other. The status is also the row's version column, so a write made after another writer changed the status raises `StaleDataError`. Assign a status only on a loaded deployment, never with a bulk `UPDATE`, which would bypass both checks.

**Pipeline.** `DeploymentPipeline` (`app/services/deployment_pipeline.py`) runs a deployment, given its id, in a session of its own. Each status is committed as its phase starts:

1. Cloning clones the branch into a temporary workspace and finds the Dockerfile.
2. Building builds the image and tags it with the commit.
3. Deploying restores the application's containers to the one its record names, then starts the new version beside the one that serves, under a name ending in `-next`. It reads the current route before that, so a deployment without Caddy fails before it changes a container.
4. Health checking waits until the new version accepts connections on the application's port.
5. Success hands the application's name to the new version, routes the domain to it, and records the deployment's `success` with the application's new container, image and route in one commit. The previous version is then removed. An application that gave up the domain, but has not deployed since, loses its route to it.

The application answers throughout a redeploy, with two exceptions: for a moment during the switch its name leads nowhere, and when its port changed, requests go to the former port until the new route is in place.

**Failure, cancel and interruption.** A failure records the Git, Docker or Caddy service's message as `error_message`, or `UNEXPECTED_FAILURE` for any other error, whose traceback is logged. A deployment whose task is cancelled, by the API stopping or an interrupted command, records `INTERRUPTED`, unless its switch has begun, which then runs to its end. In every case:

- The application's record changes only in the commit that records a success, and a deployment keeps its new version only when that commit reached the database.
- The containers and the route are put back before the deployment's record is finished, so a process killed in between leaves an unfinished record for the next startup, not containers no record accounts for.
- A restore that Docker or Caddy refuses is logged, and the deployment's record is finished all the same. The next deployment repairs the containers, and the next route sync the route.
- Commits, the switch and the cleanup run to their end through a cancellation (`run_to_completion`, `app/utils/deployments/cancellation.py`), so the pipeline always knows whether the success was recorded.

**Running.** `POST /applications/{id}/deploy` records a pending deployment, starts it on the `DeploymentRunner` (`app/services/deployment_runner.py`), as a task on the API's event loop, and answers 202; the client then polls `GET /deployments/{id}`. An application has one deployment in progress at a time: `IN_PROGRESS_INDEX`, a unique index, decides, and a second request gets a 409.

When the API stops, it cancels the running deployments and waits until each has finished its record, for which `docker-compose.yml` gives api 30 seconds (`stop_grace_period`). As it starts, `finish_interrupted_deployments` finishes every deployment left unfinished, one that `deplocker deployments run` is running at that moment included.

The stack runs no task queue or worker: deployments, the only work beyond a request, run in the API process. A queue comes when a deployment must outlive a restart of the API, or when the API runs as more than one process, with Redis as its broker.

**Cancelling.** `POST /deployments/{id}/cancel` records `cancel_requested_at` and answers 202, or 409 for a deployment that has finished. The pipeline checks for the request before each status it records and every `WATCH_INTERVAL_SECONDS` (1) while it works, then cleans up as a failure does and records `cancelled` last. Until then the deployment holds its application, so no other deployment acts on the containers. A cancel requested during the switch comes too late, and gets the 409.

A deployment in progress is not deleted, nor the application or project that holds it: those routes answer 409, through `deployment_in_progress` (`app/utils/deployments/in_progress.py`).

**Listing.** `GET /deployments?org_id=<id>` returns every deployment of an organization's applications, newest first, as a `DeploymentListItem`, which adds the names of its application and project.

**Logs.** A deployment's build output goes to `<DEPLOYMENT_LOGS_DIR>/<deployment-id>.log`, on the `deployment_logs` volume, never to the database (`app/utils/deployments/logs.py`); the record holds the file's path and size, as `log_uri` and `log_size`. A file stops growing at `DEPLOYMENT_LOG_MAX_BYTES` (10 MiB). A line break in it is `\n` alone, since a build line may hold a carriage return. Deleting a deployment, its application or its project removes the file after the commit.

A client reads the log in one of two ways, both with the same answers: whole lines, and the `next_offset` to read from, in bytes.

- `GET /deployments/{id}/logs?offset=N` returns the lines after byte `N`. An offset that is not the start of a line is a 422.
- The WebSocket `/deployments/{id}/logs/live?offset=N` sends them as they are written, until a message says `complete`. It closes with code 1000 at the end, and 1008 for a wrong offset. A handshake is refused with 401, 404 or, for a page of another site, 403 (`ensure_same_origin`, `app/utils/websockets/connection.py`).

The WebSocket holds no database connection between reads, however long a client watches. It watches for the client's disconnect because uvicorn, when it stops, waits for every open connection before the lifespan can finish the running deployments. Caddy closes open WebSockets when its configuration changes, as it does with every new route, so the Caddyfile's `stream_close_delay` keeps them open for an hour more.

**By hand.** `deplocker deployments run <application-id>` runs a deployment, `cancel <deployment-id>` cancels one, `logs <deployment-id> [--offset N] [--follow]` reads its log, and `restore <application-id>` restores an application's containers.

### Confirmation emails

`send_confirmation_email` (`app/utils/email/confirmation.py`) sends the activation link within the request and answers 503 when the send fails. Registration sends it before committing the new account and rolls back on failure, so the address can sign up again.

A successful send does not mean the address exists: a mail server reports a failed delivery later, to the sender's mailbox. Registration therefore first calls `ensure_deliverable` (`app/utils/email/deliverability.py`), which answers 422 when DNS shows the domain cannot receive email. A mistyped mailbox at a real domain still passes; its account stays inactive.

An account must be confirmed within `CONFIRMATION_WINDOW` (24 hours) of signup, when every confirmation link expires (`app/utils/auth/confirmation.py`):

- Until then, a password login answers 403 with the address on file, so the client can resend the link (`POST /auth/account/confirm/retry`) or correct the address (`POST /auth/account/email`, which takes the password as proof of ownership).
- After it, the account is released: login, resend and the address change answer 410, and its username and address are free. Registration and the address change call `delete_released_accounts` first, which deletes released accounts with their default organizations.

A Google or GitHub login confirms an unconfirmed account with the same email, since the provider verified the address, and replaces its password with a random one, since whoever signed up may not own the address. `deplocker auth confirmation-link <username-or-email>` prints an account's link by hand, without sending an email.

Signup takes a username of 2 to 64 letters, digits, dots, underscores and hyphens, a full name of up to 255 characters and a password of 8 to 128; anything else is a 422. `RegisterRequest` in the web app (`frontend/src/schemas/auth.ts`) applies the same rules, so a change to one goes to both.

### Redis

`RedisManager` (`app/core/cache.py`) wraps `redis.asyncio` with a connection pool. It is used for session storage and also supports JSON operations (for future use). The `redis` singleton is imported from `app.core`.

### Docker

`DockerService` (`app/services/docker.py`) builds images and runs containers on the host's Docker daemon, through the socket the compose files mount. It calls the daemon through aiodocker, with a client from `docker_client` (`app/core/docker.py`), which whoever opens it closes. Every error it raises is a `DockerError`: `DockerUnavailableError` when the daemon is out of reach or has not answered within `DAEMON_TIMEOUT_SECONDS` (60), `DaemonError` for a refusal, and one of its own for each operation that can fail in another way.

**Builds** run `docker buildx build` as a subprocess, since aiodocker drives only Docker's deprecated classic builder, so BuildKit features such as `RUN --mount` work. A build may take `DOCKER_BUILD_TIMEOUT_SECONDS`.

**Network.** The deployed applications share one network, named by `DOCKER_NETWORK` (`deplocker-net`), where containers reach each other by name. `docker-compose.yml` declares it and attaches `api` and `caddy`; the API never creates it, only checks that it exists. The test stack declares one per Compose project, named `<project>_deplocker-net`, since the migrations check runs that file under a project name of its own.

**Names** come from the application's id, unique and fixed unlike its slugs (`app/utils/docker/names.py`). An image is `deplocker-app-<application-id>:<commit-hash>`. A container is `deplocker-app-<application-id>` for the version that serves, with `-next` added for a new version while it starts, and `-previous` for an old one while it steps aside (`ContainerRole`).

**Containers** publish no port on the host, so only that network reaches them. They carry the `deplocker.application` label and restart after a crash or a daemon restart, unless stopped. Each uses no more than its `ResourceLimits`: memory, with no swap beyond it, and a number of the host's CPUs. An application records its own, `memory_limit_mb` and `cpu_limit`, from `DOCKER_MEMORY_LIMIT_MB` and `DOCKER_CPU_LIMIT` when it is created. The API returns them but does not accept them, so a tenant cannot raise its own.

**Stopping** a container sends its stop signal, and kills it `DOCKER_STOP_TIMEOUT_SECONDS` later if it still runs. A container already gone is not an error.

**Statistics** are in the units of the limits, counted as `docker stats` does, so memory leaves out the file cache the kernel frees on demand; the network figures are totals since the container started. `GET /applications/{id}/stats` returns them to any member, 409 for an application that is not running, and 503 when Docker fails. The route gives its database connection back before it asks the daemon.

**The health check** (`wait_until_serving`) connects to the container by name for up to `DOCKER_HEALTH_CHECK_TIMEOUT_SECONDS` (60). Its error tells the cause: "Connection refused" means nothing listens on the port, and "Name does not resolve" that the api container has not joined the network. A container that exited fails it at once, even if its restart policy started it again.

**Switching versions** (`switch_to_next`) takes two renames: the container that serves becomes `-previous` and runs on, then `-next` takes the application's name. Docker's DNS follows a rename, so the next lookup finds the new version, while open connections stay as they are.

**Restoring** (`restore_containers`) leaves an application one container at most, under its name: the one its record names, else the previous version, else the one that already holds the name. It can always be repeated, and repairs what a restore or a deployment cut short left behind. By hand, `deplocker deployments restore` refuses while a deployment of the application is in progress.

`deplocker docker --help` lists the commands that run these operations by hand.

### Caddy

`CaddyService` (`app/services/caddy.py`) routes domains to the deployed applications through Caddy's admin API, on a Unix socket at `CADDY_ADMIN_SOCKET`, in a volume only the caddy and api containers mount. Its client, from `caddy_client` (`app/core/caddy.py`), keeps no connection between calls, because Caddy restarts its admin API with each change to its configuration. Every error it raises is a `CaddyError`: `CaddyUnavailableError` when Caddy is out of reach or does not answer in time, `CaddyRequestError` for a refusal, and `DomainReservedError` for a domain the Caddyfile names.

An application has one route at most, whose `@id` in Caddy's configuration is the container's name, so adding a route replaces the former one. The routes sit ahead of the Caddyfile's own, which carry no `@id` and which the service never changes. Deleting an application or its project removes the routes after the commit, through `remove_routes` (`app/utils/routing/caddy.py`), which logs a Caddy error rather than fail a deletion already made.

The routes live in Caddy's memory alone: a restart of Caddy drops them, and so does a reload of the Caddyfile, which `make deploy` runs. `sync_routes` (`app/utils/routing/sync.py`) makes them match the applications' `routed_domain` and `routed_port` again. It leaves alone an application whose deployment is `health_checking`, the status in which the pipeline changes the route ahead of the record. The API runs it as it starts and every `SYNC_INTERVAL_SECONDS` (10) after, and `make deploy` right after its reload.

`deplocker caddy add`, `remove`, `routes` and `sync` run the operations by hand; the API's next sync undoes an `add` or `remove` that differs from the records.

Caddy serves HTTPS for the domains its routes name, except on the port `http_port` gives in the Caddyfile. The development and test stacks set `HTTP_PORT` to 8082, the port they serve on, so a route leaves them on plain HTTP.

### Logging

`setup_logging` (`app/logging_conf/setup.py`) sends every line, uvicorn's and the startup migrations' included, to the console and to `app/logs/app.log`. The file holds JSON, and so does the console in production. A request's line shows its path without the query, which may hold a confirmation link's token or a sign-in's code.

Each line carries the ids of the work it was logged in, as `request_id` and `deployment_id`; a deployment's lines also carry the id of the request that started it. The ids live in context variables (`app/logging_conf/context.py`), which tasks and threads started meanwhile inherit, so a `logger` call never passes them. `LoggingMiddleware` (`app/middlewares/logging_handler.py`) sets the request's id: the client's `X-Request-ID` when it is at most 128 letters, digits, dots, underscores and hyphens, else a new one, which the answer returns in that header. An error no route handles is answered outside the middleware, by `answer_unhandled_error`, which adds the header itself.

By hand: `curl -i -H 'X-Request-ID: try-1' http://localhost:8080/projects`, then `docker compose exec api grep try-1 app/logs/app.log`.

### Health

`GET /health` checks the database, the cache and the Docker daemon, and reports each under `checks` as `ok` or its error. It answers 200 when all three are, and 503 with a `degraded` status otherwise, which the api container's healthcheck, and so `make deploy`, reads as unhealthy. The daemon has `DAEMON_CHECK_TIMEOUT_SECONDS` (3) to answer, less than the healthcheck's own 5 seconds. By hand: `curl http://localhost:8080/health`, and `deplocker docker version` for the daemon alone.

### Startup and migrations

The lifespan (`app/main.py`) creates what routes share, the Docker and Caddy services and the deployment runner, and routes take each from its dependency: `get_docker_service`, `get_caddy_service`, `get_deployment_runner`.

Alembic owns the schema. The container entrypoint (`scripts/entrypoint.sh`) runs `alembic upgrade head` before the app starts. The API then refuses to start unless the database is at the migration head (`ensure_schema_is_current`, `app/core/migrations.py`), the Docker daemon answers and the deployed applications' network exists. Alembic (`alembic/env.py`) imports all models explicitly and uses the same `DATABASE_URL` from `app.core.database`.

Any model change needs a migration: CI runs `make migrations-check`, which applies the migrations to an empty database and fails if `alembic check` finds the models drifting from them. The test suite is the one place that still builds tables with `Base.metadata.create_all` (`tests/conftest.py`).

### Testing

Tests are async (`anyio` with asyncio backend). `docker-compose.test.yml` provides a self-contained environment for them.

**Database.** The `test_db_session` fixture connects to `TEST_DB` and wraps each test in a transaction that rolls back on teardown; the `client` fixture has the API use that session. A test whose work spans several transactions takes `committed_session_factory` instead, whose commits persist and which deletes every table's rows after the test. Such a test writes nothing through `test_db_session`, whose row locks would keep that deletion waiting. `committed_application` commits an application that way, with its owner, organization and project.

**Stand-ins.** The `client` fixture does not run the lifespan, so integration tests get stand-ins for what it creates (`deployment_runner`, which starts nothing, `fake_docker` and `fake_caddy`), and for Redis (`mock_redis`), the mail server (`mock_smtp`, which records the emails sent) and DNS (`mock_dns`). `log_records` holds the lines logged during a test.

**Pipeline tests** run on the stand-ins for the Git, Docker and Caddy services in `tests/deployment_fakes.py`. A `Gate` holds them the first time they reach the start of a phase, so a test can read or cancel the record meanwhile, and `fail_at` has them raise the real service's error in a phase. The Docker stand-in replaces only `_container_id`, `_rename` and `_remove` beneath the real switch and restore. A test that cancels a running deployment sets the pipeline's `watch_interval`: short, so that the deployment stops at once, or long, so that it stops only at its next status.

**Real services.** Tests marked `docker` use the host's Docker daemon, and those marked `caddy` the Caddy of the test stack, on the platform's own Caddyfile; `-m 'not docker'` and `-m 'not caddy'` leave them out. They remove their images, `deplocker-test-*`, and containers when they end, and `make test-clean` removes what a run cut short leaves behind. The live log's tests run the API on a real uvicorn server (`LiveApi`, `tests/integration/test_live_logs.py`), since httpx speaks no WebSocket.

`test_deployment_end_to_end.py` drives deployments through the API on a real runner, from a git repository on the test's disk to a serving container. Its images take the platform's own names, which `make test-clean` cannot tell from the dev stack's, so a run killed before its fixture removes them leaves them behind.
