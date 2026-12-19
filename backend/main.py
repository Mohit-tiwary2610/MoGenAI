from fastapi import FastAPI, UploadFile, File, HTTPException  # type: ignore
from fastapi.concurrency import run_in_threadpool  # type: ignore
from fastapi.middleware.cors import CORSMiddleware  # type: ignore
from pydantic import BaseModel  # type: ignore
import uuid, asyncio  # type: ignore

from parser_module import parse_file
from chunker import chunk_text
from embedder import embed_and_store, retrieve_chunks
from insight_engine import (generate_summary, generate_charts, ask_question,
                            get_provider_status, build_profile)
from store import save_file_meta, get_file_meta, list_files

app = FastAPI(title="MoGenAI API", version="1.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])


class QuestionRequest(BaseModel):
    file_id: str
    question: str


@app.get("/")
def root():
    return {"status": "MoGenAI backend running", "version": "1.1.0"}


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    try:
        content = await file.read()
        if len(content) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File too large (max 10MB)")

        # Parsing, embedding and LLM calls are blocking, so they run in worker
        # threads. Otherwise one upload would freeze every other request.
        text, row_count = await run_in_threadpool(parse_file, file.filename, content)
        if not text.strip():
            raise HTTPException(status_code=400, detail="Could not extract text from file")

        file_id = str(uuid.uuid4())[:8]
        chunks = chunk_text(text, file_id)
        await run_in_threadpool(embed_and_store, file_id, chunks)

        # Summary and charts are independent, so run them at the same time.
        summary, charts = await asyncio.gather(
            run_in_threadpool(generate_summary, text, file.filename),
            run_in_threadpool(generate_charts, text, file.filename),
        )
        profile = await run_in_threadpool(build_profile, text)

        meta = {"file_id": file_id, "filename": file.filename, "chars": len(text),
                "chunks": len(chunks), "rows": row_count, "summary": summary,
                "charts": charts, "profile": profile}
        save_file_meta(file_id, meta)
        return meta
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/files")
def get_files():
    return list_files()


@app.get("/api/summary/{file_id}")
def get_summary(file_id: str):
    meta = get_file_meta(file_id)
    if not meta:
        raise HTTPException(status_code=404, detail="File not found")
    return meta


@app.post("/api/ask")
def ask(req: QuestionRequest):
    meta = get_file_meta(req.file_id)
    if not meta:
        raise HTTPException(status_code=404, detail="File not found")
    chunks, _metas = retrieve_chunks(req.file_id, req.question)
    answer, sources = ask_question(chunks, req.question, meta.get("profile"))
    return {"answer": answer, "sources": sources, "question": req.question}


@app.get("/api/status")
def provider_status():
    """Real-time AI provider health, useful for monitoring during a demo."""
    status = get_provider_status()
    active = next((name for name, info in status.items() if info["available"]), "none")
    return {"active_provider": active, "providers": status}