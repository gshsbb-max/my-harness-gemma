# PLE Stage 1 Writeup: `my-harness-gemma` — Prefix-Cached Harness & Bounded Verification

**Baseline Commit (3-Task Dev Telemetry):** `7bfce0b16a91636bfe1c89dd5a5828d782d66b07`  
**Hardened Harness Commit:** `d10c626` (latest hardening on `main`)  
**Dev Model (Local):** `openai-compatible/gemma4:e4b` (disclosed upfront; local runs only)  
**Stage 2 Target Model:** `google-cloud/gemini-4-neon` (via `submission.stage2.yaml`; Stage 2 scores pending evaluation)

## 1. Executive Thesis & Scope Disclosure
Local dev evaluations on `gemma4:e4b` establish a **0.0369** mean score across **3 usable tasks** out of 29 dev tasks (`artifacts/`: 13 files, 1 MB, 0 symlinks, 0 LFS pointers, 197 MiB build bundle). Rather than conflating edge-model capacity limits with harness transport failures, we separate **infrastructure efficiency** from **domain reasoning**. Our harness preserves **83.5%** aggregate prompt-cache reuse (`460,906 / 552,112` input tokens; up to **90.0%** on `wind-diaphragm-shear`) and is configured for Stage 2 evaluation on `google-cloud/gemini-4-neon`.

## 2. Harness Architecture & Stage 2 Readiness
`serve.py` and `taskbridge.py` implement a Planner → Worker → Verifier loop over the evaluator WebSocket relay with monotonic deadline tracking, chunked `write_file` transfers, and a grace-window `done` frame.

* **Day 1 Hardening (`c437884e63aa59405a4ece2f92b232e610915eb1`):** Expanded `deliverable_gate_flags` across `/filesystem` and `/app/files` roots to detect zero-byte deliverables and corrupt `.zip` archives without false output-directory penalties; bounded `MAX_FIX_ROUNDS` with `fix_margin = max(WRAP_UP_SEC, MIN_STEP_SEC * 2)`.
* **Day 2 Hardening (`a5bc559a4fd39aa4d65384b11cd105d7c89ebde6`):** Tightened `VERIFIER` in-place to audit (1) units/datum crosswalks against source inputs, (2) causal separation of shared/systemic bias vs. single-path faults with falsification against competing causes, and (3) scoped rework boundaries—keeping prefix overhead minimal.
* **Stage 2 Gate Hardening (`b8c44ac`, `6b279c6`):** Added stub-file checks (`STUB_DELIVERABLE`) and per-round `[stage2-gate]` stderr telemetry, then switched the remote gate probe to base64-encoded stdin (`printf ... | base64 -d | python3 -`) to eliminate shell-escaping `SyntaxError` failures.
* **Line-Ending Lock (`d10c626`):** Added `.gitattributes` to enforce LF line endings across WSL2 and Windows.
* **Hygiene:** Zero hardcoded LAN/Ollama endpoints in Stage 2 paths, zero secrets/API keys in the bundle, and verified `stage2-cloud.env` hygiene (`0` `PLE_MAX_*` / `MAX_OUTPUT_TOKENS` leaks).

## 3. Telemetry & Failure Analysis (3 Usable Dev Tasks)
* **`fire-test-validation-memo` (`0.110577`, `23 / 208` weighted pts; `0.072 -> 0.111` variance):** Generated coherent prose yet missed shared through-wall bias, failed to falsify single-path steel-tie blame via field-mean lag, and over-generalized rework. Post-restore checksum warnings on `Ocotillo_E119_Validation_Memo.*` also highlighted deliverable-path fragility.
* **`data-hall-mep-routing` (`0.000`):** Non-passing contract verification under local `gemma4:e4b`.
* **`wind-diaphragm-shear` (`0.000`, `90.0%` cache hit):** Strong prefix reuse did not compensate for unverified multi-constraint engineering synthesis at 4B-edge scale.

## 4. Cross-Model Generalizability (`gemma4:e4b` -> `gemini-4-neon`)
Protocol framing, deadline guards, artifact hygiene, and prefix caching transfer directly to Stage 2. Causal attribution, multi-document cross-referencing, and strict schema/calculation verification are the primary bottlenecks expected to shift when switching `submission.stage2.yaml` to `google-cloud/gemini-4-neon`. No Stage 2 scores are claimed prior to evaluator execution.

## 5. Figures & Reproducibility
1. **Figure 1 (`fig1_architecture.png`):** Planner/Worker/Verifier loop, `taskbridge.py` relay, and Day 1–2 gates.
2. **Figure 2 (`fig2_efficiency_and_coverage.png`):** Measured cached vs. uncached input tokens (`83.5%` aggregate; `90.0%` on `wind-diaphragm-shear`) and `3/29` dev task coverage.
3. **Figure 3 (`fig3_task_breakdown.png`):** Measured local `gemma4:e4b` scores across the 3 usable dev tasks (`fire-test-validation-memo` `23/208`, `data-hall-mep-routing` `0.000`, `wind-diaphragm-shear` `0.000`).
