# Deplocker

**Unlock your deployments.**

Deplocker is a self-hosted platform for running containerized applications on a
server of your own. Describe an application once (where its code lives, which
branch to deploy, the Dockerfile that builds it, the port it listens on, its
environment and its domain), and each deployment you ask for carries it the
rest of the way, from a commit to a running container.

Today it handles accounts and sign-in, organizations and their members,
projects and applications, and the deployments that clone, build and run an
application, each kept on record. Still to come is the way in: routing each
application's domain to its container, which for now only the API and the
other deployed applications can reach.

## How it fits together

Everything you deploy hangs from a single chain of ownership:

**organization → project → application → deployment**

- An **organization** is where people work together. Every member holds a
  role: *members* see everything in it and start and cancel deployments,
  *admins* also shape its projects and applications, and *owners* can delete
  them, deployments included.
- A **project** gathers related applications.
- An **application** is a single service: where its code lives and how it runs.
- A **deployment** is one attempt to ship an application, kept on record.

You sign in with an email and a password, with Google or GitHub, or with a
passkey.

## Deploying an application

A deployment takes an application from its repository to a running container.
It starts when you ask for one and goes through four phases, each recorded as
it starts, so you can follow it as it goes:

1. **Cloning** fetches the latest commit of the application's branch and finds
   its Dockerfile.
2. **Building** builds an image from that commit with BuildKit, and writes the
   build's output to the deployment's log line by line as it arrives, up to
   10 MiB.
3. **Deploying** starts the new version beside the one that serves, as a
   container named `deplocker-app-<application-id>-next`, from the new image,
   with the application's environment variables and its memory and CPU limits.
4. **Health checking** waits until the new version accepts connections on the
   application's port, reaching it by its `-next` name.

Once the new version accepts connections, the switch hands it the application's
name in two renames: the version that serves steps aside as
`deplocker-app-<application-id>-previous`, then the new version becomes
`deplocker-app-<application-id>`. Caddy then routes the application's domain to
its port. The deployment records `success`, and in the same database
transaction the application records the container it now runs, with the domain
and port it is routed by. Last, the previous version is stopped and removed.

The application answers on its domain, through Caddy. A changed domain or port
takes effect with the next deployment, which removes the old route. Caddy keeps
the routes in memory, so the API compares them with the applications' records as
it starts and every 10 seconds, and puts back those a restart of Caddy dropped.

In development Caddy listens on port 8082, and browsers resolve every name under
`localhost` to your machine, so an application with the domain `shop.localhost`
answers at <http://shop.localhost:8082>.

An application's container publishes no port on the host. It joins the
`deplocker-net` network, where Caddy, the API and the other deployed applications
reach it by its name, `deplocker-app-<application-id>`; every deployed
application shares that network, whichever organization owns it. An
application has one deployment in progress at a time, and a request for another
meanwhile is refused.

Over the API, `POST /applications/{id}/deploy` starts a deployment and answers
at once with its record, and `GET /deployments/{id}` shows how far it has come.
`GET /deployments?org_id=<id>` lists every deployment of an organization's
applications, newest first, each with the names of its application and project.
`GET /deployments/{id}/logs?offset=N` returns the lines of its log after byte
`N`, starting from 0: each answer gives the `next_offset` to ask from next, and
says when the log is `complete`. To watch a build as it runs, open a WebSocket
at `/deployments/{id}/logs/live`, which takes the same offset: it sends the
lines so far, then each new one, and closes when the deployment has finished.
`GET /applications/{id}/stats` returns what a running application uses: how many
CPUs, how much memory, and how much it has received and sent since its container
started.

When a phase fails, the deployment records `failed`, with the reason in its
`error_message`: the error of the Git, Docker or Caddy step, such as a branch
that does not exist or a new version that exited. A failed build's own diagnosis is
in the log. The deployment then removes its workspace, where the repository was
cloned, and the new version it started; the image it built stays on the server.
The application's record stays as it was, and the version it names keeps
serving, so an application whose first deployment fails stays `created`. Should
the switch itself fail, or the success fail to be recorded after it, the
version that served takes its name and its route back. Two things can leave a
redeploy's containers under the wrong names instead: a crash in the middle of its switch,
and a Docker daemon that stops answering before the name is given back. The
next deployment then gives the name back to the version the application's
record names and removes the others, and after a crash, so does the API as it
starts.

`POST /deployments/{id}/cancel` stops a deployment within about a second. It
cleans up as a failure does, then records `cancelled`. If the API itself stops
while a deployment runs, the deployment records `failed`, as interrupted, and
cleans up the same way. The switch, though, runs to its end. A cancel requested
during it waits for it, and is refused once the success is recorded; an API
that stops during it lets the switch and the recording of the success finish
first.

