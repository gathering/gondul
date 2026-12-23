# Installing Gondul with Docker

Gondul ships as three images plus a few off-the-shelf services, wired together with
Docker Compose:

| Service             | Image                       | What it does                                                       |
|---------------------|-----------------------------|--------------------------------------------------------------------|
| `web`               | `gondul-web` (`web/`)       | nginx serving the frontend; proxies `/api/` to `api`               |
| `api`               | `gondul-api` (`api/`)       | FastAPI app the frontend talks to; reads Redis and Postgres        |
| `migrate`           | `gondul-api`                | One-shot `alembic upgrade head`; `api` waits for it to finish      |
| `api-worker`        | `gondul-api-worker` (`api-worker/`) | Polls NetBox and Prometheus, fills the Redis cache          |
| `postgres`          | `postgres:18-alpine`        | Oplog and other persistent data                                    |
| `redis`             | `redis:8-alpine`            | Cache shared by `api` and `api-worker`                             |
| `prometheus`        | `prom/prometheus`           | Scrapes ping and SNMP; discovers targets from the Gondul API       |
| `blackbox-exporter` | `prometheus/blackbox-exporter` | ICMP ping probes                                                |
| `snmp-exporter`     | `prometheus/snmp-exporter`  | SNMP polling                                                       |

Devices and networks come from **NetBox**, which is not part of the stack. See
[NetBox](#netbox) for what Gondul expects to find there.

There are two compose files:

- `compose.yaml`: production
- `compose.dev.yaml`: local development, with source mounted and auto-reload

## Requirements

- Docker Engine with the Compose plugin (`docker compose version`) or whatever else you prefer
- Docker Engine 27 or newer. Both compose files set `enable_ipv6: true` without a subnet,
  and older versions can't pick one themselves
- A NetBox instance and API token
- Network reachability from the Docker host to your devices, for ping and SNMP

### NetBox

The API token needs read access to devices, interfaces, VLANs, prefixes and IP addresses,
and write access to devices (moving a switch on the map saves its position to NetBox).

- **All eight of these device roles must exist**, even the ones you don't use. If one is
  missing, NetBox rejects the query and no devices are synced: `access-switch`, `distro`,
  `firewall`, `internett-ruter`, `leaf`, `oob-switch`, `spine`, `l2-leaf`.
- Only devices with one of those roles and status **active** are shown, pinged and polled.
- To save positions on the map, add a custom field `gondul_placement` of type JSON on
  devices. Devices without a saved position get a fixed, made-up one.
- Management and client VLANs are read from the tagged VLANs on the first LAG interface.
  The management VLAN needs `mgmt` in its name.

## Production

### 1. Configure

```sh
cp .env.example .env
```

Edit `.env`. At minimum, set these:

```sh
NETBOX_URL=https://netbox.example.com
NETBOX_TOKEN=...
POSTGRES_PASSWORD=...
```

`docker compose` refuses to start if any of the three is empty.

### 2. SNMP

By default the worker reads SNMP from Prometheus, which polls through `snmp-exporter`.

`snmp-exporter` uses `api/hacking/snmp.yml`, whose `public_v2` auth has the
community `public_v2`. Copy it, put your real communities in the `auths:` section, and
point the stack at your copy:

```sh
cp api/hacking/snmp.yml docker/snmp.yml   # edit auths: in docker/snmp.yml
echo 'SNMP_EXPORTER_CONFIG=./docker/snmp.yml' >> .env
```

`docker/snmp.yml` is gitignored.

If you collect SNMP with svipul/skogul instead, set `PSQL_CONNECTION_STRING` to the database
they write to. The worker then reads the `snmp` table there (`time timestamp`,
`metadata jsonb`, `data jsonb`) and ignores Prometheus for SNMP. Those collectors are not part
of this stack. Traffic counters per port are only available this way.

### 3. Start

```sh
docker compose up -d --build
docker compose ps
```

Startup order is `postgres` → `migrate` (exits 0) → `api` → `web`. When `web` shows
`healthy`, Gondul is at `http://localhost/` on the Docker host. See
[TLS and access control](#tls-and-access-control) to open it to others.

The first device sync from NetBox can take a minute or two. The worker fetches
interfaces one device at a time.

### Exposed ports

| Port                     | Service      | Variable                              |
|--------------------------|--------------|---------------------------------------|
| `127.0.0.1:80` (local)   | `web`        | `GONDUL_HTTP_BIND`, `GONDUL_HTTP_PORT` |
| `127.0.0.1:8080` (local) | `api`        | `GONDUL_API_BIND`, `GONDUL_API_PORT`  |
| `127.0.0.1:9090` (local) | `prometheus` | `PROMETHEUS_PORT`                     |

Postgres, Redis and the exporters are only reachable on the compose network.

### Exposing the API to other services

The frontend reaches the API through `web` at `/api/`. Other services (scripts,
dashboards, provisioning tools) can call the API directly on its own port. By default
the API listens on `127.0.0.1:8080` on the Docker host. To reach it from other machines,
bind it to an interface:

```sh
cat >> .env <<'EOF'
GONDUL_API_BIND=0.0.0.0     # or a specific address, e.g. the management interface IP
GONDUL_API_PORT=8080
EOF
docker compose up -d api
```

The API is then at `http://<host>:8080/api/...`, with OpenAPI docs at
`http://<host>:8080/docs`.

> **Advarsel:** the API has no authentication of its own. `GONDUL_AUTH_BASIC` only
> protects traffic through `web`. Calls made directly to the API port can read data,
> write to the oplog **and change device positions in NetBox** with your token. Should
> probably add auth :P

### TLS and access control

`web` has no login by default and passes everything under `/api/` on, including writes to the
oplog and NetBox. It therefore only listens on `127.0.0.1`. Before you open it up:

1. Put a TLS-terminating reverse proxy (Caddy, Traefik, nginx, ...) in front of `web`. The
   stack itself serves plain HTTP. A proxy on the same host needs no further changes.
2. Require a login, in the proxy or with HTTP basic auth in the `web` container:

```sh
htpasswd -c docker/htpasswd tech        # from apache2-utils
cat >> .env <<'EOF'
GONDUL_AUTH_BASIC=Gondul
GONDUL_HTPASSWD=./docker/htpasswd
EOF
docker compose up -d web
```

`docker/htpasswd` is gitignored.

If the proxy runs on another host, set `GONDUL_HTTP_BIND=0.0.0.0` (or an interface address).

The `/healthz` stays unauthenticated cause why would you put a healthcheck behind authentication

### Configuration reference

All variables go in `.env` next to `compose.yaml`.

| Variable                  | Default                       | Used by           | Notes |
|---------------------------|-------------------------------|-------------------|-------|
| `NETBOX_URL`              | **required**                  | api, api-worker   | |
| `NETBOX_TOKEN`            | **required**                  | api, api-worker   | |
| `POSTGRES_PASSWORD`       | **required**                  | postgres, api     | |
| `POSTGRES_USERNAME`       | `gondul`                      | postgres, api     | |
| `POSTGRES_DATABASE`       | `gondul`                      | postgres, api     | |
| `PROM_URL`                | `http://prometheus:9090`      | api-worker        | Set to use an external Prometheus |
| `PROM_USER`, `PROM_PASSWORD` | unset                      | api-worker        | Basic auth for an external Prometheus |
| `PSQL_CONNECTION_STRING`  | unset                         | api-worker        | Read SNMP from this database, see [SNMP](#2-snmp). URL-encode the password |
| `BACKEND_CORS_ORIGINS`    | unset                         | api               | Comma-separated |
| `SLACK_WEBHOOK_URI`       | unset                         | api               | Oplog notifications |
| `KEA_DHCP4_API_URI`, `KEA_DHCP6_API_URI` | unset          | api               | DHCP data from Kea |
| `GONDUL_HTTP_BIND`        | `127.0.0.1`                   | web               | Host address the UI is published on; `0.0.0.0` for all |
| `GONDUL_HTTP_PORT`        | `80`                          | web               | |
| `GONDUL_API_BIND`         | `127.0.0.1`                   | api               | Host address the API port is published on; `0.0.0.0` for all |
| `GONDUL_API_PORT`         | `8080`                        | api               | Host port for direct API access |
| `GONDUL_AUTH_BASIC`       | `off`                         | web               | Any other value enables basic auth and is used as the realm |
| `GONDUL_HTPASSWD`         | `./docker/htpasswd.example`   | web               | |
| `GONDUL_TAG`              | `latest`                      | image tags        | |
| `SNMP_EXPORTER_CONFIG`    | `./api/hacking/snmp.yml`      | snmp-exporter     | |
| `PROMETHEUS_PORT`         | `9090`                        | prometheus        | Bound to 127.0.0.1 |
| `PROMETHEUS_RETENTION`    | `30d`                         | prometheus        | |

Prometheus scrape jobs are in `docker/prometheus.yml`. Targets are discovered from
`http://api:8080/api/v2/prometheus/{ping,snmp}`, so every device Gondul
syncs from [NetBox](#netbox) is pinged and polled automatically.

### Day to day

```sh
docker compose ps                     # status; `migrate` should be "Exited (0)"
docker compose logs -f api-worker     # what the polling jobs are doing
git pull && docker compose up -d --build   # upgrade, runs new migrations first
docker compose down                   # stop, keeps the data. -v deletes it
docker compose exec postgres sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > gondul.sql
```

### Troubleshooting

- **`api-worker` is unhealthy:** a job hasn't succeeded for 5 minutes. The health check says
  which one, and the log says why:
  `docker inspect --format '{{json .State.Health.Log}}' gondul-api-worker-1`
- **No switches on the map:** check the log for `devices job failed`. `Select a valid choice`
  means a device role is missing in [NetBox](#netbox).
- **Switches, but no ping:** wait two minutes after the first sync, then look at the targets on
  <http://localhost:9090/targets>.
- **"No SNMP data":** check the `snmp` targets on the same page, and the community in
  `docker/snmp.yml`. Slow switches may need a higher `scrape_timeout` than the `1s` in
  `docker/prometheus.yml`.

## Local development

```sh
cp .env.example .env    # set NETBOX_URL and NETBOX_TOKEN
docker compose -f compose.dev.yaml up --build
```

| URL                       | Service                |
|---------------------------|------------------------|
| http://localhost:8081     | Frontend (nginx → api) |
| http://localhost:8080/docs| API docs               |
| http://localhost:8001/docs| api-worker             |
| http://localhost:9090     | Prometheus             |
| `localhost:5432`          | Postgres (`postgres` / `postgres`) |
| `localhost:6379`          | Redis                  |

- Everything is published on localhost only. If port 8081 or 8080 is taken, set
  `GONDUL_HTTP_PORT` or `GONDUL_API_PORT` in `.env`.
- A NetBox on your own machine is `NETBOX_URL=http://host.docker.internal:<port>`. Inside the
  containers, `localhost` is the container itself.
- `api/app` and `api-worker/app` are bind-mounted, and both run `fastapi dev`, so saving
  a file reloads the service.
- `web/` is bind-mounted into nginx. Refresh the browser to see frontend changes.
- If dependencies change (`pyproject.toml` / `uv.lock`), rebuild with
  `docker compose -f compose.dev.yaml up --build`.
- Without a reachable NetBox, the stack still starts, but the device list is empty.

Stop it with `docker compose -f compose.dev.yaml --profile fake-snmp down`. Add `-v` to wipe
the dev database.


## I want SNMP data for testing but i don't personally own a datacenter

I have made a cool tool you can run here: `extras/tools/fake-snmp.py`

The dev stack can run it for you, with every switch healthy:

```sh
docker compose -f compose.dev.yaml --profile fake-snmp up
```

Or break something, and clean up afterwards:

```sh
docker compose -f compose.dev.yaml run --rm fake-snmp run --switch e1-1 --state reboot
docker compose -f compose.dev.yaml run --rm fake-snmp clear
docker compose -f compose.dev.yaml run --rm fake-snmp --help
```

With [uv](https://docs.astral.sh/uv/) installed you can also run the script directly.

This tool writes directly to the snmp table, therefore it doesnt test more than gonduls capabillity to read a table. But it's pretty neat if you need it for anything beyond that.

The dev stack reads SNMP from that table. To see live SNMP from Prometheus instead, remove
`PSQL_CONNECTION_STRING` from `compose.dev.yaml`.
