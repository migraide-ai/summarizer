import io
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, HttpUrl
from openai import OpenAI

app = FastAPI(title="Repo Summarizer", version="0.1")

GITHUB_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/#?]+)(?:/.*)?$")

# Simple skips (enough for the assignment)
SKIP_DIRS = {
    ".git", "node_modules", "dist", "build", "out",
    ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
}
SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".pdf", ".zip", ".tar", ".gz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib",
    ".mp4", ".mp3", ".mov", ".avi",
    ".ttf", ".otf", ".woff", ".woff2",
}

PRIORITY_FILES = [
    "README.md", "README.rst", "README.txt",
    "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg",
    "package.json", "tsconfig.json",
    "Cargo.toml", "go.mod",
    "pom.xml", "build.gradle", "build.gradle.kts",
    "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "Makefile", "LICENSE", "LICENSE.md", "LICENSE.txt",
]

NEBIUS_BASE_URL = "https://api.tokenfactory.nebius.com/v1/"


class SummarizeRequest(BaseModel):
    github_url: HttpUrl


def parse_github_url(url: str) -> Tuple[str, str]:
    m = GITHUB_RE.match(url.strip())
    if not m:
        raise ValueError("github_url must look like https://github.com/<owner>/<repo>")
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    return owner, repo


def github_headers() -> Dict[str, str]:
    # Optional but helps with GitHub rate limits
    token = os.getenv("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def get_default_branch(owner: str, repo: str) -> str:
    url = f"https://api.github.com/repos/{owner}/{repo}"
    with httpx.Client(timeout=30.0, headers=github_headers(), follow_redirects=True) as c:
        r = c.get(url)
        if r.status_code == 404:
            raise FileNotFoundError("Repository not found (is it public?).")
        r.raise_for_status()
        return r.json().get("default_branch") or "main"


def download_zipball(owner: str, repo: str, branch: str) -> Path:
    zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{branch}"
    tmp_root = Path(tempfile.mkdtemp(prefix="repo_summarizer_"))
    extract_dir = tmp_root / "repo"
    extract_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=60.0, headers=github_headers(), follow_redirects=True) as c:
        r = c.get(zip_url)
        if r.status_code == 404:
            raise FileNotFoundError("Repository or branch not found.")
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        z.extractall(extract_dir)

    # GitHub zipball contains exactly one top folder
    children = list(extract_dir.iterdir())
    repo_root = children[0] if len(children) == 1 and children[0].is_dir() else extract_dir
    return repo_root


def is_text_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            chunk = f.read(2048)
        return b"\x00" not in chunk
    except Exception:
        return False


def build_tree(root: Path, max_depth: int = 3, max_lines: int = 300) -> str:
    lines: List[str] = []

    def walk_dir(d: Path, depth: int):
        if len(lines) >= max_lines:
            return
        if depth > max_depth:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except Exception:
            return

        for p in entries:
            if len(lines) >= max_lines:
                return
            if p.is_dir():
                if p.name in SKIP_DIRS:
                    continue
                lines.append("  " * depth + f"{p.name}/")
                walk_dir(p, depth + 1)
            else:
                if p.suffix.lower() in SKIP_EXTS:
                    continue
                lines.append("  " * depth + p.name)

    walk_dir(root, 0)
    if len(lines) >= max_lines:
        lines.append("... (tree truncated)")
    return "\n".join(lines)


