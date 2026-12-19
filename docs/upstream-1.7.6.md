# Pixiv Reborn 1.7.6 compatibility map

This fork maintains its own release sequence. The comparison is between
`RhoninSeiei/astrbot_plugin_pixiv_reborn` at `f2f0d8e` and
[vmoranv-reborn v1.7.6](https://github.com/vmoranv-reborn/astrbot_plugin_pixiv_reborn/releases/tag/v1.7.6)
at `8fabff53d7e246fdce41259e8c5960701cffbe8a`. The shared ancestor is
`8a5536555c092af84590a83afa25ac061b916956`. This is a functional comparison,
not a merge of the two histories (32 upstream and 50 fork-only commits).

| Upstream | Disposition in 1.8.1 |
| --- | --- |
| 3fae191e0 | Already covered: valid JSON schema, including AI detection. |
| b7d238c6e | Merge #41; same schema check. |
| 50a33100e | Already group artist lookups; retain ordered per-chat cursors instead of unbounded fan-out. |
| 010126fed | Merge #43; same aggregation coverage. |
| 122df5a42 | Keep explicit artwork and artist URL commands, not ambient interception of group links. |
| 12423b841 | Merge #46; same explicit URL scope. |
| 367190510 | Already offload both on-demand and periodic authentication. |
| 33f435e9b | Merge #50; same nonblocking authentication. |
| 24e37954f | Batch Fanbox acquisition out of scope; keep existing single-post and browsing entry points. |
| a5437d84c | Batch-specific HTTP errors out of scope; per-post errors keep existing generic responses. |
| 2dd279029 | Do not introduce a second Fanbox host or change request routing. |
| 22eae0eee | No alternate HTTP backend or new authentication surface. |
| c31ae9a07 | Batch resume, progress and forced downloads out of scope. |
| 802c8bafd | No multipart archive delivery; adopt bounded temporary media cleanup independently. |
| 116698e65 | Merge #51; no batch command or new dependencies. |
| 57435602d | Adopt server expiry minus safety margin, capped by the existing reuse window. Preserve serialized retries and cooldown. |
| 76ef21bc3 | Apply bounded streaming and off-loop processing to existing image and animation paths; no archive sender. |
| fe75cbed7 | Merge #47; see expiry and concurrency tests. |
| b266f2496 | Merge #52; apply resource limits to current media transport only. |
| bbe7c86ef | Apply size preflight, streamed byte accounting and cancellation cleanup; no multipart packing. |
| d5909e929 | Batch paths do not exist; use generated private media paths and expected numbered frames only. |
| 951475239 | Test isolation retained; expiry tests use synthetic response fields only. |
| 21f859e94 | Upstream version marker only; do not replace this fork's metadata. |
| 875a24fa4 | Defer PDF backend and shared dependency changes to a separate dependency migration; no runtime installs. |
| 3edc6952f | Keep stable module names; extract shared bounded candidate-history reads in utils/history.py. |
| 5c3f65620 | Formatting of the unimported batch implementation; no equivalent changes. |
| ce7d5095b | Keep existing command guards, native tools, receipts, scheduler lifecycle and per-attempt delivery safeguards. |
| 6a181f879 | Do not remove tests. Add cancellation, paging, retention and media probes. |
| a09da0dba | Retain utils imports and persisted data locations; no storage migration. |
| 03281a645 | Update usage and limits for supported paths only; keep existing configuration keys. |
| e5aefc13c | Merge #54; keep the compatible entry points above. |
| 8fabff53d | Upstream stable marker only; retain the independent 1.8.x line. |

Keep the existing delivery, subscription, sent-history and image-receipt databases
in place on both upgrade and rollback. No new credentials, automatic sends, schema
conversions or additional runtime packages are required.
