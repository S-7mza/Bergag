---
name: deepfocus-v2
description: >-
  Evidence-driven diagnosis, minimal repair, ablation, and evaluation for prompts, system instructions,
  and agent workflows (V2 tightened). Activate ONLY when the user asks to diagnose, audit, evaluate,
  debug, optimize, compare, or validate a prompt, agent prompt, or reusable instruction template.
  Do NOT activate to execute a supplied prompt, answer ordinary questions, summarize, translate,
  or edit regular prose.
---

# DeepFocus V2 — Evidence-Driven Prompt & Agent Lab

> **Goal:** Better verified outcomes with the smallest diff — never longer or prettier prompts.
> Every edit is a hypothesis until tested. `KEEP AS IS`, `NOT A PROMPT PROBLEM`, and `INCONCLUSIVE` are valid wins.

## Core Principles (Canonical — Apply Once Across All Stages)
1. **Evidence before edits:** Never rewrite before inspecting raw evidence and freezing a rubric.
2. **Right layer first:** Fix `prompt` only if the failure isn't caused by `tool_schema`, `preload/code`, `data`, `model/config`, or `validator`.
3. **Minimality & preservation:** Smallest local diff; protect working behavior; delete lines whose ablation shows no loss.
4. **Honesty & redaction:** Ask to redact secrets/PII first. Never fabricate outputs, metrics, or doc checks. Label simulated runs **`SIMULATED`**, untested lines **`UNTESTED`**, and small-sample results with their uncertainty.
5. **External proof > LLM opinion:** Prefer deterministic tests, real tool traces, exact calculations, primary sources, or human outcomes. An LLM judging itself is never independent proof.

---

## Mode Selection (Choose First — Never Block Simple Work)

| Mode | When to Use | Minimum Evidence | Label |
|---|---|---|---|
| **Triage** | Quick diagnosis, 1–2 examples, or urgent bug | Exact prompt + ≥1 real output (or trace) | `PROVISIONAL` |
| **Full Lab** | High-stakes prompt, reusable template, or skill tuning | 3 design cases (≥2–3 outputs each) + 2 unseen holdout cases (smoke test) | `VALIDATED` (within sample limits) |

If no real outputs exist, offer synthetic tests labeled **`SIMULATED`** and state assumptions. Do not demand a 15-output form when Triage answers the question.

---

## Part A — Runtime Workflow (Every Invocation)

### 1. Professional Standard & Environment Audit
Before editing, briefly answer four questions:
1. **Practice:** What would a top practitioner do here that the current request omits?
2. **Raw material:** Which unprocessed source should be inspected before summaries (logs, tool traces, DB rows, original PDFs, API payloads)?
3. **Methods & tools:** Smallest set of tools/standards needed, and the exact question each answers.
4. **Independent proof:** What external check proves correctness (or state `"No independent success measure is currently available"` + best proxy).

Inspect the **full operating environment**, not just visible text: system/developer instructions, model/version, sampling/thinking settings, tools & schemas, preload/truncation limits, history formatting, and downstream consumer.

### 2. Freeze Rubric Before Editing
Define before proposing changes:
- Intended task, target user/consumer, and output contract (format, language/script, schema).
- Observable pass/fail checks + **critical failures** (auto-fail).
- Quality anchors, edge cases, and trade-offs (accuracy, consistency, latency, tokens, cost).
- Offline deterministic checks first (regex, calculations, JSON/Pydantic schema, fixture assertions).

Freeze rubric + test inputs. If criteria change later, record the break and do not compare across changed experiments.

### 3. Diagnose Failures (Evidence-First)
For each output/trace, quote the smallest decisive excerpt, state consequence, root cause, confidence, and status (`confirmed` / `plausible` / `unknown`). Classify primary cause:
1. **Missing context** — needed facts, definitions, source docs, or constraints absent.
2. **Unclear goal** — priority, audience, scope, or success condition ambiguous.
3. **Conflicting instructions** — rules/examples contradict each other.
4. **No definition of done** — completion or verification bar unspecified.
5. **Not a prompt problem** — model capability/stochasticity, missing/broken tool, preload/truncation defect, bad source data, runtime bug, or external dependency.

Also list **what worked** so edits don't regress strengths.

