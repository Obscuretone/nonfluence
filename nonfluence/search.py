"""Workspace search shared by the browser and MCP."""

import unicodedata

from .nira_hq import linked_nira_ids
from .references import nira_hq_permalink, nira_hq_reference, nira_hq_url_for, stable_nira_id
from .store import SEARCH_WORD, search_query


def record_result(base, kind, stable_id, key, title, record_type):
    return {"id": stable_id, "key": key, "title": title, "type": record_type,
            "url": nira_hq_url_for(base, kind, stable_id)}


def record_names(store, nira_hq, query, limit):
    literal, groups, prefix = search_query(query, limit)
    if not groups or sum(len(word) for group in groups for word in group) < 2:
        return []
    groups = [[word.casefold() for word in group] for group in groups]
    literal = unicodedata.normalize("NFC", literal).casefold()
    links = sorted(set(linked_nira_ids(store, nira_hq).values()))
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
    current_links = set(linked_nira_ids(store, nira_hq).values())
    return [record_result(store.nira_url, kind, target, record["key"], record["title"], record["type"])
            for _, _, _, kind, target, record in matches if (kind, target) in current_links][:limit]


def exact_record(store, nira_hq, reference):
    kind, target = reference.kind, reference.target_id
    by_id = stable_nira_id(target)
    linked = linked_nira_ids(store, nira_hq, kind=kind)
    if not linked or (by_id and (kind, target) not in linked.values()):
        return None
    detail = nira_hq.resolve_many([(kind, target)]).get((kind, target), {})
    if detail.get("state") != "resolved":
        return None
    stable_id = stable_nira_id(detail.get("stable_id"))
    if (by_id and stable_id != by_id) or (kind, stable_id) not in linked_nira_ids(store, nira_hq, kind=kind).values():
        return None
    return record_result(store.nira_url, kind, stable_id, detail["display_key"], detail["title"], detail["type"])


def search_workspace(store, nira_hq, query, limit=20):
    result = {"pages": store.search(query, limit)}
    if store.classification != "private" or nira_hq is None or not store.nira_url:
        return result

    text = query.strip()
    permalink = nira_hq_permalink(text, store.nira_url)
    key = nira_hq_reference(text)
    if permalink or (key and key.kind == "nira_hq_issue"):
        record = exact_record(store, nira_hq, permalink or key)
        records = [record] if record else []
    elif stable_nira_id(text):
        records = []
        for route in ("project", "issue"):
            if record := exact_record(store, nira_hq, nira_hq_reference(text, route)):
                records.append(record)
    else:
        records = record_names(store, nira_hq, text, limit)
        if key and not any(item["type"] == "project" and item["key"] == key.target_id for item in records):
            record = exact_record(store, nira_hq, key)
            if record:
                records = [record] + [item for item in records if item["id"] != record["id"]]
    if records:
        result["records"] = records[:limit]
    return result
