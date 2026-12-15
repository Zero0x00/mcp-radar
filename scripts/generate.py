#!/usr/bin/env python3
"""MCP Radar generator — discover, categorize, score and rank MCP repositories.

Queries the GitHub search API for Model Context Protocol repos, dedups them,
classifies each by role and domain, scores relevance/quality/trend, then writes
data/mcp_repos.json, a daily history snapshot, and a generated README.md.

Stdlib only. Auth via the GITHUB_TOKEN env var (optional locally, provided for
free inside GitHub Actions). Run `python scripts/generate.py --selftest` for a
network-free check of the classify/score logic.
"""
import json, os, re, sys, time, math, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "mcp_repos.json"
HIST = ROOT / "data" / "history"
README = ROOT / "README.md"
SITE_URL = os.environ.get("SITE_URL", "")  # e.g. https://user.github.io/mcp-radar/

# Broad discovery; we filter for genuine MCP relevance afterward.
QUERIES = [
    "topic:mcp", "topic:mcp-server", "topic:mcp-client",
    "topic:model-context-protocol", "topic:modelcontextprotocol",
    '"model context protocol" in:name,description',
    "mcp-server in:name", "mcp server in:name,description",
]
PAGES = int(os.environ.get("PAGES", "3"))          # pages (x100) per query
TRUSTED = {"modelcontextprotocol", "anthropics", "anthropic", "microsoft",
           "github", "google", "googleapis", "cloudflare", "openai", "aws",
           "awslabs", "stripe", "sentry", "elastic", "grafana", "docker",
           "jetbrains", "block", "pulumi", "hashicorp", "supabase", "notion"}

# role -> regex on "name desc topics". First match wins; else "Server" (the
# common case). "Awesome List" is handled separately in classify() by name/topic,
# not by a blob regex, so a *server* merely described as "awesome" isn't a list.
# Bare "client"/"host" were removed — they matched "any MCP client"/"self-hosted"
# and mislabelled servers; only genuine client/host signals remain.
ROLES = [
    ("Registry / Directory", r"\b(registry|directory|catalog|marketplace)\b"),
    ("Gateway / Proxy", r"\b(gateway|proxy|router|aggregat\w+|supergateway|middleware|bridge)\b"),
    ("Framework / SDK", r"\b(sdk|framework|boilerplate|template|starter|scaffold|toolkit|library)\b"),
    ("Client / Host", r"\bdesktop app\w*\b|\bchat ui\b|\bgui\b|\bhost application\b|\bcli host\b|\bmcp host\b|\bstandalone (client|app)\b"),
]
# domain -> keywords (checked on "name desc topics"); multiple may apply.
DOMAINS = {
    "Database / Data": r"\b(database|postgres|mysql|sqlite|mongo|redis|sql|duckdb|clickhouse|bigquery|snowflake|vector|neo4j|supabase|prisma|airtable)\b",
    "DevOps / Cloud":  r"\b(kubernetes|k8s|docker|aws|gcp|azure|cloud|terraform|pulumi|ci/cd|deploy|infra|devops|server[- ]?less|lambda)\b",
    "Dev Tools":       r"\b(git|github|gitlab|jira|linear|ide|vscode|code|lint|test|debug|compiler|npm|package)\b",
    "Web / Search":    r"\b(search|web|scrape|crawl|browser|fetch|http|rest|graphql|serp|google search|brave)\b",
    "Browser / Automation": r"\b(browser|playwright|puppeteer|selenium|automation|rpa|screenshot)\b",
    "Filesystem / Local": r"\b(filesystem|file system|local file|directory|shell|terminal|bash|command)\b",
    "Communication":   r"\b(slack|discord|telegram|email|gmail|whatsapp|teams|chat|sms|twilio)\b",
    "Productivity":    r"\b(notion|obsidian|calendar|todo|task|note|docs|confluence|sheet|excel|markdown)\b",
    "AI / LLM":        r"\b(llm|openai|anthropic|claude|gpt|rag|embedding|agent|memory|prompt|ollama|huggingface)\b",
    "Security":        r"\b(security|auth|oauth|secret|vault|scan|vulnerab|pentest|audit)\b",
    "Finance / Crypto":r"\b(finance|stock|trading|crypto|blockchain|ethereum|bitcoin|payment|stripe|bank)\b",
    "Monitoring":      r"\b(monitor|observability|log|metric|trace|sentry|grafana|prometheus|datadog)\b",
}
# Primary category = strongest domain (most keyword hits); ties broken by this
# order. SPECIFIC function domains first; the ubiquitous/generic buckets last —
# every MCP server is "AI/LLM"-adjacent, so that is the least distinguishing
# label and only wins when nothing more specific applies (a postgres server
# "for AI agents" should file under Database, not AI / LLM).
DOMAIN_PRIORITY = [
    "Database / Data", "Finance / Crypto", "Communication", "Browser / Automation",
    "Monitoring", "Security", "DevOps / Cloud", "Productivity",
    "Filesystem / Local", "Dev Tools", "Web / Search", "AI / LLM",
]
MCP_RE = re.compile(r"\bmcp\b|model[- ]context[- ]protocol", re.I)


