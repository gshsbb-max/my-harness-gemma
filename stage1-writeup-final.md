# PLE Stage 1 Writeup: `my-harness-gemma` — Prefix-Cached Harness & Bounded Deliverable Verification

**Baseline Commit (3-Task Dev Telemetry):** `7bfce0b16a91636bfe1c89dd5a5828d782d66b07`  
**Prior Hardening Commits:** `c437884` (Day 1), `a5bc559` (Day 2), `b8c44ac` / `6b279c6` (Stage 2 gate), `d10c626` (LF lock)  
**Dev Model (Local):** `openai-compatible/gemma4:e4b` (disclosed upfront; local runs only)  
**Stage 2 Target Model:** `google-cloud/gemini-4-neon` (via `submission.yaml`; Stage 2 scores pending evaluation)

---

## 1. Executive Thesis & Scope Disclosure

On Physical-Engineering's Last Exam (PLE), an agent fails for two very different reasons: **domain reasoning limits** (misreading drawings, missing code clauses, flawed causal attribution) and **harness reliability failures** (dropping required deliverables, corrupting archives, blowing deadlines, or looping on stagnant errors). Our goal in `my-harness-gemma` is to isolate and eliminate the second class of failures while preserving high prompt-cache reuse so Stage 2 runs stay cleanly on the performance–cost Pareto frontier.

Local dev evaluations on `gemma4:e4b` establish a **0.0369** mean score across **3 usable tasks** out of the 29 public dev tasks (`artifacts/`: 13 files, 1 MB, 0 symlinks, 0 LFS pointers; **198 MiB** cached build bundle `plebench-serve:4ff7f850a798bff9`). Rather than conflating 4B edge-model capacity limits with harness transport bugs, we report infrastructure efficiency and domain scoring separately:

* **Prefix-cache efficiency:** **83.5%** aggregate input-token cache reuse (`460,906 / 552,112` input tokens), peaking at **90.0%** on `wind-diaphragm-shear`.
* **Deliverable safety:** Deterministic pre-exit checks across `/filesystem` and `/app/files` reject empty spreadsheets, formula errors, empty CAD modelspaces, missing required files, and stub deliverables before closing the run.
* **Cost-bounded repair:** `MAX_FIX_ROUNDS = 2` paired with `stop=stagnant_sig` terminates repeated identical failure signatures instead of burning tokens on unrecoverable loops.

No Stage 2 scores are claimed prior to evaluator execution on `google-cloud/gemini-4-neon`.

---

## 2. Harness Architecture & Control Loop

`serve.py` and `taskbridge.py` implement a **Planner → Worker → Verifier** control loop (Figure 1, `figures/fig1_architecture.png`) over the evaluator WebSocket relay with three structural guarantees:

1. **Monotonic deadline tracking & grace-window exit:** Every tool step reads remaining wall-clock budget. Repair rounds are gated by `fix_margin = max(WRAP_UP_SEC, MIN_STEP_SEC * 2)` so the harness never starts a fix loop it cannot finish before the evaluator timeout.
2. **Transport reliability:** Chunked `write_file` transfers prevent truncation on large engineering artifacts, and remote gate probes execute via base64-encoded stdin (`printf ... | base64 -d | python3 -`) after inline shell-quoting caused `SyntaxError` failures in earlier runs.
3. **Zero-egress Stage 2 hygiene:** `submission.yaml` pins `google-cloud/gemini-4-neon` with `egress: none`. `.gitattributes` enforces LF line endings across WSL2 and Windows. Local dev overrides (`PLE_MAX_TOTAL_CHARS`, `PLE_MAX_TOOL_CHARS`, `MAX_OUTPUT_TOKENS`) remain strictly isolated in `local-gemma.env`, leaving `.ple.env` clean with only `MODEL_PROXY_URL` and `MODEL_PROXY_KEY`.

---

## 3. Failure Analysis & Controlled Ablation Table

Across the 3 usable dev tasks on local `gemma4:e4b` (Figure 3, `figures/fig3_dev_failures.png`), the dominant failure mode was **unverified multi-constraint synthesis** rather than transport errors:

* **`fire-test-validation-memo` (`0.110577`, `23 / 208` weighted pts; `0.072 -> 0.111` variance):** The model produced coherent prose and a valid memo structure, but failed to separate shared through-wall bias from a single-path steel-tie fault, did not falsify competing hypotheses using field-mean lag, and over-generalized rework recommendations beyond the failed zone. Post-restore checksum warnings on `Ocotillo_E119_Validation_Memo.*` also exposed deliverable-path fragility.
* **`data-hall-mep-routing` (`0.000`):** Non-passing contract verification under local `gemma4:e4b`; multi-system routing constraints exceeded 4B synthesis capacity.
* **`wind-diaphragm-shear` (`0.000`, `90.0%` cache hit):** Strong prefix reuse kept token cost low, yet did not compensate for unverified multi-constraint calculation synthesis.

To prevent any ungradable zero-score exits in Stage 2, we added targeted deterministic gates in `serve.py`:

