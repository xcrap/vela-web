# AI tools

## Register tools for one request

Use [aiDynamic](../starter/aiDynamic.vel) when a tool's schema depends on the signed-in user. Start with `"[]"` and pass the result of each registration into the next. The list determines exactly which tools the model can request. Keep names, descriptions, schemas and handlers under application control.

```vela
import aiDynamic
import json

fn askForColor(model: string, input: string, available: string) -> Result {
    schema = "{\"type\":\"object\",\"properties\":{\"key\":{\"type\":\"string\"}}," +
        "\"required\":[\"key\"],\"additionalProperties\":false}"
    tools = aiDynamic.register("[]", "color", "Look up a public color by key", schema)?
    return aiDynamic.ask(model, input, tools, 2,
        fn[available](id, name, args) {
            key = json.getString(args, "key")
            return name == "color" && key.ok && key.value == available
        },
        fn[](id, name, args) {
            if name != "color" { return failure("Unknown tool") }
            return success("blue")
        })
}
```

The Chat Completions profile uses `VELA_AI_BASE`, `VELA_AI_KEY` and the optional `VELA_AI_CA`. Register up to eight tools with distinct names of 1–64 ASCII letters, digits, underscores or hyphens. Names already in [aiTools](../starter/aiTools.vel) are reserved. Each schema must describe a strict object with all properties required and `additionalProperties` set to false. The registry fits in 64 KiB.

Each callback receives the call ID, tool name and validated arguments as JSON. The whole turn must pass validation and approval before any handler runs. A handler can still fail after another has run. Prefer read-only handlers and keep approval separate from side effects. Any tool result goes back to the provider. Keep credentials and private fields out of it. One run supports 1–8 tool rounds plus a final answer, 16 calls total, 16 KiB per argument document or result and 512 KiB of history.

## Give the model scoped similarity search

[aiSimilarity](../starter/aiSimilarity.vel) supplies a `similarity_search` tool. The only model argument is a query string of 1–4,096 bytes. Application code chooses the database, visibility filter, projected columns and query encoder. Match the encoder to the document embeddings. This example contacts the configured embedding service only when the approved tool runs.

```vela
import ai
import aiDynamic
import aiSimilarity
import orm
import ormVector

fn matches(database: string, encoder: string, arguments: string) -> Result {
    visible = orm.where(orm.table(database, "guides"), "state", "public")
    return aiSimilarity.invoke(visible, "embedding", "id, title", ormVector.Options(5, 200, 0.5),
        arguments, fn[encoder](input) { return ai.embed(encoder, input) })
}

fn askGuides(model: string, encoder: string, database: string, input: string) -> Result {
    tools = aiSimilarity.register("[]", "Search public guides")?
    return aiDynamic.ask(model, input, tools, 2,
        fn[](id, name, args) { return name == "similarity_search" },
        fn[database, encoder](id, name, args) { return matches(database, encoder, args) })
}
```

Each hit contains a score and the projected row. The embedding column stays private. The [vector scan](database.md#rank-stored-embeddings) fails if the candidate budget is exceeded. Grant the caller access to every row in the scope before invoking the tool.

## Request provider-hosted tools

[aiHosted](../starter/aiHosted.vel) sends a single request to a configured service. The provider may charge for each tool use. Enable a capability only for an authorized caller and select a compatible model. Treat the response as untrusted data. Keep the original JSON for attribution, URLs and citations as required by the provider. The text extractors discard those details.

```vela
import aiHosted

fn findFiles(model: string, store: string, input: string) -> Result {
    reply = aiHosted.openai(model, input, false, store, 2)?
    return aiHosted.completed(reply)
}

fn searchWeb(model: string, input: string) -> Result {
    reply = aiHosted.gemini(model, input, "web_search")?
    return aiHosted.geminiText(reply)
}
```

* OpenAI uses `POST /responses` under `VELA_AI_BASE`. Pass `true` for web search, a trusted `vs_` vector store ID for file search, or both. Pass an empty store ID to omit file search. Choose 1–8 hosted calls. The request sets `store` to false. Check the caller's access to the selected store.
* Gemini uses `VELA_GEMINI_BASE`, `VELA_GEMINI_KEY` and the optional `VELA_GEMINI_CA`. Choose one of `web_search`, `web_fetch` or `code_execution` for the provider's Google Search, URL Context or Code Execution tool. Execution takes place on the provider. Vela extracts visible text and skips intermediate code, execution records and thoughts.

These calls do not use local dispatch callbacks. Control access before sending the prompt. The [tool tests](../test_ai_tools_extended.py) use fakes, disposable SQLite and loopback TLS.
