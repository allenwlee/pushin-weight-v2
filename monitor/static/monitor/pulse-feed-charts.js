(() => {
  'use strict';
  const grid = document.getElementById('pulse-grid');
  if (!grid) return;

  const chartBaseUrl = grid.dataset.chartUrl;
  const locale = grid.dataset.locale || 'en';
  const labels = document.getElementById('pulse-card-labels')?.dataset || {};
  if (!chartBaseUrl) return;

  const COLORS = ['#315ccc', '#dd734e', '#439f93', '#9e65ad', '#cfad50', '#5a769d', '#d05c69', '#8b5675'];
  const SECONDARY_ARENA_METRICS = new Set([
    'rating_lower',
    'rating_upper',
    'variance',
  ]);
  const MAX_CONCURRENT = 3;
  const FETCH_TIMEOUT_MS = 15000;

  const activeCharts = new Map();
  const payloadByCard = new Map();
  const wrapByCard = new Map();
  const visibleCards = new Set();
  const activeControllers = new Set();
  const hiddenSeriesByCard = new Map();
  const pendingQueue = [];
  const startedCards = new Set();
  let inFlight = 0;

  let liveCursorPhase = 0;
  let liveCursorRaf = 0;
  const reducedMotion = Boolean(
    window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  );

  const num = (v, digits = 0) => (
    v == null ? '—' : new Intl.NumberFormat(locale, { maximumFractionDigits: digits }).format(Number(v))
  );
  const pct = v => (
    v == null ? '—' : `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1, signDisplay: 'always' }).format(Number(v))}%`
  );
  const shortDate = value => (
    value ? new Date(`${value}T00:00:00Z`).toLocaleDateString(locale, { month: 'short', day: 'numeric', timeZone: 'UTC' }) : '—'
  );
  const lineColor = (line, index) => line.color || COLORS[index % COLORS.length];

  const ARL_TOOLTIP = 'Reputable lab; licensing rights in process.';

  function labelFragment(text) {
    const frag = document.createDocumentFragment();
    const raw = String(text || '');
    const marker = 'AI Ranking Lab*';
    const idx = raw.indexOf(marker);
    if (idx < 0) {
      frag.append(document.createTextNode(raw));
      return frag;
    }
    if (idx > 0) frag.append(document.createTextNode(raw.slice(0, idx)));
    frag.append(document.createTextNode('AI Ranking Lab'));
    const star = document.createElement('span');
    star.className = 'arl-note-star';
    star.textContent = '*';
    star.dataset.tooltip = ARL_TOOLTIP;
    star.title = ARL_TOOLTIP;
    star.setAttribute('aria-label', ARL_TOOLTIP);
    frag.append(star);
    const rest = raw.slice(idx + marker.length);
    if (rest) frag.append(document.createTextNode(rest));
    return frag;
  }

  function sourceLogoNode(source) {
    const wrap = document.createElement('span');
    wrap.style.display = 'inline-flex';
    wrap.style.alignItems = 'center';
    wrap.setAttribute('aria-hidden', 'true');
    const svgs = {
      discussion: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="currentColor"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>',
      hf: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="10" fill="#FFD21E" stroke="#C79200" stroke-width="1.3"/><circle cx="8.7" cy="10" r="1.4" fill="#1F2937"/><circle cx="15.3" cy="10" r="1.4" fill="#1F2937"/><path d="M8.3 14.3c1 1.5 2.3 2.2 3.7 2.2s2.7-.7 3.7-2.2" stroke="#1F2937" stroke-width="1.6" stroke-linecap="round"/></svg>',
      openrouter: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="5" cy="12" r="2.2" fill="currentColor"/><circle cx="19" cy="6" r="2.2" fill="currentColor"/><circle cx="19" cy="18" r="2.2" fill="currentColor"/><path d="M7.2 11.2 16.8 6.8M7.2 12.8 16.8 17.2"/></svg>',
      arena: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 17.5 3 6V3h3l11.5 11.5"/><path d="m13 19 6-6"/><path d="m16 16 4 4"/><path d="M9.5 17.5 21 6V3h-3L6.5 14.5"/><path d="m11 19-6-6"/><path d="m8 16-4 4"/></svg>',
      github: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 .5C5.65.5.5 5.65.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56v-2c-3.2.7-3.87-1.54-3.87-1.54-.52-1.33-1.28-1.69-1.28-1.69-1.05-.72.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.76 2.7 1.25 3.36.96.1-.75.4-1.25.73-1.54-2.55-.29-5.24-1.28-5.24-5.68 0-1.25.45-2.28 1.19-3.08-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.8 1.19 1.83 1.19 3.08 0 4.41-2.69 5.39-5.25 5.67.41.36.78 1.06.78 2.14v3.17c0 .31.21.68.8.56A11.51 11.51 0 0 0 23.5 12C23.5 5.65 18.35.5 12 .5Z"/></svg>',
      opencode: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="4" width="19" height="16" rx="3"/><path d="m7.5 9.5 3 2.5-3 2.5M12.5 14.5h4"/></svg>',
      artificial_analysis: '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="none"><rect x="1.5" y="2.5" width="21" height="19" rx="4.5" fill="#18212d"/><text x="12" y="15.2" text-anchor="middle" fill="#ffffff" font-family="system-ui,sans-serif" font-size="8.2" font-weight="700">ARL</text></svg>',
    };
    wrap.innerHTML = Object.hasOwn(svgs, source) ? svgs[source] : '<svg class="source-logo-svg" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="12" r="5"/></svg>';
    return wrap;
  }

  function ensureLiveCursorLoop() {
    if (reducedMotion || liveCursorRaf || activeCharts.size === 0 || document.hidden) return;
    let lastTick = 0;
    function tick(ts) {
      if (activeCharts.size === 0 || document.hidden) {
        liveCursorRaf = 0;
        return;
      }
      if (ts - lastTick >= 55) {
        lastTick = ts;
        liveCursorPhase = (ts % 1500) / 1500;
        for (const [cardId, chartInst] of activeCharts.entries()) {
          if (visibleCards.size > 0 && !visibleCards.has(cardId)) continue;
          if (chartInst && chartInst.ctx && chartInst.canvas && chartInst.canvas.isConnected) {
            try {
              chartInst.draw();
            } catch {
              // Ignore destroyed/detached canvas draw errors
            }
          }
        }
      }
      liveCursorRaf = requestAnimationFrame(tick);
    }
    liveCursorRaf = requestAnimationFrame(tick);
  }

  function liveCursorPlugin() {
    return {
      id: 'pulseLiveCursor',
      afterDatasetsDraw(chartInst) {
        const { ctx } = chartInst;
        const phase = reducedMotion ? 0.35 : liveCursorPhase;
        const blinkAlpha = reducedMotion ? 1 : (0.35 + 0.65 * (0.5 + 0.5 * Math.cos(phase * Math.PI * 2)));
        const ringRadius = 4.2 + phase * 6.5;
        const ringAlpha = reducedMotion ? 0.25 : Math.max(0, (1 - phase) * 0.55);

        chartInst.data.datasets.forEach((ds, dsIdx) => {
          const meta = chartInst.getDatasetMeta(dsIdx);
          if (!meta || meta.hidden || !meta.data || !meta.data.length) return;
          let lastIdx = -1;
          for (let i = ds.data.length - 1; i >= 0; i--) {
            if (ds.data[i] != null && Number.isFinite(ds.data[i])) {
              lastIdx = i;
              break;
            }
          }
          if (lastIdx < 0) return;
          const pt = meta.data[lastIdx];
          if (!pt || !Number.isFinite(pt.x) || !Number.isFinite(pt.y)) return;
          const color = ds.borderColor || '#315ccc';

          ctx.save();
          ctx.beginPath();
          ctx.arc(pt.x, pt.y, ringRadius, 0, Math.PI * 2);
          ctx.strokeStyle = color;
          ctx.globalAlpha = ringAlpha;
          ctx.lineWidth = 1.6;
          ctx.stroke();

          ctx.beginPath();
          ctx.arc(pt.x, pt.y, 4.3, 0, Math.PI * 2);
          ctx.fillStyle = '#ffffff';
          ctx.globalAlpha = 0.95;
          ctx.fill();

          ctx.beginPath();
          ctx.arc(pt.x, pt.y, 3.0, 0, Math.PI * 2);
          ctx.fillStyle = color;
          ctx.globalAlpha = blinkAlpha;
          ctx.fill();
          ctx.restore();
        });
      },
    };
  }

  function releaseDayPlugin(releaseDate, days) {
    return {
      id: 'pulseReleaseDay',
      afterDatasetsDraw(chartInst) {
        if (!releaseDate) return;
        const idx = days.indexOf(releaseDate);
        if (idx < 0) return;
        const x = chartInst.scales.x.getPixelForValue(idx);
        const { ctx, chartArea } = chartInst;
        ctx.save();
        ctx.strokeStyle = '#6c80a1';
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(x, chartArea.top);
        ctx.lineTo(x, chartArea.bottom);
        ctx.stroke();
        ctx.restore();
      },
    };
  }

  function visiblePoints(line, payload) {
    const asOfDate = payload.as_of ? payload.as_of.slice(0, 10) : null;
    return (line.points || []).filter(point => !asOfDate || point.date <= asOfDate);
  }

  function pointPct(line, point) {
    if (!point) return null;
    const value = (line.source === 'arena' || line.source === 'artificial_analysis')
      ? point.percent
      : (point.smooth_percent != null ? point.smooth_percent : point.percent);
    if (value == null) return null;
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }

  function indexedFromFirstRaw(pts) {
    let base = null;
    for (const pt of pts) {
      if (pt && pt.raw != null) {
        const val = Number(pt.raw);
        if (Number.isFinite(val)) {
          base = val;
          break;
        }
      }
    }
    return pts.map(pt => {
      if (!pt || pt.raw == null || base == null) return null;
      const val = Number(pt.raw);
      if (!Number.isFinite(val)) return null;
      if (base === 0) return val === 0 ? 0 : null;
      return ((val - base) / Math.abs(base)) * 100;
    });
  }

  function isSecondaryArenaLine(line) {
    if (!line || line.source !== 'arena') return false;
    if (SECONDARY_ARENA_METRICS.has(line.metric)) return true;
    const key = String(line.key || '');
    return (
      key.startsWith('arena:rating_lower')
      || key.startsWith('arena:rating_upper')
      || key.startsWith('arena:variance')
    );
  }

  function lineHasData(line, payload) {
    return visiblePoints(line, payload).some(point => point.raw != null);
  }

  function renderCardChart(wrap, payload) {
    const releaseId = wrap.dataset.chartRelease;
    const canvas = wrap.querySelector('canvas');
    const loadingEl = wrap.querySelector('.card-chart-loading');
    const axisEl = wrap.querySelector('.card-chart-axis');
    const statEl = wrap.querySelector('.card-chart-stat');
    const legendEl = wrap.querySelector('.card-legend');
    if (!canvas || !window.Chart) {
      if (loadingEl) loadingEl.textContent = labels.unavailable || 'Chart unavailable';
      return;
    }

    const activeLines = (payload.lines || []).filter(
      line => !isSecondaryArenaLine(line) && line.default_visible !== false && lineHasData(line, payload)
    );
    if (!activeLines.length) {
      const sourcesCount = Number(wrap.dataset.sourcesCount || 0);
      if (loadingEl) {
        loadingEl.hidden = false;
        loadingEl.textContent = sourcesCount > 0
          ? (labels.sourcesLinkedPending || 'Source post linked — awaiting metric verification')
          : (labels.noObservations || 'No observations yet');
      }
      return;
    }

    const linesWithPct = activeLines.filter(
      line => visiblePoints(line, payload).some(point => pointPct(line, point) != null)
    );
    let mode;
    if (linesWithPct.length === activeLines.length) {
      mode = 'pct';
    } else if (activeLines.length > 1) {
      mode = 'indexed';
    } else {
      mode = 'raw';
    }
    const plotted = activeLines;
    const days = visiblePoints(plotted[0], payload).map(point => point.date);

    if (axisEl) {
      if (mode === 'pct') {
        axisEl.textContent = labels.axisPct || 'Change from reference (%)';
      } else if (mode === 'indexed') {
        axisEl.textContent = labels.axisFirstReading || 'Indexed to first reading (%)';
      } else {
        axisEl.textContent = `${plotted[0].label}${plotted[0].unit ? ` (${plotted[0].unit})` : ''}`;
      }
    }
    if (statEl) {
      statEl.textContent = `${plotted.length} ${plotted.length === 1 ? (labels.lineSingular || 'line') : (labels.linePlural || 'lines')}`;
    }

    if (!hiddenSeriesByCard.has(releaseId)) hiddenSeriesByCard.set(releaseId, new Set());
    const hiddenSet = hiddenSeriesByCard.get(releaseId);

    function drawCard() {
      const existing = activeCharts.get(releaseId);
      if (existing) existing.destroy();

      const datasets = plotted.map(line => {
        const origIdx = payload.lines.indexOf(line);
        const pts = visiblePoints(line, payload);
        let values;
        if (mode === 'pct') {
          values = pts.map(point => pointPct(line, point));
        } else if (mode === 'indexed') {
          const pctVals = pts.map(point => pointPct(line, point));
          values = pctVals.some(v => v != null) ? pctVals : indexedFromFirstRaw(pts);
        } else {
          values = pts.map(point => (point.raw != null ? Number(point.raw) : null));
        }
        const obsCount = values.filter(v => v != null).length;
        return {
          key: line.key,
          label: line.label,
          data: values,
          borderColor: lineColor(line, origIdx),
          backgroundColor: lineColor(line, origIdx),
          borderWidth: 1.85,
          pointRadius: (line.source === 'arena' || obsCount <= 3) ? 3.2 : 0,
          pointHoverRadius: 4,
          spanGaps: false,
          tension: 0.12,
          fill: false,
          hidden: hiddenSet.has(line.key),
        };
      });

      const chartInst = new Chart(canvas, {
        type: 'line',
        data: { labels: days, datasets },
        plugins: [releaseDayPlugin(payload.product?.release_date, days), liveCursorPlugin()],
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          layout: { padding: { right: 12, top: 6 } },
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: '#18212d',
              padding: 8,
              cornerRadius: 7,
              callbacks: {
                title: items => items.length ? shortDate(days[items[0].dataIndex]) : '',
                label: item => `${item.dataset.label}: ${(mode === 'pct' || mode === 'indexed') ? pct(item.parsed.y) : num(item.parsed.y, 1)}`,
              },
            },
          },
          scales: {
            x: {
              grid: { display: false },
              border: { color: '#e4e9f2' },
              ticks: {
                maxTicksLimit: 4,
                maxRotation: 0,
                color: '#657792',
                font: { size: 10 },
                callback: v => shortDate(days[v]),
              },
            },
            y: {
              grid: { color: '#eff3f9' },
              border: { display: false },
              ticks: {
                maxTicksLimit: 4,
                color: '#657792',
                font: { size: 10 },
                callback: v => (mode === 'pct' || mode === 'indexed') ? pct(v) : num(v, 0),
              },
            },
          },
        },
      });
      activeCharts.set(releaseId, chartInst);
      ensureLiveCursorLoop();
    }

    if (legendEl) {
      legendEl.replaceChildren();
      plotted.forEach(line => {
        const origIdx = payload.lines.indexOf(line);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.series = line.key;
        btn.setAttribute('aria-pressed', String(!hiddenSet.has(line.key)));
        const dot = document.createElement('i');
        dot.style.background = lineColor(line, origIdx);
        btn.append(dot, sourceLogoNode(line.source), labelFragment(line.label));
        btn.addEventListener('click', event => {
          event.stopPropagation();
          if (hiddenSet.has(line.key)) hiddenSet.delete(line.key);
          else hiddenSet.add(line.key);
          btn.setAttribute('aria-pressed', String(!hiddenSet.has(line.key)));
          drawCard();
        });
        legendEl.append(btn);
      });
    }

    if (loadingEl) loadingEl.hidden = true;
    drawCard();
  }

  async function fetchCardChart(wrap) {
    const releaseId = wrap.dataset.chartRelease;
    const loadingEl = wrap.querySelector('.card-chart-loading');
    const url = new URL(chartBaseUrl, window.location.href);
    url.searchParams.set('release', releaseId);
    url.searchParams.set('lang', locale);

    const controller = new AbortController();
    activeControllers.add(controller);
    const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    try {
      let response;
      for (let attempt = 0; attempt < 3; attempt++) {
        response = await fetch(url, { cache: 'no-store', signal: controller.signal });
        if (response.status !== 429 || attempt === 2) break;
        const rawHeader = response.headers.get('Retry-After');
        const retryAfter = (rawHeader !== null && rawHeader.trim() !== '') ? Number(rawHeader) : NaN;
        const delayMs = (Number.isFinite(retryAfter) ? Math.min(4, Math.max(1, retryAfter)) : 2) * 1000;
        await new Promise((resolve, reject) => {
          const timer = setTimeout(resolve, delayMs);
          controller.signal.addEventListener('abort', () => {
            clearTimeout(timer);
            reject(new DOMException('Aborted', 'AbortError'));
          }, { once: true });
        });
      }
      if (controller.signal.aborted || !wrap.isConnected) return;
      if (!response || !response.ok) {
        if (loadingEl) loadingEl.textContent = labels.unavailable || 'Chart unavailable';
        return;
      }
      const payload = await response.json();
      if (controller.signal.aborted || !wrap.isConnected) return;
      if (!payload || !Array.isArray(payload.lines) || !payload.lines.length) {
        const sourcesCount = Number(wrap.dataset.sourcesCount || 0);
        if (loadingEl) {
          loadingEl.textContent = sourcesCount > 0
            ? (labels.sourcesLinkedPending || 'Source post linked — awaiting metric verification')
            : (labels.noObservations || 'No observations yet');
        }
        return;
      }
      payloadByCard.set(releaseId, payload);
      renderCardChart(wrap, payload);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (loadingEl && wrap.isConnected) loadingEl.textContent = labels.unavailable || 'Chart unavailable';
    } finally {
      clearTimeout(timeoutId);
      activeControllers.delete(controller);
    }
  }

  function pumpQueue() {
    while (inFlight < MAX_CONCURRENT && pendingQueue.length > 0) {
      const wrap = pendingQueue.shift();
      inFlight += 1;
      fetchCardChart(wrap).finally(() => {
        inFlight -= 1;
        pumpQueue();
      });
    }
  }

  function enqueueCard(wrap) {
    const releaseId = wrap.dataset.chartRelease;
    if (!releaseId || startedCards.has(releaseId)) return;
    startedCards.add(releaseId);
    pendingQueue.push(wrap);
    pumpQueue();
  }

  const wraps = [...grid.querySelectorAll('.card-chart-wrap[data-chart-release]')];
  wraps.forEach(wrap => {
    const releaseId = wrap.dataset.chartRelease;
    if (releaseId) wrapByCard.set(releaseId, wrap);
    const frame = wrap.querySelector('.card-chart-frame');
    const detailUrl = wrap.dataset.detailUrl;
    if (frame && detailUrl) {
      frame.addEventListener('click', () => { window.location.href = detailUrl; });
    }
  });

  if ('IntersectionObserver' in window) {
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        const releaseId = entry.target.dataset.chartRelease;
        if (entry.isIntersecting) {
          if (releaseId) visibleCards.add(releaseId);
          enqueueCard(entry.target);
        } else if (releaseId) {
          visibleCards.delete(releaseId);
        }
      }
    }, { rootMargin: '220px 0px' });
    wraps.forEach(wrap => observer.observe(wrap));
  } else {
    wraps.forEach(wrap => {
      if (wrap.dataset.chartRelease) visibleCards.add(wrap.dataset.chartRelease);
      enqueueCard(wrap);
    });
  }

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) ensureLiveCursorLoop();
  });

  window.addEventListener('pagehide', () => {
    if (liveCursorRaf) {
      cancelAnimationFrame(liveCursorRaf);
      liveCursorRaf = 0;
    }
    for (const ctrl of activeControllers) ctrl.abort();
    activeControllers.clear();
    for (const chartInst of activeCharts.values()) chartInst.destroy();
    activeCharts.clear();
  });

  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [releaseId, payload] of payloadByCard.entries()) {
      const wrap = wrapByCard.get(releaseId);
      if (wrap && wrap.isConnected && !activeCharts.has(releaseId)) {
        renderCardChart(wrap, payload);
      }
    }
    for (const wrap of wraps) {
      const releaseId = wrap.dataset.chartRelease;
      if (releaseId && !payloadByCard.has(releaseId)) {
        startedCards.delete(releaseId);
        enqueueCard(wrap);
      }
    }
  });
})();
