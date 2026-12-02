"""Workspace search shared by the browser and MCP."""

import unicodedata

from .nira_hq import ISSUE_KEY
from .references import classify
from .store import Invalid, SEARCH_WORD, page_id, search_query


def record_result(base, kind, stable_id, key, title, record_type):
    route = kind.removeprefix("nira_hq_")
    return {"id": stable_id, "key": key, "title": title, "type": record_type,
            "url": f"{base}/browse/{route}/{stable_id}"}


def record_names(store, nira_hq, query, limit):
    literal, groups, prefix = search_query(query, limit)
    if not groups or sum(len(word) for group in groups for word in group) < 2:
        return []
    groups = [[word.casefold() for word in group] for group in groups]
    literal = unicodedata.normalize("NFC", literal).casefold()
    links = store.linked_nira_targets()
    summaries = nira_hq.summaries(links)
    matches = []
    for kind, target in links:
        record = summaries.get((kind, target))
        if not record:
            continue
        key = record["key"].casefold()
        title = unicodedata.normalize("NFC", record["title"]).casefold()
        fields = [SEARCH_WORD.findall(value) for value in (key, title)]
        for index, group in enumerate(groups):
            if prefix and index == len(groups) - 1:
                found = any(word.startswith(group[0]) for words in fields for word in words)
            else:
                found = any(words[i:i + len(group)] == group for words in fields for i in range(len(words)))
            if not found:
                break
        else:
            rank = 0 if literal == key else 1 if literal == title else 2
            matches.append((rank, title, key, kind, target, record))
    matches.sort(key=lambda item: item[:5])
    if not matches:
        return []
    current_links = set(store.linked_nira_targets())
    return [record_result(store.nira_url, kind, target, record["key"], record["title"], record["type"])
            for _, _, _, kind, target, record in matches if (kind, target) in current_links][:limit]


def search_workspace(store, nira_hq, query, limit=20):
    result = {"pages": store.search(query, limit)}
    if store.classification != "private" or nira_hq is None or not store.nira_url:
        return result

    text = query.strip()
    reference = classify(text, store.nira_url)
    exact_url = reference and reference.kind in {"nira_hq_project", "nira_hq_issue"}
    if exact_url:
        kind, target = reference.kind, reference.target_id
        if not store.sources(kind, target, 1):
            return result
    elif ISSUE_KEY.fullmatch(text.upper()):
        kind, target = "nira_hq_issue", text.upper()
    else:
        records = record_names(store, nira_hq, text, limit)
        if records:
            result["records"] = records
        return result

    detail = nira_hq.resolve_many([(kind, target)]).get((kind, target), {})
    if detail.get("state") != "resolved":
        return result
    try:
        stable_id = page_id(detail.get("stable_id"))
    except Invalid:
        return result

    # The read token can access more records than this documentation space.
    if (exact_url and stable_id != target) or not store.sources(kind, stable_id, 1):
        return result

    result["records"] = [record_result(
        store.nira_url, kind, stable_id, detail["display_key"], detail["title"], detail["type"],
    )]
    return result
