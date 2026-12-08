"""Bind a numbered installed software artifact to its separately quoted creator."""

import json
import re
import unicodedata
from dataclasses import dataclass, replace
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from core.product_release_findings import (
    SCHEMA,
    finding_identity,
    relationship_is_source_supported,
    release_source_sentences,
)

SERIAL = re.compile(
    r"(?:No\.?\s*|N[º°]\s*|№\s*|[#＃]\s*)([0-9０-９]{1,8})$", re.IGNORECASE
)


@dataclass(frozen=True)
class NumberedSoftware:
    name: str
    label: str
    serial: str
    witness_text: str
    creator_text: str
    quote: str
    quote_key: str = "quote"
    connection: tuple[str, tuple[str, str]] | None = None
    witness_entities: tuple[str, ...] = ()


def numbered_software(text, quote, name):
    if (
        not all(isinstance(s, str) and s.strip() for s in (text, quote, name))
        or len(name) > 160
    ):
        return None
    mark = SERIAL.search(name)
    if not mark or mark[0] in quote or name not in text:
        return None
    label = name[: mark.start()].strip()
    if len(label) < 2 or label not in quote:
        return None
    # One unique witnessed label/serial and one identifiable statement from its creator.
    candidates = {
        m[0]
        for m in re.finditer(
            re.escape(label) + r"\s*(?:No\.?\s*|N[º°]\s*|№\s*|[#＃]\s*)[0-9０-９]{1,8}",
            text,
            re.IGNORECASE,
        )
    }
    primary = release_source_sentences(text)
    witness = [index for index, sentence in enumerate(primary) if name in sentence]
    creator = [line.strip() for line in quote.splitlines() if label in line]
    if candidates != {name} or len(witness) != 1 or len(creator) != 1:
        return None
    first = primary[witness[0]]
    start = text.index(first)
    end = start + len(first)
    # One immediate sentence can identify the environment of the witnessed installation.
    if witness[0] + 1 < len(primary):
        following = primary[witness[0] + 1]
        position = text.find(following, end)
        if (
            position >= end
            and not text[end:position].strip()
            and position + len(following) - start <= 640
        ):
            end = position + len(following)
    return NumberedSoftware(name, label, mark[0], text[start:end], creator[0], quote)


def _stored_quote(state):
    context = state.get("context")
    if isinstance(context, dict) and context.get("stored_quote"):
        return "quote", context["stored_quote"]
    if isinstance(context, list):
        rows = [
            (f"context_{i}", r["text"])
            for i, r in enumerate(context)
            if isinstance(r, dict)
            and r.get("provenance") == "stored_quote"
            and r.get("text")
        ]
        if len(rows) == 1:
            return rows[0]
    return None


