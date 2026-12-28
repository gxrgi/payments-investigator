"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import {
  investigate,
  PAUSE_AFTER_MINUTES,
  usd,
  useLivePayments,
  type Exception,
  type Experiment,
  type Fault,
  type Payment,
  type Snapshot,
} from "@/lib/api";
import { AskAi, Case, Investigations, type Ask } from "@/components/investigations";
import { SiteNav } from "@/components/site-nav";
import { Card, CAUSE_NAMES, KIND_NAMES, RightAnswer } from "@/components/ui";
import { useAction } from "@/components/use-action";

const FAULTS: { kind: Fault; label: string; story: string; waiting: string }[] = [
  {
    kind: "duplicate_charge",
    label: "Charge a card twice",
    story: "One order, two charges.",
    waiting: "The processor is charging the card a second time.",
  },
  {
    kind: "wrong_fee",
    label: "Take the wrong fee",
    story: "The processor keeps more than agreed.",
    waiting: "The processor is about to report its fee.",
  },
  {
    kind: "missing_settlement",
    label: "Lose a payout",
    story: "The bank never receives the money.",
    waiting: "No error will arrive. The system has to notice the silence, about 9 seconds.",
  },
  {
    kind: "surprise",
    label: "Surprise me",
    story: "A random fault, cause kept secret.",
    waiting: "Something will go wrong with it. Watch for the mismatch.",
  },
];

// Credits are stored as negatives, so accounts that normally hold credits are flipped.
const ACCOUNTS: Record<string, { name: string; sign: 1 | -1 }> = {
  bank_cash: { name: "In the bank", sign: 1 },
  processor_receivable: { name: "Owed by the processor", sign: 1 },
  fee_expense: { name: "Fees paid", sign: 1 },
  sales: { name: "Sales", sign: -1 },
  suspense: { name: "Unexplained (suspense)", sign: -1 },
};

export function Dashboard() {
  const { snapshot, status, experiment, breakPayment } = useLivePayments();
  const [asked, setAsked] = useState<string | null>(null);

  async function ask(orderId: string) {
    await investigate(orderId);
    setAsked(orderId);
  }

  return (
    <main className="mx-auto max-w-6xl px-4 py-6 sm:px-6 sm:py-8">
      <SiteNav current="/" />
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="max-w-2xl">
          <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">
            Payments investigator
          </h1>
          <p className="mt-3 text-lg text-muted">
            The shop, the processor and the bank each keep a record of every payment. This system
            checks that all three agree, and finds out why when they don&apos;t. Break one and watch.
          </p>
        </div>
        <p role="status" className="flex items-center gap-2 text-sm text-muted">
          <span
            aria-hidden
            className={`size-2 rounded-full ${status === "live" ? "bg-good" : "bg-muted"}`}
          />
          {status === "live" ? "Live" : status === "paused" ? "Paused" : snapshot ? "Reconnecting" : "Connecting"}
        </p>
      </header>

      {status === "paused" && (
        <p className="mt-6 rounded-lg border border-rule bg-card p-4">
          Paused to save the free server&apos;s data, because nobody has used this page for{" "}
          {PAUSE_AFTER_MINUTES} minutes. Move the mouse or tap anywhere to continue.
        </p>
      )}

      {snapshot ? (
        <>
          <BreakSomething
            experiment={experiment}
            onBreak={breakPayment}
            snapshot={snapshot}
            asked={asked}
            onAsk={ask}
          />
          <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
            <Payments snapshot={snapshot} highlight={experiment?.orderId} />
            <Exceptions snapshot={snapshot} onAsk={ask} />
          </div>
          <div className="mt-6 empty:hidden">
            <Investigations
              snapshot={snapshot}
              except={experiment?.investigation?.order_id}
              asked={asked}
              onAsk={ask}
            />
          </div>
          <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
            <Ledger snapshot={snapshot} />
            <Score snapshot={snapshot} />
          </div>
        </>
      ) : (
        <WakingUp />
      )}

      <footer className="mt-10 text-sm text-muted">
        {snapshot && snapshot.stripe.n > 0
          ? "Payments marked Stripe are charged through Stripe's test mode. The rest are simulated, and no real money moves. "
          : "All payments here are simulated. "}
        Real payouts take days; this demo waits seconds.
      </footer>
    </main>
  );
}

