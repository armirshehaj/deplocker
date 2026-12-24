# Data model

This document describes the PostgreSQL tables behind the Deplocker API: what
each one stores and the rules that keep its data consistent. The tables are
defined as SQLAlchemy models in [app/models/](../app/models/), and Alembic
migrations in [alembic/versions/](../alembic/versions/) create them.

## Overview

Everything a user deploys belongs to an organization, through a chain of
ownership:

**organization → project → application → deployment**

- An **organization** is the unit that users share. Users join it through
  memberships, each with a role, so a user can belong to several organizations
  and an organization can have several members.
- A **project** groups related applications inside one organization.
- An **application** is one service to deploy: where its code lives and how
  to run it.
- A **deployment** records one attempt to ship an application.

Separately, each **user** can register **passkeys** to sign in without a
password.

## Diagram

The diagram is generated from the models, so it always matches them. Its line
between `users` and `organizations` through `organization_members` reads as
one-to-one, but the relationship is many-to-many, as described above.

<!-- BEGIN_SQLALCHEMY_DOCS -->
```mermaid
erDiagram
  applications {
    UUID id PK
    UUID project_id FK "indexed"
    VARCHAR(100) branch
    VARCHAR(64) container_id "nullable"
    FLOAT cpu_limit
    DATETIME created_at
    TEXT description
    INTEGER desired_replicas
    VARCHAR(255) dockerfile_path
    VARCHAR(255) domain UK "indexed"
    JSON env_vars
    VARCHAR(500) git_url
    VARCHAR(255) image_tag "nullable"
    DATETIME last_deployed_at "nullable"
    INTEGER memory_limit_mb
    VARCHAR(255) name
    INTEGER port
    VARCHAR(255) routed_domain UK "nullable"
    INTEGER routed_port "nullable"
    VARCHAR(100) slug
    ENUM status
    DATETIME updated_at "nullable"
  }

  deployments {
    UUID id PK
    UUID application_id FK "indexed"
    DATETIME cancel_requested_at "nullable"
    VARCHAR(40) commit_hash "nullable"
    TEXT commit_subject "nullable"
    DATETIME completed_at "nullable"
    VARCHAR(64) container_id "nullable"
    TEXT error_message "nullable"
    VARCHAR(255) image_tag "nullable"
    INTEGER log_size "nullable"
    VARCHAR(255) log_uri "nullable"
    DATETIME started_at
    ENUM status
  }

  organization_members {
    UUID organization_id PK,FK
    INTEGER user_id PK,FK
    DATETIME joined_at
    ENUM role
  }

  organizations {
    UUID id PK
    INTEGER owner_id FK "indexed"
    DATETIME created_at
    VARCHAR(255) name
    VARCHAR(100) slug UK "indexed"
    DATETIME updated_at "nullable"
  }

  passkeys {
    UUID id PK
    INTEGER user_id FK "indexed"
    DATETIME created_at
    BLOB credential_id UK "indexed"
    DATETIME last_used_at "nullable"
    VARCHAR(255) name
    BLOB public_key
    INTEGER sign_count
    JSON transports
  }

  projects {
    UUID id PK
    UUID organization_id FK "indexed"
    DATETIME created_at
    TEXT description "nullable"
    VARCHAR(255) name
    VARCHAR(100) slug
    ENUM status
    DATETIME updated_at "nullable"
  }

  users {
    INTEGER id PK
    DATETIME created_at
    VARCHAR(255) email UK "indexed"
    VARCHAR(255) full_name
    BOOLEAN is_active
    DATETIME last_login "nullable"
    VARCHAR(128) password
    ENUM role
    DATETIME updated_at "nullable"
    VARCHAR(255) username UK "indexed"
  }

  projects ||--o{ applications : project_id
  applications ||--o{ deployments : application_id
  users ||--o| organization_members : user_id
  organizations ||--o| organization_members : organization_id
  users ||--o{ organizations : owner_id
  users ||--o{ passkeys : user_id
  organizations ||--o{ projects : organization_id

```
<!-- END_SQLALCHEMY_DOCS -->

## Tables

### `users`

One row per account. `username` and `email` are each unique.

- `is_active` is false until the user confirms their email address, and until
  then the user cannot sign in with a password or a passkey. Accounts created
  through Google or GitHub start active, because the provider has already
  verified the address.
- `password` holds a hash, never the password itself. Accounts created through
  Google or GitHub get a hash of a random value, so they have no usable
  password.
- `role` is a platform-wide role: `owner`, `admin` or `user`. It is stored in
  the login session, but no route checks it yet. Permissions inside an
  organization come from `organization_members.role` instead.

Registering an account also creates the user's default organization, named
"*username*'s organization", with the user as its owner.

### `passkeys`

The passkeys a user has registered. A passkey is a credential stored on the
user's device or security key that signs them in without a password, using
the browser's WebAuthn standard.

- `credential_id` is unique across all users, so a passkey alone identifies
  the account signing in.
- `public_key` verifies the signatures the device produces.
- `sign_count` is a counter that most devices increase on every sign-in. A
  value that fails to increase suggests the passkey was copied.
- `transports` lists how the browser can reach the device (USB, NFC,
  Bluetooth, a nearby phone, or built in), so it can prompt for the right one.

Deleting a user deletes their passkeys.

### `organizations`

- `name` is a display label and may repeat across organizations.
- `slug` is the organization's unique handle, derived from the name. A *slug*
  is the lowercase, URL-safe form of a name, such as `my-team` for "My Team".
- `owner_id` is the user who created the organization.

### `organization_members`

Links users to organizations: one row per membership, holding the member's
`role`. Each role includes everything the roles below it can do:

