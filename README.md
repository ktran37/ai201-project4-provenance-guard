# Provenance Guard

A small Flask service that estimates whether a piece of text was AI-generated,
attaches a plain-language **transparency label**, records every decision in a
structured **audit log**, and lets creators **appeal** a classification they
believe is wrong. Detection uses **two independent signals** — a semantic
language-model judgment (Groq) and a structural stylometric analysis — combined
into a single calibrated confidence score.

> The full design spec, written before any code, is in
> [planning.md](planning.md). This README is the canonical record of what was
> built and why.

---

## Setup & run

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Put your Groq key in .env (already gitignored):
echo "GROQ_API_KEY=your_key_here" > .env

python app.py                        # serves on http://127.0.0.1:5000
```

If `GROQ_API_KEY` is missing, the LLM signal degrades gracefully to a neutral
0.5 and the stylometric signal still produces a decision (with a note in the
response), so the app never hard-crashes on a missing key.

**Files:** [app.py](app.py) (Flask routes + rate limiting) ·
[signals.py](signals.py) (both signals, scoring, labels) ·
[storage.py](storage.py) (SQLite submissions + audit log).

---

## Architecture overview — the path a submission takes

```
POST /submit {text, creator_id}
   │
   ▼
[Rate limiter]  ──► 429 if over quota
   │  raw text
   ├──► Signal 1: Groq LLM        ──► llm_score (0–1) + rationale
   ├──► Signal 2: Stylometry      ──► stylometric_score (0–1)
   │
   ▼  both scores
[Confidence scorer]  ──► combined ai_probability (0–1) ──► attribution band
   │
   ▼
[Label generator]    ──► one of three transparency-label variants
   │
   ├──► [SQLite] persist submission (status=classified) + audit-log entry
   ▼
