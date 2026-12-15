"""KDB-X integration tests with mandatory process isolation.

Each fixture starts a private q process on an OS-assigned loopback port with a
unique instance id and a temporary HDB directory. Production endpoints are
never contacted, reset, or stopped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pytest
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parent.parent
QUANT = Path(
    __import__("os").environ.get("QUANT_BIN", str(ROOT / "build" / "quant"))
)
RESEARCH = ROOT / "python" / "src" / "nirnay" / "research" / "legacy.py"
PYKX_PYTHON = Path(
    os.environ.get("PYKX_PYTHON", str(ROOT / "data" / "venv" / "bin" / "python"))
)
KDBX_SAFETY_TEST = Path(
    os.environ.get(
        "QUANT_KDBX_SAFETY_TEST_BIN",
        str(ROOT / "build" / "quant_kdbx_safety_tests"),
    )
)
CANONICAL_ID = "NSE-CASH-14cfc95d85251914eae612536c350312"
SCHEMA_TABLES = (
    "quotes",
    "trades",
    "depth",
    "bars",
    "instruments",
    "signals",
    "features",
)


def test_q_schema_v4_carries_complete_bar_provenance() -> None:
    """Schema v4 binds canonical identity and complete bar lineage."""
    source = (ROOT / "q" / "quant.q").read_text(encoding="utf-8")
    assert ".quant.schemaVersion:4" in source
    for name in SCHEMA_TABLES:
        match = re.search(
            rf"^{name}:\(\[.*?\]\)",
            source,
            re.MULTILINE | re.DOTALL,
        )
        assert match is not None, f"{name} schema missing"
        assert "canonicalInstrumentId:" in match.group(0)
    bars = re.search(r"^bars:\(\[.*?\]\)", source, re.MULTILINE | re.DOTALL)
    assert bars is not None
    assert "date:" in bars.group(0)
    assert "canonicalInstrumentId:" in bars.group(0)
    for field in (
        "source",
        "dataVintage",
        "journalSequence",
        "journalEventId",
        "captureSha256",
        "entitlementRef",
        "datasetManifestBytesSha256",
    ):
        assert f"{field}:" in bars.group(0)
    assert ".quant.asSymbol[x 3]" in source
    assert ".quant.asSymbol[x 1]" in source
    assert (
        ".quant.jsonSymbol[d;`canonicalInstrumentId]" in source
    )
    assert ".quant.generationDir" in source
    assert "`generation_conflict" in source
    assert ".quant.ingestBar`.quant.ingestBarJson`.quant.persist" in source
    assert ".quant.testBars" in source
    assert ".quant.testSetCheckpointSchemaVersion" in source
    assert "if[not all (key d) in .quant.barJsonKeys;" in source
    assert "d`journalSequence>9007199254740991" in source
    assert "d`dataVintage>9007199254740991" in source


def test_cpp_ipc_payloads_match_schema_v4() -> None:
    """C++ IPC arity and field order match the q v4 ingest contracts."""
    source = (ROOT / "src" / "kdbx.cpp").read_text(encoding="utf-8")
    assert re.search(r"knk\(\s*14,", source) is not None
    assert re.search(r"knk\(\s*15,", source) is not None
    assert "quote.canonical_instrument_id.empty()" in source
    assert "canonical_instrument_id.empty()" in source
    start = source.index("knk(15,")
    end = source.index('return impl_->CallOk(".quant.ingestBar"', start)
    payload = source[start:end]
    fields = (
        "DateToKxDays(candle.date)",
        "canonical_instrument_id.c_str()",
        "symbol.c_str()",
        "ProviderName(candle.source)",
        "candle.open",
        "candle.high",
        "candle.low",
        "candle.close",
        "candle.volume",
        "candle.provenance_observed_at_ms",
        "candle.journal_sequence",
        "candle.journal_event_id.c_str()",
        "candle.provenance_capture_sha256.c_str()",
        "candle.provenance_entitlement_ref.c_str()",
        "candle.dataset_manifest_bytes_sha256.c_str()",
    )
    positions = [payload.index(field) for field in fields]
    assert positions == sorted(positions)
    assert CANONICAL_ID.startswith("NSE-CASH-")


def test_q_bar_v4_fixture_matches_language_neutral_schema() -> None:
    schema = json.loads((ROOT / "contracts" / "q-bar-v4.schema.json").read_text())
    fixture = json.loads(
        (ROOT / "contracts" / "fixtures" / "q-bar-v4-valid.json").read_text()
    )
    Draft202012Validator(schema).validate(fixture)
    assert schema["required"] == schema["x-field-order"].split(",")
    for field in (
        "captureSha256",
        "entitlementRef",
        "datasetManifestBytesSha256",
        "journalEventId",
        "journalSequence",
        "dataVintage",
        "source",
    ):
        invalid = dict(fixture)
        del invalid[field]
        with pytest.raises(ValidationError, match="required"):
            Draft202012Validator(schema).validate(invalid)
    unknown = dict(fixture)
    unknown["unexpected"] = True
    with pytest.raises(ValidationError, match="unexpected"):
        Draft202012Validator(schema).validate(unknown)
    for field in ("dataVintage", "journalSequence"):
        unsafe = dict(fixture)
        unsafe[field] = 9007199254740992
        with pytest.raises(ValidationError, match="maximum"):
            Draft202012Validator(schema).validate(unsafe)


def run(args: list[str], timeout: int = 90) -> tuple[int, str]:
    """Enforce the QUANT style contract."""
    args = list(args)
    if len(args) > 2 and args[1] == "-c":
        args[2] = "import os\n" + args[2]
    completed = subprocess.run(
        args,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout + completed.stderr


def free_port() -> int:
    """Enforce the QUANT style contract."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class IsolatedQ:
    port: int
    directory: Path
    instance_id: str
    process: subprocess.Popen
    owned: bool = True


