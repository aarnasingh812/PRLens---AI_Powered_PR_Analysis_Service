import hmac
import os
from typing import Annotated, Optional
from uuid import UUID, uuid4

from celery.exceptions import BackendError, OperationalError
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, SecretStr, field_validator
from redis.exceptions import RedisError

from app.manual_jobs import JOB_TTL_SECONDS, job_exists, register_job
from app.tasks import analyse_repo_task
from app.github_app.webhook import router as github_webhook_router
from app.utils.github import ManualReviewError, get_owner_and_repo

app = FastAPI(
    title="PRLens",
    description="An intelligent LLM-powered Pull Request analysis service using Gemini, Celery, and Redis.",
    version="2.0.0",
)
app.include_router(github_webhook_router)


class AnalysePRRequest(BaseModel):
    repo_url: str
    pr_number: Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
    github_token: Optional[SecretStr] = None

    @field_validator("repo_url")
    @classmethod
    def validate_repo_url(cls, url):
        owner, repo = get_owner_and_repo(url)
        return f"https://github.com/{owner}/{repo}"


def require_manual_access(x_prlens_api_key: Optional[str] = Header(default=None)):
    key = os.getenv("PRLENS_MANUAL_API_KEY")
    if key:
        if not hmac.compare_digest(key.encode(), (x_prlens_api_key or "").encode()):
            raise HTTPException(401, "Invalid API key")
    elif os.getenv("PRLENS_GITHUB_WEBHOOK_SECRET"):
        raise HTTPException(404)


@app.post("/start_task/", summary="Start a PR analysis task", dependencies=[Depends(require_manual_access)])
def start_task_endpoint(task_request: AnalysePRRequest):
    task_id = str(uuid4())
    token = task_request.github_token.get_secret_value() if task_request.github_token else None
    try:
        register_job(task_id, token)
        analyse_repo_task.apply_async(
            (task_request.repo_url, task_request.pr_number),
            {"use_stored_token": bool(token)},
            task_id=task_id,
            expires=JOB_TTL_SECONDS,
        )
    except ManualReviewError as error:
        raise HTTPException(503, str(error)) from None
    except (BackendError, OperationalError, RedisError):
        raise HTTPException(503, "The review queue is unavailable. Retry shortly.") from None
    return {"task_id": task_id, "status": "task started"}


@app.get("/task_status/{task_id}/", summary="Poll task status and result", dependencies=[Depends(require_manual_access)])
def task_status_endpoint(task_id: UUID):
    task_id = str(task_id)
    try:
        result = analyse_repo_task.AsyncResult(task_id)
        state = result.state
        if state == "PENDING" and not job_exists(task_id):
            raise HTTPException(404, "Unknown or expired review task")
        response = {"task_id": task_id, "status": state}
        if state == "SUCCESS":
            response["result"] = result.result
        elif state == "FAILURE":
            error = result.result
            response["error"] = str(error) if isinstance(error, ManualReviewError) else "Review task failed"
    except (BackendError, OperationalError, RedisError):
        raise HTTPException(503, "The review status is unavailable. Retry shortly.") from None
    return response
