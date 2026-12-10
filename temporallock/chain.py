"""Append-only timeslate lattice (receipt chain + StaticClock bind).

``chain.append(...)`` only. No modify, no delete. Corrections and
disputes are new receipts. Divergent chains (forks) are valid and
detectable; this module does not pick a winner. A decreasing
StaticClock click_index is a rollback and is refused.
"""

from __future__ import annotations

import errno
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from temporallock.errors import AppendOnlyError, ChainError
from temporallock.hashing import GENESIS_PREV_HASH
from temporallock.receipt import Receipt
from temporallock.timeslate import LatticeResult, bind_timeslate, verify_lattice


@dataclass(frozen=True)
class VerifyResult:
    """Result of walking a chain: hashes and links, nothing interpretive."""

    ok: bool
    length: int
    first_hash: str | None
    last_hash: str | None
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Fork:
    """A prev_hash with more than one child. Forks are allowed."""

    prev_hash: str
    child_hashes: tuple[str, ...]


def detect_forks(receipts: Sequence[Receipt]) -> list[Fork]:
    """Find prev_hash values that have more than one child.

    Does not pick a winner. Order of forks follows first appearance of
    the parent hash; child hashes follow receipt order.
    """
    children: dict[str, list[str]] = {}
    order: list[str] = []
    for rec in receipts:
        if rec.prev_hash not in children:
            order.append(rec.prev_hash)
            children[rec.prev_hash] = []
        children[rec.prev_hash].append(rec.hash)
    return [
        Fork(prev_hash=ph, child_hashes=tuple(children[ph]))
        for ph in order
        if len(children[ph]) > 1
    ]


def _receipt_json_line(receipt: Receipt) -> str:
    """One JSONL line. Confidence stored as a JSON number; hash included.

    This is the *file* encoding, not the canonical hash encoding.
    """
    body = receipt.to_dict()
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _require_anchor(anchor: str) -> str:
    if (
        not isinstance(anchor, str)
        or len(anchor) != 64
        or any(c not in "0123456789abcdef" for c in anchor)
    ):
        raise ChainError("trusted anchor must be 64 lowercase hex characters")
    return anchor


def _fsync_dir(directory: Path) -> None:
    """Sync the directory entry that names the chain file.

    File-data sync does not cover a newly created name. Platforms that
    cannot sync a directory are left as they are; the file data was
    already synced.
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            unsupported = {
                errno.EINVAL,
                errno.EOPNOTSUPP,
                getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
            }
            if exc.errno in unsupported:
                return
            raise
    finally:
        os.close(fd)


def _discard_unacked_tail(path: Path, before: int) -> None:
    """Drop bytes past ``before``. Earlier lines stay."""
    with path.open("ab") as fh:
        fh.truncate(before)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


def _incomplete_commit(exc: OSError) -> ChainError:
    detail = exc.strerror or str(exc)
    return ChainError(f"incomplete commit: receipt was not acknowledged ({detail})")


def _append_line(path: Path, receipt: Receipt) -> None:
    """Append one JSONL line and fsync it before returning.

    The line is acknowledged only after ``os.fsync`` on the file (and
    the parent directory) returns. If either sync fails, the new tail is
    discarded and ``ChainError`` reports an incomplete commit. Earlier
    lines are not rewritten. Mode ``ab`` never rewrites those bytes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (_receipt_json_line(receipt) + "\n").encode("utf-8")
    with path.open("ab") as fh:
        before = fh.tell()
        fh.write(payload)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError as exc:
            fh.truncate(before)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
            raise _incomplete_commit(exc) from exc
    try:
        _fsync_dir(path.parent)
    except OSError as exc:
        _discard_unacked_tail(path, before)
        raise _incomplete_commit(exc) from exc


