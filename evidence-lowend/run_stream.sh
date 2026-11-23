#!/usr/bin/env bash
# Streaming-only Kiln probe: bash evidence-lowend/run_stream.sh <name> <model_path>
set -u
export KILN_GENERATION_TIMEOUT="${KILN_GENERATION_TIMEOUT:-600}"
NAME="$1"
MODEL="$2"
E=evidence-lowend
LOG="$E/streamrun_$NAME.log"

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$LOG"; }

.venv/bin/kiln serve --model "$MODEL" --backend cpu --port 8000 \
  --n-threads 2 --ctx 512 --low-ram > "$E/serve_$NAME.log" 2>&1 &
PID=$!
log "server_pid=$PID"
READY=0
for _ in $(seq 1 90); do
  if curl -sf --max-time 2 http://127.0.0.1:8000/health >/dev/null 2>&1; then READY=1; break; fi
  sleep 2
done
log "health_ready=$READY"
if [ "$READY" -eq 1 ]; then
  curl -s --max-time 300 -X POST http://127.0.0.1:8000/v1/load \
    -H 'Content-Type: application/json' \
    -d "{\"model_path\":\"$MODEL\",\"backend\":\"cpu\",\"n_ctx\":512,\"n_threads\":2,\"n_batch\":128,\"kv_cache_quant\":\"q8_0\",\"use_mmap\":true,\"use_mlock\":false,\"low_ram\":true,\"quantization\":\"none\"}" \
    >> "$LOG" 2>&1
  .venv/bin/python "$E/stream_eval.py" "$PID" > "$E/stream_$NAME.json" 2>> "$LOG"
  log "STREAM_EXIT=$? result=$(cat "$E/stream_$NAME.json")"
else
  log "STREAM_SKIPPED"
fi
kill "$PID" >/dev/null 2>&1 || true
wait "$PID" 2>/dev/null || true
