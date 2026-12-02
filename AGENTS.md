# Project verification

- Run the full suite from this checkout with `.venv/Scripts/python.exe -m pytest -q` and check whitespace with `git diff --check`.
- Use `.venv/Scripts/python.exe` for local CLI commands. The globally installed Python may resolve `wago` from another worktree; check `wago.__file__` before operational commands.
- Bling quota accounting lives in `data/state/bling.sqlite` (`cota_diaria`, `cota_config`), not `dashboard.sqlite`. The dashboard database stores executions and events. Quota days use UTC-3 and counters include retry attempts.
- For incident diagnostics, open operational SQLite databases in read-only mode. Do not reset quota flags, resume applications, or contact the account API without explicit authorization.
- Regenerate Gavazzi exports offline with `.venv/Scripts/python.exe -m wago gavazzi-scrap --planilha data/in/gavazzi-precos.csv.xlsx --regerar-planilhas` (alias `--from-cache`). This reads the most recently modified `gavazzi-master_*.json` in the output directory, applies spreadsheet prices, skips missing codes without network/translation calls, and preserves the master.