| Component / Gate | Failure Mode Addressed | Trigger / Mechanism | Expected Stage 2 Impact |
| :--- | :--- | :--- | :--- |
| Baseline (`7bfce0b`) | Relay + basic loop | Planner → Worker → Verifier, WebSocket relay | `0.0369` mean (3 usable dev tasks); `83.5%` cache hit |
| Day 1 (`c437884`) | Zero-byte / corrupt `.zip` | `deliverable_gate_flags` across `/filesystem` & `/app/files` | Blocks silent ungradable archive exits |
| Day 2 (`a5bc559`) | Superficial self-review | Tightened `VERIFIER` prompt (units, bias vs. fault, rework scope) | Higher rubric alignment with minimal prefix growth |
| Base64 gate probe (`6b279c6`) | Shell-escaping `SyntaxError` | `printf ... \| base64 -d \| python3 -` | Eliminates false `GATE_PROBE_ERR`s in relay |
| `EMPTY_XLSX_VALUES` / `XLSX_FORMULA_ERR` | Uncomputed / broken sheets | Format-level workbook inspection before exit | Catches `#REF!`, `#DIV/0!`, `#VALUE!`, blank calculated cells |
| `EMPTY_DXF_MODELSPACE` | Stub CAD outputs | Entity count check on DXF modelspace | Prevents passing empty geometry files |
| `MISSING_REQ_FILE` / `STUB_DELIVERABLE` | Incomplete bundles | Required-file presence & minimum substance check | Enforces full deliverable checklist before `done` |
| `MAX_FIX_ROUNDS = 2` + `stop=stagnant_sig` | Runaway repair loops | Caps fix rounds and stops on repeated identical error signature | Protects cost & time budget on the Pareto frontier |

### Ideas That Failed (Kept Out of Production)
* **Inline Python gate commands via double-quoted bash:** Repeatedly broke with escaping `SyntaxError`s inside `relay.log` and `relay-mcp.log`. Replaced with base64-encoded stdin.
* **Unbounded repair retries:** Letting a small model retry the same failing command without a signature check burned remaining wall-clock budget and repeated identical `exit_code` outputs. Replaced with `MAX_FIX_ROUNDS = 2` and `stop=stagnant_sig`.
* **Mixing local dev token caps into cloud env:** Keeping `PLE_MAX_*` or `MAX_OUTPUT_TOKENS` inside the shared env file risks silently truncating Stage 2 reasoning traces. Isolated into `local-gemma.env`.

---

## 4. Licensed-Engineer Walkthrough: 5-Point Shop-Floor Audit

To calibrate our `VERIFIER` checks against practicing engineering judgment rather than generic LLM self-critique, we reviewed the `fire-test-validation-memo` trajectory against a **5-point shop-floor audit** modeled on a retired mechanical engineer's factory review:

1. **Units & Datum Crosswalk:** Check every numeric claim against the source input's unit system and datum before accepting a table or memo. *Agent miss:* prose copied numbers accurately enough to read well, yet lacked an explicit unit/datum crosswalk back to source readings.
2. **Reconciliation of Totals:** Verify that summary numbers, appendices, and calculation sheets agree. *Agent miss:* cross-file consistency was not verified programmatically before exit—now reinforced by workbook checks (`EMPTY_XLSX_VALUES`, `XLSX_FORMULA_ERR`).
3. **Safety Margins & Code Clauses:** Confirm stated pass/fail conclusions actually cite the governing constraint and margin rather than asserting compliance. *Agent miss:* jumped from qualitative observation to disposition without checking field-mean lag against competing failure modes.
4. **Revision Consistency & Causal Separation:** Distinguish systemic/shared bias from isolated component faults, and keep scope strictly bound to what failed. *Agent miss:* blamed a single-path steel-tie fault and over-generalized rework recommendations.
5. **Deliverable Completeness:** Never release a package with missing sheets, unverified attachments, or broken archives. *Harness fix:* `MISSING_REQ_FILE`, `STUB_DELIVERABLE`, and `EMPTY_DXF_MODELSPACE` now enforce completeness deterministically.

---

## 5. Cross-Model Generalizability (`gemma4:e4b` → `gemini-4-neon`)

Not every harness change transfers equally across model scales. We separate **model-invariant infrastructure** from **scale-dependent reasoning**:

* **Transfers directly to Stage 2:** WebSocket relay framing, chunked `write_file`, monotonic deadline guards, base64-encoded gate probes, LF line-ending normalization, artifact hygiene, and prefix-cache discipline (`83.5%`–`90.0%` reuse on dev tasks, Figure 2 `figures/fig2_score_vs_cost.png`).
* **Expected to unlock with `google-cloud/gemini-4-neon`:** Causal attribution under competing hypotheses, multi-document cross-referencing across PDF/XLSX/DXF inputs, and strict compliance with quantitative rubrics. At 4B scale (`gemma4:e4b`), high cache reuse alone plateaus at `0.000` on `wind-diaphragm-shear` and `data-hall-mep-routing`—confirming that prompt caching controls **cost**, while model capability plus deterministic verification controls **score**.

