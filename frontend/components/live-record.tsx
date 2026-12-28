"use client";

import { useEffect, useState } from "react";
import { liveRecord, type LiveRecord } from "@/lib/api";

const GIVE_UP_AFTER_MS = 150_000;

/** What the live server has done so far. It may be asleep, so keep asking for a while. */
export function LiveRecordPanel() {
  const [record, setRecord] = useState<LiveRecord | null>(null);
  const [gaveUp, setGaveUp] = useState(false);

  useEffect(() => {
    let stopped = false;
    const started = Date.now();
    (async () => {
      while (!stopped) {
        try {
          const found = await liveRecord();
          if (!stopped) setRecord(found);
          return;
        } catch {
          if (Date.now() - started > GIVE_UP_AFTER_MS) return setGaveUp(true);
          await new Promise((r) => setTimeout(r, 3000));
        }
      }
    })();
    return () => {
      stopped = true;
    };
  }, []);

  if (!record) {
    return (
      <p role="status" className="text-muted">
        {gaveUp
          ? "The live server isn't answering right now. Everything else on this page still holds."
          : "Asking the live server. If it was asleep, this takes about a minute."}
      </p>
    );
  }
  const { ai, waits } = record;
  return (
    <div role="status" className="space-y-2">
      {ai.cases > 0 ? (
        <p>
          Visitors have given the AI {ai.cases} {ai.cases === 1 ? "case" : "cases"} whose answer we
          know by now: {ai.right} right, {ai.unsure} can&apos;t tell and {ai.wrong} wrong.
          {ai.typical_seconds !== null && ` Half were finished within ${ai.typical_seconds.toFixed(1)} s.`}
        </p>
      ) : (
        <p>Nobody has asked the AI about a payment yet. You could be the first.</p>
      )}
      {waits && (
        <p>
          Of the last {waits.events.toLocaleString("en-US")} events, half were checked within{" "}
          {waits.typical.toFixed(2)} s of happening and 95% within {waits.most.toFixed(2)} s.
        </p>
      )}
    </div>
  );
}
