# Reckond recommendation benchmarks

This CLI lives in `app/scripts/benchmark.py`. It runs in its own process and
never registers a startup hook, starts ingestion, constructs FastAPI or calls a
media provider. The default run measures the configured catalog with
PostgreSQL read-only transactions. No migrations, seeding or cache writes are
required. Run against development data only. The suite does not start a server.

## Phase 5 outcome

Reckond met its overall catalog scaling and recommendation performance
objectives at **10,087 titles**. The median uncached service call took
**152.13 ms**, missing the 150 ms target by **2.13 ms (1.42%)**. The team
accepted that small overrun to avoid premature optimization. Both tail
latencies met their targets. **Redis hit latency at 10K remains unverified.**
The final run disabled cache and HTTP probes.

### Acceptance review

These provisional engineering targets came from planning discussions outside
the repository. They were set before the final run, with p99 added immediately
before it. They carry no automated enforcement or production SLA.

| Metric | Provisional target | Final observation | Assessment |
| --- | ---: | ---: | --- |
| Catalog | About 10,000 titles | 10,087 | Pass |
| Uncached service median | <150 ms | 152.13 ms | Marginal miss |
| Uncached service p95 | <250 ms | 224.28 ms | Pass |
| Uncached service p99 | <350 ms | 231.21 ms | Pass |
| Median content build | <8 s | 6.35 s | Pass |
| Peak sampled process RSS during content builds | <500 MiB | 331.68 MiB | Pass |
| SQL statements per recommendation | About 11 | 11 in each of 100 calls | Pass |
| SQL statements per content build | About 11 | 11 in each of 3 builds | Pass |
| Potential N+1 patterns detected | 0 | 0 | Pass |
| Redis hit p95 | <5 ms | Disabled at 10K | Not evaluated |

The source is `benchmark-results/10000-service.benchmark.json`. The planning
summary quotes 331.65 MiB. The largest `memory.content[].sampled_peak_bytes`
value is 347,791,360 bytes, or **331.68 MiB** using 1,048,576 bytes per MiB.
The difference does not affect the assessment. This is sampled process memory,
including libraries and allocator overhead. The sparse TF-IDF matrix alone
occupies **18.84 MiB** (19,759,244 bytes of CSR buffers) for **10,087 × 162,465**
entries with **1,643,241 non-zero elements**. Vocabulary, IDF and Python
objects are accounted for separately.

### Benchmark history

Each report name below expands to `benchmark-results/<name>.benchmark.json`.
The JSON catalog counts take precedence over rounded filenames. All runs
used the hybrid path for one user (ID 5, 50 ratings) and returned 10 results.
The first run selected that user automatically. Later runs pinned the ID.
The collaborative dataset stayed at 865 ratings from 24 users on 352 items.
This measures growth in catalog metadata with a fixed ratings workload.
The final catalog contained 5,935 movies, 4,131 series, 11 books and 10 games.

The latency columns measure **internal service calls** with warm models and
no response cache. The timer includes retrieval, scoring and media dictionary
construction. Session setup, authentication, Redis, response JSON encoding
and HTTP are outside it. SQL counts come from a separate instrumented pass.
Build time is the median of three content builds. RSS is the highest sampled
process reading during those builds.

| Service report | Titles | Git HEAD and tree | Calls | Median ms | p95 ms | p99 ms | Build s | RSS MiB | SQL per call / build |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `1127-baseline` | 1,127 | `d06201e` dirty | 30 | 301.35 | 353.26 | 389.73 | 3.12 | 317.86 | 461 / 117 |
| `1127-service` | 1,127 | `d06201e` dirty | 100 | 306.94 | 354.09 | 418.32 | 2.78 | 317.44 | 461 / 117 |
| `5000-service` | 5,210 | `4916eda` clean | 100 | 641.79 | 802.01 | 847.19 | 19.84 | 983.63 | 799 / 484 |
| `5000-service-optimized` | 5,210 | `4916eda` dirty | 100 | 111.90 | 180.02 | 220.11 | 21.11 | 987.73 | 11 / 484 |
| `5000-content-optimized` | 5,210 | `1f34447` dirty | 100 | 109.55 | 164.25 | 190.81 | 3.10 | 256.05 | 11 / 11 |
| `10000-service` | 10,087 | `77ddda6` dirty | 100 | 152.13 | 224.28 | 231.21 | 6.35 | 331.68 | 11 / 11 |

