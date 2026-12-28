# Reckond dynamic personalization — Phase 7.2

Section 1 records the Phase 7.1 audit of revision `cd68b60`. Section 3 describes the
implemented collection contract and supersedes earlier design options. The ranking,
time, diversity and invalidation designs remain future work. All scoring weights,
half-lives and quality thresholds remain unvalidated hypotheses.

## 1. Phase 6 baseline at the audit revision

### Inputs and model construction

- [`content_metadata.load_media_for_features`](app/recommendation/content_metadata.py)
  streams an ID-ordered outer join and separate association projections for populated branches
  (fetch buffers of 2,048). Rows accumulate in memory. Detail precedence is movie,
  series, book, game. Repeated credits survive. [`FeatureValues.text`](app/recommendation/feature_builder.py)
  lowercases concatenated strings. Repetition weights are title 2, description 1,
  genres 3, keywords 2, cast 2, crew 3, series type 2, animation type 2,
  each author 3, publisher 1 and platforms 1. The weights alter counts in a single vocabulary. A word in a title and an unrelated person's name can match.
  English stop words and uneven provider metadata can systematically affect coverage.
- [`content_engine.py`](app/recommendation/content_engine.py) fits
  `TfidfVectorizer(stop_words="english")`. With the current defaults, term
  weight is count times `1 + ln((1+N)/(1+df))`, then row L2 normalization.
  The resulting matrix X has one CSR row vᵢ per item, immutable buffers and an
  ID-to-row map. A vocabulary refit can move every coordinate. A row can be zero.
- `build_user_preference_vector` uses current explicit ratings, skipping missing
  rows and zero weights. For rating r in 1…10, a=(r−5)/5 ranges from −0.8 to 1.
  P=Σaᵢvᵢ/Σ|aᵢ|. The L1 weight denominator does not affect cosine direction.
  A zero sparse profile yields no content scores. Otherwise `get_content_scores`
  produces one dense length-N cosine array, never an N×N matrix.
- [`collaborative_engine.py`](app/recommendation/collaborative_engine.py) loads all
  rating triples. Let zᵤᵢ=rᵤᵢ−mean(rᵤ·). For items i,j, compute
  sᵢⱼ=Σᵤ∈intersection zᵤᵢzᵤⱼ/(‖z·ᵢ‖₂‖z·ⱼ‖₂). The **norms use all raters**
  of each item. Fewer than three common users or a zero norm gives zero.
  For seeds rated ≥7, traverse each seed's raters and their rated item sets.
  Exclude the requester's rated items. Accumulate Fⱼ=Σᵢ rᵤᵢ max(0,sᵢⱼ)
  over qualifying edges. No negative neighbor vote or reliability shrinkage.
  This positive evidence sum has no fixed rating scale.

### Request, retrieval and ranking

[`recommender.recommend_for_user`](app/recommendation/recommender.py) reads
ratings and global versions together and loads all this user's logs. All
rated or logged items are seen regardless of rating, action or repetition.
No ratings selects cold popularity. For rated users both publications must be
current and nonempty, otherwise the response is degraded popularity. This
check happens before finding whether any seed reaches 7.

Content supplies all unseen rows when a profile exists, including negative
and zero scores. Collaborative retrieval takes 50 **before** removing logged
items, so ineligible items can consume the budget. Each surviving channel
uses min–max over its own candidates, with every constant score mapped to 1.
Missing entries contribute zero. On the union the score is
`0.7 normalized_content + 0.3 normalized_CF`. Sort descending by score only.
Set traversal and equal database sort keys are not a stable tie contract.
The endpoint limit is ten. [`result_loader.py`](app/recommendation/result_loader.py)
batches final IDs with select-in and joined related objects.
[`build_media_response`](app/utils/media_serializer.py) serializes in rank
order. Missing hybrid rows can shorten the list.

[`popularity.py`](app/recommendation/popularity.py) also handles an empty
candidate union. It rereads seen IDs, groups the entire ratings table, orders
by count then average descending, filters seen rows and hydrates in batches.
Only rated titles participate. Returned score is mean rating, even though
count orders the list. That scale differs from hybrid. No eligible rows can
legitimately produce an empty list.

**Counterexamples to preserve in the baseline fixtures**

| Raw evidence | Phase 6 consequence |
|---|---|
| Content −0.8 and −0.2 | If the first has maximum normalized CF and the second has none, their final scores are 0.3 and 0.7. Both content matches were negative. |
| All content cosines zero with a nonzero profile | Every item gets 0.7 before CF. No overlap looks like strong evidence. |
| CF scores 2 and 2.001, or a singleton 0.001 | A tiny difference spans the entire range, and a singleton gets the full 0.3. |
| CF scores 1, 2, 3 then an unrelated maximum 101 | The middle score moves from 0.5 to 0.01. The weakest supported item ties missing support. |
| One weak positive rating versus many well-supported neighbors | Fixed weights assign the same channel budgets. If one channel is absent the remaining scale shrinks, although its internal order is unchanged. |

### Interaction, identity and UI audit

| Existing path | Observed semantics |
|---|---|
| [Rating model](app/models/interactions/rating.py), [service](app/services/rating_service.py), [schema](app/schemas/interactions/rating.py) | Unique user/item integer, API validates 1–10. POST updates or inserts, DELETE removes. Creation and update times cannot reconstruct earlier values. |
| [Entertainment logs](app/models/interactions/entertainment_log.py), [service](app/services/entertainment_log_service.py) | Multiple rows possible. Watched, read, played and completed, editable and deletable. Client supplies logged time. Current use is exclusion only. |
| [Watchlist](app/models/interactions/watchlist.py), [service](app/services/watchlist_service.py) | Unique current membership, add/remove and creation time. No current rank effect or removal history. |
| [Reviews](app/models/interactions/review.py), [service](app/services/review_service.py) | Editable per-user/item text. Neither content nor sentiment enters ranking. |
| [Security](app/core/security.py), [user service](app/services/user_service.py), [user router](app/api/routers/user.py) | Signed access/refresh claims include numeric subject and account revision. Protected consumers must revalidate the pair. The inspected user router exposes reads, no account DELETE. [ORM relationships](app/models/user/user.py) and interaction FKs support deletion cascades. Do not assume account erasure UI exists. |

[`HomePage.jsx`](../frontend/entertainment-system/src/pages/HomePage.jsx)
requests recommendations only for signed-in unfiltered home. It strips each
result to `item.media`, uses the first pick again in the hero, and otherwise
features a catalog item. Its variable `popular` holds a media page, not the
backend popularity algorithm. [`MediaCard.jsx`](../frontend/entertainment-system/src/components/media/MediaCard.jsx)
navigates by hash to details. `components/media/WatchlistButton.jsx` stops
propagation and checks membership by fetching the list per mounted control.
`SearchResultCard.jsx` can import an external result. `pages/MediaDetailsPage.jsx`
loads details by ID. `components/interactions/InteractionPanel.jsx` saves
ratings/reviews. `ActivityControls.jsx` maps movie to watched, series to
completed, book to read and game to played. These labels describe different
levels of commitment. `pages/ProfilePage.jsx` reads activity.
[`services/api.js`](../frontend/entertainment-system/src/services/api.js)
stores tokens locally, retries once after refresh on 401 and sends browser
time for logs. There is no reliable impression, click, favourite, dismissal
or recommendation attribution stream in these flows. A details GET can be
a retry or preload. A rendered row need never enter the viewport.

