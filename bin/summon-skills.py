#!/usr/bin/env python3
"""summon-skills: suggest already-installed skills that fit the prompt at hand.

Local and deterministic: no model calls, no network, and skill bodies are never
read. The installed-skill index is rebuilt only when its fingerprint changes.
Python 3.9 compatible (hooks may run under macOS /usr/bin/python3).
"""
import argparse
try:
    import fcntl
except ImportError:  # Other CLI commands remain usable on hosts without flock.
    fcntl = None
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

def _manifest_version():
    """Derived, never hardcoded: the manifest next to the package root is the single source
    of truth (host: bin/../.claude-plugin/plugin.json; portable copy: scripts/../…). A
    hardcoded VERSION constant drifted on every bump (shipped 0.2.2 while --version
    printed 0.2.1 — caught by test_portable_cli_runs_from_portable_root)."""
    here = Path(__file__).resolve().parent
    return json.loads((here / ".." / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]


VERSION = _manifest_version()
SCHEMA = 1
DEFAULT_MAX = 3
REMINDER_LIMIT = 2          # user decision 2026-11-23: at most two visible reminders per
                            # suggestion batch, then the hook goes silent — NEVER a deny
SCAN_CHARS = 20000          # long pastes: only the head is scanned
STATE_TTL = 2 * 86400       # per-session dedupe files older than this are pruned
EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.cargo/bin",
              "~/.npm-global/bin", "/opt/homebrew/opt/llvm/bin"]

HELP_EPILOG = """\
environment:
  SUMMON_SKILLS_HOME        state dir (index, local routes, map); default ~/.claude/summon-skills
  SUMMON_SKILLS_CLAUDE_HOME Claude config dir to scan; default ~/.claude
  SUMMON_SKILLS_ROUTES      default routes file; default <plugin>/rules/routes.json
  SUMMON_SKILLS_MAX         max skills per prompt (default 3)
  SUMMON_SKILLS_OFF=1       silence both hooks
  SUMMON_SKILLS_DEBUG=1     log hook exceptions to $SUMMON_SKILLS_HOME/debug.log
"""


# ---------------------------------------------------------------- paths

def claude_home():
    return Path(os.environ.get("SUMMON_SKILLS_CLAUDE_HOME", "~/.claude")).expanduser()


def state_home():
    env = os.environ.get("SUMMON_SKILLS_HOME")
    return Path(env).expanduser() if env else claude_home() / "summon-skills"


def plugin_root():
    return Path(__file__).resolve().parent.parent


def default_routes_path():
    env = os.environ.get("SUMMON_SKILLS_ROUTES")
    return Path(env).expanduser() if env else plugin_root() / "rules" / "routes.json"


def session_dir():
    return Path(tempfile.gettempdir()) / "summon-skills"


# ---------------------------------------------------------------- index

def parse_frontmatter(path):
    """Return the YAML frontmatter's top-level scalar keys (name, flags) only."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            if fh.readline().strip() != "---":
                return out
            for _ in range(60):
                line = fh.readline()
                if not line or line.strip() == "---":
                    break
                m = re.match(r"^([A-Za-z][\w-]*):\s*(.*)$", line)
                if m:
                    out[m.group(1)] = m.group(2).strip().strip("'\"")
    except OSError:
        pass
    return out


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def enabled_plugins(ch):
    """[(plugin_name, install_path)] for installed plugins not disabled in settings."""
    registry = _load_json(ch / "plugins" / "installed_plugins.json", {}).get("plugins", {})
    flags = _load_json(ch / "settings.json", {}).get("enabledPlugins", {})
    out = []
    for key, entries in sorted(registry.items()):
        if flags.get(key) is False or not entries:
            continue
        paths = [e.get("installPath") for e in entries if e.get("installPath")]
        if paths:
            out.append((key.split("@", 1)[0], Path(paths[-1])))
    return out


def plugin_skill_files(root):
    """SKILL.md files from skills/ plus any manifest `skills` paths (which supplement it)."""
    found = set(root.glob("skills/*/SKILL.md"))
    extra = _load_json(root / ".claude-plugin" / "plugin.json", {}).get("skills", [])
    for rel in [extra] if isinstance(extra, str) else extra:
        path = (root / rel).resolve()
        if (path / "SKILL.md").is_file():
            found.add(path / "SKILL.md")
        else:
            found.update(path.glob("*/SKILL.md"))
    return sorted(found)


def _is_true(value):
    return str(value).lower() in ("true", "yes", "1")


def discover_skills(ch):
    """{skill_name: {"invocable": bool}} over user skills and enabled plugins."""
    skills = {}

    def add(name, fm):
        skills[name] = {"invocable": not _is_true(fm.get("disable-model-invocation", ""))}

    for md in sorted((ch / "skills").glob("*/SKILL.md")):
        fm = parse_frontmatter(md)
        add(fm.get("name") or md.parent.name, fm)
    for plugin, root in enabled_plugins(ch):
        for md in plugin_skill_files(root):
            fm = parse_frontmatter(md)
            add("%s:%s" % (plugin, fm.get("name") or md.parent.name), fm)
        for md in sorted(root.glob("commands/*.md")):
            add("%s:%s" % (plugin, md.stem), parse_frontmatter(md))
    return skills


def fingerprint(ch):
    """A stat-only digest; changes when plugins/skills are added, removed or toggled.

    settings.json enters by the CONTENT of its enabledPlugins section only — never by mtime:
    the file is rewritten by unrelated writers (env/route toggles, permission grants, other
    sessions' hooks), and each such write used to force a full rebuild (incident 2026-11-02)."""
    h = hashlib.sha1(("%s;%s;" % (VERSION, SCHEMA)).encode())
    flags = _load_json(ch / "settings.json", {}).get("enabledPlugins", {})
    h.update(("enabledPlugins:%s;" % json.dumps(flags, sort_keys=True)).encode())
    files = [ch / "plugins" / "installed_plugins.json", ch / "skills"]
    files += sorted((ch / "plugins" / "marketplaces").glob("*/.claude-plugin/marketplace.json"))
    files += sorted((ch / "skills").glob("*"))
    for path in files:
        try:
            h.update(("%s:%d;" % (path, path.stat().st_mtime_ns)).encode())
        except OSError:
            h.update(("%s:-;" % path).encode())
    return h.hexdigest()


def find_binary(name):
    extra = os.pathsep.join(str(Path(p).expanduser()) for p in EXTRA_PATH)
    return shutil.which(name, path=os.environ.get("PATH", "") + os.pathsep + extra)


INSTALL_HINTS = {
    "pyright-langserver": "pipx install pyright",
    "typescript-language-server": "npm install -g typescript-language-server typescript",
    "intelephense": "npm install -g intelephense",
    "rust-analyzer": "rustup component add rust-analyzer (or brew install rust-analyzer)",
    "gopls": "go install golang.org/x/tools/gopls@latest",
    "clangd": "brew install llvm", "sourcekit-lsp": "install Xcode or brew install swift",
    "lua-language-server": "brew install lua-language-server", "ruby-lsp": "gem install ruby-lsp",
    "csharp-ls": "dotnet tool install --global csharp-ls", "jdtls": "brew install jdtls",
    "kotlin-lsp": "brew install JetBrains/utils/kotlin-lsp",
    "bun": "brew install oven-sh/bun/bun", "npx": "brew install node", "node": "brew install node",
    "uvx": "brew install uv", "uv": "brew install uv", "docker": "install Docker Desktop",
    "deno": "brew install deno", "python3": "brew install python",
}
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}")


def _marketplace_entries(ch):
    """{plugin_name: marketplace entry} -- some plugins (the *-lsp ones) declare servers only there."""
    out = {}
    for mfile in (ch / "plugins" / "marketplaces").glob("*/.claude-plugin/marketplace.json"):
        for entry in _load_json(mfile, {}).get("plugins", []):
            if isinstance(entry, dict) and entry.get("name"):
                out.setdefault(entry["name"], entry)
    return out


def _servers(block):
    """Normalise {"mcpServers": {...}} or a bare {name: spec} to a list of spec dicts."""
    if not isinstance(block, dict):
        return []
    inner = block.get("mcpServers", block)
    return [v for v in inner.values() if isinstance(v, dict)] if isinstance(inner, dict) else []


