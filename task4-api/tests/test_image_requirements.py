"""The Docker image installs requirements-image.txt (the search of task 2 without its ingestion): its pins must stay
equal to task2-rag/requirements.txt and task3-agent/requirements.txt, and the API must not need the ingestion
libraries.  python tests/test_image_requirements.py"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
INGESTION = {"pymupdf", "python-docx", "beautifulsoup4", "lxml"}
FAILED = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


def pins(path: Path) -> dict:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"([A-Za-z0-9_.-]+)==(\S+)", line.split("#")[0].strip())
        if m:
            out[m.group(1).lower()] = m.group(2)
    return out


image = pins(ROOT / "requirements-image.txt")
full = {**pins(REPO / "task2-rag" / "requirements.txt"), **pins(REPO / "task3-agent" / "requirements.txt")}
check("every pin of the image equals the pin of task 2 / task 3",
      {k: v for k, v in image.items() if full.get(k) != v} == {})
check("the image has every library of task 2 / task 3 except the ingestion ones", set(full) - set(image) == INGESTION)
check("requirements-image.txt includes the API's own requirements.txt",
      "-r requirements.txt" in (ROOT / "requirements-image.txt").read_text(encoding="utf-8"))
check("the Dockerfile installs requirements-image.txt", "requirements-image.txt" in (ROOT / "Dockerfile").read_text())

# nothing the API runs imports the ingestion libraries (only task2-rag/rag/ingest does)
pattern = re.compile(r"^\s*(import|from)\s+(fitz|pymupdf|docx|bs4|lxml)\b", re.M)
places = [REPO / "task4-api" / "api", REPO / "task3-agent" / "agent", REPO / "task3-agent" / "tools",
          REPO / "task3-agent" / "mcp_server", *[p for p in (REPO / "task2-rag" / "rag").iterdir()
                                                 if p.is_dir() and p.name not in ("ingest", "__pycache__")]]
hits = [str(f) for d in places for f in d.rglob("*.py") if pattern.search(f.read_text(encoding="utf-8"))]
check(f"no ingestion import outside rag/ingest: {hits}", hits == [])

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
