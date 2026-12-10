import { Info, Loader2 } from "lucide-react";
import { STATUS_LABEL, STATUS_STYLE, URGENCY_CRITERIA, URGENCY_LABEL, URGENCY_STYLE } from "@/lib/constants";
import type { ComplaintStatus, Urgency } from "@/lib/types";
import { cn } from "@/lib/utils";

export function StatusBadge({ status }: { status: ComplaintStatus }) {
  return (
    <span className={cn("inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium whitespace-nowrap ring-1 ring-inset", STATUS_STYLE[status])}>
      {STATUS_LABEL[status]}
    </span>
  );
}

export function UrgencyBadge({ urgency }: { urgency: Urgency }) {
  const crit = URGENCY_CRITERIA.find((c) => c.value === urgency)?.criteria ?? "";
  return (
    <span
      title={crit}
      className={cn("inline-flex items-center rounded px-1.5 py-0.5 text-xs font-medium whitespace-nowrap ring-1 ring-inset", URGENCY_STYLE[urgency])}
    >
      {URGENCY_LABEL[urgency]}
    </span>
  );
}

export function UrgencyCriteriaHint({ align = "left" }: { align?: "left" | "right" }) {
  return (
    <span className="group/urg relative inline-flex items-center align-middle">
      <button
        type="button"
        aria-label="긴급도 판단 기준표 보기"
        className="inline-flex items-center justify-center rounded-full p-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 focus:outline-none"
      >
        <Info className="size-3.5" />
      </button>
      <div
        role="tooltip"
        className={cn(
          "pointer-events-none invisible absolute top-full z-50 mt-1.5 w-80 rounded-xl border border-slate-200 bg-white p-3 text-left shadow-lg opacity-0 transition-opacity duration-150 group-hover/urg:visible group-hover/urg:opacity-100 group-focus-within/urg:visible group-focus-within/urg:opacity-100",
          align === "right" ? "right-0" : "left-0",
        )}
      >
        <p className="mb-2 text-xs font-semibold text-slate-800">긴급도 자동 분류 기준표</p>
        <div className="space-y-1.5">
          {URGENCY_CRITERIA.map((item) => (
            <div key={item.value} className="flex items-start gap-2 text-[11px] leading-snug">
              <span className={cn("mt-0.5 shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold", item.badgeClass)}>
                {item.label}
              </span>
              <span className="text-slate-600">{item.criteria}</span>
            </div>
          ))}
        </div>
      </div>
    </span>
  );
}

export function Spinner({ label = "불러오는 중…" }: { label?: string }) {
  return (
    <div className="flex items-center justify-center gap-2 py-12 text-sm text-slate-500">
      <Loader2 className="size-4 animate-spin" />
      {label}
    </div>
  );
}

export function ErrorBox({ message }: { message: string }) {
  return <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">{message}</div>;
}

export function SectionTitle({ title, action }: { title: string; action?: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-2 border-b border-slate-100 px-5 py-3.5">
      <h2 className="text-sm font-semibold text-slate-900">{title}</h2>
      {action}
    </div>
  );
}