def numbered_packet(state, extraction, selected, limits):
    quote = _stored_quote(state)
    if not quote:
        return None
    locator, creator = quote
    rows = extraction.get("entities") or ()
    if not isinstance(rows, list):
        return None
    text = state["source_text"]
    witnessed = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "post":
            continue
        label, evidence = row.get("name"), row.get("evidence")
        if (
            isinstance(label, str)
            and isinstance(evidence, str)
            and label in evidence
            and evidence in text
            and (observation := numbered_software(text, creator, label))
        ):
            witnessed[label] = observation
    if len(witnessed) != 1:
        return None
    subject = next(iter(witnessed.values()))
    if any(f.get("observed_name") == subject.name for f in selected):
        return None
    facts = [
        {
            "claim_kind": kind,
            "source_locator": source,
            "assertion_text": passage,
            "source_excerpt": passage,
            "access_channel": None,
            "effective": {"precision": "unknown", "value": None, "timezone": None},
        }
        for source, passage, kind in (
            ("post", subject.witness_text, "first_observed_usage"),
            (locator, subject.creator_text, "source_stated_release"),
        )
    ]
    if any(len(f["source_excerpt"]) > limits.max_text_chars for f in facts):
        return None
    finding = {
        "observed_name": subject.name,
        "version": None,
        "variant": None,
        "category": "other",
        "novelty": "new_release",
        "change_kind": "launch",
        "assertions": facts,
    }
    # A separate role can check an explicitly named pair in any language. Entity extraction
    # alone proves only that both spellings occurred in the creator's own account.
    names = {
        row["name"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and 1 < len(row["name"]) <= 160
        and row["name"] not in subject.name
    }
    proposals = []
    for line in release_source_sentences(creator):
        operands = tuple(sorted(n for n in names if n in line))
        if (
            len(operands) == 2
            and len(line) <= limits.max_text_chars
            and not any(a in b for a, b in (operands, operands[::-1]))
        ):
            proposals.append((line, operands))
    connection = (
        proposals[0]
        if len(proposals) == 1
        and len(creator) <= limits.max_text_chars
        and limits.max_assertions >= len(facts) + 2
        else None
    )
    witnessed = {
        row["name"]
        for row in rows
        if isinstance(row, dict)
        and row.get("source") == "post"
        and isinstance(row.get("name"), str)
        and row["name"] in names
        and isinstance(row.get("evidence"), str)
        and row["name"] in row["evidence"]
        and row["evidence"] in text
        and relationship_is_source_supported(
            subject.name, _install_edge(row["name"], subject.witness_text, "post"), text
        )
    }
    witness_entities = (
        tuple(sorted(witnessed))
        if 0 < len(witnessed) <= min(4, limits.max_assertions)
        else ()
    )
    return replace(
        subject,
        quote_key=locator,
        connection=connection,
        witness_entities=witness_entities,
    ), {
        "schema": SCHEMA,
        "findings": [finding],
    }


CONNECTION_QUESTIONS = (
    "release:0:creator_connection",
    "release:0:creator_implementation",
)


def _install_edge(target, passage, locator):
    return {
        "relationship_kind": "installs",
        "related_name": target,
        "source_locator": locator,
        "source_excerpt": passage,
    }


def _witness_role(index):
    return f"release:0:witness_role:{index}"


def reviewed_numbered_context(finding, source_id, subject, approved, *, votes=None):
    if subject.witness_entities and votes is not None:
        roles = [
            (name, votes.get(_witness_role(i), {}))
            for i, name in enumerate(subject.witness_entities)
        ]
        installed = [
            name for name, vote in roles if vote.get("assigned") == "installed"
        ]
        if len(installed) == 1 and all(
            vote.get("valid") and vote.get("assigned") != "uncertain"
            for _, vote in roles
        ):
            finding = {
                **finding,
                "relationship_evidence": [
                    _install_edge(installed[0], subject.witness_text, "post")
                ],
            }

    if not (approved and subject.connection):
        return finding
    passage, endpoints = subject.connection
    facts = list(finding["assertions"])
    for name in endpoints:
        facts.append(
            {
                **facts[0],
                "claim_kind": "release_context",
                "assertion_text": f"{subject.label} integrates with {name}.",
                "source_excerpt": passage,
                "source_locator": subject.quote_key,
            }
        )
    identity = {k: finding[k] for k in ("observed_name", "version", "variant")}
    return {
        **finding,
        "assertions": facts,
        "finding_key": finding_identity(
            {"kind": "post", "id": str(source_id)}, **identity, assertions=facts
        ),
    }


def same_unnumbered_creator(finding, subject):
    assertions = finding.get("assertions") or ()
    return bool(
        finding.get("observed_name") == subject.label
        and finding.get("category") in {"other", "harness"}
        and not finding.get("version")
        and not finding.get("variant")
        and not any(
            value
            for key, value in finding.items()
            if key.endswith("_evidence") or key == "reporting_window"
        )
        and assertions
        and all(
            a.get("source_locator") == subject.quote_key
            and isinstance(a.get("source_excerpt"), str)
            and a["source_excerpt"] in subject.quote
            and not a.get("access_channel")
            and a.get("effective_precision") in {None, "unknown"}
            for a in assertions
        )
        and any(subject.label in a["source_excerpt"] for a in assertions)
    )


def review_numbered_software(request, subject):
    request["questions"]["release:0:change_basis"]["instructions"] = (
        f"Read the two attributed statements independently. Did the reporter personally install or use the printed "
        f"artifact {subject.name!r}, and does the separately quoted person say they made or published that same "
        f"kind of installable software {subject.label!r}? The identifier can be supplied by the installation witness. "
        "Choose stated_change only if both hold for this artifact. A user demonstrating an existing app, unrelated "
        "numbered issue, recommendation, future build, or unconnected source is insufficient."
    )
    request["questions"]["release:0:novelty"]["instructions"] = (
        f"Is the separately quoted creator offering their own newly made installable {subject.label!r}, also installed "
        "by the reporting user? The artifact is the offered software. The applications it connects and the user who "
        "installed it are distinct from it. Credit no release merely for following an existing tutorial or using the apps."
    )
    for i, name in enumerate(subject.witness_entities):
        request["questions"][_witness_role(i)] = {
            "type": "choice",
            "instructions": (
                f"The installation witness wrote {subject.witness_text!r}. What exact role does {name!r} "
                f"play when they use the identified {subject.name!r}? Resolve the causal verb and its grammatical "
                "object in the original language. Use the witness's spelling and own first-hand account. "
                "The creator's similar names or intended integrations do not establish what this witness installed."
            ),
            "criteria": {
                "installed": "This is the software the witness says the identified artifact actually installed or set up as a result of using it.",
                "installer": "This is the person, agent, tool or system receiving the artifact and carrying out the installation.",
                "environment": "This is an existing host or environment in which an installer or another participant already operates.",
                "incidental": "This is an example, incidental mention, already installed or unrelated helper, or intended future install.",
                "uncertain": "The account does not establish which of these roles this exact name played.",
            },
        }
    if subject.connection:
        passage, (left, right) = subject.connection
        request["questions"][CONNECTION_QUESTIONS[0]] = {
            "type": "noul",
            "instructions": (
                f"In the creator's own literal statement {passage!r}, are {left!r} and {right!r} the two software "
                "applications or services that the creator describes connecting to one another? Judge these exact operands "
                "and spellings. Merely naming two examples, a recipient, an installer, or a competing tool is insufficient."
            ),
        }
        request["questions"][CONNECTION_QUESTIONS[1]] = {
            "type": "noul",
            "instructions": (
                f"Read the quoted creator's account from start to finish: {subject.quote!r}. Does the creator say their offered "
                f"{subject.label!r} implements the technique described in {passage!r}? Resolve references such as 'this' "
                "using their surrounding sentences. Answer no if the described technique is just background, the offered "
                "software implements a different function, or the creator only hopes to build it."
            ),
        }


@dataclass(frozen=True)
class NativeCreator:
    quote_url: str
    quote_id: str
    creator_id: str
    release_text: str
    connections: tuple[tuple[str, str], ...]
    witnessed_install: str | None = None


def _status_url(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or url.netloc.lower() not in {"x.com", "twitter.com"}
            or url.query
            or url.fragment
        ):
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/([a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,19})/?", url.path)
    return (match[1].casefold(), match[2]) if match else None


def numbered_target(post, finding):
    if finding.get("category") != "other" or not SERIAL.search(
        finding.get("observed_name") or ""
    ):
        return None
    if getattr(post, "is_quote", None) is False:
        return None
    subject = numbered_software(
        post.text, getattr(post, "quoted_text", None), finding.get("observed_name")
    )
    if not subject:
        return None
    locator = post.tweet_url or post.tweet_twitter_url
    if _status_url(locator) != ((post.author_handle or "").casefold(), str(post.pk)):
        return None
    facts = finding.get("assertions") or ()
    if any(
        f.get("claim_kind") == "first_observed_usage"
        and f.get("source_excerpt") == subject.witness_text
        and f.get("source_locator") == locator
        for f in facts
    ) and any(
        f.get("claim_kind") == "source_stated_release"
        and f.get("source_excerpt") == subject.creator_text
        and f.get("source_locator") != locator
        for f in facts
    ):
        return "numbered", locator, ""
    return None


def _native_status(result):
    user = result["core"]["user_results"]["result"]
    profile = user["core"]
    note = (
        (result.get("note_tweet") or {}).get("note_tweet_results", {}).get("result", {})
    )
    values = (
        result["rest_id"],
        user["rest_id"],
        profile["screen_name"],
        profile["name"],
        note.get("text") or result["details"]["full_text"],
    )
    if not all(isinstance(value, str) and value for value in values):
        raise ValueError("invalid status fields")
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in values[:2]):
        raise ValueError("invalid status or account id")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,15}", values[2]):
        raise ValueError("invalid status handle")
    return values


