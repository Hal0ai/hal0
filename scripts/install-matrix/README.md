# Probe model evidence

`chat.model` and `hermes.model` in `result.json` identify the responder only
when their `model_source` is `response` (chat) or `run_runtime` (Hermes).
Chat reads the top-level `model` from the SSE frame carrying the first text;
Hermes reads `runtime.model` from the completed run response carrying its reply.
A role-only chat frame, answer text, requested-runtime metadata, nested
metadata, status snapshot or configured model is not responder evidence.
Known hal0 virtual names and the Hermes profile alias are rejected.

Missing, malformed or alias-only evidence becomes JSON `null` and appears
as `unknown` beside the timing in the Markdown report. Reply success and
identity availability are separate facts. In particular, a Hermes run served
through `hal0/agent` still has unknown physical identity when `runtime.model`
contains that alias. This change does not add responder telemetry to Hermes
or hal0's proxy, and a response's model claim is not independently verified.

The contract was checked against the repository's pinned Hermes commit
`caafe5389ae585ef77387a962aee05b1bcf17029`:
[`_served_runtime` and `_drive_run`](https://github.com/NousResearch/hermes-agent/blob/caafe5389ae585ef77387a962aee05b1bcf17029/gateway/platforms/api_server_runs.py)
attach the served agent's provider/model as `runtime`, while top-level `model`
echoes the request. The collector deliberately ignores that top-level field.
It also ignores `runtime.requested.model`, which is separate request metadata.
Full physical identity coverage for alias-backed Hermes runs remains unresolved
in #4350; it needs evidence correlated with the actual backend response.

Memory retain acknowledgements and recall results do not establish an LLM
responder. `memory.write_model` and `memory.read_model` are explicitly null;
the report shows unknown even when the round trip succeeds. Extraction
configuration is not substituted for evidence of a model that answered.

Older results without response provenance also display unknown. Existing
timings, reply flags and memory queue verdicts retain their meaning. These
fields record evidence; they do not select an acceptable model or make an
unknown identity an installation failure.