class Chain:
    """In-memory and/or JSONL-backed append-only sequence of receipts."""

    def __init__(
        self,
        receipts: Sequence[Receipt] | None = None,
        path: str | Path | None = None,
    ) -> None:
        self._receipts: tuple[Receipt, ...] = tuple(receipts or ())
        self._path: Path | None = Path(path) if path is not None else None
        # A trailing torn line is not a receipt. Earlier lines stay loaded.
        self._incomplete_commit = False

    @property
    def path(self) -> Path | None:
        return self._path

    def __len__(self) -> int:
        return len(self._receipts)

    def __iter__(self) -> Iterator[Receipt]:
        return iter(self._receipts)

    def __getitem__(self, index: int) -> Receipt:
        return self._receipts[index]

    def __bool__(self) -> bool:
        return bool(self._receipts)

    def _refuse(self, action: str) -> None:
        raise AppendOnlyError(
            f"cannot {action}: TemporalLock is append-only; "
            "record a correction as a new receipt"
        )

    def pop(self, *args: object, **kwargs: object) -> None:
        self._refuse("pop")

    def insert(self, *args: object, **kwargs: object) -> None:
        self._refuse("insert")

    def remove(self, *args: object, **kwargs: object) -> None:
        self._refuse("remove")

    def clear(self) -> None:
        self._refuse("clear")

    def reverse(self) -> None:
        self._refuse("reverse")

    def __setitem__(self, *args: object, **kwargs: object) -> None:
        self._refuse("replace")

    def __delitem__(self, *args: object, **kwargs: object) -> None:
        self._refuse("delete")

    @classmethod
    def load(cls, path: str | Path) -> "Chain":
        """Read a JSONL file (core fields). Extra keys are ignored.

        A trailing line that is not JSON is an incomplete commit: earlier
        receipts are kept and ``verify()`` reports it. A broken line
        earlier in the file still raises. This does not rewrite the file.
        Call ``verify()`` to check hashes and links.
        """
        path = Path(path)
        receipts: list[Receipt] = []
        incomplete = False
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            nonempty = [line.strip() for line in text.splitlines() if line.strip()]
            for index, line in enumerate(nonempty):
                try:
                    receipts.append(Receipt.from_dict(json.loads(line)))
                except json.JSONDecodeError:
                    # Only a torn tail is an incomplete commit. A broken
                    # line earlier in the file is still corruption.
                    if index == len(nonempty) - 1:
                        incomplete = True
                        break
                    raise
        chain = cls(receipts, path=path)
        chain._incomplete_commit = incomplete
        return chain

    @classmethod
    def genesis(
        cls,
        path: str | Path,
        *,
        summary: str,
        evidence: str,
        confidence: float = 1.0,
        timestamp: str | None = None,
        staticclock_click: str | None = None,
        click_index: int | None = None,
        click_payload: Mapping[str, Any] | None = None,
    ) -> "Chain":
        """Create the first timeslate in a new JSONL file. File must be absent or empty."""
        path = Path(path)
        if path.exists() and path.stat().st_size > 0:
            raise ChainError(f"chain already exists: {path}; use append")
        chain = cls((), path=path)
        chain.append(
            summary=summary,
            evidence=evidence,
            confidence=confidence,
            timestamp=timestamp,
            staticclock_click=staticclock_click,
            click_index=click_index,
            click_payload=click_payload,
        )
        return chain

    def append(
        self,
        summary: str,
        evidence: str,
        confidence: float = 1.0,
        timestamp: str | None = None,
        *,
        require_existing: bool = False,
        staticclock_click: str | None = None,
        click_index: int | None = None,
        click_payload: Mapping[str, Any] | None = None,
        bind_lattice: bool = True,
    ) -> Receipt:
        """Append a new timeslate. First receipt is genesis (prev_hash = 64 zeros).

        If ``require_existing`` is true (CLI ``append``), the chain must
        already contain at least one receipt. A decreasing StaticClock
        ``click_index`` is a rollback and raises ``LatticeError``.

        When a path is set, the receipt is acknowledged only after the
        line is fsynced. A failed sync raises ``ChainError`` (incomplete
        commit) and leaves this chain unchanged.
        """
        if self._incomplete_commit:
            raise ChainError(
                "incomplete commit: trailing line is not a receipt; not appending after it"
            )
        if require_existing and not self._receipts:
            raise ChainError("chain does not exist or is empty; use genesis")
        prev_rec = self._receipts[-1] if self._receipts else None
        prev = prev_rec.hash if prev_rec is not None else GENESIS_PREV_HASH
        receipt = Receipt.create(
            summary=summary,
            evidence=evidence,
            confidence=confidence,
            timestamp=timestamp,
            prev_hash=prev,
        )
        if bind_lattice:
            receipt = bind_timeslate(
                receipt,
                prev=prev_rec,
                staticclock_click=staticclock_click,
                click_index=click_index,
                click_payload=click_payload,
            )
        if self._path is not None:
            _append_line(self._path, receipt)
        self._receipts = self._receipts + (receipt,)
        return receipt

    def verify(self, *, anchor: str | None = None) -> VerifyResult:
        """Walk the chain. Check each hash and each predecessor link.

        Full-chain mode (``anchor`` omitted): the first receipt must name
        the genesis predecessor (64 zero hex characters). Any other
        predecessor is a wrong genesis.

        Anchored partial-chain mode (``anchor`` set to a trusted
        predecessor hash): the receipts are a suffix. The first receipt
        must name that anchor. A partial chain is not accepted without it.

        Forks stored as a single linear JSONL will fail the consecutive
        link check (store divergent chains separately). Hash mismatches
        and broken prev_hash links are errors. Forks themselves are not
        a verdict; see ``forks()``.
        """
        if anchor is not None:
            anchor = _require_anchor(anchor)
        errors: list[str] = []
        if self._incomplete_commit:
            errors.append("incomplete commit: trailing line is not a receipt")
        n = len(self._receipts)
        first = self._receipts[0].hash if n else None
        last = self._receipts[-1].hash if n else None

        for i, rec in enumerate(self._receipts):
            expected = rec.recomputed_hash()
            if rec.hash != expected:
                errors.append(
                    f"index {i}: stored hash {rec.hash} != recomputed {expected}"
                )
            if i == 0:
                if anchor is None:
                    if rec.prev_hash != GENESIS_PREV_HASH:
                        errors.append(
                            f"index 0: prev_hash {rec.prev_hash} != genesis {GENESIS_PREV_HASH}"
                        )
                elif rec.prev_hash != anchor:
                    errors.append(
                        f"index 0: prev_hash {rec.prev_hash} != trusted anchor {anchor}"
                    )
                continue
            prev = self._receipts[i - 1]
            if rec.prev_hash != prev.hash:
                errors.append(
                    f"index {i}: prev_hash {rec.prev_hash} != previous.hash {prev.hash}"
                )

        return VerifyResult(
            ok=not errors,
            length=n,
            first_hash=first,
            last_hash=last,
            errors=errors,
        )

    def lattice(self) -> LatticeResult:
        """Verify receipt links plus StaticClock timeslate binds. No rollbacks."""
        receipts = self.verify()
        return verify_lattice(self._receipts, receipt_errors=receipts.errors)

    def forks(self) -> list[Fork]:
        """prev_hash values with more than one child. Does not pick a winner."""
        return detect_forks(self._receipts)
