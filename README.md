````markdown
# GitHub Repo Summarizer (FastAPI + Nebius Token Factory)

A minimal FastAPI service that accepts a public GitHub repository URL and returns:
- `summary` — what the project does
- `technologies` — main languages/libraries/tools used
- `structure` — brief description of the project layout

## Endpoint

- `POST /summarize`

Request body:
```json
{ "github_url": "https://github.com/psf/requests" }
````

Success response:

```json
{
  "summary": "...",
  "technologies": ["..."],
  "structure": "..."
}
```

Error response:

```json
{
  "status": "error",
  "message": "..."
}
```

## LLM Provider: Nebius Token Factory

This project uses Nebius Token Factory via the OpenAI-compatible API:

* Base URL: `https://api.tokenfactory.nebius.com/v1/`
* API key: `NEBIUS_API_KEY` (required)

### Model selection

Model availability can differ by account/region, so the model is configurable.

This repo is configured in `docker-compose.yml` to use:

* `NEBIUS_MODEL` if set, otherwise it defaults to `nvidia/Llama-3_1-Nemotron-Ultra-253B-v1`

## Repository content strategy (context-safe)

To handle large repositories without exceeding LLM context limits:

* Download the repo as a GitHub zipball (no `git` needed)
* Build a shallow directory tree (depth-limited)
* Include only a small set of high-signal files when present:

  * `README*`
  * common config/build files (`pyproject.toml`, `requirements.txt`, `package.json`, `Dockerfile`, etc.)
* Skip common large directories (`node_modules/`, `dist/`, `build/`, `.venv/`, `__pycache__/`)
* Skip binary file types (images, archives, etc.)
* Apply a hard cap on total context size before sending to the LLM

## Run with Docker Compose

### 1) Create a `.env` file (recommended)

Create `.env` in the project root (next to `docker-compose.yml`):

```bash
NEBIUS_API_KEY=your_nebius_key_here
# Optional: override model
# NEBIUS_MODEL=nvidia/Llama-3_1-Nemotron-Ultra-253B-v1
# Optional: helps avoid GitHub API rate limits
# GITHUB_TOKEN=your_github_token_here
```

> `GITHUB_TOKEN` is optional. The service works without it, but GitHub rate limits are lower when unauthenticated.

### 2) Start the service

```bash
docker compose up -d --build
```

The API will be available at:

* [http://localhost:8000](http://localhost:8000)

### 3) Test

```bash
curl -X POST http://localhost:8000/summarize \
  -H "Content-Type: application/json" \
  -d '{"github_url":"https://github.com/psf/requests"}'
```

## Troubleshooting

### “The model ... does not exist” (404)

This means the model name is not available for your Nebius account/region.

Fix:

1. Set `NEBIUS_MODEL` in your `.env` to a model available in your Nebius account.
2. Restart:

```bash
docker compose down
docker compose up -d --build
```

