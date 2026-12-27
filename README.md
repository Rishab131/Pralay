# Pralay

**Trust-aware memory layer for multi-model AI assistants.**

> **Very early development.** Pralay is an experimental prototype for learning and testing ideas. It isn’t ready for production, dependable day-to-day use, or any workflow that needs reliable memory. Passing the offline demo does not establish reliability with live models.

Pralay explores persistent memory for LLM-powered conversational agents. It uses an entity-fact knowledge graph, source-based trust, replay-aware extraction, and token-budgeted context assembly.

## Try the offline demo

Pralay is an experimental Python 3.10+ project. From the repository root, run:

```sh
python -m pip install .
python examples/two_sessions.py
```

The demo runs two terminal sessions with a scripted model and a temporary SQLite database. In the first, the assistant guesses Redis and the user says they use SQLite. In the second, the demo checks the context sent to the model and prints the saved evidence:

```text
inferred | assistant | You use Redis
active | user | I use SQLite.
```

The model checks are reproducible offline. Live chat sends selected conversation context to the configured endpoint (OpenRouter by default). Local memory defaults to `~/.chatbot_data_v2`; set `CHATBOT_DATA_DIR` to choose another directory.

## Key Features

- **Trust/Authority-Gated Memory** — not all knowledge is equal. Source authority (user-stated → deterministic → LLM-inferred) determines what becomes permanent. Assistant guesses have lower authority. The extractor checks quoted evidence against the original message. A real quote can still be misinterpreted.
- **Dual Extraction Pipeline** — free deterministic extraction first, importance-gated LLM calls second. Budget-aware by design.
- **Replay-Aware Writes** — SHA-256 fingerprints and per-message checkpoints are designed to reduce duplicate writes and support recovery after interrupted extraction.
- **Token-Budgeted Context Assembly** — relevance-ranked, priority-weighted context compilation that defers rather than fails when budget is tight.
- **Entity-Fact Knowledge Graph** — multi-stage entity resolution, predicate semantics, temporal validity, and structured category ontology.
- **Multi-Model Routing** — per-task model selection via OpenRouter with per-provider usage tracking.

## Quick Start

```bash
export OPENROUTER_API_KEY=sk-or-...
pip install -e .
pip install sentence-transformers  # optional, for embedding-based entity resolution
python -m pralay.main
```

### Use an OpenAI-compatible endpoint

Set the API base URL and the model ID exposed by your server. For example, in PowerShell:

```powershell
$env:PRALAY_BASE_URL = "http://localhost:8000/v1"
$env:PRALAY_MODEL = "your-served-model-id"
python -m pralay.main
```

For an authenticated endpoint, supply its own bearer token through `PRALAY_API_KEY`.
A local server with authentication disabled can leave that variable unset.
Pralay appends `/chat/completions` to the base URL. Chat and background memory
extraction both use this endpoint and model. The model must return text replies
and follow the JSON extraction prompt. The existing background request budget
still applies. Clear all three `PRALAY_*` variables listed above to restore the
default OpenRouter routing.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Project Structure

```
pralay/
├── pralay/              # Source package
│   ├── config/          # Settings, model config, authority levels
│   ├── context/         # Budget-capped, relevance-ranked context assembly
│   ├── extraction/      # Dual pipeline: deterministic + LLM-based
│   ├── memory/          # SQLite source of truth — entities, facts, trust
│   ├── models/          # OpenRouter provider, task routing, usage tracking
│   ├── routing/         # Category and task classification
│   ├── sessions/        # State machines, checkpoints, transcripts
│   ├── media/           # File vault
│   └── main.py          # Entrypoint
├── tests/               # Unit tests (regression tests for storage, extraction, trust, and recovery)
├── benchmarks/          # Evaluation benchmarks (planned)
├── docs/                # Changelogs and documentation
└── pyproject.toml       # Package configuration
```

## Version History

| Version | Focus |
|---------|-------|
| V2.3 | Checkpoint-derived pending work, assistant-only gaps, failed-batch handling |
| V2.2 | Idempotent extraction, memory trust/authority system |
| V2.1 | Hot/cold storage, read/write graph split, conditional LLM extraction |
| V2.0 | Structured memory, entity graphs, predicate semantics |
| V1.0 | Basic terminal chatbot with simple memory |

See `docs/CHANGELOG_V2.1.md` and `docs/CHANGELOG_V2.2.md` for detailed diffs.

## License

MIT
