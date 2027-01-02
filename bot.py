import os
import sys
import json
import time
import calendar
import re
import requests
import feedparser
from datetime import datetime, timedelta, timezone
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

# =========================
# CONFIGURACIÓN
# =========================
WP_URL = os.environ.get("WP_URL", "https://amalaya.com.co").rstrip("/")
WP_USER = os.environ.get("WP_USER", "")
WP_PASSWORD = os.environ.get("WP_PASSWORD", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

POSTS_PER_RUN = 15       # máximo por ejecución
HOURS_LIMIT = int(os.environ.get("HOURS_LIMIT", "18"))  # corre cada 6 h; 18 h cubre retrasos de GitHub
CANDIDATE_BUFFER = 35    # candidatos a recolectar antes de filtrar
SEEN_MAX = 2000          # URLs recordadas en state.json
RECENT_DAYS = 4          # días de titulares publicados que se usan para no repetir temas
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AmalayaBot/2.0; +https://amalaya.com.co)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-CO,es;q=0.9",
}
KEYWORD = "vallenat"     # filtro cuando se usa el feed general de un sitio
SCRAPE_LIMIT = 12        # enlaces a revisar por sección cuando la fuente no tiene RSS
COLOMBIA_TZ = timezone(timedelta(hours=-5))

ALLOWED_CATS = ["historia", "lanzamientos", "videos", "artistas", "festivales", "podcasts", "cronicas"]
ALLOWED_CATS_STR = ", ".join(ALLOWED_CATS)

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCES_PATH = os.path.join(BOT_DIR, "sources.json")
STATE_PATH = os.path.join(BOT_DIR, "state.json")

# =========================
# FUNCIONES DE APOYO
# =========================
_jwt_cache = {"token": None, "ts": 0}

def get_jwt_token(force=False):
    # Reutiliza el token durante 30 min en vez de pedir uno nuevo en cada llamada
    if not force and _jwt_cache["token"] and time.time() - _jwt_cache["ts"] < 1800:
        return _jwt_cache["token"]
    url = f"{WP_URL}/wp-json/jwt-auth/v1/token"
    try:
        r = requests.post(url, json={"username": WP_USER, "password": WP_PASSWORD}, timeout=30)
        token = r.json().get("token")
        if not token:
            print(f"[ERROR JWT] {r.status_code} - {r.text[:200]}")
            return None
        _jwt_cache.update(token=token, ts=time.time())
        return token
    except Exception as e:
        print(f"[ERROR JWT] {e}")
        return None

def wp_headers():
    return {"Authorization": f"Bearer {get_jwt_token()}", "Content-Type": "application/json"}

def find_image_url(soup, entry):
    # Estrategia 1: og:image
    og = soup.find("meta", property="og:image")
    if og and og.get("content", "").strip():
        url = og["content"].strip()
        if any(url.lower().endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp"]):
            return url
        return url

    # Estrategia 2: primera <img> válida en el cuerpo
    for img in soup.find_all("img"):
        src = img.get("src", "") or img.get("data-src", "") or img.get("data-lazy-src", "")
        if not src:
            continue
        if any(src.lower().endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp"]):
            if any(skip in src.lower() for skip in ["logo", "icon", "avatar", "pixel", "spacer"]):
                continue
            return src

    # Estrategia 3: enclosure del feed
    if hasattr(entry, "enclosures") and entry.enclosures:
        for enc in entry.enclosures:
            if enc.get("type", "").startswith("image/"):
                return enc.get("href") or enc.get("url")

    return None

def upload_media(img_url, title):
    try:
        r = requests.get(img_url, headers=HEADERS, timeout=25)
        if r.status_code != 200:
            return None
        ctype = r.headers.get("Content-Type", "").lower()
        if not ctype.startswith("image/"):
            return None
        filename = f"amalaya-{int(time.time())}.jpg"
        h = {
            "Authorization": f"Bearer {get_jwt_token()}",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": ctype or "image/jpeg"
        }
        up = requests.post(f"{WP_URL}/wp-json/wp/v2/media", headers=h, data=r.content, timeout=40)
        if up.status_code in [200, 201]:
            return up.json()
        print(f"[ERROR media] {up.status_code} - {up.text[:200]}")
        return None
    except Exception as e:
        print(f"[ERROR media] {e}")
        return None

def call_openai(prompt):
    try:
        res = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": OPENAI_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"}
            },
            timeout=60
        )
        if res.status_code != 200:
            print(f"[ERROR OpenAI] {res.status_code} - {res.text[:300]}")
            return None
        return json.loads(res.json()["choices"][0]["message"]["content"])
    except Exception as e:
        print(f"[ERROR OpenAI] {e}")
        return None

