"""Talks to llama-server and timestamps every token as it streams in.

Test (with llama-server running):  python3 -m dut.llm_client "What is a heat sink?"
"""
import json
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8080/v1/chat/completions"


def ask(prompt, n_predict=64, seed=42, url=URL, timeout=300, on_token=None):
    """Send one prompt. Returns a dict with timestamps (time.monotonic_ns).
    on_token(t_ns, text) is called as each piece of text arrives (for the live dashboard)."""
    body = {
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": n_predict,
        "temperature": 0,
        "seed": seed,
        "cache_prompt": False,   # every run must pay the full prefill
        "stream": True,
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    tokens, timings, finish = [], None, None
    t_send = time.monotonic_ns()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            t = time.monotonic_ns()
            obj = json.loads(data)
            if obj.get("timings"):
                timings = obj["timings"]
            choices = obj.get("choices") or []
            if choices:
                text = (choices[0].get("delta") or {}).get("content")
                if text:
                    tokens.append((t, text))
                    if on_token:
                        on_token(t, text)
                if choices[0].get("finish_reason"):
                    finish = choices[0]["finish_reason"]
    t_end = time.monotonic_ns()
    return {
        "t_send": t_send,
        "t_first": tokens[0][0] if tokens else t_end,
        "t_last": tokens[-1][0] if tokens else t_end,
        "t_end": t_end,
        "tokens": tokens,
        "text": "".join(t for _, t in tokens),
        "timings": timings or {},
        "finish": finish,
    }


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "What is a heat sink? Answer in two short sentences, plain text."
    r = ask(q)
    print(r["text"])
    print(f"\nfinish={r['finish']}  chunks={len(r['tokens'])}  "
          f"first token after {(r['t_first'] - r['t_send']) / 1e6:.0f} ms  "
          f"decode {(r['t_last'] - r['t_first']) / 1e6:.0f} ms")
    print("server timings:", {k: r["timings"].get(k) for k in
                              ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms")})
