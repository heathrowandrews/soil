# Soil

Soil is a local-first, sourced memory server for AI agents over MCP.
It uses SQLite and the Python standard library with zero required packages.

**Core rule:** Memory is evidence, never permission.

![How Soil MCP works](docs/soil-architecture.svg)

## 60-second demo

You need Python 3.9 or later. Run:

```sh
git clone https://github.com/heathrowandrews/soil.git
cd soil
python3 -B -m unittest discover -s tests
python3 soil.py demo --port 0
```

Open the printed local URL in your browser. Press Control+C to stop.
The demo uses temporary sample data and removes it on exit.

## Create a real store

```sh
python3 soil.py init
python3 soil.py add-agent "Builder" --handle builder --role collaborator --token-file ~/.soil/builder.key
python3 soil.py serve --port 18932 --ui
```

Soil prints the MCP configuration snippet on demand:

```sh
python3 soil.py mcp-config --token-file ~/.soil/builder.key --port 18932
```

## MCP tools

| Tool | Access | Purpose |
| --- | --- | --- |
| `get_agent` | All seats | Return agent identity, role, and daily save count |
| `search_memory` | All seats | Rank active memories with weighted BM25 search |
| `get_memory` | All seats | Read one exact key and its current revision |
| `list_recent` | All seats | List recently updated memories with optional filters |
| `save_memory` | Collaborator | Save a sourced record with `expected_revision` checks |

## Security model

- **Loopback only:** Soil accepts requests only from `127.0.0.1`, `localhost`, or `::1`.
- **Hashed tokens:** Soil stores SHA-256 hashes in SQLite. Raw tokens never touch disk unless you pass `--token-file`.
- **Secret guard:** Soil rejects keys, text, and source notes that match token or private key patterns.
- **Role separation:** `reader` seats cannot call `save_memory`, and `tools/list` hides it from them.
- **Revision safety:** Updates need `expected_revision`. A guess cannot overwrite direct human words (`evidence: "said"`).
- **Daily save cap:** Collaborator seats allow 200 save revisions per UTC day.
- **No secret logging:** Credentials and memory text are never printed to request logs.

## Memory model

- **Kinds:** `fact`, `preference`, `decision`, `procedure`
- **Evidence:** `said`, `result`, `guess`
- **Ranking:** Weighted BM25 across `memory_key` (3x), `text` (1.5x), and `source_quote` (0.8x)

## Links

- [Interactive showcase](https://heathrowandrews.dev)
- [Owner's Desk](https://github.com/heathrowandrews/owners-desk)
- [Security policy](SECURITY.md)
- [MIT license](LICENSE)
