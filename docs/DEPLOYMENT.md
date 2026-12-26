# Deployment

The Render blueprint runs the API and dashboard as separate services with a managed
PostgreSQL database. Both services use the same generated `EVALFORGE_ACCESS_KEY` and
`EVALFORGE_ENVIRONMENT=production`. The API requires a bearer key for application
routes, and the dashboard requires visitors to sign in with that key before it
requests data. Health checks remain public and do not return dataset contents.

The shared key is intended for a small, trusted team. Everyone with the key has
full access to documents, configuration, and model execution. Use an identity-aware
proxy and a suitable authorization layer when individual accounts or tenant
isolation are required. Send browser and external API traffic over HTTPS.

## Render

1. Push the reviewed code to your repository and create a Render Blueprint from
   `render.yaml`. Review the paid database and web-service plans before creating
   resources; deployment incurs the provider's current charges.
2. Wait for both web services to become healthy. The API initializes tables and the
   PostgreSQL `vector` extension on startup. If extension creation fails, check that
   the chosen PostgreSQL plan supports pgvector and that the database user may
   create the extension. The blueprint uses PostgreSQL 16 and restricts database
   access to Render's private network.
3. Check **Environment** on both services. If they define `EVALFORGE_ACCESS_KEY`
   directly, those values take precedence over the `evalforge-shared` group.
   Otherwise use the group's generated key. Enter the effective key in the
   dashboard sign-in form. Keep it out of URLs, source control and screenshots.
   Rotate the effective value on both services together and redeploy them.
   Rotate any outdated group value before removing overrides.
4. The production database starts empty. Import your own JSON dataset in the
   dashboard and create a local model configuration to run without model secrets.
   For an optional demonstration, run `evalforge seed` once in the API service's
   Render shell. Restarts do not automatically add demonstration data.
5. Configure external model credentials in the API service's secret environment
   settings only. Configuration authors are trusted maintainers: they can choose
   provider URLs and environment-variable names, and the server sends the selected
   credential to that provider. Only grant the shared key to people trusted with
   server credentials. The dashboard does not need model credentials or direct
   database access.

For a public Git URL without a connected Git provider, check each service's
Deploys page after merging. If the new commit hasn't deployed, use **Manual
Deploy → Deploy latest commit** on the API, verify it, then do the same for
the dashboard. Confirm both live commit IDs match the reviewed revision.
For this upgrade, deploy the API first. The dashboard requires the new
`/api/v1/workspace` routes. The previous dashboard still works with the updated API.

## Verify a deployment

The API's `/health` checks its database connection. The dashboard's
`/_stcore/health` checks its process. After deployment, verify the following.

- Both health endpoints respond successfully over the provider's HTTPS URLs.
- Unauthenticated requests to `/api/v1/documents` and `/api/v1/workspace` return HTTP 401.
- Dashboard visitors see a sign-in form before any dataset or experiments.
- After signing in, choose **Run workflow check** in the sidebar. This calls
  `POST /api/v1/workspace/self-check` with no input. It imports synthetic
  data into a fresh in-memory SQLite database, creates two local configurations,
  runs both, reads results back, compares them, and tests both gate outcomes.
  Check all seven boolean fields when using the API directly. The temporary
  database is disposed even on failure.
- On a populated database, inspect an existing report and evaluate its release
  gate. Restart the API service and verify the same data is still available.
  Test real dataset uploads and new persistent runs only in a fresh test database.

For an automated sign-in check, set `EVALFORGE_VERIFY_DASHBOARD=1` on the
dashboard service for the verification deployment. It needs a configured
access key and a reachable API. The launcher starts a session on the loopback
interface, checks rejection of an invalid key, signs in with the configured
key, checks the workspace, runs the isolated workflow, evaluates an existing
completed run if available, and signs out. It compares displayed tables in
memory and logs only stage names and outcomes. Check the dashboard log for
`EvalForge dashboard verification PASSED` or `FAILED`. A successful session can
report a failing release gate if the selected experiment missed a threshold.
An empty history yields `release-gate=unavailable`. Reset the flag to `0`
afterward to skip the check on future starts. Normal startup skips it by default.

Use **Retry loading results** if only the answer table fails. Changing the
selected run reloads its details without resubmitting an evaluation.

If the workspace cannot load, use **Retry loading workspace** after the API
recovers. This reloads data and clears old gate decisions. If a submission
times out, inspect the history before resubmitting. The server may already
have saved it. The overview compares the latest completed run for each
configuration and lists all attempts in the history.

The Blueprint starts each container with `python -m evalforge.server api` or
`python -m evalforge.server dashboard`. This launcher reads Render's `PORT`
directly and replaces itself with the server process, without shell quoting.
When `PORT` is unset or empty, the API uses 8000 and the dashboard uses 8501.
Other values must be integer ports from 1 through 65535.

Database data is stored in managed PostgreSQL, not in service containers. Before
upgrades, arrange backups and verify restoration using the provider's supported
tools. Application rollback uses the previous service deployment; table creation
is automatic, but schema migrations and downgrade handling are not implemented.

## Local Docker Compose

```bash
docker compose up --build --wait
```

Visit <http://localhost:8501>; the API is at <http://localhost:8000>. This local
workflow uses development mode, seeded demonstration data, and the bundled
development database password. Published ports bind to loopback only. Keep this
configuration local; use the authenticated production blueprint for hosting.

Compose waits for PostgreSQL and API health before starting dependent services.
The PostgreSQL named volume preserves data across restarts and `docker compose
down`. Running `docker compose down --volumes` deletes that local data.

## Standalone image

```bash
docker build -t evalforge:local .
docker run --rm -p 127.0.0.1:8000:8000 \
  --mount type=volume,source=evalforge-data,target=/data \
  evalforge:local
```

The image runs as an unprivileged user and defaults to SQLite at
`/data/evalforge.db`. Mount `/data` to retain standalone data. PostgreSQL deployments
override `EVALFORGE_DATABASE_URL`, as the Render and Compose definitions do. The
standalone example is a local development API; production mode also requires an
access key. Streamlit usage telemetry is disabled in the image.
