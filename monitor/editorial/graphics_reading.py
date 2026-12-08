"""Resolve only selected, verified Graphics media for one published edition."""

import hashlib
import re
from dataclasses import dataclass

from botocore.exceptions import BotoCoreError, ClientError
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import InvalidStorageError, storages

from core.models import ContentPicture, OriginalContent, OriginalContentCall
from monitor.original_content import WORKFLOWS

from .graphics_artifacts import PROVENANCE_FIELDS, validate_still
from .graphics_generation import MAX_VIDEO_DURATION_MS, MIN_VIDEO_DURATION_MS

MAX_VIDEO_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class GraphicsAssets:
    still: ContentPicture
    video: ContentPicture | None = None
    aspect_ratio: str | None = None


def _aspect_ratio_from_call(call):
    packet = getattr(call, 'request_packet', None)
    if not isinstance(packet, dict):
        return None
    raw = packet.get('aspect_ratio')
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r'\s*(\d+)\s*[:/]\s*(\d+)\s*', raw)
    if not match:
        return None
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return None
    return f'{width} / {height}'


def _source_content(text, *, predecessors_by_id=None):
    content = text.narrative
    copy = text.provenance
    if not isinstance(copy, dict) or copy.get('schema_version') != 'graphics-copy/v1':
        raise ValueError('not Graphics copy')
    candidate = copy.get('candidate_id')
    if candidate == 'A':
        return content, candidate
    if candidate != 'B' or not isinstance(content.provenance, dict):
        raise ValueError('invalid Graphics candidate')
    fallback = content.provenance
    if fallback.get('schema_version') != 'graphics-fallback/v1':
        raise ValueError('missing fallback provenance')
    predecessor_id = fallback.get('predecessor_id')
    if predecessors_by_id is not None:
        original = predecessors_by_id.get(predecessor_id)
        if (
            original is None
            or original.run_id != content.run_id
            or original.story_id != content.story_id
            or original.workflow_key != content.workflow_key
        ):
            raise ValueError('invalid fallback predecessor')
    else:
        original = OriginalContent.objects.filter(
            pk=predecessor_id, run_id=content.run_id,
            story_id=content.story_id, workflow_key=content.workflow_key,
        ).first()
        if original is None:
            raise ValueError('invalid fallback predecessor')
    return original, candidate


def _attached(picture, text, track):
    return (
        picture.text_id == text.pk
        and picture.run_id == text.narrative.run_id
        and picture.content_kind == track
        and picture.content_id == str(text.public_id)
        and picture.state == 'complete'
    )


def _valid_video(
    picture, text, track, source, candidate, still, storage,
    *, verify_bytes=True, calls_by_id=None,
):
    metadata = picture.provenance
    if not isinstance(metadata, dict) or set(metadata) != PROVENANCE_FIELDS | {'decode_receipt'}:
        return False
    if (
        not _attached(picture, text, track)
        or metadata['schema_version'] != 'graphics-artifact/v1'
        or metadata['role'] != 'video'
        or metadata['candidate_id'] != candidate
        or metadata['mime'] != 'video/mp4'
        or metadata['content_id'] != str(source.pk)
        or type(metadata['producer_call_id']) is not int
        or not re.fullmatch(r'[0-9a-f]{64}', picture.generated_sha256 or '')
        or not picture.generated_storage_name
    ):
        return False
    call = (
        calls_by_id.get(metadata['producer_call_id'])
        if calls_by_id is not None
        else OriginalContentCall.objects.filter(pk=metadata['producer_call_id']).first()
    )
    if not call or call.run_id != source.run_id or call.workflow_key != source.workflow_key or call.kind != 'media' or call.state != 'completed':
        return False
    stages = ('V1',) if candidate == 'A' else ('V1', 'V-B')
    if not any(call.request_identity == f'graphics:{source.run_id}:{stage}' and call.stage == f'gfx:{source.run_id}:{stage}' for stage in stages):
        return False
    receipt = metadata['decode_receipt']
    if not isinstance(receipt, dict) or set(receipt) != {
        'schema_version', 'sha256', 'mime', 'run_id', 'producer_call_id',
        'duration_ms', 'input_still_sha256',
    }:
        return False
    if (
        receipt['schema_version'] != 'graphics-video-decode/v1'
        or receipt['sha256'] != picture.generated_sha256
        or receipt['mime'] != 'video/mp4'
        or receipt['run_id'] != str(source.run_id)
        or type(receipt['producer_call_id']) is not int
        or receipt['producer_call_id'] != call.pk
        or type(receipt['duration_ms']) is not int
        or not MIN_VIDEO_DURATION_MS <= receipt['duration_ms'] <= MAX_VIDEO_DURATION_MS
        or receipt['input_still_sha256'] != still.generated_sha256
    ):
        return False
    # Feed rows advertise only the already saved, lineage-checked artifact.
    # The media endpoint calls this with byte verification before serving it.
    if not verify_bytes:
        return True
    try:
        total = 0
        checksum = hashlib.sha256()
        with storage.open(picture.generated_storage_name, 'rb') as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_VIDEO_BYTES:
                    return False
                checksum.update(chunk)
        return total > 0 and checksum.hexdigest() == picture.generated_sha256
    except (OSError, ValueError, BotoCoreError, ClientError):
        return False


