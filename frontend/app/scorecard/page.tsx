import type { Metadata } from "next";
import { LiveRecordPanel } from "@/components/live-record";
import { REPO, SiteNav } from "@/components/site-nav";
import { SpeedChart } from "@/components/speed-chart";
import { Card, CAUSE_NAMES, KIND_NAMES } from "@/components/ui";
import aiResults from "@/data/ai.json";
import loadtest from "@/data/loadtest.json";
import ranker from "@/data/ranker.json";

export const metadata: Metadata = {
  title: "Scorecard · Payments investigator",
  description: "How often the system finds the right cause, what it gets wrong, and how much it can take.",
};

type Result = "right" | "unsure" | "wrong" | "failed";
type AiCase = {
  cause: string;
  record_missing: boolean;
  result: Result;
  requests: number;
  input_tokens: number;
  output_tokens: number;
  seconds: number;
};

const MAIN_MODEL = "openai/gpt-oss-120b";
// Dollars per million tokens in and out, from Groq's price list on December 27, 2026.
const MODELS = [
  { id: MAIN_MODEL, name: "gpt-oss-120b, used here", price: [0.33, 0.71] },
  { id: "openai/gpt-oss-20b", name: "gpt-oss-20b, smaller", price: [0.17, 0.36] },
];
const MARKS: Record<Result, { mark: string; name: string; color: string }> = {
  right: { mark: "✓", name: "right", color: "text-good" },
  unsure: { mark: "?", name: "can't tell", color: "text-muted" },
  wrong: { mark: "✕", name: "wrong", color: "text-bad" },
  failed: { mark: "–", name: "no answer", color: "text-muted" },
};
const CAUSES_BY_MISMATCH = {
  duplicate_charge: ["charge_retried", "second_purchase"],
  wrong_fee: ["fee_overcharged", "foreign_card"],
  missing_settlement: ["payout_lost", "payout_misdirected", "payout_held"],
  settlement_mismatch: ["unreported_refund", "bank_fee"],
} as const;
type Mismatch = keyof typeof CAUSES_BY_MISMATCH;

const cases = aiResults as Record<string, AiCase[]>;
const count = (list: AiCase[], result: Result) => list.filter((c) => c.result === result).length;
const median = (values: number[]) => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)] ?? 0;
const average = (values: number[]) => values.reduce((a, b) => a + b, 0) / (values.length || 1);
const percent = (share: number) => `${Math.round(share * 100)}%`;
const number = (n: number) => n.toLocaleString("en-US");