def p_block(text):
    return (
        '<!-- wp:paragraph {"className":"p1"} -->\n'
        f'<p class="p1">{text}</p>\n'
        '<!-- /wp:paragraph -->'
    )

def img_block(media_id, media_url, alt=""):
    return (
        f'<!-- wp:image {{"id":{media_id},"sizeSlug":"large"}} -->\n'
        f'<figure class="wp-block-image size-large">'
        f'<img src="{media_url}" alt="{alt}" class="wp-image-{media_id}"/>'
        f'</figure>\n'
        '<!-- /wp:image -->'
    )

def build_content(data, media, portada_tag):
    title    = data.get("title", "").strip()
    seo      = data.get("seo", "").strip()
    p1       = data.get("p1", "").strip()
    p2       = data.get("p2", "").strip()
    p3       = data.get("p3", "").strip()
    p4       = data.get("p4", "").strip()
    alt      = data.get("img_alt", "").strip()
    category = data.get("category", "artistas").strip()
    tags_list = list(data.get("tags", []))

    if portada_tag:
        tags_list = [portada_tag] + [t for t in tags_list if t not in ("principal", "secundarios")]
    tags_str = ", ".join(tags_list)

    blocks = [
        p_block(title),
        p_block(seo),
        p_block(p1),
        img_block(media["id"], media["source_url"], alt),
        p_block(p2),
        p_block(p3),
    ]
    if p4:
        blocks.append(p_block(p4))

    blocks.append(p_block(category))
    blocks.append(p_block(tags_str))
    blocks.append(p_block("#autopublicar"))

    return "\n\n".join(blocks)

