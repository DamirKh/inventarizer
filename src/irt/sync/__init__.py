"""Synchronisation between stations (M5).

Planned layout: immutable ``batch_<station>_<ts>_<id>.jsonl.gz`` files in a
shared folder, imported with ``INSERT OR IGNORE`` and tracked in
``processed_batches``. Declared events are ordered by HLC.
"""

__all__: list[str] = []
