import type { Metadata } from "next";
import Link from "next/link";
import { DemoVideo } from "@/components/demo-video";
import { SiteNav } from "@/components/site-nav";

export const metadata: Metadata = {
  title: "Demo video · Payments investigator",
  description: "One minute: a card is charged twice, the system catches it, and an AI finds out why.",
};

const STEPS = [
  "A card is charged twice for one order.",
  "The system catches it within seconds and shows what each record says.",
  "An AI reads the records, names the cause and shows its proof.",
  "A person approves the refund, and the books still balance.",
  "The scorecard shows how often it is right, what it gets wrong, and how much it can take.",
];

export default function Video() {
  return (
    <main className="mx-auto max-w-6xl px-4 py-6 sm:px-6 sm:py-8">
      <SiteNav current="/video" />
      <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">Demo video</h1>
      <p className="mt-3 text-lg text-muted">
        One minute, no sound. Then{" "}
        <Link href="/" className="text-ink underline underline-offset-4">
          try it yourself
        </Link>
        .
      </p>
      {/* As large as fits on the screen without scrolling. */}
      <div className="mt-6 min-w-[min(100%,36rem)] max-w-[calc((100svh-14rem)*1.6)]">
        <DemoVideo />
      </div>
      <h2 className="mt-8 text-lg font-semibold">What happens in it</h2>
      <ol className="mt-2 list-decimal space-y-1 pl-5 text-muted">
        {STEPS.map((step) => (
          <li key={step}>{step}</li>
        ))}
      </ol>
    </main>
  );
}