def read_file_limited(path: Path, max_chars: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if len(text) > max_chars:
        return text[:max_chars] + "\n... (truncated)\n"
    return text


def select_files(root: Path) -> List[Dict[str, str]]:
    chosen: List[Path] = []

    # pick priority files if present
    for name in PRIORITY_FILES:
        p = root / name
        if p.exists() and p.is_file():
            chosen.append(p)

    # if no README matched exactly, take any README* from root
    if not any(p.name.lower().startswith("readme") for p in chosen):
        for p in root.iterdir():
            if p.is_file() and p.name.lower().startswith("readme"):
                chosen.append(p)
                break

    # As a last resort, include up to 2 small “entry-ish” files from top-level
    if len(chosen) < 2:
        for p in root.iterdir():
            if p.is_file() and p.suffix.lower() in {".py", ".js", ".ts", ".go", ".rs"}:
                if p.suffix.lower() in SKIP_EXTS:
                    continue
                if p.stat().st_size < 80_000 and is_text_file(p):
                    chosen.append(p)
                if len(chosen) >= 2:
                    break

    # Read with small caps
    out: List[Dict[str, str]] = []
    for p in chosen[:8]:
        if p.suffix.lower() in SKIP_EXTS:
            continue
        if p.stat().st_size > 400_000:
            continue
        if not is_text_file(p):
            continue
        rel = str(p.relative_to(root))
        out.append({"path": rel, "content": read_file_limited(p, max_chars=20_000)})
    return out


def build_context(owner: str, repo: str, root: Path) -> str:
    tree = build_tree(root)
    files = select_files(root)

    payload = {
        "repo": {"owner": owner, "name": repo, "url": f"https://github.com/{owner}/{repo}"},
        "tree": tree,
        "files": files,
    }
    text = json.dumps(payload, ensure_ascii=False)

    # Hard cap overall context size (simple + effective)
    MAX_CONTEXT_CHARS = 90_000
    if len(text) > MAX_CONTEXT_CHARS:
        text = text[:MAX_CONTEXT_CHARS] + "\n... (overall context truncated)\n"
    return text


def call_nebius_llm(context: str) -> Dict[str, Any]:
    api_key = os.getenv("NEBIUS_API_KEY")
    if not api_key:
        raise RuntimeError("NEBIUS_API_KEY environment variable is not set.")

    model = os.getenv("NEBIUS_MODEL", "nvidia/Llama-3_1-Nemotron-Ultra-253B-v1")
    client = OpenAI(api_key=api_key, base_url=NEBIUS_BASE_URL)

    system = (
        "You are a senior software engineer. Summarize the repository using ONLY the provided context.\n"
        "Return ONLY valid JSON with exactly these keys:\n"
        '"summary": string,\n'
        '"technologies": array of strings,\n'
        '"structure": string.\n'
        "No markdown fences. No extra keys."
    )

    user = (
        "Context JSON:\n"
        f"{context}\n\n"
        "Instructions:\n"
        "- summary: 4-8 sentences, what it does + typical use\n"
        "- technologies: 5-15 main languages/frameworks/tools\n"
        "- structure: 1-3 sentences about layout (src/tests/docs/etc)\n"
    )

    resp = client.chat.completions.create(
        model=model,
        temperature=0.2,
        max_tokens=900,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )

    text = (resp.choices[0].message.content or "").strip()

    # Parse JSON (with a tiny fallback for occasional extra text)
    try:
        data = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end != -1 and end > start:
            data = json.loads(text[start : end + 1])
        else:
            raise RuntimeError("LLM returned non-JSON output.")

    # Minimal validation
    if not isinstance(data, dict):
        raise RuntimeError("LLM JSON is not an object.")
    if not isinstance(data.get("summary"), str):
        raise RuntimeError("LLM JSON missing 'summary' string.")
    if not isinstance(data.get("technologies"), list):
        raise RuntimeError("LLM JSON missing 'technologies' list.")
    if not isinstance(data.get("structure"), str):
        raise RuntimeError("LLM JSON missing 'structure' string.")

    data["technologies"] = [str(x).strip() for x in data["technologies"] if str(x).strip()][:20]
    data["summary"] = data["summary"].strip()
    data["structure"] = data["structure"].strip()
    return {"summary": data["summary"], "technologies": data["technologies"], "structure": data["structure"]}


@app.post("/summarize")
def summarize(req: SummarizeRequest):
    try:
        owner, repo = parse_github_url(str(req.github_url))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        branch = get_default_branch(owner, repo)
        root = download_zipball(owner, repo, branch)
        context = build_context(owner, repo, root)
        result = call_nebius_llm(context)
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Network error: {e}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.exception_handler(HTTPException)
def http_exception_handler(_, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "message": exc.detail},
    )