def _names_creator(witness, name, handle, display):
    # Public display names can end in profile emoji. Never take just the first word of a person's name.
    display = display.strip()
    while display and (
        unicodedata.category(display[-1])[0] in "PSZ" or display[-1] in "\ufe0f\u200d"
    ):
        display = display[:-1].rstrip()
    while display and unicodedata.category(display[0])[0] in "PSZ":
        display = display[1:].lstrip()
    credited = ["@" + re.escape(handle)]
    if len(display) >= 3:
        credited.append(re.escape(display))
    actor = r"(?<![a-zA-Z0-9_])(?:" + "|".join(credited) + r")(?![a-zA-Z0-9_])"
    before, _, after = witness.partition(name)
    # Strong attribution in the same printed byline. A nearby recipient, mention or sign-off is insufficient.
    possessive = r"(?:(?:['’]s|の|(?:さん|氏)の|的|의|:|：)\s*|\s*[-–—]\s*)$"
    by = r"^\s*(?:(?:by|from|de|d[’']|par|por|von|da|di)\s*|[（(]\s*)"
    return bool(
        re.search(actor + r"\s*" + possessive, before[-160:], re.IGNORECASE)
        or re.search(by + actor, after[:160].split("\n")[0], re.IGNORECASE)
    )


def _reviewed_connections(finding, subject, native_url):
    prefix = subject.label + " integrates with "
    by_passage = {}
    for fact in finding.get("assertions", ()):
        statement = fact.get("assertion_text")
        passage = fact.get("source_excerpt")
        if (
            fact.get("claim_kind") != "release_context"
            or fact.get("source_locator")
            and _status_url(fact["source_locator"]) != _status_url(native_url)
            or not isinstance(statement, str)
            or not statement.startswith(prefix)
            or not statement.endswith(".")
            or not isinstance(passage, str)
            or passage not in release_source_sentences(subject.quote)
        ):
            continue
        endpoint = statement[len(prefix) : -1]
        if (
            1 < len(endpoint) <= 160
            and endpoint in passage
            and endpoint not in subject.name
        ):
            by_passage.setdefault(passage, set()).add(endpoint)
    if len(by_passage) != 1:
        return ()
    passage, names = next(iter(by_passage.items()))
    return (
        tuple((endpoint, passage) for endpoint in sorted(names))
        if len(names) == 2
        else ()
    )


