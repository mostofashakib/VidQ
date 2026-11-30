#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="${ROOT_DIR}/backend"
FRONTEND_DIR="${ROOT_DIR}/frontend"
AGENT_BROWSER_VERSION="0.34.0"
AGENT_BROWSER_INSTALL_PREFIX="${AGENT_BROWSER_INSTALL_PREFIX:-$HOME/.local}"

export PATH="${BACKEND_DIR}/.venv/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export UV_CACHE_DIR="${UV_CACHE_DIR:-${ROOT_DIR}/.uv-cache}"

log() {
    echo "==> $1"
}

ensure_command() {
    local name="$1"
    local install_hint="$2"
    if ! command -v "$name" >/dev/null 2>&1; then
        echo "Missing required command: $name" >&2
        echo "$install_hint" >&2
        exit 1
    fi
}

install_system_package() {
    local command_name="$1"
    local package_name="$2"
    local install_hint="$3"

    if command -v "$command_name" >/dev/null 2>&1; then
        return
    fi

    if [ "${SKIP_SYSTEM_DEPS:-0}" = "1" ]; then
        echo "Missing required command: $command_name" >&2
        echo "$install_hint" >&2
        exit 1
    fi

    if command -v brew >/dev/null 2>&1; then
        log "Installing ${package_name} with Homebrew"
        brew install "$package_name"
    elif command -v apt-get >/dev/null 2>&1; then
        log "Installing ${package_name} with apt"
        sudo apt-get update
        sudo apt-get install -y "$package_name"
    elif command -v dnf >/dev/null 2>&1; then
        log "Installing ${package_name} with dnf"
        sudo dnf install -y "$package_name"
    elif command -v yum >/dev/null 2>&1; then
        log "Installing ${package_name} with yum"
        sudo yum install -y "$package_name"
    else
        echo "Missing required command: $command_name" >&2
        echo "$install_hint" >&2
        exit 1
    fi
}

install_node_runtime() {
    if command -v node >/dev/null 2>&1; then
        return
    fi

    if [ "${SKIP_SYSTEM_DEPS:-0}" = "1" ]; then
        echo "Missing required command: node" >&2
        echo "Install Node.js 18+ from https://nodejs.org/." >&2
        exit 1
    fi

    if command -v brew >/dev/null 2>&1; then
        log "Installing Node.js with Homebrew"
        brew install node
    elif command -v apt-get >/dev/null 2>&1; then
        log "Installing Node.js and npm with apt"
        sudo apt-get update
        sudo apt-get install -y nodejs npm
    elif command -v dnf >/dev/null 2>&1; then
        log "Installing Node.js and npm with dnf"
        sudo dnf install -y nodejs npm
    elif command -v yum >/dev/null 2>&1; then
        log "Installing Node.js and npm with yum"
        sudo yum install -y nodejs npm
    else
        echo "Missing required command: node" >&2
        echo "Install Node.js 18+ from https://nodejs.org/." >&2
        exit 1
    fi
}

version_major() {
    local version="$1"
    echo "$version" | sed -E 's/^v?([0-9]+).*/\1/'
}

python_version_ok() {
    python3 - <<'PY'
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY
}

node_version_ok() {
    local major
    local required_major="18"
    if [ "${SKIP_AGENT_BROWSER:-0}" != "1" ]; then
        required_major="24"
    fi
    major="$(version_major "$(node --version)")"
    [ "$major" -ge "$required_major" ]
}

install_agent_browser() {
    local installed_version=""

    if command -v agent-browser >/dev/null 2>&1; then
        installed_version="$(agent-browser --version 2>/dev/null | sed -E 's/[^0-9]*([0-9]+\.[0-9]+\.[0-9]+).*/\1/' || true)"
    fi

    if [ "$installed_version" != "$AGENT_BROWSER_VERSION" ] || [ "${FORCE_INSTALL:-0}" = "1" ]; then
        log "Installing agent-browser ${AGENT_BROWSER_VERSION}"
        npm install --global --prefix "$AGENT_BROWSER_INSTALL_PREFIX" "agent-browser@${AGENT_BROWSER_VERSION}"
    else
        echo "Found agent-browser ${installed_version}"
    fi

    export PATH="${AGENT_BROWSER_INSTALL_PREFIX}/bin:$PATH"
    ensure_command agent-browser "Install agent-browser with: npm install -g agent-browser@${AGENT_BROWSER_VERSION}"
    log "Installing agent-browser Chrome"
    agent-browser install
}

