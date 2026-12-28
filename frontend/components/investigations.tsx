import { useEffect, useRef } from "react";
import { decide, usd, type Investigation, type Snapshot } from "@/lib/api";
import { Button, Card, CAUSE_NAMES, KIND_NAMES, RightAnswer } from "@/components/ui";
import { useAction } from "@/components/use-action";

const CANNOT_TELL = "cannot_tell";

export type Ask = (orderId: string) => Promise<void>;

export function AskAi({
  orderId,
  ai,
  onAsk,
  label = "Ask the AI to investigate",
}: {
  orderId: string;
  ai: Snapshot["ai"];
  onAsk: Ask;
  label?: string;
}) {
  const { busy, error, run } = useAction();
  if (!ai || ai.cases_left === 0) return null;
  return (
    <div className="mt-3">
      <Button onClick={() => run(() => onAsk(orderId))} disabled={busy}>
        {label}
      </Button>
      {error && (
        <p role="alert" className="mt-1 text-sm text-bad">
          {error}
        </p>
      )}
    </div>
  );
}

export function Investigations({
  snapshot,
  except,
  asked,
  onAsk,
}: {
  snapshot: Snapshot;
  except?: string;
  asked: string | null;
  onAsk: Ask;
}) {
  const { ai, investigations = [] } = snapshot;
  if (!ai && investigations.length === 0) return null;
  const others = investigations.filter((i) => i.order_id !== except).slice(0, 4);
  const note = !ai
    ? "Switched off"
    : ai.cases_left > 0
      ? `At least ${ai.cases_left} more today`
      : "Free limit reached for today";
  return (
    <Card title="AI investigator" note={note}>
      <p className="max-w-prose text-sm text-muted">
        An AI model reads all three parties&apos; records, names the cause and shows its proof. Code
        checks every answer against the records, and no money moves until a person approves.
      </p>
      {others.length > 0 ? (
        <ul className="mt-4 grid gap-4 lg:grid-cols-2">
          {others.map((i) => (
            <li key={i.order_id} className="rounded-md border border-rule p-4">
              <div className="flex items-baseline justify-between gap-3">
                <span className="font-medium">{KIND_NAMES[i.symptom]}</span>
                <span className="text-sm tabular-nums">{usd(i.impact_cents)}</span>
              </div>
              <p className="font-mono text-xs text-muted">{i.order_id}</p>
              <Case found={i} ai={ai} onAsk={onAsk} focus={i.order_id === asked} />
            </li>
          ))}
        </ul>
      ) : (
        !except && (
          <p className="mt-4 text-sm">
            Break a payment above, wait for it to be caught, then ask the AI why it happened.
          </p>
        )
      )}
    </Card>
  );
}

/** One investigation, from waiting in line to a person's decision. */
export function Case({
  found,
  ai,
  onAsk,
  focus,
}: {
  found: Investigation;
  ai: Snapshot["ai"];
  onAsk: Ask;
  focus: boolean;
}) {
  const { status, finding, steps, decision, fix, actual_cause } = found;
  const ref = useRef<HTMLDivElement>(null);
  // Again when it finishes, because the answer is much taller than "Thinking…".
  useEffect(() => {
    if (focus) ref.current?.scrollIntoView({ block: "nearest" });
  }, [focus, status]);

  return (
    <div ref={ref} className="mt-3 scroll-my-6 text-sm">
      {status === "queued" && <p className="text-muted">Waiting for the AI to be free.</p>}
      {status === "running" && (
        <>
          <Steps steps={steps} />
          <p className="text-muted motion-safe:animate-pulse">Thinking…</p>
        </>
      )}
      {status === "failed" && (
        <>
          <p className="text-bad">{found.error}</p>
          {found.open && <AskAi orderId={found.order_id} ai={ai} onAsk={onAsk} label="Try again" />}
        </>
      )}
      {status === "done" && finding && (
        <>
          <p className="font-medium">
            {finding.cause === CANNOT_TELL
              ? "The AI can't tell. A person should check."
              : `The AI's answer: ${CAUSE_NAMES[finding.cause]}`}
          </p>
          <p className="mt-1">{finding.explanation}</p>
          {finding.evidence.length > 0 && (
            <>
              <p className="mt-3 font-medium">{finding.cause === CANNOT_TELL ? "What it read" : "Proof"}</p>
              <ul className="mt-1 space-y-1 break-words text-muted">
                {finding.evidence.map((e) => (
                  <li key={e.id}>
                    <span className="text-ink">{e.party}:</span> {e.text}
                  </li>
                ))}
              </ul>
            </>
          )}
          {steps.length > 0 && (
            <details className="mt-3 text-muted">
              <summary className="w-fit cursor-pointer">How it got there</summary>
              <Steps steps={steps} />
            </details>
          )}
          {fix && <Fix found={found} fix={fix} />}
          <RightAnswer
            cause={actual_cause}
            right={finding.cause === CANNOT_TELL ? undefined : finding.cause === actual_cause}
            hidden={Boolean(fix) && !decision && found.open}
          />
        </>
      )}
    </div>
  );
}

function Steps({ steps }: { steps: string[] }) {
  return (
    <ol className="mt-1 text-muted">
      {steps.map((s, i) => (
        <li key={i}>{s}</li>
      ))}
    </ol>
  );
}

function Fix({ found, fix }: { found: Investigation; fix: NonNullable<Investigation["fix"]> }) {
  const { busy, error, run } = useAction();
  const { order_id, decision, open } = found;
  return (
    <div className="mt-3 border-t border-rule pt-3">
      <p>
        <span className="font-medium">Suggested fix:</span> {fix.do}.
      </p>
      {decision === "approved" ? (
        <p className="mt-1 text-good">
          ✓ Approved.{" "}
          {!open ? `${fix.done}.` : fix.ask_processor ? "The processor is sending the payout." : "Updating the books."}
        </p>
      ) : decision === "rejected" ? (
        <p className="mt-1 text-muted">Rejected. The case stays open for a person to handle.</p>
      ) : (
        open && (
          <div className="mt-2 flex flex-wrap gap-2">
            <Button onClick={() => run(() => decide(order_id, true))} disabled={busy}>
              Approve
            </Button>
            <Button quiet onClick={() => run(() => decide(order_id, false))} disabled={busy}>
              Reject
            </Button>
          </div>
        )
      )}
      {error && (
        <p role="alert" className="mt-1 text-bad">
          {error}
        </p>
      )}
    </div>
  );
}
