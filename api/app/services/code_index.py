"""
Code index — turns a codebase into a structured, citable map of a service.

No AI here. Deterministic parsing pulls out what a service blueprint needs,
each item with file + line so every card on the board can link to real code:

  screens    — pages / routes / views the user sees        (frontstage)
  endpoints  — HTTP routes the backend exposes              (backstage)
  api_calls  — calls from frontend code to backend paths    (frontstage → backstage)
  models     — data entities / tables                       (data layer)
  externals  — third-party services and SDKs                (partners / infra)

Links:
  api_call  → endpoint   by normalised path match
  file      → file       by resolved relative imports (one hop is enough to
                         attribute a route's services, models and externals)

The extractors are regex-based and framework-aware rather than full parsers:
fast, dependency-free, safe on any language, and good enough to anchor the
AI's draft in evidence. Anything they miss, the AI must flag as an assumption.
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

# ── File selection ─────────────────────────────────────────────────────────────

CODE_EXTS = {
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".py", ".java", ".kt", ".kts", ".cs", ".go", ".rb", ".php", ".swift",
    ".prisma", ".sql", ".graphql", ".gql", ".html",
}
SKIP_DIRS = {
    "node_modules", "vendor", "dist", "build", "out", ".next", ".nuxt", ".git",
    "coverage", "__pycache__", ".venv", "venv", "env", "target", "bin", "obj",
    "Pods", "DerivedData", ".gradle", "storybook-static", "public/static",
    "__tests__", "__mocks__", "fixtures", "e2e", "cypress", "playwright",
    "migrations_data", "third_party", "external", "generated",
}
SKIP_FILE = re.compile(
    r"(\.min\.|\.bundle\.|\.d\.ts$|\.test\.|\.spec\.|_test\.|test_|\.stories\.|"
    r"package-lock|yarn\.lock|pnpm-lock|\.map$|\.snap$)",
    re.I,
)
MAX_FILE_BYTES = 1_200_000   # single-file apps (one big index.html / app.js) are common

# Higher = fetched first (large repos are capped, so order matters).
_PRIORITY = [
    (re.compile(r"(^|/)(routes?|router|routing|urls|controllers?|handlers?|endpoints?|api)(/|\.|$)", re.I), 10),
    (re.compile(r"(^|/)(app|pages|screens|views|features|modules)(/|$)", re.I), 8),
    (re.compile(r"(^|/)(models?|entities|schema|schemas|prisma|db|database|migrations)(/|\.|$)", re.I), 7),
    (re.compile(r"(^|/)(services?|clients?|integrations?|adapters?|gateways?|lib|core)(/|$)", re.I), 6),
    (re.compile(r"(main|app|server|index|program|startup)\.\w+$", re.I), 6),
]


def is_candidate(path: str, size: int | None = None) -> bool:
    parts = path.split("/")
    if any(p in SKIP_DIRS or p.startswith(".") and p not in (".",) for p in parts[:-1]):
        return False
    ext = posixpath.splitext(path)[1].lower()
    if ext not in CODE_EXTS or SKIP_FILE.search(parts[-1]):
        return False
    if size is not None and size > MAX_FILE_BYTES:
        return False
    if ext == ".html" and not re.search(r"(^|/)(index|app|templates?)", path, re.I):
        return False
    return True


def priority(path: str) -> int:
    return max([w for rx, w in _PRIORITY if rx.search(path)] or [1])


# ── Data ───────────────────────────────────────────────────────────────────────

@dataclass
class Index:
    files: dict = field(default_factory=dict)       # path -> {"lang", "imports": [...]}
    screens: list = field(default_factory=list)
    endpoints: list = field(default_factory=list)
    api_calls: list = field(default_factory=list)
    models: list = field(default_factory=list)
    externals: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "files": self.files, "screens": self.screens, "endpoints": self.endpoints,
            "api_calls": self.api_calls, "models": self.models, "externals": self.externals,
        }

    @classmethod
    def from_dict(cls, d: dict | None) -> "Index":
        d = d or {}
        return cls(**{k: d.get(k) or ({} if k == "files" else []) for k in
                      ("files", "screens", "endpoints", "api_calls", "models", "externals")})


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _lang(path: str) -> str:
    ext = posixpath.splitext(path)[1].lower()
    return {
        ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "ts", ".tsx": "ts",
        ".vue": "vue", ".svelte": "svelte", ".py": "py", ".java": "java", ".kt": "kotlin",
        ".kts": "kotlin", ".cs": "cs", ".go": "go", ".rb": "rb", ".php": "php",
        ".swift": "swift", ".prisma": "prisma", ".sql": "sql", ".graphql": "graphql",
        ".gql": "graphql", ".html": "html",
    }.get(ext, "other")


# ── Path normalisation (for linking calls ↔ endpoints) ─────────────────────────

_PARAM = re.compile(r"(:\w+|\{[^}/]+\}|\[[^\]/]+\]|<[^>/]+>|\$\{[^}]+\}|\*+)")


def norm_path(p: str) -> str:
    p = p.split("?")[0].split("#")[0].strip()
    p = re.sub(r"^https?://[^/]+", "", p)
    p = _PARAM.sub("*", p)
    p = re.sub(r"/+", "/", "/" + p.strip("/"))
    return p.lower()


def match_score(call: str, endpoint: str) -> int:
    """0 = no match. Higher = better. Literal segments must agree; a variable
    (`{id}`, `${x}`, `:id`) may stand in for a literal only in an exact-length
    match. Suffix matches (endpoint mounted under an unseen prefix such as
    app.use('/api', router)) score lower than exact ones."""
    a = [x for x in norm_path(call).split("/") if x]
    b = [x for x in norm_path(endpoint).split("/") if x]
    if not b:
        return 0
    def agree(xs: list[str], ys: list[str]) -> int:
        lit = 0
        for x, y in zip(xs, ys):
            if x == y:
                lit += x != "*"
            elif x != "*" and y != "*":
                return -1
        return lit
    if len(a) == len(b):
        lit = agree(a, b)
        if lit >= 0 and (lit > 0 or len(b) == 1):
            return 100 + 10 * lit
    if len(a) > len(b):
        tail = a[-len(b):]
        lit = agree(tail, b)
        # every literal in the endpoint must be matched by the same literal
        if lit > 0 and lit == sum(1 for y in b if y != "*") and all(
                x != "*" or y == "*" for x, y in zip(tail, b)):
            return 10 * lit
    return 0


def paths_match(call: str, endpoint: str) -> bool:
    return match_score(call, endpoint) > 0


# ── Route-from-file conventions (Next.js, SvelteKit, Nuxt, Remix) ──────────────

def _fs_route(path: str) -> tuple[str, str] | None:
    """Return (kind, route) for file-system-routed frameworks, else None."""
    m = re.search(r"(?:^|/)app/(.*?)/?(page|route)\.(tsx?|jsx?|mdx)$", path)
    if m:
        segs = [s for s in m.group(1).split("/") if s and not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
        return ("endpoint" if m.group(2) == "route" else "screen"), "/" + "/".join(segs)
    m = re.search(r"(?:^|/)pages/(api/)?(.+)\.(tsx?|jsx?|vue)$", path)
    if m and not re.search(r"(^|/)_(app|document|error)\.", path):
        route = "/" + re.sub(r"(^|/)index$", "", m.group(2))
        return ("endpoint" if m.group(1) else "screen"), ("/api" + route if m.group(1) else route)
    m = re.search(r"(?:^|/)src/routes/(.*?)/?\+(page|server)\.(svelte|ts|js)$", path)
    if m:
        return ("endpoint" if m.group(2) == "server" else "screen"), "/" + m.group(1)
    m = re.search(r"(?:^|/)app/routes/(.+)\.(tsx|jsx)$", path)  # Remix flat routes
    if m:
        return "screen", "/" + m.group(1).replace(".", "/").replace("_index", "").strip("/")
    return None


# ── Extractors ─────────────────────────────────────────────────────────────────

_HTTP = r"(get|post|put|patch|delete|options|head|all)"

RX_EXPRESS = re.compile(rf"\b(?:app|router|server|api|routes|r|fastify|hono)\.{_HTTP}\(\s*[`'\"]([^`'\"]+)[`'\"]", re.I)
RX_PY_DECOR = re.compile(rf"@\w+(?:\.\w+)*\.(?:{_HTTP[1:-1]}|route|api_route)\(\s*[rf]?['\"]([^'\"]*)['\"](?:[^)]*methods\s*=\s*\[([^\]]+)\])?", re.I)
RX_PY_PREFIX = re.compile(r"(?:APIRouter|Blueprint)\([^)]*?(?:prefix|url_prefix)\s*=\s*['\"]([^'\"]+)['\"]")
RX_DJANGO = re.compile(r"\b(?:re_)?path\(\s*r?['\"]([^'\"]*)['\"]\s*,\s*([\w.]+)")
RX_SPRING = re.compile(r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*|path\s*=\s*)?\{?\s*\"([^\"]*)\"")
RX_SPRING_CLS = re.compile(r"@RequestMapping\(\s*(?:value\s*=\s*|path\s*=\s*)?\{?\s*\"([^\"]*)\"[^)]*\)\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:public\s+)?(?:abstract\s+)?class")
RX_ASPNET = re.compile(r"\[Http(Get|Post|Put|Patch|Delete)(?:\(\s*\"([^\"]*)\"\s*\))?\]")
RX_ASPNET_ROUTE = re.compile(r"\[Route\(\s*\"([^\"]*)\"\s*\)\]\s*(?:\[[^\]]+\]\s*)*(?:public\s+)?(?:sealed\s+)?(?:partial\s+)?class\s+(\w+)")
RX_ASPNET_MIN = re.compile(r"\.Map(Get|Post|Put|Patch|Delete)\(\s*\"([^\"]+)\"")
RX_GO = re.compile(r"\.(GET|POST|PUT|PATCH|DELETE|HandleFunc|Handle|Get|Post|Put|Patch|Delete)\(\s*\"(/[^\"]*)\"")
RX_RAILS = re.compile(r"^\s*(get|post|put|patch|delete|resources?)\s+['\":]([\w/:\-]+)", re.M)
RX_LARAVEL = re.compile(r"Route::(get|post|put|patch|delete|any|resource)\(\s*['\"]([^'\"]+)['\"]", re.I)

RX_ROUTE_TAG = re.compile(r"<Route\b((?:[^>{]|\{(?:[^{}]|\{[^{}]*\})*\})*)/?>", re.S)
RX_ATTR_PATH = re.compile(r"\bpath=\{?\s*['\"`]([^'\"`]+)['\"`]")
RX_ATTR_COMP = re.compile(r"\b(?:element=\{\s*<\s*(\w+)|component=\{\s*(\w+)|Component=\{\s*(\w+))")
RX_ROUTE_OBJ = re.compile(r"\bpath\s*:\s*['\"`]([^'\"`]*)['\"`][^{}]{0,240}?\b(?:component|element|loadComponent|Component)\s*:\s*(?:<\s*)?(?:\(\)\s*=>\s*import\([^)]*?([\w-]+)(?:\.\w+)?['\"]\)|(\w+))", re.S)
RX_ANDROID_SCREEN = re.compile(r"\bclass\s+(\w+(?:Activity|Fragment|Screen))\b")
RX_SWIFT_VIEW = re.compile(r"\bstruct\s+(\w+)\s*:\s*View\b")
RX_COMPOSE_SCREEN = re.compile(r"@Composable\s+fun\s+(\w+Screen)\s*\(")
RX_HTML_VIEW = re.compile(r"\bid=[\"'](?:view|screen)-([\w-]+)[\"']")
RX_FILE_ROUTE = re.compile(r"\bcreateFileRoute\(\s*['\"`]([^'\"`]+)['\"`]")
# Server-rendered pages: the template a handler renders IS the screen.
RX_RENDER = re.compile(
    r"(?:render_template|render_to_response|\brender\(\s*request\s*,|TemplateResponse\(\s*(?:request\s*,\s*)?|"
    r"\b(?:res|response|reply|ctx)\.render)\(?\s*(?:name\s*=\s*)?['\"]([a-zA-Z][\w./-]*?)(?:\.html|\.jinja2?|\.ejs|\.hbs|\.pug|\.njk)?['\"]")
RX_SPRING_VIEW = re.compile(r"\breturn\s+(?:\"((?!redirect:)[\w/-]+)\"|([A-Z][A-Z0-9_]*VIEW[A-Z0-9_]*|VIEWS?_[A-Z0-9_]+))\s*;")
RX_JAVA_CONST = re.compile(r"\b(?:static\s+final|final\s+static)\s+String\s+([A-Z][A-Z0-9_]*)\s*=\s*\"([\w/-]+)\"")
RX_PY_CLIENT = re.compile(rf"\b(?:self|client|api_client|session|requests|httpx|self\.client)\.{_HTTP}\(\s*(?:url\s*=\s*)?f?['\"]((?:https?://[^/'\"]+)?/[^'\"]*)['\"]", re.I)
RX_DART_SCREEN = re.compile(r"\bclass\s+(\w+(?:Page|Screen))\s+extends\s+\w*Widget")

# fetch()/$fetch/useFetch/ky and any project helper named like *fetch / *request / *api / *call,
# when the first argument looks like a URL path ("/…", "http…", "${base}/…").
RX_FETCH = re.compile(r"(?<![\w.])(?:\$?fetch|useFetch|ky|\w*(?:[Ff]etch|[Rr]equest|[Aa]pi|[Cc]all))\s*\(\s*[`'\"]((?:https?://|/|\$\{[^}]+\}/)[^`'\"]*)[`'\"](?:\s*,\s*\{[^}]{0,300}?method\s*:\s*['\"](\w+)['\"])?", re.S)
RX_AXIOS = re.compile(rf"\b(?:axios|api|client|http|\$http|this\.http|httpClient|instance)\.{_HTTP}\s*(?:<[^>]*>)?\(\s*[`'\"]([^`'\"]+)[`'\"]", re.I)
RX_API_LITERAL = re.compile(r"[`'\"]((?:https?://[^/`'\"]+)?/(?:api|v\d+)/[^`'\"\s]*)[`'\"]")

RX_SQLA = re.compile(r"\bclass\s+(\w+)\s*\(\s*(?:[\w.]*\bBase|db\.Model)\s*(?:,[^)]*)?\)\s*:")
RX_SQLMODEL = re.compile(r"\bclass\s+(\w+)\s*\([^)]*\btable\s*=\s*True[^)]*\)\s*:")
RX_DJANGO_MODEL = re.compile(r"\bclass\s+(\w+)\s*\(\s*models\.Model\s*\)\s*:")
RX_PRISMA = re.compile(r"^model\s+(\w+)\s*\{", re.M)
RX_ENTITY = re.compile(r"@(?:Entity|Table|Document)\b[^\n]*\n(?:\s*@[^\n]*\n)*\s*(?:export\s+)?(?:public\s+)?(?:data\s+)?class\s+(\w+)")
RX_MONGOOSE = re.compile(r"\bmodel\s*(?:<[^>]*>)?\(\s*['\"](\w+)['\"]")
RX_SQL_TABLE = re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(?:\w+\.)?(\w+)", re.I)
RX_TABLENAME = re.compile(r"__tablename__\s*=\s*['\"](\w+)['\"]")
RX_RAILS_TABLE = re.compile(r"create_table\s+[:'\"](\w+)")
RX_EF_DBSET = re.compile(r"DbSet<(\w+)>")

RX_URL_HOST = re.compile(r"https?://([a-z0-9][a-z0-9.-]+\.[a-z]{2,})(?::\d+)?", re.I)
RX_IMPORT_JS = re.compile(r"(?:import\s[^'\"]*?from\s*|import\s*\(\s*|require\(\s*|^\s*import\s+)['\"]([^'\"]+)['\"]", re.M)
RX_IMPORT_PY = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import\s+([\w, ()*]+)|import\s+([\w.]+))", re.M)

# Known third-party packages / hosts → readable integration name.
KNOWN_EXTERNALS = {
    "stripe": "Stripe (payments)", "paypal": "PayPal (payments)", "braintree": "Braintree (payments)",
    "adyen": "Adyen (payments)", "gocardless": "GoCardless (payments)",
    "twilio": "Twilio (SMS/voice)", "@sendgrid": "SendGrid (email)", "sendgrid": "SendGrid (email)",
    "resend": "Resend (email)", "mailgun": "Mailgun (email)", "nodemailer": "Email (SMTP)",
    "postmark": "Postmark (email)", "notifications-python-client": "GOV.UK Notify",
    "notifications-node-client": "GOV.UK Notify", "notify": "GOV.UK Notify",
    "@aws-sdk": "AWS", "aws-sdk": "AWS", "boto3": "AWS", "@azure": "Azure", "azure": "Azure",
    "@google-cloud": "Google Cloud", "google.cloud": "Google Cloud", "firebase": "Firebase",
    "firebase-admin": "Firebase", "@supabase": "Supabase", "supabase": "Supabase",
    "auth0": "Auth0 (identity)", "@auth0": "Auth0 (identity)", "okta": "Okta (identity)",
    "@okta": "Okta (identity)", "keycloak": "Keycloak (identity)", "next-auth": "NextAuth (identity)",
    "passport": "Passport (identity)", "@clerk": "Clerk (identity)", "msal": "Microsoft identity",
    "@azure/msal-browser": "Microsoft identity", "openai": "OpenAI", "@anthropic-ai": "Anthropic",
    "anthropic": "Anthropic", "google.genai": "Google Gemini", "@google/genai": "Google Gemini",
    "google-genai": "Google Gemini", "groq": "Groq", "redis": "Redis", "ioredis": "Redis",
    "kafkajs": "Kafka", "kafka": "Kafka", "amqplib": "RabbitMQ", "pika": "RabbitMQ",
    "celery": "Celery (jobs)", "bullmq": "BullMQ (jobs)", "elasticsearch": "Elasticsearch",
    "@elastic": "Elasticsearch", "algoliasearch": "Algolia (search)", "sentry": "Sentry (monitoring)",
    "@sentry": "Sentry (monitoring)", "datadog": "Datadog (monitoring)", "segment": "Segment (analytics)",
    "mixpanel": "Mixpanel (analytics)", "amplitude": "Amplitude (analytics)", "posthog": "PostHog (analytics)",
    "@vercel/analytics": "Vercel Analytics", "salesforce": "Salesforce (CRM)", "jsforce": "Salesforce (CRM)",
    "hubspot": "HubSpot (CRM)", "@hubspot": "HubSpot (CRM)", "zendesk": "Zendesk (support)",
    "intercom": "Intercom (support)", "slack": "Slack", "@slack": "Slack", "docusign": "DocuSign",
    "mapbox": "Mapbox (maps)", "@googlemaps": "Google Maps", "googlemaps": "Google Maps",
    "plaid": "Plaid (banking)", "shopify": "Shopify", "@shopify": "Shopify",
}
_HOST_IGNORE = re.compile(
    r"(localhost|127\.0\.0\.1|example\.(com|org)|w3\.org|schema\.org|github\.com|githubusercontent|"
    r"googleapis\.com/css|fonts\.(googleapis|gstatic)|cdn\.|cdnjs|jsdelivr|unpkg|npmjs|readthedocs|"
    r"stackoverflow|mozilla\.org|reactjs\.org|wikipedia|creativecommons|apache\.org|opensource\.org|"
    r"shields\.io|twitter\.com|x\.com|youtube|vimeo|gravatar|placeholder|picsum|svgrepo)",
    re.I,
)


_COMMENT_LINE = re.compile(r"^\s*(//|#|\*|/\*|<!--|\"\"\"|\'\'\'|--)")
_URL_USE = re.compile(r"(fetch|axios|request|https?\.|client|_url|url\s*[:=(]|endpoint|base|api|host|webhook|"
                      r"redirect|oauth|token|connect|sdk|post|get\()", re.I)


def _external_for_module(mod: str) -> str | None:
    m = mod.lower().replace("_", "-")
    for key in sorted(KNOWN_EXTERNALS, key=len, reverse=True):
        k = key.replace("_", "-")
        if m == k or m.startswith(k + "/") or m.startswith(k + ".") or m.startswith(k + "-"):
            return KNOWN_EXTERNALS[key]
    return None


def _resolve_js_import(src: str, spec: str, known: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(src), spec))
    for cand in (base, *(base + e for e in (".ts", ".tsx", ".js", ".jsx", ".vue", ".mjs")),
                 *(base + "/index" + e for e in (".ts", ".tsx", ".js", ".jsx"))):
        if cand in known:
            return cand
    return None


def _resolve_py_import(src: str, mod: str, known: set[str]) -> str | None:
    if mod.startswith("."):
        dots = len(mod) - len(mod.lstrip("."))
        base = posixpath.dirname(src)
        for _ in range(dots - 1):
            base = posixpath.dirname(base)
        rel = mod.lstrip(".").replace(".", "/")
        cands = [posixpath.join(base, rel)] if rel else [base]
    else:
        rel = mod.replace(".", "/")
        cands = [rel] + [p[: -len(rel) - 3] + rel for p in known if p.endswith("/" + rel + ".py")]
    for c in cands:
        for f in (c + ".py", c + "/__init__.py"):
            if f in known:
                return f
        # tolerate source roots (e.g. "api/app/x.py" imported as "app.x")
        for k in known:
            if k.endswith("/" + c + ".py"):
                return k
    return None


def index_file(idx: Index, path: str, text: str, known_paths: set[str] | None = None) -> None:
    """Extract everything from one file into the index (idempotent per path)."""
    known = known_paths or set()
    lang = _lang(path)
    imports: list[str] = []

    def add(bucket: list, item: dict) -> None:
        item.setdefault("file", path)
        item["id"] = f'{bucket_name[id(bucket)]}{len(bucket) + 1}'
        bucket.append(item)

    bucket_name = {id(idx.screens): "S", id(idx.endpoints): "E", id(idx.api_calls): "C",
                   id(idx.models): "M", id(idx.externals): "X"}

    fs = _fs_route(path)
    if fs:
        kind, route = fs
        if kind == "screen":
            add(idx.screens, {"route": route or "/", "name": _screen_name(path, route), "line": 1})
        else:
            for m in re.finditer(r"export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|PATCH|DELETE)\b", text):
                add(idx.endpoints, {"method": m.group(1), "path": route, "line": _line(text, m.start())})
            if not re.search(r"export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|PATCH|DELETE)\b", text):
                add(idx.endpoints, {"method": "ANY", "path": route, "line": 1})

    # ── backend routes
    if lang in ("js", "ts"):
        for m in RX_EXPRESS.finditer(text):
            add(idx.endpoints, {"method": m.group(1).upper(), "path": m.group(2), "line": _line(text, m.start())})
    if lang == "py":
        pm = RX_PY_PREFIX.search(text)
        prefix = pm.group(1) if pm else ""
        for m in RX_PY_DECOR.finditer(text):
            verb = m.group(0).split(".")[-1].split("(")[0].upper()
            if verb in ("ROUTE", "API_ROUTE"):
                verb = ",".join(re.findall(r"\w+", m.group(2) or "GET")).upper()
            handler = re.search(r"def\s+(\w+)", text[m.end(): m.end() + 400])
            add(idx.endpoints, {"method": verb, "path": (prefix + m.group(1)) or "/",
                                "handler": handler.group(1) if handler else None,
                                "line": _line(text, m.start())})
        if re.search(r"urlpatterns", text):
            for m in RX_DJANGO.finditer(text):
                add(idx.endpoints, {"method": "ANY", "path": "/" + m.group(1).lstrip("^").rstrip("$"),
                                    "handler": m.group(2), "line": _line(text, m.start())})
    if lang in ("java", "kotlin"):
        cls = RX_SPRING_CLS.search(text)
        base = cls.group(1) if cls else ""
        for m in RX_SPRING.finditer(text):
            if cls and m.start() == cls.start():
                continue
            verb = m.group(1).upper() if m.group(1) != "Request" else "ANY"
            add(idx.endpoints, {"method": verb, "path": (base.rstrip("/") + "/" + m.group(2).lstrip("/")) or "/",
                                "line": _line(text, m.start())})
    if lang == "cs":
        r = RX_ASPNET_ROUTE.search(text)
        base = ""
        if r:
            ctrl = re.sub(r"Controller$", "", r.group(2)).lower()
            base = r.group(1).replace("[controller]", ctrl)
        for m in RX_ASPNET.finditer(text):
            add(idx.endpoints, {"method": m.group(1).upper(),
                                "path": "/" + "/".join(x.strip("/") for x in (base, m.group(2) or "") if x),
                                "line": _line(text, m.start())})
        for m in RX_ASPNET_MIN.finditer(text):
            add(idx.endpoints, {"method": m.group(1).upper(), "path": m.group(2), "line": _line(text, m.start())})
        for m in RX_EF_DBSET.finditer(text):
            add(idx.models, {"name": m.group(1), "line": _line(text, m.start())})
    if lang == "go":
        for m in RX_GO.finditer(text):
            v = m.group(1).upper()
            add(idx.endpoints, {"method": "ANY" if v.startswith("HANDLE") else v, "path": m.group(2),
                                "line": _line(text, m.start())})
    if lang == "rb" and path.endswith("routes.rb"):
        for m in RX_RAILS.finditer(text):
            add(idx.endpoints, {"method": m.group(1).upper(), "path": "/" + m.group(2).lstrip("/:"),
                                "line": _line(text, m.start())})
    if lang == "php":
        for m in RX_LARAVEL.finditer(text):
            add(idx.endpoints, {"method": m.group(1).upper(), "path": "/" + m.group(2).lstrip("/"),
                                "line": _line(text, m.start())})

    # ── screens (client-side routers and native apps)
    if lang in ("js", "ts", "vue", "svelte"):
        for m in RX_ROUTE_TAG.finditer(text):
            pm = RX_ATTR_PATH.search(m.group(1))
            if not pm:
                continue
            cm = RX_ATTR_COMP.search(m.group(1))
            comp = next((g for g in (cm.groups() if cm else ()) if g), None)
            add(idx.screens, {"route": pm.group(1), "name": comp or _route_title(pm.group(1)),
                              **({"component": comp} if comp else {}), "line": _line(text, m.start())})
        if re.search(r"(createBrowserRouter|createRouter|RouterModule|Routes\s*=|routes\s*[:=]\s*\[|new\s+VueRouter)", text):
            for m in RX_ROUTE_OBJ.finditer(text):
                comp = m.group(3) or m.group(2)
                add(idx.screens, {"route": m.group(1) or "/", "name": comp or _route_title(m.group(1)),
                                  **({"component": comp} if comp else {}), "line": _line(text, m.start())})
    if lang in ("js", "ts"):
        for m in RX_FILE_ROUTE.finditer(text):  # TanStack Router file routes
            route = "/" + "/".join(x for x in m.group(1).split("/") if x and not x.startswith("_"))
            add(idx.screens, {"route": route, "name": _route_title(route), "line": _line(text, m.start())})
    if lang in ("py", "js", "ts", "java", "kotlin", "rb", "php"):
        consts = dict(RX_JAVA_CONST.findall(text)) if lang in ("java", "kotlin") else {}
        own = [e for e in idx.endpoints if e["file"] == path]
        rx_list = [RX_RENDER] + ([RX_SPRING_VIEW] if consts or re.search(r"@Controller\b", text) else [])
        for rx in rx_list:
            for m in rx.finditer(text):
                tpl = m.group(1) or consts.get(m.group(2) or "", "")
                if not tpl or "/" not in tpl and rx is RX_SPRING_VIEW and not consts:
                    continue
                ln = _line(text, m.start())
                existing = next((x for x in idx.screens if x.get("template") == tpl), None)
                if existing is None:
                    add(idx.screens, {"route": None, "name": _template_title(tpl), "template": tpl, "line": ln})
                    existing = idx.screens[-1]
                prev = [e for e in own if e["line"] <= ln]
                if prev and existing["id"] not in prev[-1].get("renders", []):  # handler renders this page
                    prev[-1].setdefault("renders", []).append(existing["id"])
    if lang == "py":
        for m in RX_PY_CLIENT.finditer(text):
            add(idx.api_calls, {"method": m.group(1).upper(), "path": m.group(2), "line": _line(text, m.start())})
    if lang == "html":  # vanilla single-page apps: <section id="view-checkout">
        for m in RX_HTML_VIEW.finditer(text):
            add(idx.screens, {"route": None, "name": _route_title("/" + m.group(1)), "line": _line(text, m.start())})
    for rx in (RX_ANDROID_SCREEN, RX_COMPOSE_SCREEN) if lang in ("java", "kotlin") else ():
        for m in rx.finditer(text):
            add(idx.screens, {"route": None, "name": m.group(1), "line": _line(text, m.start())})
    if lang == "swift":
        for m in RX_SWIFT_VIEW.finditer(text):
            if re.search(r"(Screen|View|Page)$", m.group(1)) and not m.group(1).endswith("_Previews"):
                add(idx.screens, {"route": None, "name": m.group(1), "line": _line(text, m.start())})

    # ── API calls from client code
    if lang in ("js", "ts", "vue", "svelte", "html", "swift", "kotlin", "java"):
        seen: set[tuple[int, str]] = set()
        for rx, mi, pi in ((RX_FETCH, 2, 1), (RX_AXIOS, 1, 2)):
            for m in rx.finditer(text):
                p = m.group(pi)
                if not p or p.startswith(("./", "../")) or re.search(r"\.(css|js|svg|png|jpe?g|json|html)$", p):
                    continue
                ln = _line(text, m.start())
                seen.add((ln, norm_path(p)))
                add(idx.api_calls, {"method": (m.group(mi) or "GET").upper(), "path": p, "line": ln})
        for m in RX_API_LITERAL.finditer(text):
            ln = _line(text, m.start())
            if (ln, norm_path(m.group(1))) not in seen:
                add(idx.api_calls, {"method": "?", "path": m.group(1), "line": ln})

    # ── data models
    model_rx = {
        "py": (RX_SQLA, RX_SQLMODEL, RX_DJANGO_MODEL), "prisma": (RX_PRISMA,), "sql": (RX_SQL_TABLE,),
        "java": (RX_ENTITY,), "kotlin": (RX_ENTITY,), "ts": (RX_ENTITY, RX_MONGOOSE), "js": (RX_MONGOOSE,),
        "rb": (RX_RAILS_TABLE,),
    }.get(lang, ())
    seen_models: set[str] = set()
    for rx in model_rx:
        for m in rx.finditer(text):
            name = m.group(1)
            if name in ("Base", "Model") or name.lower() in seen_models or name.startswith("alembic"):
                continue
            seen_models.add(name.lower())
            add(idx.models, {"name": name, "line": _line(text, m.start())})

    # ── imports (graph) + SDK-based externals
    if lang in ("js", "ts", "vue", "svelte"):
        for m in RX_IMPORT_JS.finditer(text):
            spec = m.group(1)
            ext = _external_for_module(spec)
            if ext:
                add(idx.externals, {"name": ext, "via": spec, "line": _line(text, m.start())})
            r = _resolve_js_import(path, spec, known)
            if r:
                imports.append(r)
    if lang == "py":
        for m in RX_IMPORT_PY.finditer(text):
            mod = m.group(1) or m.group(3)
            ext = _external_for_module(mod)
            if ext:
                add(idx.externals, {"name": ext, "via": mod, "line": _line(text, m.start())})
            r = _resolve_py_import(path, mod, known)
            if r:
                imports.append(r)
            if m.group(2) and m.group(1):  # "from pkg import mod_a, mod_b"
                for name in re.findall(r"\w+", m.group(2)):
                    r2 = _resolve_py_import(path, f"{m.group(1)}.{name}", known)
                    if r2:
                        imports.append(r2)
    if lang not in ("html", "sql", "graphql", "prisma"):
        for m in RX_URL_HOST.finditer(text):
            host = m.group(1).lower()
            if _HOST_IGNORE.search(host):
                continue
            ls = text.rfind("\n", 0, m.start()) + 1
            le = text.find("\n", m.end())
            line_txt = text[ls: le if le != -1 else len(text)]
            if _COMMENT_LINE.match(line_txt) or not _URL_USE.search(line_txt):
                continue  # a link in a comment/docstring, not an integration
            add(idx.externals, {"name": host, "via": "url", "line": _line(text, m.start())})

    idx.files[path] = {"lang": lang, "imports": sorted(set(imports) - {path})}


def _route_title(route: str | None) -> str:
    if not route or route in ("/", "*", ""):
        return "Home"
    segs = [s for s in route.split("/") if s and not s.startswith((":", "[", "{", "*"))]
    return " ".join(w.capitalize() for w in re.split(r"[-_ ]", segs[-1]) if w) if segs else "Detail"


def _template_title(tpl: str) -> str:
    base = tpl.rsplit("/", 1)[-1]
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", re.sub(r"[-_.]", " ", base)).split()
    return " ".join(w.capitalize() for w in words) or tpl


def _screen_name(path: str, route: str | None) -> str:
    return _route_title(route) if route and route != "/" else "Home"


# ── Linking ────────────────────────────────────────────────────────────────────

def _model_key(name: str) -> str:
    k = re.sub(r"[_\s]", "", name.lower())
    return k[:-3] + "y" if k.endswith("ies") else k[:-1] if k.endswith("s") and not k.endswith("ss") else k


def link(idx: Index) -> None:
    """Connect api_calls → endpoints; collapse duplicate models (SQL table +
    ORM class for the same entity) so the AI sees each entity once."""
    keep: dict[str, dict] = {}
    for m in sorted(idx.models, key=lambda m: m["file"].endswith(".sql")):  # prefer code over SQL
        k = _model_key(m["name"])
        if k in keep:
            keep[k].setdefault("also_in", []).append(f'{m["file"]}:{m["line"]}')
        else:
            keep[k] = m
    idx.models = sorted(keep.values(), key=lambda m: int(m["id"][1:]))
    # A router line names the page component; its API calls live in the
    # component's own file. Find that file by name (BookAppointment → .../BookAppointment.tsx).
    stems: dict[str, list[str]] = {}
    for f in idx.files:
        stems.setdefault(posixpath.splitext(posixpath.basename(f))[0].lower(), []).append(f)
    for sc in idx.screens:
        comp = sc.get("component")
        if comp and comp.lower() in stems:
            sc["component_file"] = sorted(stems[comp.lower()], key=len)[0]
    for c in idx.api_calls:
        c["endpoint_ids"] = best_endpoints(c, idx.endpoints)


def best_matches(call: dict, endpoints: list[dict]) -> list[dict]:
    """Endpoints with the best path score; ties broken by HTTP method."""
    scored = [(match_score(call["path"], e["path"]), e) for e in endpoints]
    scored = [(sc, e) for sc, e in scored if sc > 0]
    if not scored:
        return []
    top = max(sc for sc, _ in scored)
    best = [e for sc, e in scored if sc == top]
    m = (call.get("method") or "?").upper()
    if m not in ("?", "ANY"):
        same = [e for e in best if m in e["method"].upper().split(",") or e["method"] == "ANY"]
        best = same or best
    return best[:3]


def best_endpoints(call: dict, endpoints: list[dict]) -> list[str]:
    return [e["id"] for e in best_matches(call, endpoints)]


def file_reach(idx: Index, path: str, depth: int = 2) -> set[str]:
    """Files reachable from `path` through imports (inclusive), bounded depth."""
    out, frontier = {path}, {path}
    for _ in range(depth):
        nxt = set()
        for f in frontier:
            nxt.update(idx.files.get(f, {}).get("imports", []))
        nxt -= out
        out |= nxt
        frontier = nxt
    return out


def build_index(files: dict[str, str]) -> Index:
    """Index a whole set of files at once (tests, local folders)."""
    idx = Index()
    known = set(files)
    for p, t in files.items():
        index_file(idx, p, t, known)
    link(idx)
    return idx


def summary(idx: Index) -> dict:
    return {
        "files": len(idx.files), "screens": len(idx.screens), "endpoints": len(idx.endpoints),
        "api_calls": len(idx.api_calls), "models": len(idx.models),
        "externals": len({x["name"] for x in idx.externals}),
    }
