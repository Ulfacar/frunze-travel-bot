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
  function inside(r,a){const q=a.getBoundingClientRect();
    return r.left>=q.left-1&&r.right<=q.right+1&&r.top>=q.top-1&&r.bottom<=q.bottom+1}
  function bg(el){const r=el.getBoundingClientRect();
    while(el){const cs=getComputedStyle(el);
    // Фон считается, только если текст лежит внутри этого элемента: подпись,
    // вынесенная за столбик графика (top:-18px), стоит на фоне страницы.
    const hit=inside(r,el);
    if(hit&&cs.backgroundImage&&cs.backgroundImage!=='none') return null;   // градиент — не мерим
    const c=rgb(cs.backgroundColor);
    if(hit&&c&&(c.length<4||c[3]>0.5))return c; el=el.parentElement}
    return page()}
  // Фон страницы: прозрачный <html> — не чёрный (так 11.12 вышло 832 ложных «2.77:1»).
  function page(){for(const e of [document.body,document.documentElement]){
    const c=e&&rgb(getComputedStyle(e).backgroundColor); if(c&&(c.length<4||c[3]>0.5)) return c}
    return [255,255,255]}
  const out=[]; const seen=new Set();
  for(const el of document.querySelectorAll('body *')){
    if(!el.childNodes.length) continue;
    const own=[...el.childNodes].some(n=>n.nodeType===3&&n.textContent.trim().length>1);
    if(!own) continue;
    const r=el.getBoundingClientRect(); const cs=getComputedStyle(el);
    if(r.width<2||r.height<2||cs.visibility==='hidden'||cs.display==='none'||+cs.opacity<.5) continue;
    if(el.closest('details:not([open]) > :not(summary)')) continue;   // закрытое меню не видно
    const fg=rgb(cs.color); if(!fg) continue; const b=bg(el); if(!b) continue;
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
      // Только видимое содержимое в потоке: выезжающие панели, поповеры, скрытое — мимо.
      let off=false;
      for(let a=el;a&&a!==document.body;a=a.parentElement){const s=getComputedStyle(a);
        if(s.position==='fixed'||s.position==='sticky'||s.visibility==='hidden'||+s.opacity===0
           ||a.hidden||a.inert||a.getAttribute('aria-hidden')==='true'){off=true;break}}
      if(off) continue;
      // Выдвижная панель, убранная за край документа, — не содержимое страницы.
      if(r.top + window.scrollY >= d.scrollHeight - 1) continue;
      if(el.closest('details:not([open]) > :not(summary)')) continue;
      if(!last||r.bottom>last) last=r.bottom;
    }
    res.underNav = last!==null ? Math.round(last-navTop) : null;
    window.scrollTo(0,0);
  }
  return res;
}
"""


def guard(ctx, base):
    """Пропускаем только GET (и POST входа) к стенду; остальное — abort и учёт."""
    blocked: list[str] = []

    def handle(route, request):
        if request.method == "GET" or (request.method == "POST"
                                        and request.url == base + "/admin/login"):
            return route.continue_()
        blocked.append(f"{request.method} {request.url}")
        return route.abort()

    ctx.route("**/*", handle)
    return blocked


def shape(path_query):
    """Форма маршрута: сегменты с цифрами — {id}, у запроса только имена ключей.
    80 карточек /admin/conversation/<id> — один экран, открываем его один раз."""
    u = urlparse(path_query)
    segs = ["{id}" if re.search(r"\d", seg) else seg for seg in u.path.split("/")]
    # Значение без цифр определяет экран (view=week, scope=visa) — сохраняем;
    # с цифрами (id, дата, страница) — только имя ключа.
    parts = sorted({(kv.split("=", 1)[0] if re.search(r"\d", kv.partition("=")[2]) else kv)
                    for kv in u.query.split("&") if kv})
    return "/".join(segs) + ("?" + "&".join(parts) if parts else "")


def in_admin(path):
    return path == "/admin" or path.startswith("/admin/")


def login(page, base, user):
    page.goto(base + "/admin/login")
    page.fill("#login", user)
    page.fill("#password", PASSWORD)
    page.locator("form").first.locator("button[type=submit], input[type=submit]").first.click()
    page.wait_for_load_state("networkidle")
    return "/admin/login" not in page.url


def crawl(page, base, limit):
    host = urlparse(base).netloc
    queue, seen, problems, shapes = ["/admin"], set(), [], {shape("/admin")}
    while queue and len(seen) < limit:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            page.goto(base + path, wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            problems.append(f"{path}: {type(exc).__name__}")
            continue
        if urlparse(page.url).netloc != host or not in_admin(urlparse(page.url).path):
            problems.append(f"{path}: увело на {page.url}")
            continue
        for href in page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))"):
            url = urldefrag(urljoin(base + path, href or ""))[0]
            u = urlparse(url)
            if u.netloc != host or not in_admin(u.path) or SKIP.search(url):
                continue
            p = u.path + (("?" + u.query) if u.query else "")
            if shape(p) not in shapes:
                shapes.add(shape(p))
                queue.append(p)
    return sorted(seen), problems, queue


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8111")
    ap.add_argument("--out", default="ui-out")
    ap.add_argument("--limit", type=int, default=150, help="страниц на пользователя")
    ap.add_argument("--shots", type=int, default=30, help="скриншотов на пользователя и режим")
    args = ap.parse_args()
    if args.limit < 1:
        ap.error("--limit должен быть > 0")
    out = Path(args.out)
    (out / "shots").mkdir(parents=True, exist_ok=True)
    findings, pages_total = [], 0

    def add(level, user, mode, theme, path, kind, detail):
        findings.append({"level": level, "user": user, "mode": mode, "theme": theme,
                         "path": path, "kind": kind, "detail": detail})

    state = {"complete": False}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for user in USERS:
                ctx = browser.new_context(viewport=MODES[0][1], service_workers="block")
                blocked = guard(ctx, args.base)
                page = ctx.new_page()
                if not login(page, args.base, user):
                    add("error", user, "-", "-", "/admin/login", "login", "вход не удался")
                    ctx.close()
                    continue
                paths, problems, left = crawl(page, args.base, args.limit)
                for pr in problems:
                    add("error", user, "-", "-", "crawl", "crawl", pr)
                if left:
                    add("error", user, "-", "-", "crawl", "coverage",
                        f"лимит {args.limit}: не открыто {len(left)} ссылок, напр. {left[:3]}")
                if len(paths) < 3:
                    add("error", user, "-", "-", "crawl", "coverage", f"найдено всего {len(paths)} страниц")
                for b in blocked:
                    add("warn", user, "-", "-", "crawl", "blocked-write", b)
                ctx.close()
                for mode, viewport in MODES:
                    for theme in THEMES:
                        ctx = browser.new_context(viewport=viewport, is_mobile=(mode == "mobile"),
                                                  color_scheme=theme, service_workers="block")
                        blocked = guard(ctx, args.base)
                        ctx.add_init_script(f"localStorage.setItem('frunze-theme','{theme}')")
                        page = ctx.new_page()
                        if not login(page, args.base, user):
                            add("error", user, mode, theme, "/admin/login", "login", "вход не удался")
                            ctx.close()
                            continue
                        errors: list[str] = []
                        page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)[:200]))
                        page.on("console", lambda m: m.type == "error" and errors.append(
                            "console: " + m.text[:200]))
                        host = urlparse(args.base).netloc
                        page.on("response", lambda r: r.status >= 400 and urlparse(r.url).netloc == host
                                and errors.append(f"resource {r.status}: {r.url[:160]}"))
                        page.on("requestfailed", lambda r: urlparse(r.url).netloc == host
                                and r.method == "GET"
                                and errors.append(f"requestfailed: {r.url[:160]}"))
                        for i, path in enumerate(paths):
                            errors.clear()
                            try:
                                resp = page.goto(args.base + path, wait_until="networkidle", timeout=25000)
                            except Exception as exc:
                                add("error", user, mode, theme, path, "timeout", type(exc).__name__)
                                continue
                            pages_total += 1
                            if not in_admin(urlparse(page.url).path) or "/admin/login" in page.url:
                                add("error", user, mode, theme, path, "session", f"увело на {page.url}")
                                continue
                            status = resp.status if resp else 0
                            if status >= 500:
                                add("error", user, mode, theme, path, "http", status)
                            elif status >= 400:   # ссылка из панели ведёт в 4xx — сломана
                                add("error", user, mode, theme, path, "http", status)
                            for e in errors:
                                # Стенд без сети: внешний ресурс (шрифт, CDN) не грузится. Свои
                                # ресурсы стенда ловятся отдельно по URL (resource/requestfailed).
                                if e.startswith("console:") and "ERR_INTERNET_DISCONNECTED" in e:
                                    add("info", user, mode, theme, path, "offline-ext", e)
                                    continue
                                level = ("error" if e.startswith("pageerror")
                                         or e.startswith("resource 5") else "warn")
                                add(level, user, mode, theme, path, "js", e)
                            try:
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
                            except Exception as exc:
                                add("error", user, mode, theme, path, "probe", type(exc).__name__)
                        for b in blocked:
                            add("warn", user, mode, theme, "-", "blocked-write", b)
                        ctx.close()
            browser.close()
        state["complete"] = True
    except Exception as exc:
        add("error", "-", "-", "-", "-", "crash", f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        write_report(out, pages_total, findings, state["complete"])
    errs = [f for f in findings if f["level"] == "error"]
    return 1 if errs or not state["complete"] else 0


def write_report(out, pages_total, findings, complete):
    (out / "report.json").write_text(json.dumps({"pages": pages_total, "complete": complete,
                                                 "findings": findings},
                                                ensure_ascii=False, indent=1), encoding="utf-8")
    errs = [f for f in findings if f["level"] == "error"]
    infos = [f for f in findings if f["level"] == "info"]
    findings = [f for f in findings if f["level"] != "info"]
    lines = [f"# UI-обход{'' if complete else ' (НЕ ЗАВЕРШЁН)'}: {pages_total} открытий страниц, ошибок {len(errs)}, "
             f"предупреждений {len(findings) - len(errs)}",
             f"(инфо: {len(infos)} офлайн-отказов внешних ресурсов — стенд без сети)", ""]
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
