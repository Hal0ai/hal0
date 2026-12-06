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
without in silence, so the gate requires each of them for the embedder too:
in the snapshot, or on record as absent upstream (see "Files a model does not
ship" below).

A first design wrote a drop-in with the two variables once a start had been
proven healthy, recorded which files it had proven, and kept that record in
step with the cache through saves, switches, upgrades, crash restarts and
background checks. Five review rounds each found a new way for the stored
decision to drift from the cache: a restart the service manager made on its
own, a save with no network, a cache that moved to a newer revision. The
stored decision was the defect.

## Decision

The engine decides at every start, and nothing is recorded.

- A fixed drop-in for `hindsight-api.service` gives the unit an optional
  environment file in the runtime directory, a start gate as
  `ExecStartPre=`, a stepped restart back-off with no start limit. Its text
  is fixed in the release tree; nothing about it varies per box, and it runs
  no command as root.
- The runtime directory `/run/hal0-hindsight` belongs to root (mode 0755).
  `systemd-tmpfiles` makes it from a fixed `/etc/tmpfiles.d/hal0-hindsight.conf`
  that only root-run steps write, together with the one file in it,
  `offline.env`: empty, mode 0600, owned by the engine's account (`User=hal0`,
  fixed text in the base unit). The account writes only the content of that
  file; it cannot create, replace or link anything in the directory. systemd
  reads the file as root, by path, for each command it spawns
  (`exec_spawn` calls `exec_context_load_environment`, `execute.c` 6002 and
  6407-6444, `load_env_file`), so what root reads is a file the account can
  only fill with text. The drop-in empties the file after each stop
  (`ExecStopPost=`, as the account), so the gate's environment never holds the
  previous start's file, and an offline variable it sees is the unit's own.
  The drop-in runs no command as root: systemd gives every command of the
  unit, `+` ones included, the environment-file variables (`execute.c`
  5322-5330), and those are text the account wrote. The root-run steps that
  set the directory up are the installer, `hal0 update` and
  `sudo hal0 doctor wrappers --fix`, each running fixed text.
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
    online and fetches. The attempt asks for the embedder's `config.json` at
    `main`, always, never at the revision `refs/main` names: after an
    upstream history rewrite the hub has no record of that commit and answers
    404 for it, for ever. On the default endpoint the hub answers with a 2xx
    or 3xx status and an `X-Repo-Commit` header, or with a 404 that carries
    a valid `X-Repo-Commit` (the hub knows the revision; a model whose
    Transformer is under `0_Transformer` has no root `config.json`), or with
    a 401 or 403 that
    carries an `X-Error-Code` header (the hub's reason, `GatedRepo` for a
    gated repository) when the engine would send a token: the gate sees that
    from its environment without reading it (`HF_TOKEN`,
    `HUGGING_FACE_HUB_TOKEN`, or a regular, non-empty token file where the
    library looks, `HF_TOKEN_PATH` or `$HF_HOME/token`, unless
    `HF_HUB_DISABLE_IMPLICIT_TOKEN` is on; lstat only). A 401 or 403 with no
    token visible is not an answer, and the refusal's line says the
    repository needs a token.
  - Not complete, and that attempt fails: it refuses the start with one line
    naming the model and the file. systemd's retry runs the gate again, so
    the engine starts by itself once the network or the file returns.
  - Anything the gate cannot judge (a model left to the engine's default, a
    `.env` in the engine's directory, reranker fallback members, an
    in-process LLM that downloads, a non-hub provider): it starts online, as
    hal0 did before this record. The list is explicit and pinned by a test.
  - Any internal error refuses the start with one line.
- The drop-in's `ExecStartPre=` is a fixed shell guard, not the gate's bare
  command line: `/bin/sh -c 'if [ -f <gate> ]; then exec <python> -I <gate>;
  else : > /run/hal0-hindsight/offline.env; fi'`. When the gate file is absent
  the guard empties the file the gate fills and exits 0, and the engine starts
  online with no check at all (the behaviour before this record), whatever an
  earlier gated start left in that file; a gate that
  is there runs under `exec`, so its exit status passes through. It exists
  because an older `uninstall.sh` removes `/usr/lib/hal0`, and so the gate,
  without knowing the drop-in: a reinstall of an older release would
  otherwise leave a drop-in naming a missing gate, and every engine start
  would fail. Only root can bring about the state (the directory is
  root-only), `hal0 memory status` and the doctor row call it "gate not
  installed" and name `sudo hal0 doctor wrappers --fix`. The line contains no
  `$`, `%` or backslash, which systemd expands in Exec lines, and the script
  is one single-quoted word (`systemd.service`, "Command lines"). `/bin/sh`
  is present on every distribution hal0 supports with systemd 254 or newer
  (Debian and Ubuntu: `dash`, an essential package, which `/bin/sh` is on
  this box; Fedora, Arch, openSUSE: `bash`, through the merged `/usr`).
