# Reckond recommendation benchmarks

This CLI lives in `app/scripts/benchmark.py`. It runs in its own process and
never registers a startup hook, starts ingestion, constructs FastAPI or calls a
media provider. The default run measures the configured catalog with
PostgreSQL read-only transactions. No migrations, seeding or cache writes are
required. Run against development data only. The suite does not start a server.

## Collect a baseline

From the project root, with the existing backend environment configured:

```bash
cd backend
source .venv/bin/activate
python -m app.scripts.benchmark run --help
python -m app.scripts.benchmark run --iterations 30 --warmups 5 --builds 3 --limit 10 \
  --output benchmark-results/baseline.benchmark.json
```

The command prints a summary and writes JSON. With no --output it creates a
timestamped file under benchmark-results/. That directory and files ending in
.benchmark.json are ignored by Git. An explicit output path is overwritten.
Reports include numeric user IDs and machine details. Keep them local.

The default user is the user with the most ratings, breaking ties by lowest
ID. Save the resolved user ID for subsequent runs. To run a different cohort,
pass --user-id explicitly. A user with no ratings exercises popularity fallback.
Use a different output path for each run. For more reliable tail estimates,
use at least 100 service samples and repeat runs in fresh processes.

```bash
USER_ID=$(python -c 'import json; print(json.load(open("benchmark-results/baseline.benchmark.json"))["user_id"])')
python -m app.scripts.benchmark run --user-id "$USER_ID" --iterations 100 --warmups 5 --builds 3 --limit 10 \
  --output benchmark-results/baseline-repeat.benchmark.json
```

If user_id is null, no eligible user was found. Catalog and model information
can still be available. Do not use a null ID for a later invocation.

| Option | Default | Range and interpretation |
| --- | ---: | --- |
| --iterations | 10 | 1–1000 measured calls per warm pass |
| --warmups | 2 | 0–100 discarded calls per warm pass |
| --builds | 1 | 1–20 measured builds per available model |
| --limit | 10 | 1–100 service results and standalone collaborative results |
| --user-id | automatic | One positive existing database ID |
| --concurrency | 4 | 1–8 HTTP workers, only in concurrent HTTP mode |

Keep the application revision, environment, user, limit, thread settings and
hardware stable. Avoid overlapping ingestion, migrations and other heavy
workloads. The CLI uses fresh sessions and does not pin a single database
snapshot for the whole benchmark. Record whether other processes are busy.
OS caches, the DB buffer cache and library initialization affect results.

## Compare catalog sizes

After the catalog has independently reached the next size, rerun the same
configuration, pinning the original user. The commands themselves never grow
the catalog. The JSON catalog count is authoritative regardless of filename.

```bash
python -m app.scripts.benchmark run --user-id "$USER_ID" --iterations 30 --warmups 5 --builds 3 --limit 10 \
  --output benchmark-results/5000.benchmark.json
python -m app.scripts.benchmark compare benchmark-results/baseline.benchmark.json \
  benchmark-results/5000.benchmark.json --output benchmark-results/baseline-vs-5000.benchmark.json
```

Repeat with 10000 and 50000 in filenames when those catalogs exist. Compare
reports of the same schema. Positive latency changes mean slower execution.
Change is (after / before − 1) × 100. Missing or zero baselines have no
percentage. Inspect warnings about configuration, resolved user, code,
dependencies, CPU or service path. Pinning the previously automatic user
changes the requested configuration even when the resolved ID is the same.

## Optional Redis / Valkey and HTTP

```bash
python -m app.scripts.benchmark run --cache --user-id "$USER_ID" --iterations 20 --warmups 3 \
  --output benchmark-results/cache.benchmark.json
```

Cache probes use a dedicated client for the configured Redis/Valkey server.
A miss reads a unique absent key. A hit reads the existing
recommendations:v1:user key for the selected user and decodes JSON using
the same convention as JsonCache. This measures GET and decode only. An
absent key, expiry or connection failure cannot be counted as a measured hit.
No SET, DELETE, FLUSH or TTL changes are made by the probes. If needed, visit
the development recommendation page normally before measuring cache hits.

HTTP is disabled by default. Use only a dedicated nonproduction FastAPI
instance already listening on IPv4 loopback. Never point the port at a
production service or a forwarding tunnel. Use an existing development access
token belonging to the same user as the service run. The benchmark neither
generates tokens nor verifies that the token and selected ID match.

```bash
(
  read -rsp "Development bearer token: " RECKOND_BENCHMARK_TOKEN
  echo
  export RECKOND_BENCHMARK_TOKEN
  python -m app.scripts.benchmark run --http-local-dev 8000 --user-id "$USER_ID" \
    --iterations 20 --warmups 3 --concurrency 4 --output benchmark-results/http.benchmark.json
)
```

Only GET http://127.0.0.1:PORT/recommendations/for-you is supported.
Redirects and environment proxies are disabled. The port must be 1024–65535.
The bearer token is read from the environment and excluded from output.
The endpoint authenticates the user and has a fixed service default of 10.
The CLI's --limit does not change this route. HTTP uses a shared HTTPX
client, first sequentially and then through a bounded thread pool. Each
mode sends warmups + iterations requests, at most 50 per mode and 100
overall. The example sends at most 46 requests. The timer covers one
request through receipt of its body, excluding client-side executor queuing.
Only HTTP 200 responses contribute latency. Status codes and transport
failures are counted separately. A failed warmup or batch stops further modes.
The CLI returns a nonzero status for HTTP failure and writes the report.