def _source_install(finding, witness_text, locator, text):
    edges = finding.get("relationship_evidence") or ()
    targets = {
        edge["related_name"]
        for edge in edges
        if isinstance(edge, dict)
        and edge.get("relationship_kind") == "installs"
        and edge.get("source_locator") == locator
        and edge.get("source_excerpt") == witness_text
        and relationship_is_source_supported(finding["observed_name"], edge, text)
    }
    return next(iter(targets)) if len(targets) == 1 else None


def native_creator_evidence(body, post, finding):
    if not numbered_target(post, finding):
        return None
    subject = numbered_software(post.text, post.quoted_text, finding["observed_name"])
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    decoder = json.JSONDecoder()
    pairs, locators = set(), set()
    for match in re.finditer(r'(?:value|data):(?="\{)', text):
        try:
            encoded, _ = decoder.raw_decode(text, match.end())
            packet = json.loads(encoded)["data"]["tweet_result_by_rest_id"]
        except (KeyError, TypeError, ValueError, RecursionError):
            continue
        if not isinstance(packet, dict) or packet.get("rest_id") != str(post.pk):
            continue
        try:
            result = packet["result"]
            reporter = _native_status(result)
            quote = result["quoted_tweet_results"]
            creator = _native_status(quote["result"])
            if reporter[0] != packet["rest_id"] or creator[0] != quote["rest_id"]:
                return None
            pairs.add((reporter, creator))
            native_url = (
                result.get("legacy", {})
                .get("quoted_status_permalink", {})
                .get("expanded")
            )
            if native_url:
                locators.add(native_url)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
    if len(pairs) != 1 or len(locators) != 1:
        return None
    reporter, creator = pairs.pop()
    url = locators.pop()
    if (
        reporter[4] != post.text
        or creator[4] != post.quoted_text
        or reporter[1] == creator[1]
        or reporter[0] == creator[0]
        or reporter[2].casefold() != post.author_handle.casefold()
        or _status_url(url) != (creator[2].casefold(), creator[0])
        or post.native_author_id
        and str(post.native_author_id) != reporter[1]
        or post.quoted_status_id_id
        and str(post.quoted_status_id_id) != creator[0]
        or post.quoted_author_handle
        and post.quoted_author_handle.casefold() != creator[2].casefold()
        or not _names_creator(
            subject.witness_text, subject.name, creator[2], creator[3]
        )
    ):
        return None
    if any(
        f.get("source_locator") and _status_url(f["source_locator"]) != _status_url(url)
        for f in finding["assertions"]
        if f.get("claim_kind") == "source_stated_release"
    ):
        return None
    return NativeCreator(
        url,
        creator[0],
        creator[1],
        subject.creator_text,
        _reviewed_connections(finding, subject, url),
        _source_install(
            finding,
            subject.witness_text,
            post.tweet_url or post.tweet_twitter_url,
            post.text,
        ),
    )


