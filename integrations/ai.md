# Verify local AI generation and retrieval

[The Vela probe](ai/main.vel) runs against [llama.cpp b7961](https://github.com/ggml-org/llama.cpp/releases/tag/b7961) on the same machine. It uses Vela’s OpenAI-compatible client with a temporary local origin. No cloud account, service key or existing AI server is needed.

## Prepare the models

Run these commands from the Vela repository root with the usual native Web build tools and OpenSSL available. On Apple Silicon, this opt-in command downloads the server and two models, verifies their SHA-256 digests and runs the checks.

```sh
assets="$PWD/.build/local-ai"
python3 -B packages/vela-web/integrations/ai.py --download "$assets"
```

The [download script](ai/prepare.py) pins the [SmolLM2 135M Instruct Q4_K_M](https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/tree/09816acd5d99df7be770d85ea30822623dab342c) and [all-MiniLM-L6-v2 Q8_0](https://huggingface.co/second-state/All-MiniLM-L6-v2-Embedding-GGUF/tree/544f204f2eaa2d71361ffc74d6df7170285b286a) weights. Together they use about 130 MB. The Apple Silicon server archive adds about 30 MB. Repeating the command verifies cached files. Choose a new directory if a checksum differs.

On Debian ARM64, supply a local [TLS-enabled llama-server](https://github.com/ggml-org/llama.cpp/blob/b7961/tools/server/README.md). To build the same revision, use CMake, Ninja, Clang and the OpenSSL development headers. These commands keep the build under `.build` and require no system installation of the server.

```sh
assets="$PWD/.build/local-ai"
mkdir -p "$assets"
curl -q -fsSL --proto '=https' -o "$assets/llama.tar.gz" \
  https://codeload.github.com/ggml-org/llama.cpp/tar.gz/refs/tags/b7961
echo "f49e1780c8e94273d47efbe1bdb22f7b7a716d0699773e9e36e5988d018986fd  $assets/llama.tar.gz" | sha256sum --check
tar -xzf "$assets/llama.tar.gz" -C "$assets"
cmake -S "$assets/llama.cpp-b7961" -B "$assets/build" -G Ninja \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DLLAMA_OPENSSL=ON \
  -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_SERVER=ON
cmake --build "$assets/build" --target llama-server -j 3
export VELA_TEST_LLAMA_SERVER="$assets/build/bin/llama-server"
python3 -B packages/vela-web/integrations/ai.py --download "$assets"
```

## Repeat offline

Set the executable and model paths. Keep the existing server variable on Linux.

```sh
export VELA_TEST_LLAMA_SERVER="${VELA_TEST_LLAMA_SERVER:-$assets/llama-b7961/llama-server}"
export VELA_TEST_LLAMA_MODEL="$assets/model.gguf"
export VELA_TEST_LLAMA_EMBED_MODEL="$assets/mini.gguf"
./vela web providers:verify ai
```

For a standalone run, use `python3 -B packages/vela-web/integrations/ai.py --repeat 3`. The script accepts 1–10 repetitions and defaults to two. You can also supply `--server`, `--model` and `--embed-model` paths directly. Omitting the embedding model runs the instruction model with mean pooling for a protocol check. Use a dedicated embedding model for retrieval quality.

## What passes

Each run compiles the Vela probe and starts two servers in succession with offline mode, CPU inference, temporary credentials, a private certificate and a random port on `127.0.0.1`. Only the explicit download step contacts public asset hosts. The servers and temporary SQLite databases are removed on exit. The downloaded files remain in the selected directory.

- The server rejects an incorrect local key. A valid request returns Paris, and streamed text matches the ordinary reply with temperature zero.
- A generated shape satisfies a strict JSON schema. The probe checks the response locally.
- One single embedding and a two-item batch produce compatible vectors. The probe saves both passages to SQLite and calls `ormVector.nearest`. An exact duplicate must outrank an unrelated sentence with a cosine score of at least 0.999.

The standalone command emits a JSON summary and returns a nonzero exit code on failure. The reference models produce 384-dimensional MiniLM vectors or 576-dimensional SmolLM2 vectors. Other models must support these checks and the framework’s 4096-dimension limit. This exercise covers the local API and retrieval path. Hosted credentials, quotas and model access remain separate deployment checks.