const USUAL_WAKE_SECONDS = 60;

/** Shown until the first data arrives. The free server sleeps when nobody visits. */
function WakingUp() {
  const [seconds, setSeconds] = useState(0);

  useEffect(() => {
    const start = Date.now();
    const timer = setInterval(() => setSeconds(Math.round((Date.now() - start) / 1000)), 1000);
    return () => clearInterval(timer);
  }, []);

  // A server that is awake answers at once, so don't flash the long message.
  if (seconds < 3) return <p className="mt-10 text-muted">Connecting to the live system…</p>;

  const canMove = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
  return (
    <section className="mt-10 grid items-start gap-8 rounded-lg border border-rule bg-card p-6 sm:p-8 lg:grid-cols-[2fr_3fr]">
      <div>
        <h2 className="text-xl font-semibold">Waking up the server. Please stay on this page.</h2>
        <p className="mt-2 text-muted">
          This wait is normal. The demo runs on a free server that goes to sleep when nobody has
          visited for a while, and waking it takes about a minute. The live dashboard will appear
          here by itself.
        </p>
        <div aria-hidden className="mt-6 h-2 overflow-hidden rounded-full bg-rule">
          <div
            className="h-full rounded-full bg-good motion-safe:transition-[width] motion-safe:duration-1000 motion-safe:ease-linear"
            style={{ width: `${Math.min(seconds / USUAL_WAKE_SECONDS, 0.97) * 100}%` }}
          />
        </div>
        <p className="mt-2 text-sm tabular-nums text-muted">
          {seconds <= USUAL_WAKE_SECONDS + 30
            ? `${seconds} seconds so far`
            : "This is taking longer than usual, but the page is still trying."}
        </p>
        <p className="mt-6 text-muted">
          You can also read the{" "}
          <Link href="/scorecard" className="text-ink underline underline-offset-4">
            scorecard
          </Link>
          . The server keeps waking up while you do.
        </p>
      </div>
      <figure>
        <video
          className="aspect-[8/5] w-full rounded-md border border-rule"
          src="/demo.mp4"
          poster="/demo.jpg"
          autoPlay={canMove}
          muted
          loop
          playsInline
          controls
        />
        <figcaption className="mt-2 text-sm text-muted">
          While you wait: break a payment, watch the system catch it, and let an AI find out why.
        </figcaption>
      </figure>
    </section>
  );
}

function BreakSomething({
  experiment,
  onBreak,
  snapshot,
  asked,
  onAsk,
}: {
  experiment: Experiment | null;
  onBreak: (kind: Fault) => Promise<void>;
  snapshot: Snapshot;
  asked: string | null;
  onAsk: Ask;
}) {
  const { busy, error, run } = useAction();
  const fixed = Boolean(experiment?.found?.resolved_at);

  return (
    <section className="mt-8 rounded-lg border border-rule bg-card p-5 sm:p-6">
      <h2 className="text-lg font-semibold">Break something</h2>
      <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {FAULTS.map((f) => (
          <button
            key={f.kind}
            onClick={() => run(() => onBreak(f.kind))}
            disabled={busy}
            className="cursor-pointer rounded-md border border-ink bg-ink px-4 py-3 text-left text-paper transition-opacity hover:opacity-85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-good disabled:opacity-50"
          >
            <span className="block font-medium">{f.label}</span>
            <span className="block text-sm opacity-75">{f.story}</span>
          </button>
        ))}
      </div>
      <div aria-live="polite" className="mt-4 min-h-24">
        {error ? (
          <p className="text-bad">{error}</p>
        ) : experiment?.found ? (
          <div className={`rounded-md border p-4 ${fixed ? "border-good" : "border-bad-soft bg-bad-soft"}`}>
            <p className={`font-medium ${fixed ? "text-good" : "text-bad"}`}>
              {fixed ? "Fixed" : "Caught"}: {KIND_NAMES[experiment.found.kind].toLowerCase()} on{" "}
              <span className="font-mono text-sm">{experiment.orderId}</span>
            </p>
            <Evidence lines={experiment.found.evidence} />
            <Causes found={experiment.found} answerFrom={snapshot.answer_from} />
            {experiment.investigation ? (
              <div className="mt-4 rounded-md border border-rule bg-card p-4">
                <h3 className="font-semibold">AI investigator</h3>
                <Case
                  found={experiment.investigation}
                  ai={snapshot.ai}
                  onAsk={onAsk}
                  focus={experiment.orderId === asked}
                />
              </div>
            ) : snapshot.ai?.cases_left === 0 ? (
              <p className="mt-3 text-sm text-muted">
                The AI has reached its free limit for today. You can still read its latest cases
                below.
              </p>
            ) : (
              <AskAi orderId={experiment.orderId} ai={snapshot.ai} onAsk={onAsk} />
            )}
          </div>
        ) : experiment ? (
          <p className="text-muted">
            Your payment is <span className="font-mono text-sm text-ink">{experiment.orderId}</span>.{" "}
            {FAULTS.find((f) => f.kind === experiment.kind)?.waiting}
          </p>
        ) : (
          <p className="text-muted">
            Pick a fault. It goes into the live stream below, and nothing tells the matching engine
            it is coming.
          </p>
        )}
      </div>
    </section>
  );
}

