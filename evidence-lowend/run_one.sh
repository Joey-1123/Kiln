#!/usr/bin/env bash
# Run both Kiln-native benchmarks for one model.
# usage: bash evidence-lowend/run_one.sh <name> <model_path>
set -u
# Low-end CPUs need a longer per-request deadline than the 60s production default.
export KILN_GENERATION_TIMEOUT="${KILN_GENERATION_TIMEOUT:-600}"
NAME="$1"
MODEL="$2"
E=evidence-lowend
LOG="$E/run_$NAME.log"

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$LOG"; }

log "=== START $NAME model=$MODEL ==="

# --- Kiln non-streamed benchmark (tok/s, RSS) ---
log "--- kiln benchmark ---"
.venv/bin/kiln benchmark \
  --model "$MODEL" --backend cpu --requests 2 --max-tokens 16 --ctx 512 \
  --n-threads 2 --n-batch 128 --kv-quant q8_0 --low-ram \
  --json "$E/bench_$NAME.json" >> "$LOG" 2>&1
log "BENCH_EXIT=$?"

# --- Kiln streaming probe (TTFT, decode tok/s, peak RAM) ---
log "--- kiln serve + stream_eval ---"
.venv/bin/kiln serve --model "$MODEL" --backend cpu --port 8000 \
  --n-threads 2 --ctx 512 --low-ram > "$E/serve_$NAME.log" 2>&1 &
PID=$!
log "server_pid=$PID"

READY=0
for _ in $(seq 1 90); do
  if curl -sf --max-time 2 http://127.0.0.1:8000/health >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 2
done
log "health_ready=$READY"

if [ "$READY" -eq 1 ]; then
  curl -s --max-time 300 -X POST http://127.0.0.1:8000/v1/load \
    -H 'Content-Type: application/json' \
    -d "{\"model_path\":\"$MODEL\",\"backend\":\"cpu\",\"n_ctx\":512,\"n_threads\":2,\"n_batch\":128,\"kv_cache_quant\":\"q8_0\",\"use_mmap\":true,\"use_mlock\":false,\"low_ram\":true,\"quantization\":\"none\"}" \
    >> "$LOG" 2>&1
  log "LOAD_DONE"
  .venv/bin/python "$E/stream_eval.py" "$PID" > "$E/stream_$NAME.json" 2>> "$LOG"
  log "STREAM_EXIT=$? result=$(cat "$E/stream_$NAME.json")"
else
  log "STREAM_SKIPPED: server did not become healthy"
fi

kill "$PID" >/dev/null 2>&1 || true
wait "$PID" 2>/dev/null || true
log "=== END $NAME ==="
