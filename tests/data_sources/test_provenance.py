"""data_provenance is written in the caller's transaction; Yahoo is the unrecorded default."""
import pytest

from data_sources import provenance
from data_sources.types import Dataset, Fetched
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("data_provenance")

DS = Dataset.INFO


def _rows(key="ZZPV"):
    conn = get_connection()
    try:
        return {r["field"]: dict(r) for r in conn.execute("SELECT * FROM data_provenance WHERE dataset = ? AND key = ?", (DS.value, key)).fetchall()}
    finally:
        conn.close()


def _record(fields, key="ZZPV", commit=True):
    conn = get_connection()
    try:
        provenance.record(conn, DS, key, fields)
        if commit:
            conn.commit()
        else:
            conn.rollback()
    finally:
        conn.close()


def test_non_yahoo_source_is_stored_with_times():
    _record({"market_cap": Fetched(1.0, "finviz", 1_700_000_000.0, as_of=1_699_990_000.0)})
    row = _rows()["market_cap"]
    assert (row["source"], row["fetched_at"], row["as_of"]) == ("finviz", "2023-11-14 22:13:20", "2023-11-14 19:26:40")


def test_missing_as_of_is_null():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0)})
    assert _rows()["pe"]["as_of"] is None


def test_rollback_of_the_callers_transaction_leaves_no_row():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0)}, commit=False)
    assert _rows() == {}


def test_lookup_defaults_to_yahoo():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0)})
    assert provenance.lookup(DS, "ZZPV", ["pe", "roe"]) == {"pe": "finviz", "roe": "yahoo"}
    assert provenance.lookup(DS, "OTHER", ["pe"]) == {"pe": "yahoo"}


def test_later_yahoo_value_deletes_the_row_and_never_writes_one():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0), "roe": Fetched(2.0, "finviz", 1_700_000_000.0)})
    _record({"pe": Fetched(3.0, "yahoo", 1_700_000_100.0), "beta": Fetched(1.0, "yahoo", 1_700_000_100.0)})
    assert set(_rows()) == {"roe"}


def test_a_later_other_source_replaces_the_row():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0)})
    _record({"pe": Fetched(1.0, "lsedata", 1_700_000_500.0)})
    assert (_rows()["pe"]["source"], _rows()["pe"]["fetched_at"]) == ("lsedata", "2023-11-14 22:21:40")


def test_forget_deletes_every_field_of_the_key_only():
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0), "roe": Fetched(1.0, "finviz", 1_700_000_000.0)})
    _record({"pe": Fetched(1.0, "finviz", 1_700_000_000.0)}, key="ZZKEEP")
    conn = get_connection()
    try:
        provenance.forget(conn, DS, "ZZPV")
        conn.commit()
    finally:
        conn.close()
    assert _rows() == {}
    assert set(_rows("ZZKEEP")) == {"pe"}


def test_lookup_all_lists_only_the_non_yahoo_keys_of_one_field():
    conn = get_connection()
    try:
        provenance.record(conn, DS, "ZZPV", {"pe": Fetched(1.0, "finviz", 1.0), "roe": Fetched(1.0, "lsedata", 1.0)})
        provenance.record(conn, DS, "ZZPW", {"pe": Fetched(1.0, "yahoo", 1.0)})
        conn.commit()
    finally:
        conn.close()
    found = provenance.lookup_all(DS, "pe")
    assert found["ZZPV"] == "finviz" and "ZZPW" not in found


def test_non_yahoo_returns_only_the_recorded_fields_of_one_key():
    conn = get_connection()
    try:
        provenance.record(conn, DS, "ZZPVN", {"pe": Fetched(value=1.0, source="finviz", fetched_at=1.0), "roe": Fetched(value=1.0, source="yahoo", fetched_at=1.0)})
        conn.commit()
    finally:
        conn.close()
    assert provenance.non_yahoo(DS, "ZZPVN") == {"pe": "finviz"} and provenance.non_yahoo(DS, "ZZPVO") == {}
