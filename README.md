# Resume MCP Server

An MCP (Model Context Protocol) server that:
1. **Parses** resumes (PDF / DOCX / plain text)
2. **Tokenizes** them into a ChromaDB vector database
3. **Rewrites** the CV with Claude to match a given job description

---

## Files

| File | Purpose |
|------|---------|
| `main.py` | MCP server (FastAPI + ChromaDB + Claude) — deploy this |
| `client.py` | CLI client to talk to the server |
| `requirements.txt` | Python dependencies |
| `Procfile` | Railway / Heroku start command |
| `railway.toml` | Railway-specific config |

---

## Local Development

```bash
# 1. Create a virtual environment
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Set your Anthropic API key
export ANTHROPIC_API_KEY=sk-ant-...

# 4. Run the server
python main.py
# Server starts at http://localhost:8000
```

### Using the client

```bash
# Check server health
python client.py health

# Upload a resume (txt / pdf / docx)
python client.py upload --file resume.pdf

# Upload with a custom ID
python client.py upload --file resume.pdf --id john_doe

# Generate a tailored CV
python client.py generate --id john_doe --jd job_description.txt

# Generate and save output
python client.py generate --id john_doe --jd "We need a senior Python engineer..." --out tailored_cv.md

# List all stored resumes
python client.py list

# Interactive wizard (easiest)
python client.py wizard
```

---

## Deploy to Railway from GitHub

### Step 1 — Create a GitHub repo

```bash
git init
git add .
git commit -m "Initial commit — Resume MCP Server"

# Create a new repo on github.com, then:
git remote add origin https://github.com/YOUR_USERNAME/resume-mcp.git
git branch -M main
git push -u origin main
```

### Step 2 — Sign in to Railway

- Go to https://railway.app
- Click **Login** → sign in with GitHub

### Step 3 — Create a new project

1. Click **New Project**
2. Select **Deploy from GitHub repo**
3. Authorize Railway to access your GitHub (if first time)
4. Select your `resume-mcp` repository
5. Click **Deploy Now**

### Step 4 — Add environment variable

1. In your Railway project, click on the service tile
2. Go to the **Variables** tab
3. Click **New Variable**
4. Add:
   - **Name:** `ANTHROPIC_API_KEY`
   - **Value:** `sk-ant-your-key-here`
5. Click **Add**

Railway automatically redeploys when you save variables.

### Step 5 — Get your public URL

1. Go to the **Settings** tab of your service
2. Under **Networking** → click **Generate Domain**
3. Railway gives you a URL like `https://resume-mcp-production.up.railway.app`

### Step 6 — Test the deployed server

```bash
# Health check
curl https://your-app.up.railway.app/health

# Use the client against the live server
export MCP_SERVER_URL=https://your-app.up.railway.app
python client.py wizard
```

### Step 7 — Auto-deploy on push

Railway auto-deploys every time you push to `main`. To push updates:

```bash
git add .
git commit -m "Update server"
git push
```

---

## MCP Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Server info |
| `/health` | GET | Health check + chunk count |
| `/mcp` | POST | JSON-RPC 2.0 tool calls |
| `/mcp/sse` | GET | SSE keep-alive stream |

### Direct JSON-RPC example

```bash
# Initialize
curl -X POST https://your-app.up.railway.app/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'

# List tools
curl -X POST https://your-app.up.railway.app/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

# Upload resume
curl -X POST https://your-app.up.railway.app/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"upload_resume","arguments":{"content":"John Doe\nSenior Python Developer\n5 years experience...","format":"text","resume_id":"john"}}}'

# Generate CV
curl -X POST https://your-app.up.railway.app/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"generate_cv","arguments":{"resume_id":"john","job_description":"We are looking for a Senior Python Engineer with FastAPI experience..."}}}'
```

---

## Architecture

```
client.py  ──HTTP/JSON-RPC──▶  main.py (FastAPI)
                                    │
                          ┌─────────┴──────────┐
                     ChromaDB              Anthropic API
                  (vector store)         (claude-sonnet)
                  MiniLM embeddings      CV rewriting
```

### Data flow

1. **upload_resume** → extract text → chunk (400 words, 80 overlap) → embed (MiniLM) → store in ChromaDB
2. **generate_cv** → embed JD → semantic search top-8 chunks → Claude rewrites CV → return markdown

---

## Notes

- ChromaDB is **in-memory** by default — resumes are lost on restart. For persistence on Railway, add a Railway Volume and switch to `chromadb.PersistentClient(path="/data")` in `main.py`.
- The `sentence-transformers` model (`all-MiniLM-L6-v2`) downloads ~90 MB on first start — Railway's build cache will handle this after the first deploy.
