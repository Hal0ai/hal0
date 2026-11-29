# 0067. The memory engine decides at every start whether to run offline

## Status

Accepted

## Context

After a restart with no working DNS, `hindsight-api` kept retrying
`huggingface.co` for an embedder it already had on disk, and memory ran on
the volatile fallback (#4003). The Hugging Face libraries the engine uses
honour `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`: with them set, the
engine loads what is in its cache and never asks the hub.

Setting those two variables is only safe while the cache really holds every
file the engine will load. If `modules.json` is missing from a
sentence-transformers snapshot, the library does not fail: it builds a model
with mean pooling and no normalisation. For `hindsight-ai/hs-embed-1`, the
embedder hal0 configures, that happens to give the same vectors (its own
pipeline is a Transformer with mean pooling and no Normalize, and its
sequence lengths agree). For `BAAI/bge-small-en-v1.5`, the engine's own
default and a model a box can be switched to, it does not (CLS pooling and
Normalize): every vector written in that state silently differs from the
stored ones and stays wrong after the file comes back. Both embedders also
ship `sentence_bert_config.json` and `config_sentence_transformers.json`
(the hub's file lists at `main`, 2026-11-29: `hindsight-ai/hs-embed-1` at
`241c31fa81801ed1fedc5370a008b89d8ccba025`, `BAAI/bge-small-en-v1.5` at
`5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`), which the library also does
without in silence, so the gate requires them for the embedder too.

A first design wrote a drop-in with the two variables once a start had been
proven healthy, recorded which files it had proven, and kept that record in
step with the cache through saves, switches, upgrades, crash restarts and
background checks. Five review rounds each found a new way for the stored
decision to drift from the cache: a restart the service manager made on its
own, a save with no network, a cache that moved to a newer revision. The
stored decision was the defect.

## Decision

The engine decides at every start, and nothing is recorded.

- A fixed drop-in for `hindsight-api.service` gives the unit a runtime
  directory, an optional environment file inside it, a start gate as
  `ExecStartPre=`, a stepped restart back-off with no start limit. Its text
  is fixed in the release tree; nothing about it varies per box. The
  runtime directory is not preserved across restarts: systemd removes it
  whenever the service stops, an automatic restart included, so the gate's
  environment never holds the previous start's file, and an offline
  variable it sees is the unit's own.
- The start gate is a standard-library script run by the engine's own
  interpreter with `-I`. On every start it reads, from its own environment
  (the unit's), which models the engine will load and where their cache is;
  resolves each model's snapshot through `refs/main` exactly as the hub
  library will when offline; and checks the snapshot is complete. For the
  embedder that includes `modules.json` and every module directory it lists,
  with its configuration.
  - Complete: it writes the two offline variables to the runtime environment
    file and exits 0; the engine starts offline.
  - Not complete, and one bounded attempt to the endpoint the engine would
    use answers: it writes an empty file and exits 0; the engine starts
    online and fetches.
  - Not complete, and that attempt fails: it refuses the start with one line
    naming the model and the file. systemd's retry runs the gate again, so
    the engine starts by itself once the network or the file returns.
  - Anything the gate cannot judge (a model left to the engine's default, a
    `.env` in the engine's directory, reranker fallback members, an
    in-process LLM that downloads, a non-hub provider): it starts online, as
    hal0 did before this record. The list is explicit and pinned by a test.
  - Any internal error refuses the start with one line.
- The fixed drop-in and the gate are written only by root-run steps: the
  installer, in the block that installs the gate, and on update the step that
  already refreshes the root wrappers (`refresh_privileged_wrappers`). The
  gate is written first and the drop-in second, both atomically, so the
  drop-in never names a gate that is not there. Uninstall removes the drop-in
  first and the gate second. The service account cannot ask root to write,
  change or remove either: there is no wrapper verb for them.
- `sudo hal0 memory offline-check`, `hal0 memory status` and the doctor's
  memory row only report what the next start would do and why. When the
  engine is running and the snapshot `refs/main` names is incomplete right
  now, they say so loudly: vectors written now may not match the stored
  ones, and the engine should be restarted once the network is back.

Starting offline is a correctness guard, not a security boundary: the gate
runs as the engine's own account and writes a file that account owns.

## Consequences

- The engine cannot start offline on an incomplete snapshot, by any route,
  including starts hal0 does not make. Model switches and engine upgrades
  need no special handling: a new model's snapshot is incomplete until it is
  fetched, so the next start goes online for it by the same rule.
- Limits, stated where a person reads them:
  - the network answers at the gate and fails during the fetch that follows:
    the engine starts online and the library can still fall back as above;
    this is the behaviour before this record, narrowed to that window, and
    the status row names it when it happens;
  - the same window by another door: a custom `HF_ENDPOINT` mirror counts as
    answering with any 2xx or 3xx, so one behind a captive portal that
    answers that way starts the engine online (the default endpoint must
    also send the hub's `X-Repo-Commit` header);
  - the gate checks that files are present and linked as the hub cache links
    them, not their contents; a blob truncated in place passes;
  - a configuration on the cannot-tell list behaves as before this record;
  - a box that stays offline with an incomplete snapshot keeps retrying at
    the back-off's ceiling; memory is on the volatile fallback until then,
    as before.
- The first `hal0 update` from a release without this code does not install
  the gate or the drop-in: that update runs the older release's wrapper
  refresh. The engine keeps starting online as before; they arrive with the
  next update, an installer re-run, or `sudo hal0 doctor wrappers --fix`,
  which the update's summary and the status row name. The drop-in is written
  only on systemd 254 or newer, whose stepped restart back-off it relies on;
  an older systemd keeps starting online.
- An operator who sets `HF_HUB_OFFLINE=1` in the unit gets what they asked
  for on a complete snapshot: the engine starts offline. On an incomplete
  one the start is refused with one line saying the unit forces offline;
  the gate's own file can never be mistaken for that setting, because the
  runtime directory is not preserved.
- Every start reads the cache metadata once; no model file is opened.