def q_runtime_available() -> bool:
    """Gate native-q tests on a runnable CLI with the compiled C API."""
    qhome = os.environ.get("QHOME", "")
    if not qhome or not (Path(qhome) / "bin" / "q").exists():
        return False
    if not QUANT.exists():
        return False
    code, out = run([str(QUANT), "db", "status"], timeout=30)
    return code == 0 and "compiled_c_api=true" in out


@pytest.fixture(scope="module", autouse=True)
def native_q_required_no_skips():
    """Make conditional skips hard failures when native q is required."""
    if os.environ.get("QUANT_NATIVE_Q_REQUIRED") != "1":
        yield
        return

    def fail_instead_of_skip(reason="", allow_module_level=False):
        del allow_module_level
        pytest.fail(f"native q required; refusing to skip: {reason}")

    with mock.patch.object(pytest, "skip", fail_instead_of_skip):
        yield


@pytest.fixture(scope="module")
def isolated_q():
    """Enforce the QUANT style contract."""
    qhome = os.environ.get("QHOME", "")
    if not qhome:
        pytest.skip("KDB-X q runtime not available")
    qbin = Path(qhome) / "bin" / "q"
    if not QUANT.exists():
        pytest.skip("build/quant not present; run cmake build first")
    if not qbin.exists():
        pytest.skip("KDB-X q runtime not available")
    if not PYKX_PYTHON.exists():
        pytest.skip("PyKX interpreter not available")

    port = free_port()
    directory = Path(
        tempfile.mkdtemp(prefix="quant-q-test-", dir=ROOT / "data")
    )
    instance_id = "pytest-" + uuid.uuid4().hex
    password = uuid.uuid4().hex + uuid.uuid4().hex
    auth_file = directory / "ipc.auth"
    auth_file.write_text(f"quant:{password}\n", encoding="utf-8")
    auth_file.chmod(0o600)
    os.environ["Q_TEST_PASSWORD"] = password
    log = open(directory / "q.log", "wb")
    process = subprocess.Popen(
        [
            str(qbin),
            str(ROOT / "q" / "quant.q"),
            "-p",
            f"127.0.0.1:{port}",
            "-U",
            str(auth_file),
            "-hdbRoot",
            str(directory),
            "-instanceId",
            instance_id,
            "-quantBin",
            str(QUANT),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    log.close()
    server = IsolatedQ(port, directory, instance_id, process)

    probe = """
import pykx as kx
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    value = q(".quant.instanceId").py()
    print(value.decode() if isinstance(value, bytes) else value)
""".replace("PORT", str(port))
    deadline = time.time() + 90
    identity = ""
    while time.time() < deadline:
        if process.poll() is not None:
            break
        code, out = run([str(PYKX_PYTHON), "-c", probe], timeout=45)
        if code == 0:
            try:
                identity = out.strip().splitlines()[-1]
                break
            except (ValueError, KeyError, IndexError):
                pass
        time.sleep(0.2)
    if identity != instance_id:
        process.terminate()
        process.wait(timeout=10)
        shutil.rmtree(directory, ignore_errors=True)
        pytest.fail("could not verify isolated q instance identity")

    yield server

    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
    shutil.rmtree(directory, ignore_errors=True)
    os.environ.pop("Q_TEST_PASSWORD", None)


def test_q_uses_explicit_quant_binary(isolated_q):
    """q must retain the selected digest helper after startup."""
    script = """
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    value = q(".quant.commandPath[]").py()
    print(value.decode() if isinstance(value, bytes) else value)
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert Path(out.strip().splitlines()[-1]) == QUANT


def test_cpp_verify_uses_isolated_instance():
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("KDB-X q runtime not available")
    code, out = run([str(QUANT), "db", "verify"], timeout=90)
    assert code == 0, out
    assert "isolated C++ to q round-trip" in out
    assert "instance=quant-test-" in out
    assert '"duplicates":1' in out


def test_pykx_reads_same_events(isolated_q):
    """Enforce the QUANT style contract."""
    script = """
import json
import pykx as kx

def ingest(seq, seq_id, price):
    with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
        q(".quant.ingest", [seq, kx.SymbolAtom(seq_id),
                            kx.SymbolAtom("TEST"),
                            kx.SymbolAtom("NSE-CASH-TEST"),
                            kx.SymbolAtom("UPSTOX"),
                            946684800000000000, 946684800000000001,
                            946684800000000000, 123, price, price - 0.05,
                            price + 0.05, 1000.0, kx.SymbolAtom("ok")])

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
ingest(1, "e1", 100.0)
ingest(3, "e3", 102.0)
ingest(2, "e2", 101.0)
ingest(3, "e3", 102.0)
def jsonable(value):
    # Explicit PyKX->JSON boundary q character data arrives as bytes;
    # decode strictly instead of masking with default=str.
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, dict):
        return {jsonable(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    identity = q(".quant.instanceJson[]").py()
    if isinstance(identity, bytes):
        identity = identity.decode()
    print(json.dumps({"instance": identity,
                      "state": jsonable(q(".quant.state[]").py()),
                      "counts": jsonable(q(".quant.counts[]").py())}))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    report = json.loads(out.strip().splitlines()[-1])
    assert (
        json.loads(report["instance"])["instanceId"] == isolated_q.instance_id
    )
    assert report["state"]["duplicates"] == 1
    assert report["state"]["outOfOrder"] == 1
    assert report["counts"]["quotes"] == 3


def test_q_schema_v4_ingest_carries_canonical_id(isolated_q):
    """Native q stores the primary identity on quotes and bars."""
    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]


def sym(value):
    return kx.SymbolAtom(value)


with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    q(".quant.ingest", [1, sym("e1"), sym("AAA"), sym("NSE-CASH-AAA"),
                         sym("UPSTOX"), 1, 1, 1, 123, 100.0, 99.9, 100.1,
                         1000.0, sym("ok")])
    q(".quant.ingestBar", v4bar(9845, sym("NSE-CASH-AAA"), sym("AAA"), 100.0,
                            101.0, 99.0, 100.0, 1000.0))
    values = {
        "schemaVersion": int(q(".quant.state[]").py()["schemaVersion"]),
        "quoteCols": json.loads(q(".quant.quoteColumnsJson[]").py()),
        "barCols": json.loads(q(".quant.barColumnsJson[]").py()),
        "quoteId": json.loads(q(".quant.firstQuoteCanonicalIdJson[]").py()),
        "barId": json.loads(q(".quant.firstBarCanonicalIdJson[]").py()),
    }
    print(json.dumps(values))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["schemaVersion"] == 4
    assert "canonicalInstrumentId" in report["quoteCols"]
    assert "canonicalInstrumentId" in report["barCols"]
    assert "NSE-CASH-AAA" in report["quoteId"]
    assert "NSE-CASH-AAA" in report["barId"]


def test_q_v4_duplicate_conflicts_json_and_recovery(isolated_q):
    """v4 rejects conflicting vintages and preserves lineage on recovery."""
    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

def text(value):
    if hasattr(value, "py"):
        value = value.py()
    return value.decode() if isinstance(value, bytes) else value

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    first = v4bar(9845, "NSE-CASH-DUP", "DUP", 100.0, 101.0, 99.0, 100.5, 1000.0, 3)
    assert text(q(".quant.ingestBar", first[:8])) == "rejected_shape"
    assert text(q(".quant.ingestBar", first)) == "ok"
    assert text(q(".quant.ingestBar", first)) == "duplicate_identical"
    conflict = v4bar(9845, "NSE-CASH-DUP", "DUP", 101.0, 102.0, 100.0, 101.0, 1000.0, 3)
    assert text(q(".quant.ingestBar", conflict)) == "sequence_conflict"
    vintage = v4bar(9845, "NSE-CASH-DUP", "DUP", 100.0, 101.0, 99.0, 100.0, 1000.0, 4)
    vintage[-1] = kx.SymbolAtom("e" * 64)
    assert text(q(".quant.ingestBar", vintage)) == "bar_vintage_conflict"
    payload = {
        "date": 9847,
        "canonicalInstrumentId": "NSE-CASH-JSON",
        "symbol": "JSON",
        "source": "UPSTOX",
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 1000,
        "dataVintage": 1795754730000,
        "journalSequence": 9007199254740991,
        "journalEventId": "evt-json-max",
        "captureSha256": "c" * 64,
        "entitlementRef": "TEST-ENTITLEMENT",
        "datasetManifestBytesSha256": "d" * 64,
    }
    assert text(q(".quant.ingestBarJson", json.dumps(payload).encode())) == "ok"
    for sequence in (9007199254740992, 9007199254740993):
        unsafe = dict(payload)
        unsafe["journalSequence"] = sequence
        assert text(q(".quant.ingestBarJson", json.dumps(unsafe).encode())) == "rejected_seq"
    unsafe = dict(payload)
    unsafe["dataVintage"] = 9007199254740992
    assert text(q(".quant.ingestBarJson", json.dumps(unsafe).encode())) == "rejected_vintage"
    unknown = dict(payload)
    unknown["unexpected"] = True
    assert text(q(".quant.ingestBarJson", json.dumps(unknown).encode())) == "rejected_shape"
    rejection_by_missing_field = {
        "source": "rejected_source",
        "dataVintage": "rejected_vintage",
        "journalSequence": "rejected_seq",
        "journalEventId": "rejected_eventId",
        "captureSha256": "rejected_capture",
        "entitlementRef": "rejected_entitlement",
        "datasetManifestBytesSha256": "rejected_dataset",
    }
    for field, reason in rejection_by_missing_field.items():
        partial = dict(payload)
        del partial[field]
        assert text(q(".quant.ingestBarJson", json.dumps(partial).encode())) == reason
    rows = q(".quant.testBars[]").py()
    assert [text(x) for x in rows["captureSha256"]] == ["c" * 64, "c" * 64]
    assert [text(x) for x in rows["entitlementRef"]] == ["TEST-ENTITLEMENT", "TEST-ENTITLEMENT"]
    assert [text(x) for x in rows["datasetManifestBytesSha256"]] == ["d" * 64, "d" * 64]
    assert rows["journalSequence"] == [3, 9007199254740991]
    assert [text(x) for x in rows["journalEventId"]] == ["evt-3", "evt-json-max"]
    assert text(q(".quant.persist", "RECOVERY")) == "persisted"
    q(".quant.reset[]")
    assert text(q(".quant.recover", "RECOVERY")) == "recovered"
    restored = q(".quant.testBars[]").py()
    assert [text(x) for x in restored["captureSha256"]] == ["c" * 64, "c" * 64]
    assert [text(x) for x in restored["datasetManifestBytesSha256"]] == ["d" * 64, "d" * 64]
    assert text(q(".quant.ingestBar", first)) == "duplicate_identical"
    cross_date = v4bar(9848, "NSE-CASH-OTHER", "OTHER", 100.0, 101.0, 99.0, 100.0, 1000.0, 3)
    assert text(q(".quant.ingestBar", cross_date)) == "sequence_conflict"
    mixed_a = v4bar(9850, "NSE-CASH-MIX", "MIX", 100.0, 101.0, 99.0, 100.0, 1000.0, 10)
    mixed_b = v4bar(9851, "NSE-CASH-MIX", "MIX", 101.0, 102.0, 100.0, 101.0, 1000.0, 11)
    mixed_b[-1] = kx.SymbolAtom("e" * 64)
    assert text(q(".quant.ingestBar", mixed_a)) == "ok"
    assert text(q(".quant.ingestBar", mixed_b)) == "ok"
    assert text(q(".quant.featureHistory[]")) == "mixed_dataset_vintage"
    assert text(q(".quant.featureTable[]")) == "mixed_dataset_vintage"
    assert text(q(".quant.persist", "RECOVERY")) == "mixed_dataset_vintage"
    print(json.dumps({"v4": True}))
""".replace("PORT", str(isolated_q.port)).replace(
        "RECOVERY", str(isolated_q.directory / "hdb")
    )
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["v4"] is True


def test_q_feature_math_matches_fixture(isolated_q):
    """Enforce the QUANT style contract."""
    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    for i in range(21):
        q(".quant.ingestBar", v4bar(9845 + i, kx.SymbolAtom("NSE-CASH-FIX"),
                                kx.SymbolAtom("FIX"),
                               100.0 + i, 101.0 + i, 99.0 + i,
                               100.0 + i, 1000.0 + i))
    rows = q(".quant.featureTable[]").py()
    print(json.dumps({"ret20": rows["ret20"][0],
                      "vwapDev": rows["vwapDev"][0]}))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    values = json.loads(out.strip().splitlines()[-1])
    assert abs(values["ret20"] - 0.2) < 1e-9
    assert -1.0 < values["vwapDev"] < 1.0


def test_q_daily_vwap_proxy_uses_typical_price(isolated_q):
    """Enforce the QUANT style contract."""
    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    for i in range(21):
        close = 100.0 + i
        q(".quant.ingestBar", v4bar(9845 + i, kx.SymbolAtom("NSE-CASH-VW"),
                                kx.SymbolAtom("VW"),
                               close, close + 6.0, close - 3.0,
                               close, 1000.0 + 10.0 * i))
    rows = q(".quant.featureTable[]").py()
    print(json.dumps({"vwapDev": rows["vwapDev"][0]}))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    q_value = json.loads(out.strip().splitlines()[-1])["vwapDev"]
    weighted = 0.0
    volume = 0.0
    for i in range(1, 21):
        close = 100.0 + i
        size = 1000.0 + 10.0 * i
        typical = ((close + 6.0) + (close - 3.0) + close) / 3.0
        weighted += typical * size
        volume += size
    expected = 120.0 / (weighted / volume) - 1.0
    assert abs(q_value - expected) < 1e-9


def test_python_and_q_vwap_proxy_agree(isolated_q):
    """Enforce the QUANT style contract."""
    from nirnay.research import legacy as research
    rows = []
    for i in range(21):
        close = 100.0 + i
        rows.append(
            {
                "date": f"D{i:03d}",
                "open": close,
                "high": close + 3.0,
                "low": close - 2.0,
                "close": close,
                "volume": 1000.0 + 37.0 * i,
            }
        )
    python_value = research.features(rows, 20)["vwap_dev"]

    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    for i in range(21):
        close = 100.0 + i
        q(".quant.ingestBar", v4bar(9845 + i, kx.SymbolAtom("NSE-CASH-VP"),
                                kx.SymbolAtom("VP"),
                               close, close + 3.0, close - 2.0,
                               close, 1000.0 + 37.0 * i))
    rows = q(".quant.featureTable[]").py()
    print(json.dumps({"vwapDev": rows["vwapDev"][0]}))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    q_value = json.loads(out.strip().splitlines()[-1])["vwapDev"]
    assert abs(q_value - python_value) < 1e-9


def test_point_in_time_features_and_recovery(isolated_q):
    """Enforce the QUANT style contract."""
    script = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

def call(q, fn, *args):
    return q(fn, list(args)) if args else q(fn)

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    for i in range(20):
        q(".quant.ingestBar", v4bar(9845 + i, kx.SymbolAtom("NSE-CASH-FIX"),
                                kx.SymbolAtom("FIX"),
                               100.0 + i, 101.0 + i, 99.0 + i,
                               100.0 + i, 1000.0 + i))
    q(".quant.ingestBar", v4bar(9865, kx.SymbolAtom("NSE-CASH-FIX"),
                            kx.SymbolAtom("FIX"), 120.0, 121.0,
                           119.0, 120.0, 1000.0))
    ns = 9866 * 86400000000000
    q(".quant.ingest", [1, kx.SymbolAtom("e1"), kx.SymbolAtom("FIX"),
                        kx.SymbolAtom("NSE-CASH-FIX"),
                        kx.SymbolAtom("UPSTOX"), ns, ns, ns, 123,
                        120.0, 119.9, 120.1, 1000.0, kx.SymbolAtom("ok")])
    hist = q(".quant.featureHistory[]").py()
    latest = q(".quant.featureTable[]").py()
    asof = q(".quant.asofFeatures[]").py()
    before = q(".quant.counts[]").py()["bars"]
    q(".quant.persist", "CHECKPOINT")
    q(".quant.reset[]")
    recovered = q(".quant.recover", "CHECKPOINT").py()
    after = q(".quant.counts[]").py()["bars"]
    data = {"history_rows": len(hist["date"]),
            "latest_ret20": latest["ret20"][0],
            "asof_ret20": asof["ret20"][0],
            "bars_before": before, "bars_after": after,
            "recovered": recovered.decode() if isinstance(recovered, bytes)
                         else recovered}
    print(json.dumps(data))
""".replace("PORT", str(isolated_q.port)).replace(
        "CHECKPOINT", str(isolated_q.directory / "hdb")
    )
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    data = json.loads(out.strip().splitlines()[-1])
    assert data["history_rows"] == 21
    assert abs(data["latest_ret20"] - 0.2) < 1e-9
    assert abs(data["asof_ret20"] - 0.2) < 1e-9
    assert data["bars_before"] == 21
    assert data["bars_after"] == 21
    assert data["recovered"] == "recovered"


def test_client_tests_reject_non_isolated_service_before_reset(isolated_q):
    """Public test methods fail before mutating a production-mode q."""
    if not q_runtime_available():
        pytest.skip("KDB-X q runtime not available")
    seed = """
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    q(".quant.ingestBar", v4bar(9845, kx.SymbolAtom("NSE-CASH-GUARD"),
                            kx.SymbolAtom("GUARD"),
                            100.0, 101.0, 99.0, 100.0, 1000.0))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", seed])
    assert code == 0, out
    probe = """
import json
import pykx as kx

def jsonable(value):
    # Explicit PyKX->JSON boundary Decode q bytes strictly.
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, dict):
        return {jsonable(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    print(json.dumps({"counts": jsonable(q(".quant.counts[]").py()),
                      "state": jsonable(q(".quant.state[]").py()),
                      "testMode": bool(q(".quant.testMode").py())}))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    before = json.loads(out.strip().splitlines()[-1])
    assert before["counts"]["bars"] == 1
    assert before["testMode"] is False

    rejected = run(
        [str(KDBX_SAFETY_TEST), str(isolated_q.port), str(isolated_q.directory / "ipc.auth")],
        timeout=30,
    )
    assert rejected[0] == 0, rejected[1]
    assert "rejected_before_reset" in rejected[1]

    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1]) == before


def test_production_service_unchanged(isolated_q):
    """Isolated verification must not mutate a running production-mode q."""
    if not q_runtime_available():
        pytest.skip("KDB-X q runtime not available")
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    print(json.dumps(q(".quant.counts[]").py()))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    counts_before = json.loads(out.strip().splitlines()[-1])
    verified = run([str(QUANT), "db", "verify"], timeout=90)
    assert verified[0] == 0, verified[1]
    benchmarked = run([str(QUANT), "db", "benchmark"], timeout=180)
    assert benchmarked[0] == 0, benchmarked[1]
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    counts_after = json.loads(out.strip().splitlines()[-1])
    assert counts_before == counts_after


def test_benchmark_is_isolated():
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("KDB-X q runtime not available")
    code, out = run([str(QUANT), "db", "benchmark"], timeout=180)
    assert code == 0, out
    assert "instance=quant-test-" in out
    p99 = re.search(r"ingest_p99_ms=([0-9.]+)", out)
    assert p99 is not None and float(p99.group(1)) > 0.0


def start_private_q(
    directory: Path, instance_id: str
) -> tuple[int, subprocess.Popen]:
    """Enforce the QUANT style contract."""
    qhome = os.environ.get("QHOME", "")
    qbin = Path(qhome) / "bin" / "q"
    port = free_port()
    password = uuid.uuid4().hex + uuid.uuid4().hex
    auth_file = directory / (instance_id + ".auth")
    auth_file.write_text(f"quant:{password}\n", encoding="utf-8")
    auth_file.chmod(0o600)
    os.environ["Q_TEST_PASSWORD"] = password
    log = open(directory / (instance_id + ".log"), "wb")
    process = subprocess.Popen(
        [
            str(qbin),
            str(ROOT / "q" / "quant.q"),
            "-p",
            f"127.0.0.1:{port}",
            "-U",
            str(auth_file),
            "-hdbRoot",
            str(directory),
            "-instanceId",
            instance_id,
            "-quantBin",
            str(QUANT),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    log.close()
    return port, process


def wait_for_q(port: int, process: subprocess.Popen) -> None:
    """Enforce the QUANT style contract."""
    probe = """
import pykx as kx
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    print(q(".quant.instanceId").py())
""".replace("PORT", str(port))
    deadline = time.time() + 90
    while time.time() < deadline and process.poll() is None:
        if run([str(PYKX_PYTHON), "-c", probe], timeout=45)[0] == 0:
            return
        time.sleep(0.2)
    pytest.fail("private q process did not become ready")


def stop_private_q(process: subprocess.Popen) -> None:
    """Enforce the QUANT style contract."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def test_new_process_checkpoint_recovery():
    """A second q process must rebuild analytical state from a checkpoint.

    Both processes are private to this test. It is SKIPPED, not passed, when
    the native q runtime is unavailable; portable CI cannot certify q.
    """
    if not q_runtime_available():
        pytest.skip(
            "native q runtime unavailable; new-process recovery SKIPPED"
        )
    if not QUANT.exists() or not PYKX_PYTHON.exists():
        pytest.skip("build or PyKX interpreter unavailable")
    original_password = os.environ.get("Q_TEST_PASSWORD")
    directory = Path(
        tempfile.mkdtemp(prefix="quant-restart-", dir=ROOT / "data")
    )
    hdb = directory / "hdb"
    first_id = "pytest-first-" + uuid.uuid4().hex
    first_port, first = start_private_q(directory, first_id)
    try:
        wait_for_q(first_port, first)
        seed = """
import json
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    assert q(".quant.instanceId").py().decode() == INSTANCE
    q(".quant.reset[]")
    for i in range(21):
        close = 100.0 + i
        q(".quant.ingestBar", v4bar(9845 + i, kx.SymbolAtom("NSE-CASH-REC"),
                                kx.SymbolAtom("REC"),
                               close, close + 3.0, close - 2.0,
                               close, 1000.0 + i))
    q(".quant.persist", str(HDB))
    print(json.dumps(q(".quant.counts[]").py()))
"""
        seed = seed.replace("PORT", str(first_port))
        seed = seed.replace("INSTANCE", json.dumps(first_id))
        seed = seed.replace("HDB", json.dumps(str(hdb)))
        code, out = run([str(PYKX_PYTHON), "-c", seed])
        assert code == 0, out
        before = json.loads(out.strip().splitlines()[-1])
    finally:
        stop_private_q(first)

    second_id = "pytest-restart-" + uuid.uuid4().hex
    second_port, restarted = start_private_q(directory, second_id)
    try:
        wait_for_q(second_port, restarted)
        probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    assert q(".quant.instanceId").py().decode() == INSTANCE
    status = q(".quant.recover", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"recovered": status,
                      "counts": q(".quant.counts[]").py()}))
"""
        probe = probe.replace("PORT", str(second_port))
        probe = probe.replace("INSTANCE", json.dumps(second_id))
        probe = probe.replace("HDB", json.dumps(str(hdb)))
        recovered = ""
        for _ in range(50):
            code, out = run([str(PYKX_PYTHON), "-c", probe], timeout=45)
            if code == 0:
                recovered = out
                break
            time.sleep(0.2)
        assert recovered, "second q process could not recover the checkpoint"
        payload = json.loads(recovered.strip().splitlines()[-1])
        assert payload["recovered"] == "recovered"
        after = payload["counts"]
        assert after["bars"] == before["bars"]
        assert after["quotes"] == before["quotes"]
    finally:
        stop_private_q(restarted)
        shutil.rmtree(directory, ignore_errors=True)
        if original_password is None:
            os.environ.pop("Q_TEST_PASSWORD", None)
        else:
            os.environ["Q_TEST_PASSWORD"] = original_password


def test_v3_checkpoint_is_rejected_without_migration(isolated_q):
    """Schema v4 never infers provenance for a v3 checkpoint."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; v3 rejection test SKIPPED")
    hdb = isolated_q.directory / "hdb-v3"
    script = """
import json
import pykx as kx

def text(value):
    if hasattr(value, "py"):
        value = value.py()
    return value.decode() if isinstance(value, bytes) else value

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    assert text(q(".quant.persist", str(HDB))) == "persisted"
    assert text(q(".quant.testSetCheckpointSchemaVersion", str(HDB), 3)) == "ok"
    status = text(q(".quant.recover", str(HDB)))
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port)).replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"] == "invalid_checkpoint"


def test_interrupted_checkpoint_is_rejected(isolated_q):
    """A checkpoint without its committed manifest must not be accepted."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; generation test SKIPPED")
    hdb = isolated_q.directory / "hdb-incomplete"
    script = """
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.persist", str(HDB))
""".replace("PORT", str(isolated_q.port)).replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    generations = sorted(hdb.glob("gen-*"))
    assert len(generations) == 1
    (generations[0] / "manifest").unlink()

    probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    status = q(".quant.recover", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port)).replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"] == (
        "invalid_checkpoint"
    )


def test_same_row_count_corruption_is_rejected(isolated_q):
    """A changed component with unchanged row count must fail digest checks."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; generation test SKIPPED")
    hdb = isolated_q.directory / "hdb-corrupt"
    script = """
import pykx as kx

def v4bar(date, cid, symbol, o, h, l, c, v, seq=None):
    if seq is None:
        seq = date
    return [date, kx.SymbolAtom(cid), kx.SymbolAtom(symbol),
            kx.SymbolAtom("UPSTOX"), o, h, l, c, v,
            1795754730000, seq, kx.SymbolAtom(f"evt-{seq}"),
            kx.SymbolAtom("c" * 64),
            kx.SymbolAtom("TEST-ENTITLEMENT"),
            kx.SymbolAtom("d" * 64)]

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.reset[]")
    q(".quant.ingestBar", v4bar(9845, kx.SymbolAtom("NSE-CASH-COR"),
                            kx.SymbolAtom("COR"),
                           100.0, 103.0, 99.0, 102.0, 1000.0))
    q(".quant.persist", str(HDB))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    generation = sorted(hdb.glob("gen-*"))[0]
    original = (generation / "bars").read_bytes()
    tampered = original.replace(b"d", b"e")
    (generation / "bars").write_bytes(tampered)
    assert (generation / "bars").stat().st_size == len(original)

    probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    status = q(".quant.recover", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port))
    probe = probe.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"] == (
        "invalid_checkpoint"
    )


def test_generation_directory_cannot_be_reused(isolated_q):
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; generation test SKIPPED")
    hdb = isolated_q.directory / "hdb-conflict"
    hdb.mkdir(parents=True)
    (hdb / "gen-1").mkdir()
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    status = q(".quant.persist", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"] == (
        "generation_conflict"
    )


def test_ordinary_historical_load_verifies_manifest(isolated_q):
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; verified load SKIPPED")
    hdb = isolated_q.directory / "hdb-loadverify"
    script = """
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.persist", str(HDB))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    generation = sorted(hdb.glob("gen-*"))[0]
    (generation / "bars").write_bytes(b"corrupted")
    probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    status = q(".quant.historicalJson", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port))
    probe = probe.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"].strip('"') == (
        "invalid_checkpoint"
    )


