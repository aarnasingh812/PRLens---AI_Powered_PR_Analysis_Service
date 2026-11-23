import logging
import os
import time
from datetime import datetime, timezone

import httpx
import psycopg
import requests
from google.genai import types
from psycopg.types.json import Jsonb

from app.celery_app import app

from .analysis import Findings, ModelReview, screen, select_comments
from .github import PullRequest, repository_allowed
from .store import connect, dispatch_due, get_run, record_usage, reserve_usage

logger = logging.getLogger(__name__)
MAX_DELIVERY_ATTEMPTS = 4
PUBLICATION_RECONCILIATION_SECONDS = 90


class RetryReview(Exception):
    def __init__(self, message, delay=None):
        super().__init__(message)
        self.delay = delay


class PublicationUncertain(RetryReview):
    pass


def response_details(error):
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None) or getattr(error, "code", None)
    return status if isinstance(status, int) else None, getattr(response, "headers", {}) or {}


def rate_limited(error, status, headers):
    if status == 429:
        return True
    if status != 403:
        return False
    if "Retry-After" in headers or headers.get("X-RateLimit-Remaining") == "0":
        return True
    if isinstance(error, requests.HTTPError) and error.response is not None:
        try:
            payload = error.response.json()
        except ValueError:
            return False
        return isinstance(payload, dict) and "secondary rate limit" in str(payload.get("message", "")).lower()
    return False


def retry_delay(error, attempt):
    if isinstance(error, RetryReview) and error.delay is not None:
        return error.delay
    status, headers = response_details(error)
    if isinstance(error, (
        RetryReview, httpx.TransportError, requests.ConnectionError, requests.Timeout, psycopg.OperationalError,
    )):
        return 30 * attempt
    if rate_limited(error, status, headers) or (status is not None and status >= 500):
        retry_after = headers.get("Retry-After", "")
        reset_at = headers.get("X-RateLimit-Reset", "")
        reset_delay = 0
        if headers.get("X-RateLimit-Remaining") == "0" and reset_at.isdecimal():
            reset_delay = int(reset_at) - int(time.time()) + 1
        return max(60 * attempt, int(retry_after) if retry_after.isdecimal() else 0, reset_delay)
    return None


def update_run(db, run_id, state, partial):
    db.execute(
        "UPDATE github_review_run SET state = %s, coverage_partial = %s WHERE id = %s",
        (state, partial, run_id),
    )


def finish_screening(db, run_id, state, partial, fingerprints):
    db.execute(
        """
        UPDATE github_review_run SET state = %s, coverage_partial = %s,
            finding_fingerprints = %s, reviewed_at = now() WHERE id = %s
        """,
        (state, partial, fingerprints, run_id),
    )


def save_published(db, run_id, github_review_id):
    db.execute(
        """
        UPDATE github_review_run SET state = 'published', github_review_id = %s,
            publication_payload = NULL, publication_retry_at = NULL WHERE id = %s
        """,
        (github_review_id, run_id),
    )


def review_marker(run_id):
    return f"<!-- prlens-run:{run_id} -->"


def reconcile_publications(db, pull, target):
    pending = db.execute(
        """
        SELECT id FROM github_review_run
        WHERE (installation_id, repository_id, pr_number) = (%s, %s, %s) AND state = 'publishing'
        """,
        target,
    ).fetchall()
    if pending:
        markers = {review_marker(row["id"]): row["id"] for row in pending}
        for run_id, github_review_id in pull.find_reviews(markers).items():
            save_published(db, run_id, github_review_id)
        db.execute(
            """
            UPDATE github_review_run SET state = CASE WHEN publication_payload IS NULL
                THEN 'running' ELSE 'ready_to_publish' END, publication_retry_at = NULL
            WHERE (installation_id, repository_id, pr_number) = (%s, %s, %s)
              AND state = 'publishing' AND (publication_retry_at IS NULL OR publication_retry_at <= now())
            """,
            target,
        )


