"""Обход всех экранов панели на стенде — UI-этап CI на VPS (11.12.2026).

Только GET и только внутри /admin: обходчик ничего не нажимает и не отправляет форм.
Для каждого пользователя стенда (менеджеры и админ) он идёт по ссылкам панели,
начиная с /admin. Каждую страницу открывает в четырёх режимах: компьютер или телефон,
светлая или тёмная тема. Собирает то, что ломает работу:

* HTTP ≥ 400 и необработанные ошибки JS (pageerror), ошибки консоли;
* горизонтальная прокрутка страницы (вёрстка шире экрана);
* на телефоне — низ страницы под нижним меню;
* текст, сливающийся с фоном (контраст < 3:1 у видимого текста) — в тёмной теме это
  ловит неопределённые переменные цвета.

Запуск внутри образа frunze-ci:ui рядом с запущенным стендом:
    python scripts/ci/ui_sweep.py --base http://127.0.0.1:8111 --out /out
Итог: /out/report.md, /out/report.json, /out/shots/*.png. Код выхода 1, если есть
находки уровня «ошибка» (HTTP ≥ 500, pageerror).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from playwright.sync_api import sync_playwright

USERS = ["medina", "daulet", "marsel", "grisha-admin"]
PASSWORD = "demo"
SKIP = re.compile(r"logout|\.csv|/media/|/export|/download|delete|remove|/api/", re.I)
MODES = [("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})]
THEMES = ["light", "dark"]

CONTRAST_JS = r"""
() => {
  function rgb(s){const m=s.match(/[\d.]+/g); return m?m.map(Number):null}
  function lum(c){const a=c.slice(0,3).map(v=>{v/=255;return v<=.03928?v/12.92:Math.pow((v+.055)/1.055,2.4)});
    return .2126*a[0]+.7152*a[1]+.0722*a[2]}
  function bg(el){while(el){const c=rgb(getComputedStyle(el).backgroundColor);
    if(c&&(c.length<4||c[3]>0.5))return c; el=el.parentElement}
    return rgb(getComputedStyle(document.documentElement).backgroundColor)||[255,255,255]}
  const out=[]; const seen=new Set();
  for(const el of document.querySelectorAll('body *')){
    if(!el.childNodes.length) continue;
    const own=[...el.childNodes].some(n=>n.nodeType===3&&n.textContent.trim().length>1);
    if(!own) continue;
    const r=el.getBoundingClientRect(); const cs=getComputedStyle(el);
    if(r.width<2||r.height<2||cs.visibility==='hidden'||cs.display==='none'||+cs.opacity<.5) continue;
    const fg=rgb(cs.color); if(!fg) continue; const b=bg(el);
    const L1=lum(fg),L2=lum(b); const k=(Math.max(L1,L2)+.05)/(Math.min(L1,L2)+.05);
    if(k<3){const t=el.textContent.trim().slice(0,40); if(seen.has(t))continue; seen.add(t);
      out.push({text:t,ratio:Math.round(k*100)/100,tag:el.tagName.toLowerCase(),cls:el.className&&String(el.className).slice(0,40)})}
    if(out.length>=8) break;
  }
  return out;
}
"""

LAYOUT_JS = r"""
() => {
  const d=document.documentElement;
  const res={overflowX: d.scrollWidth - d.clientWidth};
  const nav=document.querySelector('.main-nav');
  if(nav && getComputedStyle(nav).position==='fixed'){
    window.scrollTo(0, d.scrollHeight);
    const navTop=nav.getBoundingClientRect().top;
    let last=null;
    for(const el of document.querySelectorAll('main *, .layout *, body > *:not(.main-nav)')){
      if(nav.contains(el)) continue;
      const r=el.getBoundingClientRect(); if(r.height<4||r.width<4) continue;
      const cs=getComputedStyle(el); if(cs.position==='fixed') continue;
      if(!last||r.bottom>last) last=r.bottom;
    }
    res.underNav = last!==null ? Math.round(last-navTop) : null;
    window.scrollTo(0,0);
  }
  return res;
}
"""


def login(page, base, user):
    page.goto(base + "/admin/login")
    page.fill("#login", user)
    page.fill("#password", PASSWORD)
    page.locator("form").first.locator("button[type=submit], input[type=submit]").first.click()
    page.wait_for_load_state("networkidle")
    return "/admin/login" not in page.url


def crawl(page, base, limit):
    host = urlparse(base).netloc
    queue, seen = ["/admin"], set()
    while queue and len(seen) < limit:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            page.goto(base + path, wait_until="domcontentloaded", timeout=20000)
        except Exception:
            continue
        for href in page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))"):
            url = urldefrag(urljoin(base + path, href or ""))[0]
            u = urlparse(url)
            if u.netloc != host or not u.path.startswith("/admin") or SKIP.search(url):
                continue
            p = u.path + (("?" + u.query) if u.query else "")
            if p not in seen and p not in queue:
                queue.append(p)
    return sorted(seen)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8111")
    ap.add_argument("--out", default="ui-out")
    ap.add_argument("--limit", type=int, default=60, help="страниц на пользователя")
    ap.add_argument("--shots", type=int, default=30, help="скриншотов на пользователя и режим")
    args = ap.parse_args()
    out = Path(args.out)
    (out / "shots").mkdir(parents=True, exist_ok=True)
    findings, pages_total = [], 0

    def add(level, user, mode, theme, path, kind, detail):
        findings.append({"level": level, "user": user, "mode": mode, "theme": theme,
                         "path": path, "kind": kind, "detail": detail})

    with sync_playwright() as p:
        browser = p.chromium.launch()
        for user in USERS:
            ctx = browser.new_context(viewport=MODES[0][1])
            page = ctx.new_page()
            if not login(page, args.base, user):
                add("error", user, "-", "-", "/admin/login", "login", "вход не удался")
                ctx.close()
                continue
            paths = crawl(page, args.base, args.limit)
            ctx.close()
            for mode, viewport in MODES:
                for theme in THEMES:
                    ctx = browser.new_context(viewport=viewport, is_mobile=(mode == "mobile"),
                                              color_scheme=theme)
                    ctx.add_init_script(f"localStorage.setItem('frunze-theme','{theme}')")
                    page = ctx.new_page()
                    login(page, args.base, user)
                    errors: list[str] = []
                    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)[:200]))
                    page.on("console", lambda m: m.type == "error" and errors.append(
                        "console: " + m.text[:200]))
                    for i, path in enumerate(paths):
                        errors.clear()
                        try:
                            resp = page.goto(args.base + path, wait_until="networkidle", timeout=25000)
                        except Exception as exc:
                            add("error", user, mode, theme, path, "timeout", type(exc).__name__)
                            continue
                        pages_total += 1
                        status = resp.status if resp else 0
                        if status >= 500:
                            add("error", user, mode, theme, path, "http", status)
                        elif status >= 400:
                            add("warn", user, mode, theme, path, "http", status)
                        for e in errors:
                            # Стенд без сети: внешние скрипты/шрифты не грузятся — это не дефект.
                            if "ERR_" in e or "net::" in e or "Failed to load resource" in e:
                                continue
                            add("error" if e.startswith("pageerror") else "warn",
                                user, mode, theme, path, "js", e)
                        lay = page.evaluate(LAYOUT_JS)
                        if lay.get("overflowX", 0) > 1:
                            add("warn", user, mode, theme, path, "overflow-x", f"{lay['overflowX']}px")
                        if lay.get("underNav") and lay["underNav"] > 0:
                            add("warn", user, mode, theme, path, "under-nav", f"{lay['underNav']}px")
                        for c in page.evaluate(CONTRAST_JS):
                            add("warn", user, mode, theme, path, "contrast",
                                f"{c['ratio']}:1 «{c['text']}» <{c['tag']} {c['cls']}>")
                        if i < args.shots:
                            name = re.sub(r"[^a-zA-Z0-9]+", "_", path).strip("_") or "root"
                            page.screenshot(path=str(out / "shots" / f"{user}-{mode}-{theme}-{name}.png"),
                                            full_page=True)
                    ctx.close()
        browser.close()

    (out / "report.json").write_text(json.dumps({"pages": pages_total, "findings": findings},
                                                ensure_ascii=False, indent=1), encoding="utf-8")
    errs = [f for f in findings if f["level"] == "error"]
    lines = [f"# UI-обход: {pages_total} открытий страниц, ошибок {len(errs)}, "
             f"предупреждений {len(findings) - len(errs)}", ""]
    groups: dict[tuple, list] = {}
    for f in findings:
        groups.setdefault((f["level"], f["kind"], f["path"], str(f["detail"])), []).append(
            f"{f['user']}/{f['mode']}/{f['theme']}")
    for (level, kind, path, detail), where in sorted(groups.items()):
        lines.append(f"- **{level}** `{kind}` {path} — {detail}  ({len(where)}: {', '.join(where[:4])})")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:60]))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
