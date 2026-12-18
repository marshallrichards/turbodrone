import { useEffect, useState } from "react";

const API_BASE_URL = "http://localhost:8000";

interface Trim {
  roll: number;   // + = right
  pitch: number;  // + = forward
}

// Live hover trim: each tap shifts the centered stick by 1 and the backend saves it to .env.
export default function TrimControl() {
  const [trim, setTrim] = useState<Trim | null>(null);

  useEffect(() => {
    fetch(`${API_BASE_URL}/trim`)
      .then((r) => (r.ok ? r.json() : null))
      .then((t) => t && setTrim(t))
      .catch(() => {});
  }, []);

  const nudge = async (dRoll: number, dPitch: number) => {
    if (!trim) return;
    try {
      const r = await fetch(`${API_BASE_URL}/trim`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ roll: trim.roll + dRoll, pitch: trim.pitch + dPitch }),
      });
      if (r.ok) setTrim(await r.json());
    } catch {
      // Keep the last known value if the backend is unreachable.
    }
  };

  const btn =
    "w-8 h-8 rounded-md bg-gray-800/80 text-gray-100 hover:bg-gray-700/80 active:scale-95 border border-gray-600/70 disabled:opacity-50";

  return (
    <div
      className="flex items-center gap-3 bg-gray-900/70 backdrop-blur-md border border-gray-700/80 rounded-lg shadow-md px-3 py-2"
      title="Hover trim: tap the way you want the drone to move to cancel a drift"
    >
      <span className="text-[10px] tracking-[0.18em] uppercase text-gray-300 select-none">Trim</span>
      <button type="button" className={btn} disabled={!trim} onClick={() => nudge(-1, 0)} aria-label="Trim left">◀</button>
      <button type="button" className={btn} disabled={!trim} onClick={() => nudge(1, 0)} aria-label="Trim right">▶</button>
      <button type="button" className={btn} disabled={!trim} onClick={() => nudge(0, 1)} aria-label="Trim forward">▲</button>
      <button type="button" className={btn} disabled={!trim} onClick={() => nudge(0, -1)} aria-label="Trim back">▼</button>
      <span className="text-xs font-mono text-gray-200 select-none min-w-[9rem]" aria-live="polite">
        {trim ? `L/R ${trim.roll}  F/B ${trim.pitch}` : "…"}
      </span>
    </div>
  );
}
