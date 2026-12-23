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

The `deplocker` command (`app/cli/`) is a second way into the services, beside the routers: each command runs one operation on input given at the terminal and prints the outcome, so every operation can be tried by hand on real samples. Like a router, a command module holds only its commands: they parse their arguments, call a service and report the result, and the logic stays in the service. A module is the command group of one service (`app/cli/git.py` is `deplocker git`), added to the root `app` in `app/cli/__init__.py`. A failed operation prints its error on stderr and exits with status 1. Typer calls commands synchronously, so a coroutine command is wrapped in `async_command` (`app/utils/cli/commands.py`). A command that reads or writes records opens its sessions from `database_session_factory` (`app/utils/cli/database.py`), which closes their connections on exit, since those belong to the command's event loop.

The command is the console script of the backend's package (`[project.scripts]` in `pyproject.toml`), and the image puts the virtual environment's commands on the path, so it runs by name in the api container.

### Helpers

Every helper function lives under `app/utils/` — never in a router, model or schema module, even when only one route calls it. Routers keep only path operation functions.

`app/utils/` is split into subdirectories named after the context a helper serves, so the tree reads as a map of the project: `app/utils/auth/` holds authentication helpers, one module per concern (`passkeys.py`, `google_oauth.py`, …) with `shared.py` for what several of them use. Put a new helper in the subdirectory of its context, creating the subdirectory (with an `__init__.py`) when none fits; do not add modules at the top level of `app/utils/`. A helper used across contexts goes in a subdirectory named for what it does (e.g. text formatting), not in a catch-all like `common/` or `misc/`.

### Authentication

Auth is **session-cookie based at the API level** — JWT is only used for email account confirmation links. On login, a UUID `session_id` is stored as a `Set-Cookie` (`httponly`, `samesite=strict`) and the session data is written to Redis with a 1-day TTL. Every protected route depends on `get_current_session` (`app/utils/auth/shared.py`), which reads `session_id` from the cookie and looks up the session in Redis.

Four ways in, all ending at `_login_response`: password, Google OAuth2, GitHub OAuth2, and passkeys (WebAuthn). Each has a router module under `app/routers/auth/` and a matching helper module under `app/utils/auth/`; the routers all register on the single `router` defined in `app/routers/auth/__init__.py`.

Passkeys use discoverable credentials, so `POST /auth/passkeys/login` identifies the account from the credential id alone. Both ceremonies are two calls — options, then verification — and the challenge issued by the first is held in Redis for 5 minutes and deleted on use, keyed by user id when registering (there is a session) and by a `passkey_challenge` cookie when logging in (there is not). `WEBAUTHN_RP_ID` scopes a credential to a domain and defaults to the frontend host; the expected origin is `settings.FRONTEND_URL`.

Both OAuth2 logins send the provider a random `state` and keep a copy in an `oauth_state` cookie for 10 minutes. A callback whose `state` differs from the cookie, or arrives without one, returns to the login page with `error=invalid_state`, so only the browser that started a login can finish it. Every callback deletes the cookie, whatever its outcome. The cookie is `samesite=lax` rather than strict: the provider sends the browser back from its own site, and a strict cookie is withheld from that navigation.

### Data layer

- `Base` (`app/core/database.py`) is the SQLAlchemy declarative base; all models inherit from it and get a `to_dict()` helper.
- Schemas (`app/schemas/`) are Pydantic models used for request validation and response serialization — they are separate from SQLAlchemy models.
- Slugs are auto-generated via `generate_slug()` (`app/utils/text/slug_generator.py`) when creating Projects, Applications, and Organizations.
- Names and slugs are unique within their parent: a project's per organization, an application's per project. An organization's name is a free display label and its slug a global handle (the default organization's gets a numeric suffix on collision). Request schemas type names as `SluggableName`, so a name `generate_slug()` rejects is a 422.
- Routes that write a name commit through `commit_unless_name_taken` (`app/utils/naming/conflicts.py`), which turns a violation of one of those constraints into a 409 — the constraint decides, not a lookup beforehand, so concurrent requests can't race past it. A new name or slug constraint must be added to its `NAME_CONSTRAINTS`, or its violations surface as 500s. `violated_constraint` (`app/utils/database/constraints.py`) names the constraint or unique index a write violated.