update_env_value() {
    local key="$1"
    local value="$2"
    local env_file="${BACKEND_DIR}/.env"

    if [ ! -f "$env_file" ]; then
        return
    fi

    if grep -q "^${key}=" "$env_file"; then
        sed -i.bak "s|^${key}=.*|${key}=${value}|" "$env_file"
        rm -f "${env_file}.bak"
    else
        printf '\n%s=%s\n' "$key" "$value" >> "$env_file"
    fi
}

install_real_esrgan_macos() {
    local version="v0.2.5.0"
    local archive_name="realesrgan-ncnn-vulkan-20220424-macos.zip"
    local download_url="https://github.com/xinntao/Real-ESRGAN/releases/download/${version}/${archive_name}"
    local install_root="${REAL_ESRGAN_INSTALL_ROOT:-$HOME/.local/opt/realesrgan-ncnn-vulkan}"
    local bin_dir="${HOME}/.local/bin"
    local tmp_dir
    local extracted_bin

    tmp_dir="$(mktemp -d)"
    cleanup_real_esrgan_tmp() {
        rm -rf "$tmp_dir"
    }
    trap cleanup_real_esrgan_tmp RETURN

    ensure_command curl "Install curl, then rerun ./setup.sh."
    ensure_command unzip "Install unzip, then rerun ./setup.sh."

    log "Downloading Real-ESRGAN ncnn Vulkan ${version}"
    curl -L --fail "$download_url" -o "${tmp_dir}/${archive_name}"

    log "Installing Real-ESRGAN into ${install_root}"
    rm -rf "$install_root"
    mkdir -p "$install_root" "$bin_dir"
    unzip -q "${tmp_dir}/${archive_name}" -d "$tmp_dir/extracted"

    extracted_bin="$(find "$tmp_dir/extracted" -type f -name realesrgan-ncnn-vulkan -print | sed -n '1p')"
    if [ -z "$extracted_bin" ]; then
        echo "Downloaded archive did not contain realesrgan-ncnn-vulkan." >&2
        exit 1
    fi

    cp -R "$(dirname "$extracted_bin")/." "$install_root/"
    chmod +x "${install_root}/realesrgan-ncnn-vulkan"
    ln -sf "${install_root}/realesrgan-ncnn-vulkan" "${bin_dir}/realesrgan-ncnn-vulkan"
    update_env_value "REAL_ESRGAN_BIN" "${install_root}/realesrgan-ncnn-vulkan"

    echo "Installed: ${install_root}/realesrgan-ncnn-vulkan"
    echo "Symlinked: ${bin_dir}/realesrgan-ncnn-vulkan"
}

install_python_realesrgan() {
    local venv_dir="${BACKEND_DIR}/.realesrgan-venv"
    local model_dir="${BACKEND_DIR}/models/realesrgan"
    local model_path="${model_dir}/RealESRGAN_x2plus.pth"
    local model_url="https://huggingface.co/nateraw/real-esrgan/resolve/main/RealESRGAN_x2plus.pth"
    local python_bin="${venv_dir}/bin/python"

    ensure_command curl "Install curl, then rerun ./setup.sh."

    if [ ! -x "$python_bin" ]; then
        log "Creating Python Enhance backend venv"
        if command -v uv >/dev/null 2>&1; then
            uv python install 3.11
            uv venv --python 3.11 "$venv_dir"
        else
            python3 -m venv "$venv_dir"
        fi
    else
        echo "Found Python Enhance backend venv: ${python_bin}"
    fi

    if ! "$python_bin" - <<'PY' >/dev/null 2>&1
import cv2
import torch
import torchaudio
import spandrel
import soundfile
from LavaSR.model import LavaEnhance2
PY
    then
        log "Installing Python Enhance backend packages (Spandrel + LavaSR)"
        if command -v uv >/dev/null 2>&1; then
            uv pip install --python "$python_bin" torch torchvision torchaudio spandrel opencv-python soundfile huggingface-hub "git+https://github.com/ysharma3501/LavaSR.git"
        elif "$python_bin" -m pip --version >/dev/null 2>&1 || "$python_bin" -m ensurepip --upgrade >/dev/null 2>&1; then
            "$python_bin" -m pip install --upgrade pip
            "$python_bin" -m pip install torch torchvision torchaudio spandrel opencv-python soundfile huggingface-hub "git+https://github.com/ysharma3501/LavaSR.git"
        else
            echo "Could not install Python Enhance packages because uv and pip are missing." >&2
            echo "Install uv or pip in ${venv_dir}, then rerun ./setup.sh." >&2
            exit 1
        fi
    else
        echo "Python Enhance packages already installed"
    fi

    mkdir -p "$model_dir"
    if [ ! -f "$model_path" ]; then
        log "Downloading RealESRGAN_x2plus restoration weights"
        curl -L --fail "$model_url" -o "$model_path"
    fi

    update_env_value "REAL_ESRGAN_BACKEND" "auto"
    update_env_value "REAL_ESRGAN_PYTHON" "$python_bin"
    update_env_value "REAL_ESRGAN_MODEL_PATH" "$model_path"
    update_env_value "ENHANCE_AUDIO_RESTORE" "true"

    echo "Installed Python Enhance backend: ${python_bin}"
    echo "Installed model weights: ${model_path}"
}

