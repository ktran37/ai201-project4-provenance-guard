"""Provenance Guard — Flask application.

Endpoints (see planning.md §7):
  POST /submit  — classify text with two signals, label it, log it.
  POST /appeal  — a creator contests a classification; status -> under_review.
  GET  /log     — most-recent audit-log entries (documentation / review queue).
  GET  /health  — liveness check.
"""

import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

import signals
import storage

load_dotenv()

app = Flask(__name__)

# Rate limiting. In-memory storage is fine for local/dev (planning.md / README).
# 10/minute: a real writer submits a handful of drafts, not a flood.
# 100/day:   generous daily ceiling that still stops a runaway script.
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

storage.init_db()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute;100 per day")
def submit():
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    creator_id = (body.get("creator_id") or "").strip()

    if not text:
        return jsonify({"error": "Field 'text' is required and must be non-empty."}), 400
    if not creator_id:
        return jsonify({"error": "Field 'creator_id' is required."}), 400

    # Signal 1 — LLM (Groq)
    llm = signals.llm_signal(text)
    # Signal 2 — stylometric heuristics
    stylo = signals.stylometric_signal(text)

    # Combine into one calibrated confidence score + attribution band.
    scored = signals.combine_scores(
        llm_score=llm["ai_probability"],
        stylometric_score=stylo["stylometric_score"],
        word_count=stylo["metrics"]["word_count"],
    )
    label = signals.generate_label(scored["confidence"], scored["attribution"])

    content_id = str(uuid.uuid4())
    created_at = _now_iso()

    storage.create_submission(
        {
            "content_id": content_id,
            "creator_id": creator_id,
            "text": text,
            "attribution": scored["attribution"],
            "confidence": scored["confidence"],
            "llm_score": round(llm["ai_probability"], 4),
            "stylometric_score": stylo["stylometric_score"],
            "status": "classified",
            "created_at": created_at,
        }
    )

    return jsonify(
        {
            "content_id": content_id,
            "attribution": scored["attribution"],
            "confidence": scored["confidence"],
            "label": label,
            "status": "classified",
            "signals": {
                "llm_score": round(llm["ai_probability"], 4),
                "llm_rationale": llm["rationale"],
                "llm_available": llm["ok"],
                "stylometric_score": stylo["stylometric_score"],
                "stylometric_metrics": stylo["metrics"],
            },
            "short_text_adjustment": scored["short_text_adjustment"],
        }
    )


@app.route("/appeal", methods=["POST"])
@limiter.limit("20 per minute;200 per day")
def appeal():
    body = request.get_json(silent=True) or {}
    content_id = (body.get("content_id") or "").strip()
    reasoning = (body.get("creator_reasoning") or "").strip()

    if not content_id:
        return jsonify({"error": "Field 'content_id' is required."}), 400
    if not reasoning:
        return jsonify({"error": "Field 'creator_reasoning' is required."}), 400

    updated = storage.record_appeal(content_id, reasoning, _now_iso())
    if updated is None:
        return jsonify({"error": f"No submission found for content_id '{content_id}'."}), 404

    return jsonify(
        {
            "content_id": content_id,
            "status": updated["status"],
            "message": (
                "Appeal received. This submission has been marked 'under_review' "
                "and placed in the human-review queue alongside its original "
                "classification. No automated re-classification is performed."
            ),
        }
    )


@app.route("/log", methods=["GET"])
def log():
    try:
        limit = int(request.args.get("limit", 20))
    except ValueError:
        limit = 20
    limit = max(1, min(limit, 200))
    return jsonify({"entries": storage.get_log(limit)})


@app.errorhandler(429)
def ratelimit_handler(e):
    return jsonify({"error": "Rate limit exceeded.", "detail": str(e.description)}), 429


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