def publish_run(db, pull, revision, run, attempt):
    run_id = run["id"]
    retry_at = run["publication_retry_at"]
    if retry_at is not None:
        delay = int((retry_at - datetime.now(timezone.utc)).total_seconds()) + 1
        if delay > 0:
            raise PublicationUncertain("Publication is waiting for reconciliation or backoff", delay)
    if run["state"] == "publishing":
        raise PublicationUncertain("Publication still needs reconciliation", delay=1)
    if pull.revision() != revision:
        raise RetryReview("PR changed before publication")

    payload = run["publication_payload"]
    db.execute(
        """
        UPDATE github_review_run SET state = 'publishing',
            publication_retry_at = now() + %s * interval '1 second' WHERE id = %s
        """,
        (PUBLICATION_RECONCILIATION_SECONDS, run_id),
    )
    try:
        github_review_id = pull.publish(revision, payload["summary"], payload["comments"])
    except requests.HTTPError as error:
        status, headers = response_details(error)
        if rate_limited(error, status, headers):
            delay = retry_delay(error, attempt)
            db.execute(
                """
                UPDATE github_review_run SET state = 'ready_to_publish',
                    publication_retry_at = now() + %s * interval '1 second' WHERE id = %s
                """,
                (delay, run_id),
            )
            raise RetryReview("GitHub rate limited publication", delay) from error
        if status is not None and 400 <= status < 500:
            db.execute(
                """
                UPDATE github_review_run SET state = 'failed_publication',
                    publication_payload = NULL, publication_retry_at = NULL WHERE id = %s
                """,
                (run_id,),
            )
            return "failed_publication"
        raise PublicationUncertain("GitHub publication outcome is unknown") from error
    except (requests.RequestException, KeyError, ValueError) as error:
        raise PublicationUncertain("GitHub publication outcome is unknown") from error
    save_published(db, run_id, github_review_id)
    return "published"


def review_delivery(db, delivery):
    pull = PullRequest(delivery)
    if not repository_allowed(pull.repository_id, pull.private):
        return "repository_disabled"
    target = delivery["installation_id"], delivery["repository_id"], delivery["pr_number"]
    reconcile_publications(db, pull, target)
    revision = pull.revision()
    if revision is None:
        return "closed"

    run = get_run(db, delivery, revision)
    run_id = run["id"]
    if run["state"] in {"ready_to_publish", "publishing"}:
        return publish_run(db, pull, revision, run, delivery["attempts"])
    if run["state"] not in {"running", "skipped_budget", "skipped_pr_call_limit"}:
        return run["state"]

    files, partial = pull.files()
    if pull.revision() != revision:
        raise RetryReview("PR changed during diff fetch")
    screening = screen(files, partial)
    if not screening.chunks:
        state = "skipped_unavailable" if screening.partial else "skipped_scope"
        finish_screening(db, run_id, state, screening.partial, [])
        return state

    model = ModelReview(screening.chunks)
    reservation, reason = reserve_usage(
        db, run, model.reservation(),
        int(os.getenv("PRLENS_MONTHLY_BUDGET_MICRODOLLARS", "2000000")),
        int(os.getenv("PRLENS_MAX_CALLS_PER_PR", "12")),
    )
    if reservation is None:
        update_run(db, run_id, reason, True)
        return reason

    completion = model.request()
    usage = completion.usage_metadata
    if usage is not None and usage.prompt_token_count is not None and usage.total_token_count is not None:
        input_tokens = usage.prompt_token_count
        output_tokens = max(
            usage.total_token_count - input_tokens,
            (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0),
        )
        record_usage(db, reservation, model.cost(input_tokens, output_tokens), input_tokens, output_tokens)
    candidates = completion.candidates
    content = completion.text if candidates and candidates[0].finish_reason == types.FinishReason.STOP else None
    if not content:
        update_run(db, run_id, "failed_model_output", True)
        return "failed_model_output"
    try:
        findings = Findings.model_validate_json(content).findings
    except ValueError:
        update_run(db, run_id, "failed_model_output", True)
        return "failed_model_output"

    previous = db.execute(
        """
        SELECT finding_fingerprints FROM github_review_run
        WHERE (installation_id, repository_id, pr_number) = (%s, %s, %s) AND id <> %s
          AND state IN ('published', 'quiet', 'skipped_scope')
        ORDER BY reviewed_at DESC NULLS LAST, id DESC LIMIT 1
        """,
        (*target, run_id),
    ).fetchone()
    comments, fingerprints = select_comments(
        findings, screening.anchors, set(previous["finding_fingerprints"]) if previous else set(),
        screening.partial,
    )
    if pull.revision() != revision:
        raise RetryReview("PR changed during analysis")
    if not comments:
        finish_screening(db, run_id, "quiet", screening.partial, fingerprints)
        return "quiet"

    summary = "PRLens flagged potential bugs in the changed lines below."
    if screening.partial:
        summary += " Review coverage was partial."
    payload = {"summary": f"{summary}\n\n{review_marker(run_id)}", "comments": comments}
    db.execute(
        """
        UPDATE github_review_run SET state = 'ready_to_publish', coverage_partial = %s,
            finding_fingerprints = %s, publication_payload = %s, publication_retry_at = NULL,
            reviewed_at = now() WHERE id = %s
        """,
        (screening.partial, fingerprints, Jsonb(payload), run_id),
    )
    return publish_run(db, pull, revision, {
        "id": run_id, "state": "ready_to_publish", "publication_payload": payload, "publication_retry_at": None,
    }, delivery["attempts"])