function Payments({ snapshot, highlight }: { snapshot: Snapshot; highlight?: string }) {
  return (
    <Card title="Live payments" note={`${snapshot.events.toLocaleString("en-US")} events processed`}>
      <div className="overflow-x-auto">
        <table className="w-full min-w-md text-sm">
          <thead>
            <tr className="border-b border-rule text-left text-muted">
              {["Order", "Shop", "Processor", "Bank", "Result"].map((h) => (
                <th key={h} scope="col" className="py-2 pr-3 font-normal">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {snapshot.payments.map((p) => (
              <tr
                key={p.order_id}
                className={`h-9 border-b border-rule last:border-0 ${p.order_id === highlight ? "bg-bad-soft" : ""}`}
              >
                <td className="pr-3 font-mono text-xs">{p.order_id}</td>
                <td className="pr-3 tabular-nums">
                  {p.order_cents === null ? "–" : usd(p.order_cents)}
                </td>
                <td className="pr-3">
                  {times(p.captures, "Charged")}
                  {p.source === "stripe" && (
                    <span className="ml-2 rounded border border-good px-1.5 py-0.5 text-xs text-good">
                      Stripe
                    </span>
                  )}
                </td>
                <td className="pr-3">{times(p.settlements, "Paid out")}</td>
                <td>
                  <Result status={p.status} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

const times = (n: number, word: string) => (n === 0 ? "–" : n === 1 ? word : `${word} ×${n}`);

function Result({ status }: { status: Payment["status"] }) {
  if (status === "matched") return <span className="text-good">✓ Agrees</span>;
  if (status === "fixed") return <span className="text-good">✓ Fixed</span>;
  if (status === "exception") return <span className="font-medium text-bad">✕ Disagrees</span>;
  return <span className="text-muted">Waiting</span>;
}

function Exceptions({ snapshot, onAsk }: { snapshot: Snapshot; onAsk: Ask }) {
  const { open, exceptions } = snapshot;
  const investigated = new Set(snapshot.investigations?.map((i) => i.order_id));
  return (
    <Card title="Mismatches" note={`${open.n} open, ${usd(open.impact_cents)} at stake`}>
      {exceptions.length === 0 ? (
        <p className="py-4 text-muted">None yet. Every payment so far agrees.</p>
      ) : (
        <ul>
          {exceptions.slice(0, 3).map((e) => (
            <li key={e.order_id} className="border-b border-rule py-3 last:border-0">
              <div className="flex items-baseline justify-between gap-3">
                <span className={`font-medium ${e.resolved_at ? "text-good" : "text-bad"}`}>
                  {e.resolved_at ? `Closed: ${lowerFirst(e.resolution ?? "")}` : KIND_NAMES[e.kind]}
                </span>
                <span className="text-sm tabular-nums">{usd(e.impact_cents)}</span>
              </div>
              <p className="font-mono text-xs text-muted">{e.order_id}</p>
              {!e.resolved_at && (
                <>
                  <Evidence lines={e.evidence} />
                  <Causes found={e} answerFrom={snapshot.answer_from} />
                  {!investigated.has(e.order_id) && (
                    <AskAi orderId={e.order_id} ai={snapshot.ai} onAsk={onAsk} />
                  )}
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

const lowerFirst = (s: string) => s.charAt(0).toLowerCase() + s.slice(1);

function Evidence({ lines }: { lines: string[] }) {
  return (
    <ul className="mt-1 text-sm">
      {lines.map((line) => (
        <li key={line}>{line}</li>
      ))}
    </ul>
  );
}

function Causes({ found, answerFrom = 0.75 }: { found: Exception; answerFrom?: number }) {
  const { ranking, actual_cause } = found;
  if (!ranking?.length) return null;
  const sure = ranking[0].p >= answerFrom;
  return (
    <div className="mt-3 text-sm">
      <p className="font-medium">
        {sure ? `Likely cause: ${CAUSE_NAMES[ranking[0].cause]}` : "Unsure. A person should check."}
      </p>
      <ul className="mt-1 text-muted">
        {ranking
          .filter((r, i) => i === 0 || r.p >= 0.01)
          .map((r) => (
            <li key={r.cause} className="flex gap-3">
              <span className="w-10 shrink-0 text-right tabular-nums">{percent(r.p)}</span>
              {CAUSE_NAMES[r.cause]}
            </li>
          ))}
      </ul>
      <RightAnswer cause={actual_cause} right={sure ? ranking[0].cause === actual_cause : undefined} />
    </div>
  );
}

// Never claim certainty: the model has none.
const percent = (p: number) => (p > 0.99 ? ">99%" : `${Math.round(p * 100)}%`);

function Ledger({ snapshot }: { snapshot: Snapshot }) {
  const balances = new Map(snapshot.ledger.map((r) => [r.account, r.balance_cents]));
  const balanced = snapshot.ledger_sum_cents === 0;
  return (
    <Card title="The books" note="Double-entry ledger">
      <dl>
        {Object.entries(ACCOUNTS).map(([key, { name, sign }]) => (
          <div key={key} className="flex justify-between border-b border-rule py-2 text-sm">
            <dt>{name}</dt>
            <dd className="tabular-nums">{usd(sign * (balances.get(key) ?? 0) || 0)}</dd>
          </div>
        ))}
      </dl>
      <p className={`pt-3 text-sm ${balanced ? "text-good" : "text-bad"}`}>
        {balanced
          ? "✓ Debits equal credits"
          : `✕ Out of balance by ${usd(Math.abs(snapshot.ledger_sum_cents))}`}
      </p>
    </Card>
  );
}

function Score({ snapshot }: { snapshot: Snapshot }) {
  const { injected, identified, closed_as_late, causes, ai_causes } = snapshot.score;
  const tallies = [
    { name: "Likely-cause model", tally: causes },
    { name: "AI investigator", tally: ai_causes },
  ].flatMap(({ name, tally }) => (tally ? [{ name, ...tally }] : []));
  return (
    <Card title="Scored against the answer key">
      <p className="mt-2 text-3xl font-semibold tabular-nums">
        {identified} <span className="text-lg font-normal text-muted">of {injected} faults spotted</span>
      </p>
      <p className="mt-2 text-sm text-muted">
        We planted these faults, so we know the right answers. The newest may still be in progress.
      </p>
      {tallies.length > 0 && (
        <table className="mt-4 w-full text-sm">
          <thead>
            <tr className="border-b border-rule text-muted">
              <th scope="col" className="py-2 text-left font-normal">
                Named the cause
              </th>
              {["Right", "Wrong", "Unsure"].map((h) => (
                <th key={h} scope="col" className="py-2 pl-3 text-right font-normal">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {tallies.map((t) => (
              <tr key={t.name} className="border-b border-rule tabular-nums">
                <th scope="row" className="py-2 text-left font-normal">
                  {t.name}
                </th>
                <td className="pl-3 text-right">{t.right}</td>
                <td className="pl-3 text-right">{t.wrong}</td>
                <td className="pl-3 text-right">{t.unsure}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="mt-2 text-sm text-muted">
        {closed_as_late} late {closed_as_late === 1 ? "payout was" : "payouts were"} flagged as
        missing, then closed when the money arrived.
      </p>
    </Card>
  );
}