### Domain model

`Project` → `Application` → `Deployment` is the core ownership chain. Applications hold the Docker/Git config (git URL, branch, dockerfile path, port, env vars, domain). An environment variable's value is text, as a container receives it: request schemas type `env_vars` as `dict[str, str]`, so a value of any other JSON type is a 422, and so is an update that sets `env_vars` to null. A `Deployment` tracks a single deploy lifecycle through states: `pending → cloning → building → deploying → health_checking → success/failed/cancelled`.

The deployment state machine (`app/utils/deployments/transitions.py`) says which status may follow which: each phase moves to the next one, to `failed` or to `cancelled`; `success`, `failed` and `cancelled` are final; a new deployment starts as `pending`. `DeploymentModel` checks every status assignment against it, from the status loaded from the database, and raises `InvalidTransitionError` on a forbidden one. The status is also the row's version column, so an update or delete made after another writer changed the status raises `StaleDataError`. Status is only ever assigned on a loaded deployment, never written with a bulk `UPDATE`, which would bypass both checks.

`DeploymentPipeline` (`app/services/deployment_pipeline.py`) runs a deployment, given its id. Cloning clones the application's branch into a workspace and finds its Dockerfile; building records the commit and the image's tag, then builds the image; deploying removes the application's container and starts one from the new image under the same name, with the application's environment variables and resource limits; health checking waits until the container accepts connections on the application's port; then the deployment records `success`, and in the same commit the application records `running`, its `container_id`, `image_tag` and `last_deployed_at`. Each status is committed as its phase starts, so a reader of the record sees the deployment's progress. The application is down from the old container's removal until the new one serves. The pipeline opens its own session from the factory it is given, `async_session` outside the tests, which must keep objects loaded through a commit. A deployment that fails records `failed`, its `completed_at`, and as `error_message` the Git or Docker service's message, or `UNEXPECTED_FAILURE` for any other error, whose traceback it logs; one whose task is cancelled, by the API stopping or an interrupted command, records `INTERRUPTED`, then lets the cancellation go on. Either way its workspace is removed, and so is the container it started. A failure before the deploying phase leaves the application and its running container as they were; a later one, once the deployment has begun replacing the container, records the application `failed` without one, in the commit that records the deployment's failure, or with the container that remains when removing it fails. The startup cleanup below does the same for each deployment whose container it removes. The container goes before the record is finished, so a process killed in between leaves an unfinished record, which the next startup fails, rather than a container no record accounts for. A record another writer finished or deleted meanwhile is left as it is, but the deployment still removes its container and records the application `failed`; only one whose success reached the database keeps them. The pipeline's commits, and its cleanup, run to their end through a cancellation (`run_to_completion`, `app/utils/deployments/cancellation.py`), so it always knows whether the success was recorded. `deplocker deployments run <application-id>` runs it by hand, showing each status as a client polling the record sees it; a deployment that does not succeed prints its error and exits with status 1, and an interrupted command records the deployment as interrupted.

`POST /applications/{id}/deploy` records a pending deployment, starts it on the API's `DeploymentRunner` (`app/services/deployment_runner.py`) and answers 202 with the record, which the client then polls at `GET /deployments/{id}`. An application has one deployment in progress at a time: `IN_PROGRESS_INDEX`, a unique index on `application_id` over the deployments that have not finished, decides, as the name constraints do, so of two simultaneous requests one fails. `create_deployment` then raises `DeploymentInProgressError`, which the route answers with 409 and `deplocker deployments run` reports with exit status 1. A deployment whose failure a database error kept from being recorded stays unfinished, so its application cannot deploy until the next startup fails it. The runner runs each deployment as a task on the API's event loop and logs any error that escapes the pipeline. The lifespan creates it and hands it to requests as `request.state.deployment_runner`, which routes take from the `get_deployment_runner` dependency (`app/utils/deployments/runner.py`). When the API stops, the lifespan cancels the running deployments and waits until each has recorded itself as interrupted, or as cancelled if a cancel was requested; `docker-compose.yml` gives api 30 seconds for that (`stop_grace_period`). As the API starts, before it takes requests, the lifespan calls `finish_interrupted_deployments`, which records every unfinished deployment as interrupted, and removes the container of each that reached the deploying phase: the API that ran it stopped without finishing it. Each record is handled on its own and an error with one is logged, so no record keeps the API from starting. A deployment `deplocker deployments run` is running at that moment is failed too.

