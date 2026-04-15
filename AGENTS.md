# AGENTS.md

## Essential Commands

```bash
# Pipeline (run in order)
pip install -r requirements.txt
python scripts/01_parse_excel.py    # Excel → JSON (indicators, dependencies)
python scripts/02_load_neo4j.py     # JSON → Neo4j
python scripts/03_verify_graph.py   # Integrity check
python scripts/04_chat.py           # CLI Q&A interface

# Web app (multi-task platform)
streamlit run streamlit_app.py
```

## Architecture (not obvious from filenames)

- **Two entry points**: CLI (`scripts/04_chat.py` ↔ `src/app.py`) and Streamlit web (`streamlit_app.py` + `pages/*.py`)
- **src/task/pipeline.py**: Background thread runner for 4-step web pipeline (Step1: LLM config gen, Step2: parse, Step3: load)
- **Circular dependencies**: Financial model has two known loops annotated in `CIRCULAR_GROUPS` in `sheet_config.py` — these are intentional, not bugs

## Critical Config Files

- **`src/parser/sheet_config.py`**: Per-sheet parsing rules (`SHEET_CONFIGS`). If parsing fails, check `header_rows` and `skip_patterns` here first
- **`.env`**: Neo4j (`NEO4J_URI`, `NEO4J_PASSWORD`) and LLM (`LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`)
- **`config.py`**: File paths and data directories

## Quirks

- Each Excel sheet has different column layouts — column letters are hardcoded in `SHEET_CONFIGS`
- "Yearly expansion rows" (e.g., "合作期第1年") are skipped via `skip_patterns`, not parsed as separate indicators
- Neo4j must be running before `02_load_neo4j.py`
- Expected graph: ~200-500 Indicator nodes, ~300-800 DEPENDS_ON edges

## Key Files to Modify

- Add new Excel sheets → update `SHEET_CONFIGS` in `src/parser/sheet_config.py`
- Change graph schema → `src/graph/schema.py` + `src/graph/loader.py`
- Improve Cypher generation → edit system prompt in `src/llm/prompts.py`

## Existing Instruction

See `CLAUDE.md` for detailed debugging tips and data flow diagrams.