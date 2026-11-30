// hal0 dashboard — Model interactive surface
//
// Add by HF coords modal · Delete confirm · "Used by" slot panel ·
// "On disk" panel · DownloadRow (live SSE).
//
// #2105: the pre-drawer `RecipeEditorModal` lived here and was removed.
// Nothing rendered it — models.jsx mounts `ModelDrawer` (model-drawer.jsx)
// instead — and it carried an `n_gpu_layers` input for a field the registry
// no longer stores (NGL is slot-owned, spec-hw-slot-ownership §2).
//
// Phase B2 wireup (#220 brief): every modal now drives off real
// hooks — `useModelInspect` populates the variant list, `usePullJob`
// owns the pull lifecycle, and `useModelDelete` returns the cascade
// affected_slots straight from the backend. The old HAL0_DATA fallbacks
// live on only as cosmetic fixtures (host RAM, /var disk hint).

import { copyTextToClipboard } from "@/lib/clipboard";
import { useModels, useModelInspect, useInspectDraft, useModelDelete, usePullJob, useScanPreview, useAddModelFromPath, fmtBytes, fmtSpeed, fmtEta, pullFileLabel } from '@/api/hooks/useModels'
import { isDrafterRow, drafterNote } from '@/dash/scan-rows.js'
import { useSystemInfo } from '@/api/hooks/useRuntimes'
import { draftKey, mergeDrafts, draftSourceLine, draftVerdict, draftKindNeeded, missingRunnerNote } from '@/dash/draft-pick.js'
import { useSlots } from '@/api/hooks/useSlots'
import { useSettings } from '@/api/hooks/useSettings'
import { useChatTemplates } from '@/api/hooks/useChatTemplates'
import { slotEditHash } from './slots-route'

const { useState: useStateMM, useEffect: useEffectMM, useMemo: useMemoMM } = React;

