"""Bind model references to authorized chapter text within a single review."""

from dataclasses import dataclass, field

from pydantic import Field

from .business_graph_contracts import ConflictSource, GraphConflict, GraphRecord
from .graph_source_text import at_metadata_line, informative
from .service import DomainError

MAX_SUPPORTS = 12


class Support(GraphRecord):
    evidence_id: str = Field(strict=True)
    fact: str = Field(strict=True)
    quote: str = Field(strict=True)


class ReplyRejected(DomainError):
    """A response was received and definitively rejected before writeback."""

    checked_references: list[tuple[str, int, str]] | None = None

    def __init__(self, issue, message, code="VKS_INVALID_EVIDENCE", *, status=422):
        super().__init__(code, message, status, {"citation_issue": issue})


class CitationError(ReplyRejected):
    """A citation error that the model can correct in one bounded follow-up."""


@dataclass
class CitationIndex:
    """Keep revision identity even when two chapters contain identical text."""

    inputs: dict[str, int] = field(default_factory=dict)
    revisions: dict[str, tuple[str, str]] = field(default_factory=dict)
    chapters: dict[str, int] = field(default_factory=dict)
    excerpts: list[str] = field(default_factory=list)
    focus: list[dict[str, str]] = field(default_factory=list)
    selected: dict[str, str] = field(default_factory=dict)
    originals: dict[int, str] = field(default_factory=dict)

    def add(self, key, revision, excerpt, *, claim=None, original=None, document=None):
        if document:
            self.revisions[key] = (str(document), str(revision))
        index = self.chapters.setdefault(str(revision), len(self.excerpts))
        if index == len(self.excerpts):
            self.excerpts.append(excerpt)
            if original is not None:
                self.originals[index] = original
        self.inputs[key] = index
        if claim and claim.strip() and claim in self.excerpts[index]:
            ref = f"E{len(self.focus) + 1}"
            self.focus.append({"id": ref, "chapter": f"C{index + 1}", "quote": claim})
            self.selected[ref] = key

    def conflict(self, pair, members, *, quoted_pair=False):
        """Bind both sides of a deterministic conflict to the authorized input."""
        left, right = pair

        def source(witness, key=None):
            doc, section = self.revisions.get(key, (None, None))
            rule = witness.rule
            return ConflictSource(
                text=witness.text,
                condition=rule.condition,
                actor=rule.actor,
                operation=rule.operation,
                evidence_key=key,
                target_path=witness.path or None,
                document_revision_id=doc,
                section_revision_id=section,
            )

        if quoted_pair:
            key = members[right.index]
        else:
            key = None if right.path else self.members([("", right.index, right.text)])[0]
        return GraphConflict(cited=source(left, members[left.index]), opposing=source(right, key))

    def members(self, resolved):
        results = []
        for ref, index, quote in resolved:
            if quote not in self.originals.get(index, self.excerpts[index]):
                raise CitationError("not_contiguous", "引文跨越了原文中不连续的位置。")
            if ref in self.selected:
                results.append(self.selected[ref])
                continue
            # A chapter reference is scoped to its revision, even for legacy responses.
            candidates = [
                entry for entry in self.focus if entry["chapter"] == f"C{index + 1}" and quote in entry["quote"]
            ]
            if candidates:
                # Prefer an exact selection, then the smallest enclosing one.
                match = min(candidates, key=lambda e: (len(e["quote"]), self.selected[e["id"]]))
                results.append(self.selected[match["id"]])
            else:
                results.append(next(k for k, i in self.inputs.items() if i == index))
        return results


def bound_quotes(item, index, decision):
    """Replay a validated decision within its members, never search other chapters."""
    quotes, members = decision["quotes"], decision["members"]
    if len(quotes) != len(members):
        raise ReplyRejected("quote_binding", "历史引文与依据数量不一致。")
    selected = {index.selected[f["id"]]: f for f in index.focus}
    supports = []
    for member, quote in zip(members, quotes, strict=True):
        chapter = index.inputs.get(member)
        if chapter is None or not quote.strip() or quote != quote.strip():
            raise ReplyRejected("quote_binding", "原引文无法绑定到当前依据。")
        ref = f"C{chapter + 1}"
        focus = selected.get(member)
        # A member may also have been chosen by a whole-chapter citation.
        # Only narrow to the original focus when it actually contains the quote.
        if focus and focus["chapter"] == ref and quote in focus["quote"]:
            ref = focus["id"]
        supports.append(Support(evidence_id=ref, fact=decision["reason"], quote=quote))
    resolved = resolve(item, supports)
    if index.members(resolved) != members:
        raise ReplyRejected("quote_binding", "原引文的依据绑定已变化。")
    return resolved


