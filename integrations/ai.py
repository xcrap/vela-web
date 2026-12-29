"""Run compiled Vela against a private, offline llama.cpp HTTPS server."""

import argparse
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys

if __package__:
    from . import _live as live
else:
    import _live as live


@contextmanager
def local_model(home, binary, model, embedding):
    port = live.port()
    token = secrets.token_hex(32)
    key = home / "local.key"
    key.write_text(token + "\n")
    args = [binary, "--model", model, "--alias", "local", "--offline", "--no-webui",
            "--host", "127.0.0.1", "--port", str(port), "--api-key-file", key,
            "--ssl-key-file", home / "server.key", "--ssl-cert-file", home / "server.pem",
            "--parallel", "1", "--threads", "2", "--threads-http", "2",
            "--n-gpu-layers", "0", "--no-op-offload", "--ctx-size", "512"]
    if embedding:
        args.extend(["--embedding", "--pooling", "mean"])
    else:
        args.extend(["--n-predict", "128", "--temp", "0"])
    trust = ssl.create_default_context(cafile=home / "ca.pem")

    def healthy():
        with closing(HTTPSConnection("127.0.0.1", port, context=trust, timeout=3)) as client:
            client.request("GET", "/health")
            return client.getresponse().status == 200

    with live.server(home, args, XDG_CACHE_HOME=str(home)) as process:
        live.wait(healthy, "Check the GGUF and llama-server TLS support", process)
        yield dict(VELA_AI_KEY=token, VELA_AI_BASE=f"https://127.0.0.1:{port}/v1",
                   VELA_AI_CA=str(home / "ca.pem"), NO_PROXY="*", no_proxy="*")


def generate(home, settings):
    result = live.vela(home, "generate", **settings)
    answer, shape, *tokens = map(json.loads, result.splitlines())
    live.require("paris" in answer.casefold(), "Unexpected answer to the geography question")
    live.require(shape in ("circle", "square"), "Invalid schema-constrained answer")
    live.require(tokens and "".join(tokens) == answer, "Streamed and ordinary responses differ")


def retrieve(home, settings, iteration):
    result = live.vela(home, "retrieve", home / f"search-{iteration}.sqlite", **settings)
    dimensions, hits = map(json.loads, result.splitlines())
    live.require(1 <= dimensions <= 4096, "Invalid embedding size")
    live.require([hit["row"] for hit in hits] == [{"id": 2}, {"id": 1}], "Incorrect SQLite retrieval")
    live.require(0.999 <= hits[0]["score"] <= 1 and -1 <= hits[1]["score"] < hits[0]["score"],
                 "Inconsistent single and batch embeddings")
    return dimensions


def run(repeat=2):
    binary = live.tool("VELA_TEST_LLAMA_SERVER")
    model = live.tool("VELA_TEST_LLAMA_MODEL", executable=False)
    embed = (live.tool("VELA_TEST_LLAMA_EMBED_MODEL", executable=False)
             if os.environ.get("VELA_TEST_LLAMA_EMBED_MODEL") else model)
    with live.workspace("ai", "ai", "aiProviders", "httpClient", "embeddings", "services",
                        "orm", "ormVector", "strings", "support") as (home, _):
        with local_model(home, binary, model, False) as settings:
            live.vela(home, "generate", rejected=True, **dict(settings, VELA_AI_KEY="invalid-local-key"))
            for _ in range(repeat):
                generate(home, settings)
        with local_model(home, binary, embed, True) as settings:
            sizes = {retrieve(home, settings, i) for i in range(repeat)}
            live.require(len(sizes) == 1, "Embedding dimensions changed across requests")
    live.report("ai", "llama.cpp", ["verified HTTPS", "reject invalid local key", "generation",
                                   "structured response", "streaming", "single and batch embedding",
                                   f"{sizes.pop()} dimensions", "SQLite vector ranking", f"{repeat} runs"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, help="Local TLS-enabled llama-server executable")
    parser.add_argument("--model", type=Path, help="Local instruction GGUF")
    parser.add_argument("--embed-model", type=Path, help="Optional separate embedding GGUF")
    parser.add_argument("--repeat", type=int, default=2, choices=range(1, 11))
    parser.add_argument("--download", type=Path, metavar="DIR", help="Fetch pinned assets into DIR before testing")
    args = parser.parse_args()
    if args.download:
        cache = args.download.resolve()
        get_server = not args.server and not os.getenv("VELA_TEST_LLAMA_SERVER")
        if args.model or args.embed_model:
            parser.error("--download supplies both models")
        prepare = Path(__file__).with_name("ai") / "prepare.py"
        subprocess.run([sys.executable, "-B", prepare, cache, *(["--server"] if get_server else [])], check=True)
        if get_server:
            args.server = cache / "llama-b7961/llama-server"
        args.model, args.embed_model = cache / "model.gguf", cache / "mini.gguf"
    for option, name in [(args.server, "SERVER"), (args.model, "MODEL"), (args.embed_model, "EMBED_MODEL")]:
        if option:
            os.environ["VELA_TEST_LLAMA_" + name] = str(option.resolve())
    run(args.repeat)


if __name__ == "__main__":
    live.main("ai", "llama.cpp", main)