def declared_deps(ch):
    """{plugin: {"commands": [...], "env": [...]}} from each enabled plugin's own lsp/mcp declarations.

    Only external requirements are kept: a command under ${CLAUDE_PLUGIN_ROOT} ships with the
    plugin, and ${VAR:-default} references are optional, so neither can make a plugin inert.
    """
    market = _marketplace_entries(ch)
    deps = {}
    for plugin, root in enabled_plugins(ch):
        manifest = _load_json(root / ".claude-plugin" / "plugin.json", {})
        specs = _servers(manifest.get("lspServers")) + _servers(market.get(plugin, {}).get("lspServers"))
        specs += _servers(manifest.get("mcpServers")) + _servers(_load_json(root / ".mcp.json", {}))
        commands, env = [], []
        for spec in specs:
            cmd = spec.get("command")
            if isinstance(cmd, str) and cmd and "${CLAUDE_PLUGIN_ROOT}" not in cmd \
                    and not cmd.startswith((".", "/")) and cmd not in commands:
                commands.append(cmd)
            text = json.dumps({k: spec.get(k) for k in ("url", "headers", "env", "args")})
            for name, default in _ENV_REF.findall(text):
                if not default and name != "CLAUDE_PLUGIN_ROOT" and name not in env:
                    env.append(name)
        if commands or env:
            deps[plugin] = {"commands": commands, "env": env}
    return deps


def inert_plugins(index):
    """Enabled plugins whose declared external command or required env var is missing right now.

    Checked live on every call (cheap: a few PATH lookups), so installing the missing tool
    clears the warning immediately, without waiting for an index rebuild.
    """
    out = []
    for plugin, dep in sorted(index.get("deps", {}).items()):
        missing = [c for c in dep.get("commands", []) if not find_binary(c)]
        missing += ["$" + v for v in dep.get("env", []) if not os.environ.get(v)]
        if missing:
            hints = [INSTALL_HINTS[m] for m in missing if m in INSTALL_HINTS]
            out.append({"plugin": plugin, "missing": missing, "hint": "; ".join(hints)})
    return out


# What each missing command DOES and why it matters, so the note reads as an offer,
# not a side note (user 2026-11-19: "jdtls-lsp installed but inert" read as unimportant).
TOOL_PURPOSE = {
    "jdtls": "Java language server (Eclipse JDT.LS): real diagnostics, go-to-definition and refactoring for .java files — without it, Java edits get no editor intelligence",
    "pyright-langserver": "Python language server: type-checking and navigation for .py files",
    "typescript-language-server": "TypeScript language server: type errors and navigation for .ts/.tsx/.js files",
    "intelephense": "PHP language server: diagnostics and navigation for .php files",
    "rust-analyzer": "Rust language server: type errors and navigation for .rs files",
    "gopls": "Go language server: type errors and navigation for .go files",
    "clangd": "C/C++ language server: diagnostics and navigation for C/C++/ObjC files",
    "sourcekit-lsp": "Swift language server: diagnostics and navigation for .swift files",
    "csharp-ls": "C# language server: diagnostics and navigation for .cs files",
    "kotlin-lsp": "Kotlin language server: diagnostics and navigation for .kt files",
    "lua-language-server": "Lua language server: diagnostics and navigation for .lua files",
    "ruby-lsp": "Ruby language server: diagnostics and navigation for .rb files",
}


def describe_inert(problem):
    missing = ", ".join(problem["missing"])
    text = "%s is installed but inert: %s not found on PATH" % (problem["plugin"], missing)
    for m in problem["missing"]:
        if m in TOOL_PURPOSE:
            text += ". %s does %s" % (m, TOOL_PURPOSE[m])
            break
    text += " — until installed, that plugin gives no editor feedback for its language."
    if problem["hint"]:
        text += " One-time install: %s" % problem["hint"]
    return text


def build_index(ch):
    return {"schema": SCHEMA, "fingerprint": fingerprint(ch), "built_at": int(time.time()),
            "skills": discover_skills(ch),
            "plugins": sorted(name for name, _ in enabled_plugins(ch)),
            "deps": declared_deps(ch)}


REINDEX_LOCK_TTL = 300      # a lock older than this is a crashed reindex, not a running one


def _spawn_reindex():
    """Start ONE detached `reindex` (lock-guarded), so a hook never rebuilds inline."""
    lock = state_home() / "reindex.lock"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        try:
            if time.time() - lock.stat().st_mtime < REINDEX_LOCK_TTL:
                return False                     # one is already running
            lock.unlink()                        # stale: its owner died
        except FileNotFoundError:
            pass
        os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        return False                             # lost the race, or no writable state dir
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "reindex"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def load_index(ch=None, force=False, stale_ok=False):
    """Return the cached index, rebuilding it only when the fingerprint moved.

    stale_ok (the hooks): a stale cached index is returned AT ONCE and the rebuild runs in a
    detached process. A rebuild can take longer than the hook timeout under load; inline, it
    was killed before index.json was written, so every later prompt restarted it (2026-11-02).
    With no cached index at all there is nothing to serve, so the first build stays inline."""
    ch = ch or claude_home()
    path = state_home() / "index.json"
    cached = _load_json(path, None)
    if not force and cached and cached.get("schema") == SCHEMA:
        if cached.get("fingerprint") == fingerprint(ch):
            return cached
        if stale_ok:
            _spawn_reindex()
            return cached
    index = build_index(ch)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return index


# ---------------------------------------------------------------- routes

def _phrase_re(phrase):
    return r"(?<![\w-])" + re.escape(phrase) + r"(?![\w-])"


def compile_route(route):
    """Attach compiled `_re` (match), `_re_rx` (regex/ext only, for route_strength),
    `_intent_re` (authoring gate) and `_ex` (exclude); raises re.error on bad input."""
    m = route.get("match", {})
    parts = [_phrase_re(w) for w in m.get("words", [])]
    parts += ["(?:%s)" % r for r in m.get("regex", [])]
    parts += [r"\.%s\b" % re.escape(e.lstrip(".")) for e in m.get("ext", [])]
    route["_re"] = re.compile("|".join(parts), re.I) if parts else None
    # cheap pre-check: a words-only route cannot match unless one word occurs as a substring
    route["_needles"] = None if (m.get("regex") or m.get("ext")) else \
        [w.lower() for w in m.get("words", [])]
    rx = ["(?:%s)" % r for r in m.get("regex", [])]
    rx += [r"\.%s\b" % re.escape(e.lstrip(".")) for e in m.get("ext", [])]
    route["_re_rx"] = re.compile("|".join(rx), re.I) if rx else None
    intent = route.get("intent")
    if isinstance(intent, list) and intent:
        route["_intent_re"] = re.compile("|".join("(?:%s)" % r for r in intent), re.I)
    else:
        route["_intent_re"] = None
    on_out = route.get("on_output")
    route["_on_output_re"] = re.compile("|".join("(?:%s)" % r for r in on_out), re.I) \
        if isinstance(on_out, list) and on_out else None
    on_cmd = route.get("on_command")
    route["_on_command_re"] = re.compile("|".join("(?:%s)" % r for r in on_cmd), re.I) \
        if isinstance(on_cmd, list) and on_cmd else None
    ex = [_phrase_re(w) for w in route.get("exclude", [])]
    route["_ex"] = re.compile("|".join(ex), re.I) if ex else None
    return route


def load_routes(defaults=None, local=None):
    """Return (routes, errors). Local routes replace defaults by id; disabled drops."""
    defaults = defaults or default_routes_path()
    local = local or (state_home() / "routes.local.json")
    merged, order, errors, builtins = {}, [], [], set()
    for source in (defaults, local):
        data = _load_json(source, None)
        if data is None:
            if Path(source).exists():
                errors.append("%s: not valid JSON" % source)
            continue
        builtins.update(data.get("builtin_skills", []))
        for route in data.get("routes", []):
            rid = route.get("id")
            if not rid:
                errors.append("%s: route without id" % source)
                continue
            if rid not in merged:
                order.append(rid)
            merged[rid] = route
    routes = []
    for rid in order:
        route = merged[rid]
        if route.get("disabled"):
            continue
        try:
            compiled = compile_route(dict(route))
            compiled["_builtin"] = builtins
            routes.append(compiled)
        except re.error as exc:
            errors.append("route %s: bad regex (%s)" % (rid, exc))
    return routes, errors


def matching_routes(text, routes, *, check_intent=False):
    text = text[:SCAN_CHARS]
    low = text.lower()
    hits = []
    for route in routes:
        needles = route.get("_needles")
        if needles is not None and not any(n in low for n in needles):
            continue
        if route["_re"] is None or not route["_re"].search(text):
            continue
        # intent gate only in the 0.3.0 (ctx) path: ctx=None must reproduce 0.2.7 matching
        irx = route.get("_intent_re")
        if check_intent and irx is not None and not irx.search(text):
            continue          # authoring route: a bare domain word is not an authoring intent
        if route["_ex"] is not None and route["_ex"].search(text):
            continue
        hits.append(route)
    return hits


def route_strength(route, text):
    """1.0 when a regex/ext or intent pattern matched, 0.7 for a words-only match;
    +0.1 for process routes so process-first ordering survives equal scores."""
    s = 1.0 if (route.get("_re_rx") is not None and route["_re_rx"].search(text)) else 0.7
    irx = route.get("_intent_re")
    if irx is not None and irx.search(text):
        s = 1.0
    if route.get("kind") == "process":
        s += 0.1
    return s


