import Link from "next/link";

export const REPO = "https://github.com/gxrgi/payments-investigator";

const PAGES = [
  { href: "/", name: "Live demo" },
  { href: "/scorecard", name: "Scorecard" },
] as const;

export function SiteNav({ current }: { current: (typeof PAGES)[number]["href"] }) {
  return (
    <nav aria-label="Main" className="mb-8 flex flex-wrap gap-x-6 gap-y-2 text-sm">
      {PAGES.map(({ href, name }) => (
        <Link
          key={href}
          href={href}
          aria-current={href === current ? "page" : undefined}
          className="text-muted underline-offset-4 hover:underline aria-[current]:font-medium aria-[current]:text-ink"
        >
          {name}
        </Link>
      ))}
      <a href={REPO} className="text-muted underline-offset-4 hover:underline">
        Code on GitHub
      </a>
    </nav>
  );
}