`POST /deployments/{id}/cancel` asks the pipeline running a deployment that has not finished to stop: it records `cancel_requested_at` and answers 202 with the record, or 409 for a deployment that has finished. Any member may cancel, as any member may deploy. The pipeline, in the API or in `deplocker deployments run`, checks for the request before each status it records, holding the row's lock until that status is committed, and every `WATCH_INTERVAL_SECONDS` (1) while it works, through `cancel_when`. Once asked, it stops its work, cleans up as a failure does, and records `cancelled`, with `CANCELLED` as its `error_message`, last; a cancel requested while a failed deployment cleans up counts too: until then the deployment holds its application, so no other deployment acts on the application's container meanwhile. A cancel that finds the status changed meanwhile reads the record again, and one that finds the deployment finished gets 409. The startup cleanup records a deployment left unfinished after its cancel as `cancelled`. A deployment in progress, one whose cancel was requested included, is not deleted, nor the application or project that holds it: those routes answer 409. `deployment_in_progress` (`app/utils/deployments/in_progress.py`) checks, and locks the applications' rows, so a deployment requested meanwhile waits for the delete, then fails. `deplocker deployments cancel <deployment-id>` requests a cancel by hand.

A deployment's build output goes to a log file of its own, never to the database (`app/utils/deployments/logs.py`). The pipeline records the file's path as `log_uri` when the build starts, and its size as `log_size` when the build ends, or when the deployment fails after the build started. The files are `<DEPLOYMENT_LOGS_DIR>/<deployment-id>.log`, on the `deployment_logs` volume the compose files mount there, so they outlast the api container. `DeploymentLogWriter` appends each line as it arrives, preceded by its UTC time to the millisecond. A line that would take the file past `DEPLOYMENT_LOG_MAX_BYTES` (10 MiB) is replaced by one saying the rest was dropped, and nothing follows it. `GET /deployments/{id}/logs?offset=N` returns the whole lines after byte `N`, the `next_offset` to read from, and whether the deployment has finished, so a client polls it during the build and after; an offset past the end or in the middle of a line is a 422. A line break in the file is `\n` alone, since a build line may hold a carriage return. Deleting a deployment removes its file, and deleting an application or a project removes its deployments' files, after the commit. `deplocker deployments logs <deployment-id> [--offset N]` reads a log by hand, and `deplocker deployments run` prints the build's lines as they come. Tests point `DEPLOYMENT_LOGS_DIR` at a temporary directory, through the autouse `deployment_logs_dir` fixture.

A repository URL carries no credentials. Request schemas type `git_url` as `RepositoryUrl` (`app/utils/git/urls.py`), so a URL with a username, password or token before its host is a 422, and `GitService` refuses one too. A token for a private repository therefore never reaches the database, an API response or git's command line; it belongs in a field of its own, handed to git apart from the URL.

`User` → `Organization` is M2M via `OrganizationMembersModel`. On registration, a default organization is automatically created for the user with `OWNER` role.

A membership's role ranks `OWNER` over `ADMIN` over `MEMBER`, each holding the powers of those below it. Routes reach a resource through `ensure_organization_member` and the `get_member_*` helpers (`app/utils/organizations/membership.py`): 404 outside the caller's organizations, 403 to a member below the `required_role` they're given (any member by default). A route needing more than membership on the resource in its `{id}` path takes it from the `require_role` dependency (`app/utils/organizations/roles.py`); a create route, whose parent is in the body, passes `required_role` to the helper.

- `MEMBER` reads everything, deploys and cancels deployments.
- `ADMIN` also creates and updates projects and applications, since an application's config decides what code runs, with which secrets, on which domain.
- `OWNER` also deletes projects, applications and deployments.

### Confirmation emails

`send_confirmation_email` (`app/utils/email/confirmation.py`) sends the activation link within the request, running the SMTP exchange in the threadpool, and answers 503 when the send fails. Registration sends it before committing the new account and rolls back on failure, so the address can sign up again.

