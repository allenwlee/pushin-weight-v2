"""Saved, approved reader projection. No generation, raw evidence or internal audit."""

from urllib.parse import urlencode

from django.core import signing
from django.core.files.storage import storages
from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber
from django.urls import reverse

from core.models import (
    EditorialEdition,
    EditorialHero,
    EditorialPicture,
    PersonBrandAffiliation,
)
from monitor.original_content import shared_storage, source_payload

from .graphics_reading import (
    GraphicsAssets,
    graphics_assets_for_editions,
    is_graphics_edition,
)
from .pictures import assignment_eligible

LOCALES = {"en", "zh-cn", "ja"}
TRACKS = {"chatter", "pulse"}


def picture_for_edition(edition, cfg):
    return pictures_for_editions([edition], cfg).get(edition.pk)


def pictures_for_editions(editions, cfg):
    enabled = [e for e in editions if cfg.picture_mode(e.track, "x") != "off"]
    graphics_editions = [e for e in enabled if is_graphics_edition(e)]
    resolved = graphics_assets_for_editions(
        graphics_editions, verify_video_bytes=False, verify_still_bytes=False,
    )
    graphics = {e.pk: resolved.get(e.pk) for e in graphics_editions}
    enabled = [e for e in enabled if not is_graphics_edition(e)]
    if not enabled:
        return graphics
    rows = list(
        EditorialPicture.objects.filter(
            content_kind__in={e.track for e in enabled},
            content_id__in=[str(e.pk) for e in enabled],
            source_media__isnull=False,
        )
        .select_related("source_media", "person_media__media")
        .order_by("content_kind", "content_id", "-created_at")
        .distinct("content_kind", "content_id")
    )
    affiliations = {
        role.pk: role
        for role in PersonBrandAffiliation.objects.select_related("person").filter(
            pk__in=[
                r.provenance.get("affiliation_id") for r in rows if r.person_media_id
            ]
        )
    }
    eligible = {
        (r.content_kind, r.content_id): r
        for r in rows
        if assignment_eligible(r, cfg, affiliations=affiliations)
    }
    return {**graphics, **{e.pk: eligible.get((e.track, str(e.pk))) for e in enabled}}


def asset_payload(edition, cfg, pictures=None):
    picture = (
        picture_for_edition(edition, cfg)
        if pictures is None
        else pictures.get(edition.pk)
    )
    if picture is None:
        return None
    if isinstance(picture, GraphicsAssets):
        def graphics_url(asset):
            return reverse("editorial_asset", kwargs={"story_id": edition.story_id, "picture_id": asset.pk, "variant": "generated"})
        poster_url = graphics_url(picture.still)
        sha16 = (picture.still.generated_sha256 or "")[:16]
        poster_thumb = (
            f"{poster_url}?{urlencode({'v': sha16, 'w': 640, 'fmt': 'webp'})}"
            if sha16
            else poster_url
        )
        payload = {
            "type": "video" if picture.video else "image",
            "url": graphics_url(picture.video or picture.still),
            "poster": poster_url,
            "poster_thumb": poster_thumb,
            "preload": "none",
            "generated": True,
            "caption": "Illustration",
        }
        if picture.aspect_ratio:
            payload["aspect_ratio"] = picture.aspect_ratio
        return payload
    args = {"story_id": edition.story_id, "picture_id": picture.pk}
    photo_url = reverse("editorial_asset", kwargs={**args, "variant": "source"})
    generated = (
        cfg.picture_mode(edition.track, "x") == "derive"
        and picture.state == "complete"
        and picture.generated_storage_name
        and storages["editorial_media"].exists(picture.generated_storage_name)
    )
    return {
        "type": "video" if generated else "image",
        "url": reverse("editorial_asset", kwargs={**args, "variant": "generated"})
        if generated
        else photo_url,
        "poster": photo_url,
        "generated": bool(generated),
        "caption": ("AI-generated illustration · " if generated else "")
        + picture.provenance.get("person_name", "Source image"),
    }


