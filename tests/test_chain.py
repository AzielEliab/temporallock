"""Chain linking, verify, append-only, corrections."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from temporallock.chain import Chain
from temporallock.errors import AppendOnlyError, ChainError, ReceiptError
from temporallock.hashing import GENESIS_PREV_HASH
from temporallock.receipt import Receipt


def _genesis(path: Path) -> Chain:
    return Chain.genesis(
        path,
        summary="g",
        evidence="e0",
        confidence=1.0,
        timestamp="2026-07-01T00:00:00Z",
    )


def test_second_receipt_prev_hash_equals_first_hash(tmp_path: Path) -> None:
    chain = _genesis(tmp_path / "c.jsonl")
    first = chain[0]
    second = chain.append("next", evidence="e1", confidence=0.5, timestamp="2026-07-01T00:01:00Z")
    assert second.prev_hash == first.hash
    assert first.prev_hash == GENESIS_PREV_HASH
    assert chain.verify().ok


def test_tampering_summary_without_rehash_fails_verify(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    chain = _genesis(path)
    chain.append("two", evidence="e1", timestamp="2026-07-01T00:01:00Z")
    lines = path.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[0])
    obj["summary"] = "TAMPERED"
    lines[0] = json.dumps(obj, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    loaded = Chain.load(path)
    result = loaded.verify()
    assert not result.ok
    assert result.errors


def test_tampering_middle_prev_hash_fails_verify(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    chain = _genesis(path)
    chain.append("two", evidence="e1", timestamp="2026-07-01T00:01:00Z")
    chain.append("three", evidence="e2", timestamp="2026-07-01T00:02:00Z")
    lines = path.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[1])
    obj["prev_hash"] = "ab" * 32
    lines[1] = json.dumps(obj, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    loaded = Chain.load(path)
    result = loaded.verify()
    assert not result.ok
    assert any("prev_hash" in e or "hash" in e for e in result.errors)


def test_cannot_modify_or_delete_chain(tmp_path: Path) -> None:
    chain = _genesis(tmp_path / "c.jsonl")
    chain.append("two", evidence="e1")
    with pytest.raises(AppendOnlyError):
        chain.pop()
    with pytest.raises(AppendOnlyError):
        chain.clear()
    with pytest.raises(AppendOnlyError):
        chain.remove(chain[0])
    with pytest.raises(AppendOnlyError):
        chain.insert(0, chain[0])
    with pytest.raises(AppendOnlyError):
        chain[0] = chain[0]
    with pytest.raises(AppendOnlyError):
        del chain[0]
    with pytest.raises(AppendOnlyError):
        chain.reverse()


def test_correction_is_new_receipt_old_still_verifies(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    chain = _genesis(path)
    original = chain[0]
    original_hash = original.hash
    original_summary = original.summary
    chain.append(
        summary=f"re: {original.hash} the count was 3 not 2",
        evidence="recount of the same notebook page",
        confidence=0.8,
    )
    assert original.hash == original_hash
    assert original.summary == original_summary
    assert len(chain) == 2
    assert chain[1].prev_hash == original.hash
    assert "re:" in chain[1].summary
    assert chain.verify().ok
    reloaded = Chain.load(path)
    assert reloaded.verify().ok
    assert reloaded[0].hash == original_hash


def test_genesis_on_existing_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _genesis(path)
    with pytest.raises(ChainError):
        Chain.genesis(path, summary="again", evidence="nope")


def test_append_require_existing_on_empty_raises(tmp_path: Path) -> None:
    chain = Chain((), path=tmp_path / "missing.jsonl")
    with pytest.raises(ChainError):
        chain.append("s", evidence="e", require_existing=True)


def test_sec049_acknowledged_append_is_fsynced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SEC-049: a returned receipt has been fsynced, and a reload still has it."""
    path = tmp_path / "c.jsonl"
    calls: list[str] = []
    real_fsync = os.fsync

    def _wrap(fd: int) -> None:
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            target = ""
        calls.append(target)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _wrap)
    chain = _genesis(path)
    assert any(str(path) == target for target in calls)
    loaded = Chain.load(path)
    assert len(loaded) == 1
    assert loaded[0].hash == chain[0].hash
    assert loaded.verify().ok

    calls.clear()
    second = chain.append("kept", evidence="e1", timestamp="2026-07-01T00:01:00Z")
    assert any(str(path) == target for target in calls)
    reloaded = Chain.load(path)
    assert [rec.hash for rec in reloaded] == [chain[0].hash, second.hash]
    assert reloaded.verify().ok