install_seedvr2() {
    local venv_dir="${BACKEND_DIR}/.seedvr2-venv"
    local repo_dir="${BACKEND_DIR}/vendor/seedvr2"
    local model_dir="${BACKEND_DIR}/models/seedvr2"
    local python_bin="${venv_dir}/bin/python"
    local cli_path="${repo_dir}/inference_cli.py"
    local dit_file="${model_dir}/seedvr2_ema_3b_fp16.safetensors"
    local vae_file="${model_dir}/ema_vae_fp16.safetensors"

    ensure_command git "Install git, then rerun ./setup.sh."

    if [ ! -f "$cli_path" ]; then
        log "Cloning SeedVR2 runner repository"
        mkdir -p "$(dirname "$repo_dir")"
        git clone --depth 1 https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler.git "$repo_dir"
    fi

    if [ ! -x "$python_bin" ]; then
        log "Creating SeedVR2 venv"
        if command -v uv >/dev/null 2>&1; then
            uv python install 3.11
            uv venv --python 3.11 "$venv_dir"
        else
            python3 -m venv "$venv_dir"
        fi
    fi

    if ! "$python_bin" - <<'PY' >/dev/null 2>&1
import torch, diffusers, peft, safetensors, omegaconf, rotary_embedding_torch, cv2
PY
    then
        log "Installing SeedVR2 dependencies"
        if command -v uv >/dev/null 2>&1; then
            uv pip install --python "$python_bin" -r "${repo_dir}/requirements.txt" huggingface-hub
        else
            "$python_bin" -m pip install -r "${repo_dir}/requirements.txt" huggingface-hub
        fi
    fi

    mkdir -p "$model_dir"
    if [ ! -f "$dit_file" ] || [ ! -f "$vae_file" ]; then
        log "Downloading SeedVR2 3B FP16 weights"
        "$python_bin" - <<PY
from huggingface_hub import hf_hub_download
for fn in ["seedvr2_ema_3b_fp16.safetensors", "ema_vae_fp16.safetensors"]:
    hf_hub_download(repo_id="numz/SeedVR2_comfyUI", filename=fn, local_dir=r"${model_dir}")
PY
    fi

    update_env_value "SEEDVR2_PYTHON" "$python_bin"
    update_env_value "SEEDVR2_CLI_PATH" "$cli_path"
    update_env_value "SEEDVR2_MODEL_DIR" "$model_dir"

    echo "Installed SeedVR2 backend: ${python_bin}"
    echo "Installed SeedVR2 CLI: ${cli_path}"
}

log "Checking required runtimes"
install_system_package curl curl "Install curl, then rerun ./setup.sh."
install_system_package unzip unzip "Install unzip, then rerun ./setup.sh."

if ! command -v python3 >/dev/null 2>&1; then
    install_system_package python3 python3 "Install Python 3.10+ from https://www.python.org/downloads/."
fi
if ! python_version_ok; then
    echo "Python 3.10+ is required. Found: $(python3 --version)" >&2
    echo "Install Python 3.10+ and rerun ./setup.sh." >&2
    exit 1
