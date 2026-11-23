import json
import re
from urllib.parse import urlsplit

import httpx
import requests
from google.genai import errors

from app.github_app.analysis import excluded, screen
from app.github_app.github import (
    Revision,
    github_request,
    list_pr_files,
    repository_allowed,
    repository_is_private,
)

from .ai_agent import analyze_code_with_llm

GITHUB_MAX_FILE_PAGES = 30
REPO_PATH = re.compile(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)(?:/pull/[1-9][0-9]*)?/?")


class ManualReviewError(Exception):
    pass


def get_owner_and_repo(url):
    parsed = urlsplit(url)
    match = REPO_PATH.fullmatch(parsed.path)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or not match:
        raise ValueError("Use an HTTPS GitHub repository or pull request URL")
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if repo in {"", ".", ".."}:
        raise ValueError("A GitHub repository name is required")
    return owner, repo


def check_repository_policy(pull):
    repository = pull["base"]["repo"]
    if not repository_allowed(repository["id"], repository_is_private(repository)):
        raise ManualReviewError("This repository is disabled or has not opted in to Gemini reviews")
    return repository["id"]


def fetch_pr_files(repo_url, pr_number, github_token=None):
    owner, repo = get_owner_and_repo(repo_url)
    path = f"/repos/{owner}/{repo}/pulls/{pr_number}"
    pull = github_request("GET", path, github_token).json()
    revision = Revision.from_pull(pull)
    repository_id = check_repository_policy(pull)

    files, partial = list_pr_files(path, github_token, GITHUB_MAX_FILE_PAGES)
    latest = github_request("GET", path, github_token).json()
    if check_repository_policy(latest) != repository_id or Revision.from_pull(latest) != revision:
        raise ManualReviewError("The pull request changed while fetching its diff. Submit it again.")
    return revision, files, partial or len(files) < pull["changed_files"]


def analyse_pr(repo_url, pr_number, github_token=None):
    try:
        revision, files, partial = fetch_pr_files(repo_url, pr_number, github_token)
    except requests.HTTPError as error:
        status = getattr(error.response, "status_code", "unknown")
        raise ManualReviewError(f"GitHub could not load the PR (HTTP {status})") from None
    except requests.RequestException:
        raise ManualReviewError("GitHub could not load the PR. Check connectivity and retry.") from None

    results, file_errors, skipped = [], [], []
    for file in files:
        filename = file["filename"]
        if excluded(filename):
            skipped.append({"filename": filename, "reason": "out_of_scope"})
            continue

        screening = screen([file])
        partial |= screening.partial
        if not screening.chunks:
            skipped.append({"filename": filename, "reason": "diff_unavailable"})
            partial = True
            continue

        diff = "\n\n".join(chunk["diff"] for chunk in screening.chunks)
        try:
            findings = analyze_code_with_llm(diff, filename)
            issues = json.loads(findings)
            if not isinstance(issues, dict) or not isinstance(issues.get("issues"), list):
                raise ValueError("Invalid review output")
        except (errors.APIError, httpx.HTTPError, ValueError) as error:
            file_errors.append({"filename": filename, "error": type(error).__name__})
            continue
        results.append({"filename": filename, "results": findings})

    if file_errors and not results:
        raise ManualReviewError(f"Gemini analysis failed for all {len(file_errors)} eligible files")

    return {
        "head_sha": revision.head_sha,
        "base_sha": revision.base_sha,
        "results": results,
        "partial": partial or bool(file_errors),
        "file_errors": file_errors,
        "skipped": skipped,
    }
