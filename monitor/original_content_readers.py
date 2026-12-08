"""Saved shared-content projections with the existing story/edition URL contract."""

from types import SimpleNamespace

from django.core import signing
from django.db.models import Case, DateTimeField, F, Q, When, Window
from django.db.models.functions import RowNumber

from core.models import OriginalContentSelection, OriginalContentText
from monitor.original_content import WORKFLOWS, chatter_pool, featured_scope


def text_query(track):
    return (
        OriginalContentText.objects.filter(
            narrative__workflow_key=WORKFLOWS[track],
            narrative__status="approved",
            public_id__isnull=False,
        )
        .annotate(edition_published_at=Case(
            When(narrative__consideration_state__isnull=False, then=F("created_at")),
            default=F("narrative__published_at"), output_field=DateTimeField(),
        ))
        .select_related("narrative__run", "producing_call")
        .defer(
            "narrative__run__snapshot", "narrative__run__config_snapshot",
            "narrative__run__decisions", "narrative__run__outcome",
            "producing_call__request_packet", "producing_call__response_payload",
            "producing_call__provenance",
        )
        .prefetch_related("sources")
    )


def saved_edition(text):
    """Read-only compatibility shape; the public UUID never becomes the integer PK."""
    parent = text.narrative
    return SimpleNamespace(
        id=text.public_id,
        pk=text.public_id,
        story_id=parent.story_id,
        track=next(
            track for track, key in WORKFLOWS.items() if key == parent.workflow_key
        ),
        locale=text.locale,
        revision=parent.revision,
        headline=text.headline,
        byline=text.secondary,
        article=text.body,
        published_at=text.created_at if parent.consideration_state is not None else parent.published_at,
        importance=parent.importance,
        occurred_at=parent.occurred_at,
        fingerprint=parent.fingerprint,
        selection=parent.selection,
        evidence=parent.provenance.get("evidence", {}),
        voice=text.provenance.get("voice", {}),
        model=parent.provenance.get("model", ""),
        assessment=SimpleNamespace(cutoff=parent.run.facts_as_of, pk=parent.run_id),
        _original_content_text=text,
    )


def shared_story(story_id, track, locale="en", pinned=None):
    query = text_query(track).filter(narrative__story_id=story_id)
    if pinned:
        query = query.filter(public_id=pinned)
    text = query.filter(locale=locale).order_by("-narrative__revision").first()
    if text is None:
        text = query.filter(locale="en").order_by("-narrative__revision").first()
    return saved_edition(text) if text is not None else None


def shared_feed_payload(
    cfg, *, track, locale, cursor, limit, source_locale=None, editorial_group=None,
    stable_locale=False,
):
    from monitor.editorial.readers import (
        _archive_cursor,
        edition_payload,
        pictures_for_editions,
    )

    requested_locale = locale
    pool_query = text_query(track)
    if source_locale is not None or editorial_group is not None:
        if track != "chatter":
            raise ValueError("only Chatter supports source pools")
        source_locale, editorial_group = chatter_pool(source_locale, editorial_group)
        pool_query = pool_query.filter(
            narrative__source_locale_id=source_locale,
            narrative__editorial_group=editorial_group,
        )
    else:
        # The old global feed remains stable until its caller selects pool mode.
        pool_query = pool_query.filter(narrative__consideration_state__isnull=True, narrative__source_locale__isnull=True)
    value = _archive_cursor(cursor, requested_locale=locale, stable_locale=stable_locale)
    if value is not None and stable_locale:
        locale = value["locale"]
    elif locale != "en" and not pool_query.filter(locale=locale).exists():
        locale = "en"
    query = pool_query.filter(locale=locale).order_by(
        "-edition_published_at", "-public_id"
    )
    if value is not None:
        if (
            value["track"] != track or value["locale"] != locale
            or value.get("source_locale") != source_locale
            or value.get("editorial_group") != editorial_group
        ):
            raise ValueError("cursor filter mismatch")
        query = query.filter(
            Q(edition_published_at__lt=value["at"])
            | Q(edition_published_at=value["at"], public_id__lt=value["id"])
        )
    editions = [saved_edition(text) for text in query[: limit + 1]]
    more = len(editions) > limit
    editions = editions[:limit]
    pointer = (
        OriginalContentSelection.objects.filter(
            scope_key=featured_scope(
                WORKFLOWS[track], locale,
                source_locale=source_locale, editorial_group=editorial_group,
            )
        ).first()
        if track == "chatter"
        else None
    )
    selected = pool_query.filter(pk=pointer.text_id, locale=locale).first() if pointer else None
    current = saved_edition(selected) if selected else None
    history = (
        [
            saved_edition(text)
            for text in pool_query
            .filter(locale=locale)
            .exclude(narrative__story_id=current.story_id if current else None)
            .annotate(
                story_rank=Window(
                    expression=RowNumber(),
                    partition_by=[F("narrative__story_id")],
                    order_by=[
                        F("edition_published_at").desc(),
                        F("public_id").desc(),
                    ],
                )
            )
            .filter(story_rank=1)
            .order_by("-edition_published_at", "-public_id")[:5]
        ]
        if track == "chatter"
        else []
    )
    next_cursor = (
        sign_archive_cursor(
            build_chatter_cursor_anchor(
                editions[-1],
                track=track,
                locale=locale,
                source_locale=source_locale,
                editorial_group=editorial_group,
                requested_locale=requested_locale,
                stable_locale=stable_locale,
            )
        )
        if more
        else ""
    )
    all_editions = {
        e.pk: e for e in editions + history + ([current] if current else [])
    }
    pictures = pictures_for_editions(all_editions.values(), cfg)
    payloads = {
        pk: edition_payload(e, cfg, pictures=pictures) for pk, e in all_editions.items()
    }
    return {
        "track": track,
        "locale": locale,
        "requested_locale": requested_locale,
        "hero": payloads[current.pk] if current else None,
        "history": [payloads[e.pk] for e in history],
        "items": [payloads[e.pk] for e in editions],
        "next_cursor": next_cursor,
    }