def gh_get(url):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "mcp-radar-generator",
    })
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):  # rate limited: wait for reset
                reset = e.headers.get("X-RateLimit-Reset")
                wait = max(2, int(reset) - int(time.time()) + 1) if reset else 20
                print(f"  rate limited, sleeping {min(wait,90)}s", file=sys.stderr)
                time.sleep(min(wait, 90)); continue
            raise
    raise RuntimeError(f"gave up on {url}")


def discover():
    found, delay = {}, (1 if os.environ.get("GITHUB_TOKEN") else 7)
    for q in QUERIES:
        for page in range(1, PAGES + 1):
            url = ("https://api.github.com/search/repositories?q="
                   + urllib.parse.quote(q)
                   + f"&sort=stars&order=desc&per_page=100&page={page}")
            try:
                items = gh_get(url).get("items", [])
            except Exception as e:
                print(f"  query failed ({q} p{page}): {e}", file=sys.stderr); break
            if not items:
                break
            for it in items:
                found[it["full_name"]] = it
            print(f"  {q!r} p{page}: +{len(items)} (total {len(found)})", file=sys.stderr)
            time.sleep(delay)
            if len(items) < 100:
                break
    return list(found.values())


# MCP-specific topics — a *dedicated* MCP tag, not a bare "mcp" among many.
MCP_TOPICS = {"mcp-server", "mcp-servers", "mcp-client", "mcp-clients",
              "model-context-protocol", "modelcontextprotocol", "mcp-tools",
              "mcp-gateway", "mcp-registry"}
MCP_DESC_PHRASES = ("model context protocol", "mcp server", "mcp client",
                    "mcp tool", "mcp gateway", "mcp registry")


def is_mcp(it):
    # MCP must be the repo's SUBJECT, not a passing tag. A bare "mcp" topic (or a
    # passing "mcp" in the README) let in a book, a gym app, LocalAI, mempalace,
    # etc. — so require MCP in the name, a dedicated MCP topic, or an MCP phrase
    # in the description. The old star-cap heuristic is no longer needed.
    name = (it.get("name") or "").lower()
    desc = (it.get("description") or "").lower()
    topics = {t.lower() for t in (it.get("topics") or [])}
    if re.search(r"\bmcp\b", name) or "model-context-protocol" in name:
        return True
    if topics & MCP_TOPICS:
        return True
    return any(p in desc for p in MCP_DESC_PHRASES)


def classify(it):
    name = (it.get("name") or "").lower()
    topics = [t.lower() for t in (it.get("topics") or [])]
    blob = f"{name} {it.get('description') or ''} {' '.join(topics)}".lower()

    # Awesome lists identify by name/topic, never by a stray "awesome" in prose.
    if name.startswith("awesome") or "awesome" in topics or "awesome list" in blob:
        role = "Awesome List"
    # A repo *named* like a client/desktop app is one; "mcp client" in a server's
    # description ("exposes X to any MCP client") is not a client signal.
    elif re.search(r"\b(client|desktop)\b", name):
        role = "Client / Host"
    else:
        role = next((n for n, rx in ROLES if re.search(rx, blob)), "Server")

    # Primary = strongest SPECIFIC domain (most keyword hits, ties by
    # DOMAIN_PRIORITY). AI / LLM is ubiquitous in MCP, so it leads only when no
    # concrete domain matches; otherwise it rides along as a subcategory.
    scored = []
    for d, rx in DOMAINS.items():
        hits = len(re.findall(rx, blob))
        if hits:
            scored.append((hits, d))
    specific = [x for x in scored if x[1] != "AI / LLM"]
    pool = specific or scored
    pool.sort(key=lambda hd: (-hd[0], DOMAIN_PRIORITY.index(hd[1])))
    domains = [d for _, d in pool] or ["Other"]
    if any(d == "AI / LLM" for _, d in scored) and "AI / LLM" not in domains:
        domains.append("AI / LLM")
    return role, domains[:3]