def quote_positions(item, resolved):
    """Keep the exact occurrences already disambiguated by resolve()."""
    focuses = {f["id"]: f["quote"] for f in item.get("focus", [])}
    positions = []
    for ref, chapter, quote in resolved:
        scope = focuses.get(ref, quote)
        positions.append((chapter, item["excerpts"][chapter].index(scope) + scope.index(quote)))
    return positions


def proof_passages(item):
    """Leave chapter positions intact. Context is neither proof nor counterevidence."""
    restricted = item.get("context_only", ())
    return ["" if f"C{i}" in restricted else text for i, text in enumerate(item["excerpts"], 1)]


def resolve(item, supports):
    """Resolve once. Keep source indexes for writeback, never match a different chapter later."""
    excerpts = item["excerpts"]
    sources = {f"C{i}": (i - 1, None) for i in range(1, len(excerpts) + 1)}
    for focus in item.get("focus", []):
        sources[focus["id"]] = (sources[focus["chapter"]][0], focus["quote"])
    used, resolved = [], []
    for position, support in enumerate(supports, 1):
        def failure(issue, message, position=position, support=support):
            error = CitationError(issue, message)
            error.details["citation_index"] = position
            if not isinstance(support, str) and support.evidence_id in sources:
                error.details["evidence_id"] = support.evidence_id
            return error

        # Legacy providers returned plain, unnumbered quotations.
        if isinstance(support, str):
            ref, quote, chapter, selected = "", support.strip(), None, None
        else:
            ref = support.evidence_id
            if ref not in sources:
                raise failure("unknown_id", "引文编号不属于本题，请使用提供的证据或章节编号。")
            if not support.fact.strip():
                raise failure("missing_fact", "请说明该条引文支持的业务事实。")
            chapter, selected = sources[ref]
            quote = support.quote.strip() or (selected or "").strip()
        if not 8 <= len(quote) <= 400 and not (selected and quote == selected.strip() and len(quote) >= 8):
            error = failure("length", "逐字引文需为 8 至 400 字符。引用整条重点证据时请只填证据编号并留空引文。")
            error.details.update(actual_length=len(quote), allowed_length=[8, 400])
            raise error
        if not informative(quote) or quote in (item["question"].strip(), item["missing"].strip()):
            raise failure("metadata", "引文不能是问题、缺失说明或核实状态。")
        # The old protocol supplied each distinct excerpt once. Keep that
        # equivalence only for unnumbered responses. Every revision remains
        # in inputs and must still pass permission and freshness checks.
        candidates = range(len(excerpts)) if chapter is None else [chapter]
        positions = []
        for i in candidates:
            text = excerpts[i]
            scope = selected if selected is not None else quote
            start = text.find(scope)
            if start < 0 or quote not in scope:
                continue
            if text.find(scope, start + 1) >= 0 or scope.find(quote, scope.index(quote) + 1) >= 0:
                raise failure("ambiguous", "原文中有重复引文，请增加能唯一定位的上下文。")
            start += scope.index(quote)
            if "\n" not in quote and at_metadata_line(text, start):
                raise failure("metadata", "引文来自定位或核实状态行，请选择业务原文。")
            positions.append((i, start, start + len(quote)))
        if not positions:
            raise failure("not_found", "在指定原文位置没有找到连续逐字引文。")
        if any(f"C{i + 1}" in item.get("context_only", ()) for i, _, _ in positions):
            error = ReplyRejected("insufficient_support", "引文来自待核对或不属于本题的资料，不能用于确认业务事实。")
            error.details["citation_index"] = position
            raise error
        if len({excerpts[i] for i, _, _ in positions}) != 1:
            raise failure("ambiguous", "引文对应多个章节，请明确证据编号。")
        i, start, end = positions[0]
        if any(prior == quote for _, _, prior in resolved) or any(
            j == i and left < end and start < right for j, left, right in used
        ):
            raise failure("overlap", "联合引文重复或重叠，请分别选择独立原文位置。")
        used.append(positions[0])
        resolved.append((ref, i, quote))
    return resolved