// ─── Add model by HF coords ─────────────────────────────────────
function AddByHfModal({ open, onClose, initialRepo = "" }) {
  // ``initialRepo`` lets the dashboard's HF-search panel prefill the
  // coord when the user clicks "Add" on a search result (issue #311).
  // The reset effect below still wins on close, so the modal opens
  // clean on the next invocation.
  const [repo, setRepo] = useStateMM("");
  const [variant, setVariant] = useStateMM(null);
  const [name, setName] = useStateMM("");
  // No user-editable capability vocabulary on this modal any more (#2193) —
  // the pull's `labels` are derived from this one choice: a projector
  // selected here means `["chat","vision"]`, otherwise `["chat"]`.
  const [mmproj, setMmproj] = useStateMM("");
  // Optional chat-template pin, applied at pull time (WS-6). "auto" = use the
  // GGUF-embedded template — the common case, so it's the default.
  const [chatTemplate, setChatTemplate] = useStateMM("auto");
  // Speculative-decoding drafter (ADR-0031 §5): the chosen candidate's key
  // ("<repo>::<file>", "" = None) and an optional pasted drafter repo.
  const [draftSel, setDraftSel] = useStateMM("");
  const [draftRepo, setDraftRepo] = useStateMM("");

  const inspect = useModelInspect();
  const draftLookup = useModelInspect();
  const draftCheck = useInspectDraft();
  const sysInfo = useSystemInfo();
  const pullJob = usePullJob();
  // Chat-template catalogue — gated on `open` like the Recipe editor so the
  // request only fires while the modal is visible.
  const templates = useChatTemplates(open);

  useEffectMM(() => {
    if (open) {
      setRepo(initialRepo || "");
      setVariant(null);
      setName("");
      setMmproj("");
      setChatTemplate("auto");
      setDraftSel("");
      setDraftRepo("");
      draftLookup.reset();
      draftCheck.reset();
      inspect.reset();
      pullJob.reset();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialRepo]);

  // One row per quant: the inspect route groups a split
  // GGUF's parts into a single variant whose id is the first part, and the
  // pull fetches the rest itself. Projectors come back on their own list.
  const variants = inspect.data?.variants ?? [];
  const mmprojChoices = useMemoMM(
    () => (inspect.data?.mmproj ?? []).map(v => v.id),
    [inspect.data],
  );
  const drafts = useMemoMM(
    () => mergeDrafts(draftLookup.data?.drafts, inspect.data?.drafts),
    [inspect.data, draftLookup.data],
  );
  const selDraft = drafts.find(d => draftKey(d) === draftSel);

  // mmproj-first pairing (#2193): when the repo ships projector files, offer
  // them immediately and pre-select the first — vision is derived from this
  // choice, not hand-ticked. One projector per repo is the overwhelming case.
  useEffectMM(() => {
    if (inspect.isSuccess) {
      setMmproj(mmprojChoices[0] || "");
      // The best candidate is pre-selected; "None" stays one click away.
      setDraftSel(draftKey((inspect.data?.drafts ?? [])[0]));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inspect.isSuccess]);

  // The fit verdict is read from the two GGUF headers, so it is re-asked whenever
  // the target quant or the drafter changes.
  useEffectMM(() => {
    if (variant && selDraft) {
      draftCheck.mutate({
        hf_repo: inspect.data?.repo ?? repo,
        hf_filename: variant,
        draft_repo: selDraft.repo,
        draft_filename: selDraft.id,
      });
    } else {
      draftCheck.reset();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [variant, draftSel, !!selDraft]);

  const onFindDrafters = async () => {
    if (!draftRepo) return;
    try {
      const result = await draftLookup.mutateAsync({ hf_repo: draftRepo });
      if (result?.drafts?.length) setDraftSel(draftKey(result.drafts[0]));
    } catch (e) {
      // draftLookup.isError renders the message in the row.
    }
  };

  const onInspect = async () => {
    if (!repo) return;
    try {
      const result = await inspect.mutateAsync({ hf_repo: repo });
      // Auto-suggest a name from the repo's tail segment.
      const tail = (result?.repo || repo).split("/")[1] || "model";
      setName(prev => prev || tail.replace(/-GGUF$/i, ""));
    } catch (e) {
      // The toast surface already renders the Hal0Error envelope;
      // surface a hint for offline mock scenarios so the operator
      // doesn't think the button is wedged.
      window.__hal0Toast && window.__hal0Toast(
        `Inspect failed — ${e?.message || "unreachable"}`,
        "err",
      );
    }
  };

  const inspected = inspect.isSuccess && !!inspect.data;
  const sel = variants.find(v => v.id === variant);
  const selMmproj = (inspect.data?.mmproj ?? []).find(v => v.id === mmproj);
  const totalBytes = (sel?.size_bytes || 0) + (selMmproj?.size_bytes || 0) + (selDraft?.size_bytes || 0);
  // A chosen drafter gates Pull on its fit check: pending, refused and
  // unreadable all hold it until the drafter is set to None.
  const draftBlocks = !!selDraft && (!draftCheck.isSuccess || draftCheck.data?.fit?.ok === false);
  const draftNote = selDraft && draftCheck.isSuccess
    ? missingRunnerNote(sysInfo.data?.backends, draftKindNeeded(draftCheck.data))
    : "";
  const canPull = inspected && sel && sel.complete !== false && name && !pullJob.inFlight && !draftBlocks;

  const onPull = async () => {
    if (!canPull) return;
    try {
      // The pull endpoint keys on the registry model id. We use the
      // operator-chosen ``name`` so the row lands under their preferred
      // namespace, and pass the HF variant + optional mmproj as the
      // pull job body — the backend resolves them against the registry
      // entry's hf_repo/hf_filename it writes during the curated
      // ``pick-default`` flow.
      // vision is derived from the projector choice (#2193) — the registry row's
      // dispatch classification still keys off these labels server-side.
      const labelList = mmproj ? ["chat", "vision"] : ["chat"];
      await pullJob.start(name, {
        hf_repo: inspect.data?.repo ?? repo,
        hf_filename: variant,
        mmproj_filename: mmproj || undefined,
        draft_filename: selDraft ? selDraft.id : undefined,
        draft_repo: selDraft ? selDraft.repo : undefined,
        labels: labelList,
        chat_template: chatTemplate && chatTemplate !== "auto" ? chatTemplate : undefined,
      });
      window.__hal0Toast && window.__hal0Toast(
        `Pulling ${name} · ${fmtBytes(totalBytes)}`, "info",
      );
      onClose();
    } catch (e) {
      window.__hal0Toast && window.__hal0Toast(
        `Pull failed — ${e?.message || "see logs"}`, "err",
      );
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      eyebrow="Catalog · add model"
      title="Add model from Hugging Face"
      width={680}
      foot={
        <>
          <span>Files land under <span className="mono">/var/lib/hal0/models/&lt;id&gt;</span></span>
          <span style={{display: "inline-flex", gap: 8}}>
            <button className="btn ghost sm" onClick={onClose}>Cancel</button>
            <button className="btn sm" disabled={!canPull} onClick={onPull}>
              {Icons.download} Pull{sel ? ` (${fmtBytes(totalBytes)})` : ""}
            </button>
          </span>
        </>
      }
    >
      <div className="form-row">
        <div className="form-lbl">
          <span>Repo <span className="req">*</span></span>
          <span className="sub">org / repo · GGUF preferred</span>
        </div>
        <div className="form-ctl" style={{display: "flex", gap: 8}}>
          <input
            className="input mono"
            value={repo}
            onChange={e => { setRepo(e.target.value); inspect.reset(); }}
            placeholder="unsloth/Qwen3-8B-GGUF"
            style={{flex: 1}}
            autoFocus
          />
          <button className="btn ghost sm" disabled={!repo || inspect.isPending} onClick={onInspect}>
            {inspect.isPending ? "Inspecting…" : "Inspect"}
          </button>
        </div>
      </div>

      {inspect.isError && (
        <div className="err" style={{marginBottom: 10}}>
          {inspect.error?.code === "hf.repo_not_found"
            ? `HF repo not found: ${repo}`
            : `Inspect failed: ${inspect.error?.message || "unreachable"}`}
        </div>
      )}

      {inspected && (
        <>
          <div className="form-row">
            <div className="form-lbl">
              <span>Quant <span className="req">*</span></span>
              <span className="sub">
                {variants.length} available · split models pull every part
              </span>
            </div>
            <div className="form-ctl" style={{display: "flex", flexDirection: "column", gap: 6}}>
              {variants.length === 0 ? (
                <div className="mono" style={{fontSize: 12, color: "var(--fg-4)", fontStyle: "italic"}}>
                  No .gguf files found in this repo.
                </div>
              ) : variants.map(v => {
                const incomplete = v.complete === false;
                return (
                  <div
                    key={v.id}
                    data-testid="hf-add-variant"
                    className={"variant-row" + (variant === v.id ? " sel" : "")}
                    onClick={() => { if (!incomplete) setVariant(v.id); }}
                    title={(v.files || [v.id]).join("\n")}
                    style={incomplete ? {opacity: 0.5, cursor: "not-allowed"} : undefined}
                  >
                    <span className="rad" />
                    <span className="nm">
                      {v.quant || v.id}
                      <span className="sub">
                        {v.flm ? v.info : v.parts > 1 ? (incomplete ? v.info : `${v.parts} parts`) : "single file"}
                      </span>
                    </span>
                    <span className="sz num">{v.size}</span>
                  </div>
                );
              })}
            </div>
          </div>

          <div className="form-row">
            <div className="form-lbl">
              <span>Model name (in hal0)</span>
              <span className="sub">derived from the HF repo name — edit to taste</span>
            </div>
            <div className="form-ctl">
              <input className="input mono" value={name} onChange={e => setName(e.target.value)} />
            </div>
          </div>

          {mmprojChoices.length > 0 && (
            <div className="form-row">
              <div className="form-lbl">
                <span>Vision projector</span>
                <span className="sub">mmproj sidecar found in this repo — pulled alongside the model and paired automatically</span>
              </div>
              <div className="form-ctl">
                <select
                  className="input mono"
                  data-testid="hf-add-mmproj-select"
                  value={mmproj}
                  onChange={e => setMmproj(e.target.value)}
                >
                  <option value="">None — text only</option>
                  {(inspect.data?.mmproj ?? []).map(v => (
                    <option key={v.id} value={v.id}>{v.id} · {v.size}</option>
                  ))}
                </select>
              </div>
            </div>
          )}

          <div className="form-row">
            <div className="form-lbl">
              <span>Drafter</span>
              <span className="sub" data-testid="hf-add-draft-source">
                {draftSourceLine(selDraft || drafts[0], inspect.data?.repo ?? repo)} · speculative decoding, pulled alongside the model
              </span>
            </div>
            <div className="form-ctl" style={{display: "flex", flexDirection: "column", gap: 6}}>
              {drafts.length > 0 && (
                <select
                  className="input mono"
                  data-testid="hf-add-draft-select"
                  value={draftSel}
                  onChange={e => setDraftSel(e.target.value)}
                >
                  <option value="">None</option>
                  {drafts.map(d => (
                    <option key={draftKey(d)} value={draftKey(d)}>
                      {d.id}{d.variant_hint ? ` · ${d.variant_hint}` : ""} · {d.size}
                    </option>
                  ))}
                </select>
              )}
              {selDraft && variant && (
                <div
                  className="mono"
                  data-testid="hf-add-draft-fit"
                  style={{fontSize: 11.5, color: draftCheck.isError || draftCheck.data?.fit?.ok === false ? "var(--err)" : "var(--fg-4)"}}
                >
                  {draftCheck.isPending ? "checking fit…"
                    : draftCheck.isError ? (draftCheck.error?.message || "drafter header unreadable")
                    : draftVerdict(draftCheck.data)}
                </div>
              )}
              {draftNote && (
                <div className="mono" data-testid="hf-add-draft-note" style={{fontSize: 11.5, color: "var(--warn)"}}>
                  {draftNote}
                </div>
              )}
              <div style={{display: "flex", gap: 8}}>
                <input
                  className="input mono"
                  data-testid="hf-add-draft-repo"
                  value={draftRepo}
                  onChange={e => { setDraftRepo(e.target.value); draftLookup.reset(); }}
                  onKeyDown={e => { if (e.key === "Enter") onFindDrafters(); }}
                  placeholder="drafter repo (org/repo)"
                  style={{flex: 1}}
                />
                <button className="btn ghost sm" disabled={!draftRepo || draftLookup.isPending} onClick={onFindDrafters}>
                  {draftLookup.isPending ? "Looking…" : "Find drafters"}
                </button>
              </div>
              {draftLookup.isError && (
                <div className="err">Drafter repo lookup failed: {draftLookup.error?.message || "unreachable"}</div>
              )}
              {draftLookup.isSuccess && (draftLookup.data?.drafts ?? []).length === 0 && (
                <div className="mono" style={{fontSize: 11.5, color: "var(--fg-4)"}}>No drafter files found in {draftLookup.data?.repo || draftRepo}.</div>
              )}
            </div>
          </div>

          <div className="form-row">
            <div className="form-lbl">
              <span>chat template</span>
              <span className="sub">auto = use template embedded in the GGUF · applied on pull</span>
            </div>
            <div className="form-ctl">
              <select
                className="input mono chat-template-select"
                value={chatTemplate}
                onChange={e => setChatTemplate(e.target.value)}
              >
                <option value="auto">Auto (GGUF embedded)</option>
                {(Array.isArray(templates.data) ? templates.data : []).filter(t => t.id !== "auto").map(t => (
                  <option key={t.id} value={t.id}>{t.label}</option>
                ))}
              </select>
            </div>
          </div>

          {inspect.data?.metadata?.license && (
            <div className="form-section">License · <span className="mono" style={{color: "var(--fg)"}}>{inspect.data.metadata.license}</span></div>
          )}

          <div className="form-section">Pre-flight</div>
          <div style={{padding: 12, background: "var(--bg)", border: "1px solid var(--line-soft)", borderRadius: "var(--rad-sm)", fontFamily: "var(--jbm)", fontSize: 11.5, lineHeight: 1.7}}>
            <div>repo · <span style={{color: "var(--fg)"}}>{inspect.data?.repo || repo}</span></div>
            <div>quant · <span style={{color: "var(--fg)"}}>{sel ? (sel.quant || sel.id) : "—"}</span></div>
            {(sel?.files || []).map(f => (
              <div key={f}>file · <span style={{color: "var(--fg)"}}>{f}</span></div>
            ))}
            {selDraft && <div>drafter · <span style={{color: "var(--fg)"}}>{selDraft.id}</span></div>}
            {mmproj && <div>mmproj · <span style={{color: "var(--fg)"}}>{mmproj}</span></div>}
            <div>size · <span style={{color: "var(--fg)"}}>{sel ? fmtBytes(totalBytes) : "—"}</span></div>
            {pullJob.inFlight && (
              <div>pull · <span style={{color: "var(--accent)"}}>{pullJob.state} {pullJob.pct != null ? `${pullJob.pct}%` : ""}</span></div>
            )}
          </div>
        </>
      )}
    </Modal>
  );
}

// The hardcoded MODEL_CAPABILITIES / MODEL_BACKENDS constants that used to
// live here are gone, and so is this file's capability/label editing UI
// (the Capabilities/Labels editors were retired — #2193). GET
// /api/meta/enums (via useMetaEnums → meta.model_capabilities /
// meta.model_backends) still backs that vocabulary where it's actually
// consumed — model-drawer.jsx, models.jsx, stacks.jsx, profiles.jsx,
// HardwareRuntimesPage.jsx, ModelDefaultsPage.jsx — not in this file.

// ─── Delete model confirm ───────────────────────────────────────
// DELETE /api/models/{id}?delete_files=… (ADR-0026). Files are removed by
// default; unticking the box removes only the registry row and the server
// tombstones the files so the next scan doesn't re-add them. The server
// refuses files outside the scan/store roots, files another model uses and
// directories — those come back in `files_kept` and the toast says so.
function DeleteModelDialog({ open, onClose, model }) {
  const del = useModelDelete();
  const [deleteFiles, setDeleteFiles] = useStateMM(true);
  useEffectMM(() => { if (open) setDeleteFiles(true); }, [open, model?.id]);
  // Live affected_slots — prefer the cascade response when the user
  // has already attempted a force_cascade=false dry-run (not yet
  // wired in B2); for the default flow we fall back to the live
  // slots query so the warning matches what the registry sees.
  const slotsQuery = useSlots();
  if (!model) return null;
  const slots = slotsQuery.data ?? [];
  const slotsUsing = slots.filter(s => s.model_id === model.id || s.model === model.id);
  const hasUsers = slotsUsing.length > 0;
  const label = model.longName || model.id;
  const sizeText = model.size || fmtBytes(model.size_bytes || 0);

  const onConfirm = async () => {
    try {
      const res = await del.mutateAsync({ id: model.id, deleteFiles });
      const cascaded = res?.affected_slots?.length || 0;
      const kept = res?.files_kept?.length || 0;
      const parts = [];
      if (deleteFiles) {
        parts.push(`Deleted ${label} — freed ${fmtBytes(res?.bytes_freed || 0)}`);
        if (kept) parts.push(`${kept} file${kept > 1 ? "s" : ""} kept on disk`);
      } else {
        parts.push(`Removed ${label} from the registry — files kept on disk`);
      }
      if (cascaded) parts.push(`cascaded ${cascaded} slot${cascaded > 1 ? "s" : ""}`);
      window.__hal0Toast && window.__hal0Toast(parts.join(" · "), "ok");
      onClose();
    } catch (e) {
      window.__hal0Toast && window.__hal0Toast(
        `Delete failed — ${e?.message || "see logs"}`, "err",
      );
    }
  };

  return (
    <ConfirmDialog
      open={open}
      onCancel={onClose}
      onConfirm={onConfirm}
      title={`Delete ${model.longName || model.name || model.id}?`}
      message={
        <span>
          <span style={{display: "block"}}>
            {model.path
              ? <>Model file <span className="mono" style={{color: "var(--fg)", wordBreak: "break-all"}} data-testid="model-delete-path">{model.path}</span> (<span className="mono" style={{color: "var(--fg)"}}>{sizeText}</span>).</>
              : <>Model size <span className="mono" style={{color: "var(--fg)"}}>{sizeText}</span>.</>}
          </span>
          <label className="checkbox-row" style={{display: "flex", gap: 8, alignItems: "center", marginTop: 10}}>
            <input
              type="checkbox"
              checked={deleteFiles}
              onChange={e => setDeleteFiles(e.target.checked)}
              data-testid="model-delete-files"
            />
            <span>Also delete files from disk</span>
          </label>
          <span style={{display: "block", marginTop: 6, fontSize: 12, color: "var(--fg-4)"}}>
            {deleteFiles
              ? "Removes the model file plus any shards and vision sidecar. Files outside your model folders or used by another model are left alone."
              : "Only the registry entry is removed. The files stay on disk, and hal0 hides them from future scans so the model doesn't come back."}
          </span>
          {hasUsers && (
            <span style={{display: "block", marginTop: 10, padding: "10px 12px", background: "var(--warn-soft)", border: "1px solid var(--warn-line)", borderRadius: "var(--rad-sm)", color: "var(--warn)", fontFamily: "var(--jbm)", fontSize: 12}}>
              ⚠ {slotsUsing.length} slot{slotsUsing.length > 1 ? "s" : ""} reference this model: <b>{slotsUsing.map(s => s.name).join(", ")}</b>. They'll move to <span className="mono">empty</span> state. Re-configure with a different model first if you need them live.
            </span>
          )}
        </span>
      }
      confirmLabel={del.isPending ? "Deleting…" : "Delete model"}
      confirmDisabled={del.isPending}
      destructive
      typeToConfirm={hasUsers ? model.id : null}
    />
  );
}

// ─── Used-by panel (Model detail) ───────────────────────────────
function UsedByPanel({ model }) {
  const slotsQuery = useSlots();
  if (!model) return null;
  const slots = slotsQuery.data ?? [];
  const using = slots.filter(s => s.model_id === model.id || s.model === model.id);
  return (
    <div className="mdl-detail-recipe">
      <div className="lbl">Used by</div>
      {using.length === 0 ? (
        <div className="mono" style={{fontSize: 12, color: "var(--fg-4)", fontStyle: "italic"}}>
          No slot references this model.
        </div>
      ) : (
        using.map(s => (
          <div key={s.name} className="ro-row" style={{cursor: "pointer", padding: "7px 0"}}
               onClick={() => { window.location.hash = slotEditHash(s.name); }}>
            <span className="k" style={{display: "flex", alignItems: "center", gap: 6}}>
              <span className={"dot " + (s.state || "empty")} />
              {s.name}
            </span>
            <span className="v" style={{display: "flex", alignItems: "center", gap: 6}}>
              <span style={{color: "var(--fg-3)"}}>{s.type || ""} · {s.device || s.backend || ""}</span>
              {s.isDefault && <span className="chip outlined amber">default</span>}
              <span style={{marginLeft: "auto", color: "var(--accent)"}}>→</span>
            </span>
          </div>
        ))
      )}
    </div>
  );
}

// ─── On-disk panel (Model detail) ───────────────────────────────
function OnDiskPanel({ model }) {
  if (!model || !model.installed) return null;
  const path = model.path || `/var/lib/hal0/models/${model.id}/`;
  return (
    <div className="mdl-detail-recipe">
      <div className="lbl">On disk</div>
      <div className="ro-row">
        <span className="k">path</span>
        <span className="v" style={{wordBreak: "break-all", fontSize: 11}}>{path}</span>
      </div>
      <div className="ro-row">
        <span className="k">size</span>
        <span className="v">{model.size || fmtBytes(model.size_bytes || 0)}</span>
      </div>
      <div className="ro-row">
        <span className="k">ns</span>
        <span className="v">{model.ns || "—"}</span>
      </div>
      <div style={{display: "flex", gap: 6, marginTop: 8}}>
        <button className="btn ghost sm" onClick={async () => {
          const ok = await copyTextToClipboard(path);
          if (ok) window.__hal0Toast && window.__hal0Toast("Path copied to clipboard", "ok");
          else window.__hal0Toast && window.__hal0Toast("Copy failed — clipboard unavailable", "err");
        }}>Copy path</button>
      </div>
    </div>
  );
}

// ─── Download row backed by usePullJob ──────────────────────────
function DownloadRow({ modelId, onRemove }) {
  const job = usePullJob();
  // Reattach on mount so a refresh keeps showing in-flight pulls.
  useEffectMM(() => {
    if (modelId) job.reattach(modelId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [modelId]);

  const state = job.state;
  const pct = job.pct ?? 0;
  const [cancelling, setCancelling] = useStateMM(false);
  const doCancel = async () => {
    // The hook re-throws Hal0Error on a failed cancel; surface it as a
    // toast instead of letting the rejection float as unhandled.
    setCancelling(true);
    try {
      await job.cancel();
    } catch (e) {
      window.__hal0Toast && window.__hal0Toast(
        `Cancel failed — ${e?.message || "see logs"}`, "err",
      );
    } finally {
      setCancelling(false);
    }
  };
  // UI-9: no "Pause" button — the pull engine has no pause (job.cancel() sets
  // the terminal `cancelled` state and destroys the download). Only an honest
  // Cancel is offered; a re-pull resumes from the .part file backend-side.
  const onCancel = doCancel;
  const onRetry = () => { job.start(modelId); };

  return (
    <div style={{padding: "12px 16px", borderBottom: "1px solid var(--line-soft)", position: "relative"}}>
      <div style={{display: "flex", justifyContent: "space-between", fontFamily: "var(--jbm)", fontSize: 11.5, marginBottom: 6, alignItems: "center", gap: 8}}>
        <span style={{
          color: state === "completed" ? "var(--ok)" : state === "cancelled" ? "var(--fg-4)" : state === "failed" ? "var(--err)" : "var(--fg)",
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
          flex: 1,
          textDecoration: state === "cancelled" ? "line-through" : "none",
        }}>{modelId}</span>
        <span style={{
          color: state === "completed" ? "var(--ok)" : state === "queued" ? "var(--fg-4)" : state === "failed" ? "var(--err)" : "var(--fg)",
          fontSize: 11,
        }}>
          {state === "completed" && "✓ done"}
          {state === "queued"    && "queued"}
          {state === "running"   && `${pct}%`}
          {state === "cancelled" && "cancelled"}
          {state === "failed"    && "failed"}
          {state === "idle"      && "—"}
        </span>
      </div>
      <div className="dl-bar" style={{height: 4}}>
        <i style={{
          width: `${pct}%`,
          background: state === "completed" ? "var(--ok)" : state === "failed" ? "var(--err)" : state === "cancelled" ? "var(--fg-4)" : "var(--accent)",
        }} />
      </div>
      {state === "running" && (
        <div style={{display: "flex", justifyContent: "space-between", fontFamily: "var(--jbm)", fontSize: 10, color: "var(--fg-4)", marginTop: 4}}>
          <span data-testid="pull-row-bytes">
            {fmtBytes(job.downloaded)} / {fmtBytes(job.total)}
            {pullFileLabel(job.files) && ` · ${pullFileLabel(job.files)}`}
          </span>
          <span>{fmtSpeed(job.speedBps)} · {fmtEta(job.etaS)}</span>
        </div>
      )}
      {state === "failed" && job.error && (
        <div style={{marginTop: 6, padding: "8px 10px", background: "var(--err-soft)", border: "1px solid var(--err-line)", borderRadius: "var(--rad-sm)", fontFamily: "var(--jbm)", fontSize: 11, color: "var(--err)"}}>
          {job.error.message || "pull failed"}
        </div>
      )}
      <div style={{display: "flex", gap: 4, marginTop: 6}}>
        {state === "running" && (
          <button className="btn ghost sm" onClick={onCancel} disabled={cancelling}>{cancelling ? "Cancelling…" : "Cancel"}</button>
        )}
        {state === "queued" && (
          <button className="btn ghost sm" onClick={onCancel} disabled={cancelling}>{cancelling ? "Cancelling…" : "Cancel"}</button>
        )}
        {state === "failed" && (
          <>
            <button className="btn ghost sm" onClick={onRetry}>{Icons.restart} Retry</button>
            <button className="btn ghost sm" onClick={() => onRemove && onRemove(modelId)}>Remove</button>
          </>
        )}
        {state === "cancelled" && (
          <button className="btn ghost sm" onClick={() => onRemove && onRemove(modelId)}>Remove</button>
        )}
        {state === "completed" && (
          <button className="btn ghost sm" onClick={() => onRemove && onRemove(modelId)}>Dismiss</button>
        )}
      </div>
    </div>
  );
}

// ─── Add model by absolute path ────────────────────────────────
//
// PR feat/models-scan-and-add-by-path: minimal modal around
// /api/models/add-from-path. The operator types (or pastes) an
// absolute file path; we POST and let the backend's detect() pass
// derive capabilities/backends/size. The id + name overrides are
// surfaced; labels are always auto-detected from header/filename.
function AddByPathModal({ open, onClose }) {
  const [path, setPath] = useStateMM("");
  const [id, setId] = useStateMM("");
  const [name, setName] = useStateMM("");
  const add = useAddModelFromPath();
  const settings = useSettings();

  useEffectMM(() => {
    if (open) {
      setPath("");
      setId("");
      setName("");
      add.reset();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const scanRoot = settings.data?.models?.roots?.[0] || "";

  const onSubmit = async () => {
    if (!path.trim()) return;
    try {
      const body = { path: path.trim() };
      if (id.trim()) body.id = id.trim();
      if (name.trim()) body.name = name.trim();
      const res = await add.mutateAsync(body);
      window.__hal0Toast && window.__hal0Toast(
        `Registered ${res?.name || res?.id || "model"}`, "ok",
      );
      onClose();
    } catch (e) {
      window.__hal0Toast && window.__hal0Toast(
        `Add failed — ${e?.message || "see logs"}`, "err",
      );
    }
  };

  const canSubmit = !!path.trim() && !add.isPending;

  return (
    <Modal
      open={open}
      onClose={onClose}
      eyebrow="Catalog · add model"
      title="Add model by path"
      width={640}
      foot={
        <>
          <span>File must be readable by <span className="mono">hal0-api</span></span>
          <span style={{display: "inline-flex", gap: 8}}>
            <button className="btn ghost sm" onClick={onClose}>Cancel</button>
            <button className="btn sm" disabled={!canSubmit} onClick={onSubmit}>
              {add.isPending ? "Registering…" : "Register"}
            </button>
          </span>
        </>
      }
    >
      <div className="form-row">
        <div className="form-lbl">
          <span>Absolute path <span className="req">*</span></span>
          <span className="sub">
            .gguf · .safetensors · etc{scanRoot ? <> · scan dir is <span className="mono" style={{color: "var(--fg-3)"}}>{scanRoot}</span></> : null}
          </span>
        </div>
        <div className="form-ctl">
          <input
            className="input mono"
            value={path}
            onChange={e => setPath(e.target.value)}
            placeholder={scanRoot ? `${scanRoot}/local/qwen3-4b-q4_k_m.gguf` : "/mnt/ai-models/local/qwen3-4b-q4_k_m.gguf"}
            autoFocus
          />
        </div>
      </div>

      <div className="form-row">
        <div className="form-lbl">
          <span>Registry id</span>
          <span className="sub">empty → derived from filename</span>
        </div>
        <div className="form-ctl">
          <input className="input mono" value={id} onChange={e => setId(e.target.value)} placeholder="my-model" />
        </div>
      </div>

      <div className="form-row">
        <div className="form-lbl">
          <span>Display name</span>
          <span className="sub">empty → derived from filename</span>
        </div>
        <div className="form-ctl">
          <input className="input mono" value={name} onChange={e => setName(e.target.value)} />
        </div>
      </div>

      {add.isError && (
        <div className="err">
          {add.error?.code === "model.path_missing"
            ? `Path not found or unreadable: ${path}`
            : add.error?.code === "model.unsupported_format"
              ? `Unsupported file extension`
              : add.error?.code === "model.already_exists"
                ? `Already registered — set a different id or use overwrite`
                : `Add failed: ${add.error?.message || "unreachable"}`}
        </div>
      )}
    </Modal>
  );
}

// ─── Scan directory + bulk register ────────────────────────────
//
// PR feat/models-scan-and-add-by-path: walks an absolute path
// (defaulting to [models].roots[0]) recursively via
// /api/models/scan/preview, surfaces every candidate with an
// already-registered badge, and registers the picked rows one at a
// time through /api/models/add-from-path. No batch endpoint by design
// — the per-row loop keeps the failure mode obvious (one bad path
// doesn't poison the rest).
function ScanDirectoryModal({ open, onClose }) {
  const settings = useSettings();
  const preview = useScanPreview();
  const add = useAddModelFromPath();
  const modelsHook = useModels();

  const [scanPath, setScanPath] = useStateMM("");
  const [recursive, setRecursive] = useStateMM(true);
  const [picked, setPicked] = useStateMM(() => new Set());
  const [progress, setProgress] = useStateMM(null); // { done, total } | null

  useEffectMM(() => {
    if (open) {
      preview.reset();
      add.reset();
      setPicked(new Set());
      setProgress(null);
      setRecursive(true);
      // Seed the input with the configured scan root so the operator
      // can hit Scan immediately after pinning /mnt/ai-models in Settings.
      const root = settings.data?.models?.roots?.[0] || "";
      setScanPath(root);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, settings.data]);

  const knownPaths = useMemoMM(
    () => new Set((modelsHook.data || []).map(m => m.path).filter(Boolean)),
    [modelsHook.data],
  );

  const onScan = async () => {
    if (!scanPath.trim()) return;
    setPicked(new Set());
    setProgress(null);
    try {
      await preview.mutateAsync({ paths: [scanPath.trim()], recursive });
    } catch (e) {
      window.__hal0Toast && window.__hal0Toast(
        `Scan failed — ${e?.message || "see logs"}`, "err",
      );
    }
  };

  const rows = preview.data?.preview ?? [];
  // Paths the preview did not examine because they lie outside every model
  // root (#4262): say so, rather than showing an empty result.
  const outsideRoots = (preview.data?.skipped ?? [])
    .filter(s => s && s.reason === "outside_model_roots")
    .map(s => s.path);

  const togglePick = (path) => {
    setPicked(prev => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  };

  const togglePickAll = () => {
    const allPickable = rows.filter(r => !isDrafterRow(r) && !knownPaths.has(r.resolved_path) && !knownPaths.has(r.path));
    if (picked.size === allPickable.length) {
      setPicked(new Set());
    } else {
      setPicked(new Set(allPickable.map(r => r.path)));
    }
  };

  const onRegisterPicked = async () => {
    const toReg = rows.filter(r => picked.has(r.path));
    if (!toReg.length) return;
    setProgress({ done: 0, total: toReg.length, failed: 0 });
    for (let i = 0; i < toReg.length; i++) {
      const r = toReg[i];
      try {
        await add.mutateAsync({
          path: r.path,
          labels: r.suggested_capabilities && r.suggested_capabilities.length
            ? r.suggested_capabilities
            : undefined,
        });
        setProgress(p => ({ ...p, done: p.done + 1 }));
      } catch (e) {
        // Keep going — one bad row shouldn't stall the rest.
        setProgress(p => ({ ...p, done: p.done + 1, failed: (p.failed || 0) + 1 }));
      }
    }
    window.__hal0Toast && window.__hal0Toast(
      `Registered ${toReg.length} model${toReg.length > 1 ? "s" : ""}`, "ok",
    );
    // Re-scan so the already-registered badges update without closing.
    await onScan();
  };

  const scanRootMissing = !settings.data?.models?.roots?.[0];

  return (
    <Modal
      open={open}
      onClose={onClose}
      eyebrow="Catalog · discover"
      title="Scan directory for models"
      width={780}
      foot={
        <>
          <span className="mono" style={{fontSize: 11, color: "var(--fg-4)"}}>
            {rows.length > 0 ? `${rows.length} found · ${picked.size} picked` : "—"}
          </span>
          <span style={{display: "inline-flex", gap: 8}}>
            <button className="btn ghost sm" onClick={onClose}>Close</button>
            <button
              className="btn sm"
              disabled={!picked.size || !!progress && progress.done < progress.total}
              onClick={onRegisterPicked}
            >
              {progress && progress.done < progress.total
                ? `Registering ${progress.done}/${progress.total}…`
                : `Register ${picked.size || ""} picked`}
            </button>
          </span>
        </>
      }
    >
      {scanRootMissing && (
        <div style={{padding: "10px 12px", marginBottom: 12, background: "var(--warn-soft)", border: "1px solid var(--warn-line)", borderRadius: "var(--rad-sm)", fontFamily: "var(--jbm)", fontSize: 12, color: "var(--warn)"}}>
          No scan dir set. Type an absolute path below, or set <span className="mono">[models].roots</span> in <span className="mono">Settings → Storage</span> to default it.
        </div>
      )}

      <div className="form-row">
        <div className="form-lbl">
          <span>Scan path <span className="req">*</span></span>
          <span className="sub">absolute path</span>
        </div>
        <div className="form-ctl" style={{display: "flex", gap: 8}}>
          <input
            className="input mono"
            value={scanPath}
            onChange={e => setScanPath(e.target.value)}
            placeholder="/mnt/ai-models"
            style={{flex: 1}}
          />
          <button className="btn ghost sm" disabled={!scanPath.trim() || preview.isPending} onClick={onScan}>
            {preview.isPending ? "Scanning…" : "Scan"}
          </button>
        </div>
      </div>

      <div className="form-row">
        <div className="form-lbl">
          <span>Walk</span>
          <span className="sub">off → top-level files only</span>
        </div>
        <div className="form-ctl">
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={recursive}
              onChange={e => setRecursive(e.target.checked)}
            />
            <span className="mono">Recurse into subdirectories</span>
          </label>
        </div>
      </div>

      {preview.isError && (
        <div className="err" style={{marginBottom: 10}}>
          {preview.error?.message || "Scan failed"}
        </div>
      )}

      {outsideRoots.length > 0 && (
        <div data-testid="scan-outside-roots" style={{padding: "10px 12px", marginBottom: 10, background: "var(--warn-soft)", border: "1px solid var(--warn-line)", borderRadius: "var(--rad-sm)", fontFamily: "var(--jbm)", fontSize: 12, color: "var(--warn)"}}>
          Not scanned: {outsideRoots.length === 1
            ? <span className="mono">{outsideRoots[0]}</span>
            : `${outsideRoots.length} paths`} {outsideRoots.length === 1 ? "is" : "are"} outside the model store and the scan dirs. Add the directory to <span className="mono">[models].roots</span> in <span className="mono">Settings → Storage</span> to scan it, or register a single file with <span className="mono">hal0 model add</span>.
        </div>
      )}

      {rows.length > 0 && (
        <div style={{border: "1px solid var(--line-soft)", borderRadius: "var(--rad-sm)", marginTop: 10}}>
          <div style={{display: "grid", gridTemplateColumns: "32px 1fr 90px 80px 110px", gap: 12, padding: "8px 12px", background: "var(--bg)", borderBottom: "1px solid var(--line-soft)", fontFamily: "var(--jbm)", fontSize: 10, color: "var(--fg-4)", textTransform: "uppercase", letterSpacing: "0.08em", alignItems: "center"}}>
            <span>
              <input
                type="checkbox"
                onChange={togglePickAll}
                checked={
                  rows.length > 0 &&
                  picked.size === rows.filter(r => !isDrafterRow(r) && !knownPaths.has(r.resolved_path) && !knownPaths.has(r.path)).length
                }
              />
            </span>
            <span>path</span>
            <span style={{textAlign: "right"}}>size</span>
            <span>kind</span>
            <span>status</span>
          </div>
          <div style={{maxHeight: 320, overflow: "auto"}}>
            {rows.map(r => {
              const drafter = isDrafterRow(r);
              const registered = !drafter && (knownPaths.has(r.resolved_path) || knownPaths.has(r.path));
              return (
                <div
                  key={r.path}
                  style={{
                    display: "grid",
                    gridTemplateColumns: "32px 1fr 90px 80px 110px",
                    gap: 12,
                    padding: "8px 12px",
                    borderBottom: "1px solid var(--line-soft)",
                    fontFamily: "var(--jbm)",
                    fontSize: 11.5,
                    color: registered ? "var(--fg-4)" : "var(--fg-2)",
                    alignItems: "center",
                  }}
                >
                  <span>
                    <input
                      type="checkbox"
                      disabled={registered || drafter}
                      checked={!drafter && picked.has(r.path)}
                      onChange={() => togglePick(r.path)}
                    />
                  </span>
                  <span style={{wordBreak: "break-all", paddingRight: 8}}>
                    {r.path}
                    <div style={{fontSize: 10, color: "var(--fg-5)", marginTop: 2}}>
                      {drafter
                        ? drafterNote(r)
                        : `${r.suggested_name || ""} · ${(r.suggested_capabilities || []).join(", ") || "—"}`}
                    </div>
                  </span>
                  <span style={{textAlign: "right", color: "var(--fg-3)"}}>{fmtBytes(r.size_bytes)}</span>
                  <span style={{color: "var(--fg-3)"}}>{r.kind}</span>
                  <span>
                    {drafter
                      ? <span className="chip">{r.pairs_with ? "drafter" : "not paired"}</span>
                      : registered
                      ? <span className="chip ok">registered</span>
                      : <span className="chip" style={{color: "var(--accent)", borderColor: "var(--accent-line)", background: "var(--accent-soft)"}}>new</span>}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {preview.isSuccess && rows.length === 0 && (
        <div style={{padding: "20px 12px", textAlign: "center", color: "var(--fg-4)", fontFamily: "var(--jbm)", fontSize: 12}}>
          No candidate files under <span className="mono">{scanPath}</span>.
        </div>
      )}

      {progress && progress.failed > 0 && (
        <div className="err" style={{marginTop: 10}}>
          {progress.failed} of {progress.total} failed to register — check the toast log.
        </div>
      )}
    </Modal>
  );
}

Object.assign(window, { AddByHfModal, AddByPathModal, ScanDirectoryModal, DeleteModelDialog, UsedByPanel, OnDiskPanel, DownloadRow });