def score(it, role, prev_stars, s7):
    stars = it.get("stargazers_count", 0) or 0
    topics = it.get("topics", []) or []
    # Quality reflects project substance, NOT popularity — stars are their own
    # signal (and the default sort). A log(stars) term just made "quality" a
    # second popularity score that buried good new servers.
    quality = 30
    if it.get("license"): quality += 25
    if it.get("description"): quality += 15
    updated = it.get("pushed_at") or it.get("updated_at") or ""
    fresh = updated >= (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    if fresh: quality += 20
    if topics: quality += 10
    quality = min(100, quality)
    relevance = 20 + 10 * sum(t in {"mcp", "mcp-server", "model-context-protocol"} for t in topics)
    relevance += 8 if re.search(r"\bmcp\b", it.get("name") or "", re.I) else 0
    s1 = max(0, stars - prev_stars) if prev_stars is not None else 0
    trend = round(s7 / math.sqrt(stars + 30), 2)
    return min(100, relevance), quality, s1, trend


def build(items, prev, hist7):
    now = datetime.now(timezone.utc)
    repos = []
    for it in items:
        if not is_mcp(it):
            continue
        role, domains = classify(it)
        owner = it["owner"]["login"].lower()
        full = it["full_name"]
        prev_stars = prev.get(full)
        s7 = max(0, it["stargazers_count"] - hist7[full]) if full in hist7 else 0
        rel, qual, s1, trend = score(it, role, prev_stars, s7)
        repos.append({
            "name": it["name"], "full_name": full, "url": it["html_url"],
            "description": it.get("description") or "",
            "stars": it["stargazers_count"], "forks": it.get("forks_count", 0),
            "language": it.get("language") or "", "topics": it.get("topics", []),
            "license": (it.get("license") or {}).get("spdx_id") if it.get("license") else "",
            "updated_at": it.get("pushed_at") or it.get("updated_at"),
            "category": domains[0], "subcategories": domains,
            "content_type": role,
            "source_trust": "Trusted Source" if owner in TRUSTED else "Community",
            "relevance_score": rel, "quality_score": qual,
            "stars_1d": s1, "stars_7d": s7, "trend_score": trend,
            "is_new": full not in prev,
        })
    repos.sort(key=lambda r: r["stars"], reverse=True)
    return {"generated_at": now.isoformat(), "repo_count": len(repos), "repos": repos}


def load_prev():
    if not DATA.exists():
        return {}
    try:
        return {r["full_name"]: r["stars"] for r in json.loads(DATA.read_text())["repos"]}
    except Exception:
        return {}


def load_hist7():
    """Star counts from the history snapshot closest to 7 days ago."""
    if not HIST.exists():
        return {}
    target = datetime.now(timezone.utc) - timedelta(days=7)
    snaps = sorted(HIST.glob("*.json"))
    if not snaps:
        return {}
    best = min(snaps, key=lambda p: abs(
        datetime.fromisoformat(p.stem + "T00:00:00+00:00") - target))
    try:
        return {r["full_name"]: r["stars"] for r in json.loads(best.read_text())["repos"]}
    except Exception:
        return {}


def write_readme(doc):
    repos = doc["repos"]
    by_cat = {}
    for r in repos:
        by_cat.setdefault(r["category"], []).append(r)
    trending = sorted([r for r in repos if r["stars_7d"] > 0],
                      key=lambda r: r["stars_7d"], reverse=True)[:10]
    L = []
    L.append("# MCP Radar\n")
    L.append("> Automatically discovered, categorized and ranked **Model Context "
             "Protocol** repositories — servers, clients, SDKs, gateways and registries.\n")
    if SITE_URL:
        L.append(f"### 🔎 [Browse the searchable site →]({SITE_URL})\n")
    total_stars = sum(r["stars"] for r in repos)
    L.append(f"**{len(repos)}** repos · **{total_stars:,}** stars tracked · "
             f"**{len(by_cat)}** categories · updated "
             f"`{doc['generated_at'][:16].replace('T',' ')} UTC`\n")
    if trending:
        L.append("## 📈 Trending this week\n")
        L.append("| Repo | Stars | +7d |")
        L.append("|---|---:|---:|")
        for r in trending:
            L.append(f"| [{r['full_name']}]({r['url']}) | {r['stars']:,} | +{r['stars_7d']} |")
        L.append("")
    for cat in sorted(by_cat, key=lambda c: -sum(x["stars"] for x in by_cat[c])):
        rows = sorted(by_cat[cat], key=lambda r: r["stars"], reverse=True)
        L.append(f"## {cat} ({len(rows)})\n")
        L.append("| Repo | Type | ★ | Lang | Description |")
        L.append("|---|---|---:|---|---|")
        for r in rows:
            d = (r["description"] or "").replace("|", "\\|")[:110]
            new = " 🆕" if r["is_new"] else ""
            L.append(f"| [{r['full_name']}]({r['url']}){new} | {r['content_type']} | "
                     f"{r['stars']:,} | {r['language']} | {d} |")
        L.append("")
    L.append("---\n*Auto-generated by [`scripts/generate.py`](scripts/generate.py). "
             "Data in [`data/mcp_repos.json`](data/mcp_repos.json).*")
    README.write_text("\n".join(L))


def main():
    print("discovering MCP repos…", file=sys.stderr)
    items = discover()
    print(f"fetched {len(items)} unique repos", file=sys.stderr)
    doc = build(items, load_prev(), load_hist7())
    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(json.dumps(doc, indent=1))
    HIST.mkdir(parents=True, exist_ok=True)
    (HIST / f"{datetime.now(timezone.utc):%Y-%m-%d}.json").write_text(json.dumps(doc))
    write_readme(doc)
    print(f"wrote {doc['repo_count']} repos → {DATA.name}, README.md", file=sys.stderr)


def selftest():
    fake = {"name": "awesome-mcp-servers", "full_name": "x/awesome-mcp-servers",
            "html_url": "u", "description": "A curated awesome list of MCP servers for postgres and slack",
            "stargazers_count": 1000, "forks_count": 10, "language": "Python",
            "topics": ["mcp", "awesome"], "license": {"spdx_id": "MIT"},
            "owner": {"login": "x"}, "pushed_at": datetime.now(timezone.utc).isoformat()}
    assert is_mcp(fake)
    role, domains = classify(fake)
    assert role == "Awesome List", role
    assert "Database / Data" in domains and "Communication" in domains, domains
    rel, qual, s1, trend = score(fake, role, prev_stars=990, s7=50)
    assert s1 == 10 and qual > 0 and rel >= 30, (s1, qual, rel)
    srv = {**fake, "name": "postgres-mcp-server", "topics": ["mcp-server"],
           "description": "MCP server for postgres"}
    assert classify(srv)[0] == "Server"
    assert not is_mcp({"name": "flask", "description": "web framework", "topics": []})
    doc = build([fake], prev={}, hist7={})
    assert doc["repo_count"] == 1 and doc["repos"][0]["is_new"] is True

    # --- regression guards for the QA fixes ---
    # 1. a bare "mcp" topic among unrelated topics must NOT qualify
    assert not is_mcp({"name": "mempalace", "description": "AI memory system",
                       "topics": ["ai", "mcp", "memory"], "stargazers_count": 60000})
    # 2. a server that merely mentions "mcp client" stays a Server
    assert classify({"name": "pg-mcp", "description": "MCP server for any MCP client",
                     "topics": ["mcp-server"]})[0] == "Server"
    # 3. "awesome" in prose (not name/topic) must not make a List
    assert classify({"name": "x-mcp", "description": "an awesome MCP server",
                     "topics": ["mcp-server"]})[0] == "Server"
    # 4. a concrete domain beats the ubiquitous AI/LLM label; a pure AI tool keeps it
    assert classify({"name": "pg-mcp", "description": "MCP server for postgres, works with AI agents",
                     "topics": ["mcp-server"]})[1][0] == "Database / Data"
    assert classify({"name": "mem-mcp", "description": "long-term memory and RAG for LLM agents",
                     "topics": ["mcp-server"]})[1][0] == "AI / LLM"
    # 5. quality must not depend on stars
    base = {"license": {"spdx_id": "MIT"}, "description": "d", "topics": ["mcp"],
            "pushed_at": datetime.now(timezone.utc).isoformat()}
    assert (score({**base, "stargazers_count": 10}, "Server", None, 0)[1]
            == score({**base, "stargazers_count": 99999}, "Server", None, 0)[1])
    # 6. robustness: a null name must not crash
    assert is_mcp({"name": None, "description": None, "topics": None}) is False
    print("selftest OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