### Phase 6 consistency boundary

- [Initial tracking](alembic/versions/ece1d237e01d_recommendation_generations.py)
  creates account state on user insert. Statement triggers collect affected
  users, lock in ID order and advance preference generations for ratings and
  logs. [Deferred tracking](alembic/versions/b642df19a702_defer_recommendation_generations.py)
  coalesces global catalog, content and ratings changes per source per
  transaction. Media feature changes affect content and catalog, display-only
  changes affect catalog. Watchlists and reviews do not currently invalidate
  recommendations. Rating timestamps alone are outside the tracked projection.
- [Lifecycle](app/recommendation/lifecycle.py) reads epoch and inputs in
  dedicated read-only REPEATABLE READ snapshots, detaches inputs before fitting
  and atomically publishes independently versioned candidates. Readers retain
  old references. [Refresh](app/recommendation/refresh.py) polls every 5 s by
  default, batches content for 10 s up to 60 s and collaborative changes for
  2 s up to 5 s, with independent retries. An intermediate generation may
  publish under its actual version. Each worker owns its own manager.
- [Route](app/api/routers/recommendation.py) captures one state.
  [Request](app/recommendation/request.py) opens a separate read-only
  REPEATABLE READ transaction. [`request_snapshot`](app/recommendation/generations.py)
  retrieves revision, preference counter, global versions and a rating-exists
  flag. [Cache policy](app/recommendation/cache.py) hashes canonical JSON of
  schema 2, algorithm 1, epoch, user, revision, preference, catalog, desired
  content, ratings, actual content/CF generations, limit and mode. Genuine
  cold start omits content and both model versions. A single bounded GET
  runs inside the transaction. Validated rows are encoded there, SETEX uses
  the original key after check-in. Degraded, no-candidate and incomplete
  hybrid responses bypass publication. Redis failure is fail-open. TTL
  defaults to 300 s. See [operations](RECOMMENDATION_INFRASTRUCTURE.md)
  and [measured limits](BENCHMARKING.md).

## 2. Proposed boundaries and data flow

Keep global content and explicit-rating models intact. Compute individual
preferences on demand from current facts and a bounded observation window.
There is no per-user model fleet, event consumer or refresh queue.

1. Authenticated UI sends deliberate commands to existing or new state
   endpoints. A separate small observation endpoint accepts verified context
   for visible impressions, intentional recommendation clicks and qualified
   detail views. Require explicit account opt-in for all three.
2. PostgreSQL commits canonical rows and trigger-owned invalidation together.
   Collect measurement-only events without invalidating ranking. Precompute
   neither scores nor feature vectors on the write path.
3. The synchronous recommendation route captures one published state, reads
   one consistent snapshot and resolves policy before lookup. On a miss,
   construct profiles, retrieve, filter, fuse, rerank and serialize. Keep
   per-request attribution outside shared cached results.
4. A separately invoked offline evaluator consumes authorized, time-versioned
   exports. No offline jobs in the API lifespan. Freeze the Phase 6 comparator
   before changing eligibility or ranking.

## 3. Implemented storage, attribution and privacy contract

Migration `c72e4950d138` follows `b642df19a702`. See
`app/models/interactions/behaviour.py`, `app/schemas/interactions/behaviour.py`,
`app/api/routers/interactions.py` and `app/services/interaction_service.py`.
All routes below are under `/interactions` and require a revision-bound access
token. Private reads return only the caller's data. No client owner, timestamps,
weights, arbitrary metadata, IPs or device identifiers are collected by this API.

### Consent, erasure and deliberate state

- GET `/consent` returns enabled, version and current tracking epoch. Absence means
  disabled with null version. PUT requires a boolean enabled and expected_version
  from the read, including explicit null on first use. One tracking_consent row
  per user. Changes rotate a database UUID. Disable blocks further collection
  and any future use while disabled. It preserves history for inspection.
  Re-enabling permits future use of remaining unexpired history. State this
  policy in any future scoring rollout.
- DELETE `/events` removes all passive rows for this owner in one transaction,
  preserves enabled status, rotates any existing version and returns fresh
  settings. This invalidates queued batches even across disable/enable cycles.
  Disable then erase to stop collection and clear history. Repeating erase
  clears anything collected in the meantime. Treat backups and future extracts
  under the same erasure policy and reconcile deletions before restoring service.
- GET and PUT `/feedback/{media_id}` expose state, version and expires_at.
  PUT takes state and expected_version. One item_feedback row per user/title.
  Dismiss (`dismiss`) lasts exactly 720 hours from acceptance, including across DST.
  A read at or after expiry reports `none` and preserves the concurrency token.
  `not_interested` supersedes dismissal and persists until explicitly cleared.
  Clear with `none` before downgrading to temporary dismissal. Neutral rows retain
  a version to reject delayed writes. No feedback action requires passive consent.
- Both PUTs return the effective state. Setting the same effective value is a
  success without extending expiry or changing version. A different value
  requires the current version. PostgreSQL serializes API writes per account
  using FOR NO KEY UPDATE on the authenticated user and locks relevant current
  state. Reads protect the user from deletion with KEY SHARE. Account deletion
  cascades through consent to observations and directly to feedback. Title
  deletion cascades to both title-dependent tables. Reused user IDs start
  fresh with a different account revision.

### Observation protocol