export default function Scorecard() {
  const main = cases[MAIN_MODEL] ?? [];
  const complete = main.filter((c) => !c.record_missing);
  const { speed, speed_before, viewers, viewers_before, crashes } = loadtest;
  const crowd = viewers.steps[viewers.steps.length - 1];
  const { overall } = ranker;

  return (
    <main className="mx-auto max-w-6xl px-4 py-6 sm:px-6 sm:py-8">
      <SiteNav current="/scorecard" />
      <header className="max-w-2xl">
        <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">Scorecard</h1>
        <p className="mt-3 text-lg text-muted">
          We plant every fault ourselves, so we know the right answers. This is how often the system
          finds them, what it gets wrong, and how much it can take.
        </p>
      </header>

      <dl className="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Tile
          value={`${count(complete, "right")} of ${complete.length}`}
          label="causes found by the AI when the records were complete"
        />
        <Tile
          value={percent(overall.right_when_answered)}
          label={`right when the likely-cause model answers, on ${number(overall.cases)} new cases`}
        />
        <Tile value={number(speed.highest)} label="payments a second checked without falling behind" />
        <Tile
          value={`${crashes.lost + crashes.counted_twice}`}
          label={`payments lost or counted twice in ${crashes.kills} crashes`}
        />
      </dl>

      <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
        <Card
          title="AI investigator"
          note={`${main.length} runs: ${count(main, "right")} right, ${count(main, "unsure")} can't tell, ${count(main, "wrong")} wrong`}
        >
          <p className="max-w-prose text-sm text-muted">
            The AI met every cause with complete records, and again with the record that proves it
            taken away. Then the honest answer is usually “can&apos;t tell”.
          </p>
          <AiTable rows={main} />
          <p className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-sm text-muted">
            {Object.values(MARKS).map((m) => (
              <span key={m.name}>
                <span className={m.color}>{m.mark}</span> {m.name}
              </span>
            ))}
          </p>
          {main.some((c) => c.cause === "payout_misdirected" && c.result === "wrong") && (
            <p className="mt-3 max-w-prose text-sm text-muted">
              Why one kind goes wrong: when the bank&apos;s record of a mistyped payout is gone, it
              looks exactly like a payout that was lost. Nothing left in the records tells them apart.
            </p>
          )}
        </Card>

        <div className="grid gap-6">
          <Card title="What an answer costs">
            <Costs />
            <p className="mt-3 text-sm text-muted">
              At Groq&apos;s list prices. This site uses the free plan, so it pays nothing. Times
              leave out waiting for that plan&apos;s limit per minute.
            </p>
          </Card>
          <Card title="On the live site so far">
            <div className="text-sm">
              <LiveRecordPanel />
            </div>
          </Card>
        </div>
      </div>

      <div className="mt-6 grid items-start gap-6 lg:grid-cols-[3fr_2fr]">
        <Card title="How long an event waits to be checked" note="95% are checked sooner">
          <SpeedChart
            series={[
              { name: "First version", steps: speed_before.steps },
              { name: "Now", steps: speed.steps, accent: true },
            ]}
          />
          <p className="mt-4 max-w-prose text-sm text-muted">
            The first version asked the database about every event separately, and could not keep up
            with more than {speed_before.highest} payments a second. Now it reads, checks and saves
            up to 500 events in one go.
          </p>
        </Card>
        <div className="grid gap-6">
          <Card title="When the server crashes">
            <p className="text-sm">
              We killed the server {crashes.kills} times without warning, {crashes.while_saving} of
              them while it was saving, as {number(crashes.events)} events came in.
            </p>
            <ul className="mt-3 space-y-1 text-sm">
              <Check ok={crashes.lost === 0}>{crashes.lost} events lost</Check>
              <Check ok={crashes.counted_twice === 0}>{crashes.counted_twice} counted twice</Check>
              <Check ok={crashes.wrong_verdicts === 0}>{crashes.wrong_verdicts} wrong verdicts</Check>
              <Check ok={crashes.out_of_balance_cents === 0}>
                Books off by {crashes.out_of_balance_cents} cents
              </Check>
            </ul>
          </Card>
          <Card title="When many people watch">
            <p className="text-sm">
              {number(crowd.viewers)} dashboards open at once took {crowd.cpu_percent}% of one CPU,
              and each still got {crowd.updates_per_second} updates a second.
            </p>
            <p className="mt-2 text-sm">
              Everyone shares one compressed feed, so an hour of watching takes{" "}
              {crowd.mb_per_viewer_hour} MB instead of{" "}
              {viewers_before.steps[viewers_before.steps.length - 1].mb_per_viewer_hour} MB.
            </p>
          </Card>
        </div>
      </div>

      <div className="mt-6">
        <Card title="Likely-cause model" note={`${number(overall.cases)} cases it had never seen`}>
          <div className="grid gap-x-10 gap-y-6 lg:grid-cols-[3fr_2fr]">
            <div>
              <p className="max-w-prose text-sm text-muted">
                Before anyone asks the AI, a small model gives every possible cause a percentage. If
                none reaches 75%, it says it is unsure.
              </p>
              <ModelTable />
            </div>
            <div>
              <p className="text-sm text-muted">
                Its percentages are honest: they match how often it turned out to be right.
              </p>
              <Honesty />
            </div>
          </div>
        </Card>
      </div>

      <footer className="mt-10 max-w-prose space-y-2 text-sm text-muted">
        <p>
          The speed, crowd and crash tests ran on {speed.computer}, with the database{" "}
          {speed.database_ms_away} ms away. The free server behind the live demo is much smaller, so
          it can take less.
        </p>
        <p>
          All payments here are simulated. On a real company&apos;s records these numbers would be
          different, and the model would need training on that data.
        </p>
        <p>
          You can repeat every test:{" "}
          <a className="text-ink underline underline-offset-4" href={`${REPO}/tree/main/backend/evals`}>
            AI
          </a>
          ,{" "}
          <a className="text-ink underline underline-offset-4" href={`${REPO}/tree/main/backend/loadtest`}>
            speed and crashes
          </a>
          ,{" "}
          <a className="text-ink underline underline-offset-4" href={`${REPO}/tree/main/backend/training`}>
            likely-cause model
          </a>
          .
        </p>
      </footer>
    </main>
  );
}

function Tile({ value, label }: { value: string; label: string }) {
  return (
    <div className="flex flex-col-reverse justify-end rounded-lg border border-rule bg-card p-5">
      <dt className="mt-1 text-sm text-muted">{label}</dt>
      <dd className="text-3xl font-semibold">{value}</dd>
    </div>
  );
}

function Check({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <li>
      <span className={ok ? "text-good" : "text-bad"}>{ok ? "✓" : "✕"}</span> {children}
    </li>
  );
}

function Marks({ list }: { list: AiCase[] }) {
  if (list.length === 0) return <span className="text-muted">not tried yet</span>;
  return (Object.keys(MARKS) as Result[])
    .filter((r) => count(list, r) > 0)
    .map((r) => (
      <span key={r} className={`mr-3 whitespace-nowrap ${MARKS[r].color}`}>
        <span aria-hidden>{MARKS[r].mark.repeat(count(list, r))}</span>
        <span className="sr-only">
          {count(list, r)} {MARKS[r].name}
        </span>
      </span>
    ));
}

