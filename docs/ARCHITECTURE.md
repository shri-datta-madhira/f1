# F1 Analysis & Prediction Platform — Architecture

System architecture for the F1 historical-analysis and race-prediction platform.
Solid nodes are built or in progress; dashed nodes (`OpenF1`, the ML pipeline) are planned.

```mermaid
flowchart TB
    subgraph sources["Data sources (external)"]
        jolpica["Jolpica API<br/>historical, 1950+"]
        openf1["OpenF1 API<br/>telemetry 2023+ (later)"]
    end

    subgraph ingest["Ingestion — python -m app.ingest"]
        direction LR
        client["JolpicaClient<br/>throttle + pagination"]
        schemas["Pydantic models<br/>typed boundary (str → int/date/Decimal)"]
        upsert["Upserts<br/>INSERT ... ON CONFLICT (idempotent)"]
        client --> schemas --> upsert
    end

    db[("PostgreSQL — Neon<br/>19 tables, 3NF + JSONB")]

    subgraph backend["Backend — Render"]
        fastapi["FastAPI (Python 3.13)<br/>/health, /db-health, read endpoints (next)"]
    end

    subgraph frontend["Frontend — Cloudflare Pages"]
        react["React + TypeScript + Vite<br/>Recharts, React Query"]
    end

    ml["ML pipeline (planned)<br/>LightGBM predictor · Elo · Monte Carlo"]

    subgraph cicd["CI/CD — GitHub Actions (feature-branch workflow)"]
        ci["lint → unit tests → integration tests → migrate → deploy"]
    end

    jolpica --> client
    openf1 -.-> client
    upsert --> db
    db --> fastapi
    db -.-> ml
    ml -.-> db
    fastapi --> react
    ci -. deploys .-> fastapi
    ci -. deploys .-> react
    ci -. migrates .-> db
```

## Layers

- **Data sources** — Jolpica (Ergast successor) is the single source for all historical data,
  1950 to present. OpenF1 covers telemetry from 2023 and is deferred to the live/telemetry phase.
- **Ingestion** — a CLI (`python -m app.ingest`), run locally or from CI, never from the request
  path. `JolpicaClient` paces requests under the API rate limit and paginates; Pydantic models are
  the typed boundary that casts Jolpica's all-string JSON into real types; upserts write
  idempotently so any run is safely repeatable.
- **Storage** — PostgreSQL on Neon. 19 tables across reference, event, telemetry, transient-live,
  and prediction domains (3NF, with JSONB for prediction payloads).
- **Backend** — FastAPI on Render. Currently health checks; read endpoints for the historical pages
  come next.
- **Frontend** — React + TypeScript (Vite) on Cloudflare Pages.
- **ML pipeline (planned)** — gradient-boosted race prediction (LightGBM), plus Elo ratings and
  Monte Carlo championship simulation. Reads features from Postgres and writes predictions back.
- **CI/CD** — GitHub Actions on a feature-branch workflow: lint, unit tests, integration tests
  (DB-hitting, run with a Postgres service), Alembic migrate, then deploy. Main stays deployable.

## Data flow (one line)

Jolpica → ingest CLI (client → parse → upsert) → Postgres → FastAPI → React, with the ML pipeline
reading from and writing predictions back to Postgres.
```
