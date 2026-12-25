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
  status: "pending" | "matched" | "exception" | "fixed";
  source: "simulated" | "stripe";
};

export type Investigation = {
  order_id: string;
  symptom: Symptom;
  impact_cents: number;
  status: "queued" | "running" | "done" | "failed";
  steps: string[];
  finding: {
    cause: string;
    explanation: string;
    evidence: { id: string; party: string; text: string }[];
  } | null;
  fix: { do: string; done: string; ask_processor: boolean } | null;
  error: string | null;
  decision: "approved" | "rejected" | null;
  actual_cause: string | null;
  open: boolean;
};

type Tally = { right: number; wrong: number; unsure: number };

// The website can be newer than the server for a while, so what's new is optional.
export type Snapshot = {
  events: number;
  open: { n: number; impact_cents: number };
  ledger: { account: string; balance_cents: number }[];
  ledger_sum_cents: number;
  exceptions: Exception[];
  payments: Payment[];
  stripe: { n: number; captured: number };
  answer_from?: number;
  investigations?: Investigation[];
  ai?: { cases_left: number; model: string } | null;
  score: {
    injected: number;
    identified: number;
    closed_as_late: number;
    causes?: Tally;
    ai_causes?: Tally;
  };
};

export type Experiment = {
  orderId: string;
  kind: Fault;
  found?: Exception;
  investigation?: Investigation;
};

async function post(path: string, data: object) {
  const res = await fetch(`${API}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(typeof body.detail === "string" ? body.detail : "The server refused that.");
  }
  return body;
}

export const investigate = (orderId: string) => post("/api/investigations", { order_id: orderId });

export const decide = (orderId: string, approve: boolean) =>
  post(`/api/investigations/${orderId}/decision`, { approve });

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
          const mine = (r: { order_id: string }) => r.order_id === x.orderId;
          return {
            ...x,
            found: next.exceptions.find(mine) ?? x.found,
            investigation: next.investigations?.find(mine) ?? x.investigation,
          };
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
    const { order_id } = await post("/api/faults", { kind });
    setExperiment({ orderId: order_id, kind });
  }, []);

  return { snapshot, connected, experiment, breakPayment };
}

export const usd = (cents: number) =>
  (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