### What changed

1. **Batch final recommendation retrieval.** At 5,210 titles the original
   service spent a median 639.52 ms constructing media dictionaries as lazy
   relationship access triggered more SQL. The loader now fetches only ranked
   IDs, joins one-to-one details, batches collections with select-in loading
   and joins the person for each credit. Callers preserve rank order. The
   retrieval stage rose from 1.25 to 66.73 ms as work moved into explicit
   queries, while media serialization fell to 1.95 ms. Statements fell from
   799 to 11 per call and service median fell **82.56%**. Content builds
   still used 484 statements. See `5000-retrieval-comparison`.
2. **Stream content metadata.** Scalar projections fetched in batches of
   2,048 rows replace full ORM relationship graphs during construction.
   Grouping names by detail ID preserves the weighted feature inputs and
   sparse TF-IDF representation. Metadata loading fell from 17.79 to 1.36 s.
   Relative to the retrieval-only run, build time fell **85.30%**, peak
   sampled RSS fell **74.08%**, and build statements fell from 484 to 11.
   Service median fell a further 2.10%. See `5000-content-comparison`.
3. **Scale the optimized catalog.** Compared with `5000-content-optimized`,
   title count grew 93.61%, median service time rose 38.87% and median build
   time rose 104.54%. Median hybrid content candidate generation rose from
   24.41 to 59.95 ms while database retrieval rose from 71.26 to 75.29 ms.
   Both SQL counts held at 11. The detector flagged no repeated shapes at
   10K. That observation applies to the sampled workload. See
   `10000-scaling-comparison`.

### Redis and HTTP at 5,210 titles

All four reports below used clean `77ddda6`. **Redis lookup** times cover
GET and, for hits, JSON decoding. A miss measures an absent key lookup only.
**End-to-end HTTP** times cover the local authenticated request through
receipt of the body, including server work and any cache access. The response
does not reveal whether the server used a cache hit. The separate internal
service medians provide context for each run.

| Report | Internal median ms | Probe | Samples | Median ms | p95 ms | p99 ms |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| `5000-cache` | 112.08 | Connection or decoding failure | 0 | — | — | — |
| `5000-local-cache` | 110.37 | Redis miss, hit unavailable | 100 | 0.083 | 0.097 | 0.099 |
| `5000-cache-populated` | 110.61 | Redis miss | 100 | 0.079 | 0.094 | 0.107 |
| `5000-cache-populated` | 110.61 | Redis hit | 100 | 1.11 | 1.36 | 1.41 |
| `5000-http` | 94.01 | Redis miss | 20 | 0.084 | 0.090 | 0.101 |
| `5000-http` | 94.01 | Redis hit | 20 | 1.16 | 1.30 | 1.35 |
| `5000-http` | 94.01 | Sequential HTTP | 20 | 5.36 | 7.24 | 10.97 |
| `5000-http` | 94.01 | Concurrent HTTP, 4 workers | 20 | 18.28 | 24.67 | 30.32 |

All 40 measured HTTP requests returned 200. Four workers reused one user's
workload on loopback. The small samples give limited tail estimates and
cannot establish multi-user throughput or production latency. The **1.36 ms**
Redis hit p95 belongs to the populated 5K run only.

### Reproduce the Phase 5 workload

From the backend directory, activate the existing virtual environment.
Use a matching development snapshot and code version for each stage. The
reports record Git HEAD, and a dirty flag means local changes were present.
The retrieval and projection changes were committed as `1f34447` and
`77ddda6` respectively after their initial measurements. The content and
scaling comparisons both warn about different commits. The final working
tree was dirty, so a checkout alone cannot recreate it. Treat the deltas as
observations across runs. They cannot isolate catalog size from all code,
database cache and host effects.

