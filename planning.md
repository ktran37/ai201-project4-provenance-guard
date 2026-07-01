# Provenance Guard — Planning & Specification

*Written before implementation. This document is both the design spec and the
prompting source used to generate implementation code in Milestones 3–5.*

---

## 1. Architecture narrative

Provenance Guard receives a piece of text, estimates how likely it was
AI-generated using **two independent signals**, combines those signals into a
single calibrated confidence score, attaches a plain-language **transparency
label**, records the decision in an **audit log**, and lets creators **appeal**
a classification they believe is wrong.

**The path a single submission takes:**

1. A creator sends `POST /submit` with `text` and `creator_id`.
2. **Rate limiter** (Flask-Limiter) checks the caller hasn't exceeded their
   quota. If they have, the request is rejected with `429` before any work.
3. The text is passed to **Signal 1 — LLM classification (Groq)**, which returns
   a probability (0–1) that the text is AI-generated, plus a short rationale.
4. The same text is passed to **Signal 2 — stylometric heuristics** (pure
   Python), which measures structural properties (sentence-length burstiness,
   informality, transition-phrase density) and returns its own 0–1 AI-likelihood.
5. The **confidence scorer** combines the two signals into a single
   `ai_probability` score (weighted average) and maps it to one of three
   **attribution categories**: `likely_ai`, `uncertain`, `likely_human`.
6. The **label generator** turns the category + score into human-readable
   transparency text (one of three variants).
7. A **submission record** is persisted (SQLite) with status `classified`, and a
   structured **audit-log entry** is written (both signal scores + combined).
8. The response returns `content_id`, `attribution`, `confidence`, `label`, and
   the individual signal scores.

**The path an appeal takes:**

1. A creator sends `POST /appeal` with the `content_id` from their submission and
   `creator_reasoning`.
2. The system looks up the submission, updates its status to `under_review`, and
   stores the appeal reasoning.
3. A structured **audit-log entry** is written that references the original
   classification alongside the appeal reasoning.
4. The response confirms the appeal was received and is queued for human review.
   (No automated re-classification — a human reviewer would read the queue via
   `GET /log`.)

---

## 2. Detection signals

The system uses two signals chosen to be **genuinely independent**: one semantic,
one structural. AI text tends to be semantically coherent *and* statistically
uniform; humans are more variable on both axes but for different reasons, so
combining a holistic judgment with a mechanical measurement is more informative
than either alone.

### Signal 1 — LLM classification (Groq)

- **What it measures:** Holistic, semantic/stylistic coherence. We prompt a Groq
  chat model to act as a detector and return a JSON object with an
  `ai_probability` (0–1) and a one-line rationale.
- **Output shape:** `{ "ai_probability": float in [0,1], "rationale": str }`.
- **Why the property differs:** LLM output is often *too* smooth — evenly hedged,
  balanced, free of idiosyncrasy. A capable model recognizes the register and
  "shape" of machine text that surface statistics miss (e.g. it can tell a
  formal-but-human academic paragraph from a formal AI one by content plausibility
  and voice).
- **Blind spot:** It is itself an LLM — susceptible to prompt-insensitive
  overconfidence, to being fooled by lightly-edited AI text, and to bias against
  formal/non-native human writing (which "reads AI" to a model too). It is also
  non-deterministic and adds latency + an external dependency. We reduce variance
  by pinning `temperature=0` and requesting structured JSON.

### Signal 2 — Stylometric heuristics (pure Python)

Computes three statistical properties and folds them into one 0–1 AI-likelihood.

- **(a) Sentence-length burstiness** — coefficient of variation (std/mean) of
  per-sentence word counts. *Why it differs:* humans mix long and short sentences
  (high variation); AI tends toward uniform, medium-length sentences (low
  variation). Low CV → higher AI-likelihood.
- **(b) Informality / contraction density** — contractions per sentence + a
  lowercase-sentence-start ratio. *Why it differs:* casual human writing uses
  contractions ("won't", "i've") and loose capitalization; default AI output is
  more formal. Low informality → higher AI-likelihood.
- **(c) Transition/hedge-phrase density** — occurrences of characteristic AI
  connective phrases ("furthermore", "moreover", "it is important to note",
  "essential", "stakeholders", "in conclusion") per 100 words. *Why it differs:*
  AI over-uses balanced connective scaffolding. High density → higher
  AI-likelihood.
- **Output shape:** `{ "stylometric_score": float in [0,1], "metrics": {cv, informality, transition_density} }`.
- **Combination within the signal:** `0.40·burst + 0.35·(1−informality) + 0.25·transition`.
- **Blind spot:** It measures form, not meaning. It **false-positives on formal
  human writing** (academic prose, non-native English, legal text — all uniform
  and contraction-free) and **on repetitive/poetic text**. It is unreliable on
  short inputs (too few sentences to estimate variance). It says nothing about
  whether the content is true or plausible.