@app.task(ignore_result=True)
def process_github_delivery(delivery_id):
    with connect() as db:
        delivery = db.execute(
            "SELECT * FROM github_delivery WHERE id = %s AND processed_at IS NULL",
            (delivery_id,),
        ).fetchone()
        if not delivery:
            return
        # The connection owns the lock for the entire review and releases it on exit.
        lock = f"prlens:pr:{delivery['repository_id']}:{delivery['pr_number']}"
        locked = db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked", (lock,),
        ).fetchone()["locked"]
        if not locked:
            return
        db.execute(
            """
            UPDATE github_delivery SET processed_at = now(), outcome = 'failed:attempt_limit'
            WHERE id = %s AND processed_at IS NULL AND attempts >= %s
            """,
            (delivery_id, MAX_DELIVERY_ATTEMPTS),
        )
        delivery = db.execute(
            """
            UPDATE github_delivery SET attempts = attempts + 1, retry_not_before = NULL
            WHERE id = %s AND processed_at IS NULL AND (retry_not_before IS NULL OR retry_not_before <= now())
            RETURNING *
            """,
            (delivery_id,),
        ).fetchone()
        if not delivery:
            return

        attempt = delivery["attempts"]
        try:
            outcome = review_delivery(db, delivery)
        except Exception as error:
            delay = retry_delay(error, attempt)
            if delay is not None and attempt < MAX_DELIVERY_ATTEMPTS:
                db.execute(
                    """
                    UPDATE github_delivery SET next_dispatch_at = now() + %s * interval '1 second',
                        retry_not_before = now() + %s * interval '1 second' WHERE id = %s
                    """,
                    (delay, delay, delivery_id),
                )
                return
            outcome = f"failed:{type(error).__name__}"
        if outcome.startswith("failed"):
            logger.warning("GitHub delivery %s finished with %s", delivery_id, outcome)
        db.execute(
            "UPDATE github_delivery SET processed_at = now(), outcome = %s WHERE id = %s",
            (outcome, delivery_id),
        )


@app.task(ignore_result=True)
def dispatch_github_deliveries():
    dispatch_due(process_github_delivery.delay)
