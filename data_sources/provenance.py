from datetime import datetime, timezone
from typing import Dict, Iterable, Optional

from data_sources.types import Dataset, Fetched
from db import data_sources as store

YAHOO = "yahoo"


def _stamp(epoch: Optional[float]) -> Optional[str]:
    return None if epoch is None else store.utc_stamp(datetime.fromtimestamp(epoch, timezone.utc))


def record(conn, dataset: Dataset, key: str, fields: Dict[str, Fetched]) -> None:
    """Runs in the caller's transaction, so a value and its source commit together; Yahoo is the unrecorded default, so a Yahoo value removes the field's row."""
    yahoo_fields = [field for field, fetched in fields.items() if fetched.source == YAHOO]
    others = [(field, f.source, _stamp(f.fetched_at), _stamp(f.as_of)) for field, f in fields.items() if f.source != YAHOO]
    store.delete_provenance_fields(conn, dataset.value, key, yahoo_fields)
    store.upsert_provenance(conn, dataset.value, key, others)


def lookup(dataset: Dataset, key: str, fields: Iterable[str]) -> Dict[str, str]:
    recorded = non_yahoo(dataset, key)
    return {field: recorded.get(field, YAHOO) for field in fields}


def non_yahoo(dataset: Dataset, key: str) -> Dict[str, str]:
    """{field: source} of the key's values that do not come from Yahoo."""
    return store.provenance_sources(dataset.value, key)


def lookup_all(dataset: Dataset, field: str) -> Dict[str, str]:
    """{key: source} of every value of one field that does not come from Yahoo; a key left out is Yahoo's."""
    return store.provenance_sources_by_key(dataset.value, field)


def forget(conn, dataset: Dataset, key: str) -> None:
    store.delete_provenance_key(conn, dataset.value, key)