def edition_payload(edition, cfg, *, pictures=None):
    text = getattr(edition, "_original_content_text", None)
    sources = (
        source_payload(text)
        if text is not None
        else list(
            {
                source.get("id") or source["url"]: {
                    "url": source["url"],
                    "label": source.get("author_handle") or "X",
                }
                for source in edition.evidence.get("sources", [])
                if source.get("url", "").startswith("https://x.com/")
            }.values()
        )
    )
    return {
        "id": str(edition.pk),
        "story_id": str(edition.story_id),
        "track": edition.track,
        "locale": edition.locale,
        "headline": edition.headline,
        "byline": edition.byline,
        "article": edition.article,
        "published_at": edition.published_at.isoformat(),
        "revision": edition.revision,
        "url": reverse("editorial_story", kwargs={"story_id": edition.story_id})
        + "?"
        + urlencode(
            {"track": edition.track, "lang": edition.locale, "edition": str(edition.pk)}
        ),
        "source_count": len(sources),
        "sources": sources,
        "chart_support": edition.selection.get("chart_support", "unavailable"),
        "asset": asset_payload(edition, cfg, pictures),
    }


def _archive_cursor(cursor, *, requested_locale, stable_locale):
    if not cursor:
        return None
    value = signing.loads(cursor, salt="editorial-archive")
    if stable_locale and value.get("requested_locale") != requested_locale:
        raise ValueError("cursor filter mismatch")
    return value


