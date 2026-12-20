# MoGenAI - AI Business Intelligence Engine

> **FlowZint AI Hackathon 2026 - Open Innovation - Solo project by Mohit Tiwary**

![Status](https://img.shields.io/badge/Status-Live-10b981?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3b82f6?style=flat-square)
![React](https://img.shields.io/badge/React-18-61dafb?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)

Upload a business file. Get an executive dashboard, charts, and a chat that answers questions about your data with the source chunks shown.

**Live demo:** https://mo-gen-ai.vercel.app
**Backend status:** https://mohit-tiwary-mogenai-backend.hf.space/api/status

> The backend runs on a free HuggingFace Space, which sleeps when idle. The first request after a pause can take a minute while it wakes up.

---

## What it does

| Feature | Description |
|---|---|
| Multi-format ingestion | CSV, PDF, DOCX, JSON, TXT (max 10 MB) |
| Dashboard | Headline, key metrics, top insight, risk flag, and 2-3 auto-generated charts |
| Exact figures for tables | For CSV data, totals and group breakdowns are computed with pandas over every row |
| Chat Q&A | Plain-English questions, answered from retrieved data chunks plus the computed figures |
| Provider fallback | Several free LLM providers behind one client; a failing provider is skipped automatically |
| Provider status | `/api/status` and the top bar show which model is answering and why others were skipped |

---

## How it works

```
file -> parser -> chunker -> embeddings (ChromaDB)
                \-> pandas profile (tables only) --\
                                                    +-> LLM (fallback chain) -> validated JSON -> dashboard
question -> top-5 chunk retrieval + profile --------/-> answer + chunk numbers
```

1. **Parse** the file to text (`parser_module.py`).
2. **Chunk and embed** it with SentenceTransformers `all-MiniLM-L6-v2` and store it in ChromaDB.
3. **Profile** tabular data with pandas: sums, means and min/max for numeric columns, plus the top groups per category column (for example revenue by region), all computed over every row.
4. **Generate** the summary and charts with an LLM. The model receives the exact figures and writes the narrative around them; it does not add up numbers itself.
5. **Validate** the output (JSON structure, chart labels and values, chunk numbers that really exist) before it reaches the user.

### Why the figures are computed in code

An early version sent the first 4,000 characters of the file to the model. The dashboard then reported 36 orders and 8.5M revenue for a 100-row file, and chat answers contained arithmetic mistakes. Moving the calculations into pandas fixed the totals: on the demo dataset, revenue, profit, units, returns and the channel, region, category and payment-method breakdowns all matched an independent pandas check.

---

## Provider fallback

Providers are called through one OpenAI-compatible client (`insight_engine.py`). They are tried in order, and a provider without an API key is skipped.

| Order | Provider | Key variable |
|---|---|---|
| 1 | Google Gemini | `GEMINI_API_KEY` |
| 2 | Groq | `GROQ_API_KEY` |
| 3 | Cerebras | `CEREBRAS_API_KEY` |
| 4-6 | OpenRouter (three free models) | `OPENROUTER_API_KEY` |
| 7-9 | NVIDIA, GitHub Models, Mistral | `NVIDIA_API_KEY`, `GITHUB_TOKEN`, `MISTRAL_API_KEY` |

How a failure is handled:

| Failure | Cooldown for that provider |
|---|---|
| Rate limit or quota (429) | 60 s |
| Bad key, retired model, billing or subscription error | 600 s |
| Timeout or network error | 30 s |
| Unusable output (empty reply, invalid JSON) | none, next provider is tried immediately |

- Provider state is protected by a lock, so concurrent requests see a consistent view.
- Each call has a timeout (`LLM_TIMEOUT_SECONDS`, default 30). A response is returned only when it is complete and valid, so a partial answer is never shown.
- If every provider fails, the dashboard shows a default summary with the error attached, and chat returns a clear message.
- Free models are retired often. Override any model in `.env` (for example `GEMINI_MODEL=...`) and run `python check_providers.py` to see which models each provider currently offers and which calls succeed.

---

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | React 18, Vite, Recharts, Lucide |
| Backend | FastAPI, Uvicorn |
| LLMs | Gemini, Groq, OpenRouter and others via the `openai` client |
| Embeddings | SentenceTransformers `all-MiniLM-L6-v2` (local) |
| Vector store | ChromaDB (persistent) |
| Parsing and figures | pandas, PyMuPDF, python-docx |
| Deployment | Backend: Docker on HuggingFace Spaces. Frontend: Vercel |

---

## Quick start

### Prerequisites
- Python 3.10 or 3.11
- Node.js 18+
- At least one free API key: [Gemini](https://aistudio.google.com/apikey), [Groq](https://console.groq.com/keys), [OpenRouter](https://openrouter.ai/keys) or [Cerebras](https://cloud.cerebras.ai)

### 1. Clone

```bash
git clone https://github.com/Mohit-tiwary2610/MoGenAI.git
cd MoGenAI
```

### 2. Backend

```bash
cd backend
python -m venv venv
# Windows: venv\Scripts\activate      Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # Windows: copy .env.example .env
```

Edit `.env` and add the keys you have. One key is enough to start. Never commit `.env` (it is in `.gitignore`).

Check your providers before starting the server:

```bash
python check_providers.py
```

Start the API:

```bash
python -m uvicorn main:app --reload --port 8000
```

### 3. Frontend

```bash
cd frontend
npm install
npm run dev
```

Open the address Vite prints (usually http://localhost:3000).

---

## API reference

| Method | Endpoint | Description |
|---|---|---|
| GET | `/` | Health check and version |
| POST | `/api/upload` | Upload a file; returns summary, charts and metadata |
| GET | `/api/files` | List uploaded files |
| GET | `/api/summary/{file_id}` | Summary and charts for one file |
| POST | `/api/ask` | Ask a question about a file; returns answer and chunk numbers |
| GET | `/api/status` | Per-provider health: model, calls, failures, last error, cooldown |

---

## Project structure

```
MoGenAI/
|-- backend/
|   |-- main.py              # FastAPI app and routes
|   |-- parser_module.py     # CSV / PDF / DOCX / JSON / TXT parsing
|   |-- chunker.py           # fixed-size word chunks with overlap
|   |-- embedder.py          # SentenceTransformers + ChromaDB
|   |-- insight_engine.py    # pandas profile, provider fallback, output validation
|   |-- store.py             # JSON metadata store
|   |-- check_providers.py   # diagnostic: lists models and tests each provider
|   |-- Dockerfile           # image used for the HuggingFace Space
|   |-- requirements.txt
|   `-- .env.example
|-- frontend/
|   `-- src/pages/           # Landing and Dashboard (React)
`-- README.md
```

The deployed Space uses `app.py` as its entry point (same routes as `main.py`, with CORS origins read from `ALLOWED_ORIGINS`).

---

## Known limitations

- **Exact figures apply to tabular data only.** For PDF, DOCX and TXT files the model works from a sample of the text, so totals there are not guaranteed.
- **Chat answers can still contain mistakes.** Figures in the profile are exact, but when the model describes individual rows or does its own arithmetic, it can be wrong. During testing it once placed a refrigerator in the wrong category. Check important numbers.
- **Citations are chunk numbers.** The code checks that a cited chunk exists, not that it supports the claim.
- **Retrieval is top-5.** Questions needing totals over a whole file rely on the pandas profile, not on retrieved chunks.
- **Chunking is fixed-size.** Table rows can be split across chunks; header-aware chunking is not implemented.
- **No Excel (.xlsx) or OCR support.** Scanned PDFs return no text.
- **No automated tests for this repo yet.** Verification so far was manual, against pandas. Planned: unit tests for the profile builder, output validators and the fallback logic.
- **No authentication**, and free-tier storage on the Space is not persistent across restarts.

---

## Troubleshooting

**The dashboard shows "AI analysis is temporarily unavailable"**
- Run `python check_providers.py`. It prints the real error for each provider.
- `404 ... model ... not found` means the model was retired: set a current one in `.env`.
- `429` means a rate limit: the provider recovers on its own; add a second provider key.
- Open `/api/status` to see each provider's last error and remaining cooldown.

**Module not found:** activate the venv and run `pip install -r requirements.txt`.

**First upload is slow:** the embedding model (~90 MB) downloads on first use.

**Frontend shows "Upload failed":** confirm the backend runs on port 8000 and check the browser console for CORS errors.

---

## Hackathon context

- **Event:** FlowZint AI Hackathon 2026, Open Innovation
- **Developer:** Mohit Tiwary (solo)
- **Build period:** May 15 - June 15, 2026; submission deadline July 4, 2026

---

## Author

**Mohit Tiwary** - [GitHub](https://github.com/Mohit-tiwary2610) - [LinkedIn](https://linkedin.com/in/tiwary-mohit) - mtiwary982@gmail.com
