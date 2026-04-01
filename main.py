"""
Resume MCP Server - deploy to Railway as a single main.py
----------------------------------------------------------
Lightweight stack -> image < 300 MB (no PyTorch / ChromaDB)
  Embeddings : Anthropic voyage-3-lite (API call, zero local ML)
  Vector DB  : sqlite-vec              (pure SQLite + tiny C ext)

MCP Tools:
  upload_resume  - parse PDF/DOCX/text, embed, store in sqlite-vec
  generate_cv    - semantic search + Claude rewrite
  list_resumes   - list stored IDs

Transport: JSON-RPC 2.0  POST /mcp   (SSE keep-alive at GET /mcp/sse)
"""

import asyncio, base64, io, json, logging, os, sqlite3, struct, uuid
from typing import Any

import anthropic
import pdfplumber
import sqlite_vec
import uvicorn
from docx import Document as DocxDocument
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("resume-mcp")

ai = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

DB_PATH   = os.environ.get("DB_PATH", "/data/resumes.db")
EMBED_DIM = 512

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

def _db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.execute("""CREATE TABLE IF NOT EXISTS chunks (
        id TEXT PRIMARY KEY, resume_id TEXT NOT NULL,
        idx INTEGER NOT NULL, content TEXT NOT NULL)""")
    con.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS vecs USING vec0(embedding FLOAT[{EMBED_DIM}])")
    con.commit()
    return con

def _pdf(data: bytes) -> str:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)

def _docx(data: bytes) -> str:
    return "\n".join(p.text for p in DocxDocument(io.BytesIO(data)).paragraphs)

def _chunks(text: str, size: int = 400, overlap: int = 80) -> list[str]:
    words = text.split()
    out, i = [], 0
    while i < len(words):
        out.append(" ".join(words[i : i + size]))
        i += size - overlap
    return [c for c in out if c.strip()]

def _pack(v: list[float]) -> bytes:
    return struct.pack(f"{len(v)}f", *v)

def _embed(texts: list[str]) -> list[list[float]]:
    all_vecs: list[list[float]] = []
    for i in range(0, len(texts), 64):
        result = ai.embeddings.create(model="voyage-3-lite", input=texts[i : i + 64])
        all_vecs.extend(d.embedding for d in result.data)
    return all_vecs

def store_resume(rid: str, text: str) -> int:
    cks  = _chunks(text)
    vecs = _embed(cks)
    con  = _db()
    try:
        old = [r[0] for r in con.execute("SELECT rowid FROM chunks WHERE resume_id=?", (rid,)).fetchall()]
        if old:
            ph = ",".join("?" * len(old))
            con.execute(f"DELETE FROM vecs   WHERE rowid IN ({ph})", old)
            con.execute(f"DELETE FROM chunks WHERE rowid IN ({ph})", old)
        for j, (ck, vec) in enumerate(zip(cks, vecs)):
            cid = f"{rid}_{j}"
            con.execute("INSERT INTO chunks(id, resume_id, idx, content) VALUES(?,?,?,?)", (cid, rid, j, ck))
            rowid = con.execute("SELECT rowid FROM chunks WHERE id=?", (cid,)).fetchone()[0]
            con.execute("INSERT INTO vecs(rowid, embedding) VALUES(?,?)", (rowid, _pack(vec)))
        con.commit()
    finally:
        con.close()
    return len(cks)

def query_resume(rid: str, query: str, n: int = 8) -> list[str]:
    q_vec = _embed([query])[0]
    con   = _db()
    try:
        total = con.execute("SELECT COUNT(*) FROM chunks WHERE resume_id=?", (rid,)).fetchone()[0]
        if total == 0:
            return []
        k = min(n, total)
        rows = con.execute("""
            SELECT c.content FROM vecs v
            JOIN chunks c ON c.rowid = v.rowid
            WHERE c.resume_id = ? AND v.embedding MATCH ? AND k = ?
            ORDER BY v.distance
        """, (rid, _pack(q_vec), k)).fetchall()
        return [r[0] for r in rows]
    except Exception as exc:
        log.warning("Vec search failed (%s); returning all chunks", exc)
        rows = con.execute("SELECT content FROM chunks WHERE resume_id=? ORDER BY idx LIMIT ?", (rid, n)).fetchall()
        return [r[0] for r in rows]
    finally:
        con.close()

