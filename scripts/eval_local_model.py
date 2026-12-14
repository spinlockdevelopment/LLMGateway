"""Small objective eval against a llama-server OpenAI endpoint.

Usage: python3 -I evalmodel.py <base_url> <label> <out.json> [sampling-json]
Each task is scored by a script, not by judgment. Timings come from
llama-server's `timings` field.
"""
import json, re, subprocess, sys, tempfile, time, urllib.request, random

BASE, LABEL, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
SAMPLING = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}


def chat(messages, max_tokens=16384, **extra):
    body = {"messages": messages, "max_tokens": max_tokens, "stream": False, **SAMPLING, **extra}
    req = urllib.request.Request(BASE + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"content-type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=3600) as r:
        d = json.load(r)
    d["_wall"] = time.time() - t
    return d


def code_block(text):
    m = re.findall(r"```(?:python)?\n(.*?)```", text, re.S)
    return m[-1] if m else text


def run_py(src, tests):
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(src + "\n\n" + tests + "\nprint('ALLPASS')\n")
    try:
        p = subprocess.run([sys.executable, "-I", f.name], capture_output=True, text=True, timeout=60)
        return "ALLPASS" in p.stdout, (p.stderr or p.stdout)[-300:]
    except subprocess.TimeoutExpired:
        return False, "timeout"


CODE = [
    ("lru", "Write a Python class LRUCache(capacity) with get(key) -> value or -1 and put(key, value), both O(1), without functools or OrderedDict. Return only one python code block.",
     "c=LRUCache(2);c.put(1,1);c.put(2,2);assert c.get(1)==1;c.put(3,3);assert c.get(2)==-1;c.put(4,4);assert c.get(1)==-1;assert c.get(3)==3;assert c.get(4)==4\nc=LRUCache(1);c.put(1,1);c.put(1,5);assert c.get(1)==5"),
    ("intervals", "Write a Python function merge_intervals(xs: list[list[int]]) -> list[list[int]] that merges overlapping or touching closed intervals and returns them sorted. Return only one python code block.",
     "assert merge_intervals([[1,3],[2,6],[8,10],[15,18]])==[[1,6],[8,10],[15,18]]\nassert merge_intervals([[1,4],[4,5]])==[[1,5]]\nassert merge_intervals([])==[]\nassert merge_intervals([[5,6],[1,2]])==[[1,2],[5,6]]\nassert merge_intervals([[1,10],[2,3]])==[[1,10]]"),
    ("calc", "Write a Python function evaluate(expr: str) -> float that evaluates arithmetic with + - * /, parentheses, unary minus and decimal numbers, with correct precedence, without eval/exec/ast. Return only one python code block.",
     "assert evaluate('1 + 2 * 3')==7\nassert evaluate('(1+2)*3')==9\nassert evaluate('-3 + -(-2)')==-1\nassert abs(evaluate('10 / 4 - 0.5')-2.0)<1e-9\nassert evaluate('2*(3+(4-1))*-1')==-12\nassert evaluate('8/2/2')==2"),
]
MATH = [
    ("primes", "How many positive integers n <= 1000 are there such that n and n+2 are both prime? End your answer with: ANSWER: <integer>", "35"),
    ("clock", "A train leaves at 9:47 and the trip takes 3 hours 38 minutes, but the clock is set 13 minutes fast. What is the true arrival time in 24h HH:MM, if the departure time shown was read on that fast clock? End your answer with: ANSWER: HH:MM", "13:12"),
]
TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city",
          "parameters": {"type": "object", "properties": {"city": {"type": "string"}, "unit": {"type": "string", "enum": ["c", "f"]}},
                         "required": ["city", "unit"]}}}]


def timing(d):
    t = d.get("timings", {})
    return {"prompt_n": t.get("prompt_n"), "pp_tps": round(t.get("prompt_per_second", 0), 1),
            "gen_n": t.get("predicted_n"), "tg_tps": round(t.get("predicted_per_second", 0), 1),
            "wall_s": round(d["_wall"], 1), "finish": d["choices"][0].get("finish_reason")}


res = {"label": LABEL, "tasks": []}
def rec(name, ok, d, note=""):
    r = {"task": name, "ok": ok, **timing(d), "note": note}
    print(json.dumps(r), flush=True)
    m = d["choices"][0]["message"]; r["text"] = m.get("content"); r["reasoning_len"] = len(m.get("reasoning_content") or "")
    res["tasks"].append(r)

for name, prompt, tests in CODE:
    d = chat([{"role": "user", "content": prompt}])
    ok, err = run_py(code_block(d["choices"][0]["message"]["content"] or ""), tests)
    rec("code:" + name, ok, d, "" if ok else err)

for name, prompt, want in MATH:
    d = chat([{"role": "user", "content": prompt}])
    got = re.findall(r"ANSWER:\s*\**\s*([0-9:]+)", d["choices"][0]["message"]["content"] or "")
    rec("math:" + name, bool(got) and got[-1] == want, d, f"got={got[-1:] } want={want}")

d = chat([{"role": "user", "content": "What's the weather in Lyon right now, in celsius?"}], tools=TOOLS)
tc = (d["choices"][0]["message"].get("tool_calls") or [{}])[0].get("function", {})
args = json.loads(tc.get("arguments") or "{}") if tc else {}
rec("tool:call", tc.get("name") == "get_weather" and "lyon" in str(args.get("city", "")).lower() and args.get("unit") == "c", d, json.dumps(tc)[:120])

d = chat([{"role": "user", "content": "Write a complete single-file Python module (at least 300 lines) implementing a tokenizer, recursive-descent parser and tree-walking interpreter for a tiny language with integers, let-bindings, if/else, while loops, functions and print. Return only one python code block."}])
body = code_block(d["choices"][0]["message"]["content"] or "")
comp = subprocess.run([sys.executable, "-I", "-c", "import ast,sys;ast.parse(sys.stdin.read())"], input=body, capture_output=True, text=True)
rec("long:write", len(body) >= 10000 and comp.returncode == 0, d, f"chars={len(body)} parses={comp.returncode == 0}")

random.seed(7)
words = "alpha beta gamma delta river stone cloud maple ember quartz harbor lantern".split()
filler = [" ".join(random.choice(words) for _ in range(12)) + "." for _ in range(5200)]
filler.insert(3700, "The vault access code for project Heron is 58213.")
d = chat([{"role": "user", "content": "\n".join(filler) + "\n\nWhat is the vault access code for project Heron? Reply with the number only."}], max_tokens=4096)
rec("ctx:needle", "58213" in (d["choices"][0]["message"]["content"] or ""), d)

res["score"] = f"{sum(t['ok'] for t in res['tasks'])}/{len(res['tasks'])}"
json.dump(res, open(OUT, "w"), indent=1)  # includes response text; print(LABEL, res["score"])