def _eligible_graphics_text(edition):
    text = getattr(edition, '_original_content_text', None)
    if (
        text is None
        or text.narrative.status != 'approved'
        or not text.public_id
        or str(text.public_id) != str(edition.pk)
        or text.narrative.story_id != edition.story_id
        or text.narrative.workflow_key != WORKFLOWS.get(edition.track)
    ):
        return None
    return text


def graphics_assets_for_editions(
    editions, *, include_video=True, verify_video_bytes=False, verify_still_bytes=False,
):
    """Batch-resolve validated Graphics assets across editions in at most 3 SQL queries."""
    editions = list(editions)
    if not editions:
        return {}
    storage = None
    if verify_video_bytes or verify_still_bytes:
        try:
            storage = storages['editorial_media']
        except (KeyError, InvalidStorageError, ImproperlyConfigured, BotoCoreError, ClientError):
            return {}

    eligible = []
    predecessor_ids = set()
    for edition in editions:
        text = _eligible_graphics_text(edition)
        if text is None:
            continue
        copy = text.provenance
        if not isinstance(copy, dict) or copy.get('schema_version') != 'graphics-copy/v1':
            continue
        candidate = copy.get('candidate_id')
        if candidate == 'B' and isinstance(text.narrative.provenance, dict):
            pid = text.narrative.provenance.get('predecessor_id')
            if pid is not None:
                predecessor_ids.add(pid)
        eligible.append((edition, text))
    if not eligible:
        return {}

    predecessors_by_id = (
        {
            row.pk: row
            for row in OriginalContent.objects.filter(pk__in=predecessor_ids)
        }
        if predecessor_ids
        else {}
    )

    resolved_sources = []
    for edition, text in eligible:
        try:
            source, candidate = _source_content(text, predecessors_by_id=predecessors_by_id)
        except (TypeError, ValueError):
            continue
        resolved_sources.append((edition, text, source, candidate))
    if not resolved_sources:
        return {}

    text_ids = [text.pk for _, text, _, _ in resolved_sources]
    pictures_by_text = {}
    call_ids = set()
    for picture in ContentPicture.objects.filter(
        text_id__in=text_ids, state='complete',
    ).order_by('created_at', 'pk'):
        pictures_by_text.setdefault(picture.text_id, []).append(picture)
        metadata = picture.provenance
        if isinstance(metadata, dict) and type(metadata.get('producer_call_id')) is int:
            call_ids.add(metadata['producer_call_id'])

    calls_by_id = (
        {call.pk: call for call in OriginalContentCall.objects.filter(pk__in=call_ids)}
        if call_ids
        else {}
    )

    results = {}
    for edition, text, source, candidate in resolved_sources:
        rows = [
            picture for picture in pictures_by_text.get(text.pk, ())
            if _attached(picture, text, edition.track)
        ]
        stills = []
        for picture in rows:
            try:
                validate_still(
                    picture, content=source, candidate=candidate, storage=storage,
                    verify_bytes=verify_still_bytes, calls_by_id=calls_by_id,
                )
            except (OSError, ValueError, TypeError, KeyError, BotoCoreError, ClientError):
                continue
            stills.append(picture)
        # Ambiguous attachments never silently pick the newest.
        if len(stills) != 1:
            continue
        still = stills[0]
        still_call = calls_by_id.get(still.provenance['producer_call_id'])
        aspect_ratio = _aspect_ratio_from_call(still_call)
        if not include_video:
            results[edition.pk] = GraphicsAssets(still=still, aspect_ratio=aspect_ratio)
            continue
        videos = [
            picture for picture in rows
            if _valid_video(
                picture, text, edition.track, source, candidate, still, storage,
                verify_bytes=verify_video_bytes, calls_by_id=calls_by_id,
            )
        ]
        results[edition.pk] = GraphicsAssets(
            still=still,
            video=videos[0] if len(videos) == 1 else None,
            aspect_ratio=aspect_ratio,
        )
    return results


def graphics_assets(edition, *, include_video=True, verify_video_bytes=True, verify_still_bytes=True):
    """Return validated still and optional video, never a raw source or reserve."""
    return graphics_assets_for_editions(
        [edition],
        include_video=include_video,
        verify_video_bytes=verify_video_bytes,
        verify_still_bytes=verify_still_bytes,
    ).get(edition.pk)


def is_graphics_edition(edition):
    text = getattr(edition, '_original_content_text', None)
    if text is None:
        return False
    provenance = text.provenance if isinstance(text.provenance, dict) else {}
    producer = text.producing_call
    return (provenance.get('schema_version') == 'graphics-copy/v1'
            or (producer is not None and producer.request_identity.startswith('graphics:')))