def list_resume_ids() -> list[str]:
    con = _db()
    try:
        return sorted(r[0] for r in con.execute("SELECT DISTINCT resume_id FROM chunks").fetchall())
    finally:
        con.close()

def rewrite_cv(chunks: list[str], jd: str) -> str:
    ctx = "\n\n---\n\n".join(chunks)
    msg = ai.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=2048,
        messages=[{"role": "user", "content": (
            "You are an expert CV writer and career coach.\n\n"
            f"RESUME CONTEXT (most relevant sections):\n{ctx}\n\n"
            f"JOB DESCRIPTION:\n{jd}\n\n"
            "TASK:\n"
            "- Analyse the JD for required skills, keywords, and responsibilities.\n"
            "- Rewrite the CV to align strongly with the JD.\n"
            "- Keep all facts accurate - do NOT fabricate experience or qualifications.\n"
            "- Sections: Summary, Experience, Skills, Education, Certifications (if present).\n"
            "- Weave JD keywords naturally.\n"
            "- Return ONLY the final CV in clean markdown."
        )}],
    )
    return msg.content[0].text

TOOLS = [
    {
        "name": "upload_resume",
        "description": "Upload a resume (plain text OR base64-encoded PDF/DOCX). Parses, embeds, and stores in sqlite-vec. Returns a resume_id needed for generate_cv.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content":   {"type": "string", "description": "Resume text or base64 bytes."},
                "format":    {"type": "string", "enum": ["text", "pdf_base64", "docx_base64"], "default": "text"},
                "resume_id": {"type": "string", "description": "Custom ID (auto-generated if omitted)."},
            },
            "required": ["content"],
        },
    },
    {
        "name": "generate_cv",
        "description": "Retrieve relevant resume chunks via semantic search, then rewrite the CV with Claude.",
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
        if   fmt == "pdf_base64":  text = _pdf(base64.b64decode(content))
        elif fmt == "docx_base64": text = _docx(base64.b64decode(content))
        else:                      text = content
        if not text.strip():
            return {"error": "Could not extract text from the resume."}
        n = store_resume(rid, text)
        return {"resume_id": rid, "chunks_stored": n, "message": f"Stored '{rid}' ({n} chunks)."}

    if name == "generate_cv":
        rid = args["resume_id"]
        jd  = args["job_description"]
        cks = query_resume(rid, jd)
        if not cks:
            return {"error": f"No resume found for ID '{rid}'. Upload it first."}
        return {"resume_id": rid, "tailored_cv": rewrite_cv(cks, jd)}

    if name == "list_resumes":
        ids = list_resume_ids()
        return {"resume_ids": ids, "count": len(ids)}

    return {"error": f"Unknown tool: {name}"}

app = FastAPI(title="Resume MCP Server")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.get("/")
def root():
    return {"service": "Resume MCP Server", "status": "running", "tools": [t["name"] for t in TOOLS]}

@app.get("/health")
def health():
    con = _db()
    try:
        n = con.execute("SELECT COUNT(DISTINCT resume_id) FROM chunks").fetchone()[0]
    finally:
        con.close()
    return {"status": "ok", "resumes_stored": n}

@app.post("/mcp")
async def mcp_endpoint(request: Request):
    body   = await request.json()
    method = body.get("method")
    mid    = body.get("id")

    if method == "initialize":
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "resume-mcp", "version": "2.0.0"},
        }})

    if method == "tools/list":
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})

    if method == "tools/call":
        p = body.get("params", {})
        try:
            result = run_tool(p.get("name", ""), p.get("arguments", {}))
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                "isError": "error" in result,
            }})
        except Exception as exc:
            log.exception("tool error")
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": str(exc)}], "isError": True,
            }})

    return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {}})

@app.get("/mcp/sse")
async def sse_endpoint(request: Request):
    async def stream():
        yield 'data: {"jsonrpc":"2.0","method":"ping"}\n\n'
        while not await request.is_disconnected():
            await asyncio.sleep(20)
            yield 'data: {"jsonrpc":"2.0","method":"ping"}\n\n'
    return StreamingResponse(stream(), media_type="text/event-stream")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