def test_generation_survives_reset_and_advances(isolated_q):
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; generation test SKIPPED")
    hdb = isolated_q.directory / "hdb-reset"
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    q(".quant.persist", str(HDB))
    q(".quant.reset[]")
    q(".quant.persist", str(HDB))
    print(json.dumps(q(".quant.currentGeneration", str(HDB)).py()))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1]) == 2
    assert len(sorted(hdb.glob("gen-*"))) == 2


def test_orphan_staging_generation_is_removed(isolated_q):
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; orphan test SKIPPED")
    hdb = isolated_q.directory / "hdb-orphan"
    hdb.mkdir(parents=True)
    (hdb / "gen-1.staging").mkdir()
    probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    removed = q(".quant.recoverOrphans", str(HDB)).py()
    print(json.dumps({"removed": int(removed)}))
""".replace("PORT", str(isolated_q.port))
    probe = probe.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["removed"] == 1
    assert not (hdb / "gen-1.staging").exists()


def test_writer_lock_blocks_concurrent_persist(isolated_q):
    """Enforce the QUANT style contract."""
    if not q_runtime_available():
        pytest.skip("native q runtime unavailable; writer lock SKIPPED")
    hdb = isolated_q.directory / "hdb-lock"
    hdb.mkdir(parents=True)
    (hdb / ".writer.lock").mkdir()
    probe = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    status = q(".quant.persist", str(HDB)).py()
    if isinstance(status, bytes):
        status = status.decode()
    print(json.dumps({"status": status}))
""".replace("PORT", str(isolated_q.port))
    probe = probe.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", probe])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["status"] == "writer_busy"


