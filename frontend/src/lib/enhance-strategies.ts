import type { EnhanceStrategy } from "@/app/api";

export interface EnhanceStrategyMeta {
  id: EnhanceStrategy;
  shortLabel: string;
  pillLabel: string;
  cardTitle: string;
  description: string;
  tooltip: string;
  cardActiveClass: string;
  pillClass: string;
  iconColorClass: string;
  iconKind: "sparkles" | "zap";
}

export const DEFAULT_ENHANCE_STRATEGY: EnhanceStrategy = "flashvsr";

export const ENHANCE_STRATEGY_OPTIONS: readonly EnhanceStrategyMeta[] = [
  {
    id: "flashvsr",
    shortLabel: "FlashVSR+ (Base)",
    pillLabel: "FlashVSR+",
    cardTitle: "Best & Fast · FlashVSR+ (Base)",
    description: "Default. Highest detail, fast streaming diffusion on Modal GPU + LavaSR audio.",
    tooltip: "Best quality & fast diffusion restoration (FlashVSR+ Base on Modal GPU, default)",
    cardActiveClass: "border-emerald-400 bg-emerald-500/15 shadow-sm shadow-emerald-500/15",
    pillClass: "bg-emerald-500/20 hover:bg-emerald-500/35 text-emerald-200 border-emerald-500/30",
    iconColorClass: "text-emerald-300",
    iconKind: "sparkles",
  },
  {
    id: "seedvr2",
    shortLabel: "SeedVR2 3B",
    pillLabel: "SeedVR2",
    cardTitle: "SeedVR2 3B",
    description: "One-step diffusion restoration on Modal GPU or local + LavaSR audio.",
    tooltip: "Diffusion restoration (SeedVR2 3B on Modal GPU or local)",
    cardActiveClass: "border-amber-400 bg-amber-500/15 shadow-sm shadow-amber-500/15",
    pillClass: "bg-amber-500/20 hover:bg-amber-500/35 text-amber-200 border-amber-500/30",
    iconColorClass: "text-amber-300",
    iconKind: "sparkles",
  },
  {
    id: "realesrgan",
    shortLabel: "RealESRGAN x2+",
    pillLabel: "RealESRGAN",
    cardTitle: "Local · RealESRGAN x2+",
    description: "Local 2× upscaler + LavaSR audio. Runs without cloud GPU.",
    tooltip: "Local 2× AI upscale (RealESRGAN_x2plus)",
    cardActiveClass: "border-indigo-400 bg-indigo-500/15 shadow-sm shadow-indigo-500/15",
    pillClass: "bg-indigo-500/20 hover:bg-indigo-500/35 text-indigo-200 border-indigo-500/30",
    iconColorClass: "text-indigo-300",
    iconKind: "zap",
  },
];

const STRATEGY_BY_ID = new Map(ENHANCE_STRATEGY_OPTIONS.map((opt) => [opt.id, opt]));

export function enhanceStrategyMeta(strategy?: string): EnhanceStrategyMeta {
  if (strategy && STRATEGY_BY_ID.has(strategy as EnhanceStrategy)) {
    return STRATEGY_BY_ID.get(strategy as EnhanceStrategy)!;
  }
  return ENHANCE_STRATEGY_OPTIONS[0];
}