---

## 3. Uncertainty representation

- The combined score is a single continuous axis, **`ai_probability` ∈ [0,1]**,
  where 0 = confidently human and 1 = confidently AI. `0.5` is maximum
  uncertainty. Reported **`confidence` = this combined score** (matching the
  audit-log convention `attribution: likely_ai, confidence: 0.78`). Directional
  certainty, when we want it, is `|score − 0.5| · 2`.
- **What 0.6 means:** "The combined evidence leans toward AI, but not strongly —
  this is in the uncertain band and should not be treated as a confident call."
  A 0.6 is deliberately *not* a verdict; the label says so in words.
- **Mapping raw signals → calibrated score:** weighted average, LLM weighted
  higher because it is the more reliable single signal:
  `ai_probability = 0.65 · llm_score + 0.35 · stylometric_score`.
- **Short-text guard:** inputs under ~40 words can't support stable stylometrics,
  so we pull the combined score toward 0.5 (widen uncertainty) and note it.
- **Thresholds (three bands, not a binary flip at 0.5):**

  | Combined score        | Attribution     |
  |-----------------------|-----------------|
  | `>= 0.65`             | `likely_ai`     |
  | `0.35 – 0.649…`       | `uncertain`     |
  | `< 0.35`              | `likely_human`  |

---

## 4. Transparency label design (exact text)

`{pct}` is a whole-number percentage derived from the score. Labels differ by
band — never a constant string.

**High-confidence AI** (`score >= 0.65`):
> 🤖 **Likely AI-generated.** Our analysis indicates this text was probably
> produced with substantial help from an AI system (AI-likelihood: **{pct}%**).
> Two independent signals — a language-model assessment and a stylometric
> analysis — point the same way. This is an automated estimate, not proof. If you
> wrote this yourself, you can appeal this label.

**High-confidence human** (`score < 0.35`):
> ✍️ **Likely human-written.** Our analysis found the natural variability and
> stylistic irregularity typical of human writing (AI-likelihood: **{pct}%**).
> This is an automated estimate, not proof of authorship.

**Uncertain** (`0.35 <= score < 0.65`):
> ❓ **Uncertain.** Our two signals disagreed or landed in the middle
> (AI-likelihood: **{pct}%**). We can't make a confident call about this text's
> origin — treat this as inconclusive rather than as evidence either way. If a
> label matters for your use, a human should review it.

---

## 5. Appeals workflow

- **Who:** the creator of a submission (identified by the `content_id` returned
  at submission time). No auth in this coursework build; a real system would bind
  the appeal to the authenticated `creator_id`.
