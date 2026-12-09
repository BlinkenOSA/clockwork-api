# clockwork_api
API for the Clockwork Archival Management System @ Blinken OSA

## Registering webarchive access copies

Send `POST /v1/workflow/digital_object/upsert/access/webarchive/<archival_reference_code>`
with a JSON body containing the webarchive URL:

```json
{"url": "https://web.archive.org/web/20260101000000/https://example.org/"}
```

Use the finding aid's full Archival Reference Number, such as
`HU OSA 306-1-1:1/1` (URL-encode spaces as `%20`). Folder and item references
are supported. The endpoint requires the same Bearer or session authentication
and `Api` group membership as the other workflow upsert endpoints.

The URL is stored in `DigitalVersion.filename` as an online access copy linked
to the finding aid, and catalog indexing is queued. Repeating the same reference
and URL updates the existing entry; a different URL adds another access copy.
HTTP(S) URLs up to the filename field's 200-character limit are accepted.

A successful request returns HTTP 200 with `digital_version_id`, `action`
(`created` or `updated`), `identifier`, and `filename`. Invalid or missing URLs
return HTTP 400; unknown finding aid references return HTTP 404.
The finding aid must already exist. The endpoint never creates a
`FindingAidsEntity`; an unknown reference creates no digital version either.

## Container barcode generation

Run `python manage.py migrate` before deploying the barcode generation UI.
Authenticated clients reserve a barcode with `POST /v1/container/barcode/reserve/`.
The response contains `barcode`, `barcode_reservation_token`, and
`barcode_reservation_expires_at` (an ISO timestamp with a timezone). Submit the barcode and token when
creating or updating the container. The token is write-only and belongs to the
requesting user. Existing assigned barcodes can still be edited without a token.

Generation starts at `HU_OSA_00000001`, skips occupied values, and advances through
the lowest available range instead of using the highest imported barcode. A
transaction locks the sequence row so concurrent requests receive different
values. Manual API assignments use the same lock and cannot take reserved values.
Unsaved reservations expire exactly one minute after creation. Passing the current
`barcode_reservation_token` to the reserve endpoint returns the same live
reservation without extending its expiry. Expired unsaved values are recycled on
the next allocation, so no scheduled cleanup job is required. Expired tokens cannot
save a barcode; clients must generate again. Saved barcodes do not expire, and
claimed reservation history is retained. Production requires row-level locking (MySQL's
InnoDB, as used by this project); SQLite cannot provide this concurrency guarantee.