A mail server accepts a message for any address and reports a failed delivery later, as a bounce to the sender's mailbox, so a successful send does not mean the address exists. Registration first calls `ensure_deliverable` (`app/utils/email/deliverability.py`), which answers 422 when DNS shows the domain cannot receive email: it does not exist, or has no MX, A or AAAA record. An address at a real domain with a mistyped mailbox still passes; its account stays inactive.

An account must be confirmed within `CONFIRMATION_WINDOW` (24 hours) of signup, and every confirmation link expires with that window (`app/utils/auth/confirmation.py`). Until then, a password login answers 403 with the address on file, so the client can resend the link (`POST /auth/account/confirm/retry`) or move the account to a corrected address (`POST /auth/account/email`, which takes the password as proof of ownership). Past the window the account is released: login, resend and the address change answer 410, `check-username` reports the username free, and registration and the address change call `delete_released_accounts` first, which deletes released accounts with their default organizations. A Google or GitHub login confirms an unconfirmed account with the same email, since the provider verified the address.

The stack runs no task queue or worker: deployments, the only work beyond a request, run in the API process. A queue comes when a deployment must outlive a restart of the API, or when the API runs as more than one process, with Redis as its broker.

### Redis

`RedisManager` (`app/core/cache.py`) wraps `redis.asyncio` with a connection pool. It is used for session storage and also supports JSON operations (for future use). The `redis` singleton is imported from `app.core`.

### Docker

`DockerService` (`app/services/docker.py`) builds images and runs containers on the host's Docker daemon, which the api container reaches through the socket the compose files mount. It calls the daemon through aiodocker, on the event loop, with the client it is given. `docker_client` (`app/core/docker.py`) opens one for the daemon at `DOCKER_HOST`, else that socket. A client holds connections on the event loop it is used on until it is closed, so whoever opens one closes it: the lifespan around the API's lifetime, each `deplocker docker` command around its operation, `deplocker deployments run` around its deployment, the `docker` fixture around a test. A daemon out of reach, on connecting or mid-call, raises `DockerUnavailableError`, and so does one that has not answered a call within `DAEMON_TIMEOUT_SECONDS` (60), counted beyond the grace period of a stop. Any other refusal by the daemon raises `DaemonError`, with the daemon's status and message, so every error the service raises is a `DockerError`.

Builds don't go through aiodocker, which drives only Docker's deprecated classic builder: `build_image` runs `docker buildx build` as a subprocess, so BuildKit features such as `RUN --mount` work. Each line of output reaches a callback as it arrives. A failure raises `BuildError` with the last lines of output, and a build that outlasts `DOCKER_BUILD_TIMEOUT_SECONDS` raises `BuildTimeoutError`. The command runs in a process group of its own, killed whole on a timeout or cancellation, and the daemon cancels a build whose client is gone.

The deployed applications share one network, named by `DOCKER_NETWORK` (`deplocker-net`). `docker-compose.yml` declares it under that fixed name and attaches `api`; the API never creates it, only checks that it exists. The test stack declares one per Compose project, which Compose names `<project>_deplocker-net`, since the migrations check runs that file under a project name of its own.

An application's images and containers take their names from its id, unique and fixed unlike its slugs, which repeat across organizations and change on rename (`app/utils/docker/names.py`): `image_tag` tags the image built from a commit `deplocker-app-<application-id>:<commit-hash>`, and `container_name` names a container after the role it plays (`ContainerRole`): `deplocker-app-<application-id>` for the version that serves (`CURRENT`), with `-next` added for the new version while it starts beside it (`NEXT`), and `-previous` for the old version while it steps aside (`PREVIOUS`).

`run_container` starts an application's container on the deployed applications' network, under the container name of the role it is given, the version that serves unless told otherwise, and publishes no port on the host: the other containers on the network reach it by name, and nothing else reaches it. It creates the container and then starts it, because `containers.run` pulls an image it cannot find, from a registry that never holds the platform's images. Each container carries the `deplocker.application` label and restarts after a crash or a daemon restart, unless stopped.

A container uses no more than its `ResourceLimits`: memory, with no swap beyond it, and a number of the host's CPUs. Each application records its own limits, `memory_limit_mb` and `cpu_limit`, from `DOCKER_MEMORY_LIMIT_MB` and `DOCKER_CPU_LIMIT` when it is created. The API returns them but does not accept them, so a tenant cannot raise its own.

