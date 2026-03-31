"""
Resume MCP Server  ·  deploy to Railway as a single main.py
────────────────────────────────────────────────────────────
Tools exposed:
  • upload_resume   – parse PDF / DOCX / plain-text → chunk → ChromaDB
  • generate_cv     – retrieve relevant chunks + rewrite CV with Claude
  • list_resumes    – list stored resume IDs

Transport: JSON-RPC 2.0 over HTTP POST /mcp  (+ SSE keep-alive at /mcp/sse)
"""

import asyncio, base64, io, json, logging, os, uuid
from typing import Any

import anthropic
import chromadb
import pdfplumber
import uvicorn
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
from docx import Document as DocxDocument
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("resume-mcp")

# ── clients / vector DB ───────────────────────────────────────────────────────
_api_key = os.environ.get("ANTHROPIC_API_KEY", "")
ai = anthropic.Anthropic(api_key=_api_key)

_chroma = chromadb.Client()                       # in-memory; survives the process
_embed  = SentenceTransformerEmbeddingFunction(model_name="all-MiniLM-L6-v2")
_col    = _chroma.get_or_create_collection("resumes", embedding_function=_embed)

# ── text helpers ──────────────────────────────────────────────────────────────
def _pdf_text(data: bytes) -> str:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)

def _docx_text(data: bytes) -> str:
    return "\n".join(p.text for p in DocxDocument(io.BytesIO(data)).paragraphs)

def _chunks(text: str, size: int = 400, overlap: int = 80) -> list[str]:
    words = text.split()
    out, i = [], 0
    while i < len(words):
        out.append(" ".join(words[i : i + size]))
        i += size - overlap
    return [c for c in out if c.strip()]

# ── vector DB helpers ─────────────────────────────────────────────────────────
def store(rid: str, text: str) -> int:
    cks = _chunks(text)
    _col.add(
        documents=cks,
        ids=[f"{rid}_{j}" for j in range(len(cks))],
        metadatas=[{"resume_id": rid, "chunk": j} for j in range(len(cks))],
    )
    return len(cks)

def retrieve(rid: str, query: str, n: int = 8) -> list[str]:
    total = _col.count()
    if total == 0:
        return []
    res = _col.query(
        query_texts=[query],
        n_results=min(n, total),
        where={"resume_id": rid},
    )
    return res["documents"][0] if res["documents"] else []

# ── Claude rewrite ─────────────────────────────────────────────────────────────
def rewrite_cv(chunks: list[str], jd: str) -> str:
    ctx = "\n\n---\n\n".join(chunks)
    msg = ai.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=2048,
        messages=[{
            "role": "user",
            "content": f"""You are an expert CV writer and career coach.

RESUME CONTEXT (most relevant sections):
{ctx}

JOB DESCRIPTION:
{jd}

TASK:
• Analyse the JD for required skills, keywords, and responsibilities.
• Rewrite the candidate's CV to align strongly with the JD.
• Keep all facts accurate — do NOT fabricate experience or qualifications.
• Use clear sections: Summary · Experience · Skills · Education · (Certifications if present)
• Weave JD keywords in naturally.
• Return ONLY the final CV text in clean markdown.""",
        }],
    )
    return msg.content[0].text

# ── MCP tool registry ─────────────────────────────────────────────────────────
TOOLS = [
    {
        "name": "upload_resume",
        "description": (
            "Upload a resume (plain text OR base64-encoded PDF/DOCX). "
            "Parses, chunks, and stores it in the vector DB. "
            "Returns a resume_id needed for generate_cv."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content":   {"type": "string", "description": "Resume text or base64 bytes."},
                "format":    {"type": "string", "enum": ["text","pdf_base64","docx_base64"], "default": "text"},
                "resume_id": {"type": "string", "description": "Custom ID (auto-generated if omitted)."},
            },
            "required": ["content"],
        },
    },
    {
        "name": "generate_cv",
        "description": "Retrieve resume chunks by semantic search and produce a tailored CV via Claude.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "resume_id":       {"type": "string"},
                "job_description": {"type": "string"},
            },
            "required": ["resume_id", "job_description"],
        },
    },
    {
        "name": "list_resumes",
        "description": "List all resume IDs stored in the vector DB.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

def run_tool(name: str, args: dict) -> dict[str, Any]:
    if name == "upload_resume":
        fmt     = args.get("format", "text")
        content = args["content"]
        rid     = args.get("resume_id") or str(uuid.uuid4())[:8]
        if   fmt == "pdf_base64":  text = _pdf_text(base64.b64decode(content))
        elif fmt == "docx_base64": text = _docx_text(base64.b64decode(content))
        else:                      text = content
        if not text.strip():
            return {"error": "Could not extract text from the resume."}
        n = store(rid, text)
        return {"resume_id": rid, "chunks_stored": n,
                "message": f"Stored '{rid}' ({n} chunks)."}

    if name == "generate_cv":
        rid  = args["resume_id"]
        jd   = args["job_description"]
        cks  = retrieve(rid, jd)
        if not cks:
            return {"error": f"No resume found for ID '{rid}'. Upload it first."}
        cv = rewrite_cv(cks, jd)
        return {"resume_id": rid, "tailored_cv": cv}

    if name == "list_resumes":
        metas = _col.get(include=["metadatas"])["metadatas"]
        ids   = sorted({m["resume_id"] for m in metas if m})
        return {"resume_ids": ids, "count": len(ids)}

    return {"error": f"Unknown tool: {name}"}

# ── FastAPI app ───────────────────────────────────────────────────────────────
app = FastAPI(title="Resume MCP Server")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.get("/")
def root():
    return {"service": "Resume MCP Server", "status": "running", "tools": [t["name"] for t in TOOLS]}

@app.get("/health")
def health():
    return {"status": "ok", "chunks_in_db": _col.count()}

@app.post("/mcp")
async def mcp(request: Request):
    body   = await request.json()
    method = body.get("method")
    mid    = body.get("id")

    if method == "initialize":
        return JSONResponse({"jsonrpc":"2.0","id":mid,"result":{
            "protocolVersion":"2024-11-05",
            "capabilities":{"tools":{}},
            "serverInfo":{"name":"resume-mcp","version":"1.0.0"},
        }})

    if method == "tools/list":
        return JSONResponse({"jsonrpc":"2.0","id":mid,"result":{"tools":TOOLS}})

    if method == "tools/call":
        p = body.get("params", {})
        try:
            result = run_tool(p.get("name",""), p.get("arguments",{}))
            return JSONResponse({"jsonrpc":"2.0","id":mid,"result":{
                "content":[{"type":"text","text":json.dumps(result,indent=2)}],
                "isError": "error" in result,
            }})
        except Exception as exc:
            log.exception("tool error")
            return JSONResponse({"jsonrpc":"2.0","id":mid,"result":{
                "content":[{"type":"text","text":str(exc)}], "isError":True,
            }})

    # notifications, pings, unknown → empty ack
    return JSONResponse({"jsonrpc":"2.0","id":mid,"result":{}})

@app.get("/mcp/sse")
async def sse(request: Request):
    async def stream():
        yield 'data: {"jsonrpc":"2.0","method":"ping"}\n\n'
        while not await request.is_disconnected():
            await asyncio.sleep(20)
            yield 'data: {"jsonrpc":"2.0","method":"ping"}\n\n'
    return StreamingResponse(stream(), media_type="text/event-stream")

# ── entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