fi

if ! command -v node >/dev/null 2>&1; then
    install_node_runtime
fi

ensure_command npm "Install npm with Node.js 24+ from https://nodejs.org/."
if ! node_version_ok; then
    if [ "${SKIP_AGENT_BROWSER:-0}" = "1" ]; then
        echo "Node.js 18+ is required. Found: $(node --version)" >&2
        echo "Install Node.js 18+ and rerun ./setup.sh." >&2
    else
        echo "Node.js 24+ is required by agent-browser. Found: $(node --version)" >&2
        echo "Install Node.js 24+ and rerun ./setup.sh." >&2
    fi
    exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
    log "Installing uv"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

log "Creating backend/.env if needed"
if [ ! -f "${BACKEND_DIR}/.env" ]; then
    cp "${BACKEND_DIR}/.env.example" "${BACKEND_DIR}/.env"
    echo "Created backend/.env from backend/.env.example"
fi

log "Installing backend dependencies"
cd "$BACKEND_DIR"
if [ ! -d ".venv" ]; then
    uv venv
elif [ "${FORCE_INSTALL:-0}" = "1" ]; then
    uv venv --clear
fi
uv pip install -r requirements.txt
uv pip install -r requirements-dev.txt

if [ "${SKIP_PLAYWRIGHT:-0}" = "1" ]; then
    echo "Skipped Playwright browser install because SKIP_PLAYWRIGHT=1"
else
    log "Installing Playwright Chromium"
    if [ "$(uname -s)" = "Linux" ] && [ "${SKIP_PLAYWRIGHT_SYSTEM_DEPS:-0}" != "1" ]; then
        uv run playwright install-deps chromium
    fi
    uv run playwright install chromium
fi

if [ "${SKIP_AGENT_BROWSER:-0}" = "1" ]; then
    echo "Skipped agent-browser install because SKIP_AGENT_BROWSER=1"
else
    install_agent_browser
fi

log "Installing frontend dependencies"
cd "$FRONTEND_DIR"
if [ ! -d "node_modules" ] || [ "${FORCE_INSTALL:-0}" = "1" ]; then
    if [ -f "package-lock.json" ]; then
        npm ci
    else
        npm install
    fi
fi

log "Checking Enhance dependency"
if command -v realesrgan-ncnn-vulkan >/dev/null 2>&1; then
    real_esrgan_bin="$(command -v realesrgan-ncnn-vulkan)"
    echo "Found realesrgan-ncnn-vulkan: ${real_esrgan_bin}"
    update_env_value "REAL_ESRGAN_BIN" "$real_esrgan_bin"
elif [ "${SKIP_REAL_ESRGAN:-0}" = "1" ]; then
    echo "Skipped Real-ESRGAN install because SKIP_REAL_ESRGAN=1"
elif [ "$(uname -s)" = "Darwin" ]; then
    install_real_esrgan_macos
else
    echo "Real-ESRGAN is only auto-installed by this script on macOS."
    echo "Install realesrgan-ncnn-vulkan manually, then set REAL_ESRGAN_BIN in backend/.env."
fi

if [ "${SKIP_PYTHON_REALESRGAN:-0}" = "1" ]; then
    echo "Skipped Python Real-ESRGAN backend because SKIP_PYTHON_REALESRGAN=1"
else
    install_python_realesrgan
fi

if [ "${SKIP_SEEDVR2:-0}" = "1" ]; then
    echo "Skipped SeedVR2 backend because SKIP_SEEDVR2=1"
elif [ "${FORCE_LOCAL_SEEDVR2:-0}" != "1" ] && { [ -f "${HOME}/.modal.toml" ] || [ -n "${MODAL_TOKEN_ID:-}" ]; }; then
    echo "Detected Modal credentials — configuring FlashVSR+ Base (default) & SeedVR2 on-demand GPUs (set FORCE_LOCAL_SEEDVR2=1 for local SeedVR2 fallback weights)"
    update_env_value "ENHANCE_DEFAULT_STRATEGY" "flashvsr"
    update_env_value "SEEDVR2_RUNNER" "auto"
else
    install_seedvr2
fi

log "Setup complete"
echo "Run ./run.sh and open http://localhost:3000"