response {content_id, attribution, confidence, label, signals}
```

Raw text fans out to two independent signals; their scores merge into one
`ai_probability`, which drives both the attribution band (`likely_ai` /
`uncertain` / `likely_human`) and the transparency label. The whole decision is
persisted and returned with a `content_id`. An **appeal** (`POST /appeal`) looks
that `content_id` up, flips its status to `under_review`, and logs the appeal
beside the original scores for a human reviewer. See
[planning.md §8](planning.md) for the full diagram including the appeal flow.

### API

| Method & path | Accepts | Returns |
|---|---|---|
| `POST /submit` | `{text, creator_id}` | `content_id, attribution, confidence, label, signals{…}` |
| `POST /appeal` | `{content_id, creator_reasoning}` | `content_id, status, message` |
| `GET /log?limit=N` | query `limit` (default 20) | `{entries: […]}` newest-first |
| `GET /health` | — | `{status: "ok"}` |

---

## Detection signals

Two signals were chosen to be **genuinely independent**: one measures *meaning*,
the other measures *form*. They fail in different ways, so combining them is more
informative than either alone.

### Signal 1 — LLM classification (Groq, `llama-3.3-70b-versatile`)

- **Measures:** holistic semantic/stylistic coherence — does the prose read
  "too smooth", evenly hedged, and voiceless? The model returns
  `{ai_probability, rationale}` with `temperature=0` and enforced JSON output.
- **Why chosen:** a capable model captures things statistics can't — plausibility
  of content, presence of a personal voice, the overall *shape* of machine text.
- **What it misses:** it is itself an LLM. It can be overconfident, fooled by
  lightly-edited AI, and — importantly — it **reads formal or non-native human
  writing as AI** (see Known limitations). It is non-deterministic and adds
  latency + an external dependency.

### Signal 2 — Stylometric heuristics (pure Python)

Three computable statistics folded into one 0–1 AI-likelihood
(`0.40·burstiness + 0.35·formality + 0.25·transition-density`):

- **Sentence-length burstiness** — coefficient of variation of per-sentence word
  counts. Humans mix long and short sentences (high variation); AI trends uniform
  (low variation). *Low CV → more AI-like.*
- **Informality** — contractions per sentence + lowercase sentence-starts. Casual
  human writing uses "won't", "i've", loose capitalization; default AI is formal.
  *Low informality → more AI-like.*
- **Transition/hedge density** — characteristic AI scaffolding ("furthermore",
  "it is important to note", "stakeholders", "essential") per 100 words. *High
  density → more AI-like.*
- **What it misses:** it measures form, not meaning. It **false-positives on
  formal/academic/non-native human prose and on repetitive or poetic text**, and
  it is unreliable on very short inputs (too few sentences to estimate variance).
  It knows nothing about whether the content is true.

---

## Confidence scoring

The two signals are combined by a weighted average, with the LLM weighted higher
because it is the more reliable single signal:

```
ai_probability = 0.65 · llm_score + 0.35 · stylometric_score
```

`ai_probability ∈ [0,1]` is a single axis: 0 = confidently human, 1 = confidently
AI, **0.5 = maximum uncertainty**. A **short-text guard** pulls inputs under ~40
words toward 0.5, because stylometrics can't be trusted on a sentence or two. The
score maps to three bands (not a binary flip at 0.5):

| Combined score | Attribution |
|---|---|
| `>= 0.65` | `likely_ai` |
| `0.35 – 0.649` | `uncertain` |
| `< 0.35` | `likely_human` |

### Validation — the scores produce meaningful variation

Tested against four deliberately chosen inputs; combined scores span the full
range and match intuition (raw run captured during Milestone 4):

| Input | llm_score | stylometric | **combined** | attribution |
|---|---|---|---|---|
| Clearly AI ("transformative paradigm shift…") | 0.90 | 0.77 | **0.855** | likely_ai |
| Lightly-edited AI (remote-work reflection) | 0.70 | 0.52 | **0.568** | uncertain |
| Formal human (monetary policy) | 0.80 | 0.64 | **0.746** | likely_ai ⚠️ |
| Clearly human ("ok so i finally tried that ramen place…") | 0.20 | 0.21 | **0.185** | likely_human |

### Two example submissions with noticeably different confidence

**High-confidence case** — clearly AI-generated text scored **0.855 →
`likely_ai`** (both signals agreed: llm 0.90, stylometric 0.77).

**Lower-confidence case** — lightly-edited AI text scored **0.568 → `uncertain`**
(signals partly diverged: llm 0.70 but stylometric only 0.52). The ~0.29 gap
between these two shows the scoring is not a constant — it separates a confident
call from an inconclusive one, which is exactly what the `uncertain` band is for.

---

## Transparency label — the three variants (exact text)

The label returned by `/submit` changes with the score. `{pct}` is
`round(ai_probability × 100)`.

**High-confidence AI** (`score >= 0.65`):
> 🤖 Likely AI-generated. Our analysis indicates this text was probably produced
> with substantial help from an AI system (AI-likelihood: {pct}%). Two independent
> signals — a language-model assessment and a stylometric analysis — point the
> same way. This is an automated estimate, not proof. If you wrote this yourself,
> you can appeal this label.

**High-confidence human** (`score < 0.35`):
> ✍️ Likely human-written. Our analysis found the natural variability and
> stylistic irregularity typical of human writing (AI-likelihood: {pct}%). This is
> an automated estimate, not proof of authorship.

**Uncertain** (`0.35 <= score < 0.65`):
> ❓ Uncertain. Our two signals disagreed or landed in the middle (AI-likelihood:
> {pct}%). We can't make a confident call about this text's origin — treat this as
> inconclusive rather than as evidence either way. If a label matters for your
> use, a human should review it.

All three were confirmed reachable in testing (see the audit-log sample below).

---

## Rate limiting

Applied to `/submit` with Flask-Limiter (in-memory storage for local dev):

```python
@limiter.limit("10 per minute;100 per day")
```

**Reasoning:** a genuine writer checking their own drafts submits a handful of
pieces at a time, so **10/minute** comfortably covers real use while stopping a
script from hammering the (paid, rate-limited) Groq backend. **100/day** is a
generous per-caller ceiling that still caps a runaway loop or abusive client over
a full day. `/appeal` gets a looser `20/minute;200/day` since appeals are cheap
and shouldn't be throttled as aggressively as classification.

**Verified** — 12 rapid requests against the 10/minute limit:

```
request 1  -> 200      request 7  -> 200
request 2  -> 200      request 8  -> 200
request 3  -> 200      request 9  -> 200
request 4  -> 200      request 10 -> 200
request 5  -> 200      request 11 -> 429
request 6  -> 200      request 12 -> 429
```

The first 10 succeed; the 11th and 12th return `429 Rate limit exceeded`.

---

## Audit log (sample)

Every submission and appeal writes a structured JSON row (SQLite, surfaced via
`GET /log`). Real entries captured during testing — three classifications
spanning all three bands, plus an appeal:

```json
{
  "entries": [
    {
      "content_id": "f543a723-1a02-48c2-9aa2-08e6a3adc026",
      "creator_id": "mixed-1",
      "timestamp": "2026-07-01T06:34:26.230Z",
      "event": "appealed",
      "attribution": "uncertain",
      "confidence": 0.5681,
      "llm_score": 0.7,
      "stylometric_score": 0.518,
      "status": "under_review",
      "appeal_reasoning": "I wrote this myself from personal experience. I am a non-native English speaker and my writing style may appear more formal than typical."
    },
    {
      "content_id": "64a56695-ecf6-4176-be4f-e2def31f79c2",
      "creator_id": "ai-1",
      "timestamp": "2026-07-01T06:33:04.493Z",
      "event": "classified",
      "attribution": "likely_ai",
      "confidence": 0.8547,
      "llm_score": 0.9,
      "stylometric_score": 0.7707,
      "status": "classified",
      "appeal_reasoning": null
    },
    {
      "content_id": "2e2cd671-d624-4502-ac64-8012db65cfb0",
      "creator_id": "human-1",
      "timestamp": "2026-07-01T06:33:04.064Z",
      "event": "classified",
      "attribution": "likely_human",
      "confidence": 0.2035,
      "llm_score": 0.2,
      "stylometric_score": 0.21,
      "status": "classified",
      "appeal_reasoning": null
    }
  ]
}
```

The appealed entry carries the **original** attribution and both signal scores
next to the creator's reasoning, so a human reviewer sees the decision in context.

---

## Known limitations

**Formal / non-native-English human writing is misclassified as AI.** This is the
sharpest failure and it is observed, not hypothetical: the formal monetary-policy
paragraph scored **0.746 → `likely_ai`**. The stylometric signal flags it because
the properties it measures — uniform sentence length, no contractions, formal
connectives — are *exactly* the properties of careful academic or non-native
writing; the signal cannot tell "formal because a machine wrote it" from "formal
because the author writes that way." Worse, the LLM signal doesn't rescue it here
(it scored 0.80), because a model reads formal prose as machine-like too. Both
signals share this blind spot, so the combination doesn't cancel it out. This is
precisely why the system (a) never claims proof — every label says "automated
estimate" — and (b) provides the appeal path as human recourse.

**Poetry and repetitive text** would fail the same way: short, uniform lines and
repeated vocabulary drive burstiness down and look AI-like to stylometrics, even
when the LLM might recognize a creative human voice.

---

## Spec reflection

**One way the spec helped:** writing the three label variants *verbatim* in
[planning.md §4](planning.md) before any UI meant the label thresholds, the
scoring bands, and the label text were designed together as one contract. When I
implemented `generate_label()`, there was nothing to invent — I transcribed the
spec, and the band boundaries (0.35 / 0.65) already lined up with the label
wording ("disagreed or landed in the middle"). The spec turned a fuzzy "show a
label" task into a concrete mapping I could test directly.

**One way the implementation diverged:** the spec's false-positive trace
predicted the formal-human paragraph would land in **uncertain** (I assumed the
LLM would read it as ~0.45 human and pull the combined score down). In reality the
LLM scored it **0.80**, pushing the combined score to **0.746 → `likely_ai`** — a
confident false positive. Rather than tune the weights to force the "nicer"
outcome, I updated planning.md and the Known-limitations section to report the
real behavior, because the honest result is a *stronger* demonstration of why the
appeal mechanism exists than a tidy prediction would have been.

---

## AI usage

**1. Generating the stylometric signal + scoring skeleton.** I gave the AI the
detection-signals and uncertainty sections of planning.md plus the diagram and
asked it to draft `stylometric_signal()` and `combine_scores()`. It produced a
reasonable structure but initially used **type-token ratio** as a core metric. I
**overrode** that: on the short test samples TTR didn't separate the AI sample
from the casual-human sample (both had high diversity), so I replaced it with
**contraction/informality density**, which cleanly separates them, and kept
burstiness and transition-density. I also verified the generated thresholds
matched planning.md §3 exactly (0.35 / 0.65) rather than trusting them blind.

**2. Drafting the Flask routes and Groq prompt.** I directed the AI to generate
the `/submit` route and the Groq call. Two things I revised: (a) it wrote the LLM
call with no failure handling — I wrapped it to **degrade gracefully to a neutral
0.5** so a missing key or network error can't crash a submission; and (b) I added
`response_format={"type": "json_object"}` and `temperature=0` to make the LLM
signal parseable and repeatable, which the first draft omitted.

---

## Portfolio walkthrough

*(To record: a couple of minutes showing `/submit` producing each label variant,
an appeal flipping status to `under_review` in `GET /log`, and the 429 rate-limit
behavior — then a few words on the two-signal design and the formal-human false
positive. Link the video here.)*