GET `/events?limit=20` lists at most 100 recent rows ordered by receipt and event
UUID descending, exposing only event ID, entertainment ID, kind and received_at.
The provisional 90-day window applies equally to all three kinds, replacing
the proposed shorter click/impression retention. Physical deletion requires
[scheduled maintenance](RECOMMENDATION_INFRASTRUCTURE.md#phase-72-interaction-operations).

POST `/events` takes consent_version, epoch, optional proof and 1–20 events.
Each has a random UUIDv4 event_id, positive integer entertainment_id and kind.
Submit `detail_view` separately without a proof. For `recommendation_click`
and `impression`, submit a single delivery's proof. Example shape with
illustrative UUIDs (use live consent and epoch from the authenticated read) follows.

```json
{
  "consent_version": "550e8400-e29b-41d4-a716-446655440000",
  "epoch": "252a8ac5-6adc-49f1-bdb6-5dc5ff577196",
  "events": [{"event_id": "2aa272f0-d215-499d-a017-346af74057b1", "entertainment_id": 42, "kind": "detail_view"}]
}
```

The batch commits atomically. HTTP 200 returns created and duplicates counts.
The owner/event primary key doubles as a retry receipt while retained. Exact
replays with current authorization count as duplicates, including within
a batch. A conflicting payload or a new ID for the same owner, slate, item
and action conflicts. After erasure or expiry there is no indefinite dedup
ledger. Never replay offline history or mint replacement IDs on failure.
No daily suppression rows are stored. Bound repeated weak evidence at
future aggregation, even for distinct IDs.

| Status | Handling |
|---|---|
| 401 / 403 | Authentication failed or consent, epoch or proof invalid. Stop sending. |
| 404 / 409 | Missing title or conflicting state/identifier. Re-read before a new action. |
| 413 / 422 | Body over 32 KiB or invalid input. Correct the client. |
| 429 | More than 60 new rows per rolling minute or 500 per day per owner. Wait at least 60 seconds. |
| 503 | Storage unavailable. Retry only the same still-authorized batch. |

The service locks consent, checks titles in ID order and fetches existing IDs
in bulk. Quotas count retained records with a bounded indexed query, so
erasure also removes those counts. Enforce request rates at ingress for
invalid submissions, repeated retries and erase cycles. Indexes support
per-owner chronology, oldest-first cleanup, foreign key cascades and uniqueness.
PostgreSQL triggers stamp server time, reject mutable observations, check
enabled consent/version and epoch, preserve feedback precedence and compute
expiry. Restrict SQL writes to trusted roles. Only the API checks the signed
delivery, principal, quotas and optimistic token. SQL constraints alone cannot
authenticate an observation.

### Delivery, visibility and trust

An authenticated GET `/recommendations/for-you` with `X-Request-Attribution: 1`
may return `X-Recommendation-Proof` for an opted-in nonempty result.
The signed 15-minute delivery token binds a separate audience, account ID and
revision, consent version, tracking epoch, random slate ID and ordered IDs
(up to ten). It confers no login privileges. Mint inside the request snapshot
on hits and misses, outside cached bodies. Derive 1-based position from the
verified list. Never log headers, tokens or event bodies. No server-side
slate table, response archive or generated impression. A valid token proves
membership, not genuine attention. Detail views are client observations of
existing titles without recommendation attribution.

Profile controls manage opt-in and erasure. Detail controls save explicit
feedback for future use. Home tracks recommendations only. In
`src/services/observations.js` and `src/hooks/useObservation.js`, at least
half the hero/card must be in view for one continuous foreground second,
or the detail heading for eight seconds. A navigation click is separate.
Deduplicate by action/item per delivery or detail visit. Batch for 150 ms
with at most 20 events and one network retry using identical bytes. Drop
on missing consent or required browser support. Late reports from stale
tabs are subject to server checks. Best-effort collection can miss early
clicks, navigation and long-open pages. Visibility cannot prove enjoyment.

### Decisions superseding the proposal

Ratings, consumption logs and watchlists remain canonical. No duplicate
events or new favourite mechanism. A supported favourite must use its own
authoritative state. Separate disable from deletion, use one 90-day policy
and keep feedback independent. Future discovery excludes rated, consumed,
favourited and watchlisted titles, active dismissals and persistent negatives.
This replaces saved-only eligibility and indefinite dismissal. The 15-minute
future scoring bucket is independent of the delivery proof lifetime.

**No online ranking dependency yet.** Consent, events, feedback and saves
do not increment U, G, X or R in this phase, including direct SQL and cleanup.
No ranking, exclusion, model refresh or v2 cache identity change. Rollback
undoes writes and tokens together. Section 7 describes required changes
**before** enabling any new reader.

## 4. Preference model

### Evidence policy and conflicts

Use **one effective taste source per item** in the following priority order.
Exclusions are computed separately from taste and always apply, including to
fallbacks and cached popularity. All numerical values below are starting
hypotheses. Use one policy for all media until evidence supports differences.

| Priority or observation | Initial signed mass | Duration and interpretation |
|---|---:|---|
| Not interested | −1 | Persistent until undone. Wins even over a positive rating. |
| Current rating | (r−5)/5 | Persistent. Five is explicitly neutral and suppresses weaker evidence. Retain Phase 6 asymmetry for comparison. |
| Favourite | +0.8 | Persistent, reversible. Contradictory ratings win. |
| Watchlist membership | +0.25 | Persistent intent while saved, no penalty on removal. |
| Qualified views | up to +0.15 per item | Short-lived curiosity, formula below. |
| Dismiss | 0 | Hide for 30 days or until earlier undo. Suppress browsing evidence on this item. Keep independent deliberate facts. |
| Any consumption log | 0 | Hard seen exclusion. Without stronger state suppress weak view/save contributions after consumption. |
| Impression, click, review, absent feedback | 0 | Measurement or unknown. No negative labels from silence, no review sentiment. |

Exclude rated, logged, watchlisted and favourited titles and both active
exclusions from every future discovery list. An item can be a seed while excluded as a result. On rating
edit replace its mass. On delete use the next still-live source, including
an unexpired view if eligible. A log delete removes seen status only after
the last log and other exclusions are gone. Undoing a dismissal restores
eligibility under the remaining rules. No permanent “negative event” is
left behind. Resolve these rules in one request snapshot. Filters on
canonical facts must apply even when the fact falls outside a profile cap.

A played game may represent minutes or months. A completed series and a
watched movie are different commitments. Do not convert them into comparable
stars. Evaluate separate dwell thresholds or half-lives by media only after
checking sample sizes, accessibility, repeated episode visits and item-level
versus series-level granularity. A click induced by placement is not a vote.

### Time and saturation

Use a database UTC time sampled in the initial snapshot statement. Let
Δ=900 seconds and B=floor(unix_seconds/Δ). Use the start of B as the scoring
clock T across all workers. For receipt t, age in days is
`a=max(0,T−t)/86400`. Rows already visible but received in the current
bucket have age zero. Use only non-null finite trusted server times.
Reject forged or future timestamps on write. Quarantine implausible legacy
times before rollout. Keep runtime cutoffs relative to T alone, allowing
same-bucket receipts and dropping any row at or beyond T+Δ. A backwards
clock jump requires operational clock repair and cache isolation if time
buckets can repeat with different policies.

For one item use distinct qualifying days from the latest 256 accepted
view rows for this owner within 56 days, ordered by receipt then event ID
descending. Apply the time bounds before LIMIT. For H=7 days,

```text
d(a,H) = exp(−ln(2) a/H) = 2^(−a/H)
xᵢ = Σ distinct-day d(a,7)
bᵢ = 0.15 min(1, log1p(xᵢ)/log(4))
```

One fresh view contributes 0.075. A single seven-day-old view contributes
about 0.044. Three effective fresh-day units saturate at 0.15. Daily caps
limit bursts, logarithms reduce reinforcement before the ceiling. Pure
linear addition is vulnerable to loops. A hard count cap alone has an
abrupt cliff and ignores changing age. Use float64 accumulation, validated
finite H>0, a stable `log1p` and bounded history. At 56 days drop the tail
explicitly, even if physical deletion runs later. Impressions and clicks
have no online half-life. Do not decay current ratings, exclusions,
favourites or saves by default. After inactivity the short profile disappears
while intentional state remains. An inactive viewer with no remaining
positive evidence returns to popularity.

### Sparse profiles and confidence

Long profile L uses current deliberate signals and saved intent. Short
profile S uses eligible bᵢ only. Within L, use at most 512 effective
deliberate seeds and 128 saves, chosen by descending absolute mass then
ascending item ID for a reproducible baseline. Prefer explicit negatives
on equal magnitude. This bounded selection can underrepresent niche tastes
and older IDs may win ties. Measure truncation by cohort and compare with
a deterministic stratified selection. Do not use untracked update times.
For each selected seed fetch higher-priority facts in bulk before use, so
a capped-out rating cannot accidentally admit its lower-priority view.
Exclude unmapped and zero-feature rows from both profile mass and confidence.
A missing ID in a supposedly complete version warrants a diagnostic and
cache bypass if it indicates inconsistent retrieval.

Let D be absolute usable deliberate mass (ratings, favourite, deliberate
negatives) and W total eligible save mass. Multiply all save weights by
`min(1, cap/W)` when W>0, with cap=0.25D if D>0 and 1 otherwise. Thus a
large save list has bounded leverage. Keep short evidence separate.

For p in {S,L}, calculate from the same immutable matrix X:

```text
Mₚ = Σ |wₚᵢ|                    Pₚ = Σ wₚᵢ vᵢ / Mₚ
qₚ = ‖Pₚ‖₂                      Uₚ = Pₚ / qₚ
cₚ = qₚ Mₚ/(Mₚ + kₚ)           kS = 0.5, kL = 2
```

Use zero vectors and confidence when M or q ≤10⁻⁸. Otherwise q≤1 by the
triangle inequality. It measures directional coherence.
Exact cancellation must not amplify floating residue. Negative rows
subtract matched terms. A negative-only profile cannot by itself supply
positive recommendations. Compute via a sparse signed row of coefficients
times X, with L2 norms and no mutation of X.

Use `alpha=cS/(cS+cL)` when both are usable. Cap alpha at 0.20 if there
is any usable deliberate evidence, otherwise at 0.50 when saves supply L.
Use 0 for L alone and 1 for S alone. If deliberate evidence cancels to
zero, retain its dominance by abstaining from short-only scoring for that
request. If neither survives, abstain. Test a stricter rule that ignores
weak signals entirely when deliberate vectors conflict.

```text
P_user = alpha U_S + (1−alpha) U_L
Cⱼ = P_user · vⱼ
cC = ‖P_user‖₂ [alpha cS + (1−alpha)cL]
```

Do not renormalize this last blend to unit strength. Opposing profiles
should lower confidence. Use zero for a near-zero blend. When only S exists,
its direction may be sharp but the small M still limits its influence
against popularity. Repeated views cannot flip an explicit item's mass,
reinstate a suppressed item or take more than 20% of the blend when a
deliberate long profile is present. They can still change close rankings.

Two unrelated interests can lower q without being contradictory. Retain
small retrieval quotas from both profiles and measure loss by interest and
media. Avoid clustering initially. Compare a later multi-centroid variant
only if distinct interests consistently disappear.

## 5. Adaptive candidate generation and ranking

### Retrieval

Keep the Phase 6 shared artifacts. Start with K=10 and at most 200 positive
blended content candidates, 25 positive from each available profile, 50
positive collaborative candidates and 50 popularity anchors. Union by ID
(≤350). Apply seen/exclusion checks before each final channel cutoff.
For large seen lists, use indexed anti-joins for popularity and bulk membership
checks over candidate pages for other channels. Use a fixed page budget
(e.g. four pages of 256 per retrieval stream). Allow short lists when
exhausted. Never relax a hide or seen constraint. Recheck the complete union
in one batched query before reranking.

For CF retain mean centering, the ≥7 seed threshold and three-common-user
rule. Suppress seeds marked not_interested even if the underlying
rating is high. Keep the explicit rating in the shared model and popularity
counts until the user actually edits or deletes it. Limit to 50 strongest
remaining seeds (rating descending, ID ascending).
Compute candidate support in the existing inverted postings traversal.
Do not treat a stream's retrieval cutoff as evidence of zero similarity.
Compute content dot products for every union member and retain CF evidence
from the traversal before truncation. If a traversal budget is needed, cap
posting visits deterministically (initial hypothesis 100,000 per request),
in stable seed, user and item order. Discard the incomplete seed. Mark
truncation, measure lost coverage and bypass cache on partial execution.
Never base selection on wall-clock time or unordered map iteration. Keep
optional sorted posting indices in the immutable candidate at fit time.
No implicit observation enters global CF.

### Comparable channels

Use natural bounded transforms initially. Candidate j gets signed Cⱼ in
[−1,1]. Missing features give zero contribution. Keep negative similarity
as a penalty, never positive evidence. For a supported seed edge let nᵢⱼ
be the common rater count. Define

```text
hᵢⱼ = nᵢⱼ/(nᵢⱼ+5)
eᵢⱼ = max(0,sᵢⱼ) hᵢⱼ (rᵤᵢ−5)/5
Fⱼ = 1 − exp(−Σᵢ eᵢⱼ)
A = Σ qualifying seeds (rᵤᵢ−5)/5
V = eligible union members with Fⱼ>0
cF = A/(A+3) × min(1, |V|/K) × mean over V of max contributing hᵢⱼ
```

Use `-expm1(-sum)` for small sums. Empty support gives cF=0.
Count only processed seeds. Negative or zero CF similarities supply no
vote, since an inverse centered association is weak evidence of dislike.
Edge shrinkage and channel confidence both discount sparse support.
Ablate each to detect double discounting. Ratings variance is not proof of
quality. Neutral ratings supply no seed strength. A single rating of 10
with one candidate and three co-raters gives cF=0.009375 at K=10.
Content confidence is zero when it has no usable features. Negative-only
evidence may penalize CF candidates but cannot create a positive seed.

For a bounded popularity prior use current global rating counts nⱼ and
means mⱼ, from the same snapshot. Define
`Qⱼ = nⱼ/(nⱼ+10) × (mⱼ−1)/9` for valid rated items and 0 otherwise.
This simple prior rewards both support and mean. It differs from the
fallback comparator and requires an ablation. Let

```text
Rⱼ = (cC Cⱼ + cF Fⱼ + 0.15 Qⱼ)/(cC + cF + 0.15)
```

Weights vary with evidence. The denominator is shared across the union.
Do not divide by the weights present on a single candidate, which would
promote unsupported singleton matches. Only allow a candidate with
positive support from content, CF or Q and positive R. A neutral overlap
cannot independently earn a slot. Store the actual components for the
explanation pass. These scores are ranking utilities, never calibrated
probabilities. Keep the public numeric score documented by mode. Sort by
descending R, then ascending entertainment ID. Define stable iteration
and accumulation order, including preprocessing and ties, across workers.

| Usable evidence after eligibility checks | Deterministic action |
|---|---|
| Both channels, including disagreement | Use R with both, allow content penalties. |
| Positive content only, including unrated viewers | Set cF=0 and blend with Q. |
| Positive CF only | Use CF and Q, retain any measured negative content penalty. |
| Only negative content | Apply penalties to eligible popularity anchors, abstain where all are vetoed. |
| Neither usable content nor positive edges | Fall back to Phase 6 count then mean with ascending ID as final tie-breaker. |
| No applicable personal evidence | Genuine cold popularity with all exclusions. |
| Missing, stale, future, empty or wrong-epoch required model | Degraded uncached popularity, no scoring from the incompatible model. |
| No popular items | Use positive personalized candidates if present, otherwise return an empty list. |
| Too few eligible results | Return fewer than K. Never refill with excluded or vetoed items. |

Apply infrastructure and hard-filter gates first. For healthy models,
treat an all-zero content channel as absent. A negative-only profile
uses popular anchors or CF as the source of positive evidence. Cold and
degraded fallbacks do not run MMR. If both channels exist but no positive personalized score remains and
there are negative penalties, use the negative-only rule. If no candidate
survives the penalty, return fewer rather than undo the penalty via fallback.
Model failures with an already current publication do not invalidate it.
Database or authorization failures must never serve an unverified cached list.

**Alternatives.** Fixed min–max makes candidate composition a scale parameter.
Z-scores are unstable on a few edges and require special handling of zero
variance. Percentile or reciprocal-rank fusion (sum channel weight divided
by 60+rank for positive members) is a useful challenger that loses magnitude
and is sensitive to cutoffs. If label volume supports it, fit monotone
calibration per channel on past validation folds and inspect reliability
by support. Defer learned ranking until it beats these interpretable
baselines on independent users and time periods.

## 6. Diversity, novelty and explanations

Rerank only an eligible, relevant pool (initially top 50 by R, within 0.20
of the best remaining R at each step). With S already selected, use
`MMR(j)=λ Rⱼ − (1−λ) maxₖ∈S sim(j,k)`, maximum zero on the first pick.
Use nonnegative sparse item cosine. Where both have genres, compare a
variant using 0.8 cosine + 0.2 genre Jaccard. Treat missing metadata as
unknown and use relevance-only ordering for comparisons without a reliable
redundancy estimate. Break ties by R then ID. Suggested λ values are 1
(focused), 0.9 (standard) and 0.8 (explore). Persist the setting per owner.
No media quotas. Cross-media picks must win on relevance and redundancy.
Avoid genre inference for books/games with no genre associations. Include
a review of coverage by medium and metadata richness.

Measure novelty and concentration before introducing a novelty bonus.
Evaluate an explore-only small bounded inverse-popularity bonus inside the
relevance band. Repeated exposure is a diagnostic initially. An unclicked
impression is not a dislike. A future fatigue penalty would require a
separate opt-in policy, bounded exposure summary, per-owner invalidation,
time bucket and an algorithm version change. Never silently feed every
impression back into the currently cached list.

For each pick retain a compact evidence trace derived from its computation.
For content, expand the winning positive terms or contributing seed dot
products with the actual mixture coefficients. Use “Shares genres with a
title you liked” only after checking the precise genre overlap, positive
rating and positive net contribution. For CF require a positive supported
edge and use an aggregate reason without identities. Use “Popular among
rated titles” for count-based fallback. Mention variety only when reranking
changed the order. Never call a view or completion a positive rating.
Omit unsupported reasons. Return optional reason codes through the
versioned envelope, validate their schema and cache only stable codes under
the same identity. Generate wording locally. No LLM or private neighbor data.

## 7. Phase 6 integration contract

### Future dependency ledger before ranking activation

Symbols are U (owner preference generation), G (catalog), X (content),
R (global ratings), E (tracking epoch) and A (account revision). U is
sufficient for ordinary personalization mutations. Use the existing global
counters for their current meanings only. Every row below is read in the
request snapshot if relevant. “None” means it is explicitly absent from
the online ranking and exclusion inputs.

| Signal and authority | Transactional mutation and direct SQL rule | Version, scope and cache effect |
|---|---|---|
| Ratings, `ratings` | Existing upsert/delete and FK cascades. Keep current value projection triggers. Never use untracked `updated_at` for scoring. | U for affected owners and deferred R. All lists depending on ratings/popularity change key. CF refresh only. |
| Watched/read/played/completed, `entertainment_logs` | Existing insert/edit/delete. Keep existing trigger even where a change leaves seen membership unchanged. | U, owner exclusions and seed policy. No global fit. |
| Save/unsave, `watchlists` | Existing insert/delete plus new statement triggers on owner/item changes. No negative removal event. | U, owner-only key. No global fit. |
| Dismiss, not interested and undo in `item_feedback`, future favourites separately | Version-checked set/clear, projected state triggers on insert, update and delete. | U, owner-only taste or exclusion. Includes popularity lists. |
| Qualified view, `interaction_events` | Client-qualified accepted insertion or removal. Ignore suppressed duplicates and non-scoring kinds in the trigger. | U for each affected owner per changed statement, plus decay bucket. No global fit. |
| Impressions and recommendation clicks | Verified observation inserts, retention deletes. No online features. | None. No key turnover or model work. |
| Review text | Existing CRUD. No online read. | None. No ranking change. |
| Opt-in, withdrawal and discovery setting | Versioned settings write, ignore passive data on withdrawal, erase separately. Trigger changes with owner. | U and policy version. Reevaluate eligibility. No global fit. |
| Catalog and metadata | Existing ingestion, FK changes and SQL triggers. Preserve ownership fencing. | G for returned data, X for feature changes and refit. Deleting items can additionally cascade U and R. |
| Account deletion/reuse, restore | Delete parent and cascade. Require fresh A on insert. Rotate E before restored service resumes. | Old credentials fail A checks, old keys unreachable. Rebuild after E rotation. Cascaded rating deletes change R. |

**Rules applying to every mutation.** Use PostgreSQL statement-level transition
tables and the existing sorted `rec_preferences` discipline for surviving
old and new owners. Compare the effective projected old/new sets including
kind transitions, not only the statement verb. Reject unsupported owner
moves on new tables. Fire for supported direct SQL and cascade paths.
Protect tracking tables and reject TRUNCATE on new sources. Do not add
application-side increments. No-op updates, empty conflict inserts and
measurement-only batches should not bump U. Multiple real statements in one
transaction may advance U multiple times. Only committed versions matter.
Rollback removes event, feedback and counter changes together.
A media delete must invalidate affected surviving owners. Account deletion
must never recreate missing account rows. Use FK indexes on all cascades.
Test write/delete races and lock ordering with existing rating and log triggers.
Replay after deadlock only with the same logical IDs. Do not assume directly
executed SQL is authenticated by the API. Restrict roles, enforce constraints,
reject mutable receipt times and use a controlled maintenance path for repair.

Trigger changes must precede any reader depending on those fields. Backfill
existing state with writers fenced, verify coverage and enable the new cache
namespace only afterwards. Existing watchlist rows are current input on
first use. No fabricated view history. On rollback disable new readers,
preserve integrity triggers and keep incompatible cache namespaces isolated.
Never return a legacy list ignoring an active hide. Maintain exclusions in a
compatibility route or disable affected recommendations until safe.

**Write pressure.** An impression per impressionable card must not turn
each read into ten invalidations. Only qualified view rows and deliberate
state changes affect U. Batch, deduplicate and enforce quotas before the
hot row. A busy account can serialize on its own counter and churn the cache.
Track aggregate suppression, writes per request, lock waits, bypass rates
and distinct time buckets without user labels. Delete expired scoring rows
in bounded batches and accept conservative U bumps. If pressure is excessive,
evaluate per-owner materialization with an explicit cutoff and version later.
Never throttle by skipping an increment for a change already visible to scoring.
Do not touch the global generation row per view.

### Time, modes and cache identity

| Alternative | Assessment |
|---|---|
| Continuous request-time decay under unchanged v2 | Same key would mean different scores at different times. Reject. |
| Expire at the next boundary alone | Late writes and clock skew can cross the boundary. Useful for retention only. |
| Materialized profiles with refresh jobs | Adds lag, ownership, expiration and vocabulary-version dependencies. Defer. |
| Request-time sparse aggregation at fixed UTC buckets | Recommended. Bounded approximation, reproducible and consistent across workers. |

Use schema v3 and an immutable algorithm/config identifier covering signal
weights, thresholds, candidate limits, time resolution, feature version,
ranking, explanations and experiment variant. A parameter change must not
reuse an old key. Freeze scoring time to T from section 4, never call
a new clock during scoring. Decay moves in steps of at most 15 minutes
of time approximation. This is not a bound on top-K rank changes.
A new write is visible immediately through U, even within a bucket.

**Lookup protocol**

1. Capture one `Published` reference. Enter one dedicated read-only REPEATABLE
   READ transaction. Extend the initial generation statement with database
   time, settings and indexed existence checks for all relevant evidence.
   Resolve A against the authenticated principal, then E, U, G, X and R.
   Avoid a join that multiplies ratings by views. Use the same snapshot for
   any bounded pre-lookup evidence selection needed for mode choice.
2. Choose the policy below before GET. Classify conservatively using presence
   of current ratings, active favourite/negative state, saves or active opted-in
   qualified views. Dismiss-only and log-only users can be genuinely cold
   with exclusions. Do not deduce cold start solely from no ratings.
3. Retain canonical JSON hashing and key-bound payload validation. Every
   cacheable mode includes schema, algorithm/config, E, owner ID, A, U, G,
   R, K, mode, settings and output variant. Include B whenever active temporal
   evidence is consulted, even if a stronger signal later masks it. If time can
   affect eligibility within a bucket, B alone is insufficient. Include the
   next active dismissal expiry (or null) in every affected key, computed
   at the same exact snapshot time used to filter. With U fixed the minimum
   advances on each expiry, including simultaneous expiries. Use explicit nulls for absent dependencies.
4. On miss, read evidence, perform exclusions, score and serialize within
   the same snapshot and captured model state. Validate a complete result.
   Release the database connection before SETEX. Write only with the captured
   key. Keep existing bounded Redis operations and fail-open semantics.
   Exclude delivery proof, per-request identifiers and volatile telemetry
   from the cache. Issue them separately on hits and misses.
5. Keep 300 s default retention. Optionally cap to remaining bucket time,
   skipping late writes. Correctness relies on B, never TTL or a recheck.
   Old in-flight requests may finish with their original revision, epoch,
   generation and bucket. New requests cannot see those rows under newer
   identities. Do not hold model locks during Redis, DB, scoring or encoding.

| Policy mode | Additional required versions | Publication |
|---|---|---|
| Genuine cold popularity | No model or X. Apply all exclusions. No model-driven MMR. | Cacheable even during model startup. |
| Unrated personal content | Desired X and captured content generation, matching E. No CF dependency. R remains for Q. | Cache only a complete personalized list. |
| Rated hybrid | Desired X and R, actual content and CF generations, both current at E. Preserve conservative Phase 6 gate even for weak ratings. | Cache only a complete personalized list. |
| Degraded, no useful evidence after attempted personalization, incomplete retrieval or transient infrastructure error | Mark distinct diagnostic reasons. Never claim genuine cold on model failure. | Bypass writes. Incompatible models bypass reads as well. |

A title losing its last active view by time alone can switch from temporal
content to cold. The cold key is safe only if it contains U and all remaining
dependencies and uses no time-sensitive scoring. Never use a score computed
at the real current second under a bucket key. Use no request-time random
exploration. If variant assignment or locale affects output, include it.
Different processes with matching input versions must compute compatible
rows. Pin preprocessing dependencies, use stable tie-breaks and compare
worker outputs. A lagging process may serve genuine cold popularity but
must bypass incompatible model-dependent entries even if a peer wrote one.
Preserve the two existing independent build slots and bounded retries.
No view-triggered jobs, distributed locks, cache scans or global deletion.

**Required race fixtures.** Freeze database time just before and at a UTC
boundary, including a view in the current bucket, history expiry and a late
SETEX. Assert identical identities inside B for identical inputs and a new
key at B+1 where decay applies. Pause after lookup, then independently commit
a rating, remove a save, insert a view, replace a model, rotate E and reuse
an ID in separate cases. Check the old write can only address its old key.
Exercise rollback, direct SQL, duplicate batches, concurrent owner deletion,
two independent managers, failed initial fit, stale or future models and
Redis loss/recovery. Inspect actual cache outcomes, not response time.

## 8. Offline evaluation before rollout

### Evidence boundaries

The [Phase 6.6 reference](BENCHMARKING.md) used 10,087 initial titles but
only 865 ratings from 24 users on 352 items. Its latency and correctness
results cannot establish taste quality. Current state lacks historical
deletes, impressions and catalog revisions. Do not backdate today's rows
or vocabulary and call it a leakage-free replay. An initial static exercise
is a diagnostic only. `app/benchmarks/offline.py` uses the unchanged
Phase 6 and popularity paths on an isolated in-memory SQLite projection.
Validation uses days [10,20) and test [20,30), rebuilding both models from
strictly earlier catalog, rating and log state across all six synthetic users.
Latest in-window rating ≥7 on a cutoff-eligible title defines binary truth.
Edits replace and deletes remove state. Precision divides by K. Empty truth
makes recall and NDCG undefined. Compare ranked IDs and scores against
`tests/test_offline_baseline.py` goldens. The adapter calls current code.
Preserve revision `cd68b60` as the source comparator and isolate that path
before changing production ranking. These fixtures test reproducibility only. Keep the new path disabled
for ordinary users pending review.

For genuine prospective evidence take permissioned, consistent as-of exports
at explicit cutoffs. Capture versioned catalog projections, ratings, logs,
saves, feedback, settings and eligible events, plus versions, algorithm ID,
clock and observed exposure policy. Retain outcomes only for the permitted
evaluation window. Use export membership or a reliable commit boundary to
avoid treating a pre-cutoff receipt committed later as visible. Explicit
mutations between exports are unknown unless a complete approved change
history exists. Label only observations supported by the chosen source.
Use pseudonymous joins scoped to the evaluation, separate erasure mapping
and no review text, credentials or raw online identifiers in reports.
Limit linked exports to the approved retention horizon and purge affected
subjects before reuse.

### Protocol and metrics

1. Use global chronological boundaries. Example for sufficiently complete
   data is an expanding training prefix, following 14-day validation window
   and untouched subsequent 14-day test window. Require complete follow-up.
   At each prediction cutoff fit IDF, CF means, supports and popularity on
   data visible then. Truncate per-user evidence at that cutoff. Rebuild
   dated catalog availability and metadata. Freeze tuning on validation,
   then refit on the extended prefix for test. Do not split randomly by row.
   For sparse histories report eligibility and censoring, and avoid claiming
   full-window effects when collection or consent starts late.
2. Rank the entire eligible as-of catalog where feasible. Keep seen items,
   unavailable items and exclusions out of both predictions and denominators.
   Primary relevance is a new eligible explicit rating ≥7 observed in the
   horizon. Define the label as the last observed value at window close for
   a newly rated item. Report negatives ≤3 separately. Report subsequent
   favourites, saves and completions as distinct secondary tasks, never
   interchangeable ground truth. Users with no eligible positives do not
   contribute to recall/NDCG. Show their count and list availability.
   Avoid inference from missing labels. Unjudged recommendations contribute
   no observed gain, which biases observed precision downward.
   For a hand-check at K=3, let Y={A,B} and return [B,C,D].
   Precision is 1/3, recall is 1/2 and NDCG is
   1/(1+1/log₂(3)) ≈ 0.613. Adding a different title E to a future catalog
   snapshot must never make E eligible at an earlier cutoff.
3. Compare count/mean popularity and frozen Phase 6 hybrid, then adaptive
   explicit-only, +saves, +qualified views, +deliberate controls, decay off/on,
   long only, short only, pooled versus split, fixed versus adaptive fusion
   on identical inputs, rank fusion and MMR off/on. Hold eligibility and
   K constant for matched comparisons. Report untouched Phase 6 separately
   if new exclusions alter its pool. Use the same time cutoffs and candidates
   for scoring ablations. Report candidate recall before ranking truncation.
   Record version manifests, seeds, tie policy, missing rows and hashes of
   sanitized fixtures.
4. For K=10 and a set Y of future positives, precision is hits/K with empty
   slots counted as zero, recall is hits/|Y|. NDCG is
   `Σ gain(rank)/log2(rank+1)` divided by the ideal top-K sum, ranks from
   one, primary binary gain. Report macro averages per user, short-list
   rate, eligible catalog coverage (distinct returned / union eligible),
   average pairwise 1−cosine on supported pairs for intra-list diversity,
   and novelty in bits `−log2((nᵢ+1)/(Σn+N))` from prefix rating counts.
   Report missing pairs and lists shorter than two. Track negative-hit
   rate, hard exclusion violations, exposure concentration and calibration
   by media, activity, support and metadata completeness. Separate no-history,
   implicit-only, sparse-rating (1–4) and established cohorts.
5. Predeclare a primary paired NDCG@10 comparison, validation search budget,
   practical improvement and tolerable recall/diversity losses before inspecting
   test results. Estimate uncertainty by paired user-level bootstrap, keeping
   each user's entire timeline together. Show sample counts, raw paired deltas
   and sensitivity to single users. With few positives or wide intervals
   report inconclusive and keep the incumbent. Never require a synthetic win.
   Use a small validation grid over bounded weights, caps, half-lives, confidence
   shrinkage and λ. Reject variants violating exclusion, version or privacy
   invariants regardless of metric gains.
6. Compare clicks only against confirmed exposed items with position, surface
   and algorithm strata. A deterministic logging policy has selection bias
   and can have zero support for alternative choices. Never assume known
   propensities, unbiased counterfactual CTR or dislike from silence. Use
   synthetic events for mechanics and adversarial tests only. Consider a
   timestamped MovieLens release for an external movie-only rating comparator
   after checking usage terms and schema. Document rating-scale mapping,
   neutral threshold and available metadata. It cannot validate Reckond's
   browsing signals, cross-media transfer or UI attribution. Online experiments
   remain Phase 9.

## 9. Complexity and resource boundaries

These are design estimates, not new measurements. Let N be catalog rows,
Z nonzeros in X, V vocabulary size, H retrieved observations, L selected
profile rows, ZL their nonzeros, J posting visits, D total sparse intersection
work for CF edges, C union size, M rerank pool, f average row nonzeros,
R total ratings and B batch size (local notation).

| Operation | Estimated cost and bound |
|---|---|
| Insert observations | O(B log events) index work plus FK checks and quota/owner locks. Lock wait is workload-dependent. |
| Recent views | Indexed seek plus O(H) rows, H≤256. Physical work may exceed returned rows under MVCC. |
| Deliberate facts | Indexed membership probes by owner/item. Seed LIMIT alone does not bound the sort. Add owner/priority/item expression indexes or measure and accept explicit per-owner scans. |
| Profiles | O(ZL) accumulation with sparse coefficient multiplication, up to O(V) workspace. Avoid incremental CSR copies per seed. |
| Content retrieval | Approximately O(Z+N log 200) per constant number of sparse matrix-vector passes and bounded heaps. One O(N) vector at a time. |
| Collaborative | O(J+D) plus candidate ordering. Bound seeds and posting visits. Common-rater intersection work may still be large for popular items. |
| Popularity | Current exact GROUP BY visits O(R) rows and can sort O(N log N). LIMIT bounds returned rows only. Consider a versioned R-derived aggregate only after evidence justifies the extra state. |
| Fusion | O(C log C) ordering and O(C) extra scores, C≤350. |
| MMR | Maintain running maximum redundancy. O(K M f) typical sparse work, O(M) extra memory, M≤50. No dense pair matrix. |
| Cache | Fixed-field identity construction O(1) relative to catalog size plus indexed policy reads. Payload validation/serialization scales with bytes and hydrated relationships. |

Before enabling personalization avoid loading all logs, all ratings or
an entire watchlist just to filter K results. Extend `generations.py` with
indexed eligibility queries and use bounded projections in the new route.
Preserve the Phase 6 comparator. Add missing owner/item indexes for logs,
new controls and view predicates after checking actual migration indexes.
Batch feature metadata, ownership and support lookups. Hydrate final results
with `result_loader`. Avoid a genre query per MMR pair, an explanation
query per card and repeated whole-watchlist requests from the UI. Count
SQL statements by stage, rows, posting visits and truncations in fixtures.
Keep synchronous DB/Redis/scoring off the event loop. Cap concurrent scoring
through existing worker boundaries. Longer snapshot lifetimes, extra
popularity aggregates and lower cache reuse are risks to measure later.
Do not raise global model concurrency for these features.

## 10. Incremental implementation and review gates

Paths below are expected touch points, including proposed new modules.
Each step requires a separate review. Build and evaluate off the default
serving path until the final acceptance decision. Capture baseline fixtures
before enabling any observation-dependent logic. Explicit hides, if exposed,
must apply immediately to all routes, including fallback. Otherwise keep
their UI and write endpoints disabled.

### 7.2 — Collection and evaluation foundations

Implemented as described in sections 3 and 8. Gate on private PostgreSQL
migration, concurrent consent and retry tests, unchanged Phase 6 keys and
rankings, frontend visibility tests and chronological goldens. Do not enable
ranking merely because observations exist. Trigger activation, any extra
scoring indexes and cache policy changes must precede online use.

### 7.3 — Effective evidence and implicit feedback

- **Objective and files.** Add `recommendation/evidence.py`, bounded
  projections and eligibility filters in `generations.py` and
  `popularity.py`. Work from 7.2 canonical state and replay fixtures.
  Review a filtered detail-view index before production reads.
- **Math and invariants.** Implement precedence, reversible state, distinct-day
  saturation with decay disabled, hard exclusions and mass ceilings.
  Absence and review text are neutral. Explicit facts dominate same-item views.
- **Tests and gate.** Table-driven conflict, unlike, undo, log deletion,
  repeated views, neutral rating, view cap and out-of-window cases. Property
  tests for finite bounded mass and no excluded item in any fallback.
  Compare explicit-only against added saves and observations offline.
  Require no candidate changes in the disabled production path.
- **Risk.** Weak intent can be mistaken for liking. Inspect effects by medium
  and quantify truncation before increasing weight.

### 7.4 — Temporal semantics and cache safety

- **Objective and files.** Introduce `recommendation/temporal.py`, update
  `request.py`, `cache.py`, generation statement and benchmark cache probes.
  Depend on 7.3 evidence. No new database state expected.
- **Math and invariants.** Use 7-day exponential decay, finite window and
  database-derived 15-minute buckets. Introduce v3 policy and versioned
  output validation before any time-sensitive serving. Every eligible
  payload belongs to its captured snapshot, owner, versions and bucket.
- **Tests and gate.** Frozen times at 0, H, 2H and expiration, invalid times,
  old-key races, cold transitions, opt-out, stale workers, cache corruption,
  failure and recovery. Extend `test_recommendation_cache.py`. Require exact
  key separation for dependency changes, unchanged keys for impressions,
  deterministic replay and identical eligible hit/miss lists.
- **Risk.** Clock skew, synchronized turnover, fewer hits and late writes.
  Compare no decay, several predeclared half-lives and the fixed bucket
  against continuous offline scoring.

### 7.5 — Two sparse profiles

- **Objective and files.** Add `recommendation/profiles.py`, reuse
  `content_engine.py` and the captured lifecycle state. Depend on 7.4 and
  immutable feature coordinates. No migration.
- **Math and invariants.** Signed sparse accumulation, absolute-mass division,
  coherence confidence, capped alpha and cancellation abstention.
  No cached vectors spanning vocabularies.
- **Tests and gate.** Compare to hand calculations on orthogonal, overlapping
  and opposing vectors. Test inactivity, zero rows, no ratings, mixed media,
  missing IDs, long-only, short-only and pooled profiles. Require finite
  scores, correct alpha bounds, immutable previous readers during refit
  and no item-pair materialization.
- **Risk.** Coherence can penalize eclectic users. Compare multi-interest
  coverage and retrieval recall before approving blend constants.

### 7.6 — Adaptive hybrid and eligibility integration

- **Objective and files.** Add `recommendation/ranking.py`, extend
  `collaborative_engine.py` to expose support and seed contributions, and
  integrate `recommender.py`, `request.py`, `popularity.py` and `cache.py`.
  Depend on profiles, exact exclusions and the versioned policy. No
  migration planned. A new global popularity artifact requires separate review.
- **Math and invariants.** Apply shrunk positive edges, bounded evidence,
  confidence-weighted fusion and deterministic ties. Only explicit ratings
  affect collaborative construction. Never score incompatible models.
- **Tests and gate.** Cover every fallback row, the four normalization
  counterexamples, no-neighbor and singleton support, logged top-50 starvation,
  traversal caps, negative-only profiles, tied workers and stale-model bypass.
  Compare Phase 6, adaptive explicit-only, rank fusion and adaptive implicit
  under matched eligibility. Require bounded candidates, stable lists,
  no hidden item, no partial cache writes and reproducible component scores.
- **Risk.** Support may be too sparse, popularity may dominate and exact
  aggregation may extend transaction lifetimes. Keep activation gated.

### 7.7 — Diversity, novelty and faithful reasons

- **Objective and files.** Add `recommendation/diversity.py` and
  `explanations.py`, extend result projections, versioned schemas/cache
  validation and home, profile and card UI. Migrate discovery controls separately from consent.
- **Math and invariants.** Greedy MMR inside a relevance band, optional
  genre overlap, user-selected λ and offline novelty comparison. Preserve
  hard constraints and keep attribution outside cached rows.
- **Tests and gate.** Near-duplicates, unsupported metadata, one-medium users,
  ties, focused mode equivalence, exact reason evidence, cache hits and
  settings changes. Require λ=1 to reproduce the base ordering, every reason
  to be traceable, no private evidence leakage and no forced type quotas.
- **Risk.** Homogeneous metadata, unfair novelty rewards and sensitive
  explanations. Prefer omission where support cannot be established.

### 7.8 — Offline evaluation and end-to-end acceptance

- **Objective and files.** Complete the existing benchmark CLI with offline
  replay/report modules, extend lifecycle, retrieval, operations and two-worker
  integration tests, and update BENCHMARKING.md and the runbook. Reuse private
  services and previously frozen fixtures. No production migration planned.
- **Math and invariants.** Execute section 8 on frozen splits and report
  per-cohort metrics, uncertainty, coverage and missingness. No future
  features, post-cutoff tuning or synthetic quality claims.
- **Tests and gate.** Hand-verify metric and leakage fixtures. Repeat
  observation/refresh/cache races, replay across workers, clean shutdown,
  bounded query/work counters and full regressions. Require zero correctness
  violations, a reproducible manifest, privacy review and the predeclared
  quality gate before activation. Deliver an explicit hold decision if
  evidence is insufficient. Track performance separately from quality.
- **Risk.** Too few users or outcomes for meaningful inference. Continue
  with the incumbent rather than optimizing against test noise. No online
  experiments in this phase.

## 11. Decisions and rejected alternatives

| Choice | Reason to defer the alternative |
|---|---|
| Current facts plus a narrow observation log | Full event sourcing duplicates ratings and reversals, requires ordering and erasure machinery, and risks double counting. |
| One transactional owner counter | Another interaction counter complicates snapshot joins and key construction. Split only with evidence of contention or materially different consistency needs. |
| On-demand profiles in the published vocabulary | Persisting vector coordinates requires refit migration and adds invalidation paths. Dense all-pairs matrices scale quadratically. |
| Coarse fixed scoring time | TTL-only invalidation cannot guarantee the same utility under a given identity. Continuous time in the key largely eliminates reuse. |
| Explicit-only global CF | Treating clicks as ratings changes shared behavior, encourages manipulation and turns routine browsing into rebuild pressure. |
| Evidence-aware fusion and bounded MMR | A learned ranker, hard cross-media quotas or embeddings lack a validated advantage in this dataset. |
| PostgreSQL and existing worker boundaries | No need for an external stream, vector database, distributed training, new scheduler or online experimentation platform. |

## 12. Review decisions, examples and unresolved risk

1. Review visibility thresholds, erasure of exports and backup expiry before rollout.
2. Decide whether persistent negative feedback should downrank similar items.
   Keep dismissal distinct from deliberate negative transfer.
3. Confirm the fallback matrix, truncation budgets and freshness tradeoff.
   Keep deterministic 15-minute scoring buckets and version ranking changes.
4. Define the primary outcome, smallest worthwhile improvement and guardrails
   before examining held-out data. Decide how much additional consented
   history is required to leave the incumbent.

A worked invariant for reviewers: a rating of 2 yields −0.6 regardless of
100 detail retries on that title. Editing it to 9 yields +0.8. Adding
not-interested yields −1 and hard exclusion. Undo restores +0.8. Removing
the rating drops its contribution and CF seed. Any remaining log still
excludes the title and prevents weak browsing from implying enjoyment.
A later model built from older inputs cannot relabel itself as current
during this sequence. Cache eligibility follows the new snapshot immediately,
while CF recovery follows asynchronous publication.

Known Phase 6 ingestion, cache latency and lightweight endpoint exceptions
remain Phase 10 work. No new performance measurements or scoring changes in 7.2.
