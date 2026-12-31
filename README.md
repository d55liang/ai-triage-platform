# AI Triage Platform
![CI](https://github.com/d55liang/ai-triage-platform/actions/workflows/ci.yml/badge.svg)

A backend that turns natural-language requests into structured work. A User talks to an **Intake Agent**, and each request becomes a **Ticket**. **Triage** has two LLMs (Claude and Gemini) independently score the Ticket against a catalogue of admin-defined **Workflow Definitions**, and creates a **Workflow Run** only when both choose the same workflow above its **Confidence Threshold**.

Built with Python, FastAPI, SQLAlchemy and Aurora PostgreSQL, with an outbox-fed Amazon SQS pipeline and background workers.

## Highlights

- **A bounded agent loop.** The Intake Agent (Claude) turns a chat Message into Tickets through four tools. The loop is hand-written: at most five model calls, each tool in its own transaction, none open while the model thinks, and a lease so a Conversation has one Turn at a time. The model decides what to call; the service decides what's allowed.
- **Disagreement becomes a question.** When the Triage Providers don't agree, how they disagreed tells the Intake Agent what to ask, and the User breaks the tie.
- **Consensus triage.** Two Triage Providers from different vendors score every candidate workflow. A Run starts only when they agree, which trades some recall for precision: a wrong Run starts unwanted work, while an unmatched Ticket costs one clarifying question.
- **Schema-constrained LLM output.** Each request gets its own JSON schema with one required score per candidate workflow, so a model can't skip, repeat or invent a workflow. Scores are validated and rounded before they're compared with thresholds.
- **No lost or duplicated work.** A Ticket and its queue event commit in one transaction (a transactional outbox), and a relay publishes the event to SQS. Delivery is at least once, and every status change is a compare-and-set, so duplicate messages, retries and worker crashes are harmless.
- **Leases with fencing tokens.** A worker claims a Ticket with a lease and holds no database transaction while the LLMs run. A worker that loses its lease can't finish the Ticket afterwards.
- **Failure handling.** A failed attempt releases its claim, and the SQS visibility timeout acts as the backoff. After three failures the message lands in a dead-letter queue, whose consumer marks the Ticket FAILED.
- **Immutable workflow versions.** Publishing a Workflow Definition creates a new version, and each Run is pinned to the version that was scored.
- **Every score is stored.** Each provider's score for each candidate is kept, so thresholds can be tuned and providers compared without new LLM calls.
- **Infrastructure as code.** The SQS queues and a least-privilege IAM policy are one CloudFormation stack. The database is reached with short-lived IAM auth tokens over pinned TLS, with no passwords.

## Architecture

![Architecture](docs/architecture.svg)

- **API (FastAPI):** three layers, router → service → repository. Each layer calls only the one below it, and the caller owns the transaction.
- **PostgreSQL (Aurora Serverless v2):** the single source of truth for Conversations and their Messages, Tickets, Workflow Definitions and their versions, Workflow Runs, Triage results, and the outbox.
- **Relay (producer):** publishes unpublished outbox events to SQS.
- **SQS queues:** `triage` carries queued Tickets, and `intake-events` carries the outcome of Triage back to the Intake Agent. Each has redelivery and a dead-letter queue.
- **Triage worker (consumer):** claims a Ticket, has the LLMs score it, and records the decision: TRIAGED with a Workflow Run, or UNMATCHED.
- **DLQ consumer:** moves Tickets whose retries are used up to FAILED.
- **Intake worker (consumer):** when Triage finishes a Ticket, runs a Turn in which the Intake Agent writes first: it asks for missing inputs or a clarification, or says that the Ticket failed. Clients see it by polling the Conversation's Messages.

The API and the workers never call each other; they share only PostgreSQL and the queues, so each can be slow, down or scaled out independently.

### Ticket lifecycle

```text
QUEUED ──claimed──▶ TRIAGING ──providers agree──▶ TRIAGED (+ Workflow Run)
   ▲                   ├──────no agreed match──▶ UNMATCHED
   └── retry ──────────┤
                       └──3 failed attempts────▶ FAILED
UNMATCHED ──User clarifies──▶ QUEUED, up to 3 attempts
CANCELLED: by the User from QUEUED, TRIAGING, UNMATCHED or TRIAGED
```

## Tech stack

| Area | Technology |
|---|---|
| Language and API | Python 3.13, FastAPI, Pydantic v2 |
| Database | Aurora PostgreSQL 17 Serverless v2, SQLAlchemy 2 over psycopg 3, Alembic |
| Queue | Amazon SQS through boto3; ElasticMQ locally |
| LLMs | Anthropic API (Claude Sonnet 5.6 for intake, Haiku 5.5 for Triage), Gemini API (Gemini 3.5 Flash-Lite) |
| Infrastructure | AWS CloudFormation, IAM database authentication |
| Quality | Ruff, pytest, GitHub Actions |

## Getting started

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
docker compose up -d          # local PostgreSQL 17 and ElasticMQ
```

Create a `.env` file (never committed). For a fully local run against Docker:

```bash
DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5433/ai_triage_test
AWS_REGION=us-east-2
SQS_ENDPOINT_URL=http://127.0.0.1:9324
TRIAGE_QUEUE_URL=http://127.0.0.1:9324/000000000000/triage
TRIAGE_DLQ_URL=http://127.0.0.1:9324/000000000000/triage-dlq
INTAKE_EVENTS_QUEUE_URL=http://127.0.0.1:9324/000000000000/intake-events
TRIAGE_PROVIDERS=anthropic,gemini
ANTHROPIC_API_KEY=<key from the Claude Console>
GEMINI_API_KEY=<key from Google AI Studio>
```

`TRIAGE_PROVIDERS` can name a single provider (for example `anthropic`), which then needs only that key. The API and the intake worker need `ANTHROPIC_API_KEY` too, for the Intake Agent. Don't also set `GOOGLE_API_KEY`: the Gemini SDK prefers it over `GEMINI_API_KEY`.

<details>
<summary>Running against AWS (Aurora and SQS)</summary>

Leave out `DATABASE_URL` and set the Aurora connection instead. There's no password: each connection gets a short-lived IAM auth token, verified against `certs/AmazonRootCA1.pem`.

```bash
AWS_REGION=us-east-2
DB_HOST=<aurora cluster writer endpoint>
DB_PORT=5432
DB_USER=triage_app
DB_NAME=ai_triage
```

AWS credentials come from the default credential chain (for example `aws configure`). The IAM identity needs `rds-db:connect` on the `triage_app` database user, plus the `ai-triage-sqs` policy that the queue stack attaches.

Run admin SQL (users, databases, grants) as `postgres` in AWS CloudShell, launched from the cluster's *Connectivity & security* tab. The RDS Query Editor isn't available on the Free plan.

The queues are defined in `infra/triage-queues.yaml`. Deploy them from AWS CloudShell in `us-east-2`, signed in as root, after uploading the template. This creates a change set to review before executing it:

```bash
aws cloudformation deploy --template-file triage-queues.yaml --stack-name ai-triage-queues --parameter-overrides AppUserName=<app IAM user> --capabilities CAPABILITY_NAMED_IAM --no-execute-changeset
```

```bash
aws cloudformation execute-change-set --change-set-name <change-set-arn>
```

Leave out `SQS_ENDPOINT_URL`, and take `TRIAGE_QUEUE_URL`, `TRIAGE_DLQ_URL` and `INTAKE_EVENTS_QUEUE_URL` from the stack's outputs:

```bash
aws cloudformation describe-stacks --stack-name ai-triage-queues --query "Stacks[0].Outputs" --output table
```

`aws cloudformation delete-stack --stack-name ai-triage-queues` removes the queues and the policy.

</details>

## Run

Apply the schema and start the API:

```bash
alembic upgrade head
uvicorn app.main:app --reload
```

Interactive docs are at http://localhost:8000/docs, and the health check is at http://localhost:8000/health.

Start each background process in its own terminal. Ctrl-C stops each one after its current message.

```bash
python -m app.workers.relay     # publishes outbox events to SQS
```

```bash
python -m app.workers.triage    # scores queued Tickets with the Triage Providers
```

```bash
python -m app.workers.dlq       # moves Tickets whose retries are used up to FAILED
```

```bash
python -m app.workers.intake    # lets the Intake Agent write first when Triage finishes a Ticket
```

## Test

```bash
docker compose up -d
pytest
```

`pytest` runs against the local PostgreSQL and ElasticMQ, with a scripted Intake Agent model and fake Triage Providers. It never touches AWS or calls an LLM. Deliberate checks against real services are opt-in:

| Command | Checks |
|---|---|
| `pytest -m aurora` | IAM token auth and TLS to the real cluster |
| `pytest -m llm` | One live scoring call per Triage Provider and two live Intake Agent Turns (costs about a cent) |
| `pytest -m aws` | The real queues match the local config, and the IAM policy allows the app's calls. Run it with no workers running against AWS. |

Lint, format and migration checks (all three run in CI on every PR):

```bash
ruff check .
ruff format --check .
DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5433/ai_triage_test alembic check
```

## Evaluate Triage

`evals/` holds an evaluation set for Triage: 320 labelled requests against a catalogue of 25 workflows, with confusable pairs, out-of-scope and ambiguous requests, and prompt injections. It measures precision and recall for each Triage Provider alone and for the consensus. On the 160 held-out `test` cases, run once, consensus scored **99.1% precision and 98.2% recall** (`DESIGN.md` §20).

```bash
python -m evals.run --split dev --repeats 1              # calls the LLMs: 160 cases × each provider
python -m evals.report evals/results/<file>.jsonl        # metrics from the saved scores; free to repeat
```

It needs `TRIAGE_PROVIDERS` and the providers' API keys, and a database setting (`DATABASE_URL` or the Aurora ones) because it imports the app, but it never connects to the database. Calls to each provider start at least 4 seconds apart (`--interval`), so this takes 10 minutes or more, and 30 with the default three repeats. If a provider hits its quota, finish the run later with `python -m evals.run --resume <file>`. Tune on `dev`, and run `--split test` only for the number you report.

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/conversations` | Start a Conversation for a User |
| `GET` | `/api/conversations/{conversation_id}` | Get a Conversation and its Tickets |
| `GET` | `/api/conversations/{conversation_id}/messages` | List Messages, oldest first (`after`, `limit`); poll with the last ID seen |
| `POST` | `/api/conversations/{conversation_id}/messages` | Send a Message and get the Intake Agent's reply; 409 while a Turn is in progress |
| `GET` | `/api/tickets` | List Tickets |
| `GET` | `/api/tickets/{ticket_id}` | Get one Ticket |
| `DELETE` | `/api/tickets/{ticket_id}` | Delete a Ticket; one with a Workflow Run returns 409 |
| `POST` | `/api/tickets/{ticket_id}/cancel` | Cancel a Ticket and its Workflow Run; safe to repeat |
| `GET` | `/api/tickets/{ticket_id}/workflow-run` | Get a Ticket's Workflow Run |
| `POST` | `/api/workflow-definitions` | Create a Workflow Definition and its version 1 |
| `GET` | `/api/workflow-definitions` | List Workflow Definitions with their current versions (`limit`, `offset`) |
| `GET` | `/api/workflow-definitions/{definition_id}` | Get one Workflow Definition |
| `PATCH` | `/api/workflow-definitions/{definition_id}` | Rename a Workflow Definition |
| `POST` | `/api/workflow-definitions/{definition_id}/versions` | Publish a new version; a stale `base_version` returns 409 |
| `GET` | `/api/workflow-definitions/{definition_id}/versions/{version_number}` | Get one version |
| `POST` | `/api/workflow-definitions/{definition_id}/disable` | Disable a definition so Triage skips it |
| `POST` | `/api/workflow-definitions/{definition_id}/enable` | Enable it again |
| `GET` | `/api/workflow-runs/{run_id}` | Get a Workflow Run and the Required Inputs it still needs |
| `POST` | `/api/workflow-runs/{run_id}/inputs` | Submit Required Inputs; the Run becomes `READY` once all are supplied |

## Docs

- [DESIGN.md](DESIGN.md): every design decision, with alternatives and tradeoffs
- [docs/adr/](docs/adr/): architecture decision records
- [GLOSSARY.md](GLOSSARY.md): domain vocabulary
