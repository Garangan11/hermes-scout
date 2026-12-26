#!/usr/bin/env python3
"""Hermes Scout: a small tool-calling agent traced with Sentry Agent Tracing.

Stdlib only. Model calls go to the same free providers our Hermes Agent uses
on this box (OpenRouter free model first, Malibu fallback). Keys are read from
/root/.hermes/.env on Altare and never printed.

Modes:
  --mode buggy   re-reads the same report in full on every step (the bug)
  --mode fixed   caches tool results and truncates report text (the fix)

Spans follow Sentry manual Agent Tracing conventions:
  invoke_agent Hermes Scout        gen_ai.invoke_agent
  chat <model>                     gen_ai.chat
  execute_tool <tool>              gen_ai.execute_tool
If sentry_sdk is installed and SENTRY_DSN is set, spans are sent to Sentry.
Either way the span tree is mirrored to traces/trace-<mode>.json.
"""
import argparse, json, os, time, urllib.request, urllib.error, uuid

AGENT = "Hermes Scout"
OUTBOX = "/root/agent-bridge/outbox"
# buggy: the slug Hermes was configured with; it now 404s ("unavailable for free")
# fixed: a live free slug, Malibu kept as fallback
PROVIDERS = {
    "buggy": [
        ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
         "upstage/solar-mini-4-5:free"),
        ("malibu", "https://api.malibu.tech/v1", "MALIBU_API_KEY",
         "glm-5.3-flash-uncensored"),
        ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
         "liquid/lfm-3-1.7b:free"),
    ],
    "fixed": [
        ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
         "liquid/lfm-3-1.7b:free"),
        ("malibu", "https://api.malibu.tech/v1", "MALIBU_API_KEY",
         "glm-5.3-flash-uncensored"),
    ],
}
MODE = "fixed"

def load_env(path="/root/.hermes/.env"):
    env = {}
    try:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env

ENV = load_env()
SPANS = []
TRACE_ID = uuid.uuid4().hex
CONV = None

try:
    import sentry_sdk
    if os.environ.get("SENTRY_DSN"):
        sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=1.0,
                        data_collection={"gen_ai": {"inputs": True, "outputs": True}})
        HAVE_SENTRY = True
    else:
        HAVE_SENTRY = False
except ImportError:
    sentry_sdk = None
    HAVE_SENTRY = False

class Span:
    def __init__(self, name, op, attrs=None, parent=None):
        self.name, self.op, self.parent = name, op, parent
        self.span_id = uuid.uuid4().hex[:16]
        self.attrs = dict(attrs or {})
        self.attrs.update({"sentry.op": op,
                           "gen_ai.operation.name": op.split(".", 1)[1],
                           "gen_ai.agent.name": AGENT,
                           "gen_ai.conversation.id": CONV})
        self.start = time.time()
        self.status = "ok"
        self._sdk = None
    def __enter__(self):
        if HAVE_SENTRY:
            self._sdk = sentry_sdk.start_span(name=self.name, attributes=self.attrs)
            self._sdk.__enter__()
        return self
    def set(self, k, v):
        self.attrs[k] = v
        if self._sdk:
            self._sdk.set_attribute(k, v)
    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.status = "error"
            self.set("error.type", exc_type.__name__)
        self.end = time.time()
        SPANS.append({
            "name": self.name, "op": self.op, "span_id": self.span_id,
            "parent_span_id": self.parent.span_id if self.parent else None,
            "trace_id": TRACE_ID, "status": self.status,
            "start_timestamp": self.start, "end_timestamp": self.end,
            "duration_s": round(self.end - self.start, 3),
            "attributes": {k: (v if not isinstance(v, str) or len(v) < 2000
                               else v[:2000] + "...[truncated in mirror]")
                           for k, v in self.attrs.items()},
        })
        if self._sdk:
            self._sdk.__exit__(exc_type, exc, tb)
        return False

# ---- tools (real, read-only) ----
def tool_list_reports():
    names = sorted(f for f in os.listdir(OUTBOX) if f.endswith(".md"))
    return {"reports": names[:20], "count": len(names)}

def tool_read_report(name, max_chars):
    path = os.path.join(OUTBOX, os.path.basename(name))
    text = open(path, errors="replace").read()
    return {"name": name, "chars_total": len(text),
            "text": text[:max_chars], "truncated": len(text) > max_chars}

TOOLS = {"list_reports": tool_list_reports, "read_report": tool_read_report}

# ---- model call with provider fallback (the real Hermes pain point) ----
PROVIDER_ERRORS = []