def test_safe_path_grammar(isolated_q):
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    values = {
        "valid": bool(q(".quant.safePath", "/tmp/quant-safe").py()),
        "space": bool(q(".quant.safePath", "/tmp/quant safe").py()),
        "traversal": bool(q(".quant.safePath", "/tmp/../quant").py()),
        "semicolon": bool(q(".quant.safePath", "/tmp/a;b").py()),
    }
    print(json.dumps(values))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    result = json.loads(out.strip().splitlines()[-1])
    assert result == {
        "valid": True,
        "space": False,
        "traversal": False,
        "semicolon": False,
    }


def test_stale_writer_lock_recovery(isolated_q):
    import subprocess

    hdb = isolated_q.directory / "hdb-stale-lock"
    lock = hdb / ".writer.lock"
    lock.mkdir(parents=True)
    host = subprocess.check_output(["hostname"], text=True).strip()
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    owner = LOCK + "/owner"
    q(".quant.testSetOwner", owner, {"pid": 999999, "host": HOST, "token": "", "createdMs": "2026.01.01D00:00:00.000000000"})
    recovered = q('.quant.staleLockRecovery["' + HDB + '"]').py()
    q('.quant.testMakeLock["' + HDB + '"]')
    q(".quant.testSetOwner", owner, {"pid": 999999, "host": "other-host", "token": "", "createdMs": "2026.01.01D00:00:00.000000000"})
    rejected = q('.quant.staleLockRecovery["' + HDB + '"]').py()
    print(json.dumps({"recovered": str(recovered).lower(),
                      "foreign": str(rejected).lower()}))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    script = script.replace("LOCK", json.dumps(str(lock)))
    script = script.replace("HOST", json.dumps(host))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    values = json.loads(out.strip().splitlines()[-1])
    assert values["recovered"] == "true"
    assert values["foreign"] == "false"
    assert lock.exists()