The application answers throughout a redeploy. The version that serves keeps
its name until the new one accepts connections, and Docker's DNS on
`deplocker-net` follows the renames, so the next lookup of the name finds the
new version. Connections already open to the previous version stay with it
until it is stopped, once the success is recorded. One limit is accepted by
design: between the two renames, one call to the Docker daemon apart, a lookup
of the name finds nothing, so a client that looks it up at that moment fails to
connect and has to try again.

From the terminal, `deplocker deployments run` deploys an application through
the same pipeline and shows it as a client polling the deployment sees it: each
new status, the build's output, then a summary. A short phase can pass between
two polls unseen, as health checking does below, between `deploying` and
`success`. [Trying an operation by hand](#trying-an-operation-by-hand) explains
where the command runs.

```sh
docker compose exec api deplocker deployments run <application-id>
```

```text
pending
cloning
building
  #1 [internal] load build definition from Dockerfile
  …
deploying
success

Deployment  1db0525a-2dc7-47e4-91e7-103c4589c9ee
Status      success
Commit      23747d9b1faf5562529e10e28369dc3a661db614
Image       deplocker-app-2e2d21d2-4981-4f7e-89d2-a323965d6c7f:23747d9b1faf5562529e10e28369dc3a661db614
Container   c76501ddbad85e38819dd154fde98f210774ee7e190b2dd453c81d39fb157be1
Application running
Took        3.5s
```

`deplocker deployments show`, `logs` and `cancel` read a deployment's record,
read its log and cancel it, given its id, and `logs --follow` prints the lines
as the build writes them. `deplocker deployments restore`,
given an application's id, brings its containers back to the one its record
names, as each deployment does before it starts the new version; it refuses
while a deployment of the application is in progress. When the API starts, it
fails every deployment it finds unfinished, so restarting it, as the
development stack does whenever a backend file changes, fails a deployment the
command is running.

---

## Architecture

Five services make up the stack in [docker-compose.yml](docker-compose.yml).
Caddy is the way in: it serves the web app and the API at one address, the API
under `/api`. In production, [docker-compose.prod.yml](docker-compose.prod.yml)
puts it on the production domain, over HTTPS:

```mermaid
flowchart LR
    browser(["Browser"])
    caddy{{"caddy<br/>HTTPS in production"}}
    ui["ui<br/>nginx · React"]
    api["api<br/>FastAPI"]
    postgres[("postgres")]
    redis[("redis-stack")]
    daemon[["Docker daemon<br/>on the host"]]

    browser --> caddy
    caddy -->|pages| ui
    caddy -->|API calls, under /api| api
    api --> postgres
    api --> redis
    api -->|builds and runs applications| daemon
    api -.->|admin API, over a socket| caddy
```

| Service | Role | Host port |
| --- | --- | --- |
| `caddy` | Hands each request to the right container: a deployed application's domain to that application, and on the platform's own address those under `/api` to `api`, the rest to `ui`. In production it is the server's web server and holds the domain's certificate | `8082` in development; `80`, `443` in production |
| `api` | The REST API ([FastAPI](https://fastapi.tiangolo.com/)) | `127.0.0.1:8080`, in development only |
| `ui` | The web app (React, Vite, Tailwind), served by nginx | None; reached through `caddy` |
| `postgres` | The main database | `5435`, in development only |
| `redis-stack` | Login sessions | `6380`, in development only |

The backend's inner workings are described in
[backend/CLAUDE.md](backend/CLAUDE.md), and its database, table by table, in
[backend/docs/models.md](backend/docs/models.md).

### Why Caddy

Like Dokploy with Traefik, Deplocker brings its own web server: deploying the
stack hands Caddy ports 80 and 443, and with them every request that reaches
the server. It serves the web app, with the API under `/api`, and the deployed
applications. Every application on Deplocker has a domain of its own, and that
domain alone decides which application a request is for. The web server in front must keep a valid
certificate for every one of those domains, and pick up a new route the moment
a deployment needs it, without a restart.

- **HTTPS takes no setup.** Caddy obtains a certificate for every domain it
  serves, renews it ahead of expiry and redirects plain HTTP to HTTPS. There is
  no certbot to install and no renewal job to schedule.
- **Its configuration is an API.** Caddy's admin API accepts a whole new
  configuration, or a change to a single route, while Caddy runs, and applies
  it without dropping a connection. That lets the Deplocker API route an
  application's domain as part of deploying it.
- **It handles domains nobody listed in advance.** With on-demand TLS, Caddy
  obtains a certificate during the first visit to a domain, after asking an
  endpoint whether that domain may have one. For Deplocker, the answer is
  whether an application claims it.
- **Its configuration stays short.** The whole site fits in a dozen lines of
  [caddy/Caddyfile](caddy/Caddyfile).

The two usual alternatives fall short on the second point:

- **Traefik** manages certificates just as well, but its API is read-only.
  Routes reach it through providers: configuration files the platform keeps
  rewriting, or labels on containers, which means handing the internet-facing
  proxy the Docker socket, root access to the host in all but name.
- **nginx** takes changes only by rewriting its files and reloading; an API
  that changes upstreams at runtime is a feature of the commercial NGINX Plus.
  Its certificates come from a separate tool or module, set up alongside it.

Whoever reaches the admin API can rewrite every route, so it listens on no
network at all. It answers on a Unix socket, a file on a volume that only the
`caddy` and `api` containers mount. Caddy shares `deplocker-net` with the
deployed applications, which lets it reach each one by its container name, and
leaves them no way to its admin API.

### Why the Docker socket

Deplocker builds each application into an image and runs it as a container
beside its own, on the server's Docker daemon. The `api` container reaches that
daemon through its socket, `/var/run/docker.sock`, mounted from the host.

Access to that socket is root access to the host in all but name: whoever can
talk to the daemon can start a privileged container with the host's disk
mounted inside. Deplocker accepts the trade-off and confines it:

- **Only `api` holds the socket.** Caddy, which faces the internet, and the web
  app never do.
- **The API alone decides how a container runs.** A tenant chooses the
  repository, the branch, the Dockerfile, the port, the environment variables
  and the domain. The build runs the tenant's Dockerfile and the container runs
  the tenant's code, both unprivileged: nothing a tenant enters reaches the
  options that hand out the host, such as privileged mode, mounted paths,
  devices or the host's network.

The usual alternatives remove less risk than they seem to:

- **A socket proxy**, such as docker-socket-proxy, allows or denies requests by
  endpoint. The API needs the very endpoints that confer root: building images
  and creating containers.
- **Docker-in-Docker** gives the API a daemon of its own, but that daemon runs
  in a privileged container, which is root on the host as well.

---

## Getting started

### 1. Install the tools

You need Docker with Compose v2, GNU Make, [uv](https://docs.astral.sh/uv/) for
Python, and Node.js with npm.

On Linux, the [dev container](.devcontainer/devcontainer.json) brings all of
them except Docker, which it borrows from the host.

### 2. Create the configuration file

Every service reads its settings from one file, `/etc/deplocker/.env`, on your
machine and on the production server alike. Compose won't start without it.
Create it from the template, then fill in the values:

```sh
sudo install -d -o "$(id -un)" -g "$(id -gn)" -m 0700 /etc/deplocker
install -m 0600 backend/.env.example /etc/deplocker/.env
$EDITOR /etc/deplocker/.env
```

### 3. Install dependencies and enable the Git hooks

```sh
make install
git config core.hooksPath .githooks
```

The hooks are described under [Checks](#checks).

### 4. Start the stack

```sh
make dev
```

This builds the images if they are out of date, starts the backend containers
in the background and waits until the API reports healthy, then hands the
terminal to the Vite dev server, which reloads the page as you edit.

- Web app: <http://localhost:5173>
- API: <http://localhost:8080>, with interactive docs at
  <http://localhost:8080/docs>

<kbd>Ctrl</kbd>+<kbd>C</kbd> stops Vite, and `make stop` stops the
containers.

### Everyday commands

Every command is a [Makefile](Makefile) target, and `make help`, or `make`
alone, lists them all with what each one does.

| Command | What it does |
| --- | --- |
| `make dev` / `make stop` | Start or stop the development stack |
| `make restart` / `make restart-https` | Stop the containers, then start the stack again as `make dev` or `make dev-https` does |
| `make dev-https` | The same, over HTTPS, for trying passkeys (see below) |
| `make preview` | Run the whole stack in containers, the web app's production build included, at <http://localhost:8082>; `make stop` stops it too |
| `make format` | Format the code and fix the lint errors Ruff can fix |
| `make backend-test` | Run the backend tests in a separate, throwaway stack; clear it away afterwards with `make test-clean` |
| `make frontend-test` | Run the frontend tests |
| `make clean` | Remove the containers and their images, so the next start rebuilds them |

### Trying passkeys over HTTPS

`make dev-https` serves the web app at <https://lvh.me:5173> and forwards
API calls through Vite at `/api`, so passkeys are created against a real domain
over HTTPS, just as in production. `lvh.me` is a public domain that points back
to `127.0.0.1`.

The certificate comes from [mkcert](https://github.com/FiloSottile/mkcert).
Install mkcert, then once per machine:

```sh
mkcert -install                  # create a local certificate authority and trust it
cd frontend && mkcert lvh.me     # write lvh.me.pem and lvh.me-key.pem
```

Restart the browser afterwards so it picks up the new authority. On Linux,
Firefox and Chrome trust it only if `certutil` (package `libnss3-tools`) was
installed before `mkcert -install`. Git ignores the `.pem` files.

---

## Trying an operation by hand

The tests check each operation against samples written for them. The
`deplocker` command puts the same operation to work on the real thing: a
repository of yours, a branch that may not exist, a URL the platform should
refuse. Each of its commands runs one operation through the platform's own
code and shows the outcome, so what you see is what the platform does.

With the stack running, call it inside the `api` container, where the platform
itself runs:

```sh
docker compose exec api deplocker git clone https://github.com/octocat/Hello-World --branch master
```

```text
Commit      7fd1a60b01f91b314f59955a4e4d4e80d8edf11d
Subject     Merge pull request #6 from Spaceghost/patch-1
Took        1.4s
```

`deplocker auth confirmation-link <username-or-email>` prints the link that
confirms a new account, so you can follow a signup to its end without a mailbox.

When an operation fails, the command prints the reason and exits with status 1.
`deplocker --help` lists the commands, and `--help` after any of them describes
its options. On the production server, the same commands run in its `api`
container: `docker exec deplocker-api deplocker …`.

---

## Checks

Every check is a Make target, and the Git hooks and CI call the very same
targets, so a check gives the same verdict on your machine as in CI.

| Hook | What it does |
| --- | --- |
| `pre-commit` | Lints the parts with staged changes, through `make frontend-lint` and `make backend-lint`: ESLint, Prettier and the TypeScript compiler for the frontend, Ruff's format check and mypy for the backend, run in its test image. When models or migrations are staged, it also checks that the migrations build the schema the models describe. |
| `pre-push` | Rejects pushes to `master`, so changes reach it only through a pull request |

The hooks only report problems; they never rewrite your code. Formatting is
fixed with `make format`. Git skips the hooks with `--no-verify`, and they stay
silent in a clone that has not enabled them.

---

## CI/CD

A single workflow, [.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml),
runs on every push to every branch. Its `ci` job runs on GitHub's runners
unless the repository variable `CI_RUNNER` names others: `self-hosted` moves it
onto the production server, which is a self-hosted runner. The `cd` job always
runs on the production server, and only while `CI_RUNNER` is `self-hosted`,
since it deploys the images `ci` built on that machine. Switching takes no
commit:

```sh
gh variable set CI_RUNNER --body self-hosted   # build, test and deploy on the server
gh variable delete CI_RUNNER                   # build and test on GitHub's runners
```

**Build & Test** (`ci` job):

1. Checks each part the push changed. Frontend: lint, type check, tests.
   Backend: lint, type check, a check that the migrations match the models,
   and tests. A new branch or a force push checks both.
2. Removes the backend test stack, even after a failed check, along with the
   containers the Docker tests left behind and their `deplocker-test-*` images,
   since a self-hosted runner reuses its workspace and its Docker daemon for
   the next run.
3. Builds the `api` and `ui` images and publishes them to the GitHub Container
   Registry, tagged with the commit SHA and `latest`.

**Deploy to production** (`cd` job) runs on `master` only, once `ci` has
succeeded on the production server. It restarts the stack on the images `ci` built from the same commit
on the same machine, then gives the API up to three minutes to report healthy,
failing the job otherwise. Last, it reloads Caddy with the commit's Caddyfile,
which Caddy applies without a restart, and puts the deployed applications'
routes back, since the reload drops them.

No application secret passes through the workflow: the server's configuration
lives in `/etc/deplocker/.env`, written by hand. Its `PROD_FRONTEND_URL` is also
the address Caddy serves, so its domain needs a DNS record pointing at the
server, and no other program on it may hold ports 80 and 443. `PROD_PUBLIC_URL`,
the API's address, is that same URL followed by `/api`.

**Reading the API's log.** `docker logs deplocker-api` shows one JSON object per
line. Every answer of the API carries an `X-Request-ID` header, and the lines
logged for that request hold the same value as `request_id`, so the header of a
failed request finds them:

```sh
docker logs deplocker-api 2>&1 | grep <request-id>
```

The lines logged while a deployment runs hold its id as `deployment_id`, and the
`request_id` of the request that started it.

---

## License

[Apache License 2.0](LICENSE). Attribution requirements are in [NOTICE](NOTICE).