| Role | Can |
| --- | --- |
| `member` | View everything in the organization, and start and cancel deployments |
| `admin` | Also create and edit projects and applications |
| `owner` | Also delete projects, applications and deployments |

### `projects`

A project belongs to one organization. Its `name` and `slug` are unique within
that organization, so different organizations can use the same project names.

`status` is one of `created`, `active` (the default), `archived` or
`suspended`.

Deleting a project deletes its applications, and with them their deployments.
Deleting an organization deletes its projects in the same way. A project with a
deployment in progress is not deleted until that deployment finishes or is
cancelled.

### `applications`

An application belongs to one project. Its `name` and `slug` are unique within
that project. `domain` is unique across all applications, because the domain
alone identifies which application a request is for. It is a full hostname, held
in lowercase.

Its configuration says where the code lives and how to run it:

| Column | Meaning | Default |
| --- | --- | --- |
| `git_url` | Repository to deploy, cloned over HTTPS; the URL carries no credentials | |
| `branch` | Branch to deploy | `main` |
| `dockerfile_path` | Dockerfile that builds the image, relative to the repository root | `./Dockerfile` |
| `port` | Port the application listens on inside its container | `8000` |
| `env_vars` | Environment variables passed to the container, each value text | none |
| `desired_replicas` | Number of containers to run | `1` |

`status` is one of `created` (the default), `deploying`, `running`,
`unhealthy` (running, but failing health checks), `stopped`, `failed` or
`deleting`. The deployment pipeline writes `running`; nothing writes the
others yet.

`memory_limit_mb` and `cpu_limit` bound the resources its container may use:
memory in MB, and a number of the host's CPUs. An application records them from
the platform's settings, `DOCKER_MEMORY_LIMIT_MB` (512) and `DOCKER_CPU_LIMIT`
(1), when it is created. The API returns them but does not accept them, so a
tenant cannot raise its own.

`container_id` and `image_tag` name the container the application runs and the
image it was started from, and `last_deployed_at` is when its last successful
deployment ended. A successful deployment records them with `running`, in the
transaction that records its success, as its new container takes the
application's name. A deployment that fails, is cancelled or is interrupted
leaves the application as it was: the container the record names keeps
serving, and an application whose first deployment fails stays `created`.

`routed_domain` and `routed_port` are the domain and port the running container
is routed by, recorded in that same transaction. They differ from `domain` and
`port` once those change, until the next deployment applies the change. Caddy's
routes are restored from them. A domain routes to one application: one that
goes live with a domain takes it from the application still routed by it.

Deleting an application deletes its deployments, and its domain no longer leads
to it. An application with a deployment in progress is not deleted until that
deployment finishes or is cancelled.

### `deployments`

One row per attempt to deploy an application.

- `status` follows the steps of a deployment: `pending` → `cloning` →
  `building` → `deploying` → `health_checking`, ending in `success`, `failed`
  or `cancelled`. New deployments start as `pending`, and the deployment
  pipeline moves them through the steps, recording each as it starts. In
  `deploying` it starts the new version beside the one that serves, and in
  `health_checking` it waits for that version to accept connections, reaching
  it by its `-next` name; the new version takes the application's name only
  as the success is recorded. A state machine decides which status may follow
  which:

  | From | May move to |
  | --- | --- |
  | `pending` | `cloning`, `failed`, `cancelled` |
  | `cloning` | `building`, `failed`, `cancelled` |
  | `building` | `deploying`, `failed`, `cancelled` |
  | `deploying` | `health_checking`, `failed`, `cancelled` |
  | `health_checking` | `success`, `failed`, `cancelled` |
  | `success`, `failed`, `cancelled` | nothing: these are final |

  The model refuses any other change, comparing the new status with the one
  loaded from the database. The status is also the row's version: an update
  applies only if the row still holds the status the writer read, so no write
  rests on a status another writer has since changed.
- `started_at` and `completed_at` mark when the attempt began and ended.
- `cancel_requested_at` is when someone asked to cancel the deployment. The
  deployment stays in progress until the pipeline running it has stopped and
  cleaned up after it, then records `cancelled`, so no other deployment of the
  application starts while the cancelled one is still at work.
- `commit_hash` is the Git commit being deployed, and `commit_subject` the
  subject line of its message, so a deployment can be told apart from the
  others without looking it up in the repository.
- `image_tag` is the image built from that commit, and `container_id` the
  container started from that image as the new version, which stays only if
  the deployment succeeds. The pipeline records the commit and the tag as the
  build starts, and the container once it starts. `error_message` says why the
  deployment did not succeed: the error of the phase that failed, that the
  deployment was interrupted or cancelled, or that it failed unexpectedly.
- `log_uri` is the path of the deployment's log file, which holds the build's
  output, and `log_size` is that file's size in bytes. The pipeline records the
  path as the build starts, and the size once the build ends or the deployment
  fails after it started. The log itself is not stored in the database.

An index on `application_id` and `started_at` keeps listing an application's
most recent deployments fast. A unique index on `application_id`, over the
deployments that have not finished, gives an application one deployment in
progress at a time: a request for another while one runs is refused, even when
two arrive together. A deployment in progress is not deleted; it is cancelled
first.

## Updating the diagram

The diagram is generated with [paracelsus](https://github.com/tedivm/paracelsus).
After changing a model, regenerate it from the `backend` directory:

```bash
uv run paracelsus inject docs/models.md app.core.database:Base --import-module "app.models:*"
```

The command replaces only the text between the `BEGIN_SQLALCHEMY_DOCS` and
`END_SQLALCHEMY_DOCS` markers, so the rest of this document is kept.