def entry_timestamp(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return calendar.timegm(t)  # feedparser entrega UTC
    return None

def parse_feed(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        feed = feedparser.parse(r.content)
        return feed if feed.entries else None
    except Exception:
        return None

def discover_feeds(page_url):
    """Busca <link rel="alternate" type="application/rss+xml"> en la página."""
    try:
        r = requests.get(page_url, headers=HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for link in soup.find_all("link", rel="alternate"):
            t = (link.get("type") or "").lower()
            if ("rss" in t or "atom" in t) and link.get("href"):
                href = urljoin(page_url, link["href"])
                if "comments" not in href:
                    out.append(href)
        return out
    except Exception:
        return []

def resolve_source(source):
    """Devuelve (feed, url_usada, filtrar_por_palabra) para una fuente.
    Una fuente puede ser una URL (str) o {"url": ..., "feed": ..., "filter": bool}."""
    if isinstance(source, dict):
        page = source.get("url", "")
        if source.get("feed"):
            feed = parse_feed(source["feed"])
            return feed, source["feed"], bool(source.get("filter", False))
    else:
        page = source

    # 1) Feed propio de la sección (WordPress: <url>/feed/)
    cand = urljoin(page if page.endswith("/") else page + "/", "feed/")
    feed = parse_feed(cand)
    if feed:
        return feed, cand, False

    # 2) Feeds anunciados en la propia página
    for href in discover_feeds(page):
        feed = parse_feed(href)
        if feed:
            root = f"{urlparse(page).scheme}://{urlparse(page).netloc}"
            is_general = href.rstrip("/") in (root + "/feed", root + "/rss", root + "/feed/rss")
            return feed, href, is_general or "vallenat" not in href.lower()

    # 3) Feed general del dominio, filtrado por palabra clave
    root = f"{urlparse(page).scheme}://{urlparse(page).netloc}"
    for path in ("/feed/", "/rss", "/rss.xml", "/feed.xml"):
        feed = parse_feed(root + path)
        if feed:
            return feed, root + path, True

    return None, None, False

def entry_matches_keyword(entry):
    blob = " ".join([
        entry.get("title", ""),
        entry.get("summary", ""),
        entry.get("link", ""),
        " ".join(t.get("term", "") for t in entry.get("tags", []) or []),
    ]).lower()
    return KEYWORD in blob

# ── Fuentes sin RSS: leer la página de la sección ────────────────────────────
DATE_META_KEYS = [
    ("property", "article:published_time"),
    ("property", "og:article:published_time"),
    ("name", "article:published_time"),
    ("itemprop", "datePublished"),
    ("name", "pubdate"),
    ("name", "publish-date"),
    ("name", "date"),
    ("property", "article:modified_time"),
]
SKIP_PATH_PARTS = ("/tag/", "/tags/", "/category/", "/categoria/", "/autor/", "/author/",
                   "/page/", "/wp-content/", "/feed", "/buscar", "/search")

def parse_date(value):
    if not value:
        return None
    value = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", value)
        if not m:
            return None
        dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=COLOMBIA_TZ)
    return dt.timestamp()

def article_timestamp(soup, html):
    for attr, key in DATE_META_KEYS:
        tag = soup.find("meta", attrs={attr: key})
        ts = parse_date(tag.get("content") if tag else None)
        if ts:
            return ts
    m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
    if m:
        ts = parse_date(m.group(1))
        if ts:
            return ts
    t = soup.find("time", attrs={"datetime": True})
    return parse_date(t["datetime"]) if t else None

def article_title(soup):
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        return og["content"].strip()
    h1 = soup.find("h1")
    return h1.get_text(strip=True) if h1 else ""

def http_get(url, timeout=20):
    """GET con un reintento si el sitio pide esperar (429/503), respetando Retry-After."""
    r = requests.get(url, headers=HEADERS, timeout=timeout)
    if r.status_code in (429, 503):
        try:
            wait = min(int(r.headers.get("Retry-After", "10")), 30)
        except ValueError:
            wait = 10
        time.sleep(wait)
        r = requests.get(url, headers=HEADERS, timeout=timeout)
    return r

def section_links(page):
    """Enlaces a artículos que aparecen en la página de la sección, en orden."""
    r = http_get(page)
    if r.status_code != 200:
        print(f"[AVISO] {page} respondió {r.status_code}")
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    base = urlparse(page)
    links = []
    for a in soup.find_all("a", href=True):
        url = urljoin(page, a["href"]).split("#")[0].split("?")[0]
        p = urlparse(url)
        if p.netloc != base.netloc or p.path.rstrip("/") == base.path.rstrip("/"):
            continue
        if any(part in p.path.lower() for part in SKIP_PATH_PARTS):
            continue
        slug = p.path.rstrip("/").rsplit("/", 1)[-1]
        if len(slug) < 20 or slug.count("-") < 2:
            continue
        if url not in links:
            links.append(url)
    return links

def scrape_source(page, seen, mark_seen, now):
    """Devuelve [(ts, entry, soup)] con artículos recientes de una sección sin RSS."""
    section_path = urlparse(page).path.rstrip("/") + "/"
    links = [l for l in section_links(page) if l not in seen][:SCRAPE_LIMIT]
    out, old, undated, off_topic = [], 0, 0, 0
    for link in links:
        try:
            r = http_get(link)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
        except Exception:
            continue
        ts = article_timestamp(soup, r.text)
        if ts is None:
            undated += 1
            mark_seen(link)
            continue
        if now - ts > HOURS_LIMIT * 3600:
            old += 1
            mark_seen(link)
            continue
        title = article_title(soup)
        if not urlparse(link).path.startswith(section_path):
            blob = (title + " " + " ".join(p.get_text() for p in soup.find_all("p"))).lower()
            if KEYWORD not in blob:
                off_topic += 1
                mark_seen(link)
                continue
        entry = feedparser.FeedParserDict(link=link, title=title)
        out.append((ts, entry, soup))
    return out, len(links), old, undated, off_topic

def wp_recent_titles(days):
    """Titulares publicados o en borrador en WordPress en los últimos días."""
    after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        r = requests.get(
            f"{WP_URL}/wp-json/wp/v2/posts",
            headers={"Authorization": f"Bearer {get_jwt_token()}"},
            params={"per_page": 100, "after": after, "status": "publish,draft,future,pending",
                    "_fields": "title"},
            timeout=30,
        )
        if r.status_code != 200:
            print(f"[AVISO] No se pudieron leer los posts recientes de WP: {r.status_code}")
            return []
        return [BeautifulSoup(p["title"]["rendered"], "html.parser").get_text() for p in r.json()]
    except Exception as e:
        print(f"[AVISO] No se pudieron leer los posts recientes de WP: {e}")
        return []

def save_state(state, seen_list):
    state["seen_urls"] = seen_list[-SEEN_MAX:]
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

# =========================
# PROCESO PRINCIPAL
# =========================
def main():
    if not os.path.exists(SOURCES_PATH):
        return
    with open(SOURCES_PATH, "r") as f:
        sources = json.load(f)

    state = {"seen_urls": []}
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r") as f:
            state = json.load(f)
    # Lista ordenada (la más vieja primero) + set para búsquedas rápidas
    seen_list = list(dict.fromkeys(state.get("seen_urls", [])))
    seen = set(seen_list)

    def mark_seen(url):
        if url not in seen:
            seen.add(url)
            seen_list.append(url)

    if not get_jwt_token():
        print("[FATAL] No se pudo obtener el token de WordPress. Revisa WP_URL / WP_USER / WP_PASSWORD.")
        sys.exit(1)

    # ── FASE 1a: leer todos los feeds (barato) ────────────────────────────────
    now = time.time()
    entries = []
    for source in sources.get("sites", []):
        name = source.get("url") if isinstance(source, dict) else source
        feed, used, use_filter = resolve_source(source)
        if not feed:
            try:
                found, checked, old, undated, off = scrape_source(name, seen, mark_seen, now)
            except Exception as e:
                print(f"[FUENTE ERROR] {name} - {e}")
                continue
            entries.extend(found)
            print(f"[FUENTE HTML] {name} | {checked} enlaces revisados, {len(found)} nuevas, "
                  f"{old} viejas, {undated} sin fecha, {off} fuera de tema")
            continue
        fresh = 0
        for entry in feed.entries:
            link = entry.get("link")
            ts = entry_timestamp(entry)
            if not link or link in seen or ts is None:
                continue
            if now - ts > HOURS_LIMIT * 3600:
                continue
            if use_filter and not entry_matches_keyword(entry):
                continue
            entries.append((ts, entry, None))
            fresh += 1
        print(f"[FUENTE OK] {name} -> {used} | {len(feed.entries)} entradas, {fresh} nuevas{' (filtrado)' if use_filter else ''}")

    # Más recientes primero, y sin repetir enlaces entre fuentes
    entries.sort(key=lambda x: x[0], reverse=True)

    # ── FASE 1b: descargar artículos hasta llenar el buffer ───────────────────
    candidates = []
    used_links = set()
    for _, entry, cached_soup in entries:
        if len(candidates) >= CANDIDATE_BUFFER:
            break
        if entry.link in used_links:
            continue
        used_links.add(entry.link)
        try:
            soup = cached_soup
            if soup is None:
                r = requests.get(entry.link, headers=HEADERS, timeout=20)
                soup = BeautifulSoup(r.text, "html.parser")
            text = " ".join([p.get_text() for p in soup.find_all("p")])

            img_url = find_image_url(soup, entry)
            if not img_url:
                print(f"[SKIP sin imagen] {entry.link}")
                mark_seen(entry.link)
                continue

            candidates.append({
                "url": entry.link,
                "title": entry.get("title", ""),
                "text": text[:6000],
                "img_url": img_url,
            })
        except Exception as e:
            print(f"[SKIP error descarga] {entry.link} - {e}")
            continue

    if not candidates:
        print("[INFO] No hay candidatos nuevos para este run.")
        save_state(state, seen_list)
        return

    print(f"[INFO] {len(candidates)} candidatos encontrados")

    # ── FASE 2: ranking + deduplicación ───────────────────────────────────────
    cutoff = time.time() - RECENT_DAYS * 86400
    recent = [r for r in state.get("recent_posts", []) if r.get("ts", 0) >= cutoff]
    recent_titles = list(dict.fromkeys(wp_recent_titles(RECENT_DAYS) + [r["title"] for r in recent]))
    print(f"[INFO] {len(recent_titles)} titulares recientes para evitar repetidos")

    ranking_prompt = f"""Eres editor de Amalaya.com.co, sitio de cultura vallenata colombiana.
Tienes {len(candidates)} noticias candidatas. Tu tarea es:
1. Descartar las candidatas que cuenten el MISMO hecho que alguna noticia ya publicada (lista de abajo), aunque tengan otro titular o vengan de otro sitio.
2. Identificar candidatas que cubran el MISMO tema o hecho entre sí y quedarte solo con la mejor de cada grupo.
3. Ordenar las noticias únicas de mayor a menor relevancia periodística para la portada.

Ya publicadas en los últimos {RECENT_DAYS} días:
{json.dumps(recent_titles, ensure_ascii=False)}

Noticias candidatas:
{json.dumps([{"index": i, "titulo": c["title"], "texto": c["text"][:400]} for i, c in enumerate(candidates)], ensure_ascii=False)}

Devuelve SOLO un JSON con:
- "ranking": lista de índices únicos ordenados de mayor a menor relevancia. Omite los índices repetidos o ya publicados."""

    ranking_data = call_openai(ranking_prompt)
    if ranking_data and isinstance(ranking_data.get("ranking"), list):
        ordered_indices = ranking_data["ranking"]
        # Las descartadas como repetidas no vuelven a evaluarse
        for i, c in enumerate(candidates):
            if i not in ordered_indices:
                print(f"[SKIP repetida] {c['title'] or c['url']}")
                mark_seen(c["url"])
    else:
        print("[AVISO] El ranking falló; se usa el orden por fecha.")
        ordered_indices = list(range(len(candidates)))

    ordered_indices = [i for i in ordered_indices if isinstance(i, int) and 0 <= i < len(candidates)]

    # ── FASE 3: redactar y publicar ───────────────────────────────────────────
    count = 0
    failures = 0
    portada_rank = 0

    for idx in ordered_indices:
        if count >= POSTS_PER_RUN:
            break

        c = candidates[idx]

        if portada_rank == 0:
            portada_tag = "principal"
        elif portada_rank in [1, 2]:
            portada_tag = "secundarios"
        else:
            portada_tag = None

        article_prompt = f"""Eres redactor de Amalaya.com.co, sitio de cultura vallenata colombiana.
Escribe una noticia original basada en este texto fuente:

{c['text']}

Devuelve SOLO un JSON con estos campos exactos (sin campos extra):
- "title": titular periodístico atractivo en español
- "seo": frase resumen SEO de 120-160 caracteres, sin emojis, con nombre del artista o tema
- "p1": primer párrafo — lead informativo (qué pasó, quién, cuándo, dónde)
- "p2": segundo párrafo — contexto, antecedentes, cifras o fechas relevantes
- "p3": tercer párrafo — reacciones, citas o detalles del anuncio
- "p4": cuarto párrafo — qué sigue: fechas, ticketing, lanzamiento, próximos shows
- "img_alt": texto alternativo corto y descriptivo para la imagen destacada
- "category": UNA de estas opciones exactas: {ALLOWED_CATS_STR}
- "tags": lista de 5 a 8 etiquetas en español, minúsculas"""

        data = call_openai(article_prompt)
        if not data:
            print(f"[SKIP redacción falló] {c['url']}")
            failures += 1
            continue

        try:
            media = upload_media(c["img_url"], data.get("title", ""))
            if not media or not media.get("id") or not media.get("source_url"):
                print(f"[SKIP imagen no subió] {c['url']}")
                mark_seen(c["url"])
                continue

            content = build_content(data, media, portada_tag)

            post_payload = {
                "title": data.get("title", "Sin título"),
                "content": content,
                "status": "draft",
                "featured_media": media["id"],
            }

            res_wp = requests.post(
                f"{WP_URL}/wp-json/wp/v2/posts",
                headers=wp_headers(),
                json=post_payload,
                timeout=30
            )

            if res_wp.status_code in [200, 201]:
                portada_rank += 1
                label = f"[{portada_tag.upper()}]" if portada_tag else "[noticia]"
                print(f"{label} {data.get('title')} → {data.get('category')} | tags: {data.get('tags')}")
                mark_seen(c["url"])
                recent.append({"title": data.get("title", ""), "ts": time.time()})
                count += 1
            else:
                print(f"[ERROR WP] {res_wp.status_code} - {res_wp.text[:200]}")
                failures += 1

        except Exception as e:
            print(f"[ERROR] {e}")
            failures += 1
            continue

    # ── Guardar estado ─────────────────────────────────────────────────────────
    state["recent_posts"] = recent
    save_state(state, seen_list)

    print(f"[FIN] {count} posts publicados en este run ({failures} fallos).")

    # Si había material y no salió nada, marcar la ejecución como fallida
    # para que GitHub envíe el aviso por correo.
    if count == 0 and failures > 0:
        print("[FATAL] Había candidatos pero no se publicó ninguno. Revisa los errores de arriba.")
        sys.exit(1)

if __name__ == "__main__":
    main()
