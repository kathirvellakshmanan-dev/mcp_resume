"""
Resume MCP Client  ·  client.py
────────────────────────────────
Usage:
  # 1. Upload a resume (plain text)
  python client.py upload --file resume.txt

  # 2. Upload a PDF resume
  python client.py upload --file resume.pdf

  # 3. Generate a tailored CV
  python client.py generate --id <resume_id> --jd job_description.txt

  # 4. List stored resumes
  python client.py list

  # 5. Interactive wizard
  python client.py wizard

Set MCP_SERVER_URL env var (default: http://localhost:8000)
"""

import argparse, base64, json, os, sys
from pathlib import Path
import httpx

SERVER = os.environ.get("MCP_SERVER_URL", "http://localhost:8000").rstrip("/")
TIMEOUT = 120  # seconds (CV generation can be slow)

# ── low-level JSON-RPC helpers ────────────────────────────────────────────────
_id_counter = 0

def _next_id() -> int:
    global _id_counter
    _id_counter += 1
    return _id_counter

def rpc(method: str, params: dict = {}) -> dict:
    payload = {"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params}
    resp = httpx.post(f"{SERVER}/mcp", json=payload, timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"RPC error: {data['error']}")
    return data.get("result", {})

def call_tool(name: str, arguments: dict = {}) -> dict:
    result = rpc("tools/call", {"name": name, "arguments": arguments})
    if result.get("isError"):
        content_text = result["content"][0]["text"] if result.get("content") else "Unknown error"
        raise RuntimeError(f"Tool error: {content_text}")
    text = result["content"][0]["text"] if result.get("content") else "{}"
    return json.loads(text)

# ── initialize handshake ───────────────────────────────────────────────────────
def initialize():
    rpc("initialize", {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "resume-mcp-client", "version": "1.0.0"},
    })

# ── public API ────────────────────────────────────────────────────────────────
def upload_resume(file_path: str, resume_id: str | None = None) -> dict:
    """Upload a resume file (txt / pdf / docx) to the MCP server."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        fmt     = "pdf_base64"
        content = base64.b64encode(path.read_bytes()).decode()
    elif suffix in (".docx", ".doc"):
        fmt     = "docx_base64"
        content = base64.b64encode(path.read_bytes()).decode()
    else:
        fmt     = "text"
        content = path.read_text(encoding="utf-8", errors="replace")

    args = {"content": content, "format": fmt}
    if resume_id:
        args["resume_id"] = resume_id

    return call_tool("upload_resume", args)


def generate_cv(resume_id: str, job_description: str | Path) -> dict:
    """Generate a tailored CV given a resume_id and a job description (text or file path)."""
    if isinstance(job_description, Path) or (
        isinstance(job_description, str) and Path(job_description).exists() and len(job_description) < 300
    ):
        jd_text = Path(job_description).read_text(encoding="utf-8", errors="replace")
    else:
        jd_text = job_description  # treat as raw text

    return call_tool("generate_cv", {"resume_id": resume_id, "job_description": jd_text})


def list_resumes() -> dict:
    """List all resume IDs in the server's vector DB."""
    return call_tool("list_resumes")


def server_health() -> dict:
    resp = httpx.get(f"{SERVER}/health", timeout=10)
    resp.raise_for_status()
    return resp.json()

# ── pretty printers ────────────────────────────────────────────────────────────
def _sep(char="─", width=70):
    print(char * width)

def _print_result(label: str, data: dict):
    _sep()
    print(f"  {label}")
    _sep()
    for k, v in data.items():
        if k == "tailored_cv":
            print(f"\n{'═'*70}\n  TAILORED CV\n{'═'*70}")
            print(v)
            print('═'*70)
        else:
            print(f"  {k}: {v}")
    _sep()

# ── CLI ───────────────────────────────────────────────────────────────────────
def cmd_upload(args):
    initialize()
    print(f"⬆  Uploading '{args.file}' …")
    result = upload_resume(args.file, resume_id=getattr(args, "id", None))
    _print_result("Upload Result", result)
    print(f"\n✅  Resume ID: {result.get('resume_id')}  — save this for generate!")


def cmd_generate(args):
    initialize()
    jd_src = args.jd
    print(f"🤖  Generating tailored CV for resume '{args.id}' …")
    result = generate_cv(args.id, jd_src)
    _print_result("Generated CV", result)

    # optionally save to file
    if hasattr(args, "out") and args.out:
        out = Path(args.out)
        out.write_text(result["tailored_cv"], encoding="utf-8")
        print(f"\n💾  Saved to {out}")


def cmd_list(args):
    initialize()
    result = list_resumes()
    _print_result("Stored Resumes", result)


def cmd_health(_args):
    h = server_health()
    print(f"Server health: {h}")


def cmd_wizard(_args):
    """Interactive wizard — no flags needed."""
    print("\n🧙  Resume MCP Wizard")
    _sep()

    try:
        h = server_health()
        print(f"✅  Server reachable  |  chunks in DB: {h.get('chunks_in_db', '?')}")
    except Exception as e:
        print(f"❌  Cannot reach server at {SERVER}: {e}")
        sys.exit(1)

    initialize()

    print("\nWhat would you like to do?")
    print("  1. Upload a resume")
    print("  2. Generate a tailored CV")
    print("  3. List stored resumes")
    choice = input("\nEnter 1 / 2 / 3: ").strip()

    if choice == "1":
        fp = input("Path to resume file (txt/pdf/docx): ").strip()
        rid = input("Custom resume ID (leave blank for auto): ").strip() or None
        result = upload_resume(fp, resume_id=rid)
        _print_result("Upload Result", result)

    elif choice == "2":
        rid = input("Resume ID: ").strip()
        jd  = input("Job description (text) or path to .txt file: ").strip()
        result = generate_cv(rid, jd)
        _print_result("Generated CV", result)
        save = input("\nSave CV to file? Enter filename (or blank to skip): ").strip()
        if save:
            Path(save).write_text(result["tailored_cv"], encoding="utf-8")
            print(f"💾  Saved to {save}")

    elif choice == "3":
        result = list_resumes()
        _print_result("Stored Resumes", result)

    else:
        print("Invalid choice.")


# ── main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        prog="client",
        description="Resume MCP Client — upload resumes and generate tailored CVs.",
    )
    parser.add_argument("--server", default=SERVER, help="MCP server base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # upload
    p_up = sub.add_parser("upload", help="Upload a resume file")
    p_up.add_argument("--file", required=True, help="Path to resume (txt/pdf/docx)")
    p_up.add_argument("--id",   default=None,  help="Custom resume ID")

    # generate
    p_gen = sub.add_parser("generate", help="Generate tailored CV")
    p_gen.add_argument("--id",  required=True, help="Resume ID from upload")
    p_gen.add_argument("--jd",  required=True, help="Job description text or path to .txt file")
    p_gen.add_argument("--out", default=None,  help="Save output to this file")

    # list
    sub.add_parser("list", help="List stored resumes")

    # health
    sub.add_parser("health", help="Check server health")

    # wizard
    sub.add_parser("wizard", help="Interactive wizard (no flags needed)")

    args = parser.parse_args()

    # allow overriding server from flag
    global SERVER
    SERVER = args.server.rstrip("/")

    dispatch = {
        "upload":   cmd_upload,
        "generate": cmd_generate,
        "list":     cmd_list,
        "health":   cmd_health,
        "wizard":   cmd_wizard,
    }
    dispatch[args.cmd](args)


if __name__ == "__main__":
    main()
