# Vendored corpus v2 schema

`corpus_v2.py` + `schema_v2.sql` are the corpus schema v2 module used
by `profile_scrape_store` (via `../corpus_store.py`, the only seam).

Provenance: written for this project (same author, MIT — see the
repository `LICENSE`); no third-party code. Until 2026-12-14 the
canonical copy lived outside this repository in the operator's
workspace (`r42b-profile-live/schema/`), which meant a clean clone
could not run the four `profile_scrape_*` tools and their real-schema
test silently skipped in CI. The copy here is byte-identical to that
external original at vendoring time (md5 `093f3cb0…` / `beecc4cf…`)
and is now the canonical one: edit it here, in this repo, with tests.

`corpus_v2.py` loads `schema_v2.sql` relative to its own location, so
the two files must stay side by side. An operator can still override
the module explicitly with `MAYO_R41_SCHEMA_FILE` /
`MAYO_R41_SCHEMA_DIR` (see `../corpus_store.py`); there is no other
fallback, and a missing in-repo schema fails loud instead of silently
writing a different schema.