- The fixed drop-in, the tmpfiles file and the gate are written only by
  root-run steps: the installer, in the block that installs the gate, and on
  update the step that already refreshes the root wrappers
  (`refresh_privileged_wrappers`). The gate is written first, then the
  tmpfiles file with the directory it makes (`systemd-tmpfiles --create`; a
  path there that is not a real directory owned by root with no write for
  others is removed whole first, links inside it unlinked and never
  followed), and the drop-in last, each atomically, so the drop-in never
  names a gate or a directory that is not there. Uninstall removes the
  drop-in first, then the gate, then the tmpfiles file and the directory. The
  service account cannot ask root to write, change or remove any of them:
  there is no wrapper verb for them.
- The gate opens the existing `offline.env` with `O_WRONLY|O_NOFOLLOW` and no
  `O_CREAT`, checks with `fstat` that it is a regular file owned by its own
  uid with a link count of 1, and that the directory is root's with no write
  for others, then empties it and writes into it. A missing, linked,
  non-regular, foreign-owned or multiply-linked file, or a directory that is
  not root's, refuses the start with one line naming
  `sudo hal0 doctor wrappers --fix`.
- `sudo hal0 memory offline-check`, `hal0 memory status` and the doctor's
  memory row only report what the next start would do and why. When the
  engine is running and the snapshot `refs/main` names is incomplete right
  now, they say so loudly, by role. For the embedder: vectors written now may
  not match the stored ones. For the reranker: the model's files are not all
  in the cache, so if the engine loaded it without them, search results may be
  ordered differently (the engine loads the reranker once, at its start,
  `engine/cross_encoder.py` `initialize`, so a running engine keeps what it
  loaded; a start without the weights or the tokenizer fails, and one without
  the optional files loads on defaults); the vectors are not at risk. Both
  say the engine should be restarted once the network is back.

Starting offline is a correctness guard, not a security boundary: the gate
runs as the engine's own account and writes a file that account owns. What
root reads is bounded by the arrangement above: root owns the directory, the
account writes only the content of one file in it, and the root-run steps are
fixed text. The text the gate prints is escaped (controls, Unicode format
characters, line and paragraph separators) and the reason is cut at 300
characters.

### Files a model does not ship

Some embedders ship no `config_sentence_transformers.json` (read from the hub
on 2026-11-29: `intfloat/e5-small-v2` at
`ffb93f3bd4047442299a41ebb6fa998a38507c52` and `thenlper/gte-small` at
`17e1f347d17fe144873b1201da91788898c639cd` list `modules.json`,
`sentence_bert_config.json` and `1_Pooling/config.json` but not that file;
`intfloat/multilingual-e5-small` is the same shape, from the same reader).
Required unconditionally, their snapshot is never complete: online on every
start while a network is there, refused for ever without one. The gate
therefore takes huggingface_hub's own record of "the hub said this file does
not exist at this commit": an empty file at
`<repo cache>/.no_exist/<commit>/<file>`, for the optional
sentence-transformers files only, and for nothing else:

