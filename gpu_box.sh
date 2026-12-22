#!/usr/bin/env bash
# Sets up a RENTED Linux GPU machine as Alfred's brain. Never run it at home.
# From this PC (see HYBRID.md):
#     ssh root@<ip> -p <port> "bash -s" < gpu_box.sh
#
# Ollama listens on the rented machine's own loopback only: nobody on the
# internet can use it, and Alfred reaches it through SSH. Safe to run again.
set -euo pipefail

MODEL="${MODEL:-llama3.3:70b-instruct-q4_K_S}"
CODE_MODEL="${CODE_MODEL:-}"   # optional second model to try for code
NUM_CTX="${NUM_CTX:-16384}"
NEED_GB="${NEED_GB:-50}"

nvidia-smi --query-gpu=name,memory.total --format=csv,noheader

# RunPod keeps /workspace when a pod is stopped; the rest is wiped.
if [ -d /workspace ]; then STORE=/workspace/ollama; else STORE="$HOME/ollama-models"; fi
mkdir -p "$STORE"
FREE_GB=$(df -BG --output=avail "$STORE" | tail -1 | tr -dc 0-9)
if [ "$FREE_GB" -lt "$NEED_GB" ] && [ -z "$(ls -A "$STORE")" ]; then
    echo "Only ${FREE_GB} GB free at $STORE; the model needs ${NEED_GB}. Rent it with a bigger disk." >&2
    exit 1
fi

if ! command -v ollama >/dev/null; then
    (apt-get update && apt-get install -y curl lshw zstd) </dev/null >/dev/null
    curl -fsSL https://ollama.com/install.sh | sh
fi

export OLLAMA_HOST=127.0.0.1:11434 OLLAMA_MODELS="$STORE"
if ! curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    # One model, one conversation, compact context: all 48 GB for one Alfred.
    OLLAMA_FLASH_ATTENTION=1 OLLAMA_KV_CACHE_TYPE=q8_0 OLLAMA_NUM_PARALLEL=1 \
    OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_KEEP_ALIVE=-1 \
        setsid nohup ollama serve >"$HOME/ollama.log" 2>&1 </dev/null &
    for _ in $(seq 60); do
        curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
        sleep 1
    done
fi
curl -fsS http://127.0.0.1:11434/api/tags >/dev/null || { tail -20 "$HOME/ollama.log" >&2; exit 1; }

ollama pull "$MODEL" </dev/null
[ -z "$CODE_MODEL" ] || ollama pull "$CODE_MODEL" </dev/null
echo "Loading it onto the GPU..."
curl -fsS http://127.0.0.1:11434/api/generate -d \
    "{\"model\":\"$MODEL\",\"prompt\":\"Hello\",\"stream\":false,\"keep_alive\":-1,\"options\":{\"num_ctx\":$NUM_CTX,\"num_predict\":1}}" >/dev/null
ollama ps
nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader
echo "Ready. PROCESSOR above should say 100% GPU."
