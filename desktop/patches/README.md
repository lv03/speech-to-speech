# Patches applied to the vendored QMD bundle

## `qmd-embed-route.patch`

Adds `POST /embed` to QMD's HTTP server so the memory backend can reuse the
embedding model QMD already has loaded, instead of loading a second copy.

- Target: `node_modules/@tobilu/qmd/dist/mcp/server.js` (QMD 2.8.3)
- Apply (development, in place): `npm run prepare:qmd:dev`, which runs
  `node scripts/apply-qmd-patches.mjs`. `npm run dev` runs it for you, so a fresh
  `npm install` cannot leave dev without the route.
  Manually: `patch -p1 -d desktop < desktop/patches/qmd-embed-route.patch`
  (or `git apply` from the repository root).
- Apply (packaging): `prepare-qmd-resources.mjs` patches its own copy under
  `build/qmd-resources`, so packaged builds never depend on the in-place patch.
- Verify after applying: start the daemon and
  `POST /embed {"texts":["x"],"isQuery":true}` must return a 1024-dim vector
  (~1.2 s cold, ~25 ms warm). The response's `model` must name the model from
  `qmd/config/qmd/index.yml`, not a `hf:` URI.

Two details the route depends on, both of which caused real outages when they
were wrong:

1. **The model must come from the store, not from the process defaults.** The
   route uses `store.internal.llm` — the `LlamaCpp` that `createStore()` builds
   from `index.yml` (`embedModel: config?.models?.embed`) and that already holds
   the loaded context — and takes the model name from its `embedModelUri` so the
   Qwen3/nomic prompt formatting matches the loaded model. Calling
   `getDefaultLlamaCpp()` instead resolves `resolveEmbedModel()` with no config,
   i.e. `process.env.QMD_EMBED_MODEL || DEFAULT_EMBED_MODEL`
   (`hf:ggml-org/embeddinggemma-300M-GGUF/...`): the request then downloads and
   loads an unrelated model (or hangs on an unreachable Hub) while the memory
   backend reports `QMD embed endpoint failed: HTTPStatusError`.
2. **Route placement.** It must stay inside the same request handler as `/mcp`
   (which is where `store` is in scope), before the `/mcp` branch.

- Re-check on every QMD upgrade: `getDefaultLlamaCpp`, `resolveEmbedModel`,
  `formatQueryForEmbedding` and `formatDocForEmbedding` must stay exported from
  `dist/llm.js`; `createStore()` must keep returning `internal.llm`; and the
  `/mcp` route must stay in the same request handler.

See `experiments/voicemem/EMBEDDER.md` for the measurements and the alternative
(in-process llama.cpp) if this dependency is unacceptable.
