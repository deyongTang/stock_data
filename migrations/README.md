# SQLite migrations

Place future schema changes here as UTF-8 SQL files named
`NNNN_short_description.sql`, for example `0001_add_source_column.sql`.
Versions are numeric, unique, and executed in ascending order. Do not edit a
migration after it has been applied to any shared database: the runner records
its SHA-256 checksum and rejects a mismatch.

Use the explicit database path required by the runner:

```bash
python migrations/runner.py --db /absolute/path/to/copy.db --status
python migrations/runner.py --db /absolute/path/to/copy.db
```

`--status` (also available as `--dry-run`) opens the target read-only and does
not create `schema_migrations`. A normal run creates that table if needed,
then applies each pending file in its own SQLite transaction and records
version, filename, SHA-256, and UTC application time in the same transaction.

There are deliberately no migration `.sql` files in P0-01. This framework is
installed before a later approved schema change; do not point it at production
`a_stock.db` until that change has its own reviewed task and tested backup.
