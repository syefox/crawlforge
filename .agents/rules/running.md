---
trigger: always_on
---

- Always execute Python and pytest via `.\.venv\Scripts\python.exe` (never global conda/system Python).
- Preserve all 4 existing site profiles in `parser.py` (`books`, `amazon`, `noon`, `namshi`) and keep `main.py` as the primary CLI entrypoint.
- Keep `database.py` writes serialized with `asyncio.Lock` in SQLite WAL mode, and ensure `_write_export_files` handles `NaN`/`None` safely via `pd.notna`.
- Verify every code change by running actual terminal commands and inspecting full output before marking a task complete.
- Never commit `.venv/`, `.env`, `output*/`, `*.db*`, `*.csv`, `*.xlsx`, `*.jsonl`, or saved `.html` files.