- **What they provide:** `content_id` and free-text `creator_reasoning` (e.g. "I
  wrote this myself; I'm a non-native speaker and write formally").
- **What the system does:** looks up the submission; if found, sets its status
  `classified → under_review`, stores the reasoning and an appeal timestamp, and
  writes an audit-log entry that carries the *original* attribution/confidence
  plus the appeal reasoning. Returns a confirmation. No automated
  re-classification.
- **What a human reviewer sees:** the appeal queue via `GET /log` — each appealed
  item shows original text metadata, both signal scores, the combined
  attribution, and the creator's reasoning, so a reviewer can judge in context.

---

## 6. Anticipated edge cases

1. **Formal / non-native-English human writing** (e.g. the monetary-policy
   paragraph): uniform sentence lengths, no contractions, formal connectives →
   the *stylometric* signal scores it high (AI). The LLM may partially rescue it,
   so it should land in **uncertain**, not a confident false "AI". This is the
   canonical false-positive we design the appeal flow around.
2. **Poetry / repetitive or list-like text:** short uniform lines and repeated
   vocabulary drive burstiness down and look AI-like to stylometrics, even though
   the LLM may recognize creative human voice. Likely misclassified toward AI.
3. **Very short submissions** (a sentence or two): too little data for stable
   variance/diversity estimates. Handled by the short-text guard that widens
   uncertainty.
4. **Lightly-edited AI output** (human tweaks a few sentences): should sit
   **mid-range** — exactly the case the "uncertain" band exists for.

### False-positive trace (observed, not hypothetical)

A writer submits a formal, correct paragraph on monetary policy. In testing this
produced stylometric → 0.64 (uniform, no contractions) **and** LLM → 0.80 (even
the model reads formal prose as machine-like), combining to **0.75 → likely_ai**.
This is a real, confident false positive — and it is exactly why the appeal path
exists. The creator disagrees, calls `POST /appeal` with reasoning ("I wrote this;
I'm a non-native speaker who writes formally"); the item flips to `under_review`
and enters the human-review queue with both scores visible. The system never
claims certainty (the label always says "automated estimate, not proof"), and the
appeal gives the human recourse the automated score cannot. This case is carried
into the README's *Known limitations* section rather than hidden.

---

## 7. API surface (contract)

| Method & path | Accepts | Returns |
|---|---|---|
| `POST /submit` | `{ "text": str, "creator_id": str }` | `{ content_id, attribution, confidence, label, signals: { llm_score, stylometric_score, llm_rationale, stylometric_metrics }, status }` |
| `POST /appeal` | `{ "content_id": str, "creator_reasoning": str }` | `{ content_id, status, message }` |
| `GET /log?limit=N` | query param `limit` (default 20) | `{ "entries": [ … ] }` most-recent-first |
| `GET /health` | — | `{ "status": "ok" }` |

Audit-log entry shape:
```json
{
  "content_id": "3f7a2b1e-…",
  "creator_id": "test-user-1",
  "timestamp": "2026-07-01T14:32:10.123Z",
  "event": "classified | appealed",
  "attribution": "likely_ai",
  "confidence": 0.78,
  "llm_score": 0.81,
  "stylometric_score": 0.72,
  "status": "classified | under_review",
  "appeal_reasoning": null
}
```

---

## 8. Architecture diagram

```
SUBMISSION FLOW
                                        ┌─────────────────────────────┐
 client                                 │        Provenance Guard      │
   │  POST /submit                       │                             │
   │  {text, creator_id}                 │                             │
   ▼                                     │                             │
 [Rate limiter] ──429 if over quota──▶ (reject)                        │
   │  raw text                                                         │
   ├───────────────▶ [Signal 1: Groq LLM] ── llm_score(0-1)+rationale ─┤
   │  raw text                                                         │
   ├───────────────▶ [Signal 2: Stylometry] ── stylometric_score(0-1) ─┤
   │                                                                    │
   ▼  llm_score, stylometric_score                                     │
 [Confidence scorer] ── combined ai_probability(0-1) + attribution ────┤
   │  score + attribution                                              │
   ▼                                                                    │
 [Label generator] ── transparency label text ─────────────────────────┤
   │  content_id, scores, label, status=classified                     │
   ├───────────────▶ [SQLite: submissions + audit_log]                 │
   ▼                                                                    │
 response {content_id, attribution, confidence, label, signals}        │
                                                                        │
APPEAL FLOW                                                             │
 client                                                                 │
   │  POST /appeal {content_id, creator_reasoning}                     │
   ▼                                                                    │
 [Lookup submission] ── status: classified ──▶ update ──▶ under_review ─┤
   │  original attribution/confidence + reasoning                      │
   ├───────────────▶ [SQLite audit_log: event=appealed]               │
   ▼                                                                    │
 response {content_id, status=under_review, message}                   │
                                        └─────────────────────────────┘
```

**Narrative:** In the *submission flow* raw text fans out to two independent
signals; their scores merge in the confidence scorer into one `ai_probability`,
which drives both the attribution band and the transparency label before the
whole decision is persisted and returned. In the *appeal flow* a `content_id`
looks up the stored decision, flips its status to `under_review`, and logs the
appeal beside the original scores so a human can review it in context.

---

## 9. AI Tool Plan

### M3 — submission endpoint + Signal 1
- **Spec provided to AI:** §2 (Signal 1), §7 (API contract), §8 (diagram).
- **Ask for:** Flask app skeleton with `POST /submit` route stub + the Groq LLM
  signal function returning `{ai_probability, rationale}`.
- **Verify:** call the signal function directly on 3 test strings and inspect the
  JSON before wiring it into the route; confirm the route returns the contracted
  fields (`content_id`, `attribution`, placeholder `confidence`, `label`).

### M4 — Signal 2 + confidence scoring
- **Spec provided to AI:** §2 (Signal 2), §3 (uncertainty/thresholds), §8.
- **Ask for:** the stylometric signal function + the `combine_scores` function
  implementing the §3 weights and bands.
- **Verify:** run the 4 calibration inputs (clear AI, clear human, formal human,
  lightly-edited AI); confirm scores vary meaningfully and match the bands. Print
  each signal separately to catch a misbehaving one. Check generated thresholds
  match §3 exactly (AI code sometimes silently diverges).

### M5 — production layer
- **Spec provided to AI:** §4 (label variants), §5 (appeals), §8.
- **Ask for:** `generate_label(score)` mapping to the three exact variants + the
  `POST /appeal` endpoint.
- **Verify:** submit inputs that reach all three bands and confirm each label
  text is reachable; file an appeal with a real `content_id` and confirm status
  becomes `under_review` and the appeal shows in `GET /log`.