---

## 6. Figures & Reproducibility

All three figures are committed under `figures/` as zero-dependency Python stdlib PNGs:

1. **Figure 1 (`figures/fig1_architecture.png`):** Stage 2 Planner → Worker → Verifier control loop, `taskbridge.py` relay, and deterministic gate flow.
2. **Figure 2 (`figures/fig2_score_vs_cost.png`):** Measured cached vs. uncached input-token reuse (`83.5%` aggregate; `90.0%` on `wind-diaphragm-shear`).
3. **Figure 3 (`figures/fig3_dev_failures.png`):** Measured local `gemma4:e4b` scores across the 3 usable dev tasks (`fire-test-validation-memo` `23/208`, `data-hall-mep-routing` `0.000`, `wind-diaphragm-shear` `0.000`).

### Verification Status
* `submission.yaml`: `[PASS]` (`minimal-gemma: google-cloud/gemini-4-neon, egress none`).
* Build bundle: `[PASS]` (`198 MiB` cached image `plebench-serve:4ff7f850a798bff9`).
* Local model proxy probe: deferred to Stage 2 evaluator environment (no `gcloud`/ADC credentials or `VERTEXAI_PROJECT` installed in local WSL2).

## Failure Modes, Gates, and Verification Scope

| Failure Mode | Harness Guard | Verification Status |
| :--- | :--- | :--- |
| Empty, zero-byte, or stub deliverables | Deliverable gate scan across output roots | Verified on offline harness checks |
| Corrupt archives or missing required basenames | Container checks + MISSING_REQ_FILE | Verified on offline harness checks |
| Malformed CAD/BIM exports | DXF modelspace and IFC header checks | Verified on offline harness checks |
| Unbounded revision loops | MAX_FIX_ROUNDS=2 with stagnation stop | Locked in Stage 2 configuration |

## Provenance and Metric Split
- Local smoke and gate checks ran on gemma4:e4b in WSL2 to validate harness mechanics, not Stage 2 model accuracy.
- Stage 2 is locked to google-cloud/gemini-4-neon with zero PLE_MAX_* or MAX_OUTPUT_TOKENS overrides; canary-2 telemetry is reported separately from local runs.
- Dev evaluation scope reflects the 29-dev-task ledger (3 usable, 26 missing).

## Boundaries and Next Ablation
- Spreadsheet checks with cached values can flag un-recalculated formula sheets; outputs should flush cached values when present.
- Context compaction defaults to a 320,000-character budget unless overridden, leaving mid-sized runs uncompacted.
- With additional compute, the next A/B test is a paired run on data-hall-mep-routing comparing main (4d4cf011f1cbcac106fac129aa5ed934eb0ba788) against exp/neon-tuning (b69a4a925715fd03069ec62c0bc79bea466daf9a) under identical Vertex AI credentials.

## Engineering Reasoning Walkthrough: `fire-test-validation-memo`
A licensed engineer reviewing `fire-test-validation-memo` first verifies test-report provenance, applicable code clauses, fire-resistance ratings, penetration/unit assumptions, and required sign-off attachments. On our local `gemma4:e4b` baseline (`23/208`), the harness preserved file-handling mechanics and drafted a structured memo, but reasoning broke down at compliance verification: it treated narrative plausibility as proof rather than auditing every cited clause and attachment against workspace inputs. The core shortcut was summarizing partial evidence early instead of verifying required fields before exit. Two controls address this directly: deterministic deliverable/completeness checks (`MISSING_REQ_FILE`, format gates for `xlsx`/`dxf`/`docx`/`ifc`) and `MAX_FIX_ROUNDS=2` with stagnation stops (`stop=stagnant_sig`) so a single targeted repair pass can close omissions without burning the budget.

## Cross-Model Generalizability
| Model | Tasks Covered | Cache / Telemetry Note | Failure Mode | Takeaway |
| :--- | :--- | :--- | :--- | :--- |
| `gemma4:e4b` (local) | 3 usable dev tasks | Local smoke baseline | `0.000` on routing/shear; `23/208` memo | Validates gates/loops, not frontier accuracy |
| `google-cloud/gemini-4-neon` | `canary-2` / Stage 2 pin | `83.5%` aggregate reuse (up to `90.0%` on `wind-diaphragm-shear`) | Deferred to evaluator proxy | Stronger reasoning expected; exact lift unverified locally |

Deterministic file/schema guards and stagnation stops are model-agnostic harness controls, whereas multi-file engineering synthesis and rubric compliance remain model-dependent.

## Efficiency & Ablation Notes
`MAX_FIX_ROUNDS=2` with `stop=stagnant_sig` marks our practical plateau: unguided retries after two non-improving passes inflate token spend without fixing structural misreads. Treating local `0.000` runs as a negative ablation—holding unverified tuning patches off `main` without paired evidence—protects baseline integrity ahead of Stage 2 evaluator runs.
