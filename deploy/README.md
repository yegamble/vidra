# Deploying Vidra (dev-remote / QA / staging / production)

Canonical environment matrix: [`.ralph/specs/environments.md`](../.ralph/specs/environments.md).
This directory holds the reference single-host deployment: the meta-repo compose
stack plus a production overlay, behind Caddy for TLS.

| File | What |
|---|---|
| [`../docker-compose.prod.yml`](../docker-compose.prod.yml) | Production overlay: loopback binds, GHCR images, restart policies, log caps, resource limits, named volumes, Caddy. |
| [`Caddyfile`](./Caddyfile) | **Template.** Single-origin TLS reverse proxy (path routing to api/frontend). `vidra setup` renders it to `deploy/Caddyfile.local` — the real domain and ACME settings go there, at the `# vidra:global-options` / `# vidra:tls` markers. |
| `Caddyfile.local` | **Generated, gitignored, and the only file mounted into the caddy container.** Must exist before `up -d`: a missing bind-mount source is created by Docker as a directory and Caddy crash-loops on it. `deploy.sh`, `rollback.sh` and `restore.sh` all refuse to start without it — except under `VIDRA_TLS_MODE=external`, where there is no caddy service to mount it into. |
| [`lib.sh`](./lib.sh) | **Sourced, not run.** The one copy of `env_get`, `is_true` and the compose-chain assembly. Every script below builds the SAME `-f` chain and `--profile` set from the env file through it. |
| [`compose.sh`](./compose.sh) | `docker compose` against that chain: `./deploy/compose.sh ps \| logs -f \| config -q \| down`. Gates nothing — use it to read and to stop, `deploy.sh` to change. |
| [`deploy.sh`](./deploy.sh) | pin checkouts → dump → pull → gated migrations → up → Caddy reload → probe (api, frontend **and the edge**). Mode-aware: `VIDRA_TLS_MODE` decides which of those still apply, and every skip is printed. |
| [`make-bundle.sh`](./make-bundle.sh) | **Release-time, not host-time.** Assembles `vidra-bundle_<tag>.tar.gz`: this deployment tree plus the six files a deploy needs out of vidra-core, at the same relative paths a checkout has them. Deterministic; `install.sh` unpacks it instead of cloning. |
| [`rollback.sh`](./rollback.sh) | Rewrite the image tags, pull, restart, re-probe. |
| [Large upload processing](./UPLOAD-NORMALIZER.md) | Verify and install the private host processor, qualify 20 GiB resumable uploads and rehearse recovery. |
| [Direct S3 uploads](./S3-DIRECT-UPLOADS.md) | Qualify browser uploads to a private bucket and drain active sessions before rollback. |
| [`backup.sh`](./backup.sh) | `pg_dump -Fc` → gzip → **config archive** → optional off-site → retention → success marker. |
| [Snapshot console](./SNAPSHOT-CONSOLE.md) | Browse backup dates, create an install snapshot, preview a rollback or retire a recovery point in a private browser session. |
| [`restore.sh`](./restore.sh) | **Destructive.** Drop, recreate, `pg_restore -j4`, migrate, re-probe. |
| [`provision.sh`](./provision.sh) | Host prep, idempotent, as root: swap, service user, `/opt/vidra`, log cap, unattended-upgrades, backup timer (installed **and verified**). Warns about sshd and the firewall; edits neither. |
| [`cloud-init.yaml.example`](./cloud-init.yaml.example) | The same, as provider user-data, for a host that does not exist yet. Pure ASCII on purpose. |
| [`vidra-backup.service`](./vidra-backup.service) / [`.timer`](./vidra-backup.timer) | systemd units for the nightly backup. `provision.sh` installs them. |
| [`peertube-source-sync.sh`](./peertube-source-sync.sh) | Migration window only: refresh the PeerTube source snapshot the importer reads — restore beside the live copy, verify the read-only grants, swap by rename. Optional daily [`service`](./vidra-peertube-source-sync.service) / [`timer`](./vidra-peertube-source-sync.timer); **not** installed by `provision.sh`. See [peertube-migration.md §3](../docs/peertube-migration.md#refreshing-the-snapshot). |

**The `vidra` CLI wraps these 1:1.** `vidra deploy | rollback | backup | restore |
release` exec the script of the same name with `ENV_FILE` injected and your terminal
attached, and return its exit code unchanged — same gates, same refusals, no second
copy of any of them; `vidra logs` / `restart <service>` / `status` go through
`compose.sh`. [`../install.sh`](../install.sh) installs it from vidra-core's release
assets (checksum verified); `make build-vidra` in `vidra-core` still builds one for a
release cut before those assets existed. **The scripts below remain the source of
truth** — every rule documented here is enforced in them, not in the CLI.

---

## First boot — do these in order

**The first admin is claimed, not registered.** This used to be a race: the api
granted the admin role to whichever account was created while the `users` table
was empty, on every signup path, so a signup bot that beat you to the first
registration owned your instance. It does not work that way any more
(`vidra-core/internal/auth/ownerclaim.go`). While the instance is unclaimed —
empty `users` table plus an unredeemed token — **every** signup path answers
`403 owner_claim_required`, and the only way in is a one-time token the api
mints at boot and prints to its own log (`vidra claim` reads it for you).

1. **Bring the stack up** and confirm `/readyz` is 200 — see
   [First bring-up](#first-bring-up) below. `vidra setup` prints these same two
   steps at the end of its run, for the same reason they are here: generating an
   env file otherwise leaves you two commands away from an instance nobody can
   log into.
2. **Get the claim link with `vidra claim`**, on the server, in a terminal, from
   the deployment directory:
   ```bash
   cd /opt/vidra && vidra claim
   ```
   It prints `<PUBLIC_BASE_URL>/setup/claim#token=<token>` (`PUBLIC_BASE_URL`
   comes from the env file); open that link. It reads the token out of the api
   log through `compose.sh` and takes the **newest** matching line, because every
   api restart mints a fresh token and *invalidates* the previous one — which is
   what turns a token copied ten minutes and one deploy ago into a confusing
   `owner_claim_invalid`. Run it again after any api restart.

   `vidra claim` prints **only to a terminal**: the token is a one-time admin
   credential, so a pipe, redirect or CI step is refused rather than allowed to
   write it into a log that outlives the claim window. Over SSH, a remote command
   needs `ssh -t <host> 'cd /opt/vidra && vidra claim'` (or log in first and run
   it). That is also why cloud-init and `deploy.sh` only *point* at it and never
   run it. No token found means the owner is probably already claimed or the api
   has not started — check `vidra status`.

   **Fallback — a host without `vidra claim`** (`vidra` v0.7.5 and earlier does
   not have it; `install.sh` fetches the CLI from the release assets):
   ```bash
   ./deploy/compose.sh logs api | grep -E 'FIRST-RUN SETUP REQUIRED|OWNER STILL UNCLAIMED'
   ```
   Take the **last** line: the token is the text after the final `: `. The first
   message is logged on a fresh instance, the second on a restart of an instance
   that has users but was never claimed; both mint a new token. Use `compose.sh`,
   never a bare `docker compose logs api` — on a deployment host the bare form
   auto-loads `docker-compose.override.yml` and addresses a different project than
   the deploy scripts do. Then open `https://<your domain>/setup/claim` and paste
   the token (the link `vidra claim` prints just carries it in the URL fragment).
3. **Redeem it** in the UI at that link, or directly:
   ```bash
   curl -X POST https://example.com/api/v1/setup/claim-owner \
     -H 'Content-Type: application/json' \
     -d '{"token":"<the token>","username":"...","email":"...","password":"..."}'
   ```
   Only the token's **hash** is stored, so a lost token is re-minted (restart the
   api), never recovered.
4. **Verify you actually got admin** before you trust it:
   `GET /api/v1/admin/system` with your access token must return 200 (a
   non-admin gets 403), and `/admin` in the UI must render.
5. **Decide your registration policy.** `REGISTRATION_ENABLED=false` is still the
   right default for a private launch, but it is now a *policy* choice, not the
   thing standing between a bot and your admin account — set it to `true`
   (optionally with `REGISTRATION_REQUIRE_APPROVAL=true`, which files signups
   into the admin approval queue instead of creating accounts) and `up -d` again
   when you want the doors open.
6. **Announce the domain.**

> An instance that already has users and no outstanding token is *implicitly
> claimed* and never mints one — upgrading an existing install does not suddenly
> print a bootstrap credential. The inverse also holds and is deliberate: if
> users exist but the owner was never claimed, the api re-mints on **every**
> boot, so an unclaimed token sitting in an old log can never stay a live admin
> credential.
>
> `OWNER_CLAIM_TOKEN` pins the mint to a fixed value for test harnesses.
> `config.validate()` **refuses it in production**; it is not an operator knob.

---

## Four things a real deploy hit (2026-08-23)

All four are silent-failure-shaped, which is why they are here rather than in a
commit message.

### `env/production.env` is docker-compose format, NOT shell — never `source` it

`vidra setup` generates `VIDRA_COMPOSE_PROFILES=core frontend`: unquoted, with a
space. Compose's `--env-file` parser reads that as the literal string
`core frontend`, which is correct. A shell that `source`s the same file sets
`VIDRA_COMPOSE_PROFILES=core` and then tries to **execute `frontend`**.

Writing deploy automation that sources this file is the natural thing to do and
it is wrong. Parse it as `KEY=VALUE` with the value taken literally, or hand it
to `docker compose --env-file` / `docker run --env-file`, which already do. The
same applies to any value with a space — a multi-word `INSTANCE_NAME` behaves the
same way.

Worse, the failure is quiet: a `set -e` script that pipes its output to `tail`
reports the pipeline's exit status, so a run that died on line 1 exits 0 and looks
like a run that found nothing to do. Capture to a file and check the status
separately.

### `git` in `/opt/vidra` must run as the `vidra` user, not as root

`install.sh` clones as root; `provision.sh` then creates the service user and
chowns the tree to it. After that, `git` as root refuses with *"detected dubious
ownership in repository at '/opt/vidra'"* and does nothing.

That refusal is safe on its own. What is not safe is mixing it with file-level
edits, because those still succeed:

```bash
# WRONG — the sed lands, the checkout does not, and nothing says so
sed -i 's/^VIDRA_CORE_TAG=.*/VIDRA_CORE_TAG=v0.3.0/' env/production.env
git checkout v0.3.0            # fatal: dubious ownership

# RIGHT — one command, as the owner, does both halves in the safe order
sudo -u vidra ./deploy/pin-release.sh v0.3.0
```

The first form leaves the env file naming a release the tree is not on. `vidra
deploy` will happily pull those images and run them against the previous
revision's compose files. [`pin-release.sh`](./pin-release.sh) moves the tree
first and rewrites the pins second, so a refused checkout leaves the pins
alone; it snapshots the env file outside the checkout before touching it; it
sets each `VIDRA_*_TAG` to the tag `releases/<tag>.json` pairs that component
at, so a core-only release pins correctly (see "Everyday operations"); and it
**refuses to run as root** before its first git command.

**Do not switch the refusal off.** Adding `safe.directory` for root makes
root's `git fetch` succeed in a checkout it does not own, and every object it
writes is one the deploy user cannot — the next `deploy.sh` then dies inside
its own `git fetch` with "insufficient permission for adding an object", one
shell and one day away from the command that caused it. That is how beta
accumulated 74 such objects. If a root `~/.gitconfig` on your host has the
entry, remove it:

```bash
sudo git config --global --unset safe.directory /opt/vidra
```

### Nothing publishes a Postgres port, so host tooling cannot use `postgres:5432`

The prod overlay's loopback discipline means Postgres, Redis and search publish
**nothing at all** — that is the point (see *Firewall* below). The service name
`postgres` only resolves inside the compose network, so a tool run on the host
with a `DATABASE_URL` copied from the env file cannot connect, and the error is a
DNS failure rather than anything about ports.

Either run the tool inside the network:

```bash
docker run --rm --network vidra_default --env-file env/production.env <image> …
```

or resolve the container address and repoint the DSN at it:

```bash
docker inspect vidra-postgres-1 \
  --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'
```

Prefer the first: it uses the same env parsing as the stack, and the address is
not stable across recreates.

### Run the shipped PeerTube importer from the admin page

For the full sequence, including a read-only snapshot, Backblaze B2, reuse of
existing HLS/storyboards, reconciliation and cutover, follow the
[PeerTube migration guide](../docs/peertube-migration.md).

The release API image contains the importer and its worker. The standalone
`peertube-import` executable is not distributed; no Go build or copied binary
is needed for the supported operator path. Configure the source with the
released `vidra` CLI, then launch the import at `/admin/import-peertube`:

```bash
vidra setup --template env/production.env.example --output env/production.env \
  --non-interactive --yes --no-caddy --peertube \
  --peertube-source-url @/secure/path/peertube-readonly-dsn \
  --peertube-source-storage local --peertube-source-local-root /peertube-source \
  --peertube-media-mode copy
```

The DSN file must be private and name a least-privilege source role with SELECT
access only. Use an approved source snapshot/replica and retain its database,
configuration and media. For local media, add the source mount to
`x-core-prod-volumes` in `docker-compose.prod.yml`, alongside its existing
volumes, so both the API and optional split worker can read it:

```yaml
  - /absolute/path/to/source-media:/peertube-source:ro
```

Keep the original media/scratch volumes and migration guards. Run
`./deploy/deploy.sh`, sign in as admin, choose **Copy** and the intended conflict
policy, and click **Preview (dry run)** before **Start import**. Preview persists
its run/report and temporarily probes destination storage; it does not import
catalogue rows. Review conflicts, unsupported families, failed counts and
no-media counts: a run reaching `done` alone does not establish success.
Reload the page to verify the persisted report; repeat after reconciliation.

An unsupported or undetectable source schema is a prerequisite to resolve,
not a reason to compile a separate importer or automatically override a guard.
COPY independence requires reconciling counts/IDs/media hashes and successfully
playing the required samples after disconnecting the disposable source database
and unmounting its media. Reference mode keeps the canonical source store as a
permanent playback dependency.

The [environment template](../env/production.env.example) documents source S3,
media modes and conflict policies. Preserve the source inventory, omitted-data
dispositions and cutover decisions required by the release-readiness record.

## Host prerequisites

Python 3 is required by the checkout hygiene preflight. Before any component
fetch, `deploy.sh` and `rollback.sh` refuse an invoking user other than the
checkout owner, foreign-owned Git metadata (including nested checkouts and
worktree common metadata), and stray copies of environment files. A copy is
matched by shape, not by a fixed suffix list: `.env.bak`, `.env.backup`,
`.env.bak2`, `.env.old`, `.env.orig`, `.env.save`, `.env.copy`, an editor's
`.env~` or `.env.swp`, and date- or number-stamped forms like
`.env.2026-09-10`. Templates and framework config are not copies and stay
legal, including `.env.example`, `.env.template` and Next.js's `.env.local`.
A directory the deploy user cannot read is reported as a gap in the scan
rather than aborting it, at the same severity as a stray file. These checks report paths, never secret contents,
and do not change ownership or delete files. Run Git updates as the deploy user,
for example `sudo -H -u vidra git -C /opt/vidra fetch origin`. Every finding in
a run is reported together, with one repair command that covers the whole
metadata tree, so a checkout with many foreign-owned objects costs one repair
rather than one preflight run per object:

```bash
python3 deploy/checkout-hygiene.py check "$PWD"
```

**A stray environment backup does not stop `rollback.sh`.** It is printed as a
warning there and nowhere else. The severity split follows what each finding
actually predicts: unwritable Git metadata breaks the component fetch both
scripts perform, so it stays fatal everywhere and fails before the tag pins are
rewritten; a rollback commits nothing, so a file whose *name* matches a backup
pattern cannot affect it, and a hygiene lint must never decide how long an
outage lasts. A deploy is the moment to fix the host, so `deploy.sh` keeps
every finding fatal. To see what a rollback would tolerate:

```bash
python3 deploy/checkout-hygiene.py check "$PWD" --env-backups warn
```

Before manually editing environment settings, create a protected copy with:

```bash
bash deploy/backup-env.sh
# For another env file or a dedicated backup volume:
ENV_FILE=env/staging.env VIDRA_ENV_BACKUP_DIR=/srv/vidra-env-history bash deploy/backup-env.sh
```

The command prints its unique snapshot path. It defaults to
`$HOME/.local/state/vidra/env-history`, requires a location outside the checkout,
and creates files with mode 0600 in a directory with mode 0700 owned by the
invoking user. Rollback uses this same command and restores that exact snapshot
if pre-restart validation or image pulls fail. Snapshots are retained after
success, without automatic pruning; include this directory in the operator's
secret backup and retention policy. Move old stray env copies to private storage
outside the checkout before deploying. Existing `backups/env-history` produced
by the Go CLI is a separate legacy history format and is not migrated or pruned
by this command. This does not change the database/config archive backup policy.

These guards cannot prevent an operator from manually running root-owned Git
commands or copying secrets afterward. They stop the next deploy before it
fetches components or touches the running stack. Media persistence and catalogue
reconciliation belong to `vidra-core`; these host checks do not certify playback.

`ufw`, `unattended-upgrades` and SSH hardening are not mentioned anywhere else in
this repo, and one of the items below (the DOCKER-USER warning) is the reason a
host firewall will *not* save you.

### The short version: `deploy/provision.sh`

Everything in this section except Docker itself is applied by one idempotent
script:

```bash
sudo ./deploy/provision.sh          # asks once, then applies
sudo ./deploy/provision.sh --yes    # no prompt (cloud-init, CI, re-runs)
```

It does the swapfile **and** its `/etc/fstab` line, the `vidra` service user in
the `docker` group, `/opt/vidra` with the right owner, the daemon log cap,
`unattended-upgrades`, and the backup timer — which it then *verifies* with
`systemctl is-enabled`/`is-active` and prints the next elapse for. Re-run it
after enabling a compose profile and it re-prints the firewall requirements for
the profiles you actually have on.

It **never** edits sshd and it opens **no** ports; both are checked and
reported. It **never** overwrites an `/etc/docker/daemon.json` that says
something else — it prints the keys to merge. Those refusals are the point: the
first two are how a host gets locked out or silently left open, and the third is
a much bigger outage than uncapped logs.

For a host you have not created yet, [`cloud-init.yaml.example`](./cloud-init.yaml.example)
is the same thing as provider user-data: paste it into the "user data" box, edit
the SSH key, and the server comes up already provisioned. It is deliberately
pure ASCII (DigitalOcean rejects non-ASCII user-data, silently) and meta-ci
asserts that it stays that way.

**The manual steps below remain the source of truth** and are worth reading
before you run the script — they say *why*, and the script only says *what*.
Follow them by hand on a non-apt host, which `provision.sh` refuses rather than
half-provisions.

### Docker

- **Docker Engine ≥ 24** and **Compose ≥ 2.24**.
  - The ≥ 2.20 floor comes from `docker-compose.yml:23`, which uses the
    top-level **`include:`** key to pull in `vidra-core/docker-compose.yml`. An
    older Compose fails with a cryptic "unsupported field" parse error and no
    hint that the version is the problem.
  - The floor is **2.24**, not 2.20, because `docker-compose.prod.yml` uses the
    **`!reset` / `!override` merge tags**. Compose *merges* sequence fields
    across a `-f` chain, so a plain `ports: []` in the overlay appends nothing
    and the base file's `0.0.0.0:5432` publish survives. `!reset` is what
    actually closes the port. On an older Compose the tags are ignored and
    **Postgres, Redis and the search service stay exposed to the internet** —
    verify with the `nmap` check below rather than trusting the version string.
  - `deploy/deploy.sh`, `deploy/rollback.sh` and `deploy/restore.sh` each parse
    `docker compose version --short` and **refuse to run** below 2.24, because
    that failure mode is silent: nothing errors, the deploy reports success, and
    the database is on the public internet.
- `sudo systemctl enable --now docker` — `restart: unless-stopped` does nothing
  if the daemon itself does not start at boot.
- Cap the daemon's logs. The default `json-file` driver is **unbounded**, and the
  api emits a structured JSON line per request onto the same disk as Postgres
  and the media volume:
  ```bash
  cat >/etc/docker/daemon.json <<'EOF'
  {"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"5"}}
  EOF
  systemctl restart docker
  ```
  (`docker-compose.prod.yml` also sets a per-service cap; the daemon default is
  the backstop for anything started outside the compose stack.)

### Firewall

- **Use a DigitalOcean Cloud Firewall.** It sits outside the droplet, in DO's
  network, and is the only control Docker cannot bypass. Allow inbound TCP
  **22** (from your admin IP only), **80** and **443** (`0.0.0.0/0, ::/0` — port
  80 is required for the ACME HTTP-01 challenge). Deny everything else; leave
  outbound open.
- **Two more ports, but only with the profiles that need them.** The prod
  overlay resets every other publish to nothing, and deliberately does *not*
  reset these two, because remote peers dial them directly and a reverse proxy
  cannot stand in front of either:

  | Port | Open it when | Why it cannot be loopback |
  |---|---|---|
  | **1935/tcp** | `VIDRA_COMPOSE_PROFILES` contains `media` | RTMP ingest. OBS on a creator's laptop connects to it from the internet. |
  | **1936/tcp** | …contains `rtmps` | RTMPS ingest (TLS front for the stream key; needs `media` too). Same reason as 1935. Once every encoder uses RTMPS you may close 1935. Certificate options and the renewal timer (`deploy/vidra-rtmps-certs.timer`, runs `deploy/sync-rtmps-certs.sh`): `env/production.env.example`. |
  | **4001/tcp+udp** | …contains `ipfs` | libp2p swarm. Peers dial in; a node nobody can reach only ever pushes. |

  These stay **closed** on an instance that has not enabled those profiles, which
  is the default. `deploy/provision.sh` reads the profiles out of your env file
  and prints exactly the list your firewall needs, so re-run it after changing
  them rather than working it out again. meta-ci renders the overlay with
  *every* optional profile enabled and fails if anything other than caddy 80/443,
  rtmp 1935 and ipfs 4001 faces the network — that allow-list is the contract,
  and a new service wanting a host port has to argue for it there first.
- **A host `ufw` does NOT filter Docker-published ports.** Docker installs its
  own `DOCKER-USER` iptables chain and it is traversed *before* ufw's rules, so
  `ufw deny 5432` has no effect on a container publishing 5432. Running ufw as
  defence-in-depth for non-Docker services is fine, but do not believe it is
  protecting the stack.
- **The real control is the loopback binds in `docker-compose.prod.yml`.**
  Postgres, Redis and search publish nothing at all; api and frontend publish on
  `127.0.0.1` only. Verify from **another host** after bring-up:
  ```bash
  nmap -Pn -p 22,80,443,3000,5432,6379,8080,8081 <droplet-ip>
  ```
  Only 22/80/443 may be open. If 5432 or 6379 answer, the prod overlay is not
  being applied (wrong `-f` chain, or a Compose older than 2.24).

### OS

- `unattended-upgrades` for security patches:
  `apt-get install -y unattended-upgrades && dpkg-reconfigure -plow unattended-upgrades`.
- SSH key-only: in `/etc/ssh/sshd_config` set `PasswordAuthentication no` and
  `PermitRootLogin no`, then `systemctl restart ssh`. Confirm you can still log
  in **from a second terminal** before closing the first.
- A **4 GB swapfile**. It is the difference between a slow transcode and an
  OOM-killed Postgres:
  ```bash
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
  ```
- Create an unprivileged deploy user in the `docker` group (`adduser
  --disabled-password vidra && usermod -aG docker vidra`) and clone to
  `/opt/vidra`. Note that membership in `docker` is equivalent to root on the
  host — that is inherent to Docker, not to this setup.

### Sizing

ffmpeg runs **inside the api container** (`vidra-core/Dockerfile:39` installs it
there), so the droplet is sized for transcoding, not for web serving. One
`TargetAll` job on a 1080p source is **12 full-source encode passes**: four HLS
ladder rungs, four trick-play I-frame encodes and four progressive web videos.
Expect roughly 1.5–2.5× source duration of wall clock on 4 vCPU at
`-preset veryfast`.

| Launch profile | Droplet | Why |
|---|---|---|
| Small / private (<50 users, occasional uploads) | **Premium AMD 4 vCPU / 8 GB / 160 GB — ~$63/mo** | The floor. New production templates set `API_CPUS=3.0`, `API_MEM_LIMIT=4g`, `POSTGRES_SHARED_BUFFERS=512MB`, `POSTGRES_EFFECTIVE_CACHE_SIZE=3GB`. Older env files need these explicit values: **Docker refuses to start a container whose `cpus` exceeds the host core count**. |
| Public launch | **Premium Intel 8 vCPU / 16 GB / 160 GB — ~$168/mo** | Explicitly raise `API_CPUS=7.0`, `API_MEM_LIMIT=6g`, `POSTGRES_SHARED_BUFFERS=2GB`, `POSTGRES_EFFECTIVE_CACHE_SIZE=6GB`. These are also the overlay's fallbacks when keys are absent. Transcoding takes seven cores and leaves one for the API and Postgres. Roughly halves upload-to-playable time. |
| + ClamAV (`MALWARE_SCAN_ENABLED=true`) | **add 2 GB RAM** | `clamd` loads the full signature database into memory: ~1.5–2 GiB resident, and it OOM-kills on a small host. |

**Do not use a 2 GB droplet.** Even though production *pulls* images (so
`next build` never runs on the box), Postgres + api + frontend + search + Caddy +
one transcode needs ~4 GB before ClamAV.

Runtime levers that need no restart (admin UI → instance settings): set
`transcoding_threads` to vCPU−1 and keep `transcoding_concurrency` at 1. Raising
concurrency multiplies both CPU **and** scratch disk.

**Splitting the transcoders off the API.** `API_CPUS` sizes one container that
both serves HTTP and runs ffmpeg, which is why it is so large. Setting
`EXTRA_COMPOSE_PROFILES=worker` and `API_ROLE=api` in the env file moves every
background worker — ffmpeg included — into separate `worker` containers running
the same image, so `API_CPUS`/`API_MEM_LIMIT` can shrink to a web-serving
envelope and `WORKER_CPUS`/`WORKER_MEM_LIMIT` take the transcoding budget
(`--scale worker=N` for more). The two still have to fit the host together, and
**`API_ROLE=api` with no worker container running means nothing transcodes,
imports or sweeps at all** — there is no interlock. Optional; the single-container
topology remains the default and the supported one. See
[vidra-core operations](../vidra-core/docs/operations.md#splitting-the-api-and-the-workers).

### Storage

- **Media → DO Spaces.** `STORAGE_S3_ENDPOINT=nyc3.digitaloceanspaces.com` —
  host only, **no scheme**; a `://` is rejected at `internal/storage/s3.go:74-76`.
  Also set `STORAGE_S3_REGION=nyc3`. `USE_SSL=true` / `FORCE_PATH_STYLE=false`
  are already the right compose defaults. Pre-create the bucket.
- **Transcode scratch → a Block Storage volume**, mounted at the host path
  backing the `transcode_tmp` named volume. The overlay sets `TMPDIR=/scratch`,
  which redirects all nine `MkdirTemp`/`CreateTemp` sites at once — including a
  full uncompressed PCM wav for Whisper and a full second encode for VP9. Budget
  **~4 × `UPLOAD_MAX_SIZE` × `transcoding_concurrency`**; with the default
  `UPLOAD_MAX_SIZE=2G` that is ~8 GB per concurrent job. Without a separate
  volume this lands under `/var/lib/docker` on the same root disk as Postgres.
- **Backups → a second Spaces bucket in a different region** (`fra1` if media is
  in `nyc3`). A dump that only exists on the droplet dies with the droplet.
- **`STORAGE_BACKEND=local` needs the `media_data` volume** from the prod
  overlay. Without it the default root resolves to `/app/data/media` on the
  container writable layer, and `up -d` destroys the media while the Postgres
  rows survive pointing at nothing.

### Managed Postgres — not at launch

`internal/store/store.go:53` hardcodes `MaxConns=10` *after* `ParseConfig`,
silently discarding `pool_max_conns` from the DSN. Core 10 + search 10 + a 4-conn
import pool = 24 connections, above the smallest DO Managed plan's cap. Run the
bundled Postgres 18 with the nightly dump to Spaces; migrate to Managed once a
`DATABASE_MAX_CONNS` knob exists. The DSN indirection is already in place —
setting `DATABASE_URL` (with `sslmode=require`) in the env file overrides the
constructed compose default for core, search **and both migration one-shots**.
It is a single variable: the search migrator carries its `vidra_search_migrations`
ledger name (and the `public` schema it lives in) in the binary, so it no longer
needs the separate `SEARCH_MIGRATE_DATABASE_URL` that existed only to append
`&x-migrations-table=…`.

**That tolerance is the *search* migrator's alone.** `vidra-search`'s
`internal/dbmigrate` normalizes a DSN that still carries
`x-migrations-table=vidra_search_migrations` (it strips it) and *refuses* one
naming a different table or moving the schema (`search_path`, `options`).
`vidra-core`'s migrator does neither: it hands the DSN to golang-migrate
verbatim, and that driver reads `x-migrations-table` itself — so a
`DATABASE_URL` carrying the search ledger name would make **core** write its
version counter into `vidra_search_migrations`. Keep the shared `DATABASE_URL`
free of migrator parameters.

---

## First bring-up

### One-command install

```bash
curl -fsSL https://raw.githubusercontent.com/yegamble/vidra/main/install.sh | sh
```

[`../install.sh`](../install.sh) does everything down to `vidra setup`: detects the
platform (Linux amd64/arm64; on macOS it prints the dev quick start and stops),
installs `curl`, Docker Engine and the Compose v2 plugin from **Docker's own apt
repository** when they are missing, resolves the newest vidra-core release whose
release record (`releases/<tag>.json`) is on this repo's `main` — so merging the
record is what publishes a release to installers —
downloads that release's `vidra-bundle_<tag>.tar.gz`, verifies it against the
release's `SHA256SUMS` and unpacks it into `/opt/vidra`, then downloads
`vidra_<tag>_linux_<arch>` the same way — **refusing to install either on a
checksum mismatch** — and hands the terminal to `vidra setup`.

**No git.** The bundle is a complete deployment tree: the compose files, the
`deploy/` scripts, the env templates, and `vidra-core/docker-compose.yml` plus
the files it bind-mounts, at exactly the paths a checkout would have them. Its
root carries `vidra-bundle.manifest`, which is how `deploy.sh` and `rollback.sh`
recognise the tree (they skip the component-checkout sync, which has nothing to
sync, and read the expected schema version from the manifest instead of from a
`migrations/` directory the bundle deliberately does not ship).

For individually approved IPFS publication, the bundle includes the reference
tools in `deploy/ipfs-reference/`. From the unpacked tree, follow the
[offline node installation](ipfs-reference/runtime/README.md), the
[manifest preparation guide](ipfs-reference/PREPARATION.md) and the
[publisher build and verification steps](ipfs-reference/publisher/README.md).
Building the publisher requires Go 1.22 or later and uses the bundled source.
Installing the offline services is an explicit operator step.

**The clone path is still there**, and is reached two ways: `--git`, and a
release that carries no bundle asset — every release cut before the bundle
existed, which must keep installing. Both say so. That path is the old one
exactly: clone this repo, run `./bootstrap.sh` with `VIDRA_REF` set so all three
component checkouts are pinned to the release — each at the tag the release
record pairs it at (`VIDRA_CORE_REF`/`VIDRA_USER_REF`/`VIDRA_SEARCH_REF`), since
a core-only release such as v0.7.5 has no tag of that name in vidra-user or
vidra-search. Take it deliberately if you want
history, local patches, or to follow `main`; `git` is installed only if that path
is actually taken.

Everything it would change is behind **one** confirmation, read from `/dev/tty`
because under `curl … | sh` stdin is the script. `--yes` skips it and is *required*
where there is no terminal at all (cron, a Docker build, `</dev/null`) — an
installer that silently installs Docker onto an unattended host is the wrong
default. Other flags: `--ref vX.Y.Z` to pin a release, `--dir` (default
`/opt/vidra`), `--owner` for a fork, `--git` for a checkout; `VIDRA_YES` /
`VIDRA_REF` / `VIDRA_HOME` / `VIDRA_GH_OWNER` / `VIDRA_INSTALL_GIT` are the
environment equivalents, and `sh install.sh --help` prints the lot.

It is **safe to re-run**, and that is the design: it reports what it found and
skipped, leaves an already-unpacked bundle tree exactly as it is (it is never
re-extracted over — your `env/production.env`, your `Caddyfile.local` and your
edits are not in the tarball to be restored), fast-forwards a checkout only while
it is clean (a dirty tree is left alone and warned about, never reset), leaves
`/usr/local/bin/vidra` alone when it is already the same bytes, and **never**
writes or overwrites `env/production.env` —
`vidra setup` owns that file, refuses to rewrite an existing one without `--yes`, and
the installer never passes `--yes` to it. Re-running an installer must not re-mint
the KEKs that seal data already in the database. If it stops early — a release with
no CLI assets (v0.2.0 and older predate them; it names `make build-vidra` as the
fallback), a checksum mismatch, no terminal for the interview — whatever it created
stays where it is and the next run continues from there.

What it deliberately leaves to you: it starts **no containers** (`vidra deploy`
does that, with the pre-deploy dump and the health gates), opens **no ports**, and
does not run [`provision.sh`](./provision.sh) — swap, the service user and the
backup timer are a separate, root-only decision.

### By hand

Advanced users can do exactly the same thing manually, and this is what the
installer automates:

```bash
git clone https://github.com/yegamble/vidra.git /opt/vidra && cd /opt/vidra
./bootstrap.sh                          # clones the three component repos
cp env/production.env.example env/production.env
$EDITOR env/production.env              # JWT_SECRET, POSTGRES_PASSWORD, REDIS_PASSWORD,
                                        # MFA_KEY_KEK, SEARCH_INTERNAL_SECRET, SMTP_*,
                                        # STORAGE_S3_*, INSTANCE_NAME, PUBLIC_BASE_URL,
                                        # VIDRA_*_TAG=v0.2.0, REGISTRATION_ENABLED=false
git check-ignore -v env/production.env  # MUST match, or stop and fix .gitignore
vidra setup --template env/production.env.example --yes
                                        # renders deploy/Caddyfile.local from the
                                        # template + PUBLIC_BASE_URL/VIDRA_TLS_MODE.
                                        # --template is required (it is the input
                                        # format); --yes only because the cp above
                                        # already created the output file, and every
                                        # value that file sets is still preserved.
                                        # Skip the cp/$EDITOR and let the interview
                                        # write it instead, and neither is needed.
                                        # By hand instead:
                                        #   cp deploy/Caddyfile deploy/Caddyfile.local
                                        #   $EDITOR deploy/Caddyfile.local   # your domain
                                        # deploy.sh refuses while Caddyfile.local is
                                        # missing, still says example.com, or serves a
                                        # different host than PUBLIC_BASE_URL. It also
                                        # refuses an ACME deploy whose domain does not
                                        # yet resolve to this host (Let's Encrypt rate
                                        # limits); VIDRA_SKIP_DNS_PREFLIGHT=1 overrides.

./deploy/compose.sh config -q           # render check — catches missing required vars
./deploy/compose.sh pull
./deploy/compose.sh run --rm migrate && ./deploy/compose.sh run --rm search-migrate
./deploy/compose.sh up -d --no-build

curl -fsS http://127.0.0.1:8080/readyz  # {"status":"ok"} incl. postgres + redis
curl -fsS https://example.com/          # Caddy + certificate + frontend
nmap -Pn -p 5432,6379,8080,3000 <droplet-ip>   # must all be closed
```

**Never hand-spell the `docker compose -f … --profile …` chain.** `deploy/compose.sh`
is a thin wrapper that reads the SHAPE of the stack — which overlays, which
profiles — out of `env/production.env`, exactly as `deploy.sh`, `rollback.sh`,
`restore.sh` and `backup.sh` do (they all share `deploy/lib.sh`). A typed-out
chain is a copy that drifts: an operator on managed Postgres who types the plain
two-file chain gets a render containing the **bundled** postgres, so `config -q`
goes green for a stack that is not the one running and `up -d` starts a second,
empty database next to the managed one. Use `ENV_FILE=env/staging.env
./deploy/compose.sh …` for another environment.

`make prod-config` is the same render check through the same wrapper;
`./deploy/deploy.sh` does the whole sequence with a pre-deploy dump, a
Compose-version floor, the migrator-tag gate, the DNS preflight, a Caddy reload
and health gates — it is what you should use for every subsequent deploy.
`compose.sh` gates **nothing**; it is for reading and for stopping.

**`POSTGRES_PASSWORD` on a host with an existing database volume:** Postgres
reads the env value only at initdb — it initializes a *fresh* volume and is
ignored afterwards. If the volume already exists, set the database's **current**
password in the env file, not a freshly generated one; rotate by running
`ALTER USER` inside the container first (see the rotation table below).

Then, before you need them:

```bash
sudo ./deploy/provision.sh --yes                     # installs AND verifies the timer
./deploy/backup.sh                                   # prove it works
RESTORE_CONFIRM=vidra ./deploy/restore.sh backups/<latest>.dump.gz   # on a SCRATCH stack
sudo reboot                                          # confirm every container returns
```

By hand instead of `provision.sh` (it does exactly this, plus the verification
step people skip):

```bash
sudo cp deploy/vidra-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now vidra-backup.timer
systemctl is-enabled vidra-backup.timer && systemctl is-active vidra-backup.timer
systemctl list-timers vidra-backup.timer             # when does it next run
```

`enable --now` on a timer whose `.service` fails to parse can still exit 0, and
that failure surfaces as "no backups have ever run" — six weeks later, during a
restore. `vidra doctor` checks both the timer and the age of
`backups/last_success` for the same reason.

**Run `restore.sh` once against a real dump before launch.** The 101 down
migrations have never been executed and the restore path has never been exercised
end to end.

### Important: `vidra-core/.env` must not exist on the droplet

Compose resolves an **included** model's `${VAR}` substitutions against the `.env`
file in the *included file's own directory*. `docker-compose.yml` therefore pins
`env_file: /dev/null` on its `include:` of `vidra-core/docker-compose.yml`,
specifically so a stray `vidra-core/.env` cannot override
`--env-file env/production.env`.

That file ships as `vidra-core/.env.example` and vidra-core's own README tells
developers to `cp .env.example .env`. If it is ever loaded, it sets
`DATABASE_URL=…@localhost:5432…`, `REDIS_URL=…@localhost…`,
`POSTGRES_PASSWORD=vidra` and `JWT_SECRET=<the dev constant>` — so the api and the
migrator are handed a DSN pointing at nothing, and the real Postgres password is
ignored. Keep the droplet clean (`rm -f vidra-core/.env`) and verify after any
compose change:

```bash
./deploy/compose.sh config | grep -E 'DATABASE_URL|REDIS_URL'   # every DSN must name postgres/redis
```

### Important: the explicit `-f` chain disables `docker-compose.override.yml`

Every plain `docker compose …` in this repo implicitly merges
`docker-compose.override.yml`. An explicit `-f` chain does **not**. That is the
behaviour production wants (the override file sets `RATE_LIMIT_ENABLED=false`),
but the same file is also the **only** place the api's `SEARCH_SERVICE_URL` and
`SEARCH_INTERNAL_SECRET` are wired. In production you must set both in
`env/production.env`:

```
SEARCH_SERVICE_URL=http://search:8080
SEARCH_INTERNAL_SECRET=<openssl rand -hex 32>     # must equal the search service's INTERNAL_SECRET
```

Leave `SEARCH_SERVICE_URL` empty and the whole search integration is disabled —
the site degrades gracefully to local SQL search with **no error anywhere**, which
is exactly the kind of silence that survives to production. Setting the URL
without the secret is loud instead: `validate()` requires ≥32 characters and the
api refuses to boot.

---

## TLS topologies: who terminates, and what the deploy stops checking

`VIDRA_TLS_MODE` in `env/production.env` is not only a certificate setting — it
decides whether this host runs an edge at all, and therefore which of
`deploy.sh`'s pre-flight checks still mean anything. Three of the five modes
(`acme`, `acme-staging`, `internal`) are the managed-Caddy path documented above
and unchanged. The other two are below.

Every skip is **printed** by the deploy, with its reason. If you did not read a
skip line, the check ran.

### `external` — your proxy, LB or CDN terminates TLS

The site is on TLS; it is just not this container's TLS. `PUBLIC_BASE_URL` stays
`https://`, cookies stay `Secure`, HSTS is still emitted.

`deploy/lib.sh` withholds the `edge` compose profile in this mode, so **the
caddy service is not in the project at all** — nothing here competes for `:80`
and `:443`. Consequently `deploy.sh` skips the `deploy/Caddyfile.local` check,
the caddy reload, and the DNS preflight (the domain is *supposed* to resolve to
your proxy, not to this box), and the edge probe becomes a single attempt whose
failure is a **warning**: the deploy succeeded, and whether an operator-owned
edge two networks away answers on this host's loopback is not something a deploy
can conclude anything from.

What you own:

1. **Routing.** Forward `/api/*`, `/healthz`, `/readyz`, `/version`,
   `/sitemap.xml`, `/feeds/*`, `/nodeinfo/*` and `/.well-known/*` to the api on
   `127.0.0.1:${HTTP_PORT}` (default 8080), everything else to the frontend on
   `127.0.0.1:${FRONTEND_PORT}` (default 3000). `vidra setup` writes
   `deploy/nginx-external.conf.example` — a server block mirroring
   `deploy/Caddyfile`'s split exactly. Start from it; a hand-written proxy that
   sends `/feeds/*` to the frontend 404s every feed link and nothing errors.
2. **Headers.** `X-Forwarded-Proto: https` and `X-Forwarded-For`. Without the
   first, the api believes it is serving plain HTTP and mints `http://` links.
3. **Upload limits and timeouts.** Whatever your proxy's body-size limit is, it
   is now the upload limit. nginx's default is 1 MB.
4. **`TRUSTED_PROXY_CIDRS`** — only when the terminator has a **public** IP. The
   api already trusts loopback, private and link-local sources, so a proxy on
   this host or on the same private network needs nothing. A cloud LB or CDN
   edge does: without its CIDR listed, its `X-Forwarded-For` is ignored and every
   visitor is rate-limited as one address. List only ranges you control —
   trusting a range you do not own lets anyone in it forge the header.

`vidra doctor` is the check that still applies end-to-end; run it after the
first deploy.

### `plain-http` — deliberate no-TLS (lab, LAN, air-gap)

Caddy still runs, as a plain-HTTP site: one managed front door, all of the
Caddyfile and reload machinery, no certificate. `PUBLIC_BASE_URL` must be
`http://`, and because the api applies production validation rules whatever
`VIDRA_ENV` says, that origin is a hard refusal until you also set
**`VIDRA_ALLOW_PLAIN_HTTP=true`**. That switch is the consent, and it is what
turns off `Secure` cookies and HSTS — neither of which can work over plain HTTP.

`deploy.sh` skips `require_real_domain` and the DNS preflight (a lab origin is
legitimately an IP or an internal name, with no public A record), and probes the
edge over `http://` instead of `https://`. Everything else — the Caddyfile gate,
the reload, the migrator floor, the health probes — is unchanged.

**Every credential, cookie and upload on this deployment crosses the network in
the clear.** Use it behind a VPN, on an isolated network, or through an SSH
tunnel; not on anything the internet can reach. Federation and OAuth remain
https-only by design and will not work here.

---

## Everyday operations

**A tree that predates v0.6.5 does not carry `pin-release.sh`** (v0.6.3 and
v0.6.4 trees ship neither it nor its snapshot helper), so the one-line upgrade
below is "No such file" on such a host. Move the tree ONCE by hand — as the
deploy user, never as root — and it carries the script from then on:

```bash
sudo -u vidra git -C /opt/vidra fetch --tags --force origin
sudo -u vidra git -C /opt/vidra checkout --detach v0.6.5
sudo -u vidra ./deploy/pin-release.sh v0.6.5     # this and every later release
```

Pinning *back* to a pre-v0.6.5 tag from a newer tree works (the snapshot is
taken with the newer tree's helper before the checkout moves it).

**`pin-release.sh` does not write one tag into all three keys.** It reads
`releases/<tag>.json` — this tree's copy, else the copy it downloads (see
"What the tree cannot prove, the deploy fetches" in
[`releases/README.md`](../releases/README.md)) — and writes each
`VIDRA_*_TAG` at the tag the release pairs that component at, so a **core-only**
release such as v0.7.4 or v0.7.5 pins `VIDRA_CORE_TAG=v0.7.5` beside
`VIDRA_USER_TAG=v0.7.3` and `VIDRA_SEARCH_TAG=v0.7.3`. It prints the table
before it writes anything. `deploy.sh`'s checkout sync then moves each nested
checkout to its own key, which is also what keeps its independent ledger
assertion honest: the expected migration version is read from
`vidra-core/migrations` in a checkout pinned to the same `VIDRA_CORE_TAG` the
api and migrate images are pulled at.

Both copies of the record are consulted: this tree's, **and** the canonical
one fetched for the run — even when the tree has a copy. The fetched copy
wins, and a disagreement is reported naming both pairings and both sources.
That is not belt-and-braces: the tree copy read here belongs to the revision
the run *starts* on, and the checkout replaces it with the tag's own tree,
which carries no record for itself — so `deploy.sh` judges these pins against
the canonical copy *it* fetches. Pinning from a tree copy that disagrees
leaves the host moved and the next deploy refused. When the fetch cannot be
made, the tree copy is used and the provenance line says so.

If the pairing cannot be determined at all — an airgapped host,
`VIDRA_RECORD_FETCH=off`, or the window between the release publishing and its
record PR merging, when the record exists nowhere yet — it pins all three keys
to `<tag>` exactly as it always did and **warns**. That is right for the
uniform releases that are the norm; for a core-only one the next `deploy.sh`
stops at the component checkout sync (`failed to checkout tag v0.7.5 in
vidra-user`) before it changes anything. State the pairing by hand in that
case:

```bash
./deploy/pin-release.sh v0.7.5 --component-tag user=v0.7.3 --component-tag search=v0.7.3
VIDRA_RELEASE_MAPPING=warn ./deploy/deploy.sh
```

**The override on the second line is not optional there.** A by-hand pin
writes a triple that no record pairs — because the record does not exist yet —
and `deploy.sh`'s release-mapping preflight refuses exactly that: *"core=v0.7.6
user=v0.7.3 search=v0.7.3 is not a recorded release … Nothing was changed"*.
`VIDRA_RELEASE_MAPPING=warn` waives the **pairing** check for that one run and
nothing else (an unparseable tag, a digest contradicting a record, a broken
`releases/` and a stale bundle still stop it), and the deploy then proves
nothing about these images having been released together. **The better route
is to land `releases/<tag>.json` on main first** — then a plain
`./deploy/pin-release.sh <tag>` fetches it, pins each component at its own tag,
and `deploy.sh` runs verified with no override at all.

`--component-tag <role>=<tag>` is repeatable and takes `core`, `user` or
`search` — or the matching repository name (`vidra-user`), the spelling
[`release-preflight.py`](#core-only-releases-the-components-are-not-all-at---tag)
uses, so carrying one across does not cost a run. Its *shape* is checked
before the first git command — an unknown
role, a tag that is not `vX.Y.Z` (leading zeros included: `v0.07.3` is not a
tag `release.sh` ever cut but parses to the same numbers as one), a role named
twice with different tags, or a component newer than the release stops the run
before even `git fetch`. A flag that **contradicts** a record can only be
caught once that record has loaded, so that refusal comes after the fetch — but
still before the first mutation, and it names both values. Either way the tree
has not moved, no env snapshot was taken and the env file is byte-for-byte what
it was. `--force` obeys the flag anyway, with a WARNING, for the case where the
record itself is wrong.

```bash
# UPGRADE — tag a release in the component repo, wait for GHCR, then, AS vidra:
./deploy/pin-release.sh v0.2.0                 # tree to v0.2.0 + each VIDRA_*_TAG at the tag the RECORD pairs it at; env snapshot first (a bundle tree: downloads, verifies and unpacks that release's bundle instead)
./deploy/deploy.sh                             # dump -> pull -> gated migrate -> up -> probe

# ROLLBACK — app only; fine across an ADDITIVE migration (one-release rule below).
# Refused while the data uses a privacy tier the target core predates — see
# "Rollback compatibility: what old code does with new values" below.
./deploy/rollback.sh v0.2.0

# ROLLBACK across an INCOMPATIBLE schema change (a rename, a drop):
./deploy/compose.sh stop api frontend
./deploy/restore.sh backups/pre-deploy-<ts>.dump.gz     # dump and tag must PAIR
./deploy/rollback.sh v0.2.0
```

The second form has a trap worth reading before you need it: `restore.sh` runs
both migrators *after* it has dropped and reloaded the database, so exactly one
pairing works — a dump whose schema the tags pinned in `env/production.env` can
reach. Restoring a dump from **after** the migration you are escaping, or with
the tags already rewritten to the older release, used to drop the database and
then die in the migrator. `restore.sh` now checks that pairing **before** the
drop and refuses with the numbers ("the dump is at 137; pinned
`VIDRA_CORE_TAG=v0.6.2` carries up to 125"). `--allow-schema-mismatch` overrides
it. Note the check can only be made against an image that answers
`migrate embedded-max`; against an older image it reports **NOT CHECKED** and
continues, which is not the same as reporting that the pairing is fine.

### Upgrade a bundle tree

**A bundle tree has no `git pull`, and bumping the tags alone is refused.** The
tree's `vidra-bundle.manifest` names the release its compose files and expected
schema version belong to. If `VIDRA_CORE_TAG` differs from it, `deploy.sh` stops
in its pre-flight (`release-mapping.py`), before the dump, with nothing changed.
One command does the whole upgrade except the deploy itself, AS THE TREE'S OWNER:

```bash
sudo -u vidra ./deploy/pin-release.sh vX.Y.Z   # pairing -> download -> verify -> unpack -> tags
sudo -u vidra ./deploy/deploy.sh               # or: vidra deploy
```

`pin-release.sh` reads the pairing from the release record, downloads
`vidra-bundle_<core tag>.tar.gz` and `SHA256SUMS` from the vidra-core release
and **verifies the checksum before unpacking anything**. It lists the archive's
members first and refuses one with an absolute or `..` path, a symlink, a
hardlink or device, no `vidra-bundle.manifest`, or an `env/*.env` or
`deploy/Caddyfile.local` of its own. It unpacks into a staging directory inside
the tree and copies over it only after every check passed, so a refusal leaves the
tree and the env file as they were. It snapshots the env file, writes the three
tags, prints the next command and stops: it never runs `deploy.sh`. The bundle
contains no `env/` secrets and no `Caddyfile.local`, so neither is touched. Run
it as the owner, never as root (it refuses root). The same steps, with their
reasoning, are in the docs under
[Upgrade a bundle tree](https://vidra.yosef.app/docs/install/upgrading#upgrade-a-bundle-tree).

**If `rtmps` was ever started from an older bundle, remove one directory
first.** Bundles before the rtmps template shipped lacked
`deploy/rtmps/nginx.conf.template`, so Docker created an empty DIRECTORY of
that name (usually root-owned) when the service started. Unpacking a bundle
that carries the real file over it can fail, by either path below. Stop
`rtmps` and remove the directory before upgrading:

```bash
./deploy/compose.sh stop rtmps
[ -d deploy/rtmps/nginx.conf.template ] && sudo rmdir deploy/rtmps/nginx.conf.template
```

The manual procedure below is the fallback: a tree whose copy of `pin-release.sh`
predates this behaviour (unpack once by hand, and every later upgrade is the
command above), or a host that cannot reach GitHub from the script.

```bash
# 1. Read the pairing from the release record (it is not always inside the
#    bundle you are about to unpack). The bundle is a vidra-core asset named for
#    the CORE tag; note the user and search tags too.
TAG=vX.Y.Z
curl -fsSL "https://raw.githubusercontent.com/yegamble/vidra/main/releases/$TAG.json" -o "/tmp/$TAG.json"
python3 -c 'import json,sys; c=json.load(open(sys.argv[1]))["components"]; [print(k, c[k]["tag"]) for k in ("core","user","search")]' "/tmp/$TAG.json"

# 2. Download the bundle and SHA256SUMS, and verify. Stop unless this prints OK.
cd /opt/vidra
CORE=vX.Y.Z                                    # the core tag from step 1
BASE="https://github.com/yegamble/vidra-core/releases/download/$CORE"
curl -fsSLO "$BASE/vidra-bundle_$CORE.tar.gz"
curl -fsSLO "$BASE/SHA256SUMS"
awk -v want="vidra-bundle_$CORE.tar.gz" '$2 == want || $2 == "*" want' SHA256SUMS | sha256sum -c -

# 3. Unpack AS THE TREE'S OWNER. As root, tar keeps the archive's uid 0 and
#    leaves root-owned scripts in a tree the deploy user owns.
sudo -u vidra tar -xzf "vidra-bundle_$CORE.tar.gz" -C /opt/vidra   # overwrites tracked files, keeps yours

# 4. Set VIDRA_CORE_TAG, VIDRA_USER_TAG and VIDRA_SEARCH_TAG to step 1's tags.
$EDITOR env/production.env

# 5. Deploy.
sudo -u vidra ./deploy/deploy.sh               # or: vidra deploy
```

Do steps 3 and 4 together: every later `deploy.sh` run depends on the manifest and
the tags agreeing.

`vidra deploy`, `vidra rollback v0.2.0`, `vidra backup`, `vidra restore <dump>` and
`vidra release v0.2.0` are the same four lines: each execs the script above with
`ENV_FILE` set and returns its exit code, so `--yes` / `RESTORE_CONFIRM` and every
refusal reach you unchanged. `vidra logs [service]`, `vidra restart <service>` and
`vidra status` cover the read side.

### Upgrade notes: the embedded-migrator tag floor

**Both migration one-shots are the service image itself**, running its compiled-in
`migrate up`. That has a hard consequence for which tags this compose revision can
run at all:

- `deploy/deploy.sh` and `deploy/rollback.sh` carry a
  **`MIN_EMBEDDED_MIGRATE_TAG`** constant (`v0.2.0` — the first release cut with
  the embedded subcommand; raise it, never lower it) and refuse a
  `VIDRA_CORE_TAG` / `VIDRA_SEARCH_TAG` below it. An older image's `main()`
  **ignores the `migrate up` argv and starts an API server**, so the one-shot never
  exits: `deploy.sh` would hang on step 3/5, and `rollback.sh` on the
  `service_completed_successfully` edges inside `up -d`. A hang with no error is
  worse than a refusal, hence the gate.
- To run a component release *older* than the floor you must also check out the
  meta-repo revision that shipped with it — the pre-embedded compose files drove a
  `migrate/migrate` CLI container and bind-mounted `migrations/`.
- `VIDRA_USER_TAG` is not gated: the frontend has no migrator.

**Merge order — component releases land BEFORE this compose revision.** The chain
is `bootstrap.sh` → component checkouts → `docker-compose.yml` `include:`s
vidra-core's compose file. Until **vidra-core and vidra-search have both released
a tag whose image carries `migrate up`** (and `bootstrap.sh`'s default branch
sync therefore has it), a host on this revision runs `migrate up` against a binary
that does not know the word — locally that hangs `make dev` / `make dev-hot` on
the `migrate` one-shot, and in production `deploy.sh` refuses at pre-flight. Ship
in this order:

1. `vidra-core` — release the embedded migrator (`migrate up|version|force`).
2. `vidra-search` — same.
3. this meta-repo revision, with `MIN_EMBEDDED_MIGRATE_TAG` set to the tags from
   1 and 2, then `VIDRA_CORE_TAG` / `VIDRA_SEARCH_TAG` bumped in the env file.

Equivalent Make targets: `make release VERSION=…`, `make prod-config`,
`make deploy`, `make rollback TAG=v0.2.0`, `make backup`,
`make restore DUMP=… CONFIRM=1`, `make prod-logs`, `make prod-down`. All the
compose-based ones honour `PROD_ENV_FILE=env/staging.env`.

`make restore` is the one that asks first: like `make nuke` it wants `CONFIRM=1`
or the word `restore` typed at an interactive prompt, and refuses outright with
no terminal (CI, a cron job, an editor task runner). It then invokes
`deploy/restore.sh --yes`, which is what satisfies that script's own refusal —
so the confirmation happens exactly once, at the layer the operator is typing at.

### The restart window

Step 4/5 of a deploy recreates the api and frontend containers, so both are
briefly gone. Caddy buffers that window rather than exposing it: `Caddyfile`
sets `lb_try_duration` on both reverse-proxy blocks (30s for the api; 45s for
the frontend, which cannot start until the api is *healthy*), so a request
arriving mid-deploy is held and re-dialled every 250ms until the container
answers. Callers get a slow response instead of a 502.

What that is, precisely, and what it is not:

- **It retries connection failures.** A dial that failed is retried for *any*
  method, because the upstream never received the request — replaying it cannot
  duplicate an upload or a delete. A request that reached the container and then
  failed mid-round-trip is retried only if it matches `lb_retry_match`, which
  defaults to GET. That split is the whole safety argument; do not widen it.
- **It is not blue-green.** There is one instance of each service and nothing
  serves while the replacement boots. The wait is real — it is merely spent
  inside Caddy instead of in an error page.
- **Requests already in flight are not covered.** They are mid-response on the
  old container when it gets SIGTERM, so their fate is the graceful drain
  (`HTTP_SHUTDOWN_TIMEOUT`, 20s by default, inside the 30s
  `stop_grace_period`), and anything still running when that expires is cut off.
  Caddy will not replay those: the connection had already succeeded.
- **Past the duration it is a 502 again.** The buffer covers a normal recreate,
  not a deploy that is failing — a boot-looping api still surfaces, ~30s later.

### Cutting a release

The "tag a release in the component repo" line above is one command:

```bash
make release VERSION=v0.2.0                    # all three repos; prompts first
make release VERSION=v0.2.0 CONFIRM=1          # same, unattended
make release VERSION=v0.2.0 REPOS="vidra-core" # one repo only
./deploy/release.sh --yes v0.2.0               # the script directly
vidra release --yes v0.2.0                     # the CLI, which execs that script
```

Each component repo's `publish-container.yml` runs on `release: published` and
pushes `ghcr.io/<owner>/<repo>:<tag>` — the owner `deploy/release.sh` targets
via `GITHUB_OWNER`, which must agree with the `VIDRA_IMAGE_OWNER` the deploy
overlay pulls from — so cutting the release *is* building the image. `deploy/release.sh` resolves every target repo's
default-branch HEAD in its pre-flight, shows that cut set in the confirmation, and creates
the release in each repo AT that commit (`--target <sha> --generate-notes --latest`), so
a PR merged while an earlier repo's image builds is not in the release; it watches the resulting workflow run to its
conclusion, and then verifies the image is really in GHCR
(`docker manifest inspect`, falling back to the GitHub packages API and saying
which check it used). It exits non-zero with a per-image summary if any repo
fails, and it does **not** deploy anything — on the host, as the deploy user,
`./deploy/pin-release.sh <tag>` then `./deploy/deploy.sh` when you want the
release live.

**Bump the env templates in the same PR that lands `releases/<tag>.json`.**
`release.sh` writes the record but does not edit `env/production.env.example` or
`env/staging.env.example`, and a manual-path operator deploys whatever those
three `VIDRA_*_TAG` lines say. `tests/env_template_pins_test.py` pins them to the
newest record's pairing, so that PR is red until the templates move with it.

**Prefer releasing the three repos at the same version.** Nothing enforces it,
staging→production promotion copies three identical lines, and "which build is
running?" during an incident has one answer instead of three.

v0.7.4 and v0.7.5 did not: both re-released **vidra-core alone**, and
`releases/<tag>.json` is where the pairing is written down. `pin-release.sh`
reads it (above) and `deploy/release-preflight.py` resolves it (see
"Core-only releases: the components are not all at `--tag`" below), so the
upgrade path handles that shape, and so does `rollback.sh`: given a bare tag
with a record, `./deploy/rollback.sh v0.7.5` pins core v0.7.5 with user and
search at v0.7.3 and logs that pairing. A `--core`/`--user`/`--search` flag
still overrides its component, and a tag with no record keeps the old
behaviour (that one tag for all three, with a WARNING that the triple was not
verified). Spelling the pairing out is equivalent:

```bash
./deploy/rollback.sh --core v0.7.5 --user v0.7.3 --search v0.7.3
```

Released v0.7.5 and older `rollback.sh` copies set all three keys from the
bare tag, so on those trees use the flags above.

**This repository is tagged too — first, and without a release.** vidra-core's
`release-assets.yml` builds `vidra-bundle_<tag>.tar.gz` by checking *this* repo
out at the same tag and running [`make-bundle.sh`](./make-bundle.sh) from it, so
the bundle has a provenance (one meta commit, one core commit, both recorded in
`vidra-bundle.manifest`) instead of being whatever `main` happened to be that
afternoon. The workflow fails loudly if the tag is missing, which is why
`deploy/release.sh` creates and pushes it above the per-repo loop. It is *not* in
`ALL_REPOS`: that loop creates a GitHub release, watches `publish-container.yml`
and verifies an image in GHCR, and there is no image here. Run `release.sh` from
a clean `main` — it refuses to tag a HEAD that is not already on `origin/main`,
because pushing a tag would otherwise publish unreviewed commits under it.

Guards, all of which fire *before* the first release is created (a release
notifies watchers and is not meant to be deleted):

- the tag must match `^v[0-9]+\.[0-9]+\.[0-9]+$` — the leading `v` is what
  `VIDRA_*_TAG` and every image reference here assume;
- `gh` must be authenticated;
- the tag must not already exist in **any** target repo;
- this repo's `origin` must be the `GITHUB_OWNER` repository the bundle step
  checks out, HEAD must be an ancestor of `origin/main`, and any existing meta
  tag of that name must point at that very commit (so re-running for a subset of
  repos works, and a tag pointing somewhere else is a refusal, not a surprise);
- **`vidra-user` needs the `NEXT_PUBLIC_API_BASE_URL` repository variable set**,
  because its workflow refuses to build without one — it is the build-time
  fallback origin, not the one production uses (see *Staging → production
  promotion* below). Set it once with
  `gh variable set NEXT_PUBLIC_API_BASE_URL -R yegamble/vidra-user -b https://your.origin`.
  Until it is set, `vidra-user` has **no published image** for any tag.

**Re-publishing a tag that already exists** — a build that failed on a transient
registry error, or a tag released before its workflow existed — does not need a
new release. Each `publish-container.yml` also takes a `workflow_dispatch` with
a required `tag` input, checks out that tag, and refuses if the tag does not
exist (so a typo can never publish the default branch):

```bash
gh workflow run publish-container.yml -R yegamble/vidra-search -f tag=v0.1.1
gh run watch "$(gh run list -R yegamble/vidra-search --workflow=publish-container.yml \
  --limit 1 --json databaseId --jq '.[0].databaseId')" -R yegamble/vidra-search
```

### Migration failed mid-deploy

Both migrators drive golang-migrate as a **library inside the service binary**
(`api migrate up` / the search image's `migrate up`), with the SQL compiled into
the image — there is no CLI container and nothing is bind-mounted from a
checkout, so applying a schema never depends on the repo layout on disk.

That library marks its version ledger `dirty = true` when a migration fails
part-way and then **refuses every subsequent `up`** with an opaque error. Because
the api gates on `migrate: condition: service_completed_successfully`, the site
stays down and each retry fails identically. `deploy.sh` runs the two migrators as
separate gated steps precisely so you see *which* one failed before anything is
restarted.

`deploy.sh` also pins nested checkouts to `VIDRA_*_TAG` so the migrators run the matching schema versions, and asserts the final ledger state against `vidra-core/migrations` to ensure it is correctly updated and `dirty=false`.

There are **two independent ledgers**:

| Service | Table | Migrator |
|---|---|---|
| vidra-core | `public.schema_migrations` | `docker compose … run --rm migrate` |
| vidra-search | `public.vidra_search_migrations` | `docker compose … run --rm search-migrate` |

Either can go dirty without the other. Recovery, for whichever failed:

```bash
# 1. Find out where it stopped. Either migrator reports its own ledger and runs
#    no migration SQL. It is not quite read-only: on a database that has NEVER
#    been migrated, opening the migrator CREATEs the empty ledger table first
#    (golang-migrate's ensureVersionTable, plus a brief advisory lock). Harmless
#    here — you are in this runbook because a ledger already exists — but do not
#    reach for it to probe a database you did not mean to touch.
#    Note the REPEATED word: `docker compose run <service> <args>` REPLACES the
#    service's command, so the subcommand must be restated.
./deploy/compose.sh run --rm migrate        migrate version   # core   -> version=42 dirty=true
./deploy/compose.sh run --rm search-migrate migrate version   # search -> version=… dirty=…
#    Straight from the ledger, if you are already in psql:
./deploy/compose.sh exec postgres psql -U vidra -d vidra -c 'SELECT * FROM schema_migrations;'
#    search ledger:                              SELECT * FROM vidra_search_migrations;
#    -> version | dirty
#          42   | t

# 2. Work out what migration 42 actually did before it failed, and undo the
#    partial effect BY HAND. golang-migrate does not roll back for you — a failed
#    migration leaves whatever it managed to commit. The .up.sql is in
#    vidra-core/migrations/ (or vidra-search/migrations/).
./deploy/compose.sh exec postgres psql -U vidra -d vidra

# 3. Point the ledger at the last CLEAN version, i.e. N-1, with the migrator's
#    own `force` — it stamps the version and clears `dirty` WITHOUT running any
#    migration SQL, so it is an assertion about the schema you just repaired.
#    --yes-i-know is mandatory and is checked before the database is touched: a
#    refusal means nothing happened. Whichever ledger is dirty, the command is
#    the same shape — each service forces its OWN table:
./deploy/compose.sh run --rm migrate        migrate force 41 --yes-i-know   # core
./deploy/compose.sh run --rm search-migrate migrate force 41 --yes-i-know   # search
#    Each prints the ledger state before and after (core: `before:`/`after:`,
#    search: `migrate force: before/after … table=…`) — keep it for the incident
#    notes. `force -1` is the right target when it was the FIRST migration that
#    died (that is golang-migrate's "empty ledger"), and both migrators refuse
#    anything below -1.

# 4. Re-run the normal migrator (the compose `command:` is `migrate up`).
./deploy/compose.sh run --rm migrate
```

Never point the ledger at `N` — that claims the broken migration succeeded and the
next deploy will build on a schema that does not exist.

Note that **none** of the 104 up-migrations use `CREATE INDEX CONCURRENTLY` and
none sets `lock_timeout`, so a data-dependent migration against a populated table
*stalls* rather than fails, and api boot is gated behind it. If a migration hangs,
look for a blocking lock (`pg_stat_activity`, `pg_locks`) before assuming it
crashed.

**Release policy: schema changes stay backward-compatible for one release.**
Release *N−1*'s code must run against release *N*'s schema. That is what makes
`rollback.sh` a 60-second tag flip that never touches the database, and it is why
a true schema rollback is "restore the pre-deploy dump" rather than "migrate
down". Additive columns, additive tables, and a two-release drop cycle
(stop writing → deploy → drop) are the way to keep it true.

**This is now mechanically enforced, not just documented.** `make ci` in *both* Go
repos runs `scripts/migrate-lint.sh`, which rejects destructive forward DDL (DROP
TABLE/COLUMN, RENAME, TRUNCATE, SET NOT NULL, ALTER … TYPE, DELETE FROM, DROP of a
schema object) in any `*.up.sql`; down migrations are exempt, since they *are* the
rollback path, and a line carrying `-- migrate-lint:allow` is the escape hatch for a
compat break the team has accepted. On top of that, vidra-core's `schema-compat`
workflow runs on every migrations change: it applies HEAD's migrations to a fresh
database, then runs the **previous release tag's** integration suite against that
schema — the exact breakage an operator would hit halfway through a rollback. Its
blind spot is the second half of the drop cycle: it proves N−1 still reads and writes
fine, not that N−1 had already stopped writing what N removes. Staged drops still need
a reviewer to confirm the write path went away in the prior release.

A **tightening** — unifying two namespaces, say — cannot satisfy an additive-only
policy by construction, and that lane no longer has only the two states "green" or
"abandon the change". It carries an accepted-break register
(`scripts/ci/expected-prev-release-failures.txt`) consulted ONLY when a capability
probe says the previous release predates the migration that caused the break. The
assertion is two-sided and neither half is a mute: an unregistered failure fails the
job, and a registered test that PASSES also fails it, so an entry cannot outlive the
break it describes. Every entry is written out in full, with its consequence, and
listed under "Release notes: accepted compat breaks" below.

**The policy has two halves, and until A38 only the code half was true.**
`rollback.sh` does not start the api first — `up -d` starts the `migrate` and
`search-migrate` one-shots, because api and search depend on them with
`service_completed_successfully`. Those one-shots run `migrate up` on the
release being rolled back *to*, and a migrator whose newest embedded migration
is below the ledger in front of it used to exit 1 (`no migration found for
version 135`), so every service waiting on it never started. The rehearsal on
2026-09-07 took a lab site down that way — while proving, in the same run, that
the previous release's *binaries* served the newer schema perfectly.

Both migrators now treat that state as what the policy says it is: a **clean**
ledger above the newest embedded migration logs one line and exits 0.

```
schema version 135 is newer than this binary's newest migration 125; nothing to apply
```

A **dirty** ledger still fails, whatever its version — dirty means the schema
state is unknown, which no policy makes safe. And each repo carries a
`rollback-floor` workflow that runs the previous release's **migrator** (not its
tests) against this branch's schema, which is the process `up -d` actually
starts. That lane and `schema-compat` are complementary: one checks the code
half, the other the migrator half.

An app-only `rollback.sh` across an additive migration therefore works now. It
is still not enough across an *incompatible* one — old code cannot read a
renamed column — and that path is still restore-then-rollback.

#### Rollback compatibility: what old code does with new values

One-release compatibility has to hold for what release *N−1*'s code **does**
with values release *N* can write, not only for whether *N−1* can read *N*'s
schema. A new value in an existing enumerated column (a privacy tier, a state, a
role) changes no column type, passes `migrate-lint`, and reads fine through the
old code; it is still a compat break if the old code decides behaviour by
comparing against the values it knew. Review a new enum value as a compat change,
with the same care as a dropped column.

The same mixed-version window exists without any rollback: a multi-replica
rolling deploy runs *N−1* and *N* side by side against *N*'s schema, so a value
*N* writes is handled by *N−1* replicas until the last of them drains.

`rollback.sh` refuses an app-only rollback that
would run a core release unaware of a privacy tier present in the data: a target
core that does not carry vidra-core's `0160_video_privacy_internal.up.sql` (the
`internal` video privacy tier; `INTERNAL_PRIVACY_MIGRATION` in the script, which
must match that file name) while the database holds videos at `internal`.

- **Which targets.** Read from the release records **by file name**: records cut
  by `release.sh` list the core's migration files (`core_migrations`), and
  `deploy/release-mapping.py core-migration` places an unrecorded tag by the
  recorded cores around it. A number cannot decide it — several core PRs held
  neighbouring numbers, so a release can pass 0160 without this migration — and
  only says "not carried" for a record whose newest migration is below 0160. A
  target the records cannot place is treated as not carrying it, so the
  database is asked. A rollback that leaves core alone (`--user` / `--search`
  only) is not checked.
- **The check** is one read-only `SELECT EXISTS` through the bundled postgres
  container, in a session the server holds read-only, bounded by
  `statement_timeout=15s`, `lock_timeout=5s` and a 10 s connect timeout (the
  remap carries the same bounds). It runs before the env file is touched, again
  after the pull, and once more after the restart.
- **When it cannot run** (external Postgres, postgres not running, compose
  unable to list it, a psql error or a timeout) the rollback is refused, saying
  which. `--allow-unchecked-privacy-tier` proceeds after you
  have checked by hand (`SELECT count(*) FROM videos WHERE privacy = 'internal';`).
  The same flag covers a target the records cannot place; it never overrides a
  definite finding.
- **To proceed anyway**, `--remap-internal-to-private` runs the `UPDATE` from
  0160's down migration (`internal` → `private`, the stricter tier) as one
  transaction after the pull and immediately before the restart, logs the row
  count, writes the remapped ids to `backups/internal-privacy-remap-<ts>.ids`
  (0600), and proceeds. The remap is lossy until undone — after rolling forward
  again, those ids are the list to set back.

```bash
./deploy/rollback.sh v0.7.7                                # refused while videos are at 'internal'
./deploy/rollback.sh v0.7.7 --remap-internal-to-private    # remap, then roll back
```

##### Reconstructed uploads

Before rolling core back across the introduction of reconstructed uploads
(migration 0196), remove `UPLOAD_NORMALIZER_DIR` and redeploy the current API,
or stop every API replica. This closes admission of new large uploads. Restore
the previous upload size limit before opening an older core to traffic.
The rollback checks the database before pulling images and again just before
restart. An active reconstructed upload, retained rebuilt original or unfinished
transcode needs a worker that scans its generated files. Keep that worker
version in service while these records exist. For recovery to an earlier
point in time, restore a verified backup from before large uploads opened on
an isolated instance and reconcile subsequent creator changes before cutover.

##### Group conversations

Core migration `0215_group_conversations.up.sql` lets a conversation hold three
or more people (`conversations.kind = 'group'`). A core without it reads every
conversation as a pair. On such a core, with a group in the database:

- each member sees the group as a separate chat with **each** other member, all
  of them the same conversation;
- a reply typed into the row named after one person is delivered to the whole
  group, and only one member is notified of it;
- messages from someone a member has blocked are shown to that member again;
- nobody can leave, add or remove a member, or mute the group.

Nobody outside a group gains access to it. `rollback.sh` asks the database
before the env file is touched (one bounded, read-only `SELECT`) and refuses
while a group exists and the target core does not carry the migration.
`--allow-groups-shown-as-pairs` proceeds, accepting the behaviour above until
you roll forward again. A check that cannot be made is refused as well;
`--allow-unchecked-group-conversations` proceeds after you have checked by hand
(`SELECT count(*) FROM conversations WHERE kind = 'group';`), and never
overrides a definite finding. No group, or a database below the migration,
proceeds without a flag.

```bash
./deploy/rollback.sh v0.7.59                                  # refused while a group exists
./deploy/rollback.sh v0.7.59 --allow-groups-shown-as-pairs    # proceeds, as described above
```

##### Suspended and closed accounts

Core migration `0218_account_sanctions.up.sql` adds timed suspensions, and the
same release hides the content of closed accounts. On a core without it:

- an account suspended with its content left up can sign in again;
- the public videos of banned, deactivated and content-hidden accounts are
  listed and playable again, though those people still cannot sign in;
- an account suspended with its content hidden stays closed after its end date,
  until you roll forward;
- a ban made meanwhile gets no history entry, so its owner cannot appeal it later.

`rollback.sh` counts these accounts and prints a WARNING. It never refuses and
does not pause, so look before you run it:

```sql
SELECT u.username, s.ends_at, s.hide_content FROM account_sanctions s
JOIN users u ON u.id = s.user_id
WHERE s.kind = 'suspension' AND s.lifted_at IS NULL ORDER BY s.ends_at;

SELECT u.username, count(*) AS public_videos FROM users u
JOIN channels c ON c.owner_id = u.id JOIN videos v ON v.channel_id = c.id
WHERE NOT u.is_active AND v.privacy = 'public' AND v.state = 'published'
GROUP BY u.username ORDER BY 2 DESC;
```

To keep a suspended person out, suspend them again with their content hidden for
the time that remains: that also closes the account on the older core, and it
still ends by itself once you roll forward. To keep videos off the site, block
each one. A ban or deactivation would replace the suspension and stay in force
after you roll forward.

#### Release notes: accepted compat breaks

Each entry is a schema change the team accepted as a break of the additive-only
half of the policy, with the exact consequence for the release below it. They are
listed here because an operator reading a rollback runbook is the person who
needs them, and because a break that lives only in a PR body is a break nobody
finds at 3 a.m.

- **v0.6.3 — one handle namespace (migration 0142).** v0.6.2 binaries on a
  v0.6.3+ schema answer **409 `handle_reserved`** when creating a channel whose
  handle equals an existing username (and 409 on the account side for the mirror
  case) where they used to answer 201. Nothing crashes and nothing is lost —
  v0.6.2 already maps SQLSTATE 23505 at both write sites, so the refusal is the
  boundary behaving. **Rolling back to v0.6.2 uses the restore path**, per the
  A38 ruling that app-only rollback is supported from v0.6.3 onward; a v0.6.2
  target was already outside the app-only floor before this migration existed.
  vidra-core's `schema-compat` lane records the one v0.6.2 test this breaks in
  `scripts/ci/expected-prev-release-failures.txt` and clears the expectation
  automatically once N−1 carries 0142.
- **v0.7.67 — reporting an account again (migration 0225).** v0.7.65 and older
  binaries on a v0.7.67+ schema answer **500** to every account report, because
  they name the unique index that 0225 replaces. Nothing else is affected, no data
  is lost, and it ends when you roll forward. v0.7.66 works on both schemas, so
  **deploy v0.7.66 first** and roll back no further than that.

### PostgreSQL major upgrades

The bundled `postgres` image is pinned to a **major** (`postgres:<major>-alpine`) in
`vidra-core/docker-compose.yml`, which the meta compose file `include`s. A
PostgreSQL server refuses a data directory initialised by another major, so a
major change is a **data migration, never a tag bump**: recreating the container
on the new image does not upgrade anything, it just fails to start.

That is what the v0.7.41 bundle, which moved the pin from 18 to 19, did on an existing
install before `deploy.sh` checked for it: the dump and the pull succeeded, and
step 3's `run --rm migrate` recreated postgres (its definition had changed) on
the 19 image, which crash-looped. The api stayed up but `/readyz` answered 503
until postgres was re-created from the old compose file. The 18 data was intact.

**What the deploy does now.** In pre-flight — after the checkout sync and the
compose render, before the dump, the pull or anything else that changes the
host — `deploy.sh` reads the major of the running data directory
(`$PGDATA/PG_VERSION` inside the container, else `SHOW server_version_num`) and
the major of the image the rendered model gives the `postgres` service (the
image's own `PG_MAJOR` if it is already local, else the tag of an image named
`postgres`). On a mismatch it stops:

```
[deploy] ERROR: REFUSING TO DEPLOY: the database's data directory was initialised by PostgreSQL 18, but the compose model would start the postgres service from postgres:19-alpine (PostgreSQL 19). … it would crash-loop and the database would be DOWN … The tree on disk now describes PostgreSQL 19: do not run './deploy/compose.sh up' or restore.sh from it until the tree that matches the data is back … Nothing was dumped, pulled, recreated or restarted; the running stack is untouched.
```

That last instruction matters as much as the refusal. The refused deploy left
the running stack alone, but the **files** now describe the new major, and
`compose.sh up` gates nothing and would recreate postgres from them
(`restore.sh` now refuses this case itself, see below). Put the previous tree
back first — re-unpack the previous bundle, or
on a git checkout put the previous `VIDRA_*_TAG` pins back and re-run
`deploy.sh`, which checks `vidra-core` out at the deployed tag again.

**The same check runs a second time after step 2's pull**, before the
migrators. Pre-flight prefers a local image's `PG_MAJOR`, and it runs before the
pull, so a floating or re-used tag can pass on the image the host already had
while the pull brings another major. The second pass reads what step 3 would
start, and refuses with `REFUSING TO MIGRATE`: by then the dump was taken and
the images were pulled, but nothing was recreated or restarted.

There is no override for a mismatch. When a major **cannot be determined** the
deploy also stops, and says which case it is:

- **The image will not say** — a floating tag, a bare digest, a custom image
  that is not local yet. `docker pull <image>` (which changes nothing that is
  running) lets the next run read its `PG_MAJOR`. For a custom image with no
  `PG_MAJOR`, check its major by hand and then set
  `VIDRA_POSTGRES_MAJOR_CHECK=warn` in the env file. `warn` turns only this case
  (and a running server that exposes neither `PG_VERSION` nor `psql`) into a
  warning.
- **A postgres container exists but is stopped.** Start the *existing*
  container with `./deploy/compose.sh start postgres` and re-run. Not `up -d`:
  that reconciles the container with the files on disk, i.e. recreates it from
  the new image. `warn` does not apply.
- **A data volume exists but there is no container** — the state
  `compose.sh down` leaves. The volume holds data on a major nothing here can
  read without starting a server, so this is not treated as a first deploy. If
  this tree is still the release that created the volume (nothing newer
  unpacked or checked out), run `./deploy/compose.sh up -d postgres`, wait until
  `./deploy/compose.sh ps postgres` shows it healthy, and re-run; otherwise put
  the previous release's tree back first. A volume left by a failed first
  install that holds nothing can be removed with `docker volume rm <name>` —
  that destroys whatever it holds. `warn` does not apply.

`restore.sh` runs the same check before its confirmation prompt. A mismatch
refuses (`REFUSING TO RESTORE`), because the migration one-shot it runs after
the reload, and then `up -d`, would recreate postgres on the other major. A "cannot tell" only warns: restore is the
recovery tool, and an unreadable version must not block it. The runbook below
passes the check by construction — the empty volume is already running the new
major. The dump's own version is not compared: an older dump into a newer
server is the normal upgrade, and `pg_restore` itself rejects an archive it
cannot read before anything is dropped.

A genuine first deploy (no postgres container **and** no data volume) and
`VIDRA_EXTERNAL_POSTGRES=true` skip the check and log that they did.

`rollback.sh` runs the same check against the rollback target's model before it
pulls: a mismatch refuses and puts the env file back, and every "cannot tell"
only warns, because a rollback runs mid-incident.

**Doing the upgrade.** Dump with the old major, give the new major an empty
volume, restore into it. Keep the old volume until the new one has served for a
while — it is the fastest way back.

**This sequence has not been rehearsed end to end across a real major change.**
It is built from `backup.sh` and `restore.sh` as they stand. Rehearse it on a
copy of the host before you rely on it.

**Downtime starts at step 1**, when the writers are stopped, and lasts until
step 7 finishes; the restore dominates it. Stopping the writers *before* the
dump is what makes the dump complete: anything written between a dump and the
restore of that dump is silently lost. The aside copy in step 4 needs **free
disk equal to the size of the data volume**, on top of the dump (`docker system
df -v` lists volume sizes).

```bash
# 1. With the tree still at the CURRENT release: stop everything except postgres,
#    so nothing can write after the dump. DOWNTIME STARTS HERE. (backup.sh only
#    needs postgres running — it runs pg_dump inside that container.) Then take
#    a fresh dump with the OLD major.
./deploy/compose.sh stop $(./deploy/compose.sh config --services | grep -vx postgres)
./deploy/backup.sh

# 2. The data volume's REAL name, read from the render — never typed. It is
#    <project>_postgres_data only until a project name or a `name:` says
#    otherwise. Check it exists and note the major it holds.
VOL=$(./deploy/compose.sh config --format json | python3 -c 'import json,sys;print(json.load(sys.stdin)["volumes"]["postgres_data"]["name"])')
docker volume inspect "$VOL"
OLD=$(./deploy/compose.sh exec -T postgres sh -c 'cat "$PGDATA/PG_VERSION"')   # e.g. 18
ASIDE="${VOL}_pg${OLD}"

# 3. Stop postgres too. `down` keeps named volumes.
./deploy/compose.sh down

# 4. Copy the old data directory aside, VERIFY THE COPY, and only then remove
#    the original. Pasted as-is this is safe: the removal runs only if the copy
#    succeeded, the copy's PG_VERSION prints the old major (`find`, because the
#    file sits at the volume root or under <major>/docker/ depending on the
#    image's layout), AND both volumes
#    hold the same number of bytes; any failure stops here with the live volume
#    untouched.
docker volume create "$ASIDE" &&
docker run --rm -v "$VOL":/from:ro -v "$ASIDE":/to alpine cp -a /from/. /to/ &&
[ "$(docker run --rm -v "$ASIDE":/to:ro alpine find /to -maxdepth 3 -name PG_VERSION -exec cat {} +)" = "$OLD" ] &&
[ "$(docker run --rm -v "$VOL":/d:ro alpine du -s /d | cut -f1)" = "$(docker run --rm -v "$ASIDE":/d:ro alpine du -s /d | cut -f1)" ] &&
docker volume rm "$VOL" ||
{ echo "aside copy NOT verified - the live volume $VOL was left in place" >&2; false; }

# 5. Bring the tree to the NEW release.
#    Bundle tree:   sudo -u vidra ./deploy/pin-release.sh vX.Y.Z
#                   (downloads, verifies and unpacks the bundle, writes the pins)
#    Git checkout:  git pull in this repo, set the three VIDRA_*_TAG pins in the
#                   env file, then check the nested core out at its pin — that is
#                   where the postgres image is named:
#                   git -C vidra-core fetch --tags && git -C vidra-core checkout --detach <VIDRA_CORE_TAG>

# 6. Start only postgres: the empty volume is initialised by the new major (with
#    POSTGRES_PASSWORD from the env file — it only ever applies to a fresh
#    volume). Wait until `./deploy/compose.sh ps postgres` shows it healthy.
./deploy/compose.sh up -d postgres

# 7. Load the dump. restore.sh drops and recreates the database, reloads it,
#    runs the migrators forward to the pinned release and starts the apps.
./deploy/restore.sh --yes backups/vidra-<stamp>.dump.gz

# 8. Deploy as usual; the major check now passes.
./deploy/deploy.sh
```

Remove the aside volume (`docker volume rm "$ASIDE"`) only once the new major
has served long enough that you would not go back to it.

**Rolling back after a deliberate major upgrade.** The data directory is now on
the new major, and every release older than the upgrade names the old one.

- On a **git checkout**, `rollback.sh` **refuses to roll the app back across
  the upgrade, and there is no override**: it checks the nested `vidra-core` out
  at the target tag, the target's compose file names the old Postgres image, and
  starting that on the new data directory is the same crash loop. The refusal
  puts the env file back. What to do instead: roll **forward** (fix and deploy a
  release on the new major). If you must return to the old release, return the
  data too — stop the stack, put the aside volume back under the original name
  (the copy in step 4, reversed), bring the tree back to the old release and
  deploy it. Everything written since the upgrade is lost.
- On a **bundle tree**, `rollback.sh` rewrites only the `VIDRA_*_TAG` pins — it
  skips the checkout sync, and the compose files on disk stay whatever the last
  unpack left there. So the check passes, postgres stays on the new major and
  only the app images go back, within the usual rollback floor.

**Getting the previous Postgres image back after a refused deploy.** For the
same reason, on a bundle tree `rollback.sh` does **not** bring back the previous
release's `vidra-core/docker-compose.yml`, and with it the previous Postgres
image: re-unpack the previous bundle (see "Upgrade a bundle tree") to get that
compose file back, then deploy. On a git checkout, `deploy.sh` with the previous
pins checks the nested `vidra-core` out at the previous tag, and the compose
file — and its Postgres image — come back with it.

### Secret rotation

`ATProtoKEK()` and `MFAKEK()` in `vidra-core/internal/config/config.go:1257-1274`
both fall back to `FederationKeyKEK` when their own value is unset — verified in
the source, not assumed. So rotating `FEDERATION_KEY_KEK` on an instance that
never set `ATPROTO_KEY_KEK` / `MFA_KEY_KEK` silently destroys those too.

**There is no re-wrap job.** Nothing in the codebase re-encrypts persisted rows
under a new KEK. Rotating an envelope key means the old ciphertext can never be
opened again.

| Secret | Rotation cost | Notes |
|---|---|---|
| `JWT_SECRET` | **Free — logs everyone out.** | Invalidates every access + refresh token. Also re-derives the playback-token signer, so outstanding `?pt=` links for password-protected videos stop working. Rotate freely; just do it off-peak. |
| `SMTP_PASSWORD` | Free | Change at the relay and in the env file, `up -d api`. |
| `STORAGE_S3_ACCESS_KEY` / `STORAGE_S3_SECRET_KEY` | Free | Create the new Spaces key, deploy, then delete the old one — not the other way round. |
| `LIVE_INGEST_SECRET` | Free | Breaks any in-flight RTMP session; new stream keys work immediately. |
| `POSTGRES_PASSWORD` / `REDIS_PASSWORD` | Free, but **two places** | Change the value **and** any explicit `DATABASE_URL` / `REDIS_URL` / `SEARCH_REDIS_URL` that embeds it, then recreate the containers. Redis needs no data migration; Postgres needs `ALTER ROLE … PASSWORD` if the volume already exists (the `POSTGRES_PASSWORD` env only seeds a *fresh* cluster). |
| `SEARCH_INTERNAL_SECRET` | **Must change on BOTH services in ONE deploy** | It is a shared HMAC. The single `${SEARCH_INTERNAL_SECRET}` substitution feeds the api's `SEARCH_INTERNAL_SECRET` and the search service's `INTERNAL_SECRET`, so one env-file edit + one `up -d` is atomic enough. A split rollout means every core→search call 401s until it converges. |
| `FEDERATION_KEY_KEK` | 🔴 **DESTRUCTIVE** | Envelope key over persisted federation actor private keys. Rotating it makes them unreadable — and, via the fallback above, also breaks stored ATProto app passwords and TOTP secrets unless those have their own KEKs set. |
| `MFA_KEY_KEK` | 🔴 **DESTRUCTIVE** | Every stored TOTP secret becomes undecryptable; every user with 2FA is locked out and must be reset by an admin. (Also: leaving this **unset** stores TOTP secrets in **plaintext**, warned about only at `cmd/api/main.go:376`.) |
| `ATPROTO_KEY_KEK` | 🔴 **DESTRUCTIVE** | Every linked Bluesky app password becomes undecryptable; affected users must re-link. |

If you must rotate an envelope KEK, the only safe procedure today is: set the new
KEK, accept that the old ciphertext is dead, and force the affected users through
re-enrolment (disable + re-enroll TOTP, re-link ATProto, regenerate federation
actor keys). Plan it as a user-visible event, not as an ops task.

### Enabling federation

Federation is off by default (`FEDERATION_ENABLED=false`). Turning it on
publishes your channels to the fediverse under identities that **cannot be
renamed or regenerated later**, so do the steps in this order; each one is a
precondition of the next.

1. **Final public hostname first.** DNS and TLS must already serve the hostname
   the instance will keep for good. Actor ids, keys and every follower edge on
   a peer embed that base URL, and PeerTube does not support a host change.
   Never enable federation on a temporary, staging or beta hostname: its
   identities would be orphaned the day the real hostname takes over, and would
   duplicate the real instance's channels under another host. If you need a
   public test, use a separate throwaway host.
2. **Set `PUBLIC_BASE_URL` to that hostname.** It must be an `https` origin with
   no path; with federation on the api refuses to boot otherwise
   (`config.go`, the `FederationEnabled` block of `validate`). Redeploy and
   confirm the site answers on it.
3. **Generate `FEDERATION_KEY_KEK` once, and store it off the server.** It is
   generated the same way as `MFA_KEY_KEK` (base64 of exactly 32 bytes):

   ```sh
   openssl rand -base64 32
   ```

   Put the value in `env/production.env` and also in a secrets store separate
   from the server, exactly as you keep `MFA_KEY_KEK` (see the backup notes
   below): a restored database without it cannot open any actor key. **Do not
   rotate it afterwards** - there is no re-wrap job, and `MFA_KEY_KEK` and
   `ATPROTO_KEY_KEK` fall back to it; see the [secret rotation
   table](#secret-rotation), where it is marked destructive. Deploy with
   `FEDERATION_ENABLED` still `false`: the api reads the KEK whether or not
   federation is on.
4. **Re-run any PeerTube import only after the KEK is deployed.** The importer
   (`peertube-import`) reads the same `FEDERATION_KEY_KEK` and seals the actor
   private keys it stores; with the KEK unset it stores them as raw PEM
   (`internal/peertubeimport/importer.go`, `sealPrivateKey`, and the "stored
   UNENCRYPTED" warning in `cmd/api/main.go`). The api opens either form, so a
   raw row still works, but it stays raw: nothing in vidra-core seals existing
   rows afterwards, and sealing them later means regenerating the actor keys.
   Import after the KEK, not before.
5. **Probe the edge.** Behind a CDN, WAF or reverse proxy, check that
   ActivityPub gets through before peers find out the hard way. Run
   `bash tests/edge-ap-probe.sh --base-url https://<your-host> --account
   <local-account> [--pre-503]`; see [Edge ActivityPub probe](#edge-activitypub-probe).
   On v0.7.25 or older add `--pre-503`, because this step runs with federation
   still off and those releases answer 404 to ActivityPub then. While federation
   is off the probe can only show that the edge lets requests reach the app.
6. **Set `FEDERATION_ENABLED=true` last**, redeploy, and re-run the probe: it
   now exercises the real routes.

While federation is off, an ActivityPub request (a `GET` with an
`application/activity+json` or `ld+json` `Accept` on an actor, collection or
object id, or a `POST` to an inbox) is answered:

- **Releases up to and including v0.7.25: `404`**, because the routes are not
  mounted. A PeerTube peer that refreshes an actor or video and gets `404`
  **deletes its copy** (the actor, its videos and the follows on it). Do not
  leave an instance that federated before, such as one migrated from PeerTube,
  on these releases with federation off longer than needed.
- **The release after v0.7.25: `503`** with `Retry-After` and `Cache-Control:
  no-store`, which a peer treats as "not now" and keeps its copy. These
  refusals are logged at `WARN`, not `ERROR`, but they still count in the `5xx`
  status class of the request metrics (vidra-core `docs/operations.md`), so an
  instance with federation off shows them there. Webfinger and nodeinfo are
  unchanged.

**Operating a federated instance (vidra-core `main`; merged, not part of any
release this README names).** Four things the app does not do for you:

- **Rate-limit `POST /inbox` and the per-actor inboxes per client IP at the
  edge.** The in-app budgets on inbound-path actor fetches are in memory and
  per process (`internal/federation/actor_fetch_gate.go`): with several api
  replicas each holds its own, and a restart empties them. They bound what one
  process spends fetching actors; they are not a per-IP limit, and this repo
  ships none.
- **Actor fetches are https-only in production.** A peer reachable only over
  plain `http` cannot be resolved, so its signed requests are refused. Cloud
  metadata addresses are blocked in every mode. The rule also applies to actors
  already cached with an `http://` URL; vidra-core `docs/operations.md` has the
  read-only query that counts them (search it for `remote_actors`), and it is
  worth running before federation is enabled.
- **Peers whose signing keys fall below the key policy are refused.** The
  policy (`internal/httpsig`, `CheckKeyPolicy`) accepts RSA keys of 2048 to 8192
  bits with an odd exponent of at least 3; a smaller key, such as a 1024-bit
  one from an old server, fails signature verification like any bad signature.
- **A refused actor fetch shows up only in a metric.** The counter
  `vidra_federation_inbound_actor_fetch_refused_total{reason}` is incremented
  when the budget refuses a fetch before the network. **No alert ships for
  it**: add your own rule if you want to hear about a peer being starved, or
  about a flood.

### Email

- **DigitalOcean blocks outbound ports 25, 465 AND 587** on every Droplet,
  including traffic through a Reserved IP, and documents no appeal path (doc
  updated 2026-07-13). Direct-to-MX delivery will not work, and neither will the
  `SMTP_PORT=587` default: on DO, use a relay that listens on a port nobody
  filters (2525/2587) or an HTTPS API provider. Other hosts block less — the
  per-host port table, the provider shortlist and a failure-by-failure triage
  live in [`docs/outbound-email.md`](../docs/outbound-email.md).
- `SMTP_FROM` must be a domain you control, with **SPF** and **DKIM** published
  for the relay you chose (plus a **DMARC** record once those pass). Without
  them, password-reset and email-verification mail lands in spam and users
  conclude the site is broken.
- `MAIL_ENABLED=true` requires `SMTP_HOST` and `SMTP_FROM`; the api refuses to
  boot in production otherwise.
- **Never set `DEV_MAIL_CAPTURE_ENABLED=true` in production.** It exposes
  `GET /api/v1/dev/email-token`, which returns a live password-reset token for
  any address. It is gated in code (config validation plus the route
  registration) and 404'd at the edge by `deploy/Caddyfile`; do not go looking
  for a fourth way around it.

---

## Staging → production promotion

Staging runs production config with throwaway data. Promote by deploying the
**exact image tags** staging validated: `./deploy/rollback.sh` and
`./deploy/deploy.sh` both work from the `VIDRA_CORE_TAG` / `VIDRA_USER_TAG` /
`VIDRA_SEARCH_TAG` values in the env file, so promotion is copying three lines.

**The same image serves every environment.** This used to be the opposite: the
frontend inlined `NEXT_PUBLIC_API_BASE_URL` into the client bundle at build time,
so a staging host with a different origin needed its own build. It no longer
does. The container reads `PUBLIC_API_BASE_URL` (which `docker-compose.yml` fills
from the env file's `NEXT_PUBLIC_API_BASE_URL`) and serves it to the browser as
`/runtime-config.js`, so the origin is a **restart**, not a rebuild. The
build-time inline survives only as the dev/e2e fallback.

CI still publishes one `vidra-user` image per release and its workflow still
requires the `NEXT_PUBLIC_API_BASE_URL` repository variable to be set — that gate
has not changed — but the value it bakes is now only what a container that was
given no runtime origin would fall back to. Under the single-origin topology it
is the site origin anyway.

---

## Backups & restore

To test the nightly backup after loss of the application host, follow the
[independent recovery drill](RECOVERY-DRILL.md). For a versioned snapshot of
the complete single-host install, including media and a recoverable copy of
newer data before rollback, see the [install snapshot guide](SNAPSHOTS.md).

A complete `./deploy/backup.sh` run (including the systemd timer) produces
**two files** with the same UTC timestamp (three with the [reference IPFS node](#reference-ipfs-node) on). Inspect the log for an incomplete or
missing config archive and check that the expected members are present.

| File | Contents | Kept |
|---|---|---|
| `backups/vidra-<UTC>.dump.gz` | Custom-format `pg_dump`, verified with `pg_restore -l` before it is kept | 14 daily + 8 weekly |
| `backups/vidra-config-<UTC>.tar.gz` | Selected in-tree `ENV_FILE`, generated `deploy/Caddyfile.local`, and `env/atproto-pds.env` when present. Members are repo-relative. Archive mode is 0600. | 14 daily + 8 weekly |

plus a `backups/last_success` marker — `<RFC3339Z> <dump filename>`, which is
what `vidra doctor` reads to judge backup age against a 26-hour window. Its
format is a contract; do not "improve" it.

- **One dump covers both services.** vidra-search shares the core database in the
  `search` schema, so a database-wide dump already includes it.
- **Restore the original application keys with the dump.** `env/production.env`
  holds application secrets including `MFA_KEY_KEK`, which is generated once, is the
  key-encryption key for stored TOTP secrets, and is not derivable again — restore
  a database without it and every user's second factor is undecryptable.
  `deploy/Caddyfile.local` is generated by `vidra setup` and gitignored, so it
  existed *only* on the host that died. Until wave 5 the off-site bucket held a
  full history of dumps and nothing that could read them.
- **Off-site is opt-in and you must opt in.** Set `BACKUP_RCLONE_REMOTE` (with
  `rclone` installed) or `BACKUP_S3_URI` + `BACKUP_S3_ENDPOINT` (with the `aws`
  CLI). Use a bucket in a **different region from the media Space**. Both files
  go to the same target; there is deliberately no separate knob, because sending
  the dump away and leaving its config on the dead host is the exact failure the
  archive closes. Without `BACKUP_AGE_RECIPIENTS` (see "Off-site with
  client-side encryption (age)") or an rclone remote of `type = crypt`, the
  config archive is **refused** off-site: the dump still uploads, the archive
  stays local, and the run exits non-zero (pinging `/fail`, leaving
  `last_success` alone) until you set one of those or accept plaintext with
  `BACKUP_OFFSITE_PLAINTEXT=true`. These backup/monitor knobs are read from the
  selected `ENV_FILE` as well as the process environment; an exported value
  wins, including an explicitly empty value for a one-off disable. Released
  v0.7.5 scripts require the process environment instead; the [migration
  guide](../docs/peertube-migration.md) includes the compatible systemd
  `EnvironmentFile` setup. Client settings such as `RCLONE_CONFIG` and AWS
  credentials still belong in the client environment or its private
  configuration, not in Vidra's env file.
- **A hand-run backup on an off-site host fails instead of keeping a silent
  local copy.** The remote usually lives in `/etc/vidra/backup.env`, which the
  systemd unit loads only if it is wired to it (the shipped unit has the
  `EnvironmentFile` line commented out; check `systemctl cat vidra-backup.service`)
  and which your shell never loads. `backup.sh` never loads that file (it also
  holds `RCLONE_CONFIG`/`AWS_*`, which a hand run cannot reproduce), but a **hand
  run** (no non-empty `INVOCATION_ID`) with no target in the environment or
  `ENV_FILE` checks whether the file *names* one — a presence check, the value is
  never used or printed. If it does, or the file exists but cannot be read, the
  run still writes the local dump and config archive and runs retention, then
  **exits non-zero** without advancing `last_success` (and pings `/fail`). It does
  not upload. The durable fix is to put `BACKUP_RCLONE_REMOTE` (or
  `BACKUP_S3_URI`) in the stack `ENV_FILE`, which every kind of run reads — hand,
  `make backup`, and **cron** hosts that do not use the systemd unit; client
  settings (`RCLONE_CONFIG`, `AWS_*`) must still come from the caller's
  environment. On a host that uses the unit, `sudo systemctl start
  vidra-backup.service` runs with the unit's environment, but confirm the
  off-site upload line in `journalctl -u vidra-backup.service` rather than assume
  it. To accept local-only for one run, export EITHER target variable empty
  (`BACKUP_RCLONE_REMOTE= ./deploy/backup.sh`; `BACKUP_S3_URI=` does the same for
  both). Under systemd the file is never consulted; a host with no such file, or
  one naming no target, behaves exactly as before. `BACKUP_HOST_ENV_FILE`
  overrides the path (empty or `/dev/null` means no file). To make a missing
  target fatal for every run, set `BACKUP_REQUIRE_OFFSITE=true` in the process
  environment or `ENV_FILE` (same truthy spellings as the other flags); it, too,
  prunes before failing.
- **Alert on a *missing* backup**, not just a failing one. Set
  `HEALTHCHECKS_URL=https://hc-ping.com/<uuid>`; the script pings `/start`,
  `/fail` on any error, and success at the end, so a droplet that stops running
  the timer at all still pages you.
- **Media is not in either file.** With `STORAGE_BACKEND=s3` that is deliberate
  and the durability settings are the provider's — see
  [S3-canonical deployments](#s3-canonical-deployments) below, which is also
  where the versioning-without-a-lifecycle-rule billing trap is written down.
  With `local`, see
  [Local media volume snapshots](#local-media-volume-snapshots).
- **Redis** is a cache + rate-limit/dedup store: no backup needed, and it may be
  flushed at any time.
- **External Postgres takes no backup here at all.** With
  `VIDRA_EXTERNAL_POSTGRES=true` both `backup.sh` and `restore.sh` refuse
  outright — they work by `docker exec` inside a container that overlay keeps out
  of the project — and you use your provider's automated backups and PITR
  instead. The refusal is placed *before* the healthchecks.io ping on purpose, so
  the dead-man's switch stays silent and the inactivity alert fires. That is the
  honest signal for a host that genuinely backs nothing up from here. It also
  means such a host gets **no config archive** either: back up
  `env/production.env` and `deploy/Caddyfile.local` yourself.
- **Restore drill (quarterly).** Use an independently held key to recover the
  latest off-site database and config pair on a separate machine. Check media
  and application behavior. [Procedure and acceptance criteria](RECOVERY-DRILL.md)

### Reference IPFS node

With `IPFS_REFERENCE_ENABLED=true`, `backup.sh` writes a third file,
`backups/vidra-ipfs-reference-<UTC>.tar.gz`: the node's `ipfs_reference_repo`
volume (its config, which holds the node's **private identity key**, plus its
datastore). The node is paused while the archive is taken, so `/ipfs/*`
responses stall for that long, at most `BACKUP_IPFS_REFERENCE_TIMEOUT` seconds
(default 600; a copy still running then is abandoned and fails the run). A
normal exit, a failure and SIGHUP/SIGINT/SIGTERM all unpause it; SIGKILL (or
the host losing power) cannot be caught and leaves it paused, so the next run
unpauses a node it finds paused before taking its own archive, and removes any
`vidra-ipfs-reference-*.tar.gz.part` such a run left (it holds the private key
and no retention rule matches it). A signal sent only to the backup's own bash
process (`kill <pid>`, rather than Ctrl-C or `systemctl stop`, which reach the
whole process group) is handled only once the running copy finishes, so the
node can stay paused for up to `BACKUP_IPFS_REFERENCE_TIMEOUT` seconds after
it; signal the process group (`kill -- -<pgid>`) to stop a run promptly.
A node that is not running, or an archive that fails, still keeps the dump and
config archive but fails the run (no `last_success`, `/fail` ping). Retention
is the same 14 daily + 8 weekly.

- **Off-site only encrypted.** The archive goes off-site only through
  `BACKUP_AGE_RECIPIENTS` or an rclone `crypt` remote. `BACKUP_OFFSITE_PLAINTEXT`
  does not cover it: on a plaintext target it stays local and the run fails.
  The local copy is mode 0600, like the config archive.
- **Custody.** Whoever holds the age private key (or the crypt remote's
  password) can impersonate this node's IPFS peer identity. Keep that key with
  the people who already hold the config archive's key, never on this host.
  Whether the identity should be backed up at all, or regenerated on recovery,
  is an open owner decision.
- **The RPC token file** (`IPFS_REFERENCE_RPC_TOKEN_FILE`) lives outside the
  tree and is in no archive. Generate a new one on a new host.

### Off-site with client-side encryption (age)

Set `BACKUP_AGE_RECIPIENTS` (one or more age `age1…` public keys, space- or
comma-separated) and `backup.sh` encrypts every off-site file with `age` before
upload, storing `<name>.age`; local copies stay plaintext so `restore.sh` is
unchanged. Works with both `BACKUP_RCLONE_REMOTE` and `BACKUP_S3_URI`. It aborts
if `age` is missing or encryption fails — never a plaintext fallback. Generate
the pair with `age-keygen -o key.txt`, put only the public key on the server,
and keep `key.txt` **off the server** (a password manager or offline media). To
restore: `age -d -i key.txt file.age > file`, then proceed as below.

### Off-site with client-side encryption (rclone crypt)

Without age, a plain remote receives the dump **plaintext** (and the config
archive only if you set `BACKUP_OFFSITE_PLAINTEXT=true`). For an off-site copy
on a provider you do not fully trust — and for provider independence in general
— point `BACKUP_RCLONE_REMOTE` at an **rclone `crypt` remote layered over your
object store**, so everything is encrypted **client-side before upload** and the
provider only ever stores ciphertext. This is the shipped, no-code-change path;
`deploy/backup.sh` just runs `rclone copyto` to the remote you configure.

Choose an off-site provider that is independent of your media store — a
**different company and region**, not just a different bucket — so that a single
provider or account failure cannot take both your media and your backups. A
demonstrated example is Cloudflare R2 as the off-site target while media stays in
Backblaze B2 (see [`docs/runtime-acceptance-offsite-v0.6.5.md`](../docs/runtime-acceptance-offsite-v0.6.5.md)).

Configure it once with `rclone config`: an S3 remote for the object store, then a
`crypt` remote wrapping it. The crypt remote is what `BACKUP_RCLONE_REMOTE`
points at. Sketch of `~/.config/rclone/rclone.conf` (no real secrets shown):

```ini
# 1. The object-store remote (example: Cloudflare R2 via its S3 API).
[r2]
type = s3
provider = Cloudflare
access_key_id = <scoped-key-id>
secret_access_key = <scoped-key-secret>
endpoint = https://<account-id>.r2.cloudflarestorage.com

# 2. The crypt remote layered over a bucket/path in the store above.
#    filename_encryption = standard hides the object names too, not just bodies.
[offsite]
type = crypt
remote = r2:vidra-backup
filename_encryption = standard
password = <obscured-by-rclone-config>
password2 = <obscured-salt>
```

```bash
# In env/production.env (untracked; never commit secrets):
BACKUP_RCLONE_REMOTE=offsite:
```

- **Use a current rclone.** Older rclone against R2 logs a **harmless HTTP 501**
  when it sets an object's mod-time and then **succeeds on a retry** — the bytes
  are intact, but the noise is alarming in a backup log. rclone **1.75.1** was
  verified to upload **cleanly with no errors**; the distro **1.60.1** works with
  the 501-then-retry. Install a current rclone rather than relying on the distro
  package.
- **CRITICAL — store the crypt password independently of the server.** The
  `crypt` password (and `password2` salt) is what decrypts the off-site copy.
  `rclone config` keeps it obscured **on this host**, inside the same
  `env/offsite.env` / rclone config that the host holds — which is gone the
  moment the host is. Keep the crypt password in a **password manager or other
  store separate from the server**, exactly as you keep `MFA_KEY_KEK`: lose the
  host and the crypt password together and the encrypted off-site backups are
  **unrecoverable ciphertext**. Retain the crypt recovery config separately from
  the encrypted bucket.
- **Recovery still uses the same order below.** Fetch both files for one stamp
  with `rclone copy "$BACKUP_RCLONE_REMOTE/…"` — rclone decrypts transparently
  once the crypt remote is configured with the password you stored elsewhere —
  then restore config-first exactly as in the next section.

### Disaster recovery: rebuild the host, in this order

The order matters and it is not the obvious one. `restore.sh` **refuses to run
while `deploy/Caddyfile.local` is missing** — `docker-compose.prod.yml` mounts
that file, and a missing bind-mount source is created by Docker as an empty
*directory*, which crash-loops Caddy with every app container perfectly healthy.
So the configuration has to land before the database, not after:

```bash
# 1. Fetch both files for the SAME stamp from off-site into a scratch directory
#    that is NOT /opt/vidra (the installer refuses a non-empty one, see below).
umask 077
install -d -m 0700 ~/dr && cd ~/dr
rclone copy "$BACKUP_RCLONE_REMOTE/vidra-config-20260820T031500Z.tar.gz" .
rclone copy "$BACKUP_RCLONE_REMOTE/vidra-20260820T031500Z.dump.gz"        .
# With BACKUP_AGE_RECIPIENTS set the objects are <name>.age: decrypt each with
# `age -d -i key.txt` first (see "Off-site with client-side encryption (age)").

# 2. Find the release the dump was taken under: the config archive's env file
#    pins it. Read it without extracting anything.
tar -xzOf vidra-config-20260820T031500Z.tar.gz env/production.env | grep '^VIDRA_.*_TAG='
#    VIDRA_CORE_TAG=v0.7.5 -> use that tag below.

# 3. The release tree and the CLI, WITHOUT the setup interview. --no-setup is the
#    whole point: the interview mints a fresh JWT secret and fresh *_KEK values,
#    and over a restored database that orphans every sealed column.
curl -fsSL https://raw.githubusercontent.com/yegamble/vidra/main/install.sh \
  | sh -s -- --yes --no-setup --ref v0.7.5
#    A host that was a git checkout install: add --git to get a checkout pinned
#    at that tag (never `git clone` main - that is not the release the dump was
#    taken under).

# 4. Then the service user, backups/ and the timer - AFTER the install, never
#    before: install.sh refuses a non-empty /opt/vidra. A host that cloud-init
#    already ran provision.sh on: move /opt/vidra/backups aside, install, then
#    move it back. Create backups/ explicitly: v0.7.5's provision.sh does not,
#    and its bundle ships none, so the copy below would fail without it.
cd /opt/vidra && sudo ./deploy/provision.sh --yes
sudo install -d -m 0700 -o vidra -g vidra /opt/vidra/backups
sudo install -m 0600 -o vidra -g vidra ~/dr/vidra-* backups/

# 5. Configuration FIRST. Restores env/production.env (0600) and
#    deploy/Caddyfile.local to exactly where the compose chain looks for them.
#    As the service user, so the 0600 env file is readable by what runs deploy.
sudo -u vidra tar -xzf backups/vidra-config-20260820T031500Z.tar.gz -C /opt/vidra
#    A git-checkout install only: git check-ignore -v env/production.env  (MUST match)
#    A bundle tree has no .git, so there is nothing to commit it to.

# 6. Restore the local media volume or configure the recovered object store.
#    In a drill, isolate the stack and override production endpoints before boot.
#    Bring up just enough to restore into, then restore. As the service user:
#    after provision.sh it alone can read the 0600 env file, and it is the one
#    in the docker group, so the login user gets a permission error here.
sudo -u vidra ./deploy/compose.sh up -d postgres
#    For a native reference reader, provision its escrowed cluster login now.
#    Confirm the target is the replacement, then allow database replacement.
sudo -u vidra env RESTORE_MEDIA_TIMEOUT=36h ./deploy/restore.sh \
  --yes --require-media-consistent backups/vidra-20260820T031500Z.dump.gz

# 7. Complete the deploy and verify readiness, login and playback through a
#    private route. During a real recovery, switch DNS after the owner accepts
#    the results and confirms the rollback point.
```

When the dump includes the native reference view grant, the restore needs its
cluster login before step 6 replays permissions. Reapply the login’s per-database
settings after the restore. [Native reader restore procedure](ipfs-reference/runtime/native/README.md#restore-a-database-that-grants-the-native-reader-access)

Two things to check before you trust the result. The env file pins
`VIDRA_*_TAG`, so the rebuilt host comes back on **the release the dump was
taken under** — which is what you want, and is worth reading rather than
assuming. And the archive is only as fresh as the last successful run: if
`vidra setup` regenerated the Caddyfile or rotated a secret *after* the newest
archive, that change is not in it.

`./deploy/restore.sh` refuses to run without `--yes` or
`RESTORE_CONFIRM=<database name>`. It validates the archive, **checks that the
pinned images can reach the dump's schema**, and only THEN stops api + search +
frontend (search shares the database, so leaving it up means it reconnects
mid-restore), drops and recreates the database, restores with `-j4`, runs both
migrators to bring the schema to HEAD, and checks referenced media. The default
check warns on a media error and continues to startup. The strict check above
keeps the application services stopped if verification fails. On success it
starts the services and polls `/readyz`.

**Archive and schema preflight refusals happen before the services stop.**
Later failures, including strict media verification, can leave the replacement
database restored and the application unavailable. Keep the findings for
recovery before resuming service.

The schema check is the one that has to happen *before* the drop, because
everything after it is irreversible. It reads the dump's `schema_migrations` and
`vidra_search_migrations` versions straight out of the archive (no temporary
database) and asks each pinned image what it embeds:

| dump vs image | what happens |
| --- | --- |
| dump **ahead** of the image | refused, naming both numbers and the tag to set |
| dump ledger **dirty** | refused — both migrators reject a dirty ledger, after the drop |
| dump **behind** | allowed; the migrators apply the difference (the forward path) |
| equal | allowed |
| image cannot answer `migrate embedded-max` | reported **NOT CHECKED**, allowed |

`--allow-schema-mismatch` turns both refusals into warnings. Use it when you
already know what the migrator will do — for example restoring a dirty dump you
intend to repair with `migrate force` afterwards.

### Restoring the reference IPFS node; rolling back

`restore.sh` puts back the archive written with the dump
(`vidra-<UTC>.dump.gz` pairs with `vidra-ipfs-reference-<UTC>.tar.gz`), or
the one named by `--ipfs-reference-archive`, just before start-up. A missing
or unusable archive only warns. The node then keeps what its volume holds;
on a new host it starts with a new identity and nothing pinned. Nothing
re-adds pinned videos from the database: the enroller enrols videos its
ledger has no row for and does not re-check a row it already marked pinned,
so such a node keeps answering 404 for them. An archive named by hand whose timestamp is not the
dump's (or cannot be read from either name) is restored with a warning: the
database's pin ledger and the node's pins may then disagree. Passing
`--ipfs-reference-archive` with `IPFS_REFERENCE_ENABLED` off warns that
nothing was restored.

The archive is extracted into `.vidra-restore/` inside the volume and checked
for `ipfs/config` before the live repo is touched, so a truncated or
unreadable archive leaves the old repo in place instead of an empty volume
(which would start the node with a fresh identity). The volume needs free
space for at least the archive's unpacked size: old and new repo coexist on
it until the swap is verified. The swap then only renames: the old entries
move aside into `.vidra-old/`, the staging dir is renamed `.vidra-new/` and
its entries move in, and `.vidra-old/` is deleted only once `.vidra-new/` is
empty and `config` is in place. Whatever stops it (an error, a signal,
`SIGKILL`, the container being killed), one complete repo stays on the
volume, and the `.vidra-*` directories left behind say where it stopped.

If the node step fails after the database is restored, do not re-run
`restore.sh`. Repeat the step by hand instead:
`./deploy/compose.sh stop ipfs-reference-kubo`, then

```sh
docker run --rm -i --network none --user 1000:100 --volumes-from <kubo container> \
  --entrypoint sh <its image> -c 'set -e
if [ -e /data/ipfs/.vidra-old ] || [ -e /data/ipfs/.vidra-new ]; then
  echo "refusing: /data/ipfs/.vidra-old or /data/ipfs/.vidra-new exists, so an earlier restore stopped mid-swap and one of them may hold the only complete repo. Nothing was changed. Follow Restoring the reference IPFS node in deploy/README.md." >&2
  exit 1
fi
trap "rm -rf /data/ipfs/.vidra-restore" EXIT
rm -rf /data/ipfs/.vidra-restore
mkdir /data/ipfs/.vidra-restore
tar -xzf - -C /data/ipfs/.vidra-restore
test -f /data/ipfs/.vidra-restore/ipfs/config
trap - EXIT
mkdir /data/ipfs/.vidra-old
find /data/ipfs -mindepth 1 -maxdepth 1 ! -name ".vidra-*" -exec mv {} /data/ipfs/.vidra-old/ ";"
if find /data/ipfs -mindepth 1 -maxdepth 1 ! -name ".vidra-*" | grep -q .; then
  echo "could not move the old repo aside; the new one is intact in /data/ipfs/.vidra-restore/ipfs. See deploy/README.md." >&2
  exit 1
fi
mv /data/ipfs/.vidra-restore /data/ipfs/.vidra-new
find /data/ipfs/.vidra-new/ipfs -mindepth 1 -maxdepth 1 -exec mv {} /data/ipfs/ ";"
if ! rmdir /data/ipfs/.vidra-new/ipfs /data/ipfs/.vidra-new || ! test -f /data/ipfs/config; then
  echo "could not move the new repo into place; the old one is intact in /data/ipfs/.vidra-old. See deploy/README.md." >&2
  exit 1
fi
rm -rf /data/ipfs/.vidra-old' < <archive>
```

then `./deploy/compose.sh up -d --no-build ipfs-reference-kubo`.

**If it refuses because `.vidra-old` or `.vidra-new` exists**, an earlier
restore stopped mid-swap, and that directory may hold the only complete repo,
so nothing deletes it on its own. Look at which `.vidra-*` directories are in
the volume (`docker run --rm --volumes-from <kubo container> --entrypoint ls
<its image> -a /data/ipfs`) and run the matching commands with
`docker run --rm --network none --user 1000:100 --volumes-from <kubo container> --entrypoint sh <its image> -c '<commands>'`,
then repeat the restore above:

```sh
# .vidra-restore and .vidra-old
# Stopped while moving the OLD repo aside: the new repo is complete in
# .vidra-restore/ipfs, the old one is split. Put the old one back.
find /data/ipfs/.vidra-old -mindepth 1 -maxdepth 1 -exec mv {} /data/ipfs/ ";"
rmdir /data/ipfs/.vidra-old && rm -rf /data/ipfs/.vidra-restore
```

```sh
# .vidra-new and .vidra-old
# Stopped while moving the NEW repo in: the old repo is complete in
# .vidra-old. Finish moving the new one in, then drop the old one.
find /data/ipfs/.vidra-new/ipfs -mindepth 1 -maxdepth 1 -exec mv {} /data/ipfs/ ";"
rmdir /data/ipfs/.vidra-new/ipfs /data/ipfs/.vidra-new && test -f /data/ipfs/config && rm -rf /data/ipfs/.vidra-old
```

```sh
# .vidra-old alone
# Stopped after the swap completed: the new repo is in place.
test -f /data/ipfs/config && rm -rf /data/ipfs/.vidra-old
```

Each `rmdir` fails if a move did not happen; stop and look before going on.

A restored archive's node config is trusted as it stands (the node runs
whatever its `config` says), so only restore archives you made yourself.

With the profile on, `rollback.sh` refuses a core older than
`MIN_IPFS_REFERENCE_CORE_TAG` (`deploy/lib.sh`) unless you pass
`--allow-ipfs-reference-below-floor`. The floor is v0.7.60, the first core
that can remove a video from the node; an older core would leave withdrawn
videos readable.

### S3-canonical deployments

`STORAGE_BACKEND=s3` is the production default, and it moves one job off this
host and onto your provider: **media durability is a bucket setting, not a
script.** There is no media in either backup file and there never will be —
nothing a shell script here could do would beat what the provider already offers.
So configure it deliberately, because the defaults of the cheapest target are
also the most expensive ones.

Set version history and replication according to the failures your site needs
to survive. The two controls can be combined.

| | What it protects against | What it costs |
|---|---|---|
| **Versioning** | A delete or an overwrite — yours, or a compromised key's. The previous bytes are still there. | Every superseded version keeps billing **until a lifecycle rule removes it**. |
| **Cross-region replication** | Loss of the source region for versions that have reached the destination. Recovery after source-account loss also requires independently controlled destination access. | A second copy's storage and transfer costs. |

Versioning is the one most operators reach for and the one with the trap.

**If you turn versioning on, pair it with a lifecycle rule that expires
non-current versions.** Without one, a versioned bucket never reclaims anything:
a delete writes a *delete marker* (Backblaze calls it a *hide marker*) and the
previous version keeps existing and keeps billing, forever. Vidra's media GC
deletes orphaned objects — a deleted video's HLS tree, a superseded original —
and on such a bucket a *successful* sweep frees exactly zero bytes while
reporting that it deleted thousands of objects. Both numbers are true; only one
is on the invoice.

This matters most on **Backblaze B2, whose buckets are versioned by default**,
so the expensive case is the default case for the cheapest storage target.

`vidra doctor` reports it under **object retention**, and that ⚠ is the same
fact from the other end: it reads the bucket's versioning and lifecycle
configuration and warns when versioning is on with no `NoncurrentVersionExpiration`
rule. A green **object retention** line means either "not versioned" or
"versioned *and* expiring non-current versions" — those are the two supported
shapes. Thirty days of non-current retention is a sane default: long enough to
undo an accidental delete, short enough that the bill stops growing.

**The ordering hazard, stated plainly.** The nightly dump is a snapshot of the
database at time T. The bucket is whatever it is at T+n, because its durability
runs on the provider's schedule and not on this one. Restore them and the two
are no longer a matched pair, in both directions:

- **object with no row** — media uploaded after the dump. Harmless to viewers,
  and it is what the media-GC safety rails exist for: the ownership marker
  refuses to delete from a store this install has not been shown to own, the
  orphan-ratio breaker refuses a sweep that finds an implausible share of the
  store to be garbage (a freshly restored older database looks *exactly* like
  "almost everything is an orphan"), and the first sweep after any restart is
  always a dry run. Without those rails a restore would be followed, within 24
  hours, by a GC pass that deleted every object the older dump does not mention.
- **row with no object** — media deleted after the dump, or a bucket restored
  from a different point in time. Nothing detects this on its own: the api just
  404s that one video, forever, and you hear about it from a viewer.

`restore.sh` closes the second half automatically. After both migrators and
before the stack comes back up it runs the fast pass:

```bash
docker compose … run --rm api verify-blobs --timeout=10m
```

By default it **does not block the restore.** Exit `3` (verified, and it is wrong) prints a
warning block naming the missing keys and continues; exit `1` (could not verify
— bucket or database unreachable) prints a different warning and continues.
Aborting there would leave the site down over a media problem that not booting
does not fix.

For a recovery acceptance drill, require the stronger check before application
startup:

```bash
RESTORE_MEDIA_TIMEOUT=36h ./deploy/restore.sh --yes --require-media-consistent backups/<point>.dump.gz
```

This mode runs `verify-blobs --hash --deep --json` and fails on every nonzero exit,
including missing media, timeout, an unreachable store or an unsupported command.
The database has already been restored; api, search and frontend stay stopped.
The timeout defaults to 24h and accepts a positive integer followed by `s`, `m`
or `h`; invalid values refuse before Docker or database actions. Python 3 is
required to validate the report. The JSON must carry integer
`deep_verification_version=1`; an older image's successful directory-only check,
malformed output or an unknown version also keeps apps stopped. Use the exact
published candidate with complete dependency verification. A passing command
does not prove decoder/browser playback, independent hashes for objects without
recorded digests, source disconnection or a matched backup point.

**When to run it by hand, with `--hash`.** The fast pass reads no bytes — it
asks the store whether each object exists. `--hash` re-downloads every object
that has a recorded digest and compares, which is the only mode that detects
media that is *present but corrupt*. It reads the whole library, so give it a
real timeout and run it:

- after a **bucket-level restore** or a provider incident, where the objects came
  back but you have no independent evidence they came back intact;
- after **moving the media store** (the storage-migration campaign verifies each
  copy in flight, but this is the whole-library statement at the end);
- on whatever **periodic schedule** you are willing to pay the reads for — this
  is a full read of every original, so it is a deliberate cost, not a cron
  default.

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  --env-file env/production.env run --rm api verify-blobs --hash --deep --timeout=4h
```

`--deep` additionally walks each HLS tree through the storage backend instead of
trusting that a present master manifest implies a present ladder — worth adding
after anything that touched the store wholesale, because a partial restore that
brought back one small text file per video and none of the segments passes the
fast pass with a clean bill of health and plays nothing.

Two things it deliberately does not do: it never writes (no repair mode — every
plausible repair destroys information, and only you know which of the two stores
is the stale one), and it must not be run **during a storage migration**, when
the two stores are deliberately out of step. It says so in its own output, and
`vidra doctor`'s **storage migration** check reports the same fact before you
start. Full reference: "Verifying media consistency" in
`vidra-core/docs/operations.md`.

### Local media volume snapshots

**The nightly backup does not touch a single byte of media.** With
`STORAGE_BACKEND=s3` that is correct and deliberate — use the object store's own
versioning and cross-region replication, which is better than anything a shell
script here could do. With `STORAGE_BACKEND=local` it means the uploads live in
a Docker named volume that nothing backs up, while the rows pointing at them are
dumped every night. Restore that dump onto a new host and you get a complete
catalogue of videos that will not play.

The volumes, as Docker names them (the compose project is `vidra`, so each is
prefixed):

| Volume | Holds | Back it up? |
|---|---|---|
| `vidra_media_data` | `/app/data` — originals, HLS renditions, thumbnails, storyboards | **Yes**, when `STORAGE_BACKEND=local`. This is the one. |
| `vidra_caddy_data` | ACME account key + issued certificates | Worth it. Losing it re-orders every certificate, and Let's Encrypt's duplicate-certificate limit is 5/week. |
| `vidra_caddy_config` | Caddy's autosaved JSON config | No — regenerated from `Caddyfile.local`, which the config archive already carries. |
| `vidra_ipfs_data` | Pinned content, with the `ipfs` profile on | Yes, if you are the only pinner. |
| `vidra_postgres_data` | The database | No — `backup.sh` dumps it, which is portable across majors; a raw volume copy is not. |
| `vidra_transcode_tmp` | ffmpeg scratch (`TMPDIR=/scratch`) | No. Genuinely disposable. |
| `vidra_live_hls` | In-flight live segments | No. Replays land in `media_data`. |
| `vidra_search_models` | Trained ranking models | No — regenerated by training. |
| `vidra_whisper_models`, `vidra_clamav_data` | Downloaded model/signature data | No — re-downloaded on demand. |

Snapshot without stopping anything. `tar` reads a consistent-enough view for
media, which is append-mostly; do it **after** the nightly dump so files are
never older than the rows:

```bash
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
docker run --rm \
  -v vidra_media_data:/src:ro \
  -v "$PWD/backups":/dst \
  alpine tar czf "/dst/media_data-${STAMP}.tar.gz" -C /src .

# Off-site, same bucket as the dumps, different region from the media Space:
rclone copyto "backups/media_data-${STAMP}.tar.gz" \
  "${BACKUP_RCLONE_REMOTE%/}/media_data-${STAMP}.tar.gz"
```

Restore is the mirror image, into a volume the stack is **not** running against:

```bash
docker volume create vidra_media_data
docker run --rm -v vidra_media_data:/dst -v "$PWD/backups":/src:ro \
  alpine sh -c 'tar xzf /src/media_data-<stamp>.tar.gz -C /dst'
```

Two honest caveats. This is **not** wired into `backup.sh` or the timer: a media
volume is orders of magnitude larger than a dump, the right cadence and target
differ per instance, and a nightly job that silently fills the disk it is
protecting is worse than a documented manual step. And `tar` over a live volume
is crash-consistent, not point-in-time — a file being written during the
snapshot may be truncated in it, which for an upload in progress is acceptable
and for anything you care about means using a filesystem or block-storage
snapshot instead. If media matters more than that, the answer is
`STORAGE_BACKEND=s3`.

---

## Health & monitoring

- Probes: `GET /healthz` (liveness), `GET /readyz` (readiness incl.
  postgres/redis). Point an external uptime check at `https://<domain>/healthz`
  **and** at the site root — an internal check cannot tell you the certificate
  expired.
- `GET /schemaz` (core, unauthenticated) reports the running build **and** the
  migration ledger — `{"software":{…},"schema":{"version","dirty","applied"}}` — so
  `vidra status`/`doctor` can ask "what is this instance at" without psql. Always
  200, including when the database is unreachable (the error goes inside the
  document: a 5xx cannot distinguish "no api" from "api up, database gone").
  Deliberately **not** edge-routed — `deploy/Caddyfile` proxies a root-path
  allow-list and this is not on it — so it is host-local only:
  `curl -s http://127.0.0.1:${HTTP_PORT}/schemaz`.
- `GET /version` **is** edge-routed, and from v0.7.50 it
  answers with every field empty when General → Branding → "Hide software name"
  is on (the instance document's `software` block is emptied and NodeInfo reports
  a placeholder for the same reason: the toggle used to hide the name on pages
  while these documents went on publishing name, version and commit to anyone).
  So an external "did the deploy land" probe that reads `/version` through the
  edge tells you nothing on a white-labelled instance — read `/schemaz` on
  loopback, or the admin system page. The release-acceptance and rehearsal
  harnesses (`tests/release_acceptance.py`, `tests/peertube-release-acceptance.mjs`,
  `tests/b2_migration_rehearsal.py`) compare the edge's `/version` to the release
  under test; they run against a fresh host where the toggle is off, and will
  fail with a version mismatch if pointed at one where it is on.
- The **frontend** container has its own `/healthz` (`app/healthz/route.ts`),
  reachable only inside the container — the edge routes `/healthz` to the api. It is
  what `docker-compose.prod.yml`'s healthcheck probes, because a `/` render awaits
  the api and so cannot report on the frontend alone.
- Operator snapshot: `GET /api/v1/admin/system` (admin JWT) — status, versions,
  uptime, dependency health, effective non-secret config. Dependency health now
  covers the object store, the SMTP relay, the search service and the ffmpeg binary
  alongside postgres/redis (probed concurrently, 3s each, only when the page is
  opened); `not_configured` — local storage, mail off, no search service — is a
  supported deployment and never degrades the instance. `/readyz` keeps its cheap
  two-dependency contract, because that one runs on every orchestrator tick.
- `METRICS_ENABLED=true` exposes Prometheus RED metrics at `/metrics`. That route
  is root-mounted with **no auth** (`internal/httpapi/server.go:806`), which is
  why `deploy/Caddyfile` answers 404 for it unconditionally. Scrape it from
  inside the compose network, never through Caddy.
- Optional OTel: set `OTEL_ENABLED=true` plus the `OTEL_*` variables. The api,
  the frontend and the search service all read them; the api and the frontend
  keep distinct service names (`OTEL_SERVICE_NAME` vs
  `FRONTEND_OTEL_SERVICE_NAME`) so their spans stay distinguishable. Enabling
  OTel without `OTEL_EXPORTER_OTLP_ENDPOINT` is a **hard boot failure**.
- **Slow queries:** the production overlay loads `pg_stat_statements`, so
  Postgres keeps per-statement call counts and timings (statement text is
  normalized — constants in queries become `$1`, `$2` …). This applies to the
  bundled Postgres only; an external database needs the module loaded on its
  own server. The module being loaded is not enough to read it; create the
  view once per database, as the database owner:

  ```
  ./deploy/compose.sh exec postgres psql -U vidra -d vidra \
    -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
  ```

  Then, for the statements that cost the most in total:

  ```
  SELECT calls, round(total_exec_time) AS total_ms,
         round(mean_exec_time::numeric, 1) AS mean_ms, left(query, 100) AS query
  FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20;
  ```

  Counters accumulate since the last server start or
  `SELECT pg_stat_statements_reset()`; reset before measuring a change.
- **After a database restart:** the bundled Postgres reloads what it had cached
  (`pg_prewarm`) and logs `autoprewarm successfully prewarmed N of M
  previously-loaded blocks` when done. The first restart that carries the
  setting has no saved list, so it still starts cold. An external database needs
  `pg_prewarm` in its own `shared_preload_libraries`.

---

## Media delivery and CDN policy

The API is the visibility gate for originals, HLS, and thumbnails. Do not apply
a blanket public/immutable rule to `/api/v1/videos/*`: a video can become private
or be deleted, and password playback tokens can appear in the query string.

Vidra emits cache policy by asset shape:

| Asset | API policy | Reason |
|---|---|---|
| Versioned VOD HLS (`?v=<generation>`) | `private, max-age=31536000, immutable` | A completed generation never changes; master/variant rewrites propagate the version to every child request. |
| Unversioned VOD HLS compatibility URL | `private, max-age=0, must-revalidate` | The route can point at a newer transcode generation. |
| Authenticated or `?pt=` media | `private, no-store` | Prevents credentials or protected media from entering a shared/browser cache. |
| Live playlist | `no-cache, no-store` | The manifest changes continuously. |
| Live segment | `private, max-age=12` | Short reuse window; nginx-rtmp can reuse sequence names after a restart. |
| Replaceable thumbnail | `private, max-age=300, must-revalidate` | The stable thumbnail URL can receive new bytes. |

The original-file route already supports `Accept-Ranges: bytes` and `206 Partial
Content` on local and S3 storage, so a CDN or reverse proxy must preserve Range
requests and responses. This is why `deploy/Caddyfile` applies `encode` **only**
to the frontend site block and never to the api routes — edge compression on
already-compressed media buys nothing and is the classic way to break seeking.

For a shared CDN, use an origin shield and bypass caching whenever
`Authorization`, cookies, or `pt` are present. Keep live playlists uncached and
use a short TTL for live segments. Configure vendor-specific shield and purge
hooks outside the application—the reference stack deliberately does not pretend
a particular CDN exists.

**`DELIVERY_CDN_BASE_URL` points at THIS API, not at your bucket** (A33
remediation, 2026-09-08). Vidra builds the edge URL from the api's own media
route path and query, so the edge fetches `/api/v1/videos/<id>/…` from the api
host. Three things the edge has to do: forward `Range`, honour the origin's
`Cache-Control`, and pass the query string through as part of the cache key —
`?v=<tag>` is the transcode generation, and an edge that drops it will serve one
generation's bytes under another's URL. A deployment that configured this key
against a bucket origin must repoint it; `delivery_cdn_enabled` defaults off, so
an upgrade alone changes nothing.

That reversal is also what makes the promotion above safe. The table's `private`
values are what a viewer and any intermediary get; the edge's own origin fetch
of a publicly servable object gets the same window as `public`, because the api
re-runs the route's authorization on every miss and revalidation and Vidra can
purge that particular cache by URL. A bucket origin could do neither: it had to
be world-readable for the edge to read it, and the next request after a purge
simply re-cached the object. Full detail in vidra-core `docs/operations.md`.

The frontend's Next.js `assetPrefix` is a separate static-JS/CSS lever. Set it
only when those assets are actually published at a CDN origin; it does not alter
video-media headers or replace the media delivery policy above.

---

## `vidra-search` is internal

Only `vidra-core` talks to it, over the compose network, HMAC-authenticated. Do
**not** add a Caddyfile site for it or publish its port past the host; the prod
overlay removes the publish entirely. Its host port (`SEARCH_HTTP_PORT`, default
`:8081`) exists for local inspection in development only.

---

## QA environment

QA mirrors `vidra-user/.github/workflows/frontend-e2e-backed.yml` exactly — that
workflow is the QA contract (flags in `env/qa.env.example`). A QA host exists to run
the same backed suite against long-lived data and for manual exploratory testing.
Note that `env/qa.env.example` deliberately sets `DEV_MAIL_CAPTURE_ENABLED=true`
and `HTTP_IMPORT_ALLOW_PRIVATE_URLS=true`; both are account-takeover / SSRF
primitives and must never be copied into a production env file.

## Release-readiness preflight (A01)

Before a fresh-host rehearsal, freeze an **existing** platform release in a
new disposable directory. Requires Python >=3.9, Node >=24 with npm, git,
authenticated `gh`, and Docker buildx registry access. This reads GitHub/GHCR;
it does not publish, run containers, or change the operator's nested checkouts.

```bash
python3 deploy/release-preflight.py --tag v0.6.2 --platform linux/amd64 \
  --out /tmp/vidra-candidate-unique > /tmp/vidra-candidate-unique.log 2>&1
python3 -m unittest discover -s tests -p release_preflight_test.py
```

The output directory must not exist. Retain its `manifest.json`, command log,
and `bundle-provenance.txt` with the acceptance evidence. A nonzero exit or
anything other than `status: PASS` blocks the next acceptance. Failures preserve
partial evidence; retries use a new directory. A PASS covers:

- Four detached source commits, each resolved from **its own** component tag
  (see "Core-only releases" below; for a uniform release that is `--tag`).
- Three immutable registry digest references, selected Linux platform, and OCI
  revision/source labels matching those commits (label correspondence, not
  an independent reproducible-image build).
- Downloaded bundle and selected Linux CLI checked against release SHA256SUMS;
  bundle meta/core provenance must match the source commits. Assets are never
  executed or extracted. Checksums establish release consistency, not signatures.
- The frozen frontend's existing path guard, lockfile-installed code generator,
  byte-identical generated types, and rejection of a resolver call against a
  spec without that endpoint. The guard's coverage is version-dependent: v0.6.2
  checks paths, while newer source also checks methods.

Use the recorded commits and `images.*.reference` digests for subsequent tests;
do not resolve moving `main` or image tags again and call that the same candidate.
`source/` holds disposable checkouts and installed codegen dependencies; the
manifest is the portable identity record. A01 does not certify runtime workflows,
image startup, blank-host installation, search, or browser/media behavior. The
v0.6.2 example is a rehearsal candidate, not a change to production pins.

### Core-only releases: the components are not all at `--tag`

v0.7.4 and v0.7.5 re-released **vidra-core alone**. The platform pairs each of
them with vidra-user and vidra-search at **v0.7.3**, and `releases/<tag>.json`
is where that pairing is written down. vidra-user has no `v0.7.5` tag at all,
so cloning every repository at `--tag` cannot freeze such a release. The
preflight therefore resolves each component's tag, in this order:

1. `--component-tag <repo>=<tag>` (repeatable) — wins over everything.
2. `releases/<tag>.json` on the tree the script runs from, when it exists.
3. `--tag` for every repository otherwise. This is the original behaviour and
   is unchanged for a uniform release.

Every run prints the tag it chose for each repository and where that came from,
and the manifest carries the same string at `repositories.<repo>.tag_source`
beside the `tag` actually used. A flag that contradicts a record is obeyed —
the operator may be correcting a bad record — but never silently: it prints a
WARNING naming both values, and `tag_source` records the value it overrode.

Nonsense is refused with **exit 2 before the first clone**, before any network
call and before the output directory is created:

- an unknown repository name, or one repository named twice with different
  tags (twice with the same tag contradicts nothing and is allowed);
- a tag — `--tag`, a flag, or one read out of a record — that is not `vX.Y.Z`.
  Leading zeros are rejected: `v0.07.3` is not a tag `deploy/release.sh` ever
  cut, but it parses to the same `(0, 7, 3)` as the real one, so it used to
  compare equal, pass the gate below and die at `git clone` with a half-built
  `--out`. There is one pattern, `RELEASE_TAG`, and everything is held to it;
- a component **newer** than the release being frozen, compared numerically so
  `v0.7.10` is newer than `v0.7.9` rather than older;
- a `releases/<tag>.json` that exists but cannot answer the question. An
  unreadable record is never treated as an absent one, and a *partial* answer
  is not accepted either: the record must be an object whose `release` field
  equals the tag being frozen (the filename is not its identity — a record
  copied to a new name and not edited would otherwise freeze the old release's
  components and claim the record authorised it), and it must name all three
  of `core`, `user` and `search` with a release-shaped tag. A role it does not
  name would silently fall back to `--tag`, which is the exact drift the
  record is read to prevent, and the manifest would still credit the record.

Reach for the flag only in the window before the record exists, since the
record and this preflight's evidence land in the same PR:

```bash
python3 deploy/release-preflight.py --tag v0.7.7 --platform linux/amd64 \
  --component-tag vidra-user=v0.7.3 --component-tag vidra-search=v0.7.3 \
  --out /tmp/vidra-candidate-unique > /tmp/vidra-candidate-unique.log 2>&1
```

Once `releases/v0.7.7.json` is on the tree, drop the flags: `--tag v0.7.7`
alone then reproduces the same frozen tree.

**History, stated plainly:** the committed v0.7.4 and v0.7.5 evidence was
produced *before* this existed, by hand-applying the `component-tags.patch`
kept beside each `manifest.json` to a working copy of this script. Those
evidence directories are the historical record and are left exactly as they
are; from this change onwards the run is reproducible from `main` with no
patch, and the patch files should not be applied again.

## Blank-server installer smoke (A02)

Run the released installer on a **new Ubuntu 24.04 Multipass VM**, using an A01
PASS manifest. Requires Multipass with a working daemon, Python >=3.9, curl and
network access to Ubuntu/Docker repositories, GitHub release assets and GHCR.
The launcher allocates 2 CPUs, 4 GiB RAM and a 20 GiB disk, without mounting host
directories or the host Docker socket. It never selects an existing VM.

```bash
python3 -m unittest discover -s tests -p '*_test.py'
bash tests/blank-server-smoke.sh \
  docs/evidence/a01-v0.6.2-linux-amd64.json /tmp/vidra-a02-unique
```

Use a new output directory each time. A missing dependency, failed transfer,
failed assertion or missing result returns nonzero. `status.txt` and `result.json`
must both say PASS. `candidate.json`, `vm.json` (including the base image hash),
`install.sh`, staged guest verifier and sanitized result identify the run.

The real released installer installs Docker/Compose, rejects a corrupted bundle
and CLI download, and then installs the original verified assets. Corruption is
injected only in negative runs by appending a byte after curl's actual transfer;
HTTP status and exit codes are preserved. Positive runs use the ordinary curl.
The released setup CLI generates local test configuration; reinstall must leave
the env file, rendered Caddyfile and CLI byte-identical. The harness validates
production Compose ports with explicit profiles and pulls all three exact A01
image digests, checking their platform and revision labels after the pull.

Multipass uses the workstation's native architecture. The native CLI is verified
against the SHA256SUMS **whose own hash A01 pinned**. An ARM64 VM can pull the
candidate's amd64 images, but this proves availability only: no containers start
in A02. Runtime ports, architecture-compatible image execution, migration,
readiness and frontend checks remain A03. The plain-HTTP `video.test` setup is an
isolated test configuration and requests no public TLS certificate.

The VM is retained **stopped** on success or failure, named in `vm-name.txt`.
Only sanitized evidence leaves it; raw command logs, generated configuration and
test secrets stay under `/root/vidra-a02-private` and `/opt/vidra` in the VM.
For a failed run, start that exact VM and inspect the named private log; rerun the
acceptance on a new VM after a fix. Do not label an existing volume as fresh.
To remove the disposable VM after retaining evidence, use `multipass delete
--purge <name-from-vm-name.txt>`; never use a global purge or an unrelated VM name.
# Released-stack runtime rehearsal (A03)

After A02, run the retained disposable VM through setup, both real migrators,
edge and frontend probes, and injected dirty-ledger failures:

```sh
bash tests/runtime-smoke.sh /tmp/vidra-a02-smoke-r1 \
  docs/evidence/a01-v0.6.2-linux-amd64.json /tmp/vidra-a03-new
```

The VM must still have **no containers or volumes**. The harness refuses a used
runtime; use a new A02 VM for another full rehearsal. It copies the installation
inside that VM, pins the copy's application images/platforms to A01, and uses a
unique Compose project. It runs this checkout's deploy script against that bundle
and records both script hashes, retaining the semver gates,
bundle provenance and independent core ledger assertion. The test independently
checks the search ledger against migration filenames at the frozen source SHA.
No workstation install or production host is accepted.

The candidate architecture must execute on the VM. On an ARM64 Ubuntu VM with
an amd64 candidate, install Ubuntu's `qemu-user-static` package in the disposable
guest first. The harness records binfmt registration and executes every image;
a pull alone cannot pass. Emulation results are functional evidence, not native
performance or capacity evidence. The lab sets API limits to 2 CPUs / 1536 MiB.

The default ACME edge profile is rendered only. Actual runtime checks use plain
HTTP then internal-CA HTTPS, including certificate verification using Caddy's
test root, frontend HTML and runtime API-origin changes. No public certificate
is ordered. Dirty core and search ledger bits are injected separately after a
successful deployment; each must produce a nonzero migration failure without
reaching startup or changing serving container IDs, start times or restart
counts. Only the injected bit is cleared, followed by a normal recovery deploy.

`result.json`, progress and status are exported; raw command logs and generated
test secrets stay in the guest's root-only `private` directory. The VM is stopped
and retained on success or failure. A failure is evidence to investigate, never
a skipped acceptance. These checks do not certify owner claim, browser workflows,
media processing, public ACME, external TLS, lock contention or recovery objectives.
# Owner and session rehearsal (A04)

With Node >=24 and the sibling frontend's installed Playwright/Chromium, run:

```sh
node tests/owner-auth-smoke.mjs /tmp/vidra-a03-r3 /tmp/vidra-a04-new
node --test tests/owner_auth_smoke_test.mjs
```

The target must be the retained A03 disposable VM with **zero users**. The
harness refuses an already-claimed instance; do not point it at an operator
stack or delete accounts to make that guard pass. It opens registration through
the released setup/deploy procedure before claim so signup refusal proves the
owner gate. It verifies boot-token rotation, claims through the actual browser,
checks API/SQL roles, signs up a normal user, reloads twice, signs out/in and
checks rejected authentication and closed registration. Registration ends closed.
The two synthetic users remain available for later acceptance work.

The browser uses an explicit lab-host DNS mapping and ignores the lab certificate
only in its isolated Playwright contexts. A03 separately verifies that certificate
chain with the lab CA. No route interception or mocked backend is used.

The output directory is private: `private-accounts.json`, error diagnostics and
screenshots can contain synthetic credentials or account details and must not be
committed. Only the sanitized `result.json` is suitable for acceptance evidence.
No screenshot/trace of a filled setup-token form is exported.

For the simultaneous-claim case, transfer `tests/owner_claim_race.py` into the
same VM and run it as root with the A03 Compose project and a new root-only output
directory. It creates a new database, runs the pinned core image's real migrations,
starts a separate API with workers disabled, then releases two claim requests at
a barrier. Exactly one must create an admin. The test container is stopped and
its database/logs retained; the primary A04 users are unaffected.


### A04 registration and session policy verification

After the owner harness succeeds, reuse its private actor directory and A03 VM
metadata. Each output directory must be new. Run these sequentially against the
disposable VM only; the expiry helper temporarily changes token lifetimes using
the normal deploy path and restores the original values in `finally`.

```bash
node tests/auth-policies-smoke.mjs /tmp/vidra-a03-r3 /tmp/vidra-a04-r3 /tmp/vidra-a04-policies-new
node tests/auth-expiry-smoke.mjs /tmp/vidra-a03-r3 /tmp/vidra-a04-r3 /tmp/vidra-a04-expiry-new
```

The policy harness uses real browser approval/rejection, concurrent reloads,
shared-cookie logout and independent-session logout-all. It spaces groups by
62 seconds to respect production rate limits. `A04_CASES` accepts a comma-separated
subset of `approval-rejection,concurrent-tabs,logout-all-revocation` for diagnosis;
only a result selecting all three proves the full policy set. Neither harness
uses browser route mocks. Private credentials/logs must remain outside Git.

The frozen release reproduces the multi-tab refresh race. For the passing A04
run, a local image used the frozen frontend source plus the production client
patch from frontend PR #145; see
[fixture provenance](../docs/evidence/a04-frontend-fixture.json). Restore the
original frontend image after this disposable test. Do not infer that an older
published image contains a merged source fix. The current proof uses HTTPS
Chromium with Web Locks; other browser/fallback behavior remains unverified.


### A06 original upload verification

Use the retained disposable A03 VM and A04 private actors. Generate a real audio
and video fixture with ffmpeg (the recorded run used 8.1), then run on Node >=24:

```bash
mkdir -p /tmp/vidra-a06-fixture
ffmpeg -hide_banner -loglevel error \
  -f lavfi -i testsrc2=size=320x240:rate=24 \
  -f lavfi -i sine=frequency=440:sample_rate=48000 \
  -t 5 -c:v libx264 -pix_fmt yuv420p -c:a aac -movflags +faststart \
  /tmp/vidra-a06-fixture/clip.mp4
node tests/upload-smoke.mjs /tmp/vidra-a03-r3 /tmp/vidra-a04-r3 \
  /tmp/vidra-a06-fixture/clip.mp4 /tmp/vidra-a06-new
```

The harness creates and selects a channel through the browser, uploads through
the real resumable protocol, checks persisted ownership/metadata/hash and
refusal paths, briefly sets/restores the synthetic user's quota override, then
recreates only the disposable API container and verifies durability. It also
uploads corrupt media and requires an honest failed outcome. Output must be a
new directory. Credentials, screenshots and raw errors remain private; retain
successful video IDs for A07. Existing fixtures are not reset. Do not run on an
operator or production installation. A06 does not certify playback or thumbnails.

### A07 HLS and progressive playback verification

After A06, retain its exact fixture and disposable VM. The helper validates the
A03/A06 target evidence and uses the A04 ordinary actor:

```bash
node tests/playback-smoke.mjs /tmp/vidra-a03-r3 /tmp/vidra-a04-r3 \
  /tmp/vidra-a06-fixture/clip.mp4 /tmp/vidra-a07-new
```

It makes the synthetic A06 video public, waits up to 40 minutes for its real
transcode job to finish, walks every advertised HLS playlist/init/segment, and
measures unmuted browser frames, decoded audio, time progression and completed
seek through the production player. Playback is started with the media API;
this does not certify Play-button behavior or physical speaker output. The
browser also decodes the original into nonzero PCM, selects the advertised
quality via the actual menu, and repeats playback.

To exercise the same original after HLS is ready, the helper temporarily marks
only this synthetic video's streaming playlist pending. It verifies that the
real API stops advertising HLS and the production player chooses `/original`,
then restores ready in `finally` and verifies HLS is advertised again. This
models pre-transcode availability; it does not inject a fatal HLS network error.
A hard process kill can bypass `finally`; inspect the retained video's
`streaming_playlists.state` before resuming. Never run against production.
The video stays public, and all bytes/job rows remain for dependent A09/A08.
Keep raw errors/screenshots and account credentials private; commit only reviewed,
sanitized evidence. Missing media or unavailable runtime prerequisites fail the
run rather than skip. Use a new output directory for each attempt.

### A09 required search, visibility and recovery verification

Run against the retained A03 stack and A06 audiovisual fixture. Search is
mandatory: omitting the flag fails before starting the VM, and an unhealthy
service fails rather than producing a skipped result.

```bash
E2E_SEARCH_SERVICE=true node tests/search-smoke.mjs \
  /tmp/vidra-a03-r3 /tmp/vidra-a04-r3 \
  /tmp/vidra-a06-fixture/clip.mp4 /tmp/vidra-a09-new
```

The helper retitles the synthetic A06 video with a unique query, verifies the
same event ID in core's delivered outbox and search's inbox, reads the indexed
document, and follows the actual anonymous UI result to that video. It checks
private exclusion with an intentionally stale eligible index document. Real
search is briefly stopped to prove local fallback, then restarted; removing
only the synthetic index document and restarting API proves cold fallback and
the startup begin/page/end reconciliation through both durable ledgers.

Deletion uses a separate API-created copy of the exact media fixture, preserving
the A06 ID for A08 links. After real deletion and suppression delivery, a stale
eligible search candidate must still disappear from the public API and UI.
Only disposable synthetic rows are fault-injected. The helper restores the A06
video to public, starts search if an outage test failed, and clears stale
eligibility for the deleted copy. The unique A09 title remains. Process kills
can bypass cleanup; inspect the recorded phase and synthetic IDs before resuming.

Internal search probes sign requests inside the VM using its existing secret;
the secret is never returned or logged. Keep credentials, errors and screenshots
private. Review result JSON before committing it. The existing frontend
`search-discovery.spec.ts` covers different discovery/history scenarios; green
CI with that spec skipped is not this A09 proof. This helper has no skip path.

A08's remaining copied-media and instance-download boundaries are exercised by
`tests/media-access-smoke.mjs A03_OUTPUT A04_ACTORS MP4 PREPARED_FIXTURE NEW_OUTPUT`
using Node >=24 and the installed `vidra-user` Playwright dependency. This is a
required real Chromium/HTTPS test on the retained disposable A03 VM: missing
prerequisites fail. It verifies exact images, walks the advertised HLS tree,
checks caption/storyboard/original access through privacy/password transitions,
and restores temporary settings/objects. The output contains sanitized results;
keep its `private-error.txt`, credentials, and guest deploy logs out of git.

For a required disposable recovery rehearsal, `tests/backup-capture-smoke.py`
accepts an exact prepared A08 fixture and a new private output directory. It
quiesces the lab writers and captures DB/config/media with one timestamp.
`tests/backup-offsite-smoke.py` takes that directory, a private rclone crypt
config, a private bucket-scoped S3 key JSON, the authorized B2 test bucket, and a
new output directory. It requires actual encrypted upload/download and exact
archive checksums; missing credentials or services fail rather than skip.
Retain the crypt recovery config separately from the encrypted bucket. These
helpers do not configure production durability, replace a restore drill, or
select retention policy for an operator.

# Edge ActivityPub probe

Before enabling federation behind a CDN, WAF or other reverse proxy, run
`tests/edge-ap-probe.sh` against your own instance:

```sh
bash tests/edge-ap-probe.sh --base-url https://example.test \
  --account <local-account> [--video <video-uuid>] [--pre-503]
```

It sends only GETs plus one unsigned `{}` POST to `/inbox`, and prints PASS,
FAIL or WARN per check with the observed status and headers. It FAILs when the
edge answers a federation client with an HTML page (a challenge or the frontend
fallback) on webfinger, nodeinfo, an actor, a video (`/videos/<uuid>`, and the
legacy `/videos/watch/<uuid>`) or the inbox; when an actor or video answers
without `Vary: Accept` (a `Vary: Accept-Encoding` alone does not count); when
an `Accept: text/html` request is served the cached ActivityPub JSON; or when
the inbox answers with a redirect. A 404 on an actor, video or inbox that does
not carry the `federation_disabled` body is also a FAIL, because it may be an
unknown account or an edge rule. On vidra-core up to v0.7.25 a 404 is also what
federation-off looks like, so pass `--pre-503` there to make that 404 a WARN.
On v0.7.25 or older, `--video` reports "Vary missing" on `/videos/<uuid>`:
that header arrived after v0.7.25, so it is an app-version cause, not an edge
fault. The `federation_disabled` 503 is a WARN ("federation off"): the probe tells the
edge's answers apart from the app's, so re-run it after federation is on. Exit 1
on any FAIL. Its unit test (`tests/edge_ap_probe_test.py`) stubs curl and needs
no network.

## Optional managed IPFS node

See [IPFS-MANAGER.md](IPFS-MANAGER.md) for the host manager, admin control boundary,
capacity policy, gateway authorization, and recovery. It is opt-in and leaves
B2 authoritative; it does not bulk-publish an existing catalogue.

## Optional reference IPFS node (verified playback)

Off by default (`IPFS_REFERENCE_ENABLED=false`); with it off the stack is
unchanged. With it on, three more containers run on internal networks:

| Container | What it does | Reaches |
|---|---|---|
| `ipfs-reference-kubo` | This instance's own Kubo node. It stores references, not copies: every media byte is read back from your storage. No swarm, no peers. | the origin; Caddy reaches it |
| `ipfs-reference-origin` | The only thing the node reads media through. It serves an object only while its video is still public and enrolled. | Postgres (its own login), your storage |
| `ipfs-reference-enroll` | Adds each eligible public video to the node, and removes it again when it stops being public. | Postgres, your storage, the node's RPC |

Caddy then serves `/ipfs/*` on your site from the node: raw blocks and CAR
files only, which the viewer's browser checks against the hash in the address.
It is a way to check what is served. It adds no capacity and no peers.

**Needs vidra-core v0.7.60 or newer.** `deploy.sh` refuses
`IPFS_REFERENCE_ENABLED=true` on an older core
(`MIN_IPFS_REFERENCE_CORE_TAG` in `deploy/lib.sh`): v0.7.45 to v0.7.59 enrol a
video on the node and cannot remove it again.

### Turning it on

1. **Token file** for the node's RPC, readable by uid 1000:

   ```bash
   umask 077; openssl rand -hex 32 > /etc/vidra/ipfs-reference-rpc.token
   chown 1000 /etc/vidra/ipfs-reference-rpc.token
   ```

2. **A Postgres login for the origin.** The group role
   `vidra_ipfs_reference_origin` comes from a vidra-core migration; the login
   is yours to create, and the origin refuses to start on any login that can
   do more. Use a URL-safe password (`[A-Za-z0-9_-]`):

   ```bash
   ./deploy/compose.sh exec -T postgres psql -U vidra -d vidra -v ON_ERROR_STOP=1 <<'SQL'
   CREATE ROLE vidra_origin LOGIN PASSWORD 'CHANGE_ME';
   GRANT vidra_ipfs_reference_origin TO vidra_origin;
   SQL
   ```

   Roles belong to the Postgres cluster, not the database: after a restore
   onto a new cluster, run these two statements again.

3. **In `env/production.env`:**

   ```bash
   IPFS_REFERENCE_ENABLED=true
   IPFS_REFERENCE_RPC_TOKEN_FILE=/etc/vidra/ipfs-reference-rpc.token
   IPFS_REFERENCE_ORIGIN_DATABASE_URL=postgres://vidra_origin:CHANGE_ME@postgres:5432/vidra?sslmode=disable
   IPFS_VERIFIED_PLAYBACK=false
   ```

4. `./deploy/deploy.sh`, then check before any viewer is sent there:

   ```bash
   ./deploy/compose.sh ps ipfs-reference-kubo ipfs-reference-origin ipfs-reference-enroll
   ./deploy/compose.sh logs --tail=20 ipfs-reference-enroll     # "pass done" every interval
   ./deploy/compose.sh exec -T postgres psql -U vidra -d vidra -Atc \
     "select state, last_error_code, count(*) from ipfs_reference_pins group by 1, 2"
   ```

   A video is enrolled only once it has been public for the hold-back period
   (7 days by default), so on a new instance `pinned` can stay at zero for a
   week. An existing public catalogue older than that starts enrolling at
   once, up to the daily budget.

5. Set `IPFS_VERIFIED_PLAYBACK=true` and deploy again. `GET /api/v1/instance`
   then reports `ipfs_playback.reference_enrolment: true`, and a playback
   session for an enrolled video carries `ipfs_verified`.

The owner's settings for it are instance settings (Admin, or
`PATCH /api/v1/admin/instance-settings`): `ipfs_reference_holdback_days`
(default 7), `ipfs_reference_daily_budget_bytes` (default 25 GiB of reads from
your storage per day) and `ipfs_reference_gateway_bytes_per_second`.

### What to know before relying on it

- **Upgrading an instance that already ran the node alone.** The origin
  network gains an address range, so Compose recreates it and restarts the
  node once (seen with Compose 5.8.1). If an older Compose instead reports the
  origin's address as already in use, stop the node, remove the network
  (`docker network rm <project>_ipfs-ref-origin`) and deploy again.
- **Local storage, first boot.** The origin mounts the media volume read-only
  and exits once if the media root does not exist yet (a brand-new install);
  it restarts by itself after the api has created it.
- **Turning it off** closes `/ipfs/*` at the next deploy but does not stop the
  containers; `env/production.env.example` has the two commands. The node's
  volume and the ledger stay.
- **Rolling back** to a core older than the floor is refused while the profile
  is on (`rollback.sh --allow-ipfs-reference-below-floor` overrides): an older
  core does not maintain the node.
- **Acceptance.** `tests/ipfs-reference-smoke.mjs` drives a live stack: upload,
  enrolment, every block read through `/ipfs/*` and hash-checked, bytes
  compared with the normal HLS route, the gateway's rules, then the video made
  private and every block gone. Its header lists what it does not prove (no
  browser, one small video, hold-back set to 0).