- `config_sentence_transformers.json`, and `sentence_bert_config.json` (in
  the Transformer module's directory), each in the snapshot or marked; and
  `tokenizer_config.json` for both models, which carries `model_max_length`
  (transformers 5.22.1 and 5.24.1, `tokenization_utils_base.py` 1057 and
  1066: without it the tokenizer's maximum is `VERY_LARGE_INTEGER` and
  truncation to it stops, 2415-2424 and 2424-2430). `special_tokens_map.json`
  is not required: it is read only when the config has no
  `added_tokens_decoder` (1892 and 1901), the special tokens' behaviour is in
  `tokenizer.json`, and a missing pad token raises (2429 and 2438);
- `modules.json` only when the model has none at all: a `modules.json` that
  is there is read and every module it lists is checked, marker or not;
- never weights, `config.json`, the tokenizer, a module directory or any
  file `modules.json` lists, and never an entry that exists but is broken (a
  link out of the snapshot, a gone blob); a file absent with no marker is
  incomplete, as before.

The marker is read with lstat only, because the cache belongs to the
engine's account: an empty regular file at exactly that path counts; a link
at any step, a FIFO, a directory or a file with content does not. A
Transformer kept under `0_Transformer` (older saves) is a module like the
others: `modules.json` names its path and its `config.json`, weights,
tokenizer and `sentence_bert_config.json` are checked there rather than at
the root.

Verified against the versions the engine's pin installs
(`HINDSIGHT_API_PIN` 1.2.3 is `hindsight-api-slim[all]==1.2.3`, which asks
for `sentence-transformers>=6.2.0`, `transformers>=5.22.1` and
`huggingface-hub>=0.20.0`, and no upper bound; `sentence-transformers` 6.2.0
and later need `huggingface-hub>=1.3.0`, `transformers` 5.22.1 and later
`>=1.31.0`; read at `huggingface_hub` 2.5.0, the newest, and 1.31.0, the
oldest those allow, and `sentence-transformers` 6.3.0 and 6.2.0):

- the library writes the marker: `file_download.py` 1786-1795 (v2.5.0;
  1736-1745 in v1.31.0), `except RemoteEntryNotFoundError`: when the hub
  answered 404 and sent `X-Repo-Commit`, `Path(storage_folder) / ".no_exist"
  / commit_hash / relative_filename` is created with `.touch()`;
- offline, the library does not read the marker for these files.
  `hf_hub_download` offline ends in `LocalEntryNotFoundError`
  (`utils/_http.py` 294 raises `OfflineModeIsEnabled`; `file_download.py`
  1841 catches it; `_raise_on_head_call_error` 1977-1981 raises), and
  `try_to_load_from_cache`, the one reader of `.no_exist` (1538-1617), is not
  on this path. What makes the load identical is what sentence-transformers
  does with that error: `util/file_io.py` `load_file_path` (161-222, same in
  6.2.0) turns `EntryNotFoundError` (the hub's 404, what an online load of a
  file the model does not ship gets) and `LocalEntryNotFoundError` (offline)
  into the same `None`, and `base/model.py` then goes on without the file:
  `config_sentence_transformers.json` skipped (1326), `modules.json` absent
  means the default modules (1240-1243), and the Transformer's
  `sentence_bert_config.json` is looked up under that name and six legacy
  ones (`base/modules/transformer.py` 2774-2787), each absent one `None`.
  So an offline start without a file the hub does not have loads exactly
  what an online start loads, on the defaults the model's authors intend.
  That is the correct result, not the silent-wrong one: the silent-wrong case
  is a file the hub has and the cache lost, and there the marker is absent
  (a file in the cache and a 404 at the same commit are mutually exclusive),
  so the gate calls the snapshot incomplete. The marker is the gate's
  evidence that the hub, not the cache, lacks the file; the library need not
  read it for the load to match.

The gate does not look for the six legacy configuration names of the
Transformer: a model that ships its configuration only under one of them
(`sentence_roberta_config.json` and the like) and then loses that file passes
if `sentence_bert_config.json` is marked. None of the engine's models ship
that way.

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
  - the gate judges presence and markers, not contents. A mirror that answers
    404 with the commit header for a file it does have leaves a lasting
    marker for it; the load then equals what the engine loaded online from
    that mirror;
  - a gated or private repository: a present but wrong token is inside the
    residual window above (the hub answers the gate, the fetch then fails
    for the engine), because the gate knows a token is there, not that the
    hub accepts it;
  - when the gate file is absent the engine starts online with no check at
    all (main's behaviour); only root can cause that state;
  - a box that stays offline with an incomplete snapshot keeps retrying at
    the back-off's ceiling; memory is on the volatile fallback until then,
    as before. systemd v254 counts the retries (`n_restarts`,
    `service.c` 2525-2526) and the delay of the next one is the step
    position's (`service_restart_usec_next`, 284-320: after
    `RestartSteps=` retries, `RestartMaxDelaySec=`). The count is reset when
    the service ends with no restart pending (2020-2022, then at the next
    start, 2745-2747) and by `reset-failed` (4786-4793), not by a manual
    `start` (while a retry is pending it returns `EAGAIN` and the timer
    decides, 2712-2717) and, read from the source and not run, not by a manual
    `restart` that arrives during the wait (`service_stop` 2776-2780 gives up
    the pending restart without flushing the count). So after about ten
    refused starts, and equally after about ten crashes of the engine on a box
    with a network, every automatic retry waits the ceiling until a stop or
    `systemctl reset-failed`, and a
    `restart` by hand gives one immediate attempt after which the waits are
    still at the ceiling; `sudo systemctl reset-failed hindsight-api` first
    starts the back-off over. The count also stays while the engine runs
    (`service.c` 2523-2526: kept as long as the unit is not fully stopped), so a
    crash long after an outage waits the ceiling too, until a stop or
    `reset-failed`.
- A refused start during an embedder switch is retried inside the switch's
  own health wait: `systemctl restart` fails at the first refusal (the start
  job finishes as failed, `unit.c` 2635-2651, `service.c` 2005-2012), so
  `reload_and_restart_hindsight` asks systemd for the unit's state and, when
  it is activating in `auto-restart`, counts the restart as made.
- The first `hal0 update` from a release without this code does not install
  the gate or the drop-in: that update runs the older release's wrapper
  refresh. The engine keeps starting online as before; they arrive with the
  next update, an installer re-run, or `sudo hal0 doctor wrappers --fix`.
  The note saying so is logged by the incoming release's child process,
  while the summary at the end of the update is made by the outgoing one,
  which scans the child's output for the events it knows: so that first
  update records the note in the journal only, `hal0 memory status` names the
  command afterwards, and the summary of a later update, whose outgoing
  release knows the events, names it for as long as the gate or its drop-in
  is still not installed. The drop-in is written
  only on systemd 254 or newer, whose stepped restart back-off it relies on;
  an older systemd keeps starting online.
- An operator who sets `HF_HUB_OFFLINE=1` in the unit gets what they asked
  for on a complete snapshot: the engine starts offline. On an incomplete
  one the start is refused with one line saying the unit forces offline;
  the gate's own file can never be mistaken for that setting, because the file
  is emptied after every stop.
- Every start reads the cache metadata once; no model file is opened.