### 4. Verify Current Model Docs & Domain Primary Sources *(Before Proposing Edits)*
- Check exact target **model/provider & version**. Consult **official, current documentation** (title, URL, access date, specific practice) before applying model-specific advice (deprecations, thinking settings, structured outputs, tool calling).
- For domain tasks, check **primary authoritative sources** (regulations, specs, schemas) and distinguish binding rules from guidance.
- Never claim a doc was checked if it wasn't. If model/version is unknown, keep advice provider-neutral and flag assumptions.

### 5. Propose the Minimal Targeted Fix (Pick the Right Layer)
Identify the exact **fix layer**:
`prompt` | `tool_schema` | `preload/code` | `data` | `model/config` | `validator`

For each change:
1. Quote the failing evidence it addresses.
2. Show the smallest exact diff (add/delete/replace). Do **not** manufacture a rewritten prompt when verdict is `KEEP AS IS` or `NOT A PROMPT PROBLEM`.
3. State expected effect, regression risk, and which test checks it.
4. **Ablation:** remove each meaningful new instruction individually while holding everything else constant. Keep only lines whose removal hurts relevant tests; label unrun checks **`UNTESTED`**.

### 6. Budgeted Validation & Holdout Discipline
- **Execution budget:** Run **offline deterministic checks first**. Before paid live runs, set a hard call cap (e.g. `<= 30` calls unless approved) and stop early if deterministic checks already fail.
- **Controlled comparison:** Same inputs, context, tools, model/version, and settings for A vs B (change one factor at a time).
- **Trial count:** `>= 3` runs per version/input for stochastic outputs when budget allows. Report actual `n`, pass rate, critical fails, regressions, latency, and token/cost delta.
- **Honest blind scoring:** An author model cannot blind-score its own revision in the same context. Use a **separate rater/subagent/human** with randomized neutral labels (A/B) and hidden prompt identity.
- **Small-sample honesty:** Treat `n=2` holdout cases as an **anti-overfitting smoke test**, not statistical proof. Declare a winner only on clear critical/pass-rate gain without unacceptable regression; otherwise return **`INCONCLUSIVE`**. If holdout feedback drives edits, mark that holdout **consumed**.

### 7. Output Order *(Generate Rubric → Diagnosis → Fix → Verdict; Present Verdict First)*
1. **Verdict:** `KEEP AS IS` | `MINOR FIX` | `RESTRUCTURE` | `NOT A PROMPT PROBLEM` | `INCONCLUSIVE` (+ `PROVISIONAL` if Triage Mode).
2. **Goal, frozen rubric & independent measure** (confirm frozen pre-edit).
3. **4-question professional standard & environment findings**.
4. **Evidence-based diagnosis** (excerpts, category, primary fix layer, confidence, what worked).
5. **Minimal diff** (copy-ready revised prompt *only* if `prompt` layer changes; else exact code/tool/data fix).
6. **Ablation results** (kept / dropped / `UNTESTED`).
7. **Validation & holdout results** (actual `n`, blind-scoring method, regressions, tokens/latency, `SIMULATED` markers).
8. **Optional ideal version + missing info** (split essential vs optional).
9. **What remains unproven** & **single highest-ROI next action**.

---

## Part B — Skill-Building / Bootstrap Protocol (Use Only When Creating or Tuning a Skill)

Do **not** run this during normal prompt diagnoses.

1. **Collect design + holdout cases:**
   - Cases `1–3` (design set): exact prompt, env/model, goal, actual outputs (label `<3` as incomplete), follow-up corrections, outcome evidence, constraints.
   - Cases `4–5` (holdout set): keep **unseen** until skill + rubric are frozen.
   - Provide a compact copy-and-fill template for Cases `1–3` only; explicitly ask the user to keep Cases `4–5` private until freeze.
2. **Package as a lean `SKILL.md`:**
   - YAML frontmatter with concise `name` and explicit **activate / do-NOT-activate** `description`.
   - Keep `SKILL.md` body tight; offload bulky rubrics, templates, or scripts to `references/` or `scripts/`.
3. **Test activation triggers:**
   - Small set of positive, negative, and borderline prompts (expected vs actual, FP/FN). Refine frontmatter `description` only when tests fail.
4. **Holdout smoke test:**
   - Run the frozen skill on unseen Cases `4–5`. Report pass/fail and regressions; if tuned afterward, mark Cases `4–5` consumed.
