import { Check, Clock, Loader2, X } from "lucide-react";

export function jobCardBorderClass(status: string): string {
  switch (status) {
    case "done":
      return "border-green-500/25";
    case "failed":
      return "border-red-500/25";
    case "interrupted":
      return "border-amber-500/35 bg-amber-500/5";
    default:
      return "border-indigo-500/20";
  }
}

export function jobStatusTextClass(status: string): string {
  switch (status) {
    case "done":
      return "text-green-400";
    case "failed":
      return "text-red-400";
    case "interrupted":
      return "text-amber-300";
    case "queued":
      return "text-yellow-400";
    default:
      return "text-indigo-400";
  }
}

export function JobStatusIcon({ status }: { status: string }) {
  if (status === "done") {
    return (
      <div className="w-8 h-8 rounded-full bg-green-500/15 flex items-center justify-center">
        <Check className="w-4 h-4 text-green-400" />
      </div>
    );
  }
  if (status === "failed") {
    return (
      <div className="w-8 h-8 rounded-full bg-red-500/15 flex items-center justify-center">
        <X className="w-4 h-4 text-red-400" />
      </div>
    );
  }
  if (status === "interrupted") {
    return (
      <div className="w-8 h-8 rounded-full bg-amber-500/15 flex items-center justify-center">
        <Clock className="w-4 h-4 text-amber-400" />
      </div>
    );
  }
  if (status === "queued") {
    return (
      <div className="w-8 h-8 rounded-full bg-yellow-500/15 flex items-center justify-center">
        <Clock className="w-4 h-4 text-yellow-400" />
      </div>
    );
  }
  return (
    <div className="w-8 h-8 rounded-full bg-indigo-500/15 flex items-center justify-center">
      <Loader2 className="w-4 h-4 text-indigo-400 animate-spin" />
    </div>
  );
}