function AiTable({ rows }: { rows: AiCase[] }) {
  return (
    <div className="mt-4 overflow-x-auto">
      <table className="w-full min-w-md text-sm">
        <thead>
          <tr className="border-b border-rule text-left text-muted">
            {["Real cause", "Complete records", "Key record missing"].map((h) => (
              <th key={h} scope="col" className="py-2 pr-3 font-normal">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        {Object.entries(CAUSES_BY_MISMATCH).map(([mismatch, causes]) => (
          <tbody key={mismatch}>
            <tr>
              <th scope="colgroup" colSpan={3} className="pt-3 pb-1 text-left font-medium">
                {KIND_NAMES[mismatch as Mismatch]}
              </th>
            </tr>
            {causes.map((cause) => (
              <tr key={cause} className="border-b border-rule">
                <th scope="row" className="py-1.5 pr-3 text-left font-normal">
                  {CAUSE_NAMES[cause]}
                </th>
                {[false, true].map((missing) => (
                  <td key={String(missing)} className="py-1.5 pr-3">
                    <Marks list={rows.filter((r) => r.cause === cause && r.record_missing === missing)} />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        ))}
      </table>
    </div>
  );
}

function Costs() {
  const rows = MODELS.flatMap((m) => {
    const list = (cases[m.id] ?? []).filter((c) => c.result !== "failed");
    if (list.length === 0) return [];
    const cost = average(list.map((c) => (c.input_tokens * m.price[0] + c.output_tokens * m.price[1]) / 1e6));
    return [{ ...m, list, cost, seconds: median(list.map((c) => c.seconds)),
      tokens: average(list.map((c) => c.input_tokens + c.output_tokens)) }];
  });
  const lines: [string, (r: (typeof rows)[number]) => React.ReactNode][] = [
    ["Cases", (r) => r.list.length],
    ["Right, can't tell, wrong", (r) => (["right", "unsure", "wrong"] as const).map((x) => count(r.list, x)).join(", ")],
    ["Typical time", (r) => `${r.seconds.toFixed(1)} s`],
    ["Tokens per case", (r) => number(Math.round(r.tokens / 10) * 10)],
    ["Cost of 1,000 cases", (r) => `$${(r.cost * 1000).toFixed(2)}`],
  ];
  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="border-b border-rule text-muted">
          <th scope="col" className="py-2 text-left font-normal">Model</th>
          {rows.map((r) => (
            <th key={r.id} scope="col" className="py-2 pl-3 text-right font-normal">{r.name}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {lines.map(([name, show]) => (
          <tr key={name} className="border-b border-rule tabular-nums">
            <th scope="row" className="py-2 text-left font-normal">{name}</th>
            {rows.map((r) => (
              <td key={r.id} className="pl-3 text-right">{show(r)}</td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function ModelTable() {
  return (
    <div className="mt-3 overflow-x-auto">
      <table className="w-full min-w-md text-sm">
        <thead>
          <tr className="border-b border-rule text-right align-bottom text-muted">
            <th scope="col" className="py-2 text-left font-normal">Mismatch</th>
            {["Guessing the commonest", "Its first choice", "Cases it answered", "Right when it answered"].map((h) => (
              <th key={h} scope="col" className="py-2 pl-3 font-normal">{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {(Object.keys(CAUSES_BY_MISMATCH) as Mismatch[]).map((m) => (
            <tr key={m} className="border-b border-rule text-right tabular-nums">
              <th scope="row" className="py-2 text-left font-normal">{KIND_NAMES[m]}</th>
              <td className="pl-3">{percent(ranker[m].always_guess_commonest)}</td>
              <td className="pl-3">{percent(ranker[m].top_cause_right)}</td>
              <td className="pl-3">{percent(ranker[m].answered)}</td>
              <td className="pl-3">{percent(ranker[m].right_when_answered)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Honesty() {
  // A handful of cases says nothing about how often something is right.
  const groups = ranker.overall.calibration.filter((g) => g.cases >= 100);
  return (
    <table className="mt-3 w-full text-sm">
      <thead>
        <tr className="border-b border-rule text-right text-muted">
          <th scope="col" className="py-2 text-left font-normal">It said</th>
          <th scope="col" className="py-2 font-normal">It was right</th>
          <th scope="col" className="py-2 font-normal">Cases</th>
        </tr>
      </thead>
      <tbody>
        {groups.map((g) => (
          <tr key={g.said} className="border-b border-rule text-right tabular-nums">
            <th scope="row" className="py-2 text-left font-normal">{percent(g.said)}</th>
            <td>{percent(g.was_right)}</td>
            <td>{number(g.cases)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