`stop_container` sends a container its stop signal, SIGTERM unless its image names another, and kills it if it has not exited `DOCKER_STOP_TIMEOUT_SECONDS` later; `remove_container` stops it that way, then removes it. Both return whether the application had a container, so one already gone is not an error.

Like `run_container`, `container_status` and `wait_until_serving` act on the container of the role they are given, the version that serves by default, so a health check can reach a next version by its `-next` name. `container_status` reads Docker's container states into the platform's `ContainerState`: `running`, `restarting` (exited, about to start again under its restart policy), `stopped`, or `missing` when the application has no container. It also reports the exit code of the last run once that run has ended, and the restart count. `container_logs` returns the last lines the container wrote to its output and error streams, `LOG_TAIL_MAX_LINES` (1000) at most, or `None` without a container.

`wait_until_serving` waits until an application's container accepts TCP connections on a port, reaching it by name on the deployed applications' network, which the api containers of both stacks join. It reads the container's status before each attempt, and raises `ContainerNotServingError` when the application has no container, when the container has exited since it started, or when `DOCKER_HEALTH_CHECK_TIMEOUT_SECONDS` (60) pass, with the last attempt's error: "Connection refused" when nothing listens on the port, "Name does not resolve", with the resolver's reason, when the api container has not joined the network. That time limit counts the attempts alone, so a daemon that stops answering raises `DockerUnavailableError` as on any other call. A container its restart policy has started again still counts as exited, since its restart count is above zero. The message carries the exit code while Docker still reports it, which it no longer does once the container runs again.

### Startup and migrations

Alembic owns the schema. The container entrypoint (`scripts/entrypoint.sh`) runs `alembic upgrade head` before the app starts, and the FastAPI lifespan calls `ensure_schema_is_current` (`app/core/migrations.py`), which refuses to start unless the database is at the migration head — a stale schema fails loudly rather than being patched at runtime. It then asks the Docker daemon for its version, logs it, and likewise refuses to start when the daemon is out of reach or the deployed applications' network is missing. Alembic (`alembic/env.py`) imports all models explicitly and uses the same `DATABASE_URL` from `app.core.database`.

Any model change needs a migration: CI runs `make migrations-check`, which applies the migrations to an empty database and fails if `alembic check` finds the models drifting from them. The test suite is the one place that still builds tables with `Base.metadata.create_all` (`tests/conftest.py`).

### Testing

Tests are async (`anyio` with asyncio backend). The `test_db_session` fixture connects to `TEST_DB`, wraps each test in a transaction that rolls back on teardown, and the `client` fixture overrides `get_db_session` with that session. A test whose work spans several transactions takes `committed_session_factory` instead, a session factory whose commits persist and which deletes every table's rows after the test; such a test writes nothing through `test_db_session`, whose row locks would keep that deletion waiting. The `committed_application` fixture commits an application that way, with its owner, organization and project. Tests of the deployment pipeline run it on the stand-ins for the Git and Docker services in `tests/deployment_fakes.py`, which need neither a repository nor a daemon; a `Gate` holds them the first time they reach the start of a phase, so a test can read or cancel the record meanwhile, and `fail_at` has them raise the real service's error in a phase. A test that cancels a deployment while it runs sets the pipeline's `watch_interval`: short, so that the deployment stops at once, or long, so that it stops only at its next status. Redis is expected to be available during test runs (use `fakeredis` for unit tests of cache-dependent code). The `client` fixture does not run the lifespan, so in integration tests the autouse `deployment_runner` fixture stands in for the runner and starts nothing. The autouse `mock_smtp` fixture stands in for the SMTP server and records the emails sent, and the autouse `mock_dns` fixture stands in for the lookup of an address's mail domain. The `docker-compose.test.yml` provides a self-contained CI environment. Tests marked `docker` use the host's Docker daemon, whose socket that stack mounts; `-m 'not docker'` leaves them out. They tag their images `deplocker-test-*` and run their containers on the test stack's network, and remove both when they end; `make test-clean` removes whatever a run cut short leaves behind. `test_deployment_end_to_end.py` drives deployments through the API on a real runner, from a git repository on the test's disk to a serving container. Its images take the platform's own names, which `make test-clean` cannot tell from the dev stack's, so a run killed before its fixture removes them leaves them behind.
