<script lang="ts">
  import * as echarts from 'echarts';
  import { base } from '$app/paths';
  import { onMount } from 'svelte';
  import { m } from '$lib/paraglide/messages.js';

  let { district = '' }: { district?: string } = $props();

  type Row = [month: string, area: string, type: string, layout: string, rent: number];
  const AREAS = ['Al Reem Island', 'Yas Island', 'Al Saadiyat Island', 'Al Rahah', 'Khalifa City', 'Al Reef'];
  const LAYOUTS = ['studio', '1 bed', '2 beds', '3 beds', '4 beds', '5 beds', '5+ beds', '6+ beds'];
  const COLORS = ['#94a3b8', '#059669', '#2563eb', '#d97706', '#7c3aed', '#dc2626', '#0891b2', '#be185d'];

  let rows = $state<Row[]>([]);
  let area = $state(AREAS[0]);
  let type = $state<'apartment' | 'villa'>('apartment');
  let layoutChoice = $state('');
  let chartEl = $state<HTMLDivElement>();

  // Follow the page's district filter when it is one of the covered areas
  $effect(() => {
    if (AREAS.includes(district)) area = district;
  });

  let forType = $derived(rows.filter((r) => r[1] === area && r[2] === type));
  let available = $derived(LAYOUTS.filter((l) => forType.some((r) => r[3] === l)));
  // Falls back to all layouts if the chosen one doesn't exist for this area and type
  let layoutFilter = $derived(available.includes(layoutChoice) ? layoutChoice : '');
  let selected = $derived(layoutFilter ? forType.filter((r) => r[3] === layoutFilter) : forType);
  let months = $derived([...new Set(rows.map((r) => r[0]))].sort());
  let latest = $derived(months.at(-1) ?? '');

  // Latest value per layout with its change on the same month a year earlier
  let summary = $derived(
    LAYOUTS.flatMap((layout) => {
      const now = selected.find((r) => r[3] === layout && r[0] === latest);
      if (!now) return [];
      const yearAgo = `${Number(latest.slice(0, 4)) - 1}${latest.slice(4)}`;
      const then = selected.find((r) => r[3] === layout && r[0] === yearAgo);
      return [{ layout, rent: now[4], change: then ? (now[4] / then[4] - 1) * 100 : null }];
    })
  );

  const label = (layout: string) => (layout === 'studio' ? m.tx_layout_studio() : layout);

  onMount(() => {
    fetch(`${base}/data/rent_monthly.json`)
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((d) => (rows = d.rows))
      .catch(() => {});
  });

  $effect(() => {
    if (!chartEl) return;
    const chart = echarts.init(chartEl);
    const resize = () => chart.resize();
    window.addEventListener('resize', resize);
    chart.setOption({
      color: COLORS,
      grid: { left: 56, right: 16, top: 16, bottom: 64 },
      tooltip: {
        trigger: 'axis',
        valueFormatter: (v: unknown) => (v == null ? '-' : `AED ${Number(v).toLocaleString('en-AE')}`)
      },
      legend: { bottom: 0 },
      xAxis: { type: 'category', data: months },
      yAxis: { type: 'value', scale: true, axisLabel: { formatter: (v: number) => `${v / 1000}K` } },
      series: LAYOUTS.filter((l) => selected.some((r) => r[3] === l)).map((layout) => {
        const byMonth = new Map(selected.filter((r) => r[3] === layout).map((r) => [r[0], r[4]]));
        return {
          name: label(layout),
          type: 'line',
          showSymbol: false,
          itemStyle: { color: COLORS[LAYOUTS.indexOf(layout)] },
          data: months.map((mo) => byMonth.get(mo) ?? null)
        };
      })
    });
    return () => {
      window.removeEventListener('resize', resize);
      chart.dispose();
    };
  });
</script>

{#if rows.length}
  <div class="chart-card mt-8">
    <div class="flex flex-wrap items-start justify-between gap-3 mb-4">
      <div>
        <h3 class="text-sm font-semibold text-navy mb-1">{m.rental_monthly_title()}</h3>
        <p class="text-xs text-gray-400">{m.rental_monthly_subtitle()}</p>
      </div>
      <a
        href="{base}/data/abu-dhabi-monthly-rents.xlsx"
        download
        class="inline-flex items-center rounded-full px-4 py-1.5 text-xs font-semibold bg-brand-600 text-white hover:bg-brand-700 transition-colors"
      >
        {m.rental_monthly_download()}
      </a>
    </div>

    <div class="flex flex-wrap gap-2 mb-4">
      <select bind:value={area} aria-label={m.rental_monthly_area()} class="rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-xs">
        {#each AREAS as a}<option value={a}>{a}</option>{/each}
      </select>
      <select bind:value={type} aria-label={m.rental_monthly_type()} class="rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-xs">
        <option value="apartment">{m.tx_type_apartment()}</option>
        <option value="villa">{m.tx_type_villa()}</option>
      </select>
      <select
        value={layoutFilter}
        onchange={(e) => (layoutChoice = e.currentTarget.value)}
        aria-label={m.rental_monthly_layout()}
        class="rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-xs"
      >
        <option value="">{m.rental_monthly_all_layouts()}</option>
        {#each available as l}<option value={l}>{label(l)}</option>{/each}
      </select>
    </div>

    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2 mb-4">
      {#each summary as s}
        <div class="rounded-xl border border-gray-100 px-3 py-2">
          <p class="text-[11px] text-gray-400">{label(s.layout)} · {latest}</p>
          <p class="text-sm font-bold text-navy tabular-nums">AED {s.rent.toLocaleString('en-AE')}</p>
          {#if s.change !== null}
            <p class="text-[11px] tabular-nums {s.change >= 0 ? 'text-emerald-600' : 'text-red-500'}" dir="ltr">
              {s.change >= 0 ? '+' : ''}{s.change.toFixed(1)}%
            </p>
          {/if}
        </div>
      {/each}
    </div>

    <div bind:this={chartEl} class="w-full" style="height:300px" dir="ltr"></div>
  </div>
{/if}