def test_sha256_digest_is_canonical(isolated_q):
    fixture = isolated_q.directory / "abc.bin"
    fixture.write_bytes(b"abc")
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    digest = q('.quant.fileDigest["' + PATH + '"]').py()
    print(json.dumps({"digest": digest.decode() if isinstance(digest, bytes) else digest}))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("PATH", json.dumps(str(fixture)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    result = json.loads(out.strip().splitlines()[-1])
    assert result["digest"] == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_orphan_lock_is_explicit(isolated_q):
    hdb = isolated_q.directory / "hdb-orphan"
    lock = hdb / ".writer.lock"
    lock.mkdir(parents=True)
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    state = q('.quant.lockState["' + HDB + '"]').py()
    acquired = q('.quant.writerAcquire["' + HDB + '"]').py()
    print(json.dumps({
        "state": state.decode() if isinstance(state, bytes) else state,
        "acquired": str(bool(acquired)).lower(),
    }))
""".replace("PORT", str(isolated_q.port))
    script = script.replace("HDB", json.dumps(str(hdb)))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    result = json.loads(out.strip().splitlines()[-1])
    assert result["state"] == "orphan"
    assert result["acquired"] == "false"
    assert lock.exists()


def test_orphan_cleanup_rejects_unsafe_names(isolated_q):
    script = """
import json
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    values = {
        "valid": bool(q('.quant.stagingNameValid["gen-1.staging"]').py()),
        "meta": bool(q('.quant.stagingNameValid["bad;rm -rf /"]').py()),
        "traversal": bool(q('.quant.stagingNameValid["gen-../staging"]').py()),
    }
    print(json.dumps(values))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1]) == {
        "valid": True,
        "meta": False,
        "traversal": False,
    }