_DOC_HEAD_RE = re.compile(r"Read\s+\S+\s+first")


def _scan_text(text):
    """Document mode: a pasted document (starts with '#', a 'Read <path> first' line, or
    > 1500 chars) is matched on its first line + first 600 chars only."""
    if text.startswith("#") or _DOC_HEAD_RE.match(text) or len(text) > 1500:
        return text.split("\n", 1)[0] + "\n" + text[:600]
    return text


def _literal_named(skill, text):
    """The prompt naming a skill literally (its short name, its plugin name as a whole
    word, or /name) means it is already in play — that skill must not take a slot."""
    if ":" in skill:
        plugin, short = skill.split(":", 1)
    else:
        plugin, short = "", skill
    if re.search(r"(?<![\w-])" + re.escape(short) + r"(?![\w-])", text, re.I):
        return True
    if plugin and re.search(r"(?<![\w-])" + re.escape(plugin) + r"(?![\w-])", text, re.I):
        return True
    return bool(re.search(r"/" + re.escape(short) + r"(?![\w-])", text, re.I))


def suggest(text, routes, index, shown=(), cap=DEFAULT_MAX, *, ctx=None):
    """Return (skills, notes): skills=[(skill, route_id)] capped, deduped.

    ctx=None reproduces 0.2.7 exactly (pinned by test_suggest_ctx_none_is_identity).
    A dict ctx (optional keys "turns", "known", "uses") activates the 0.3.0 dampers:
    known skills drop out, literal names take no slot, document mode scans the head
    only, short replies get cap 1 with strength >= 1.0 only, and ranking scores
    strength x habit_weight(uses[skill]), stable by route file order."""
    installed = index.get("skills", {})
    plugins = set(index.get("plugins", []))
    if ctx is None:
        picked, notes, seen = [], [], set(shown)
        hits = matching_routes(text, routes)
        hits.sort(key=lambda r: 0 if r.get("kind") == "process" else 1)
        for route in hits:
            for skill in route.get("skills", []):
                info = installed.get(skill) or (
                    {"invocable": True} if skill in route.get("_builtin", ()) else None)
                if info and info.get("invocable"):
                    if skill not in seen:
                        picked.append((skill, route["id"]))
                        seen.add(skill)
                    break
            lsp = route.get("lsp")
            key = "lsp:%s" % (lsp or {}).get("plugin")
            if lsp and lsp.get("plugin") in plugins and key not in seen:
                dep = index.get("deps", {}).get(lsp["plugin"])
                if dep:
                    problems = inert_plugins({"deps": {lsp["plugin"]: dep}})
                    if problems:
                        notes.append(describe_inert(problems[0]))
                seen.add(key)
        return picked[:cap], notes
    ctxd = ctx if isinstance(ctx, dict) else {}
    known = set(ctxd.get("known") or [])
    uses = ctxd.get("uses") if isinstance(ctxd.get("uses"), dict) else {}
    turns = ctxd.get("turns") or 0
    scan = _scan_text(text)
    short_reply = bool(turns) and len(text.split()) < 15
    if short_reply:
        cap = min(cap, 1)
    hits = matching_routes(scan, routes, check_intent=True)
    seen = set(shown) | known
    scored, notes = [], []
    for order, route in enumerate(hits):
        strength = route_strength(route, scan)
        if short_reply and strength < 1.0:
            continue
        for skill in route.get("skills", []):
            info = installed.get(skill) or (
                {"invocable": True} if skill in route.get("_builtin", ()) else None)
            if info and info.get("invocable"):
                # a route suggests only its FIRST installed skill — if that one is seen
                # or literal-named, the route contributes nothing (0.2.7 break semantics)
                if skill not in seen and not _literal_named(skill, text):
                    w = habit_weight(float(uses.get(skill, 0.0)))
                    scored.append((-strength * w, order, skill, route["id"]))
                break
        lsp = route.get("lsp")
        key = "lsp:%s" % (lsp or {}).get("plugin")
        if lsp and lsp.get("plugin") in plugins and key not in seen:
            dep = index.get("deps", {}).get(lsp["plugin"])
            if dep:
                problems = inert_plugins({"deps": {lsp["plugin"]: dep}})
                if problems:
                    notes.append(describe_inert(problems[0]))
            seen.add(key)
    scored.sort(key=lambda t: (t[0], t[1]))     # stable: (-score, route file order)
    picked = []
    for _neg, _order, skill, rid in scored:
        if skill not in seen:
            picked.append((skill, rid))
            seen.add(skill)
        if len(picked) >= cap:
            break
    return picked, notes


def mentioned_skills(routes):
    return {s for r in routes for s in r.get("skills", [])}


# ---------------------------------------------------------------- audit / replay
# User scope 2026-11-13 (HANDOFF §6b step 1): measure BEFORE tuning routes. audit scans
# transcripts for suggestion events and classifies each outcome per route (loaded / visible /
# thinking-only / silent); replay re-runs suggest() over a labelled corpus. Read-only.

SUGGEST_RE = re.compile(r"summon-skills: likely relevant -> ([^\s(]+) \(([^)]+)\)")


def _transcript_files(since_days, max_files):
    root = os.environ.get("SUMMON_SKILLS_TRANSCRIPTS") or os.path.expanduser("~/.claude/projects")
    paths = []
    for pat in ("*/*.jsonl", "*.jsonl"):
        paths.extend(glob.glob(os.path.join(root, pat)))
    try:
        paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    except OSError:
        pass
    if since_days:
        cutoff = time.time() - since_days * 86400
        paths = [p for p in paths if os.path.getmtime(p) >= cutoff]
    return paths[:max_files]


def _classify_outcome(records_after, skill):
    """loaded (a later Skill tool_use with this skill) > visible (a later assistant TEXT
    block naming it — thinking blocks don't count) > thinking-only > silent."""
    short = skill.split(":")[-1]
    loaded = visible = thinking = False
    for rec in records_after:
        msg = rec.get("message") or {}
        # Only ASSISTANT text counts as a visible answer — the UserPromptSubmit hook's own
        # suggestion line is persisted as a USER text block naming the skill, and a role-blind
        # match would read it as an answer (review round 2: this made audit's visible count
        # wrong and would have made the step-3 barrier clear itself).
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content") or []
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Skill" \
                    and (block.get("input") or {}).get("skill") == skill:
                loaded = True
            elif block.get("type") == "text" and short in (block.get("text") or ""):
                visible = True
            elif block.get("type") == "thinking" and short in (block.get("thinking") or ""):
                thinking = True
    if loaded:
        return "loaded"
    if visible:
        return "visible"
    if thinking:
        return "thinking"
    return "silent"


def cmd_audit(args):
    """Scan transcripts for suggestion events; classify each outcome per route."""
    routes, _errors = load_routes()
    per_route = {r["id"]: {"route": r["id"], "fired": 0, "loaded": 0, "visible": 0,
                            "thinking": 0, "silent": 0} for r in routes}
    total = 0
    files = _transcript_files(args.since_days, args.max_files)
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except OSError:
            continue
        records = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                records.append(json.loads(ln))
            except ValueError:
                records.append({})
        for i, ln in enumerate(lines):
            for m in SUGGEST_RE.finditer(ln):
                skill, route_id = m.group(1), m.group(2)
                if route_id not in per_route:
                    continue
                outcome = _classify_outcome(records[i + 1:], skill)
                per_route[route_id]["fired"] += 1
                per_route[route_id][outcome] += 1
                total += 1
    denies = 0       # legacy "denied once" lines from the old barrier (kept for history)
    reminders = 0   # current "summon-skills reminder" lines (the barrier never denies)
    for path in _transcript_files(args.since_days, args.max_files):
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    if "summon-skills" not in ln:
                        continue
                    if "denied once" in ln:
                        denies += 1
                    if "summon-skills reminder" in ln:
                        reminders += 1
        except OSError:
            pass
    if args.json:
        print(json.dumps({"total_fired": total, "denies": denies, "reminders": reminders,
                          "routes": [per_route[r] for r in sorted(per_route)
                                     if per_route[r]["fired"]]}))
        return 0
    print("route                    fired  loaded  visible  thinking  silent")
    for rid in sorted(per_route):
        r = per_route[rid]
        if not r["fired"]:
            continue
        print("%-24s %5d  %5d  %6d  %7d  %5d" % (rid, r["fired"], r["loaded"], r["visible"],
                                                 r["thinking"], r["silent"]))
    fired = sum(r["fired"] for r in per_route.values())
    if fired:
        loaded = sum(r["loaded"] for r in per_route.values())
        visible = sum(r["visible"] for r in per_route.values())
        thinking = sum(r["thinking"] for r in per_route.values())
        print("total %d fired (%d denies, %d reminders): loaded %.0f%% · visible %.0f%% · thinking-only %.0f%% · silent %.0f%%"
              % (fired, denies, reminders, 100.0 * loaded / fired, 100.0 * visible / fired,
                 100.0 * thinking / fired, 100.0 * (fired - loaded - visible - thinking) / fired))
    else:
        print("no suggestion events found (scanned %d file(s))" % len(files))
    return 0


