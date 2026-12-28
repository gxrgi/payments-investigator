"use client";

import { useLayoutEffect, useRef } from "react";

/** The recorded demo. It has no sound, so it starts by itself unless the visitor wants less motion. */
export function DemoVideo({ loop }: { loop?: boolean }) {
  const player = useRef<HTMLVideoElement>(null);

  // Next.js hides a page you leave instead of removing it, and a hidden video would play on.
  useLayoutEffect(() => {
    const video = player.current;
    if (window.matchMedia("(prefers-reduced-motion: no-preference)").matches) {
      video?.play().catch(() => {}); // If the browser says no, there is still a play button.
    }
    return () => video?.pause();
  }, []);

  return (
    <video
      ref={player}
      aria-label="Demo video"
      className="aspect-[8/5] w-full rounded-md border border-rule"
      src="/demo.mp4"
      poster="/demo.jpg"
      loop={loop}
      muted
      playsInline
      controls
    />
  );
}
