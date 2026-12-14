# Compare event storage across campaigns

Run `uv run python manage.py report_event_storage` on PostgreSQL before and after a campaign. Save each JSON result along with the campaign number. This command uses one catalog SELECT. It reads no event rows and makes no changes.

Compare table bytes (including TOAST), index bytes and individual index scans. The live and dead tuple counts are estimates. Vacuum and analyze ages include automatic maintenance. A null value means unknown. If track_counts is off, ignore usage and tuple estimates.

Use scan deltas only when the database reset timestamp is known and unchanged, counters are monotonic and the same indexes existed throughout. An individual relation reset or rebuild can invalidate the comparison even within one database reset window. Zero scans alone cannot establish that an index is safe to remove. Check constraints and infrequent operational workloads separately.
