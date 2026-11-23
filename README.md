# PRLens

PRLens is a Python service that uses Gemini to help developers review GitHub pull requests. FastAPI accepts review requests, and Celery workers fetch review inputs from GitHub and run the analysis in the background. Redis queues jobs and stores manual review results.

| Review mode | How to trigger it | Where to see the results |
| --- | --- | --- |
| Manual API | Submit a GitHub repository URL and PR number | Poll the API for per-file findings on bugs, style, performance, and best practices |
| GitHub App pilot | Install the app on a repository and open, reopen, update, or retarget a PR | GitHub receives an advisory review with up to two inline comments when findings qualify. PostgreSQL records the outcome for every processed delivery. |

- [Install and start PRLens](#install-and-start-prlens)
- [Review a PR with the manual API](#review-a-pr-with-the-manual-api)
- [Set up automatic GitHub reviews](#set-up-automatic-github-reviews)
- [Troubleshooting](#troubleshooting)
- [Project layout](#project-layout)

## Install and start PRLens

You need Git, Python (use 3.13 for the commands below), Docker for local Redis, and a Gemini API key. The automatic review workflow also needs PostgreSQL and a GitHub App. [Create a Gemini API key](https://ai.google.dev/gemini-api/docs/api-key)

### 1. Get the code and install dependencies

Run all Python commands from the repository root. If you already have a checkout, start from that directory.

```bash
git clone https://github.com/aarnasingh812/PRLens---AI_Powered_PR_Analysis_Service.git
cd PRLens---AI_Powered_PR_Analysis_Service
```

Create and activate the virtual environment for your shell.

**macOS or Linux**

```bash
python3 -m venv venv
source venv/bin/activate
```

**Windows PowerShell**

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

Install the project dependencies.

```bash
python -m pip install -r requirements.txt
```

### 2. Configure the service

Create a file named `.env` in the repository root. Replace the API key placeholder with your own key and keep the file out of Git.

```dotenv
GEMINI_API_KEY=replace-with-your-gemini-api-key
PRLENS_REDIS_URL=redis://127.0.0.1:6379/0
```

PRLens defaults to `gemini-3.1-flash-lite`. The model receives repository code during a review, so use a PR whose code you are authorized to send to Gemini.

### 3. Start Redis

Start Docker, then create a local Redis container. If you already have Redis running, set `PRLENS_REDIS_URL` to its address instead.

```bash
docker run -d --name prlens-redis -p 127.0.0.1:6379:6379 redis:7
docker exec prlens-redis redis-cli ping
```

Expect `PONG`. To restart this container later, run `docker start prlens-redis`.

### 4. Start the worker and API

Use two terminals. In each one, change to the repository root and activate the virtual environment from step 1. Keep both processes running.

**Terminal 1 — Celery worker**

```bash
python -m celery -A app.celery_app:app worker --loglevel=info --pool=solo
```

The solo pool runs tasks sequentially and is suitable for this local walkthrough.

**Terminal 2 — FastAPI**

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [Swagger UI](http://127.0.0.1:8000/docs) to verify the API is running.

## Review a PR with the manual API

1. Choose a small PR with code changes. For example, for `https://github.com/OWNER/REPO/pull/123`, use `https://github.com/OWNER/REPO` and PR number `123`.
2. In [Swagger UI](http://127.0.0.1:8000/docs), expand **POST /start_task/**, select **Try it out**, enter the request body below, and select **Execute**. The instructions below explain how to enable authenticated GitHub requests.
3. Copy the `task_id` from the response. Expand **GET /task_status/{task_id}/**, select **Try it out**, paste the ID, and select **Execute**. Repeat while the status is `PENDING` or `STARTED`. An unknown or expired task returns HTTP `404`.
4. On `SUCCESS`, read `result.results`. Each entry contains a `filename` and a `results` string with Gemini's JSON findings. The result includes the reviewed `head_sha` and `base_sha`. Check `partial`, `file_errors`, and `skipped` for gaps in coverage. On `FAILURE`, check the top-level `error` field and the worker logs.

```json
{
  "repo_url": "https://github.com/OWNER/REPO",
  "pr_number": 123
}
```

The manual API reviews paginated GitHub diffs, including added, renamed, and removed files when GitHub supplies a patch. It screens each file before sending diff text to Gemini. Manual task results expire from Redis after 24 hours.

For authenticated GitHub requests, generate a Fernet key using `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Store it as `PRLENS_MANUAL_TOKEN_KEY` in the `.env` shared by the API and worker and restart both. Then add `github_token` to the request body with a token that can read the PR. The credential is encrypted in Redis and removed when the task finishes, with a 24-hour expiry as a fallback. For a private repository, also add its numeric repository ID to `PRLENS_GEMINI_PRIVATE_REPOSITORY_IDS`.

If you set `PRLENS_MANUAL_API_KEY` in `.env`, supply it as the `X-PRLens-API-Key` header on both API requests. With a GitHub webhook secret configured, the manual routes require a manual API key to be enabled.

## Set up automatic GitHub reviews

Complete the base installation above. PRLens validates each signed webhook and saves the delivery in PostgreSQL. It returns `202 Accepted`, then immediately tries to queue the review job in Redis. A duplicate delivery ID is acknowledged without submitting another job. The Celery worker screens changed lines, checks usage limits, and asks Gemini for findings. A qualifying finding must match a line in the current diff before the worker can post it to GitHub.

### 1. Start PostgreSQL and initialize the schema

These credentials are for a local development database. If using an existing PostgreSQL instance, use its connection URL instead.

```bash
docker run -d --name prlens-postgres -p 127.0.0.1:5432:5432 -e POSTGRES_USER=prlens -e POSTGRES_PASSWORD=prlens-dev -e POSTGRES_DB=prlens postgres:16
docker exec prlens-postgres pg_isready -U prlens -d prlens
```

Wait for PostgreSQL to accept connections. Add this line to the same `.env` file and run the schema setup from your virtual environment.

```dotenv
PRLENS_DATABASE_URL=postgresql://prlens:prlens-dev@127.0.0.1:5432/prlens
```

```bash
python -m app.github_app.store
```

Run the same command when upgrading an existing installation, before restarting the API, worker, and scheduler.

### 2. Register and install the GitHub App

1. Set up a public HTTPS endpoint that forwards to the local API on port `8000`. For example, install `cloudflared` and run `cloudflared tunnel --url http://127.0.0.1:8000` in a separate terminal. Use the HTTPS URL it prints. If you ran the manual walkthrough, stop the API before opening the tunnel and restart it in step 3 after configuring the webhook secret. [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)
2. In GitHub, open **Settings → Developer settings → GitHub Apps → New GitHub App**. Enter an app name and homepage URL. Enable webhooks, set the webhook URL to your public HTTPS endpoint followed by `/webhooks/github`, and set a webhook secret.
3. Under **Repository permissions**, give **Pull requests** **Read and write** access. Under **Subscribe to events**, select **Pull request**, then create the app.
4. Copy the numeric **App ID** and generate a private key. Store the downloaded PEM file outside the repository. On the app's settings page, use **Install App** to install it on a test repository you control. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) · [Generate a private key](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps#generating-private-keys) · [Install your app](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)

### 3. Configure and start the review processes

Add the following to `.env`, replacing the examples with your app's values. Use the same webhook secret you entered in GitHub. For the private key, use an absolute path such as `C:/keys/prlens.private-key.pem` on Windows or `/home/dev/keys/prlens.private-key.pem` on Linux.

```dotenv
PRLENS_GITHUB_APP_ID=123456
PRLENS_GITHUB_PRIVATE_KEY_FILE=/path/to/prlens.private-key.pem
PRLENS_GITHUB_WEBHOOK_SECRET=replace-with-your-webhook-secret
PRLENS_GITHUB_BOT_LOGIN=your-app-slug[bot]
```

Use the app's URL slug followed by `[bot]` as the bot login. PRLens uses it to find an existing review after an uncertain publication attempt. To allow the pilot to send a private repository's diffs to Gemini, add its numeric repository ID to `PRLENS_GEMINI_PRIVATE_REPOSITORY_IDS`. Both this setting and `PRLENS_DISABLED_REPOSITORY_IDS` accept comma-separated IDs. The disabled list takes precedence.

Restart the API and worker from step 4 of the base setup so they load the new configuration. In a third terminal, activate the same virtual environment and start one Celery Beat scheduler.

```bash
python -m celery -A app.celery_app:app beat --loglevel=info
```

Celery Beat runs a recovery sweep once a minute. A new delivery that remains unfinished becomes eligible for recovery after 90 seconds. If a review attempt schedules a retry, the sweep picks it up once its retry delay has elapsed.

The default estimated model budget is USD 2 per installation per month (`PRLENS_MONTHLY_BUDGET_MICRODOLLARS=2000000`), with up to 12 model calls across revisions of a PR (`PRLENS_MAX_CALLS_PER_PR=12`). To use another model, set `PRLENS_REVIEW_MODEL` and provide that model's input and output prices in USD per million tokens through `PRLENS_INPUT_USD_PER_MILLION` and `PRLENS_OUTPUT_USD_PER_MILLION`. The pilot expects a model that supports structured output. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) · [Structured output](https://ai.google.dev/gemini-api/docs/structured-output)

### 4. Verify a review

1. Open a Markdown-only PR in the test repository. In the GitHub App's **Recent deliveries**, look for a `pull_request` delivery with HTTP `202`. The worker should record `skipped_scope` and leave the PR without a bot review.
2. Open a PR with a small code change that introduces a clear bug, such as reversing the condition that rejects a negative quantity. Check the PR's **Conversation** or **Files changed** tab for an inline bot comment. Publication depends on Gemini returning a finding that passes validation.
3. If there is no comment, inspect the recorded outcome. `published` means GitHub accepted the review, and `quiet` means no qualifying comment remained after validation. Outcomes such as `skipped_budget` and `repository_disabled` explain why the worker stopped early.

```bash
docker exec prlens-postgres psql -U prlens -d prlens -c "SELECT pr_number, attempts, processed_at, outcome FROM github_delivery ORDER BY next_dispatch_at DESC LIMIT 10;"
```

`github_review_run` records the revision, coverage, and GitHub review ID when available. It also stores a pending review until GitHub confirms publication. `github_model_usage` records estimated spend and token usage. A later PR delivery can reconsider a budget-limited revision when funds become available.

#### Example inline review

This screenshot from testing shows PRLens commenting on a changed FastAPI route and suggesting that the developer restore `ChatResponse` as the response model.

![PRLens bot posting an inline comment and suggested fix on a GitHub pull request](docs/images/github-app-review.png)

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The API cannot connect to Redis | Run `docker exec prlens-redis redis-cli ping`. Make sure the worker and API use the same `PRLENS_REDIS_URL`. |
| A manual task stays `PENDING` | Check the worker is running and connected to Redis, verify the task ID, and check whether the 24-hour result window has elapsed. |
| The manual API reports a GitHub error | Verify the repo URL and PR number. For private access or rate limits, supply a token with pull request read permissions. Confirm that the API and worker share the manual token key and that any private repository has opted in. |
| The manual API returns `401` or `404` | Supply the configured `X-PRLens-API-Key`. With a webhook secret set and no manual API key, the routes return `404`. |
| A GitHub delivery returns `401` or `503` | For `401`, check that the webhook secrets match. For `503`, check PostgreSQL and run the schema setup. After fixing the issue, redeliver the event from GitHub's **Recent deliveries**. |
| GitHub gets `202` but the delivery stays unprocessed | A `202` confirms the delivery was saved. Check the API logs for `Could not enqueue GitHub delivery`, confirm the API and worker use the same `PRLENS_REDIS_URL`, and check that Celery Beat is running so it can recover the saved delivery. |
| Gemini requests fail | Check `GEMINI_API_KEY`, model availability, and the project's quota. Inspect the manual task result or the GitHub review worker logs. |

## Run the regression tests

Run `python -m unittest discover -s tests -v` from the repository root. Set `PRLENS_TEST_DATABASE_URL` to a development PostgreSQL database to include the GitHub App workflow tests. The tests create and remove their own schema. Set `PRLENS_TEST_REDIS_URL` to a disposable Redis instance to test manual job storage with Redis. GitHub and Gemini responses are simulated.

## Project layout

| Path | Role |
| --- | --- |
| `app/main.py` | FastAPI entry point and manual review endpoints |
| `app/celery_app.py` | Celery configuration, Redis connection, and Beat schedule |
| `app/tasks.py` and `app/utils/` | Manual review task, GitHub file fetching, and Gemini client |
| `app/github_app/` | Webhook handler, GitHub App authentication, diff analysis, review publication, and database schema |
| `requirements.txt` | Python dependencies |
