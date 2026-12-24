"""Read legacy dependency rows and compact immutable dependency sets."""

from collections import defaultdict
from itertools import batched
from operator import itemgetter
from struct import Struct

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..object_store import CorruptObject, ObjectCatalog
from .models import ObjectEdge, ObjectLinkSet

_HASH = Struct("32s")
HASH_BYTES = _HASH.size
_first = itemgetter(0)


def packed_hashes(value):
    """Iterate fixed-width digests without per-edge Python slicing."""
    return map(_first, _HASH.iter_unpack(value))


def decode_children(value, *, binary=False):
    if not value or len(value) % HASH_BYTES:
        raise CorruptObject("Invalid packed object dependencies")
    children = packed_hashes(value)
    return children if binary else map(bytes.hex, children)


def packed_edges(rows):
    for parent, encoded in rows:
        for child in decode_children(encoded):
            yield parent, child


def children_of(session, parents):
    yield from session.scalars(select(ObjectEdge.child_hash).where(ObjectEdge.parent_hash.in_(parents)))
    for encoded in session.scalars(select(ObjectLinkSet.child_hashes).where(ObjectLinkSet.parent_hash.in_(parents))):
        yield from decode_children(encoded)


def dependency_edges(session):
    yield from session.execute(select(ObjectEdge.parent_hash, ObjectEdge.child_hash))
    yield from packed_edges(session.execute(select(ObjectLinkSet.parent_hash, ObjectLinkSet.child_hashes)))


def store_edges(session, edges):
    if not edges:
        return
    if session.bind.dialect.name != "sqlite":
        session.execute(
            postgres_insert(ObjectEdge.__table__).on_conflict_do_nothing(index_elements=["parent_hash", "child_hash"]),
            edges,
        )
        return

    grouped = defaultdict(set)
    for edge in edges:
        grouped[edge["parent_hash"]].add(edge["child_hash"])
    packed = {parent: bytes.fromhex("".join(sorted(children))) for parent, children in grouped.items()}
    for keys in batched(tuple(packed), 400):
        for parent, previous in session.execute(
            select(ObjectLinkSet.parent_hash, ObjectLinkSet.child_hashes).where(ObjectLinkSet.parent_hash.in_(keys))
        ):
            if packed.pop(parent) != previous:
                raise CorruptObject("Dependencies differ for the same object identity")

    # SQLite publishes and removes roots under the same serialized writer.
    # Check children under that lock before recording a new dependency set.
    required = {child for parent in packed for child in grouped[parent]}
    for keys in batched(required, 400):
        registered = set(session.scalars(
            select(ObjectCatalog.hash).where(ObjectCatalog.hash.in_(keys), ObjectCatalog.state != "deleting")
        ))
        if registered != set(keys):
            raise CorruptObject("Object dependencies are missing from the catalogue")
    if packed:
        session.execute(
            sqlite_insert(ObjectLinkSet.__table__),
            [{"parent_hash": parent, "child_hashes": children} for parent, children in packed.items()],
        )
