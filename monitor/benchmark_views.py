"""Opt-in, read-only aggregate comparisons; never fetch providers on a request."""

from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.benchmark_attribution import UseNotPermitted, enforce_use
from core.benchmark_metric_series import build_comparison
from core.models import MetricCollectionContract

# This preset's Arena history read exhausted web workers. There is no published
# result for the web views to serve while the on-request build is suspended.
_UNAVAILABLE_PRESET = "deepseek-response"
_UNAVAILABLE_MESSAGE = gettext_lazy("Historical charts are not available yet.")


def pulse_labels():
    return {
        text: gettext(text)
        for text in (
            "Change from reference-week average (%)",
            "Not available",
            "Reference mean",
            "Reference week unavailable",
            "Three-day mean",
            "Reported rolling 30-day counter",
            "Nonpositive reference mean: percentage change is unavailable",
            "OpenCode Go + free traffic only",
            "Adjacent actual HF snapshots unavailable",
            "Arena score",
            "Rank · lower is better",
            "Reported battles",
            "Reference week",
            "fixed raw means",
            "actual publication",
            "held published state",
            "unavailable",
            "score comparability",
            "source timezone",
            "Score",
            "interval",
            "rank",
            "Linear scale",
            "trailing three-day means",
            "daily values",
            "relative to fixed raw reference-week means",
            "A common complete reference week is unavailable. Raw values remain inspectable.",
        )
    }


def _contract(contract_id, preset):
    if not settings.BENCHMARK_METRICS_ENABLED:
        raise Http404
    contract = get_object_or_404(
        MetricCollectionContract.objects.select_related("taxonomy_version"),
        pk=contract_id,
    )
    if preset not in contract.methodology.get("comparisons", {}):
        raise Http404
    return contract


def _authorize(request, contract, result, use):
    staging_owner = settings.OLLIJA_STAGING_MODE and (
        (getattr(request.user, "email", "") or "").strip().casefold()
        in settings.OLLIJA_STAGING_ALLOWED_EMAILS
    )
    review = (
        getattr(settings, "BENCHMARK_REVIEW_ENABLED", False)
        and request.user.is_authenticated
        and (staging_owner or (settings.DEBUG and request.user.is_staff))
    )
    enforce_use(
        contract, result, "isolated_review" if review else use, isolated_review=review
    )
    return review


@require_GET
@never_cache
def pulse(request, contract_id, preset):
    contract = _contract(contract_id, preset)
    if preset == _UNAVAILABLE_PRESET:
        return HttpResponse(
            _UNAVAILABLE_MESSAGE, content_type="text/plain; charset=utf-8", status=503
        )
    comparisons = contract.methodology["comparisons"]
    try:
        result = build_comparison(
            contract, preset, request.GET.get("start"), request.GET.get("end")
        )
        _authorize(request, contract, result, "public_charts")
    except UseNotPermitted:
        return JsonResponse(
            {"error": "This comparison is not cleared for this use."}, status=403
        )
    except ValueError:
        return JsonResponse(
            {"error": "Invalid comparison dates or measurement configuration."},
            status=400,
        )
    return render(
        request,
        "monitor/benchmark_pulse.html",
        {
            "contract": contract,
            "preset": preset,
            "comparison": comparisons[preset],
            "comparisons": {
                key: item
                for key, item in comparisons.items()
                if not comparisons[preset].get("chart_kind")
                or (
                    item.get("chart_kind") == "release_response_v1"
                    and item["lines"][2]["source"]
                    == comparisons[preset]["lines"][2]["source"]
                )
            },
            "pulse_labels": pulse_labels(),
        },
    )


@require_GET
@never_cache
def series(request, contract_id, preset):
    contract = _contract(contract_id, preset)
    if preset == _UNAVAILABLE_PRESET:
        return JsonResponse({"error": _UNAVAILABLE_MESSAGE}, status=503)
    try:
        result = build_comparison(
            contract, preset, request.GET.get("start"), request.GET.get("end")
        )
        _authorize(request, contract, result, "numeric_export")
    except UseNotPermitted:
        return JsonResponse(
            {"error": "This comparison is not cleared for this use."}, status=403
        )
    except ValueError:
        return JsonResponse(
            {"error": "Invalid comparison dates or measurement configuration."},
            status=400,
        )
    return JsonResponse(result, json_dumps_params={"allow_nan": False})