def feed_payload(
    cfg, *, track="chatter", locale="en", cursor="", limit=20,
    source_locale=None, editorial_group=None, stable_locale=False,
):
    if track not in TRACKS or locale not in LOCALES:
        raise ValueError("unsupported track or locale")
    if shared_storage():
        from monitor.original_content_readers import shared_feed_payload

        if track == "chatter" and cfg.chatter.enabled and source_locale is None and editorial_group is None:
            source_locale, editorial_group = locale, "rest"
        payload = shared_feed_payload(
            cfg, track=track, locale=locale, cursor=cursor, limit=limit,
            source_locale=source_locale, editorial_group=editorial_group,
            stable_locale=stable_locale,
        )
        if track == "chatter" and cfg.chatter.enabled:
            from .chatter_status import delay_status
            payload["delay"] = delay_status(activated_at=cfg.chatter.activated_at)
        return payload
    if source_locale is not None or editorial_group is not None:
        raise ValueError("Chatter pools require shared storage")
    requested_locale = locale
    value = _archive_cursor(cursor, requested_locale=locale, stable_locale=stable_locale)
    if value is not None and stable_locale:
        locale = value["locale"]
    elif (
        locale != "en"
        and not EditorialEdition.objects.filter(track=track, locale=locale).exists()
    ):
        locale = "en"
    query = EditorialEdition.objects.filter(track=track, locale=locale).order_by(
        "-published_at", "-id"
    )
    if value is not None:
        if value["track"] != track or value["locale"] != locale:
            raise ValueError("cursor filter mismatch")
        query = query.filter(
            Q(published_at__lt=value["at"])
            | Q(published_at=value["at"], id__lt=value["id"])
        )
    editions = list(query[: limit + 1])
    more = len(editions) > limit
    editions = editions[:limit]
    hero = (
        EditorialHero.objects.filter(key=f"chatter:{locale}")
        .select_related("edition")
        .first()
        if track == "chatter"
        else None
    )
    current = hero.edition if hero else None
    history = (
        list(
            EditorialEdition.objects.filter(track="chatter", locale=locale)
            .exclude(story_id=current.story_id if current else None)
            .annotate(
                story_rank=Window(
                    expression=RowNumber(),
                    partition_by=[F("story_id")],
                    order_by=[F("published_at").desc(), F("id").desc()],
                )
            )
            .filter(story_rank=1)
            .order_by("-published_at", "-id")[:5]
        )
        if track == "chatter"
        else []
    )
    next_cursor = (
        signing.dumps(
            {
                "track": track,
                "locale": locale,
                "at": editions[-1].published_at.isoformat(),
                "id": str(editions[-1].pk),
                **({"requested_locale": requested_locale} if stable_locale else {}),
            },
            salt="editorial-archive",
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


def longitudinal_subject(edition):
    """Private G3 handoff; history never changes G2's selection decision."""
    return {
        "story_id": str(edition.story_id),
        "edition_id": str(edition.pk),
        "brand_keys": edition.selection.get("brand_keys", []),
        "post_ids": edition.evidence.get("post_ids", []),
        "evidence_cutoff": edition.evidence.get("cutoff"),
        "development_at": edition.occurred_at.isoformat(),
    }


def find_saved_edition(story_id, track, *, locale="en", pinned=None):
    if shared_storage():
        from monitor.original_content_readers import shared_story

        return shared_story(story_id, track, locale, pinned)
    query = EditorialEdition.objects.filter(story_id=story_id, track=track)
    if pinned:
        query = query.filter(pk=pinned)
    return (
        query.filter(locale=locale).order_by("-revision").first()
        or query.filter(locale="en").order_by("-revision").first()
    )


def build_prepared_chatter(kind, locale, now):
    """Build one default Chatter pool snapshot for Redis without editorial env vars."""
    from monitor.original_content_readers import build_prepared_chatter_snapshot
    from monitor.prepared_reader_components import ComponentKey

    if kind != "chatter-feed":
        raise ValueError(f"Unsupported prepared Chatter component {kind}")
    data = build_prepared_chatter_snapshot(locale, now=now)
    return ComponentKey(kind, locale, ()), data, None


def restore_prepared_chatter(
    record, cfg, *, requested_locale, stable_locale=False, limit=20, now=None,
):
    """Restore a prepared Chatter Redis record under live web access, picture_mode, delay, and cursor signing."""
    from copy import deepcopy
    from uuid import UUID

    from core.models import OriginalContentText
    from monitor.editorial.chatter_status import delay_from_inputs
    from monitor.original_content_readers import saved_edition, sign_archive_cursor

    if record is None or not isinstance(record.data, dict):
        return None
    data = record.data
    if (
        data.get("track") != "chatter"
        or data.get("requested_locale") != requested_locale
        or not isinstance(data.get("items"), list)
        or not isinstance(data.get("history"), list)
    ):
        return None

    items = [deepcopy(item) for item in data["items"][:limit]]
    hero = deepcopy(data["hero"]) if isinstance(data.get("hero"), dict) else None
    history = [deepcopy(item) for item in data["history"]]

    all_items = items + history + ([hero] if hero else [])
    pictures_off = cfg.picture_mode("chatter", "x") == "off"
    if pictures_off:
        for item in all_items:
            item.pop("asset_needs_live_resolution", None)
            item["asset"] = None
    else:
        flagged_ids = []
        for item in all_items:
            if item.pop("asset_needs_live_resolution", False):
                try:
                    flagged_ids.append(UUID(item["id"]))
                except (KeyError, ValueError, TypeError):
                    continue
        if flagged_ids:
            texts = list(
                OriginalContentText.objects.select_related("narrative")
                .filter(public_id__in=set(flagged_ids))
            )
            editions = [saved_edition(t) for t in texts]
            resolved = pictures_for_editions(editions, cfg)
            assets_by_id = {
                str(edition.pk): asset_payload(edition, cfg, pictures=resolved)
                for edition in editions
            }
            for item in all_items:
                if item.get("id") in assets_by_id:
                    item["asset"] = assets_by_id[item["id"]]

    anchor = data.get("next_cursor_anchor")
    next_cursor = ""
    if isinstance(anchor, dict) and len(data["items"]) <= limit:
        signed_anchor = dict(anchor)
        if not stable_locale:
            signed_anchor.pop("requested_locale", None)
        next_cursor = sign_archive_cursor(signed_anchor)

    return {
        "track": "chatter",
        "locale": data["locale"],
        "requested_locale": requested_locale,
        "hero": hero,
        "history": history,
        "items": items,
        "next_cursor": next_cursor,
        "delay": delay_from_inputs(
            data.get("delay_inputs"),
            now=now,
            activated_at=cfg.chatter.activated_at,
        ),
    }
