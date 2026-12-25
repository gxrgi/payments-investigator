import { useCallback, useEffect, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

type Symptom =
  | "duplicate_charge"
  | "missing_settlement"
  | "wrong_fee"
  | "wrong_amount"
  | "settlement_mismatch";
export type Fault = "duplicate_charge" | "missing_settlement" | "wrong_fee" | "surprise";

export type Exception = {
  order_id: string;
  kind: Symptom;
  impact_cents: number;
  evidence: string[];
  opened_at: string;
  resolved_at: string | null;
  resolution: string | null;
  ranking?: { cause: string; p: number }[] | null;
  actual_cause?: string | null;
};

export type Payment = {
  order_id: string;
  order_cents: number | null;
  captures: number;
  settlements: number;
  status: "pending" | "matched" | "exception";
  source: "simulated" | "stripe";
};

export type Snapshot = {
  counts: Record<Payment["status"], number>;
  events: number;
  open: { n: number; impact_cents: number };
  ledger: { account: string; balance_cents: number }[];
  ledger_sum_cents: number;
  exceptions: Exception[];
  payments: Payment[];
  stripe: { n: number; captured: number };
  answer_from?: number;
  score: {
    injected: number;
    identified: number;
    closed_as_late: number;
    causes?: { right: number; wrong: number; unsure: number };
  };
};

export type Experiment = { orderId: string; kind: Fault; found: Exception | null };

export function useLivePayments() {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [connected, setConnected] = useState(false);
  const [experiment, setExperiment] = useState<Experiment | null>(null);

  useEffect(() => {
    let source: EventSource | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;

    const close = () => {
      clearTimeout(retry);
      source?.close();
      source = null;
    };
    const open = () => {
      close();
      source = new EventSource(`${API}/api/stream`);
      source.onmessage = (e) => {
        const next: Snapshot = JSON.parse(e.data);
        setSnapshot(next);
        setConnected(true);
        // Keep the last result even after newer cases push it off the list.
        setExperiment((x) => {
          if (!x) return x;
          const found = next.exceptions.find((ex) => ex.order_id === x.orderId);
          return found ? { ...x, found } : x;
        });
      };
      source.onerror = () => {
        // The browser gives up after an HTTP error, which a waking server can send.
        setConnected(false);
        close();
        retry = setTimeout(open, 3000);
      };
    };
    // A hidden tab disconnects, so the free database can go back to sleep.
    const onVisibility = () => (document.hidden ? close() : open());

    if (!document.hidden) open();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      close();
    };
  }, []);

  const breakPayment = useCallback(async (kind: Fault) => {
    const res = await fetch(`${API}/api/faults`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(typeof body.detail === "string" ? body.detail : "The server refused that.");
    }
    setExperiment({ orderId: body.order_id, kind, found: null });
  }, []);

  return { snapshot, connected, experiment, breakPayment };
}

export const usd = (cents: number) =>
  (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