def verified_numbered_project(selected, post, finding, budget):
    from core.product_release_project_evidence import VerifiedProject
    from core.release_publisher_recovery import _fetch_publisher_html

    if not selected or selected != numbered_target(post, finding):
        return None
    locator = selected[1]
    received = _fetch_publisher_html(locator, budget, 1, max_bytes=512 * 1024)
    if not received:
        return None
    body, final, media_type = received
    if (
        final != locator
        or not isinstance(media_type, str)
        or media_type.partition(";")[0].lower() != "text/html"
    ):
        return None
    native = native_creator_evidence(body, post, finding)
    if not native:
        return None
    subject = numbered_software(post.text, post.quoted_text, finding["observed_name"])
    serial = str(int(unicodedata.normalize("NFKC", SERIAL.search(subject.name)[1])))
    key = uuid5(
        NAMESPACE_URL,
        f"https://x.com/i/status/{native.quote_id}#software:{native.creator_id}:{subject.label}:{serial}",
    )
    return VerifiedProject(
        key,
        subject.name,
        locator,
        subject.witness_text,
        body,
        media_type="text/html",
        creator_evidence=native,
    )


def record_numbered_sources(identity, native):
    from core.event_dossiers import add_claim
    from core.product_vocabulary import relationship_type_id

    common = {
        "reported_product_id": identity.reported_product_id,
        "source_archive_id": identity.source_archive_id,
        "extraction_version": "pulse-numbered-creator-v1",
    }
    scope = "numbered-creator:" + str(identity.pk)
    add_claim(
        identity.event_dossier_source_id,
        claim_kind="first_observed_usage",
        scope_key=scope + ":witness",
        assertion_text=identity.source_excerpt,
        source_excerpt=identity.source_excerpt,
        source_locator=identity.source_locator,
        reported_relationship_type_id=relationship_type_id("installs")
        if native.witnessed_install
        else None,
        related_offering_name=native.witnessed_install,
        **common,
    )
    add_claim(
        identity.event_dossier_source_id,
        claim_kind="source_stated_release",
        scope_key=scope + ":creator",
        assertion_text=native.release_text,
        source_excerpt=native.release_text,
        source_locator=native.quote_url,
        **common,
    )
    for index, (endpoint, passage) in enumerate(native.connections):
        add_claim(
            identity.event_dossier_source_id,
            claim_kind="release_context",
            scope_key=f"{scope}:endpoint:{index}",
            assertion_text=passage,
            source_excerpt=passage,
            source_locator=native.quote_url,
            reported_relationship_type_id=relationship_type_id("integrates_with"),
            related_offering_name=endpoint,
            **common,
        )


def record_saved_witness_install(identity, finding, post):
    """Attach a subsequently verified witnessed installation to its existing archived native source."""
    from core.event_dossiers import add_claim
    from core.product_vocabulary import relationship_type_id

    target = _source_install(
        finding, identity.source_excerpt, identity.source_locator, post.text
    )
    if (
        not target
        or identity.event_dossier_source.claims.filter(
            reported_product_id=identity.reported_product_id,
            reported_relationship_type__code="installs",
            related_offering_name=target,
            source_locator=identity.source_locator,
            source_archive_id=identity.source_archive_id,
        ).exists()
    ):
        return False
    native = native_creator_evidence(bytes(identity.source_archive.body), post, finding)
    if not native or native.witnessed_install != target:
        return False
    add_claim(
        identity.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="numbered-install:" + str(identity.pk),
        assertion_text=f"{finding['observed_name']} installs {target}.",
        source_excerpt=identity.source_excerpt,
        source_locator=identity.source_locator,
        extraction_version="pulse-witnessed-install-v1",
        reported_product_id=identity.reported_product_id,
        source_archive_id=identity.source_archive_id,
        reported_relationship_type_id=relationship_type_id("installs"),
        related_offering_name=target,
    )
    return True
