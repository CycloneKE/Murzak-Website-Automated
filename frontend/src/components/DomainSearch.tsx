
import React, { useState } from "react";
import { Search, Loader2, Check, CircleSlash } from "lucide-react";
import { checkDomain, normalizeLabel, type DomainResult, type TldOption } from "../services/domains";
import { formatKes, monthlyEquivalentKes } from "../config/serviceCatalog";

interface Props {
  /** Currently chosen domain (full, e.g. "acme.co.ke"), if any. */
  selectedDomain?: string;
  onSelect: (domain: string, priceKes: number, unverified?: boolean) => void;
  /** Endings to search; defaults to every TLD we sell. */
  tlds?: TldOption[];
  /** Standalone domain purchase: the page shows its own order summary, so the
   *  "added to your first invoice" line is hidden and results are not clipped. */
  hideSelectionNote?: boolean;
  /** Field label; defaults to "Find your domain". */
  label?: string;
}

export default function DomainSearch({ selectedDomain, onSelect, tlds, hideSelectionNote, label = "Find your domain" }: Props) {
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [results, setResults] = useState<DomainResult[] | null>(null);

  const run = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const label = normalizeLabel(query);
    if (!label || loading) return;
    setLoading(true);
    try {
      const r = await checkDomain(query, tlds);
      setResults(r);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="mt-4 rounded-2xl border border-slate-200 dark:border-murzak-border bg-slate-50 dark:bg-black/20 p-4">
      <label htmlFor="domain-search-input" className="block text-sm font-bold text-slate-700 dark:text-slate-300 mb-2.5">
        {label}
      </label>

      <form onSubmit={run} className="flex gap-2">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500" />
          <input
            id="domain-search-input"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="yourbusiness"
            className="w-full rounded-xl border border-slate-200 dark:border-murzak-border bg-white dark:bg-black/5 pl-9 pr-3 py-2.5 text-sm font-bold text-murzak-ink dark:text-slate-100 focus:outline-hidden focus:ring-2 focus:ring-murzak-accent"
          />
        </div>
        <button
          type="submit"
          disabled={loading || !normalizeLabel(query)}
          className={`shrink-0 rounded-xl px-4 py-2.5 font-black text-micro uppercase transition-all flex items-center gap-2 ${
            loading || !normalizeLabel(query)
              ? "bg-slate-100 dark:bg-black/5 text-slate-500 cursor-not-allowed"
              : "bg-murzak-accent text-murzak-ink hover:scale-[1.02]"
          }`}
        >
          {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : "Search"}
        </button>
      </form>

      {results && (
        <ul className={`mt-3 space-y-2 pr-1 ${hideSelectionNote ? "" : "max-h-56 overflow-y-auto"}`}>
          {results.map((r) => {
            const isChosen = selectedDomain === r.domain;
            return (
              <li
                key={r.domain}
                className={`flex items-center justify-between gap-3 rounded-xl border px-3.5 py-2.5 ${
                  isChosen
                    ? "border-murzak-accent bg-murzak-accent/10"
                    : "border-slate-200 dark:border-murzak-border bg-white dark:bg-black/5"
                }`}
              >
                <div className="min-w-0 flex items-center gap-2">
                  {r.available ? (
                    <Check className="w-4 h-4 text-green-500 shrink-0" />
                  ) : (
                    <CircleSlash className="w-4 h-4 text-slate-600 dark:text-slate-400 shrink-0" />
                  )}
                  <span className={`text-sm font-black break-all ${r.available ? "text-murzak-ink dark:text-slate-100" : "text-slate-500 line-through"}`}>
                    {r.domain}
                  </span>
                </div>

                <div className="shrink-0 flex items-center gap-3">
                  {r.available ? (
                    <>
                      <span className="text-right leading-tight">
                        <span className="block text-label font-black text-murzak-ink dark:text-slate-100">
                          {formatKes(monthlyEquivalentKes(r.priceKes))}/mo
                        </span>
                        <span className="block text-micro font-bold text-slate-600 dark:text-slate-400">
                          billed annually at {formatKes(r.priceKes)}
                        </span>
                        {r.unverified && (
                          <span data-testid="domain-unverified" className="block text-micro font-bold text-slate-600 dark:text-slate-400">
                            We confirm availability after you order
                          </span>
                        )}
                      </span>
                      <button
                        type="button"
                        onClick={() => onSelect(r.domain, r.priceKes, r.unverified)}
                        className={`rounded-lg px-3 py-1.5 font-black text-micro uppercase transition-all ${
                          isChosen
                            ? "bg-murzak-accent text-murzak-ink"
                            : "border border-murzak-accent text-murzak-accent hover:bg-murzak-accent hover:text-murzak-ink"
                        }`}
                      >
                        {isChosen ? "Selected" : "Select"}
                      </button>
                    </>
                  ) : (
                    <span className="text-micro font-black uppercase text-slate-600 dark:text-slate-400">Taken</span>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}

      {results && results.length > 0 && !results.some((r) => r.available) && (
        <p className="mt-3 text-sm font-semibold text-slate-600 dark:text-slate-400">
          None of those are free. Try a different name.
        </p>
      )}

      {selectedDomain && !hideSelectionNote && (
        <p className="mt-3 text-micro font-bold text-murzak-accent">
          Registering <span className="font-black">{selectedDomain}</span> — billed yearly, added to your first invoice.
        </p>
      )}
    </div>
  );
}
