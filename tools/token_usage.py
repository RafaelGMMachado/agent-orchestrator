"""Uso de tokens do Claude Code por modelo, pasta/tarefa, sessão e ferramenta (lê ~/.claude/projects/*.jsonl).
Uso: venv/Scripts/python.exe tools/token_usage.py [horas=24]. Pesos aproximados (input Sonnet = 1)."""
import json, os, sys, glob, collections, datetime as dt
root = os.path.expanduser("~/.claude/projects")
hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24
cut = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
# pesos aproximados relativos (input Sonnet = 1)
W = {"opus": (5/3, 25/3), "sonnet": (1, 5), "haiku": (1/3, 5/3)}
def fam(m):
    for k in W:
        if k in (m or ""): return k
    return "sonnet"
def wcost(m, u):
    i, o = W[fam(m)]
    cc = u.get("cache_creation", {}) or {}
    c1h = cc.get("ephemeral_1h_input_tokens", 0); c5 = cc.get("ephemeral_5m_input_tokens", 0)
    if not cc: c5 = u.get("cache_creation_input_tokens", 0)
    return i*(u.get("input_tokens",0) + 2*c1h + 1.25*c5 + 0.1*u.get("cache_read_input_tokens",0)) + o*u.get("output_tokens",0)
byproj = collections.defaultdict(lambda: collections.Counter())
bymodel = collections.defaultdict(lambda: collections.Counter())
bysess = collections.defaultdict(lambda: collections.Counter())
tools = collections.Counter(); toolsN = collections.Counter()
for f in glob.glob(os.path.join(root, "*", "**", "*.jsonl"), recursive=True):
    if dt.datetime.fromtimestamp(os.path.getmtime(f), dt.timezone.utc) < cut: continue
    proj = os.path.relpath(f, root).split(os.sep)[0]
    seen = {}; tu = {}
    for line in open(f, encoding="utf-8", errors="ignore"):
        try: r = json.loads(line)
        except: continue
        ts = r.get("timestamp")
        if not ts: continue
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        msg = r.get("message") or {}
        if r.get("type") == "assistant" and isinstance(msg, dict):
            for c in msg.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    inp = c.get("input", {})
                    tu[c["id"]] = c["name"] + (":" + str(inp.get("command",""))[:40] if c["name"] in ("Bash","PowerShell") else "")
            if t >= cut and msg.get("usage") and msg.get("id"):
                seen[msg["id"]] = (msg.get("model"), msg["usage"])
        elif r.get("type") == "user" and t >= cut and isinstance(msg.get("content"), list):
            for c in msg["content"]:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    n = len(json.dumps(c.get("content", "")))
                    name = tu.get(c.get("tool_use_id"), "?")
                    key = name.split(":")[0] if not name.startswith(("Bash","PowerShell")) else name
                    tools[key] += n; toolsN[key] += 1
    sess = os.path.basename(f)[:8]
    for m, u in seen.values():
        w = wcost(m, u)
        for C in (byproj[proj], bymodel[fam(m)], bysess[(proj, sess, fam(m))]):
            C["calls"] += 1; C["w"] += w; C["out"] += u.get("output_tokens",0)
            C["cread"] += u.get("cache_read_input_tokens",0); C["cwrite"] += u.get("cache_creation_input_tokens",0)
            C["in"] += u.get("input_tokens",0)
tot = sum(c["w"] for c in bymodel.values()) or 1
def show(title, d, n=15, keyf=str):
    print(f"\n== {title}")
    for k, c in sorted(d.items(), key=lambda kv: -kv[1]["w"])[:n]:
        print(f"{100*c['w']/tot:5.1f}%  calls={c['calls']:4d} out={c['out']/1e3:7.1f}k cread={c['cread']/1e6:7.2f}M cwrite={c['cwrite']/1e6:6.2f}M  {keyf(k)}")
print(f"janela: últimas {hours}h")
show("por modelo", bymodel)
show("por pasta/tarefa", byproj, 20, lambda k: k[:90])
show("por sessão", bysess, 15, lambda k: f"{k[2]:6s} {k[1]} {k[0][-60:]}")
print("\n== saídas de ferramenta (caracteres que entram no contexto)")
for k, n in tools.most_common(20): print(f"{n/1e3:8.0f}k chars  x{toolsN[k]:4d}  {k}")
