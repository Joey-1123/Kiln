"""Streaming serving probe for Kiln (from LOWEND_SETUP.md section 4).

Usage: .venv/bin/python evidence-lowend/stream_eval.py <server_pid>
Measures TTFT, decode tokens/s, chunk count and peak RSS (server + children).
"""

import json
import sys
import time
import urllib.request

from psutil import Process

pid = int(sys.argv[1])
base = "http://127.0.0.1:8000"
body = json.dumps({
    "messages": [{"role": "user", "content": "Explain what a mixture of experts is in one sentence."}],
    "max_tokens": 24,
    "temperature": 0.0,
    "stream": True,
}).encode()
req = urllib.request.Request(
    base + "/v1/chat/completions",
    data=body,
    headers={"Content-Type": "application/json"},
)

t0 = time.perf_counter()
first = None
chunks = []
errors = []
peak = 0
proc = Process(pid)

with urllib.request.urlopen(req, timeout=300) as r:
    event = None
    for raw in r:
        line = raw.decode().strip()
        if line.startswith("event:"):
            event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        current_event, event = event, None
        if current_event == "ping":
            continue  # Kiln 15s SSE keepalive, not a model chunk
        if data == "[DONE]":
            break
        payload = json.loads(data)
        if "choices" not in payload:
            errors.append(payload)
            continue
        delta = payload["choices"][0]["delta"].get("content") or ""
        if delta:
            if first is None:
                first = time.perf_counter()
            chunks.append(delta)
        peak = max(
            peak,
            proc.memory_info().rss
            + sum(c.memory_info().rss for c in proc.children(recursive=True)),
        )

t1 = time.perf_counter()
print(json.dumps({
    "ttft_ms": round((first - t0) * 1000, 1) if first else None,
    "tok_s": round(len(chunks) / (t1 - first), 2) if first else 0.0,
    "chunks": len(chunks),
    "peak_ram_gib": round(peak / 2**30, 3),
    "total_s": round(t1 - t0, 3),
    "errors": errors,
}))
