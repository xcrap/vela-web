# Embedding providers

Use `embeddings.Encoder(deployment, model, dimensions)` with a synchronous application callback for local inference or an explicitly configured compatible service. The deployment name is a cache label. It never selects a URL, provider or key. Keep all three settings in application configuration.

## Local encoders

The callback receives the model name, a read-only list of inputs and an empty destination. Append one JSON vector per input in order and return the count. This synthetic encoder can run offline.

```vela
import embeddings

fn fixture(model: string, inputs: stringVector, mut rows: stringVector) -> Result<u64> {
    if model != "demo" { return failure("unknown model") }
    for input in inputs {
        if input == "Pico" { push(mut rows, "[0,1]") } else { push(mut rows, "[1,0]") }
    }
    return success(rows.len)
}

fn main() {
    encoder = embeddings.Encoder("fixture-v1", "demo", 2)
    print(embeddings.encodeWith(encoder, "Pico", fixture)?)
    islands = stringVector()
    push(mut islands, "Pico")
    push(mut islands, "São Jorge")
    vectors = stringVector()
    embeddings.batchWith(encoder, islands, mut vectors, fixture)?
    print(joinText(vectors, ","))
}
```

`batchWith` invokes the callback once for 1–32 nonempty strings totaling at most 128 KiB. Each vector must contain exactly the configured number of finite numbers (1–4096), with at least one nonzero value. A vector may occupy up to 128 KiB. A callback failure, including cancellation, or any invalid row leaves the caller's destination unchanged. `encodeWith` uses the same contract with one input.

## Compatible deployments

Pass `embeddings.compatible` explicitly to use the existing OpenAI-compatible profile. The operator must configure `VELA_AI_BASE` as the trusted HTTPS API base, `VELA_AI_KEY` as that deployment's bearer credential and, for a private CA, `VELA_AI_CA` as the absolute path to the CA bundle. This profile is shared with other `openai` operations in the process. Changing its base redirects all of those operations.

Use a Mistral or Ollama deployment only if it supports these exact settings and the OpenAI-compatible contract. Web sends `POST /embeddings` relative to the configured base, with `model` and an array of strings in `input`. Every response row in `data` must include a unique zero-based integer `index` and a numeric `embedding` array. The adapter restores input order. Check the deployment's model identifier and dimension before use.

The named `mistral` and `ollama` chat profiles remain separate. The adapter never reads their keys or bases. Web does not call Ollama's native `/api/embed` route or connect to a local daemon automatically. Existing `ai.embedWith` and `ormSearchProfile.refresh` calls continue to accept only `openai` and `gemini`.

## Cache and semantic search

Use `cachedWith` with a prepared SQLite services database. The example uses a compatible deployment with 1,024-dimensional vectors. Calling these functions on a cache miss or during semantic indexing may send text to the configured service.

```vela
import embeddings
import orm
import ormSemantic
import ormVector

fn encoder() -> embeddings.Encoder {
    return embeddings.Encoder("books-v1", "mistral-embed", 1024)
}

fn cachedQuery(database: string, tenant: string, words: string) -> Result {
    return embeddings.cachedWith(database, tenant, encoder(), words, 3600, embeddings.compatible)
}

fn encode(content: string) -> Result {
    return embeddings.encodeWith(encoder(), content, embeddings.compatible)
}

fn search(visible: orm.Query, index: ormSemantic.Index, terms: string) -> Result {
    return ormSemantic.nearest(visible, index, terms, "id, title", ormVector.Options(5, 100, 0.4), encode)
}
```

The cache key hashes tenant, deployment, model, dimensions and input. Tenant, deployment and model must each contain 1–128 bytes. Set a TTL of 1–31,536,000 seconds. The cache stores only successfully validated results, checks existing values on read and honors a concurrent writer. Vectors remain readable in SQLite, so apply the same access and retention controls as for source text. Rotate the deployment label when the encoder or its preprocessing changes.

Pass the same `encode` function to `ormSemantic.drain(visible, index, limit, encode)` in a worker. Keep the visibility query and dimensions consistent. When changing models, use a fresh semantic index name and vector column and rebuild the index. See [search profiles](search-profiles.md) for recording changes on commit.