def cmd_replay(args):
    """Re-run suggest() over a labelled corpus. Rows (jsonl): {"prompt", "expect"?,
    "expect_any"?: [skill], "expect_none"?: [skill], "context"?: ctx, "pending_task"?,
    "note"?}. Rows with pending_task are measured (their violations are tagged) but do not
    affect the exit code until that task lands and the key is removed."""
    routes, _errors = load_routes()
    index = load_index(stale_ok=True)
    lines = hits = 0
    details, violations = [], []
    try:
        with open(args.corpus, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                rec = json.loads(ln)
                prompt = rec.get("prompt") or ""
                # a dict ctx activates the dampers; rows without context get {} so the
                # BEFORE/AFTER replay measures the dampers on every row (ledger ruling)
                ctx = rec.get("context") if isinstance(rec.get("context"), dict) else {}
                # the prompt hook folds known skills into `shown`; replay mirrors that
                shown = set((ctx or {}).get("known") or [])
                skills, _notes = suggest(prompt, routes, index, shown=shown, cap=DEFAULT_MAX,
                                         ctx=ctx)
                fired = [rid for _s, rid in skills]
                fired_skills = [s for s, _r in skills]
                expect = rec.get("expect")
                hit = bool(expect) and expect in fired
                lines += 1
                hits += 1 if hit else 0
                details.append({"prompt": prompt[:80], "fired": fired, "skills": fired_skills,
                                "expect": expect, "hit": hit})
                any_expect = rec.get("expect_any") or []
                # expect_any is satisfied when AT LEAST ONE listed skill fired
                missing = [] if not any_expect or any(s in fired_skills for s in any_expect) \
                    else list(any_expect)
                unwanted = [s for s in (rec.get("expect_none") or []) if s in fired_skills]
                if missing or unwanted:
                    v = {"prompt": prompt[:80], "missing": missing, "unwanted": unwanted}
                    if rec.get("pending_task"):
                        v["pending_task"] = rec["pending_task"]
                    violations.append(v)
    except OSError as e:
        print("replay: cannot read corpus: %s" % e, file=sys.stderr)
        return 2
    active = [v for v in violations if "pending_task" not in v]
    if args.json:
        print(json.dumps({"lines": lines, "hits": hits, "details": details,
                          "violations": violations, "active_violations": len(active)}))
    else:
        for d in details:
            print("%-6s expect=%-18s fired=%s  %s" % ("HIT" if d["hit"] else "miss",
                                                    d["expect"] or "-", ",".join(d["fired"]) or "-",
                                                    d["prompt"]))
        for v in violations:
            tag = " (pending_task %s)" % v["pending_task"] if "pending_task" in v else ""
            print("VIOLATION%s missing=%s unwanted=%s  %s" % (
                tag, ",".join(v["missing"]) or "-", ",".join(v["unwanted"]) or "-", v["prompt"]))
        print("replay: %d/%d corpus lines hit their expected route, %d violation(s) (%d active)"
              % (hits, lines, len(violations), len(active)))
    return 1 if active else 0


# ---------------------------------------------------------------- session state

def _state_file(session_id):
    safe = re.sub(r"[^\w.-]", "_", session_id or "nosession")[:80]
    return session_dir() / (safe + ".json")


def load_shown(session_id):
    return set(_load_json(_state_file(session_id), []))


# §6b step 3 barrier state — a SEPARATE file so the shown-set schema stays pinned by its tests.
def _barrier_file(session_id):
    safe = re.sub(r"[^\w.-]", "_", session_id or "nosession")[:80]
    return session_dir() / (safe + ".barrier.json")


def _load_barrier(session_id):
    st = _load_json(_barrier_file(session_id), {})
    return st if isinstance(st, dict) else {}


def _save_barrier(session_id, st, new_batch=False):
    p = _barrier_file(session_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not new_batch:
        current = _load_barrier(session_id)
        if current.get("batch") != st.get("batch"):
            return
    p.write_text(json.dumps(st), encoding="utf-8")


def _claim_reminder(session_id, batch):
    """Atomically claim reminder slot n (1..REMINDER_LIMIT) for this batch via O_EXCL
    claim files; returns the claimed slot, or None when every slot is already taken.
    Claim files keep the *.json suffix so prune_sessions' TTL glob covers them."""
    stem = _barrier_file(session_id).name.replace(".barrier.json", "")
    for n in range(1, REMINDER_LIMIT + 1):
        claim = _barrier_file(session_id).with_name(
            "%s.%s.remind%d.json" % (stem, batch or "legacy", n))
        try:
            fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return n
        except FileExistsError:
            continue
    return None


@contextmanager
def _session_lock(session_id):
    # Directory lock protects opening/removing lockfiles, never transcript processing.
    if fcntl is None:
        raise RuntimeError("session locking unavailable")
    directory = session_dir()
    directory.mkdir(parents=True, exist_ok=True)
    guard = os.open(str(directory), os.O_RDONLY)
    fd = None
    deadline = time.monotonic() + 1.0
    try:
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("session lock timed out")
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            try:
                lock = directory / (_state_file(session_id).stem + ".lock")
                fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    fd = None
                if fd is not None:
                    os.utime(lock, None)
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)
            if fd is not None:
                break
            time.sleep(0.01)
        yield
    finally:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        os.close(guard)


def _is_compact_boundary(rec):
    """Both harnesses discard earlier context at compaction."""
    return (rec.get("type") in ("compact_boundary", "compacted")
            or (rec.get("type") == "event_msg"
                and isinstance(rec.get("payload"), dict)
                and rec["payload"].get("type") == "context_compacted"))


def _transcript_has_compact_boundary(tp):
    """True when the transcript tail contains a compact boundary (deferred entries
    predate it and expire). Tail-bounded like _scan_known_file."""
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as fh:
            if size > SCAN_TAIL_BYTES:
                fh.seek(size - SCAN_TAIL_BYTES)
                fh.readline()
            for raw in fh:
                if b"compact" not in raw:
                    continue
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(rec, dict) and _is_compact_boundary(rec):
                    return True
    except OSError:
        pass
    return False


def _assistant_text_blocks(rec):
    """Visible assistant text only: Claude messages and native Codex response items."""
    msg = rec.get("message")
    if rec.get("type") == "response_item":
        msg = rec.get("payload")
        if not isinstance(msg, dict) or msg.get("type") != "message":
            return []
        if msg.get("phase") not in (None, "commentary", "final_answer"):
            return []
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return []
    return [b.get("text") or "" for b in msg.get("content") or []
            if isinstance(b, dict) and b.get("type") in ("text", "output_text")]


def _visible_mentions(payload, pending):
    """Which pending skills appear in a post-compact assistant TEXT block (thinking blocks
    don't count — same rule as the audit's visible classifier). Fail OPEN to empty: an
    unreadable transcript never proves an answer."""
    shorts = {}
    for s in pending:
        shorts.setdefault(s.split(":")[-1], []).append(s)
    tp = (payload.get("transcript_path") or "").strip()
    if not tp or not os.path.isfile(tp):
        return set()
    found = set()
    try:
        with open(tp, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if _is_compact_boundary(rec):
                    found = set()
                    continue
                for text in _assistant_text_blocks(rec):
                    for match in re.finditer(r"[\w]+(?:[.-][\w]+)*(?::[\w]+(?:[.-][\w]+)*)*", text):
                        name = match.group()
                        if name in pending:
                            found.add(name)
                        elif name in shorts and len(shorts[name]) == 1:
                            found.add(shorts[name][0])
    except OSError:
        pass
    return found


def _reply_in_flight(payload):
    """True when no assistant message has COMPLETED since the last prompt. The harness writes a
    message's text only after its tool calls ran (probed 2026-11-30: 82 of 434 reminders fired
    over a same-message decline), so a visible answer cannot be proven absent yet. Applies only
    to a Claude transcript and a payload naming its tool_use_id; anything else returns False —
    remind as before, never a silently dead barrier. Tail-bounded like _scan_known_file."""
    tid = payload.get("tool_use_id")
    tp = (payload.get("transcript_path") or "").strip()
    if not tid or not tp:
        return False
    prompt_seen, current, mids = False, None, []
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as fh:
            if size > SCAN_TAIL_BYTES:
                fh.seek(size - SCAN_TAIL_BYTES)
                fh.readline()
            for raw in fh:
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                msg = rec.get("message") if isinstance(rec, dict) else None
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                if rec.get("type") == "user":
                    if isinstance(content, str) or any(
                            isinstance(b, dict) and b.get("type") == "text" for b in blocks):
                        prompt_seen, mids = True, []   # a new prompt: only replies after it count
                elif rec.get("type") == "assistant":
                    mid = msg.get("id") or rec.get("uuid") or object()   # id-less: never "current"
                    if any(isinstance(b, dict) and b.get("type") == "tool_use"
                           and b.get("id") == tid for b in blocks):
                        current = mid
                    mids.append(mid)
    except OSError:
        return False
    return prompt_seen and all(m == current for m in mids)


def _loaded_skills_from_transcript(payload):
    """Skill names already invoked via the Skill tool in this session's transcript, counting
    only tool_uses AFTER the last compact_boundary (a compacted-away skill may need the
    reminder again). Fail OPEN: a missing/unreadable transcript returns an empty set, i.e.
    the pre-fix behaviour (waypoint summon-skills-don-t-suggest-a)."""
    tp = (payload.get("transcript_path") or "").strip()
    if not tp or not os.path.isfile(tp):
        return set()
    loaded = set()
    try:
        with open(tp, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if _is_compact_boundary(rec):
                    loaded = set()
                    continue
                for block in (rec.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" \
                            and block.get("name") == "Skill":
                        sk = (block.get("input") or {}).get("skill")
                        if sk:
                            loaded.add(sk)
    except OSError:
        return set()
    return loaded


def plugin_scripts(source=None):
    """{plugin: [executable basenames in its bin/ and scripts/]} over enabled plugins.
    Accepts a claude-home path, an index dict (roots re-resolved via claude_home()), or None.
    A dict without a "skills" key (e.g. a test stub {}) has no roots to scan -> {}."""
    if isinstance(source, dict):
        if "skills" not in source:
            return {}
        ch = claude_home()
    else:
        ch = Path(source) if source is not None else claude_home()
    out = {}
    for plugin, root in enabled_plugins(ch):
        names = []
        for sub in ("bin", "scripts"):
            d = root / sub
            if d.is_dir():
                for p in sorted(d.iterdir()):
                    if p.is_file() and os.access(str(p), os.X_OK):
                        names.append(p.name)
        if names:
            out[plugin] = names
    return out


def knowledge_map():
    """Merged top-level "knowledge" map from the default + local routes files:
    {skill: {"scripts": [basename...], "banner": regex}}. Unknown/missing keys -> {}."""
    merged = {}
    for source in (default_routes_path(), state_home() / "routes.local.json"):
        data = _load_json(source, None)
        if isinstance(data, dict) and isinstance(data.get("knowledge"), dict):
            for skill, entry in data["knowledge"].items():
                if isinstance(entry, dict):
                    merged[skill] = entry
    return merged


def _basename_skill_map(index, kmap):
    """{executable basename: {skills it proves known}} — a plugin's own scripts mark the
    plugin's skill "P:P"; knowledge[skill].scripts entries mark that skill explicitly."""
    by = {}
    for plugin, names in plugin_scripts(index).items():
        for n in names:
            by.setdefault(n, set()).add("%s:%s" % (plugin, plugin))
    for skill, entry in kmap.items():
        scripts = entry.get("scripts")
        if isinstance(scripts, list):
            for n in scripts:
                by.setdefault(str(n), set()).add(skill)
    return by


def _banner_map(kmap):
    banners = []
    for skill, entry in kmap.items():
        pat = entry.get("banner")
        if pat:
            try:
                banners.append((skill, re.compile(str(pat))))
            except re.error:
                pass
    return banners


SCAN_TAIL_BYTES = 512 * 1024   # huge transcripts are tail-bounded (Review Focus 1)


def _scan_known_file(tp, by_basename, banners):
    """One pass over transcript file tp: the set of known skills AFTER the last compact
    boundary. Shared by known_skills (one payload) and refresh_familiarity (many files).
    Files larger than SCAN_TAIL_BYTES are read from the tail only, so a 200 MB transcript
    cannot blow the hook budget."""
    known = set()
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as fh:
            if size > SCAN_TAIL_BYTES:
                fh.seek(size - SCAN_TAIL_BYTES)
                fh.readline()          # discard the partial first line
            for raw in fh:
                line = raw.decode("utf-8", errors="replace")
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    rec = None
                if not isinstance(rec, dict):   # "[1,2]", '"hello"' parse but are not records
                    rec = None
                if rec is not None and _is_compact_boundary(rec):
                    known = set()
                # real transcripts store emoji both raw and \\u-escaped (verified 2026-11-28):
                # scan the raw line, and the re-dumped raw-UTF-8 form when escapes are present
                hay = line
                if "\\u" in line and rec is not None:
                    hay = json.dumps(rec, ensure_ascii=False)
                for skill, rx in banners:
                    if rx.search(hay):
                        known.add(skill)
                if rec is None:
                    continue
                msg = rec.get("message")
                for block in (msg.get("content") if isinstance(msg, dict) else None) or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    inp = block.get("input") or {}
                    if block.get("name") == "Skill":
                        sk = inp.get("skill")
                        if sk:
                            known.add(sk)
                    elif block.get("name") == "Bash" and isinstance(inp.get("command"), str):
                        for tok in re.split(r"[\s;|&]+", inp["command"]):
                            base = os.path.basename(tok.strip().strip("\"'"))
                            if base in by_basename:
                                known.update(by_basename[base])
    except OSError:
        return set()
    return known


def known_skills(payload, routes, index):
    """Skills whose knowledge is already in context AFTER the last compact_boundary, one pass
    over the transcript: Skill tool_use loads, Bash runs of a plugin's executable (marks the
    plugin's own skill "P:P", plus any skill whose knowledge[skill].scripts lists the
    basename), and knowledge[skill].banner regexes matched against each record's RAW line
    (attachments/hook output are embedded there). Fail OPEN to set()."""
    tp = (payload.get("transcript_path") or "").strip() if isinstance(payload, dict) else ""
    if not tp or not os.path.isfile(tp):
        return set()
    kmap = knowledge_map()
    return _scan_known_file(tp, _basename_skill_map(index, kmap), _banner_map(kmap))


# ---------------------------------------------------------------- familiarity cache (0.3.0)

FAMILIARITY_WINDOW_DAYS = 30


def habit_weight(uses):
    """Graded long-run habit weight (user 2026-11-28: fade gradually, never a hard cutoff):
    max(0.15, 1 / (1 + uses/5)); uses = summed per-session weights over the last 30 days."""
    return max(0.15, 1.0 / (1.0 + float(uses) / 5.0))


def _familiarity_path():
    return state_home() / "familiarity.json"


def _load_familiarity():
    data = _load_json(_familiarity_path(), {})
    return data if isinstance(data, dict) else {}


def familiarity_uses(now=None):
    """{skill: summed weight} over the last 30 days; corrupt/missing cache -> {}."""
    now = now if now is not None else time.time()
    cutoff = now - FAMILIARITY_WINDOW_DAYS * 86400
    out = {}
    for skill, sessions in _load_familiarity().items():
        if skill == "_meta" or not isinstance(sessions, dict):
            continue
        total = 0.0
        for entry in sessions.values():
            if isinstance(entry, list) and len(entry) == 2:
                try:
                    day = time.mktime(time.strptime(str(entry[0]), "%Y-%m-%d"))
                    w = float(entry[1])
                except (ValueError, OverflowError, TypeError):
                    continue
                if day >= cutoff:
                    total += w
        if total > 0:
            out[skill] = total
    return out


def refresh_familiarity(max_files=200, budget_s=2.0, now=None):
    """Scan transcripts newer than the last-scan watermark and merge them into
    familiarity.json ({skill: {session_id: [YYYY-MM-DD, weight]}}). Bounded: <= max_files
    files and <= budget_s wall; on overrun the STALE cache is kept (no partial write).
    Entries older than 30 days are dropped on write; the write is atomic (temp+os.replace).
    Returns the number of files scanned."""
    now = now if now is not None else time.time()
    root = os.environ.get("SUMMON_SKILLS_TRANSCRIPTS") or os.path.expanduser("~/.claude/projects")
    cache = _load_familiarity()
    meta = cache.get("_meta")
    try:
        watermark = float(meta.get("last_scan_mtime") or 0.0) if isinstance(meta, dict) else 0.0
    except (TypeError, ValueError):
        watermark = 0.0
    paths = []
    for pat in ("*/*.jsonl", "*.jsonl"):
        paths.extend(glob.glob(os.path.join(root, pat)))
    try:
        paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    except OSError:
        pass
    candidates = []
    for p in paths:
        try:
            if os.path.getmtime(p) > watermark:
                candidates.append(p)
        except OSError:
            continue
    candidates = candidates[:max_files]
    kmap = knowledge_map()
    by_basename = _basename_skill_map(load_index(stale_ok=True), kmap)
    banners = _banner_map(kmap)
    t0 = time.monotonic()
    scanned = 0
    new_entries = {}
    max_mtime = watermark
    for p in candidates:
        if time.monotonic() - t0 > budget_s:
            return scanned          # overrun: keep the stale cache, no write
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            continue
        max_mtime = max(max_mtime, mtime)
        sid = os.path.splitext(os.path.basename(p))[0]
        date = time.strftime("%Y-%m-%d", time.localtime(mtime))
        for skill in _scan_known_file(p, by_basename, banners):
            new_entries.setdefault(skill, {})[sid] = [date, 1.0]
        # visible declines count 0.5 toward habit (spec 6b Q1/Q8), read from the session's
        # barrier file — the recorded decision, not a transcript re-extraction
        bst = _load_json(session_dir() / (sid + ".barrier.json"), {})
        if isinstance(bst, dict):
            for sk in bst.get("declined") or []:
                if isinstance(sk, str):
                    new_entries.setdefault(sk, {})[sid] = [date, 0.5]
        scanned += 1
    horizon = time.strftime("%Y-%m-%d", time.localtime(now - FAMILIARITY_WINDOW_DAYS * 86400))
    for skill, sessions in new_entries.items():
        cache.setdefault(skill, {}).update(sessions)
    for skill in list(cache):
        if skill == "_meta":
            continue
        sess = cache[skill]
        if isinstance(sess, dict):
            for sid in list(sess):
                e = sess[sid]
                if isinstance(e, list) and e and str(e[0]) < horizon:
                    del sess[sid]
            if not sess:
                del cache[skill]
    cache["_meta"] = {"last_scan_mtime": max_mtime}
    try:
        path = _familiarity_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except OSError:
        pass
    return scanned


def save_shown(session_id, shown):
    path = _state_file(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(shown)), encoding="utf-8")


def prune_sessions(now=None):
    now = now or time.time()
    for path in session_dir().glob("*.json"):
        try:
            if now - path.stat().st_mtime > STATE_TTL:
                path.unlink()
        except OSError:
            pass
    # Keep the directory lock while opening/unlinking, so no caller can lock an
    # unlinked inode while another caller creates a replacement for the same ID.
    if fcntl is None or not session_dir().is_dir():
        return
    guard = os.open(str(session_dir()), os.O_RDONLY)
    try:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for path in session_dir().glob("*.lock"):
            try:
                if now - path.stat().st_mtime <= STATE_TTL:
                    continue
                fd = os.open(str(path), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    path.unlink()
                finally:
                    os.close(fd)
            except OSError:
                pass
    finally:
        os.close(guard)


# ---------------------------------------------------------------- hooks

def _cap():
    try:
        return max(1, int(os.environ.get("SUMMON_SKILLS_MAX", DEFAULT_MAX)))
    except ValueError:
        return DEFAULT_MAX


def _cwd_is_linked_worktree(payload):
    """True when the payload's cwd is already a linked worktree (.git is a FILE pointing at
    the real gitdir) — the worktree skill's advice is already satisfied there, so suggesting
    it again is pure noise (measured: 96 fires, 0 loads on this route)."""
    cwd = (payload.get("cwd") or "").strip()
    return bool(cwd) and os.path.isfile(os.path.join(cwd, ".git"))


def hook_prompt(payload):
    """Return the one-line nudge for this prompt, or '' when nothing new matches."""
    with _session_lock(payload.get("session_id") or "nosession"):
        return _hook_prompt(payload)


def _assistant_turns(payload):
    """Count assistant turns in the transcript tail (short-reply mode needs >= 1)."""
    tp = (payload.get("transcript_path") or "").strip() if isinstance(payload, dict) else ""
    if not tp or not os.path.isfile(tp):
        return 0
    n = 0
    try:
        size = os.path.getsize(tp)
        with open(tp, "rb") as fh:
            if size > SCAN_TAIL_BYTES:
                fh.seek(size - SCAN_TAIL_BYTES)
                fh.readline()
            for raw in fh:
                line = raw.decode("utf-8", errors="replace")
                if '"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and (rec.get("message") or {}).get("role") == "assistant":
                    n += 1
    except OSError:
        return 0
    return n


def _hook_prompt(payload):
    # A background-task notification is a harness event, not a request: its summary quotes the
    # command's own description, so route words leak in ("Dispatch a ..."). Skip it before any
    # barrier/shown state is read or written. Only a prompt that STARTS with the block counts.
    if (payload.get("prompt") or "").lstrip().startswith("<task-notification>"):
        return ""
    session_id = payload.get("session_id") or "nosession"
    routes, _ = load_routes()
    if _cwd_is_linked_worktree(payload):
        routes = [r for r in routes if r.get("id") != "worktree"]
    index = load_index(stale_ok=True)
    st = _load_barrier(session_id)
    previous_pending = dict(st.get("pending") or {})
    declined = list(st.get("declined") or [])
    deferred = dict(st.get("deferred") or {})
    known = known_skills(payload, routes, index)
    prev_shown = load_shown(session_id)
    # declines: skills pending from the last batch that were answered in visible text
    # but never loaded (no Skill tool_use) count as declined
    if previous_pending:
        loaded = _loaded_skills_from_transcript(payload)
        visible = _visible_mentions(payload, previous_pending)
        for sk in previous_pending:
            if sk in visible and sk not in loaded and sk not in declined:
                declined.append(sk)
    shown = prev_shown | known
    ctx = {"known": sorted(known), "uses": familiarity_uses(), "turns": _assistant_turns(payload)}
    skills, notes = suggest(payload.get("prompt") or "", routes, index, shown, _cap(), ctx=ctx)
    # deferred: matched skills dropped ONLY because they are known (and not already shown)
    if known:
        scan = _scan_text(payload.get("prompt") or "")
        installed = index.get("skills", {})
        for route in matching_routes(scan, routes, check_intent=True):
            for skill in route.get("skills", []):
                info = installed.get(skill) or (
                    {"invocable": True} if skill in route.get("_builtin", ()) else None)
                if info and info.get("invocable") and skill in known and skill not in prev_shown:
                    deferred.setdefault(skill, {"since_calls": 0, "batch": st.get("batch")})
                break
    if skills:
        shown.update(s for s, _ in skills)
        shown.update("lsp:" + n.split(" ", 1)[0] for n in notes)
        save_shown(session_id, shown)
        # §6b step 3: record the pending suggestions for the PreToolUse reminder barrier.
        # Each new suggestion set gets a fresh reminders counter (at most REMINDER_LIMIT
        # reminders per suggestion batch; the hook NEVER denies a tool call).
        _save_barrier(session_id, {"pending": {s: r for s, r in skills}, "reminders": 0,
                                   "batch": uuid.uuid4().hex, "declined": declined,
                                   "deferred": deferred}, new_batch=True)
    elif declined or deferred:
        st["declined"] = declined
        st["deferred"] = deferred
        _save_barrier(session_id, st)   # same batch: persists decline/defer state
    if not skills and not notes:
        return ""
    parts = []
    if skills:
        parts.append("summon-skills: likely relevant -> " +
                     ", ".join("%s (%s)" % (s, r) for s, r in skills) +
                     " -- invoke before the first tool call, or say in your VISIBLE reply "
                     "why not (thinking-only doesn't count). If you load one"
                     ", credit it: name summon-skills at first mention with its lightbulb.")
    parts += ["summon-skills: " + n for n in notes]
    return "\n".join(parts)


def hook_pretool(payload):
    """§6b step 3 — REMIND (never block) on the first non-Skill tool calls after a suggestion
    that was neither loaded (Skill tool_use) nor answered in visible text (assistant text
    naming it; thinking doesn't count). At most REMINDER_LIMIT numbered O_EXCL reminder
    claims per suggestion batch; after that the hook goes silent and fails OPEN. Skill calls
    themselves are exempt. The reminder text carries "summon-skills reminder" so `audit`
    counts reminders. Never raises, never blocks: any error — or a missing/unreadable
    transcript, from which an answer cannot be proven either way — returns '' (allow)."""
    try:
        with _session_lock(payload.get("session_id") or "nosession"):
            return _hook_pretool(payload)
    except Exception:
        return ""  # fail open: a hook must never wrongly block on a bug


def _hook_pretool(payload):
    if not isinstance(payload, dict):
        return ""
    session_id = payload.get("session_id") or "nosession"
    st = _load_barrier(session_id)
    pending = dict(st.get("pending") or {})
    deferred = dict(st.get("deferred") or {})
    if not isinstance(pending, dict):
        pending = {}
    if not isinstance(deferred, dict):
        deferred = {}
    is_bash = (payload.get("tool_name") or "") == "Bash"
    if not pending and not deferred and not is_bash:
        return ""   # 0.4.0: Bash calls still get on_command trigger checks
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    if (payload.get("tool_name") or "") == "Skill":
        sk = str(tool_input.get("skill") or "")
        if sk in pending:
            pending.pop(sk)
        if sk in deferred:
            del deferred[sk]
        st["pending"] = pending
        st["deferred"] = deferred
        _save_barrier(session_id, st)
        return ""
    tp = (payload.get("transcript_path") or "").strip()
    if not tp or not os.path.isfile(tp):
        return ""  # cannot prove load/answer either way -> fail open WITHOUT reminding
    loaded = _loaded_skills_from_transcript(payload)
    visible = _visible_mentions(payload, pending)
    for sk in list(pending):
        if sk in loaded or sk in visible:
            pending.pop(sk)
    routes, _ = load_routes()
    index = load_index(stale_ok=True)
    kmap = knowledge_map()
    by = _basename_skill_map(index, kmap)
    known = _scan_known_file(tp, by, _banner_map(kmap))
    used = _scan_known_file(tp, by, []) if deferred else set()   # loads + script runs, no banners
    for sk in list(pending):
        if sk in known:
            pending.pop(sk)
    # deferred lifecycle: used (Skill load / script run) or answered -> drop; a compact
    # boundary expires all of them; +1 since_calls per tool call; expire at 20
    for sk in list(deferred):
        if sk in used or sk in visible:
            del deferred[sk]
    if deferred and _transcript_has_compact_boundary(tp):
        deferred = {}
    for sk in list(deferred):
        deferred[sk]["since_calls"] = int(deferred[sk].get("since_calls") or 0) + 1
        if deferred[sk]["since_calls"] >= 20:
            del deferred[sk]
    st["pending"] = pending
    st["deferred"] = deferred
    # reminder target: pending first, else the first deferred entry that reached 5 calls
    target = None
    if pending:
        target = ("pending", next(iter(pending)))
    else:
        for sk in deferred:
            if int(deferred[sk].get("since_calls") or 0) >= 5:
                target = ("deferred", sk)
                break
    if target is None:
        # 0.4.0 on_command triggers (PreToolUse): e.g. `git commit` -> verification skill
        cmd = ""
        if (payload.get("tool_name") or "") == "Bash" and isinstance(tool_input, dict):
            cmd = str(tool_input.get("command") or "")
        if cmd:
            cfired = dict(st.get("command_fired") or {})
            declined = set(st.get("declined") or [])
            installed = index.get("skills", {})
            for route in routes:
                rx = route.get("_on_command_re")
                if rx is None or route["id"] in cfired or \
                        not any(rx.match(seg) for seg in _command_segments(cmd)):
                    continue
                for skill in route.get("skills", []):
                    info = installed.get(skill) or (
                        {"invocable": True} if skill in route.get("_builtin", ()) else None)
                    if info and info.get("invocable") and skill not in known \
                            and skill not in declined:
                        cfired[route["id"]] = True
                        st["command_fired"] = cfired
                        _save_barrier(session_id, st)
                        return _emit_context(
                            "PreToolUse",
                            "summon-skills: command matched -> %s (%s) -- invoke it if useful; "
                            "this call was NOT blocked." % (skill, route["id"]))
                    break
        _save_barrier(session_id, st)
        return ""
    if _reply_in_flight(payload):
        _save_barrier(session_id, st)   # keep this call's state updates; claim no reminder slot
        return ""
    # Remind at most REMINDER_LIMIT times per suggestion batch — claimed ATOMICALLY: two
    # parallel tool calls in one block run two hook processes; a plain read-modify-write of
    # a counter can let both read reminders=0 and both remind. The O_EXCL claim files are
    # the single-writer arbiter; named *.json so prune_sessions' TTL glob covers them.
    # The barrier's own reminders counter is the FLOOR: prune_sessions can delete old claim
    # files while a refreshed barrier survives, and without this floor that would reset the
    # budget and allow more than REMINDER_LIMIT reminders for one batch.
    if (st.get("reminders") or 0) >= REMINDER_LIMIT:
        return ""  # budget already spent for this batch -> go silent (fail open)
    n = _claim_reminder(session_id, st.get("batch"))
    if n is None:
        return ""  # all reminder slots taken for this batch -> go silent (fail open)
    kind, skill = target
    if kind == "deferred":
        text = ("summon-skills: '%s' matched this task earlier and its knowledge is in context, "
                "but it has not been used — needed? (not blocked)" % skill)
        del deferred[skill]          # expires after reminding once
        st["deferred"] = deferred
    else:
        text = ("summon-skills reminder %d/%d: '%s' was suggested for this task and is neither "
                "loaded nor answered in your visible reply. Invoke it, or say in your visible "
                "reply why not. This call was NOT blocked." % (n, REMINDER_LIMIT, skill))
    st["reminders"] = n
    try:
        _save_barrier(session_id, st)
    except OSError:
        pass  # the claim file already guarantees the at-most-two invariant
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": text}})


def hook_session_start(payload):
    prune_sessions()
    try:
        refresh_familiarity()
    except Exception:
        pass  # fail open: the familiarity cache is best-effort
    routes, errors = load_routes()
    # Synchronous on purpose: announcing newly installed skills is this hook's job. If it is
    # killed mid-build, the next prompt hook (stale_ok) finishes the build in the background.
    index = load_index()
    installed = index.get("skills", {})
    unrouted = unrouted_skills(routes, index)
    line = ("summon-skills: %d routes over %d installed skills -- matching ones are suggested "
            "per prompt; name a skill per phase before the first tool call."
            % (len(routes), len(installed)))
    if errors:
        line += " (%d route errors: summon-skills.py doctor)" % len(errors)
    marker = state_home() / "unrouted.count"
    try:
        previous = int(marker.read_text())
    except (OSError, ValueError):
        previous = None
    if unrouted and previous is not None and len(unrouted) > previous:
        line += " (%d unrouted skills: summon-skills.py unrouted)" % len(unrouted)
    try:
        marker.write_text(str(len(unrouted)))
    except OSError:
        pass
    stale = stale_route_targets(routes, index)
    if stale:
        line += "\n💡 summon-skills: %d stale route target(s) -- plugin installed, skill gone: %s" \
                " (fix rules/routes.json in the summon-skills source)" % (len(stale), ", ".join(stale))
    inert = inert_plugins(index)
    if inert:
        line += "\n💡 summon-skills: " + "; ".join(describe_inert(p) for p in inert) + \
                " -- tell the user once; installing is their call."
    return line


def stale_route_targets(routes, index):
    """Route skills whose plugin IS enabled but no longer ships that skill: a rename upstream
    leaves the route silently dead (2026-11-28: three such routes, e.g. offload-to-local)."""
    plugins, installed = set(index.get("plugins", [])), index.get("skills", {})
    return sorted(s for s in mentioned_skills(routes)
                  if ":" in s and s.split(":", 1)[0] in plugins and s not in installed)


def unrouted_skills(routes, index):
    covered = mentioned_skills(routes)
    return sorted(s for s, i in index.get("skills", {}).items()
                  if i.get("invocable") and s not in covered)


def _tool_result_text(payload):
    """Best-effort text of a tool result from a PostToolUse payload. Hook docs (verified
    2026-11-28, code.claude.com/docs/en/hooks): the event-specific `tool_response` field
    carries the result — a string, an object with stdout/stderr, or content blocks.
    Fail open to "" on anything unrecognized."""
    tr = payload.get("tool_response") if isinstance(payload, dict) else None
    if isinstance(tr, str):
        return tr
    if isinstance(tr, dict):
        parts = [tr.get("stdout"), tr.get("stderr"), tr.get("output")]
        text = "\n".join(str(p) for p in parts if isinstance(p, str))
        if text:
            return text
        content = tr.get("content")
        if isinstance(content, list):
            return "\n".join(b.get("text", "") for b in content
                             if isinstance(b, dict) and isinstance(b.get("text"), str))
        return ""
    if isinstance(tr, list):
        return "\n".join(b.get("text", "") for b in tr
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _emit_context(event, text):
    """The only output shape a PostToolUse/PreToolUse reminder may use: additionalContext,
    never a decision field (hooks must never block)."""
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


_CMD_WRAPPERS = {"sudo", "env", "time", "nohup", "command", "exec", "nice"}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _command_segments(cmd):
    """The commands of a shell line, each as 'word word …' starting at COMMAND POSITION, so an
    on_command regex (re.match) never fires on text inside an echo/grep argument. Quote-aware
    (shlex, shell-operator mode); leading sudo/env/time/nohup/VAR=x words are dropped. A line
    shlex cannot parse (unbalanced quote — the shell would reject it too) yields no segments."""
    segs = []
    for line in (cmd or "").split("\n"):
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        try:
            toks = list(lex)
        except ValueError:
            return []
        cur = []
        for tok in toks + [";"]:
            if tok and set(tok) <= set(";&|()"):
                while cur and (cur[0] in _CMD_WRAPPERS or _ENV_ASSIGN.match(cur[0])):
                    cur.pop(0)
                if cur:
                    segs.append(" ".join(cur))
                cur = []
            else:
                cur.append(tok)
    return segs


OUTPUT_TRIGGER_EVERY_N_CALLS = 10   # cooldown: <= 1 output-trigger per 10 tool calls
ON_OUTPUT_SCAN_CHARS = 4000          # on_output scans the first 4000 chars of the result


def hook_posttool(payload):
    """0.4.0: PostToolUse (Bash) — on_output triggers. Never blocks, never raises."""
    try:
        with _session_lock(payload.get("session_id") or "nosession"):
            return _hook_posttool(payload)
    except Exception:
        return ""  # fail open


def _hook_posttool(payload):
    if not isinstance(payload, dict) or (payload.get("tool_name") or "") != "Bash":
        return ""
    session_id = payload.get("session_id") or "nosession"
    st = _load_barrier(session_id)
    calls = int(st.get("tool_calls") or 0) + 1
    st["tool_calls"] = calls
    result = _tool_result_text(payload)[:ON_OUTPUT_SCAN_CHARS]
    out = ""
    last = st.get("last_output_call")
    # a COOLDOWN after a trigger (0.4.1); 0.4.0's `calls % N == 0` only looked at calls N, 2N, ...
    if result and (last is None or calls - int(last) >= OUTPUT_TRIGGER_EVERY_N_CALLS):
        routes, _ = load_routes()
        index = load_index(stale_ok=True)
        installed = index.get("skills", {})
        known = known_skills(payload, routes, index)
        declined = set(st.get("declined") or [])
        uses = familiarity_uses()
        fired = dict(st.get("output_fired") or {})
        cands = []
        for route in routes:
            rx = route.get("_on_output_re")
            if rx is None or route["id"] in fired or not rx.search(result):
                continue
            for skill in route.get("skills", []):
                info = installed.get(skill) or (
                    {"invocable": True} if skill in route.get("_builtin", ()) else None)
                if info and info.get("invocable") and skill not in known and skill not in declined:
                    cands.append((habit_weight(float(uses.get(skill, 0.0))), route["id"], skill))
                    break
        if cands:
            cands.sort(key=lambda c: -c[0])   # HIGHEST habit weight = rarest skill wins; stable on ties
            _w, rid, skill = cands[0]
            fired[rid] = True
            st["output_fired"] = fired
            st["last_output_call"] = calls
            out = _emit_context("PostToolUse",
                                "summon-skills: tool output matched -> %s (%s) -- invoke it if "
                                "useful; this call was NOT blocked." % (skill, rid))
    try:
        _save_barrier(session_id, st)
    except OSError:
        pass
    return out


def run_hook(kind, stdin):
    """Entry point for hooks: never raises, never blocks, exit code always 0."""
    if os.environ.get("SUMMON_SKILLS_OFF") == "1":
        return 0
    try:
        raw = stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if kind == "prompt":
            out = hook_prompt(payload)
        elif kind == "pretool":
            out = hook_pretool(payload)
        elif kind == "posttool":
            out = hook_posttool(payload)
        else:
            out = hook_session_start(payload)
        if out:
            sys.stdout.write(out + "\n")
    except Exception as exc:  # fail open by design
        if os.environ.get("SUMMON_SKILLS_DEBUG") == "1":
            try:
                log = state_home() / "debug.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write("%s %s: %r\n" % (time.strftime("%F %T"), kind, exc))
            except OSError:
                pass
    return 0


# ---------------------------------------------------------------- CLI

def cmd_match(args):
    routes, _ = load_routes()
    skills, notes = suggest(" ".join(args.text), routes, load_index(), (), args.max)
    if not skills and not notes:
        print("(no match)")
    for skill, rid in skills:
        print("%-45s %s" % (skill, rid))
    for note in notes:
        print("note: " + note)
    return 0


def render_map(routes, index):
    installed = index.get("skills", {})
    lines = ["# summon-skills map (generated %s; do not edit -- edit routes)" % time.strftime("%F"),
             ""]
    for route in routes:
        live = [s for s in route.get("skills", [])
                if installed.get(s, {}).get("invocable") or s in route.get("_builtin", ())]
        missing = [s for s in route.get("skills", []) if s not in live]
        line = "- **%s** (%s): %s" % (route["id"], route.get("kind", "domain"),
                                     ", ".join("`%s`" % s for s in live) or "_no installed skill_")
        if missing:
            line += " -- not installed: " + ", ".join(missing)
        lines.append(line)
    return "\n".join(lines) + "\n"


def cmd_map(args):
    routes, _ = load_routes()
    out = Path(args.out).expanduser() if args.out else state_home() / "map.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_map(routes, load_index()), encoding="utf-8")
    print(out)
    return 0


def cmd_unrouted(args):
    routes, _ = load_routes()
    for skill in unrouted_skills(routes, load_index()):
        print(skill)
    return 0


def cmd_doctor(args):
    t0 = time.perf_counter()
    routes, errors = load_routes()
    index = load_index(force=args.rebuild)
    installed = index.get("skills", {})
    print("routes: %d (defaults %s)" % (len(routes), default_routes_path()))
    print("installed skills: %d (%d invocable), index built %s"
          % (len(installed), sum(1 for i in installed.values() if i.get("invocable")),
             time.strftime("%F %T", time.localtime(index.get("built_at", 0)))))
    for err in errors:
        print("ERROR " + err)
    builtin = set().union(*(r.get("_builtin", set()) for r in routes)) if routes else set()
    missing = sorted(mentioned_skills(routes) - set(installed) - builtin)
    print("route skills not installed: %d" % len(missing))
    for skill in missing:
        print("  - " + skill)
    deps = index.get("deps", {})
    inert = {p["plugin"]: p for p in inert_plugins(index)}
    print("plugins with external dependencies: %d, inert: %d" % (len(deps), len(inert)))
    for plugin in sorted(deps):
        if plugin in inert:
            print("  INERT %s" % describe_inert(inert[plugin]))
        else:
            print("  ok    %-24s %s" % (plugin, ", ".join(deps[plugin]["commands"] +
                                                       ["$" + v for v in deps[plugin]["env"]])))
    t1 = time.perf_counter()
    suggest("this test fails with a KeyError traceback", routes, index)
    print("unrouted skills: %d; warm match %.1f ms; doctor total %.0f ms"
          % (len(unrouted_skills(routes, index)), (time.perf_counter() - t1) * 1000,
             (time.perf_counter() - t0) * 1000))
    return 1 if errors or inert else 0


def cmd_reindex(args):
    """Rebuild index.json; always release the lock _spawn_reindex took."""
    try:
        index = load_index(force=True)
    finally:
        try:
            (state_home() / "reindex.lock").unlink()
        except OSError:
            pass
    print("indexed %d skills" % len(index.get("skills", {})))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="summon-skills.py",
        description="Suggest already-installed skills that fit a prompt (no model calls).",
        epilog=HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")
    p = sub.add_parser("hook", help="hook entry point (reads hook JSON on stdin)")
    p.add_argument("kind", choices=["session-start", "prompt", "pretool", "posttool"])
    p = sub.add_parser("match", help="show what would be suggested for TEXT")
    p.add_argument("text", nargs="+")
    p.add_argument("--max", type=int, default=DEFAULT_MAX)
    p = sub.add_parser("map", help="write the purpose -> skill map (markdown)")
    p.add_argument("--out", help="output path (default $SUMMON_SKILLS_HOME/map.md)")
    sub.add_parser("unrouted", help="list installed invocable skills no route mentions")
    sub.add_parser("reindex", help="rebuild the installed-skill index now (the hooks run this "
                                   "detached when the index is stale)")
    p = sub.add_parser("audit", help="scan transcripts; classify each suggestion's outcome per route "
                                     "(loaded/visible/thinking-only/silent) — read-only measurement")
    p.add_argument("--since-days", type=int, default=14, dest="since_days")
    p.add_argument("--max-files", type=int, default=200, dest="max_files")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("replay", help="re-run suggest() over a labelled corpus jsonl "
                                      "({prompt, expect?, expect_any?, expect_none?, context?}); "
                                      "--json adds violations, exit 1 on active violations")
    p.add_argument("corpus")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("doctor", help="validate routes, index and LSP binaries")
    p.add_argument("--rebuild", action="store_true", help="force an index rebuild")
    args = parser.parse_args(argv)
    if args.cmd is None:
        parser.print_help(sys.stderr)
        return 2
    if args.cmd == "hook":
        kind = {"prompt": "prompt", "pretool": "pretool", "posttool": "posttool"}.get(args.kind, "session")
        return run_hook(kind, sys.stdin)
    return {"match": cmd_match, "map": cmd_map, "unrouted": cmd_unrouted, "audit": cmd_audit,
            "replay": cmd_replay, "doctor": cmd_doctor, "reindex": cmd_reindex}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