def test_sec049_power_loss_before_fsync_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SEC-049: fsync failure is an incomplete commit, not an acknowledged receipt."""
    path = tmp_path / "c.jsonl"
    chain = _genesis(path)
    before = path.read_bytes()
    acknowledged = chain[0].hash

    def _boom(_fd: int) -> None:
        raise OSError("simulated power loss before durable commit")

    monkeypatch.setattr(os, "fsync", _boom)
    with pytest.raises(ChainError, match="incomplete commit"):
        chain.append("lost", evidence="nope", timestamp="2026-07-01T00:01:00Z")
    assert len(chain) == 1
    assert chain[0].hash == acknowledged
    assert path.read_bytes() == before
    loaded = Chain.load(path)
    assert len(loaded) == 1
    assert loaded[0].hash == acknowledged
    assert loaded.verify().ok


def test_sec049_torn_tail_keeps_acknowledged_receipts(tmp_path: Path) -> None:
    """SEC-049: a crash torn line does not hide receipts that already committed."""
    path = tmp_path / "c.jsonl"
    chain = _genesis(path)
    path.write_bytes(path.read_bytes() + b'{"torn":')
    loaded = Chain.load(path)
    assert len(loaded) == 1
    assert loaded[0].hash == chain[0].hash
    result = loaded.verify()
    assert not result.ok
    assert any("incomplete commit" in err for err in result.errors)
    with pytest.raises(ChainError, match="incomplete commit"):
        loaded.append("after", evidence="e", timestamp="2026-07-01T00:01:00Z")
    assert path.read_bytes().endswith(b'{"torn":')
    broken = tmp_path / "mid.jsonl"
    broken.write_text('{"not": json}\n{"also": "no"}\n', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        Chain.load(broken)


def test_sec054_wrong_genesis_rejected_partial_needs_anchor() -> None:
    """SEC-054: full-chain mode rejects a wrong genesis; a suffix needs an anchor."""
    anchor = "ab" * 32
    first = Receipt.create(
        summary="partial",
        evidence="suffix",
        confidence=1.0,
        timestamp="2026-07-01T00:00:00Z",
        prev_hash=anchor,
    )
    second = Receipt.create(
        summary="next",
        evidence="more",
        confidence=1.0,
        timestamp="2026-07-01T00:01:00Z",
        prev_hash=first.hash,
    )
    chain = Chain((first, second))

    full = chain.verify()
    assert not full.ok
    assert any("index 0" in err and "genesis" in err for err in full.errors)

    wrong = chain.verify(anchor="cd" * 32)
    assert not wrong.ok
    assert any("index 0" in err and "anchor" in err for err in wrong.errors)

    partial = chain.verify(anchor=anchor)
    assert partial.ok
    assert partial.errors == []

    genesis = Receipt.create(
        summary="g",
        evidence="e",
        confidence=1.0,
        timestamp="2026-07-01T00:00:00Z",
    )
    assert genesis.prev_hash == GENESIS_PREV_HASH
    assert Chain((genesis,)).verify().ok
    anchored_genesis = Chain((genesis,)).verify(anchor=GENESIS_PREV_HASH)
    assert anchored_genesis.ok
    refused = Chain((genesis,)).verify(anchor=anchor)
    assert not refused.ok
