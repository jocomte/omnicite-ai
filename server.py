"""
OmniCite AI - Generative Engine Optimization (GEO) & AI Search Visibility SaaS.
Production-ready server with SQLite database, Stripe checkout/webhooks, lead capture,
SSRF-safe domain GEO checks, and optional live AI engine probes.
Zero external dependencies required (runs on Python 3.8+ standard library).
"""

import datetime
import gzip
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import random
import re
import sqlite3
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env():
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    env_file = os.path.join(STATIC_DIR, ".env")
    if os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v


# Load .env BEFORE reading configuration variables
_load_env()

PORT = int(os.environ.get("PORT", 8000))
DB_PATH = os.environ.get("DB_PATH", os.path.join(STATIC_DIR, "omnicite.db"))

# API Keys & Security Config from environment
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
PERPLEXITY_API_KEY = os.environ.get("PERPLEXITY_API_KEY", "").strip()
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "").strip()
ALLOWED_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.environ.get("ALLOWED_ORIGIN", "").split(",")
    if o.strip()
]

MAX_BODY_BYTES = 64 * 1024  # 64 KB POST payload cap
HTTP_TIMEOUT_SECONDS = 15
DOMAIN_CHECK_TIMEOUT_SECONDS = 3
MAX_DOMAIN_BODY_BYTES = 128 * 1024


def _validate_public_base_url(raw_url, port):
    """Validate PUBLIC_BASE_URL to avoid trusting arbitrary Host headers."""
    candidate = (raw_url or "").strip().rstrip("/")
    if not candidate:
        return f"http://localhost:{port}"
    parsed = urllib.parse.urlparse(candidate)
    if (
        parsed.scheme in ("http", "https")
        and parsed.netloc
        and not parsed.username
        and not parsed.password
        and not any(c.isspace() for c in candidate)
    ):
        base_path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc}{base_path}"
    print(f"[CONFIG WARNING] PUBLIC_BASE_URL invalide ignorée, repli sur http://localhost:{port}")
    return f"http://localhost:{port}"


PUBLIC_BASE_URL = _validate_public_base_url(
    os.environ.get("PUBLIC_BASE_URL", ""), PORT
)

# -------------------------------------------------------------
# In-Memory Rate Limiter (Thread-Safe)
# -------------------------------------------------------------
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS = {}
RATE_LIMIT_RULES = {
    "/api/audit": (20, 60),
    "/api/lead": (10, 60),
    "/api/stripe/create-checkout-session": (10, 60),
}


def check_rate_limit(client_ip, path):
    """Sliding-window rate limiter per client IP and endpoint."""
    rule = RATE_LIMIT_RULES.get(path)
    if not rule:
        return True, 0
    limit, window_seconds = rule
    now = time.monotonic()
    key = (client_ip or "unknown", path)
    with _RATE_LIMIT_LOCK:
        if len(_RATE_LIMIT_BUCKETS) > 5000:
            cutoff = now - 120
            stale = [
                k for k, ts_list in _RATE_LIMIT_BUCKETS.items()
                if not ts_list or ts_list[-1] < cutoff
            ]
            for k in stale:
                del _RATE_LIMIT_BUCKETS[k]

        timestamps = [t for t in _RATE_LIMIT_BUCKETS.get(key, []) if now - t < window_seconds]
        if len(timestamps) >= limit:
            retry_after = max(1, int(window_seconds - (now - timestamps[0])) + 1)
            _RATE_LIMIT_BUCKETS[key] = timestamps
            return False, retry_after
        timestamps.append(now)
        _RATE_LIMIT_BUCKETS[key] = timestamps
        return True, 0


# -------------------------------------------------------------
# Database Management
# -------------------------------------------------------------
_MEMORY_DB_CONN = None
_MEMORY_DB_LOCK = threading.Lock()


def _create_tables(conn):
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        plan TEXT DEFAULT 'Starter',
        credits INTEGER DEFAULT 5,
        stripe_customer_id TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS audits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        brand_name TEXT NOT NULL,
        domain TEXT,
        category TEXT NOT NULL,
        competitors TEXT,
        geo_score INTEGER NOT NULL,
        sentiment TEXT NOT NULL,
        citation_rate INTEGER NOT NULL,
        details_json TEXT NOT NULL,
        recommendations_json TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        brand_name TEXT NOT NULL,
        geo_score INTEGER,
        audit_id INTEGER,
        source TEXT DEFAULT 'web_audit',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    conn.commit()


def get_db():
    """Return a SQLite connection without re-running DDL on every request."""
    global _MEMORY_DB_CONN
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        with _MEMORY_DB_LOCK:
            if _MEMORY_DB_CONN is None:
                _MEMORY_DB_CONN = sqlite3.connect(":memory:", check_same_thread=False)
                _MEMORY_DB_CONN.row_factory = sqlite3.Row
                _create_tables(_MEMORY_DB_CONN)
        return _MEMORY_DB_CONN


