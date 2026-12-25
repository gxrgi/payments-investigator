import { useState } from "react";
import type { Exception } from "@/lib/api";

export const KIND_NAMES: Record<Exception["kind"], string> = {
  duplicate_charge: "Charged twice",
  wrong_fee: "Wrong fee",
  missing_settlement: "Missing payout",
  wrong_amount: "Wrong amount charged",
  settlement_mismatch: "Payout amount is off",
};

export const CAUSE_NAMES: Record<string, string> = {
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

/** Runs a request to the server, and keeps track of whether it is busy or went wrong. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (e) {
      setError(e instanceof TypeError ? "Could not reach the server. Try again." : String((e as Error).message));
    } finally {
      setBusy(false);
    }
  }
  return { busy, error, run };
}

export function Card({
  id,
  title,
  note,
  children,
}: {
  id?: string;
  title: string;
  note?: string;
  children: React.ReactNode;
}) {
  return (
    <section id={id} className="min-w-0 rounded-lg border border-rule bg-card p-5">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-x-3">
        <h2 className="text-lg font-semibold">{title}</h2>
        {note && <p className="text-sm tabular-nums text-muted">{note}</p>}
      </div>
      {children}
    </section>
  );
}

export function Button({
  quiet = false,
  ...props
}: { quiet?: boolean } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      className={`cursor-pointer rounded-md border border-ink px-3 py-1.5 text-sm font-medium transition-opacity hover:opacity-85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-good disabled:cursor-default disabled:opacity-50 ${quiet ? "text-ink" : "bg-ink text-paper"}`}
      {...props}
    />
  );
}

/** What we planted. Hidden until asked for, so visitors can judge for themselves first. */
export function RightAnswer({
  cause,
  right,
  hidden = true,
}: {
  cause?: string | null;
  right?: boolean;
  hidden?: boolean;
}) {
  if (!cause) return null;
  const answer = (
    <>
      {CAUSE_NAMES[cause]}.{" "}
      {right !== undefined && (
        <span className={right ? "text-good" : "text-bad"}>{right ? "✓ Right" : "✕ Wrong"}</span>
      )}
    </>
  );
  if (!hidden) return <p className="mt-2 text-sm text-muted">Right answer: {answer}</p>;
  return (
    <details className="mt-2 text-sm text-muted">
      <summary className="w-fit cursor-pointer">Show the right answer</summary>
      <p className="mt-1">{answer}</p>
    </details>
  );
}
