"use client";

import { useEffect, useRef, useState } from "react";

export type SpeedStep = { payments_per_second: number; wait_95: number };
type Series = { name: string; steps: SpeedStep[]; accent?: boolean };

const HEIGHT = 280;
const EDGE = { top: 16, right: 16, bottom: 44, left: 40 };
const TOO_SLOW = 2;

/** How long events wait as payments come in faster. One line per version. */
export function SpeedChart({ series }: { series: Series[] }) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(640);
  const [active, setActive] = useState<number | null>(null);

  useEffect(() => {
    const watch = new ResizeObserver(([e]) => setWidth(e.contentRect.width));
    if (box.current) watch.observe(box.current);
    return () => watch.disconnect();
  }, []);

  const rates = [...new Set(series.flatMap((s) => s.steps.map((p) => p.payments_per_second)))].sort(
    (a, b) => a - b,
  );
  const slowest = Math.max(TOO_SLOW, ...series.flatMap((s) => s.steps.map((p) => p.wait_95)));
  const top = Math.ceil(slowest);
  const [first, last] = [rates[0], rates[rates.length - 1]];
  // Each step to the right is a multiple, not a sum: 10, 100 and 1,000 are equally far apart.
  // Whole pixels, because the server and the browser round logarithms differently.
  const x = (rate: number) =>
    Math.round(
      EDGE.left +
        (Math.log(rate / first) / Math.log(last / first)) * (width - EDGE.left - EDGE.right),
    );
  const y = (seconds: number) =>
    Math.round(EDGE.top + (1 - seconds / top) * (HEIGHT - EDGE.top - EDGE.bottom));
  const ticks = [10, 30, 100, 300, 1000, 3000].filter((t) => t >= first && t <= last);

  const nearest = (clientX: number) => {
    const at = clientX - (box.current?.getBoundingClientRect().left ?? 0);
    return rates.reduce((best, r) => (Math.abs(x(r) - at) < Math.abs(x(best) - at) ? r : best));
  };
  const step = (by: number) => {
    const next = active === null ? 0 : rates.indexOf(active) + by;
    setActive(rates[Math.min(rates.length - 1, Math.max(0, next))]);
  };

  return (
    <figure>
      <div ref={box} className="relative">
        <svg
          width={width}
          height={HEIGHT}
          tabIndex={0}
          role="img"
          aria-label={`Waiting time by payments per second. ${series
            .map((s) => {
              const end = s.steps[s.steps.length - 1];
              return `${s.name}: ${end.wait_95} seconds at ${end.payments_per_second}`;
            })
            .join(". ")}. Use the arrow keys to read each point.`}
          className="block max-w-full touch-pan-y focus-visible:outline-2 focus-visible:outline-good"
          onPointerMove={(e) => setActive(nearest(e.clientX))}
          onPointerLeave={() => setActive(null)}
          onBlur={() => setActive(null)}
          onKeyDown={(e) => {
            if (e.key === "ArrowRight") step(1);
            if (e.key === "ArrowLeft") step(-1);
          }}
        >
          {Array.from({ length: top + 1 }, (_, s) => (
            <g key={s}>
              <line x1={EDGE.left} x2={width - EDGE.right} y1={y(s)} y2={y(s)} className="stroke-rule" />
              <text x={EDGE.left - 8} y={y(s)} dy="0.32em" textAnchor="end" className="fill-muted text-xs tabular-nums">
                {s === top ? `${s} s` : s}
              </text>
            </g>
          ))}
          {ticks.map((t) => (
            <text key={t} x={x(t)} y={HEIGHT - EDGE.bottom + 18} textAnchor="middle" className="fill-muted text-xs tabular-nums">
              {t.toLocaleString("en-US")}
            </text>
          ))}
          <text x={width - EDGE.right} y={HEIGHT - 6} textAnchor="end" className="fill-muted text-xs">
            Payments per second
          </text>
          <line x1={EDGE.left} x2={width - EDGE.right} y1={y(TOO_SLOW)} y2={y(TOO_SLOW)} strokeWidth={1.5} strokeDasharray="6 4" className="stroke-muted" />
          <text x={Math.round(width / 2)} y={y(TOO_SLOW) - 7} textAnchor="middle" className="fill-muted text-xs">
            Falling behind: over {TOO_SLOW} s
          </text>

          {active !== null && (
            <line x1={x(active)} x2={x(active)} y1={EDGE.top} y2={y(0)} className="stroke-muted" />
          )}
          {series.map(({ name, steps, accent }) => (
            <g key={name} className={accent ? "text-chart" : "text-muted"}>
              <polyline
                points={steps.map((p) => `${x(p.payments_per_second)},${y(p.wait_95)}`).join(" ")}
                fill="none"
                stroke="currentColor"
                strokeWidth={2}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
              {steps.map((p) => (
                <circle
                  key={p.payments_per_second}
                  cx={x(p.payments_per_second)}
                  cy={y(p.wait_95)}
                  r={p.payments_per_second === active ? 6 : 4}
                  fill="currentColor"
                  strokeWidth={2}
                  className="stroke-card"
                />
              ))}
            </g>
          ))}
        </svg>
        {active !== null && (
          <div
            className="pointer-events-none absolute top-0 rounded-md border border-rule bg-paper px-3 py-2 text-sm shadow-sm"
            style={x(active) < width / 2 ? { left: x(active) + 12 } : { right: width - x(active) + 12 }}
          >
            <p className="text-muted">{active.toLocaleString("en-US")} payments per second</p>
            {series.map((s) => {
              const point = s.steps.find((p) => p.payments_per_second === active);
              return point && (
                <p key={s.name} className="flex items-center gap-2">
                  <Key accent={s.accent} />
                  <strong className="tabular-nums">{point.wait_95.toFixed(2)} s</strong> {s.name}
                </p>
              );
            })}
          </div>
        )}
      </div>
      <figcaption className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-sm text-muted">
        {series.map((s) => (
          <span key={s.name} className="flex items-center gap-2">
            <Key accent={s.accent} /> {s.name}
          </span>
        ))}
      </figcaption>
      <details className="mt-2 text-sm text-muted">
        <summary className="w-fit cursor-pointer">Show as a table</summary>
        <table className="mt-2">
          <thead>
            <tr className="border-b border-rule text-left">
              <th scope="col" className="py-1 pr-6 font-normal">Payments per second</th>
              {series.map((s) => (
                <th key={s.name} scope="col" className="py-1 pr-6 text-right font-normal">{s.name}</th>
              ))}
            </tr>
          </thead>
          <tbody className="tabular-nums">
            {rates.map((r) => (
              <tr key={r} className="border-b border-rule">
                <th scope="row" className="py-1 pr-6 text-left font-normal">{r.toLocaleString("en-US")}</th>
                {series.map((s) => {
                  const point = s.steps.find((p) => p.payments_per_second === r);
                  return (
                    <td key={s.name} className="py-1 pr-6 text-right">
                      {point ? `${point.wait_95.toFixed(2)} s` : "–"}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

function Key({ accent }: { accent?: boolean }) {
  return <span aria-hidden className={`h-0.5 w-4 rounded-full ${accent ? "bg-chart" : "bg-muted"}`} />;
}
