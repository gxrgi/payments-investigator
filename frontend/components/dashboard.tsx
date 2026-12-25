"use client";

import { useState } from "react";
import {
  usd,
  useLivePayments,
  type Exception,
  type Experiment,
  type Fault,
  type Payment,
  type Snapshot,
} from "@/lib/api";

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

const KIND_NAMES: Record<Exception["kind"], string> = {
  duplicate_charge: "Charged twice",
  wrong_fee: "Wrong fee",
  missing_settlement: "Missing payout",
  wrong_amount: "Wrong amount charged",
  settlement_mismatch: "Payout amount is off",
};

const CAUSE_NAMES: Record<string, string> = {
  charge_retried: "Charge retried by mistake",
  second_purchase: "Customer really bought twice",
  fee_overcharged: "Processor overcharged",
  foreign_card: "Higher agreed fee for a foreign card",
  payout_lost: "Payout lost on the way",
  payout_misdirected: "Payout sent under a mistyped reference",
  payout_held: "Payout held for review",
  payout_late: "Payout is only running late",
  unreported_refund: "Refund the shop was not told about",
  bank_fee: "Bank kept a fee",
};

// Credits are stored as negatives, so accounts that normally hold credits are flipped.
const ACCOUNTS: Record<string, { name: string; sign: 1 | -1 }> = {
  bank_cash: { name: "In the bank", sign: 1 },
  processor_receivable: { name: "Owed by the processor", sign: 1 },
  fee_expense: { name: "Fees paid", sign: 1 },
  sales: { name: "Sales", sign: -1 },
  suspense: { name: "Unexplained (suspense)", sign: -1 },
};

export function Dashboard() {
  const { snapshot, connected, experiment, breakPayment } = useLivePayments();

  return (
    <main className="mx-auto max-w-6xl px-4 py-8 sm:px-6 sm:py-12">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="max-w-2xl">
          <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">
            Payments investigator
          </h1>
          <p className="mt-3 text-lg text-muted">
            The shop, the processor and the bank each keep a record of every payment. This system
            checks that all three agree. Break one and watch.
          </p>
        </div>
        <p role="status" className="flex items-center gap-2 text-sm text-muted">
          <span
            aria-hidden
            className={`size-2 rounded-full ${connected ? "bg-good" : "bg-muted"}`}
          />
          {connected ? "Live" : snapshot ? "Reconnecting" : "Connecting"}
        </p>
      </header>

      {snapshot ? (
        <>
          <BreakSomething
            experiment={experiment}
            onBreak={breakPayment}
            answerFrom={snapshot.answer_from}
          />
          <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
            <Payments snapshot={snapshot} highlight={experiment?.orderId} />
            <Exceptions snapshot={snapshot} />
          </div>
          <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
            <Ledger snapshot={snapshot} />
            <Score snapshot={snapshot} />
          </div>
        </>
      ) : (
        <section className="mt-10 rounded-lg border border-rule bg-card p-8">
          <h2 className="text-lg font-semibold">Waking up the server</h2>
          <p className="mt-2 max-w-prose text-muted">
            This demo sleeps when nobody is watching. After a quiet spell it can take about a minute
            to start. Payments will appear here on their own.
          </p>
        </section>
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

function BreakSomething({
  experiment,
  onBreak,
  answerFrom,
}: {
  experiment: Experiment | null;
  onBreak: (kind: Fault) => Promise<void>;
  answerFrom?: number;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(kind: Fault) {
    setBusy(true);
    setError(null);
    try {
      await onBreak(kind);
    } catch (e) {
      setError(e instanceof TypeError ? "Could not reach the server. Try again." : String((e as Error).message));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="mt-8 rounded-lg border border-rule bg-card p-5 sm:p-6">
      <h2 className="text-lg font-semibold">Break something</h2>
      <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {FAULTS.map((f) => (
          <button
            key={f.kind}
            onClick={() => run(f.kind)}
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
          <div className="rounded-md bg-bad-soft p-4">
            <p className="font-medium text-bad">
              Caught: {KIND_NAMES[experiment.found.kind].toLowerCase()} on{" "}
              <span className="font-mono text-sm">{experiment.orderId}</span>
            </p>
            <Evidence lines={experiment.found.evidence} />
            <Causes found={experiment.found} answerFrom={answerFrom} />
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
  if (status === "exception") return <span className="font-medium text-bad">✕ Disagrees</span>;
  return <span className="text-muted">Waiting</span>;
}

function Exceptions({ snapshot }: { snapshot: Snapshot }) {
  const { open, exceptions } = snapshot;
  return (
    <Card title="Mismatches" note={`${open.n} open, ${usd(open.impact_cents)} at stake`}>
      {exceptions.length === 0 ? (
        <p className="py-4 text-muted">None yet. Every payment so far agrees.</p>
      ) : (
        <ul>
          {exceptions.slice(0, 5).map((e) => (
            <li key={e.order_id} className="border-b border-rule py-3 last:border-0">
              <div className="flex items-baseline justify-between gap-3">
                <span className={`font-medium ${e.resolved_at ? "text-good" : "text-bad"}`}>
                  {e.resolved_at ? "Closed: payout arrived late" : KIND_NAMES[e.kind]}
                </span>
                <span className="text-sm tabular-nums">{usd(e.impact_cents)}</span>
              </div>
              <p className="font-mono text-xs text-muted">{e.order_id}</p>
              {!e.resolved_at && (
                <>
                  <Evidence lines={e.evidence} />
                  <Causes found={e} answerFrom={snapshot.answer_from} />
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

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
  const right = ranking[0].cause === actual_cause;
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
      {actual_cause && (
        <p className="mt-1 text-muted">
          Answer key: {CAUSE_NAMES[actual_cause]}.{" "}
          {sure && (
            <span className={right ? "text-good" : "text-bad"}>{right ? "✓ Right" : "✕ Wrong"}</span>
          )}
        </p>
      )}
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
  const { injected, identified, closed_as_late, causes } = snapshot.score;
  return (
    <Card title="Scored against the answer key">
      <p className="mt-2 text-3xl font-semibold tabular-nums">
        {identified} <span className="text-lg font-normal text-muted">of {injected} faults spotted</span>
      </p>
      <p className="mt-2 text-sm text-muted">
        We planted these faults, so we know the right answers. The newest may still be in progress.
      </p>
      {causes && (
        <dl className="mt-4 text-sm">
          {(
            [
              ["Cause named correctly", causes.right],
              ["Cause named wrongly", causes.wrong],
              ["Said “unsure”", causes.unsure],
            ] as const
          ).map(([name, n]) => (
            <div key={name} className="flex justify-between border-b border-rule py-2">
              <dt>{name}</dt>
              <dd className="tabular-nums">{n}</dd>
            </div>
          ))}
        </dl>
      )}
      <p className="mt-2 text-sm text-muted">
        {closed_as_late} late {closed_as_late === 1 ? "payout was" : "payouts were"} flagged as
        missing, then closed when the money arrived.
      </p>
    </Card>
  );
}

function Card({ title, note, children }: { title: string; note?: string; children: React.ReactNode }) {
  return (
    <section className="min-w-0 rounded-lg border border-rule bg-card p-5">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-3">
        <h2 className="text-lg font-semibold">{title}</h2>
        {note && <p className="text-sm tabular-nums text-muted">{note}</p>}
      </div>
      {children}
    </section>
  );
}