The final host ran Linux and Python 3.14.10 on an AMD Ryzen 5 4600H with 12
logical CPUs. See each report's `environment` for dependency versions.
Use fresh output paths to preserve the historical reports. Run each example
only on the corresponding snapshot. The CLI does not resize the catalog.

```bash
source .venv/bin/activate
OUT=$(mktemp -d)
echo "$OUT"
# Original automatic-user baseline on the 1,127-title snapshot
python -m app.scripts.benchmark run --iterations 30 --warmups 5 --builds 3 --limit 10 \
  --output "$OUT/baseline.benchmark.json"

# Same service configuration for the pinned 1,127, 5,210 and 10,087 runs
SERVICE=(--user-id 5 --iterations 100 --warmups 5 --builds 3 --limit 10)
python -m app.scripts.benchmark run "${SERVICE[@]}" \
  --output "$OUT/service.benchmark.json"

# Populated Redis probe on the 5,210-title snapshot
python -m app.scripts.benchmark run "${SERVICE[@]}" --cache \
  --output "$OUT/cache.benchmark.json"

# Local development HTTP and cache probes on the 5,210-title snapshot
(
  read -rsp "Development bearer token: " RECKOND_BENCHMARK_TOKEN
  echo
  export RECKOND_BENCHMARK_TOKEN
  python -m app.scripts.benchmark run --user-id 5 --iterations 20 --warmups 3 \
    --builds 1 --limit 10 --cache --http-local-dev 8000 --concurrency 4 \
    --output "$OUT/http.benchmark.json"
)

# Recompute the three comparisons from the saved reports
compare_reports() {
  python -m app.scripts.benchmark compare "benchmark-results/$1.benchmark.json" \
    "benchmark-results/$2.benchmark.json" --output "$OUT/$3.benchmark.json"
}
compare_reports 5000-service 5000-service-optimized 5000-retrieval-comparison
compare_reports 5000-service-optimized 5000-content-optimized 5000-content-comparison
compare_reports 5000-content-optimized 10000-service 10000-scaling-comparison
```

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

Cache probes use a dedicated client and derive the fixed-limit v2 key
from a fresh account and generation snapshot and the benchmark's captured
models. An ineligible state produces an unavailable result. A miss reads
a unique absent key. A hit requires successful GET, checksum and response
validation. This excludes identity construction time. The probe never
populates, deletes or changes TTLs. Visit the development recommendation
page with compatible models first if a populated key is desired.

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

The actual endpoint can populate its normal TTL cache on a miss. Use
a fresh login after Phase 6.5 deployment. `http.cache_outcomes` counts
confirmed `hit`, `miss`, `bypass`, `invalid`, `read_failure` and
`write_failure` outcomes from the X-Recommendation-Cache header by request
mode, excluding warmups. Failed requests and absent or unexpected headers
count as unknown. HTTP latency statistics still include every HTTP 200.
Historical v1 results above do not establish hit rates. The CLI does not
flush caches or restart the server.

## Measurement design

* `app/benchmarks/database.py` opens scoped sessions on the existing engine,
  sets PostgreSQL transactions read-only and closes connections without
  committing. Catalog counts include entertainment by provider and media
  type, users, ratings and entertainment logs. PostgreSQL database size,
  per-table heap/TOAST size and combined index bytes use PostgreSQL size
  functions for mapped tables in the current schema. Missing privileges
  produce unavailable sizes. SQLite size probes report unsupported.
* `service.py` uses a private lifecycle manager per cold iteration and
  retains the final captured state for warm scoring. Application state is
  untouched. Use the standalone process because stdout is redirected.
  Build timing includes opening the input transaction and reading its source
  version. SQL probes include the generation and projection queries.
  Fresh publication validation is outside the build measurement. The first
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
* Collaborative build includes the scalar ratings projection and centered item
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
  service.path with its reason in service.fallback. Unexecuted hybrid stages stay unavailable.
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