def test_sequence_conflict_detection(isolated_q):
    script = """
import json
import pykx as kx


def sym(value):
    return kx.SymbolAtom(value)


with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    base = [1, sym("e1"), sym("AAA"), sym("NSE-CASH-AAA"), sym("UPSTOX"),
            1, 1, 1, 1, 100.0, 99.9, 100.1, 1000.0, sym("ok")]
    q(".quant.reset[]")
    first = q(".quant.ingest", base).py()
    first_count = q(".quant.counts[]").py()["quotes"]
    retry = q(".quant.ingest", base).py()
    retry_count = q(".quant.counts[]").py()["quotes"]
    changed = list(base)
    changed[1] = sym("e2")
    changed[9] = 200.0
    conflict = q(".quant.ingest", changed).py()
    conflict_count = q(".quant.counts[]").py()["quotes"]
    state = q(".quant.state[]").py()
    values = {
        "first": first.decode() if isinstance(first, bytes) else first,
        "retry": retry.decode() if isinstance(retry, bytes) else retry,
        "conflict": (conflict.decode() if isinstance(conflict, bytes)
                     else conflict),
        "counts": [first_count, retry_count, conflict_count],
        "duplicates": state["duplicates"],
    }
    print(json.dumps(values))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    result = json.loads(out.strip().splitlines()[-1])
    assert result["first"] == "ok"
    assert result["retry"] == "duplicate_identical"
    assert result["conflict"] == "sequence_conflict"
    assert result["counts"] == [1, 1, 1]
    assert result["duplicates"] == 1


def test_executable_allowlist_and_secure_temp(isolated_q):
    script = """