def chat(parent, messages):
    last_err = None
    for attempt in range(3):
        for prov, base, key_env, model in PROVIDERS[MODE]:
            key = ENV.get(key_env) or os.environ.get(key_env)
            if not key:
                continue
            with Span(f"chat {model}", "gen_ai.chat",
                      {"gen_ai.provider.name": prov, "gen_ai.request.model": model,
                       "gen_ai.input.messages": json.dumps(
                           [{"role": m["role"], "parts": [{"type": "text", "content": m["content"][:1500]}]}
                            for m in messages])}, parent) as sp:
                body = json.dumps({"model": model, "messages": messages,
                                   "max_tokens": 2000, "temperature": 0.2}).encode()
                req = urllib.request.Request(
                    base + "/chat/completions", data=body,
                    headers={"Authorization": f"Bearer {key}",
                             "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=90) as r:
                        data = json.loads(r.read())
                except urllib.error.HTTPError as e:
                    sp.set("error.type", f"HTTP{e.code}")
                    sp.status = "error"
                    last_err = f"{prov} HTTP {e.code}"
                    PROVIDER_ERRORS.append(last_err)
                    continue
                except Exception as e:
                    sp.set("error.type", type(e).__name__)
                    sp.status = "error"
                    last_err = f"{prov} {type(e).__name__}"
                    PROVIDER_ERRORS.append(last_err)
                    continue
                usage = data.get("usage") or {}
                sp.set("gen_ai.response.model", data.get("model", model))
                sp.set("gen_ai.usage.input_tokens", usage.get("prompt_tokens", 0))
                sp.set("gen_ai.usage.output_tokens", usage.get("completion_tokens", 0))
                sp.set("gen_ai.usage.total_tokens", usage.get("total_tokens", 0))
                msg = data["choices"][0]["message"]
                text = msg.get("content") or msg.get("reasoning_content") or ""
                sp.set("gen_ai.output.messages", json.dumps(
                    [{"role": "assistant", "parts": [{"type": "text", "content": text[:1500]}]}]))
                return text, usage, prov, model
        time.sleep(15)
    raise RuntimeError(f"all providers failed: {last_err}")

def run(mode):
    global CONV, MODE
    MODE = mode
    CONV = f"hermes-scout-{mode}-{int(time.time())}"
    cache = {}
    totals = {"chat_calls": 0, "tool_calls": 0, "tool_errors": 0,
              "input_tokens": 0, "output_tokens": 0}
    question = ("Look at the agent reports in the outbox. Pick the most recent "
                "hunt report, read it, and summarize in 3 bullet points: what "
                "was hunted, what was found, and whether anything was submitted.")
    with Span(f"invoke_agent {AGENT}", "gen_ai.invoke_agent",
              {"gen_ai.input.messages": json.dumps(
                  [{"role": "user", "parts": [{"type": "text", "content": question}]}])}) as root:
        plan, usage, prov, model = chat(root, [
            {"role": "system", "content": "You are Hermes Scout, a triage agent. "
             "Reply with only the filename of the report you want to read first, "
             "chosen from the list you will be given next."},
            {"role": "user", "content": question}])
        totals["chat_calls"] += 1
        totals["input_tokens"] += usage.get("prompt_tokens", 0)
        totals["output_tokens"] += usage.get("completion_tokens", 0)

        with Span("execute_tool list_reports", "gen_ai.execute_tool",
                  {"gen_ai.tool.name": "list_reports",
                   "gen_ai.tool.call.arguments": "{}"}, root) as sp:
            listing = tool_list_reports()
            totals["tool_calls"] += 1
            sp.set("gen_ai.tool.call.result", json.dumps(listing)[:1500])

        reports = [r for r in listing["reports"] if "report" in r] or listing["reports"]
        target = reports[-1] if reports else None
        reads = 3 if mode == "buggy" else 1
        max_chars = 12000 if mode == "buggy" else 4000
        context = ""
        for i in range(reads):
            with Span("execute_tool read_report", "gen_ai.execute_tool",
                      {"gen_ai.tool.name": "read_report",
                       "gen_ai.tool.call.arguments": json.dumps(
                           {"name": target, "max_chars": max_chars, "attempt": i + 1})},
                      root) as sp:
                totals["tool_calls"] += 1
                if mode == "fixed" and target in cache:
                    result = cache[target]
                    sp.set("cache.hit", True)
                else:
                    result = tool_read_report(target, max_chars)
                    cache[target] = result
                    sp.set("cache.hit", False)
                sp.set("gen_ai.tool.call.result",
                       json.dumps({k: v for k, v in result.items() if k != "text"}))
                context = result["text"]
            # buggy mode re-sends the full report to the model on every pass
            if mode == "buggy" and i < reads - 1:
                _, usage, _, _ = chat(root, [
                    {"role": "user", "content":
                     f"Report text so far:\n{context}\nReply OK if you have it."}])
                totals["chat_calls"] += 1
                totals["input_tokens"] += usage.get("prompt_tokens", 0)
                totals["output_tokens"] += usage.get("completion_tokens", 0)

        answer, usage, prov, model = chat(root, [
            {"role": "system", "content": "Summarize agent hunt reports honestly. "
             "If nothing was found or submitted, say so plainly."},
            {"role": "user", "content": f"{question}\n\nReport {target}:\n{context}"}])
        totals["chat_calls"] += 1
        totals["input_tokens"] += usage.get("prompt_tokens", 0)
        totals["output_tokens"] += usage.get("completion_tokens", 0)
        for k, v in totals.items():
            root.set(f"agent.{k}", v)
        root.set("agent.provider_errors", json.dumps(PROVIDER_ERRORS))
        root.set("gen_ai.usage.input_tokens", totals["input_tokens"])
        root.set("gen_ai.usage.output_tokens", totals["output_tokens"])
        root.set("gen_ai.output.messages", json.dumps(
            [{"role": "assistant", "parts": [{"type": "text", "content": answer[:1500]}]}]))
    if HAVE_SENTRY:
        sentry_sdk.flush(timeout=10)
    out = {"mode": mode, "conversation_id": CONV, "trace_id": TRACE_ID,
           "provider": prov, "model": model, "totals": totals,
           "answer": answer, "spans": SPANS}
    os.makedirs("traces", exist_ok=True)
    with open(f"traces/trace-{mode}.json", "w") as f:
        json.dump(out, f, indent=1)
    print(json.dumps({k: out[k] for k in
                      ("mode", "conversation_id", "provider", "model", "totals")}, indent=1))
    print("ANSWER:\n" + answer)

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["buggy", "fixed"], required=True)
    run(ap.parse_args().mode)
