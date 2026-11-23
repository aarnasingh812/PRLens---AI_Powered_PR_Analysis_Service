import os
import time
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from urllib.parse import quote

import jwt
import requests

API = "https://api.github.com"
MAX_FILE_PAGES = 3


def github_request(method, path, token=None, **kwargs):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = requests.request(
        method, API + path, headers=headers,
        timeout=(3, 12),
        allow_redirects=False,
        **kwargs,
    )
    response.raise_for_status()
    if not response.ok or response.status_code >= 300:
        raise requests.HTTPError("Unexpected GitHub response", response=response)
    return response


def installation_token(installation_id, repository_id):
    app_id = os.environ["PRLENS_GITHUB_APP_ID"]
    key = Path(os.environ["PRLENS_GITHUB_PRIVATE_KEY_FILE"]).read_bytes()
    now = int(time.time())
    try:
        app_jwt = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app_id}, key, algorithm="RS256")
    except jwt.PyJWTError as error:
        raise ValueError("Invalid GitHub App private key") from error
    response = github_request(
        "POST", f"/app/installations/{installation_id}/access_tokens", app_jwt,
        json={"repository_ids": [repository_id], "permissions": {"pull_requests": "write"}},
    )
    return response.json()["token"]


@dataclass(frozen=True)
class Revision:
    base_ref: str
    base_sha: str
    head_sha: str

    @classmethod
    def from_pull(cls, pull):
        return cls(pull["base"]["ref"], pull["base"]["sha"], pull["head"]["sha"])


def repository_is_private(repo):
    return repo["private"] or repo.get("visibility", "public") != "public"


def repository_allowed(repository_id, private):
    disabled_ids = os.getenv("PRLENS_DISABLED_REPOSITORY_IDS", "").split(",")
    private_ids = os.getenv("PRLENS_GEMINI_PRIVATE_REPOSITORY_IDS", "").split(",")
    return str(repository_id) not in {value.strip() for value in disabled_ids} and (
        not private or str(repository_id) in {value.strip() for value in private_ids}
    )


def list_pr_files(path, token, max_pages):
    files = []
    for page in range(1, max_pages + 1):
        response = github_request(
            "GET", path + "/files", token, params={"per_page": 100, "page": page},
        )
        files.extend(response.json())
        if "next" not in response.links:
            return files, False
    return files, True


class PullRequest:
    def __init__(self, delivery):
        self.repository_id = delivery["repository_id"]
        self.token = installation_token(delivery["installation_id"], self.repository_id)
        repo = github_request("GET", f"/repositories/{self.repository_id}", self.token).json()
        self.private = repository_is_private(repo)
        owner, name = (quote(part, safe="") for part in repo["full_name"].split("/"))
        self.path = f"/repos/{owner}/{name}/pulls/{delivery['pr_number']}"

    def revision(self):
        pull = github_request("GET", self.path, self.token).json()
        if pull["state"] != "open":
            return None
        return Revision.from_pull(pull)

    def files(self):
        return list_pr_files(self.path, self.token, MAX_FILE_PAGES)

    def publish(self, revision, summary, comments):
        response = github_request(
            "POST", self.path + "/reviews", self.token,
            json={"event": "COMMENT", "commit_id": revision.head_sha, "body": summary, "comments": comments},
        )
        return response.json()["id"]

    def find_reviews(self, markers):
        bot = os.environ["PRLENS_GITHUB_BOT_LOGIN"].casefold()
        found = {}
        for page in count(1):
            response = github_request(
                "GET", self.path + "/reviews", self.token, params={"per_page": 100, "page": page},
            )
            for review in response.json():
                author = review.get("user") or {}
                if author.get("login", "").casefold() == bot:
                    for marker, run_id in markers.items():
                        if marker in (review.get("body") or ""):
                            found[run_id] = review["id"]
                if len(found) == len(markers):
                    return found
            if "next" not in response.links:
                break
        return found