def build_chatter_cursor_anchor(
    edition, *, track, locale, source_locale, editorial_group, requested_locale, stable_locale=False,
):
    """Build an unsigned archive cursor anchor dict (signed on read in pushinweight-web)."""
    return {
        "track": track,
        "locale": locale,
        "source_locale": source_locale,
        "editorial_group": editorial_group,
        "at": edition.published_at.isoformat(),
        "id": str(edition.pk),
        **({"requested_locale": requested_locale} if stable_locale else {}),
    }


def sign_archive_cursor(anchor):
    return signing.dumps(anchor, salt="editorial-archive")


def build_prepared_chatter_snapshot(locale, *, now=None, limit=20):
    """Build a pure-DB default Chatter pool snapshot without env vars or signing secrets."""
    from monitor.editorial.chatter_status import delay_inputs
    from monitor.editorial.graphics_reading import (
        graphics_assets_for_editions,
        is_graphics_edition,
    )
    from monitor.editorial.readers import edition_payload

    track = "chatter"
    requested_locale = "zh-cn" if locale in ("zh_cn", "zh-hans", "zh_hans", "zh-CN") else locale
    source_locale, editorial_group = chatter_pool(requested_locale, "rest")
    effective_locale = requested_locale

    pool_query = text_query(track).filter(
        narrative__source_locale_id=source_locale,
        narrative__editorial_group=editorial_group,
    )
    if effective_locale != "en" and not pool_query.filter(locale=effective_locale).exists():
        effective_locale = "en"
    query = pool_query.filter(locale=effective_locale).order_by(
        "-edition_published_at", "-public_id"
    )
    editions = [saved_edition(text) for text in query[: limit + 1]]
    more = len(editions) > limit
    editions = editions[:limit]
    pointer = OriginalContentSelection.objects.filter(
        scope_key=featured_scope(
            WORKFLOWS[track], effective_locale,
            source_locale=source_locale, editorial_group=editorial_group,
        )
    ).first()
    selected = pool_query.filter(pk=pointer.text_id, locale=effective_locale).first() if pointer else None
    current = saved_edition(selected) if selected else None
    history = [
        saved_edition(text)
        for text in pool_query
        .filter(locale=effective_locale)
        .exclude(narrative__story_id=current.story_id if current else None)
        .annotate(
            story_rank=Window(
                expression=RowNumber(),
                partition_by=[F("narrative__story_id")],
                order_by=[
                    F("edition_published_at").desc(),
                    F("public_id").desc(),
                ],
            )
        )
        .filter(story_rank=1)
        .order_by("-edition_published_at", "-public_id")[:5]
    ]
    all_editions = {
        e.pk: e for e in editions + history + ([current] if current else [])
    }
    graphics_editions = [e for e in all_editions.values() if is_graphics_edition(e)]
    graphics_map = graphics_assets_for_editions(
        graphics_editions, verify_video_bytes=False, verify_still_bytes=False,
    )
    pictures = {pk: graphics_map.get(pk) for pk in all_editions}
    payloads = {}
    for pk, edition in all_editions.items():
        item = edition_payload(edition, None, pictures=pictures)
        if not is_graphics_edition(edition):
            item["asset_needs_live_resolution"] = True
        payloads[pk] = item

    anchor = (
        build_chatter_cursor_anchor(
            editions[-1],
            track=track,
            locale=effective_locale,
            source_locale=source_locale,
            editorial_group=editorial_group,
            requested_locale=requested_locale,
            stable_locale=True,
        )
        if more
        else None
    )
    return {
        "track": track,
        "locale": effective_locale,
        "requested_locale": requested_locale,
        "source_locale": source_locale,
        "editorial_group": editorial_group,
        "hero": payloads[current.pk] if current else None,
        "history": [payloads[e.pk] for e in history],
        "items": [payloads[e.pk] for e in editions],
        "next_cursor_anchor": anchor,
        "delay_inputs": delay_inputs(now),
    }
