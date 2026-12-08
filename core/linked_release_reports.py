"""Reported publications directly linked by the source, before canonical identity is known."""
import re
from urllib.parse import urlsplit

from core.product_release_findings import (
    SCHEMA,
    release_source_sentences,
    source_reference_choices,
)

_REPOSITORY = re.compile(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?$")
_PROJECT_NOUN = r"(?P<name>recipe|project|package|toolkit|library|plugin|application)"
_OPEN_PROJECT = re.compile(
    r"\bthe\s+(?:whole|full|complete)\s+" + _PROJECT_NOUN + r"\s+is\s+(?:open|available|published)\b", re.IGNORECASE,
)
_DOCUMENT = re.compile(r'\b(?:report|paper|document)\b[^.!?\n]{0,180}?["“](?P<title>[^"”\n]{5,180})["”]', re.IGNORECASE)
_AUTHOR_RELEASE = re.compile(
    r"\b(?:(?:we|I)\s+(?:have\s+|just\s+|also\s+|today\s+){0,2}(?:published|released|present|introduce)|"
    r"(?:our|my)\s+(?:new|latest)\s+(?:report|paper|document)|"
    r"(?:report|paper|document)\s+to\s+(?:show|explain|tell)\b[^.!?\n]{0,55}\b(?:we|I)\b)", re.IGNORECASE,
)


_ARXIV_ID = r"[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}(?:v[1-9][0-9]*)?"
_ARXIV = re.compile(rf"(?<![A-Za-z0-9])(?:arXiv\s*[:：]\s*|https://arxiv\.org/abs/)({_ARXIV_ID})(?![A-Za-z0-9]|\.\d)", re.IGNORECASE)
_SOFTWARE = re.compile(r"\b(?:kernel|plugin|compiler|implementation|driver|library|package|toolkit)\b|内核|插件|编译器|工具包|カーネル|プラグイン", re.IGNORECASE)
_PUBLISHED_CODE = re.compile(r"\b(?:we\s+)?(?:open[- ]sourced|published|released)\s+(?:the\s+|our\s+)?(?:implementation|code|plugin)\b|"
                             r"\b(?:implementation|code|plugin)\s+(?:is|was)\s+(?:now\s+)?(?:open[- ]source[d]?|released|published|available)\b|"
                             r"(?:代码|代碼)(?:已经|已|现已)?(?:开源|開源|发布|公開)|コードを公開", re.IGNORECASE)


def reported_preprint(text):
    ids = {m[1] for m in _ARXIV.finditer(text)}
    return next(iter(ids)) if len(ids) == 1 else None


def preprint_software_passages(text, name):
    """The software subject and the author's publication of its code are distinct literal source facts."""
    if not name or not _SOFTWARE.search(name) or not reported_preprint(text):
        return None
    sentences = release_source_sentences(text)
    naming = [line for line in sentences if name in line]
    publication = [line for line in sentences if _PUBLISHED_CODE.search(line)]
    if len(naming) == 1 and len(publication) == 1:
        return list(dict.fromkeys([naming[0], publication[0]]))
    return None


def _preprint_software_packet(text, selected, proposals, limits, channels):
    if not isinstance(proposals, dict) or not isinstance(proposals.get("findings"), list):
        return None
    offered = {}
    for row in proposals["findings"][:limits.max_findings]:
        if not isinstance(row, dict) or row.get("category") != "other" or row.get("source_item", "post") != "post":
            continue
        subjects = row.get("subjects", [row.get("observed_name")])
        if not isinstance(subjects, list) or len(subjects) > limits.max_findings:
            continue
        for subject in subjects:
            name = subject.get("name") if isinstance(subject, dict) else subject
            if isinstance(name, str) and len(name) <= 160 and (pieces := preprint_software_passages(text, name)):
                offered[name] = pieces
    if len(offered) > 1:
        # A paper can describe one implementation and say that its public code
        # includes a plugin. Keep the implementation and its original release
        # sentence. Two independently described implementations stay ambiguous.
        included = {
            name for name, pieces in offered.items() if len(pieces) == 1
            and re.search(r"(?:\b(?:with|includes?|contains?)\s+(?:an?\s+)?|附带|包含|有)"
                          + re.escape(name) + r"(?![A-Za-z0-9_-])", pieces[0], re.IGNORECASE)
        }
        primary = {name: pieces for name, pieces in offered.items() if name not in included}
        if len(primary) == 1 and len(next(iter(primary.values()))) > 1:
            offered = primary
    if len(offered) != 1:
        return None
    name, excerpts = next(iter(offered.items()))
    if any((f.get("observed_name") or "").casefold() == name.casefold() for f in selected):
        return None
    return {"schema": SCHEMA, "findings": [{
        "observed_name": name, "version": None, "variant": None, "category": "other", "novelty": "new_release",
        "change_kind": "capability", "assertions": [{
            "source_locator": "post", "assertion_text": line, "source_excerpt": line, "claim_kind": "source_stated_release",
            "access_channel": "source_code" if "source_code" in channels and _PUBLISHED_CODE.search(line) else None,
            "effective": {"precision": "unknown", "value": None, "timezone": None},
        } for line in excerpts],
    }]}


def _project_details(name, heading, text, selected):
    """Read a runnable project's own release heading and its author's component list."""
    match = re.search(
        rf"\b{re.escape(name)} (?:update|release):\s*([A-Za-z0-9][\w.-]*(?: [A-Za-z0-9][\w.-]*){{0,4}})"
        r"\s+(?:running|runs) (?:at|on)\s", heading, re.IGNORECASE,
    )
    if not match or not re.search(r"\d[.-]\d", match[1]):
        return [], []
    relationships = [{"relationship_kind": "runs", "related_name": match[1], "source_locator": "post",
                      "source_excerpt": heading}]
    headers = list(re.finditer(r"(?im)^(?:under the hood|what changed|included changes):[ \t]*$", text))
    if len(headers) != 1 or text.index(heading) > headers[0].start():
        return [], relationships
    known = {f.get("observed_name") for f in selected if f.get("category") == "other"}
    details = []
    for line in text[headers[0].end():].lstrip("\r\n").splitlines():
        if not re.match(r"^[ \t]*[•*-]\s+", line):
            break
        component = re.match(r"^[ \t]*[•*-]\s+(?:my|our) ([^:]{1,100}):\s+(.+)", line, re.IGNORECASE)
        if (component and component[1] in known and len(line) <= 550
                and re.search(r"\b(?:went|improved|decreased|increased|reduced) from\b", component[2], re.IGNORECASE)):
            details.append(line.strip())
    return details, relationships


def linked_publication_packet(text, links, selected, limits, channels, proposals=None):
    if not isinstance(text, str) or not 0 < len(text) <= limits.max_text_chars:
        return None
    if reported_preprint(text):
        software = _preprint_software_packet(text, selected, proposals, limits, channels)
        if software:
            return software
    if len(set(links.values())) != 1:
        return None
    choices = source_reference_choices(links, limits.max_assertions)
    if not choices:
        return None
    ref = choices[0]
    url = urlsplit(ref["url"])
    if url.hostname not in {"github.com", "www.github.com"} or url.query or url.fragment:
        return None
    path = url.path
    if url.scheme not in ("http", "https") or any(part in (".", "..") for part in path.split("/")):
        return None
    sentences = release_source_sentences(text)
    relationships = []
    if re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/blob/[A-Za-z0-9_.-]+/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.pdf", path, re.IGNORECASE):
        titles = {m["title"] for m in _DOCUMENT.finditer(text)}
        if len(titles) != 1 or not _AUTHOR_RELEASE.search(text):
            return None
        name, = titles
        excerpts = [s for s in sentences if name in s and _DOCUMENT.search(s)]
        role, channel = "publication", None
    elif _REPOSITORY.fullmatch(path):
        names = {match["name"] for match in _OPEN_PROJECT.finditer(text)}
        if len(names) != 1:
            return None
        name, = names
        title = re.compile(rf"\b(?:(?:new|updated)\s+{re.escape(name)}\s+(?:update|release)|"
                           rf"(?:released|published|updated)\s+(?:our|my|this|the)\s+{re.escape(name)})\b", re.IGNORECASE)
        leads = [s for s in sentences if title.search(s)]
        avail = [s for s in sentences if _OPEN_PROJECT.search(s)]
        if not leads or not avail:
            return None
        parts, relationships = _project_details(name, leads[0], text, selected)
        excerpts = list(dict.fromkeys([leads[0], avail[0], *parts[:max(0, limits.max_assertions - 2)]]))
        role, channel = "project", "source_code"
    else:
        return None
    if not excerpts or any((f.get("observed_name") or "").casefold() == name.casefold() for f in selected):
        return None
    return {"schema": SCHEMA, "findings": [{
        "observed_name": name, "version": None, "variant": None, "category": "other", "novelty": "new_release",
        "change_kind": "documentation" if role == "publication" else "capability",
        **({"relationship_evidence": relationships} if relationships else {}),
        "assertions": [{"source_locator": "post", "assertion_text": quote, "source_excerpt": quote,
                        "claim_kind": "source_stated_release", "access_channel": channel if channel in channels else None,
                        "effective": {"precision": "unknown", "value": None, "timezone": None}} for quote in excerpts],
        "reference_evidence": [{"source_locator": "post", "source_excerpt": text,
                                "role": role, "reference_id": ref["id"]}],
    }]}


def quoted_platform_updates(passages, context, selected, limit):
    """Locate a named receiving platform in a quoted report of a completed integration."""
    if limit <= 0:
        return []
    printed = re.compile(r"(?P<name>(?P<expansion>[A-Z][A-Za-z0-9-]*(?: [A-Z][A-Za-z0-9-]*){1,6})\s*"
                         r"\((?P<abbreviation>[A-Z0-9]{2,9})\)\s+(?:platform|suite|application|service|framework|system))\b")
    action = re.compile(r"\b(?:has|have)\s+(?:now\s+|successfully\s+)?(?:integrated|incorporated)\b[^.!?\n]{1,220}?\binto\s+",re.IGNORECASE)
    existing={(f.get("observed_name") or "").casefold() for f in selected}
    nominations={}
    for i,item in enumerate(context or ()):
        if not isinstance(item,dict) or item.get("provenance")!="stored_quote":
            continue
        locator=f"context_{i}"
        original=passages.get(locator)
        if not isinstance(original,str) or item.get("text")!=original or len(original)>12000:
            continue
        for line in release_source_sentences(original):
            if len(line)>750 or not (completed:=action.search(line)):
                continue
            prefix=line[:completed.start()]
            if re.search(r"\b(?:would|if|might|could|plans? to|claims? falsely|denied|not)\b",prefix,re.IGNORECASE):
                continue
            destinations=list(printed.finditer(line,completed.end()))
            if len(destinations)!=1:
                continue
            dest=destinations[0]
            if (dest.start()-completed.end()>70 or dest["abbreviation"]!="".join(w[0] for w in dest["expansion"].split())
                    or dest["name"].casefold() in existing):
                continue
            name=dest["name"]
            nominations[name]={"observed_name":name,"version":None,"variant":None,"category":"other","novelty":"availability_update",
                               "change_kind":"integration","assertions":[{"claim_kind":"announcement","assertion_text":line,
                               "source_locator":locator,"source_excerpt":line,"access_channel":None,
                               "effective":{"precision":"unknown","value":None,"timezone":None}}]}
    return list(nominations.values()) if len(nominations)<=limit else []
