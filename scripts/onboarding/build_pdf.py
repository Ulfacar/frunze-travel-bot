"""Собрать PDF инструкций из docs/onboarding/*.md (Chrome headless, как сборка 30.11).

Паролей в PDF не кладёт: пароль Алан выдаёт лично.

    .venv/Scripts/python scripts/onboarding/build_pdf.py OUT_DIR dlya-grishi dlya-dauleta dlya-marselya
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parents[2] / "docs" / "onboarding"
CHROME = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]
CSS = """
@page { size: A4; margin: 16mm 15mm; }
body { font-family: "Segoe UI", Arial, sans-serif; font-size: 11pt; line-height: 1.45; color: #1d1d1f; }
h1 { font-size: 20pt; margin: 0 0 6pt; } h2 { font-size: 14pt; margin: 18pt 0 6pt; break-after: avoid; }
h3 { font-size: 12pt; margin: 12pt 0 4pt; break-after: avoid; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; break-inside: avoid; }
th, td { border: 1px solid #d0d0d5; padding: 4pt 6pt; vertical-align: top; text-align: left; }
th { background: #f2f2f5; } code { font-family: Consolas, monospace; background: #f2f2f5; padding: 0 2pt; }
blockquote { border-left: 3pt solid #c9a227; margin: 8pt 0; padding: 2pt 10pt; background: #fbf8ec; }
img { max-width: 100%; border: 1px solid #ddd; break-inside: avoid; } hr { border: 0; border-top: 1px solid #ddd; }
"""


def build(name: str, out_dir: Path) -> Path:
    md_path = ROOT / f"{name}.md"
    text = md_path.read_text(encoding="utf-8")
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), name)
    html = (f'<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>{title}</title>'
            f'<base href="{ROOT.as_uri()}/"><style>{CSS}</style></head><body>{body}</body></html>')
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
        f.write(html)
        tmp = Path(f.name)
    out = out_dir / f"{title}.pdf".replace("/", "-").replace(":", "")
    chrome = next(p for p in CHROME if Path(p).exists())
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--allow-file-access-from-files",
                    "--no-pdf-header-footer", f"--print-to-pdf={out}", tmp.as_uri()],
                   check=True, capture_output=True, timeout=120)
    tmp.unlink(missing_ok=True)
    return out


if __name__ == "__main__":
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)
    for n in sys.argv[2:]:
        print(build(n, out_dir))