import json
import os
import pykx as kx

with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    values = {
        "absolute": bool(q('.quant.safeExecutable["/usr/bin/q"]').py()),
        "spaces": bool(q('.quant.safeExecutable["/tmp/my q"]').py()),
        "traversal": bool(q('.quant.safeExecutable["/tmp/../q"]').py()),
    }
    print(json.dumps(values))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1]) == {
        "absolute": True,
        "spaces": False,
        "traversal": False,
    }
    temp_dir = ROOT / "data" / "cache" / "qtmp"
    assert temp_dir.is_dir()
    created = subprocess.run(
        [str(QUANT), "mktemp", "reviewtest"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    path = Path(created)
    assert path.exists() and path.resolve().parent == temp_dir
    mode = path.stat().st_mode & 0o777
    assert mode == 0o600
    path.unlink()


def test_ipc_rejects_invalid_credentials_and_raw_evaluation(isolated_q):
    script = """
import json
import pykx as kx

result = {}
try:
    with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password="definitely-wrong") as q:
        q(".quant.instanceJson")
except Exception as exc:
    result["invalid_credentials_rejected"] = type(exc).__name__
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    for expression in ('1+1', 'system "pwd"', '.quant.recoverOrphanLock["/tmp"]'):
        try:
            q(expression)
        except Exception as exc:
            result[expression] = type(exc).__name__
print(json.dumps(result))
""".replace("PORT", str(isolated_q.port))
    code, out = run([str(PYKX_PYTHON), "-c", script])
    assert code == 0, out
    result = json.loads(out.strip().splitlines()[-1])
    assert result["invalid_credentials_rejected"]
    assert len(result) == 4


def test_two_live_writers_are_fenced(isolated_q):
    qhome = os.environ.get("QHOME", "")
    qbin = Path(qhome) / "bin" / "q"
    original_password = os.environ["Q_TEST_PASSWORD"]
    port = free_port()
    password = uuid.uuid4().hex + uuid.uuid4().hex
    auth_file = isolated_q.directory / "writer-b.auth"
    auth_file.write_text(f"quant:{password}\n", encoding="utf-8")
    auth_file.chmod(0o600)
    os.environ["Q_TEST_PASSWORD"] = password
    hdb = isolated_q.directory / "hdb-live-writer"
    hdb.mkdir()
    log = open(isolated_q.directory / "writer-b.log", "wb")
    process = subprocess.Popen(
        [
            str(qbin),
            str(ROOT / "q" / "quant.q"),
            "-p",
            f"127.0.0.1:{port}",
            "-U",
            str(auth_file),
            "-hdbRoot",
            str(isolated_q.directory),
            "-instanceId",
            "pytest-writer-b-" + uuid.uuid4().hex,
            "-quantBin",
            str(QUANT),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    log.close()
    try:
        wait_for_q(port, process)
        acquired = """
import pykx as kx
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=ORIGINAL) as q:
    assert q(".quant.writerAcquire", str(HDB)).py()
""".replace("PORT", str(isolated_q.port)).replace("HDB", json.dumps(str(hdb))).replace("ORIGINAL", json.dumps(original_password))
        code, out = run([str(PYKX_PYTHON), "-c", acquired])
        assert code == 0, out
        contended = """
import pykx as kx
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=os.environ["Q_TEST_PASSWORD"]) as q:
    print(q(".quant.persist", str(HDB)).py())
""".replace("PORT", str(port)).replace("HDB", json.dumps(str(hdb)))
        code, out = run([str(PYKX_PYTHON), "-c", contended])
        assert code == 0, out
        assert out.strip().splitlines()[-1].strip('"') == "writer_busy"
        released = """
import pykx as kx
with kx.SyncQConnection(host="127.0.0.1", port=PORT, username="quant", password=ORIGINAL) as q:
    q(".quant.writerRelease", str(HDB))
""".replace("PORT", str(isolated_q.port)).replace("HDB", json.dumps(str(hdb))).replace("ORIGINAL", json.dumps(original_password))
        code, out = run([str(PYKX_PYTHON), "-c", released])
        assert code == 0, out
        code, out = run([str(PYKX_PYTHON), "-c", contended])
        assert code == 0, out
        assert out.strip().splitlines()[-1].strip('"') == "persisted"
    finally:
        stop_private_q(process)
        os.environ["Q_TEST_PASSWORD"] = original_password
