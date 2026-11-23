import os

from cryptography.fernet import Fernet, InvalidToken

from app.celery_app import app
from app.utils.github import ManualReviewError

JOB_TTL_SECONDS = 24 * 60 * 60
SUBMITTED = b"1"


def job_key(task_id):
    return f"prlens:manual:{task_id}"


def token_cipher():
    try:
        return Fernet(os.environ["PRLENS_MANUAL_TOKEN_KEY"].encode())
    except (KeyError, ValueError):
        raise ManualReviewError("Manual GitHub tokens require a valid PRLENS_MANUAL_TOKEN_KEY") from None


def register_job(task_id, token):
    value = token_cipher().encrypt(token.encode()) if token else SUBMITTED
    app.backend.client.set(job_key(task_id), value, ex=JOB_TTL_SECONDS)


def job_exists(task_id):
    return app.backend.client.exists(job_key(task_id))


def load_job_token(task_id):
    value = app.backend.client.get(job_key(task_id))
    if not value or value == SUBMITTED:
        raise ManualReviewError("The GitHub token for this task has expired. Submit the review again.")
    try:
        return token_cipher().decrypt(value).decode()
    except InvalidToken:
        raise ManualReviewError("The GitHub token could not be read. Check the worker configuration.") from None


def discard_job_token(task_id):
    app.backend.client.set(job_key(task_id), SUBMITTED, xx=True, keepttl=True)