[![Build Status](https://www.travis-ci.org/BlinkenOSA/clockwork_api.svg?branch=development)](https://www.travis-ci.org/BlinkenOSA/clockwork_api)

## Finding aids Meilisearch indexing

`FindingAidsMeilisearchIndexer` accepts `target="ams"` (the default) or
`target="catalog"`. Configure the destinations in Django settings, for example
in `clockwork_api/settings_components/local.py`:

```python
MEILISEARCH_URL = "http://localhost:7700"
MEILISEARCH_AMS_API_KEY = "<ams indexing key>"
MEILISEARCH_AMS_INDEX = "ams"
MEILISEARCH_CATALOG_API_KEY = "<catalog indexing key>"
MEILISEARCH_CATALOG_INDEX = "catalog"
```

Finding aids and ISAD indexing for AMS, along with dashboard search, use
`MEILISEARCH_AMS_API_KEY` and `MEILISEARCH_AMS_INDEX`. Dashboard search also
retains its legacy `MEILISEARCH_DASHBOARD_SEARCH_INDEX` fallback. Catalog
indexing requires both catalog settings.

```python
FindingAidsMeilisearchIndexer(finding_aids_entity_id, target="catalog").index()
```

The index and removal Celery tasks also accept `target`. Automatic updates from
finding aids signals use the default AMS target. To run a catalog test reindex:

```shell
python manage.py index_finding_aids_entities_meilisearch --target catalog --fonds 300 --subfonds 1 --series 1
```

Use `--target ams` for dashboard indexing.

## Semantic Solr indexing

Configure the semantic destination separately from the existing catalog in
`clockwork_api/settings_components/local.py`:

```python
import os

SEMANTIC_SOLR_URL = "https://solr10.archivum.org/solr/catalog"
SEMANTIC_SOLR_USERNAME = os.environ.get("SEMANTIC_SOLR_USERNAME", "")
SEMANTIC_SOLR_PASSWORD = os.environ.get("SEMANTIC_SOLR_PASSWORD", "")
```

Both semantic indexers and `index_semantic_catalog_slice` use these settings.
If a semantic credential setting is absent, its corresponding `SOLR_USERNAME`
or `SOLR_PASSWORD` setting is used. If `SEMANTIC_SOLR_URL` is absent, direct
indexers build the URL from `SOLR_URL` and `SOLR_CORE_CATALOG_NEW`; the command
retains its default of `http://localhost:8983/solr/catalog`. Set both semantic
credentials to empty strings for an unauthenticated local instance; a partial
credential pair is rejected.

Choose the indexing scope by supplying a fonds, an optional subfonds and series,
or `--all` for the entire catalog. The command includes ISAD(G) records and
finding aids for every matching archival unit, retaining each series' own
semantic context. Unpublished records and finding aids templates are skipped.

The semantic text includes `TYPE` and `ARCHIVAL REFERENCE CODE` sections before
the title, description, subjects, and hierarchy. ISAD(G) types identify fonds,
subfonds, or series descriptions. Finding aids identify their folder/item level
and primary type, for example `Finding aid folder (Still Image)`. Reference codes
come from each record's own archival reference, including container and
folder/item details for finding aids. These sections appear in `--dry-run` output
and are sent to the embedding service. Existing vectors use the new text only
after the records are reindexed.

```shell
python manage.py index_semantic_catalog_slice --fonds 300
python manage.py index_semantic_catalog_slice --fonds 300 --subfonds 1
python manage.py index_semantic_catalog_slice --fonds 300 --subfonds 1 --series 1
python manage.py index_semantic_catalog_slice --all
```

Archival units are processed in ascending `fonds`, `subfonds`, `series` order.
To restart a full index from a particular fonds after a failure, add
`--from-fonds` to `--all`:

```shell
python manage.py index_semantic_catalog_slice --all --from-fonds 300
```

This reindexes the entire fonds 300 and all fonds with higher numbers, skipping
lower-numbered fonds. The starting number is inclusive and does not have to
exist. `--from-fonds` requires `--all`.

To resume more precisely, use a series reference code and optionally a container
number. Quote the reference code because it contains spaces:

```shell
python manage.py index_semantic_catalog_slice --all \
  --from-series "HU OSA 300-1-2" --from-container 25
```

This starts at series `HU OSA 300-1-2`, reindexes its ISAD(G) record, and indexes
finding aids in container 25 and higher. It then continues through all later
series and archival units in numeric hierarchy order, indexing **all** their
containers. Both starting points are inclusive. In the starting series, records
without a container are skipped when `--from-container` is supplied. Finding
aids are ordered by container number, folder number, sequence number, and ID.

`--from-series` requires `--all` and an existing series in the selected scope.
It can be combined with `--from-fonds` if that scope includes the starting
series. `--from-container` requires a starting series or an exact series scope:

```shell
python manage.py index_semantic_catalog_slice --fonds 300 --subfonds 1 --series 2 \
  --from-container 25
```

The second command stops at the end of that series. Container numbers must be
nonnegative; the number need not exist, and higher containers are still indexed.

`--series` requires `--subfonds`. `--all` cannot be combined with hierarchy
filters. Add `--dry-run` to preview semantic text without writing to Solr or
calling the embedding service.

The command also accepts per-run overrides:

```shell
python manage.py index_semantic_catalog_slice \
  --fonds 300 --subfonds 1 --series 1 \
  --solr-url https://solr10.archivum.org/solr/catalog \
  --solr-username solradmin --solr-password '<password>'
```

Prefer the environment-backed settings above to keep the password out of
shell history and process arguments. With those configured, omit the two
credential flags. The embedding service does not receive Solr credentials.

Solr updates and the final commit use a dedicated 60-second timeout, independent
of the application's `REQUESTS_TIMEOUT`. Timeouts, connection failures, and HTTP
408, 429, 500, 502, 503, or 504 responses are retried up to five times, with
exponential delays starting at one second and capped at 30 seconds. Each retry
is logged to stderr with the document ID (or commit). The same document and
embedding are reused, so retries replace the same Solr ID without generating
another embedding. Other HTTP errors fail immediately; exhausting retries stops
the command with the failed document ID or commit in the error.

Override these defaults with `SEMANTIC_SOLR_TIMEOUT` and
`SEMANTIC_SOLR_MAX_RETRIES` in the environment or Django settings, or per run:

```shell
python manage.py index_semantic_catalog_slice --all \
  --solr-timeout 120 --solr-max-retries 8
```

The timeout must be positive. Set `--solr-max-retries 0` to disable retries.

### Embedding service URL and authentication

Clockwork reads these environment variables for `index_semantic_catalog_slice`.
Set them in the Clockwork process environment, for example in your deployment's
environment file:

```text
SEMANTIC_EMBEDDING_BASE_URL=https://embedder.example.org
SEMANTIC_EMBEDDING_USERNAME=tester
SEMANTIC_EMBEDDING_PASSWORD=your-password
```

These defaults are defined in `settings_components/production.py` and can also
be overridden with the same names in Django's `settings_components/local.py`.
The URL is the service base URL, without `/embed`. A proxy subpath is supported:
`https://example.org/embedder/` sends requests to
`https://example.org/embedder/embed`. Without configuration, the existing
`http://localhost:8000` base URL remains the default.

Both credentials are optional; leave both empty for an unauthenticated
embedder. These credentials authenticate to the Apache-protected embedder
and are separate from `SEMANTIC_SOLR_USERNAME` / `SEMANTIC_SOLR_PASSWORD`.
A partial credential pair is rejected before records are loaded or indexed.

The command accepts per-run overrides:

```shell
python manage.py index_semantic_catalog_slice \
  --fonds 300 --subfonds 1 --series 1 \
  --embedding-base-url https://example.org/embedder \
  --embedding-username tester --embedding-password '<password>'
```

Prefer the environment-backed settings to keep the password out of process
arguments and shell history. To override configured authentication for a local
run, pass both `--embedding-username '' --embedding-password ''`. Existing
`--embedding-timeout` / `SEMANTIC_EMBEDDING_TIMEOUT` settings still apply.

Embedding requests retry HTTP 408, 429, 500, 502, 503, and 504 responses, timeouts,
and connection failures up to five times by default, waiting 60 seconds before
each retry. Indexing waits on the same record and sends it to Solr only after an
embedding succeeds. Each retry is logged to stderr with the document ID, error,
retry number, and wait time. Other HTTP errors (including authentication errors)
fail immediately; invalid responses are not retried. If all attempts fail, the
command stops with an error identifying the document rather than skipping it.

For a two-minute pause and more retries, use:

```shell
python manage.py index_semantic_catalog_slice --all --from-fonds 300 \
  --embedding-max-retries 10 --embedding-retry-delay 120
```

Defaults can also be set with `SEMANTIC_EMBEDDING_MAX_RETRIES` and
`SEMANTIC_EMBEDDING_RETRY_DELAY` in the environment or Django settings. Retry
counts must be nonnegative; delays must be positive seconds. Use
`--embedding-max-retries 0` to disable embedding retries. Embedding retry settings
are independent of the Solr retry settings.

### Direct Solr indexer overrides

Direct indexer use supports the same overrides:

```python
FindingAidsSemanticIndexer(
    finding_aids_entity_id,
    solr_url="https://solr10.archivum.org/solr/catalog",
    solr_username="solradmin",
    solr_password=password,
).index()
```

`ISADSemanticIndexer` accepts the same keyword arguments. The selected
credentials apply to indexing, commits, and deletes.

LCSH endpoint tests mock Library of Congress responses so normal test runs do not
depend on that service. To run the separate live checks explicitly:

```sh
RUN_LCSH_LIVE_TESTS=1 python manage.py test authority.tests.test_lcsh_live
```

These checks require network access and may fail if LoC is unavailable or blocks
the runner. Upstream HTTP failures and request errors are logged by
`authority.views.lcsh_views` at warning level.
