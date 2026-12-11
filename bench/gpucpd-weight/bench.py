#!/usr/bin/env python3
# TTFT/TPOT benchmark client for vLLM OpenAI /v1/completions (streaming).
# Drives one or more targets closed-loop at fixed concurrency; forces exactly
# max_tokens via ignore_eos so per-request work is uniform. Reports, per target:
# TTFT (median/p90, ms), TPOT (median, ms/token), and output throughput (tok/s).
import asyncio, aiohttp, time, argparse, statistics, json, sys, random

BASE_PROMPT = ("You are a helpful assistant. Write a long, detailed technical essay "
               "about distributed systems, GPUs, scheduling, and memory. Begin now: ")
PROMPT = BASE_PROMPT  # overridden in main() by --prompt-repeat
UNIQUE = False        # overridden in main() by --unique (defeats vLLM prefix cache)

def make_prompt():
    if not UNIQUE:
        return PROMPT
    # Unique random token sequence at the very FRONT breaks the KV prefix cache
    # for the whole prompt, so every request does a full (real) prefill.
    head = " ".join(str(random.randint(0, 2**31)) for _ in range(24))
    return head + " " + PROMPT

async def one_request(session, base, max_tokens):
    payload = {"model": "qwen15", "prompt": make_prompt(), "max_tokens": max_tokens,
               "temperature": 0.0, "stream": True, "ignore_eos": True}
    t0 = time.perf_counter(); ttft = None; last = None; n = 0
    try:
        async with session.post(base + "/v1/completions", json=payload,
                                timeout=aiohttp.ClientTimeout(total=120)) as r:
            async for raw in r.content:
                raw = raw.strip()
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data == b"[DONE]":
                    break
                now = time.perf_counter()
                if ttft is None:
                    ttft = now - t0
                last = now; n += 1
    except Exception as e:
        return None
    if ttft is None or n < 2:
        return None
    tpot = (last - (t0 + ttft)) / (n - 1)
    return {"t0": t0, "ttft": ttft, "tpot": tpot, "ntok": n}

async def worker(base, max_tokens, stop, out):
    async with aiohttp.ClientSession() as s:
        while time.perf_counter() < stop:
            r = await one_request(s, base, max_tokens)
            if r:
                out.append(r)

async def run_target(name, base, conc, max_tokens, stop, bucket):
    outs = [[] for _ in range(conc)]
    await asyncio.gather(*[worker(base, max_tokens, stop, outs[i]) for i in range(conc)])
    bucket[name] = [r for o in outs for r in o]

def pct(xs, p):
    if not xs: return float("nan")
    xs = sorted(xs); k = min(len(xs) - 1, int(p / 100 * len(xs)))
    return xs[k]

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", action="append", default=[], help="name=url")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--duration", type=float, default=30)
    ap.add_argument("--warmup", type=float, default=5)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--prompt-repeat", type=int, default=1, help="repeat base prompt N times (long-prompt / prefill-heavy mode)")
    ap.add_argument("--unique", action="store_true", help="unique random prefix per request (defeats prefix cache -> real prefill each time)")
    ap.add_argument("--label", default="")
    a = ap.parse_args()
    global PROMPT, UNIQUE
    PROMPT = BASE_PROMPT * a.prompt_repeat
    UNIQUE = a.unique
    targets = dict(t.split("=", 1) for t in a.target)
    t_start = time.perf_counter()
    stop = t_start + a.warmup + a.duration
    measure_from = t_start + a.warmup
    bucket = {}
    await asyncio.gather(*[run_target(n, u, a.concurrency, a.max_tokens, stop, bucket)
                           for n, u in targets.items()])
    print(f"\n===== RESULTS {a.label} (conc={a.concurrency}/target, "
          f"measure {a.duration}s after {a.warmup}s warmup, max_tokens={a.max_tokens}) =====")
    summary = {}
    for name, rs in bucket.items():
        rs = [r for r in rs if r["t0"] >= measure_from]
        if not rs:
            print(f"  {name}: NO completed requests"); continue
        ttfts = [r["ttft"] * 1000 for r in rs]
        tpots = [r["tpot"] * 1000 for r in rs]
        toks = sum(r["ntok"] for r in rs)
        thru = toks / a.duration
        row = {"reqs": len(rs),
               "ttft_ms_median": round(statistics.median(ttfts), 1),
               "ttft_ms_p90": round(pct(ttfts, 90), 1),
               "tpot_ms_median": round(statistics.median(tpots), 2),
               "tpot_ms_p90": round(pct(tpots, 90), 2),
               "out_tok_per_s": round(thru, 1)}
        summary[name] = row
        print(f"  {name:6} reqs={row['reqs']:4} "
              f"TTFT md={row['ttft_ms_median']:7}ms p90={row['ttft_ms_p90']:7}ms  "
              f"TPOT md={row['tpot_ms_median']:6}ms p90={row['tpot_ms_p90']:6}ms  "
              f"throughput={row['out_tok_per_s']:7} tok/s")
    if len(summary) == 2:
        (n1, r1), (n2, r2) = summary.items()
        if r2["out_tok_per_s"]:
            print(f"  --> throughput ratio {n1}:{n2} = "
                  f"{r1['out_tok_per_s']/r2['out_tok_per_s']:.2f} : 1   "
                  f"(TPOT ratio {n2}/{n1} = {r2['tpot_ms_median']/r1['tpot_ms_median']:.2f})")
    print("JSON " + json.dumps(summary))

if __name__ == "__main__":
    asyncio.run(main())