The actual endpoint can populate its normal TTL cache on a miss. HTTP
latencies reflect whatever cache state the server encounters. They cannot
be classified as hits or misses from the response alone. The CLI does not
flush caches or restart the server. FastAPI lifespan checks Redis at startup,
then closes it at shutdown. Neither action is part of a service measurement.

## Measurement design

* `app/benchmarks/database.py` opens scoped sessions on the existing engine,
  sets PostgreSQL transactions read-only and closes connections without
  committing. Catalog counts include entertainment by provider and media
  type, users, ratings and entertainment logs. PostgreSQL database size,
  per-table heap/TOAST size and combined index bytes use PostgreSQL size
  functions for mapped tables in the current schema. Missing privileges
  produce unavailable sizes. SQLite size probes report unsupported.
* `service.py` temporarily isolates the two process-wide model references and
  restores them in a finally block. Only use the standalone process. The
  benchmark suppresses existing model debug prints. Each cold iteration
  clears model references and runs the real constructors once. The first
  empty-model-cache times appear separately in first_build_ms. Builds are
  never warmups. Later rebuilds may use warm database or OS caches.
* Content construction streams scalar projections with a 2,048-row fetch
  buffer. content.metadata_load includes fetching and grouping names by
  detail ID into title rows. content.features includes weighted repetition,
  joining and lowercasing. content.tfidf still measures fit_transform. The
  inclusive content.build also covers row indexing and temporary object
  cleanup. No work moved outside that timer. Earlier reports used ORM
  select-in loading and accessed nested attributes during text assembly.
  PostgreSQL server-side fetches can shift work out of cursor execution
  time. Compare metadata and total wall time alongside SQL counts.
  matrix.storage_bytes is
  data.nbytes + indices.nbytes + indptr.nbytes of the actual CSR matrix.
  Sparsity is 1 − nnz / (rows × columns). No benchmark converts the matrix
  to dense form. Preference and similarity timings call the existing scorer,
  including its normal one-user score output. Content selection is the
  production hybrid comprehension over unseen items.
* Collaborative build includes the ORM ratings query and centered item
  vectors. User/item counts describe actual participants. Standalone scoring
  uses the requested limit. Candidate retrieval and similarity are summed
  within each call. The existing algorithm starts from ratings of at least
  7, requires three common raters and keeps positive similarities. Empty
  results are marked insufficient for generation. An executed stage can
  still have timing samples even when a later stage cannot produce results.
* The first warm pass measures recommend_for_user without active stage hooks
  or SQL listeners. service.warm excludes opening the session, authentication,
  Redis and HTTP. It includes database reads, ranking, media dictionary
  construction and lazy relationship loads. service.response_json separately
  validates the returned data against RecommendationResponse and encodes
  JSON using Pydantic. This approximates response encoding outside FastAPI.
* A second warm pass calls standalone scorers and the instrumented service.
  Hybrid candidate stages use the production scoring calls and the existing
  collaborative limit of 50. seen_filter sums building seen IDs and filtering
  collaborative scores. Content-side exclusion occurs in content_selection.
  normalize_combine includes min-max normalization, union and the existing
  70/30 weighting. Ranking includes result ID selection. Database retrieval
  includes mapping the final rows. media_serialization includes lazy loads
  while building media dictionaries. Popularity fallback is labeled in
  service.path. Unexecuted hybrid stages stay unavailable.
* `metrics.py` uses perf_counter_ns and reports milliseconds. Statistics use
  population standard deviation and linear interpolation at (n−1) × p.
  A star and small_sample flag identify fewer than 100 observations. A
  single observation has identical quantiles and zero population deviation.
  No observations have a status and no fabricated latency.
* SQL listeners attach only to the measured connection for builds and the
  instrumented service pass. They are removed even on exceptions. Execution
  time covers cursor execution, excluding later fetch and ORM processing.
  Query shape fingerprints repeated at least three times in one invocation
  flag possible N+1 behavior. Batched eager loading may also repeat. Neither
  SQL text nor parameters appear in the report. Profiling overhead affects
  instrumented stages. Do not sum these overlapping metrics.
* `system.py` records UTC time, Git revision and dirty flag, Python and
  dependency versions, host CPU, OS, logical CPUs and available RAM. Linux
  /proc RSS is sampled before, after and roughly every 10 ms during each
  build. The sampled peak is a lower bound. RSS includes native libraries,
  the Python allocator and other process memory. Delta can be negative.
  Recursive sys.getsizeof estimates retained Python index and dictionary
  objects once per reference identity. These are not allocation traces or
  total model memory. CSR buffers and IDF bytes are reported separately.
  Native allocations are not attributed individually. Unsupported readings
  are null or explicitly labeled.
* `network.py` contains optional probes. `report.py` handles JSON, summaries
  and comparisons. Unexpected failures return a nonzero exit status and
  expose only the exception class. Timing samples never include failed HTTP
  calls or discarded warmups.

## Test without a development benchmark

```bash
python -m pytest -q tests/test_benchmark.py
python -m pytest -q tests
```

Benchmark tests use in-memory SQLite fixtures and mock network transports.
The complete backend suite additionally requires local PostgreSQL server
tools and permission to create a temporary private Unix socket.
