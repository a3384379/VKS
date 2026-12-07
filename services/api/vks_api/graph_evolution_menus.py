"""Resolve verified prototype menus for graph evolution."""

from collections import defaultdict

from .business_graph_contracts import GraphMenuInput, GraphPrototypeRef
from .business_graph_generation import GenerationTarget
from .graph_evolution_contracts import EvolutionMenuChoice
from .prototype_menu import menu_position_lookup
from .service import DomainError, canonical, sha
from .versioning.graphs import graph_origin, graph_revision


def slot(row):
    return str(row.package.get("package_key") or row.package["id"]), row.page["route"], tuple(row.page["frame_path"])


def menu_targets(evolution, s, actor, pid, aid, origin, selection, *, selection_choice=None):
    """Enumerate only authorized prototype pages whose working slot is still unique."""
    graphs = evolution.graphs
    _, _, choices = origin
    active = graphs._active_choices(s, actor, pid)
    package_key = str(selection_choice.package_key) if selection_choice else None
    old_pages = defaultdict(list)
    by_ref = {}
    for page in graphs.previews._html_pages(s, actor, pid, active, package_key=package_key):
        old_pages[slot(page)].append(page)
        by_ref[page.page["page_ref"]] = page

    registered = defaultdict(list)
    for entry in graphs._registry(pid):
        if package_key and str(entry.menu.package_key) != package_key:
            continue
        original = by_ref.get(entry.menu.page_ref)
        if original:
            registered[slot(original)].append(entry.graph_key)

    pinned = defaultdict(list)
    unreadable = set()
    if selection:
        tree, root = selection
        by_origin = {}
        for key, record in tree.records(pid, root, "graphs"):
            proposal = graph_revision(evolution.service, s, pid, record)
            menu = proposal.graph.menu
            package = str(menu.package_key)
            if package_key and package != package_key:
                continue
            cache_key = (record["release_id"], package)
            if cache_key not in by_origin:
                _, _, earlier = graph_origin(graphs, s, actor, pid, record["release_id"])
                by_origin[cache_key] = {
                    page.page["page_ref"]: page
                    for page in graphs.previews._html_pages(s, actor, pid, earlier, package_key=package)
                }
            original = by_origin[cache_key].get(menu.page_ref)
            if original:
                pinned[slot(original)].append(key)
            else:
                unreadable.add(key)

    position = menu_position_lookup(evolution.service, s)
    targets = []
    for page in graphs.previews._html_pages(s, actor, pid, choices, package_key=package_key):
        if selection_choice and page.page["page_ref"] != selection_choice.page_ref:
            continue
        ident = slot(page)
        if len(old_pages.get(ident, ())) != 1:
            continue
        working = old_pages[ident][0]
        if not (pinned.get(ident) or registered.get(ident) or position(page) or (
            page.package["format"] != "charge-prototype" and not page.page["frame_path"]
        )):
            continue
        keys = pinned.get(ident) or registered.get(ident) or ["menu-" + sha(canonical(ident))]
        if len(keys) != 1 or keys[0] in unreadable:
            continue
        key = keys[0]
        label = page.page["label"].strip() or working.page["label"].strip()
        if not label:
            continue
        menu = GraphMenuInput(kind="menu", package_key=ident[0], page_ref=page.page["page_ref"], label=label[:200])
        has_graph = bool(pinned.get(ident))
        if has_graph:
            try:
                base, original, _ = evolution._base(s, actor, pid, aid, key)
                aligned = evolution._target(s, actor, pid, base, original, origin[1].id, "")
            except DomainError as error:
                if error.status in (403, 404, 409, 422):
                    continue
                raise
            menu = aligned.menu
        targets.append((key, has_graph, menu, page))
    return targets


def empty_graph_target(evolution, s, actor, pid, aid, graph_key, rid, choices, selection):
    origin = evolution._release(s, actor, pid, rid)
    matching = [row for row in menu_targets(evolution, s, actor, pid, aid, origin, selection, selection_choice=choices)
                if row[0] == graph_key]
    if len(matching) != 1 or matching[0][1]:
        raise DomainError("VKS_INVALID_SCOPE", "请选择保存版和当前工作区都存在的真实原型菜单", 422)
    key, _, menu, page = matching[0]
    analysis, release, selected = origin
    if selection is None and (registered := evolution.graphs._registry(pid)) and any(row.graph_key == key for row in registered):
        _, existing = evolution.authoring._read(s, actor, pid, key, rid)
        if existing.graph is not None:
            raise DomainError("VKS_STATE_CONFLICT", "请先接入现有图谱再为此菜单追加场景", 409)
    ref = GraphPrototypeRef.model_validate(menu.model_dump(exclude={"kind"}))
    target = GenerationTarget(analysis, release, menu, page, selected, "", False, [ref])
    context = evolution.authoring._context(pid, graph_key, target, None)
    target.existing_version = context.graph_version
    return target


def menu_choices(evolution, s, actor, pid, aid, release_id):
    origin = evolution._release(s, actor, pid, release_id)
    selection = evolution.graphs._selected_graphs(s, actor, pid, None, str(aid))
    rows = menu_targets(evolution, s, actor, pid, aid, origin, selection)
    return sorted([
        EvolutionMenuChoice(
            graph_key=key, package_key=menu.package_key, page_ref=menu.page_ref, label=menu.label,
            has_graph=exists, package_label=page.package.get("name") or page.package.get("filename") or "",
        )
        for key, exists, menu, page in rows
    ], key=lambda item: (item.package_label, item.label, item.graph_key))
