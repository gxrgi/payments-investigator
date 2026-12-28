import { useState } from "react";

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
