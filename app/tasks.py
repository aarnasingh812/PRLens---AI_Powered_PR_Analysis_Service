import logging

from redis.exceptions import RedisError

from app.celery_app import app
from app.manual_jobs import discard_job_token, load_job_token
from app.utils.github import analyse_pr

logger = logging.getLogger(__name__)


@app.task(bind=True, track_started=True)
def analyse_repo_task(self, repo_url: str, pr_number: int, github_token=None, *, use_stored_token=False):
    # The positional token is retained for tasks queued by older API processes.
    task_id = self.request.id
    if use_stored_token:
        github_token = load_job_token(task_id)
    try:
        return {"task_id": task_id, **analyse_pr(repo_url, pr_number, github_token)}
    finally:
        if use_stored_token:
            try:
                discard_job_token(task_id)
            except RedisError:
                logger.warning("Could not discard the encrypted token for task %s; it will expire", task_id)