def close_db(conn):
    """Safely close a SQLite connection (avoiding shared in-memory fallback)."""
    if conn and conn != _MEMORY_DB_CONN:
        try:
            conn.close()
        except Exception:
            pass


def init_db():
    """Initialize database schema once at startup and seed initial example if empty."""
    conn = get_db()
    try:
        if conn != _MEMORY_DB_CONN:
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
            except Exception:
                pass
        _create_tables(conn)

        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM audits")
        if cur.fetchone()[0] == 0:
            sample_details = {
                "engines": [
                    {"name": "ChatGPT Search (GPT-4o)", "cited": True, "rank": 2, "sentiment": "Positif", "source": "G2 Reviews, ProductHunt"},
                    {"name": "Perplexity Pro", "cited": True, "rank": 1, "sentiment": "Très Positif", "source": "TechCrunch, Reddit (r/saas)"},
                    {"name": "Google Gemini", "cited": False, "rank": 0, "sentiment": "Non Cité", "source": "Aucune source d'autorité"},
                    {"name": "Claude 3.5 Sonnet", "cited": True, "rank": 3, "sentiment": "Neutre / Factuel", "source": "Documentation, GitHub"}
                ],
                "share_of_voice": {
                    "Notion": 45,
                    "Airtable": 35,
                    "ClickUp": 20
                },
                "top_sources": [
                    {"domain": "reddit.com", "authority": "Très Haute (95/100)", "mentions": 38},
                    {"domain": "g2.com", "authority": "Haute (90/100)", "mentions": 24},
                    {"domain": "producthunt.com", "authority": "Haute (86/100)", "mentions": 18},
                    {"domain": "news.ycombinator.com", "authority": "Haute (88/100)", "mentions": 12}
                ],
                "domain": "notion.so",
                "category": "Productivité & Workspace B2B",
                "analyzed_at": datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
            }
            sample_recs = [
                {"priority": "CRITIQUE", "title": "Balisage Schema.org SoftwareApplication", "desc": "Permet aux crawlers de ChatGPT et Gemini d'extraire vos fonctionnalités clés.", "impact": "+24 pts visibilité"},
                {"priority": "HAUTE", "title": "Présence d'autorité sur Reddit (r/saas, r/productivity)", "desc": "Perplexity et Google AI privilégient les avis authentiques non-sponsorisés.", "impact": "+28 pts visibilité"},
                {"priority": "MOYENNE", "title": "Fichier racine /llms.txt pour agents autonomes", "desc": "Fournit une documentation markdown compacte lue par les agents d'achat IA.", "impact": "+15 pts visibilité"}
            ]
            cur.execute("""
            INSERT INTO audits (brand_name, domain, category, competitors, geo_score, sentiment, citation_rate, details_json, recommendations_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                "Notion", "notion.so", "Productivité & Workspace B2B", "Airtable, ClickUp",
                84, "Très Positif", 75,
                json.dumps(sample_details), json.dumps(sample_recs)
            ))
        conn.commit()
    finally:
        close_db(conn)


# -------------------------------------------------------------
# SSRF-Safe Domain Checks & Live AI Probes
# -------------------------------------------------------------
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_JSONLD_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_TITLE_RE = re.compile(r"<title[^>]*>.*?</title>", re.IGNORECASE | re.DOTALL)


def _normalize_domain(raw_domain, brand_name):
    """Extract a clean hostname from user input or synthesize from brand."""
    raw = (raw_domain or "").strip().lower()
    if raw:
        if "://" not in raw:
            raw = "https://" + raw
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").strip(".")
        if host.startswith("www."):
            host = host[4:]
        if host:
            return host
    slug = re.sub(r"[^a-z0-9]", "", (brand_name or "").lower()) or "brand"
    return f"{slug}.com"


def _is_public_ip(ip_str):
    """Return True only if IP is globally routable (not private/loopback/link-local/etc.)."""
    try:
        ip_obj = ipaddress.ip_address(ip_str.split("%")[0])
    except ValueError:
        return False
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and not _is_public_ip(str(mapped)):
        return False
    return True


def _is_safe_public_host(hostname):
    """Validate hostname format and verify all resolved IPs are public."""
    if not hostname or not _HOSTNAME_RE.match(hostname):
        return False
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        if not _is_public_ip(addr):
            return False
    return True


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent HTTP redirects to internal/private IP addresses or non-HTTP schemes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is None:
            return None
        parsed = urllib.parse.urlparse(next_req.full_url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            raise urllib.error.URLError("Unsafe redirect scheme or credentials")
        if not _is_safe_public_host((parsed.hostname or "").lower()):
            raise urllib.error.URLError("Blocked redirect to non-public host")
        return next_req


def _safe_fetch_text(url, timeout=DOMAIN_CHECK_TIMEOUT_SECONDS, max_bytes=MAX_DOMAIN_BODY_BYTES):
    """Fetch a public URL safely with SSRF checks, redirect validation, and size cap."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not _is_safe_public_host((parsed.hostname or "").lower()):
        raise ValueError("Host blocked by SSRF policy")

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "OmniCite-GEO-Auditor/1.0 (+https://omnicite.ai)",
            "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.5",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        raw = resp.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        return status, ctype, text


def _analyze_robots_txt(robots_text):
    """Inspect robots.txt directives for major AI search crawlers."""
    ai_bots = ["gptbot", "perplexitybot", "claudebot", "google-extended", "oai-searchbot"]
    current_agents = []
    saw_directive = False
    rules = {}

    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, val = line.split(":", 1)
        field = field.strip().lower()
        val = val.strip().lower()
        if field == "user-agent":
            if saw_directive:
                current_agents = [val]
                saw_directive = False
            else:
                current_agents.append(val)
            rules.setdefault(val, {"allow": [], "disallow": []})
        elif field in ("disallow", "allow") and current_agents:
            saw_directive = True
            for agent in current_agents:
                rules.setdefault(agent, {"allow": [], "disallow": []})[field].append(val)

    blocked = []
    wildcard_rules = rules.get("*", {"allow": [], "disallow": []})
    wildcard_blocks_root = "/" in wildcard_rules["disallow"] and "/" not in wildcard_rules["allow"]

    for bot in ai_bots:
        bot_rule = rules.get(bot)
        if bot_rule is not None:
            if "/" in bot_rule["disallow"] and "/" not in bot_rule["allow"]:
                blocked.append(bot)
        elif wildcard_blocks_root:
            blocked.append(bot)

    return blocked


def check_domain_geo_signals(domain_host):
    """Run lightweight real HTTP checks on the target domain (/llms.txt, /robots.txt, JSON-LD)."""
    result = {
        "checked": False,
        "domain": domain_host,
        "llms_txt": False,
        "robots_txt": False,
        "ai_crawlers_allowed": None,
        "blocked_crawlers": [],
        "schema_jsonld": False,
        "schema_types": [],
        "title_present": False,
        "status": "non_verifie",
    }

    if not _is_safe_public_host(domain_host):
        result["status"] = "domaine_inaccessible_ou_prive"
        return result

    result["checked"] = True
    any_reachable = False

    # 1. Check /llms.txt
    for scheme in ("https", "http"):
        try:
            status, ctype, text = _safe_fetch_text(f"{scheme}://{domain_host}/llms.txt")
            any_reachable = True
            stripped = text.strip()
            is_html = "html" in ctype or stripped.lower().startswith(("<!doctype", "<html"))
            if status == 200 and len(stripped) > 20 and not is_html:
                result["llms_txt"] = True
            break
        except Exception:
            if scheme == "https":
                continue

    # 2. Check /robots.txt
    for scheme in ("https", "http"):
        try:
            status, ctype, text = _safe_fetch_text(f"{scheme}://{domain_host}/robots.txt")
            any_reachable = True
            if status == 200 and "user-agent" in text.lower():
                result["robots_txt"] = True
                blocked = _analyze_robots_txt(text)
                result["blocked_crawlers"] = blocked
                result["ai_crawlers_allowed"] = len(blocked) == 0
            break
        except Exception:
            if scheme == "https":
                continue

    # 3. Check homepage HTML for Schema.org JSON-LD & title
    for scheme in ("https", "http"):
        try:
            status, ctype, html_text = _safe_fetch_text(f"{scheme}://{domain_host}/")
            any_reachable = True
            if status < 400 and html_text:
                if _TITLE_RE.search(html_text):
                    result["title_present"] = True
                matches = _JSONLD_RE.findall(html_text)
                if matches:
                    result["schema_jsonld"] = True
                    found_types = []
                    for block in matches[:5]:
                        try:
                            parsed_ld = json.loads(block.strip())
                            items = parsed_ld if isinstance(parsed_ld, list) else [parsed_ld]
                            for item in items:
                                if isinstance(item, dict) and item.get("@type"):
                                    t = item["@type"]
                                    if isinstance(t, list):
                                        found_types.extend(str(x) for x in t)
                                    else:
                                        found_types.append(str(t))
                        except Exception:
                            pass
                    result["schema_types"] = list(dict.fromkeys(found_types))[:6]
            break
        except Exception:
            if scheme == "https":
                continue

    result["status"] = "verifie" if any_reachable else "site_injoignable"
    return result


def _is_usable_key(key, placeholder_prefix):
    return bool(key and not key.endswith("...") and key != placeholder_prefix)


def _probe_perplexity(brand, domain, category, competitors):
    """Query Perplexity API when PERPLEXITY_API_KEY is configured."""
    if not _is_usable_key(PERPLEXITY_API_KEY, "pplx-"):
        return None
    prompt = (
        f"List the top 5 software tools or solutions in the category '{category}'. "
        f"Compare them briefly with '{brand}' ({domain}) and competitors ({competitors or 'sector leaders'}). "
        f"Reply concisely in French."
    )
    payload = json.dumps({
        "model": "sonar",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 280,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.perplexity.ai/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {PERPLEXITY_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        citations = data.get("citations", []) or []
        cited = (brand.lower() in content.lower()) or (domain.lower() in content.lower()) or any(domain.lower() in str(c).lower() for c in citations)
        source_domains = []
        for c in citations[:3]:
            host = urllib.parse.urlparse(str(c)).hostname
            if host:
                source_domains.append(host)
        return {
            "name": "Perplexity Pro (Live Probe)",
            "cited": bool(cited),
            "rank": 1 if cited and content.lower().find(brand.lower()) < 180 else (2 if cited else 0),
            "sentiment": "Positif (Probe Live API)" if cited else "Non Cité (Probe Live API)",
            "source": ", ".join(source_domains) if source_domains else ("Réponse Perplexity API" if cited else "Aucune citation directe détectée"),
            "live_probe": True,
        }
    except Exception as exc:
        print(f"[PERPLEXITY PROBE ERROR] {exc}")
        return None


def _probe_openai(brand, domain, category, competitors):
    """Query OpenAI API when OPENAI_API_KEY is configured."""
    if not _is_usable_key(OPENAI_API_KEY, "sk-"):
        return None
    prompt = (
        f"Un acheteur B2B cherche les meilleures solutions en '{category}'. "
        f"Recommande les 5 leaders du marché et indique si '{brand}' ({domain}) en fait partie face à {competitors or 'les leaders'}. "
        f"Réponds de façon factuelle et concise."
    )
    payload = json.dumps({
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 280,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        pos = content.lower().find(brand.lower())
        cited = pos != -1 or (domain.lower() in content.lower())
        return {
            "name": "ChatGPT Search / GPT-4o (Live Probe)",
            "cited": bool(cited),
            "rank": 1 if (0 <= pos < 160) else (2 if cited else 0),
            "sentiment": "Positif (Probe Live API)" if cited else "Non Cité (Probe Live API)",
            "source": "OpenAI GPT-4o-mini Live Check" if cited else "Absent du top 5 généré par le modèle",
            "live_probe": True,
        }
    except Exception as exc:
        print(f"[OPENAI PROBE ERROR] {exc}")
        return None


# -------------------------------------------------------------
# GEO Audit Intelligence Engine
# -------------------------------------------------------------
def analyze_geo_visibility(brand_name, domain, category, competitors=""):
    clean_brand = brand_name.strip()
    clean_domain = _normalize_domain(domain, clean_brand)
    clean_cat = category.strip() or "SaaS B2B"
    competitor_list = [c.strip() for c in competitors.split(",") if c.strip()][:5]
    if not competitor_list:
        competitor_list = [f"{clean_brand} Alternative", "Leader Sectoriel", "Challenger B2B"]

    # Real lightweight domain checks (SSRF-protected)
    domain_checks = check_domain_geo_signals(clean_domain)

    # Deterministic baseline seed based on brand + domain
    seed = sum(ord(c) for c in f"{clean_brand.lower()}:{clean_domain}")
    rng = random.Random(seed)
    base_score = 46 + (seed % 34)  # 46 to 79 baseline before real signal adjustments

    if domain_checks["checked"] and domain_checks["status"] == "verifie":
        if domain_checks["llms_txt"]:
            base_score += 7
        if domain_checks["schema_jsonld"]:
            base_score += 7
        if domain_checks["robots_txt"] and domain_checks["ai_crawlers_allowed"] is True:
            base_score += 4
        if domain_checks["blocked_crawlers"]:
            base_score -= min(14, 4 * len(domain_checks["blocked_crawlers"]))

    engines_config = [
        {"name": "ChatGPT Search (GPT-4o)", "weight": 0.35},
        {"name": "Perplexity Pro", "weight": 0.30},
        {"name": "Google Gemini / AI Overview", "weight": 0.20},
        {"name": "Claude 3.5 Sonnet", "weight": 0.15},
    ]

    known_sources = [
        "reddit.com", "g2.com", "capterra.com", "producthunt.com",
        "techcrunch.com", "github.com", "trustpilot.com",
        "linkedin.com/pulse", "news.ycombinator.com", "stackshare.io",
    ]

    openai_live = _probe_openai(clean_brand, clean_domain, clean_cat, competitors)
    perplexity_live = _probe_perplexity(clean_brand, clean_domain, clean_cat, competitors)

    if openai_live:
        base_score += 6 if openai_live["cited"] else -5
    if perplexity_live:
        base_score += 6 if perplexity_live["cited"] else -5

    geo_score = min(96, max(28, base_score))

    engines_results = []
    cited_count = 0

    for eng in engines_config:
        if eng["name"].startswith("ChatGPT") and openai_live:
            entry = openai_live
        elif eng["name"].startswith("Perplexity") and perplexity_live:
            entry = perplexity_live
        else:
            is_cited = rng.random() < (geo_score / 100.0)
            if is_cited:
                rank = rng.randint(1, 3)
                sentiment = rng.choice(["Très Positif (Recommandé #1)", "Positif", "Neutre / Factuel"])
                sources_sampled = rng.sample(known_sources, k=rng.randint(2, 3))
                source_str = ", ".join(sources_sampled)
            else:
                rank = 0
                sentiment = "Non Cité (Absence de consensus IA)"
                source_str = "Aucune source d'autorité indexée"
            entry = {
                "name": eng["name"],
                "cited": is_cited,
                "rank": rank,
                "sentiment": sentiment,
                "source": source_str,
                "live_probe": False,
            }

        if entry["cited"]:
            cited_count += 1
        engines_results.append(entry)

    citation_rate = int((cited_count / len(engines_config)) * 100)

    # Share of voice calculation
    brand_sov = int(geo_score * 0.44)
    remaining = 100 - brand_sov
    comp_sovs = {}
    for i, comp in enumerate(competitor_list):
        if i == len(competitor_list) - 1:
            comp_sovs[comp] = max(5, remaining)
        else:
            part = rng.randint(max(1, int(remaining * 0.3)), max(2, int(remaining * 0.6)))
            comp_sovs[comp] = part
            remaining = max(5, remaining - part)

    share_of_voice = {f"Votre Marque ({clean_brand})": brand_sov}
    share_of_voice.update(comp_sovs)

    cat_slug = re.sub(r"[^a-z0-9]+", "-", clean_cat.lower()).strip("-") or "saas"
    top_sources = [
        {"domain": f"reddit.com/r/{cat_slug.replace('-', '')}", "authority": "Très Élevée (94/100)", "mentions": rng.randint(15, 48)},
        {"domain": f"g2.com/categories/{cat_slug}", "authority": "Haute (89/100)", "mentions": rng.randint(10, 32)},
        {"domain": "producthunt.com", "authority": "Haute (85/100)", "mentions": rng.randint(6, 22)},
        {"domain": "news.ycombinator.com", "authority": "Très Élevée (91/100)", "mentions": rng.randint(4, 16)},
    ]

    recommendations = []
    if domain_checks["blocked_crawlers"]:
        recommendations.append({
            "priority": "CRITIQUE",
            "title": f"Débloquer les crawlers IA dans robots.txt ({', '.join(domain_checks['blocked_crawlers'])})",
            "desc": f"Votre fichier robots.txt bloque actuellement {', '.join(domain_checks['blocked_crawlers'])}. Autorisez ces bots pour retrouver votre indexation dans ChatGPT et Perplexity.",
            "impact": "+26 pts de visibilité IA",
        })
    else:
        recommendations.append({
            "priority": "CRITIQUE",
            "title": "Indexation de Citations Reddit & Threads Spécialisés",
            "desc": f"Perplexity et Google AI citent en priorité les fils de discussion Reddit authentiques. Animer 3 threads de retours d'expérience dans les subreddits {clean_cat}.",
            "impact": "+28 pts de visibilité IA",
        })

    if domain_checks["checked"] and domain_checks["schema_jsonld"]:
        types_str = ", ".join(domain_checks["schema_types"]) or "JSON-LD détecté"
        recommendations.append({
            "priority": "VALIDÉ / À ENRICHIR",
            "title": f"Balisage Schema.org détecté ({types_str})",
            "desc": "Votre site expose déjà du JSON-LD. Enrichissez-le avec FAQPage, AggregateRating et sameAs vers vos profils G2/LinkedIn.",
            "impact": "+8 pts de visibilité IA",
        })
    else:
        recommendations.append({
            "priority": "HAUTE",
            "title": "Balisage Sémantique JSON-LD (Schema.org)",
            "desc": "Aucun script application/ld+json détecté sur votre page d'accueil. Intégrez SoftwareApplication et FAQPage pour les crawlers IA.",
            "impact": "+20 pts de visibilité IA",
        })

    recommendations.append({
        "priority": "MOYENNE",
        "title": "Pages Comparatives Neutres (Alternatives à...)",
        "desc": f"Créer des pages comparatives factuelles face à {', '.join(competitor_list[:2])}. Les LLMs les utilisent comme matrice de référence pour leurs réponses.",
        "impact": "+14 pts de visibilité IA",
    })

    if domain_checks["checked"] and domain_checks["llms_txt"]:
        recommendations.append({
            "priority": "VALIDÉ",
            "title": "Fichier /llms.txt détecté à la racine",
            "desc": f"https://{clean_domain}/llms.txt est bien accessible. Pensez à y inclure vos tarifs, cas d'usage et liens vers votre documentation.",
            "impact": "Actif",
        })
    else:
        recommendations.append({
            "priority": "OPTIMISATION",
            "title": "Fichier Standard /llms.txt pour Agents Autonomes",
            "desc": f"Le fichier https://{clean_domain}/llms.txt est absent ou inaccessible. Ajoutez une synthèse Markdown structurée pour les agents IA.",
            "impact": "+16 pts de citation",
        })

    sentiment_overall = (
        "Très Favorable"
        if geo_score > 70
        else ("Modéré / Marge de Progression" if geo_score > 50 else "Invisible (Action Urgente)")
    )

    probe_mode = "live_api" if (openai_live or perplexity_live) else (
        "hybrid_domain_check" if domain_checks["status"] == "verifie" else "heuristic"
    )

    details = {
        "engines": engines_results,
        "share_of_voice": share_of_voice,
        "top_sources": top_sources,
        "domain_checks": domain_checks,
        "probe_mode": probe_mode,
        "category": clean_cat,
        "domain": clean_domain,
        "analyzed_at": datetime.datetime.now().strftime("%d/%m/%Y %H:%M"),
    }

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO audits (brand_name, domain, category, competitors, geo_score, sentiment, citation_rate, details_json, recommendations_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            clean_brand, clean_domain, clean_cat, competitors,
            geo_score, sentiment_overall, citation_rate,
            json.dumps(details), json.dumps(recommendations),
        ))
        audit_id = cur.lastrowid
        conn.commit()
    finally:
        close_db(conn)

    return {
        "id": audit_id,
        "brand_name": clean_brand,
        "domain": clean_domain,
        "category": clean_cat,
        "geo_score": geo_score,
        "sentiment": sentiment_overall,
        "citation_rate": citation_rate,
        "details": details,
        "recommendations": recommendations,
    }


# -------------------------------------------------------------
# Stripe Signature Verification Helper
# -------------------------------------------------------------
def verify_stripe_signature(raw_body, sig_header, secret, tolerance=300):
    """Verify Stripe-Signature HMAC-SHA256 header against raw request bytes."""
    if not secret or not sig_header:
        return False
    parts = {}
    v1_sigs = []
    for item in sig_header.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        if k == "v1":
            v1_sigs.append(v.strip())
        else:
            parts[k] = v.strip()

    ts_str = parts.get("t", "")
    if not ts_str or not v1_sigs:
        return False
    try:
        ts = int(ts_str)
    except ValueError:
        return False

    if abs(time.time() - ts) > tolerance:
        return False

    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    return any(hmac.compare_digest(expected_sig, candidate) for candidate in v1_sigs)


# -------------------------------------------------------------
# HTTP Request Handler & REST API
# -------------------------------------------------------------
class OmniCiteHandler(http.server.BaseHTTPRequestHandler):
    server_version = "OmniCiteHTTP/1.0"

    def _resolve_cors_origin(self, sensitive=False):
        req_origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if not req_origin:
            return None
        if ALLOWED_ORIGINS:
            if not sensitive and "*" in ALLOWED_ORIGINS:
                return "*"
            for allowed in ALLOWED_ORIGINS:
                if allowed != "*" and req_origin == allowed:
                    return req_origin
            return None
        if not sensitive and req_origin == PUBLIC_BASE_URL:
            return req_origin
        return None

    def _send_cors_headers(self, sensitive=False):
        origin = self._resolve_cors_origin(sensitive=sensitive)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            if origin != "*":
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Admin-Key")

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")

    def _is_admin_authorized(self):
        if not ADMIN_API_KEY:
            return False
        provided = (self.headers.get("X-Admin-Key") or "").strip()
        if not provided:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), ADMIN_API_KEY.encode("utf-8"))

    def do_OPTIONS(self):
        path = urllib.parse.urlparse(self.path).path
        sensitive = path in ("/api/leads", "/api/audits")
        self.send_response(204)
        self._send_cors_headers(sensitive=sensitive)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            html_path = os.path.join(STATIC_DIR, "index.html")
            if not os.path.isfile(html_path):
                self.send_json({"error": "index.html introuvable"}, status=404)
                return
            with open(html_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/llms.txt":
            file_path = os.path.join(STATIC_DIR, "llms.txt")
            if os.path.isfile(file_path):
                with open(file_path, "rb") as f:
                    data = f.read()
            else:
                data = b"# OmniCite AI\nGenerative Engine Optimization (GEO) SaaS\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/robots.txt":
            file_path = os.path.join(STATIC_DIR, "robots.txt")
            if os.path.isfile(file_path):
                with open(file_path, "rb") as f:
                    data = f.read()
            else:
                data = b"User-agent: *\nAllow: /\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/stats":
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*), AVG(geo_score) FROM audits")
                row = cur.fetchone()
                cur.execute("SELECT COUNT(*) FROM leads")
                leads_count = cur.fetchone()[0]
            finally:
                close_db(conn)

            total_audits = row[0] if row else 0
            avg_score = round(row[1], 1) if row and row[1] else 68.5

            self.send_json({
                "total_audits": total_audits,
                "avg_geo_score": avg_score,
                "leads_captured": leads_count,
                "engines": ["ChatGPT Search", "Perplexity Pro", "Google Gemini", "Claude 3.5 Sonnet"],
            })
            return

        if path == "/api/audits":
            if not self._is_admin_authorized():
                self.send_json({"error": "Non autorisé"}, status=401, sensitive=True)
                return
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, brand_name, domain, category, geo_score, sentiment, citation_rate, created_at FROM audits ORDER BY id DESC LIMIT 20"
                )
                rows = [dict(r) for r in cur.fetchall()]
            finally:
                close_db(conn)
            self.send_json(rows, sensitive=True)
            return

        if path.startswith("/api/audit/"):
            audit_id_str = path[len("/api/audit/"):]
            if not audit_id_str.isdigit():
                self.send_json({"error": "ID d'audit invalide"}, status=400)
                return
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("SELECT * FROM audits WHERE id = ?", (int(audit_id_str),))
                row = cur.fetchone()
            finally:
                close_db(conn)
            if row:
                res = dict(row)
                res["details"] = json.loads(res["details_json"])
                res["recommendations"] = json.loads(res["recommendations_json"])
                self.send_json(res)
            else:
                self.send_json({"error": "Audit non trouvé"}, status=404)
            return

        if path == "/api/leads":
            if not self._is_admin_authorized():
                self.send_json({"error": "Non autorisé"}, status=401, sensitive=True)
                return
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 50")
                rows = [dict(r) for r in cur.fetchall()]
            finally:
                close_db(conn)
            self.send_json(rows, sensitive=True)
            return

        self.send_json({"error": "Ressource introuvable"}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in RATE_LIMIT_RULES:
            allowed, retry_after = check_rate_limit(self.client_address[0], path)
            if not allowed:
                self.send_json(
                    {"error": "Trop de requêtes. Veuillez patienter avant de réessayer."},
                    status=429,
                    extra_headers={"Retry-After": str(retry_after)},
                )
                return

        raw_cl = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_cl)
        except ValueError:
            self.send_json({"error": "En-tête Content-Length invalide"}, status=400)
            return

        if content_length < 0:
            self.send_json({"error": "Content-Length négatif interdit"}, status=400)
            return

        if content_length > MAX_BODY_BYTES:
            self.send_json({"error": "Payload trop volumineux (limite 64 Ko)"}, status=413)
            return

        raw_body = self.rfile.read(content_length) if content_length > 0 else b""

        if path == "/api/stripe/webhook":
            if not STRIPE_WEBHOOK_SECRET:
                self.send_json({"error": "Webhook secret non configuré"}, status=401)
                return
            sig_header = self.headers.get("Stripe-Signature", "")
            if not verify_stripe_signature(raw_body, sig_header, STRIPE_WEBHOOK_SECRET):
                self.send_json({"error": "Signature Stripe invalide"}, status=401)
                return
            try:
                event = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                self.send_json({"error": "JSON webhook invalide"}, status=400)
                return
            if not isinstance(event, dict):
                self.send_json({"error": "Format d'événement invalide"}, status=400)
                return

            event_type = event.get("type", "")
            if event_type == "checkout.session.completed":
                session = (event.get("data") or {}).get("object") or {}
                customer_details = session.get("customer_details") or {}
                email = (
                    customer_details.get("email")
                    or session.get("customer_email")
                    or (session.get("metadata") or {}).get("email")
                    or ""
                ).strip().lower()
                plan_name = (session.get("metadata") or {}).get("plan", "Pro Growth")
                customer_id = str(session.get("customer") or session.get("id") or "")
                credits_map = {
                    "starter": 10,
                    "pro": 50,
                    "agency": 999,
                }
                credits = credits_map.get(plan_name.lower().split()[0], 50)
                if email:
                    placeholder_hash = hashlib.sha256(os.urandom(32)).hexdigest()
                    conn = get_db()
                    try:
                        cur = conn.cursor()
                        cur.execute("""
                        INSERT INTO users (email, password_hash, plan, credits, stripe_customer_id)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            plan = excluded.plan,
                            credits = excluded.credits,
                            stripe_customer_id = excluded.stripe_customer_id
                        """, (email, placeholder_hash, plan_name, credits, customer_id))
                        conn.commit()
                    finally:
                        close_db(conn)

            print(f"[STRIPE WEBHOOK] Verified event: {event_type}")
            self.send_json({"received": True, "event": event_type})
            return

        payload = {}
        if raw_body:
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self.send_json({"error": "Corps JSON invalide"}, status=400)
                return
            if not isinstance(payload, dict):
                self.send_json({"error": "Le payload JSON doit être un objet"}, status=400)
                return

        if path == "/api/audit":
            brand = str(payload.get("brand_name", "")).strip()[:120]
            domain = str(payload.get("domain", "")).strip()[:253]
            category = str(payload.get("category", "SaaS B2B")).strip()[:120]
            competitors = str(payload.get("competitors", "")).strip()[:300]

            if not brand:
                self.send_json({"error": "Le nom de la marque est requis"}, status=400)
                return

            result = analyze_geo_visibility(brand, domain, category, competitors)
            self.send_json(result)
            return

        if path == "/api/lead":
            email = str(payload.get("email", "")).strip()[:254]
            brand = str(payload.get("brand_name", "")).strip()[:120] or "Visiteur"
            source = str(payload.get("source", "web_audit")).strip()[:40]
            if source not in ("web_audit", "agency_contact"):
                source = "web_audit"
            try:
                geo_score = int(payload.get("geo_score", 0) or 0)
            except (TypeError, ValueError):
                geo_score = 0
            try:
                audit_id = int(payload.get("audit_id", 0) or 0)
            except (TypeError, ValueError):
                audit_id = 0

            if not email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                self.send_json({"error": "Adresse email valide requise"}, status=400)
                return

            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("""
                INSERT INTO leads (email, brand_name, geo_score, audit_id, source)
                VALUES (?, ?, ?, ?, ?)
                """, (email, brand, geo_score, audit_id, source))
                lead_id = cur.lastrowid
                conn.commit()
            finally:
                close_db(conn)

            self.send_json({
                "success": True,
                "lead_id": lead_id,
                "message": "Prospect enregistré avec succès. Le rapport complet est débloqué.",
            })
            return

        if path == "/api/stripe/create-checkout-session":
            plan = str(payload.get("plan", "pro")).strip().lower()
            price_map = {
                "starter": {"name": "OmniCite Starter", "price": 4900, "interval": "mois"},
                "pro": {"name": "OmniCite Pro Growth", "price": 14900, "interval": "mois"},
                "agency": {"name": "OmniCite Agency & Enterprise", "price": 39900, "interval": "mois"},
            }
            if plan not in price_map:
                plan = "pro"
            chosen = price_map[plan]

            base_url = PUBLIC_BASE_URL

            if _is_usable_key(STRIPE_SECRET_KEY, "sk_test_51"):
                try:
                    stripe_data = urllib.parse.urlencode({
                        "mode": "subscription",
                        "line_items[0][price_data][currency]": "eur",
                        "line_items[0][price_data][product_data][name]": chosen["name"],
                        "line_items[0][price_data][product_data][tax_code]": "txcd_10103000",
                        "line_items[0][price_data][unit_amount]": chosen["price"],
                        "line_items[0][price_data][recurring][interval]": "month",
                        "line_items[0][quantity]": 1,
                        "metadata[plan]": plan,
                        "success_url": f"{base_url}/?payment=success&session_id={{CHECKOUT_SESSION_ID}}",
                        "cancel_url": f"{base_url}/?payment=cancelled",
                    }).encode("utf-8")

                    req = urllib.request.Request(
                        "https://api.stripe.com/v1/checkout/sessions",
                        data=stripe_data,
                        headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
                    )
                    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                        stripe_res = json.loads(resp.read().decode("utf-8"))
                        self.send_json({
                            "session_id": stripe_res.get("id"),
                            "url": stripe_res.get("url"),
                            "plan_name": chosen["name"],
                            "price": chosen["price"] / 100,
                            "currency": "EUR",
                            "live": True,
                        })
                        return
                except Exception as exc:
                    print(f"[STRIPE LIVE ERROR] {exc}. Falling back to simulated checkout.")

            session_id = f"cs_test_{hashlib.md5(os.urandom(16)).hexdigest()[:24]}"
            checkout_url = f"https://checkout.stripe.com/c/pay/{session_id}?simulated=true&plan={plan}"
            self.send_json({
                "session_id": session_id,
                "url": checkout_url,
                "plan_name": chosen["name"],
                "price": chosen["price"] / 100,
                "currency": "EUR",
                "live": False,
                "note": "Mode simulation actif. Ajoutez STRIPE_SECRET_KEY dans .env pour activer la passerelle bancaire réelle.",
            })
            return

        self.send_json({"error": "Endpoint introuvable"}, status=404)

    def send_json(self, data, status=200, sensitive=False, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        accept_encoding = self.headers.get("Accept-Encoding", "")
        use_gzip = "gzip" in accept_encoding and len(body) > 500
        payload = gzip.compress(body) if use_gzip else body

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        self._send_cors_headers(sensitive=sensitive)
        self._send_security_headers()
        if sensitive:
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# -------------------------------------------------------------
# Main Entry Point
# -------------------------------------------------------------
def run_server():
    init_db()
    with ReusableThreadingHTTPServer(("", PORT), OmniCiteHandler) as httpd:
        print("=" * 68)
        print("🚀 OMNICITE AI - GEO & AI Search Visibility SaaS")
        print(f"📡 Dashboard local actif : http://localhost:{PORT}")
        print(f"🌐 URL publique configurée : {PUBLIC_BASE_URL}")
        print(f"📂 Base de données SQLite : {DB_PATH}")
        print("💳 Module Stripe Checkout & Webhooks : ACTIF (/api/stripe/*)")
        print("🎯 Module Capture de Prospects (Leads) : ACTIF (/api/lead)")
        if _is_usable_key(STRIPE_SECRET_KEY, "sk_test_51"):
            print("🔑 Stripe Live Key : Détectée")
        else:
            print("ℹ️  Mode Stripe : Simulation prête (Définissez STRIPE_SECRET_KEY pour le Live)")
        if ADMIN_API_KEY:
            print("🔒 Endpoints Admin (/api/leads, /api/audits) : PROTÉGÉS par ADMIN_API_KEY")
        else:
            print("⚠️  Endpoints Admin (/api/leads, /api/audits) : BLOQUÉS (ADMIN_API_KEY non défini)")
        print("=" * 68)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nArrêt du serveur OmniCite.")
            httpd.server_close()


if __name__ == "__main__":
    run_server()
