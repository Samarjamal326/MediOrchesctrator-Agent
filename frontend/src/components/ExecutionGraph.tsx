import React from 'react';
import {
  ShieldCheck,
  Compass,
  Cpu,
  AlertTriangle,
  FileCheck2,
  CheckCircle2,
  Loader2,
  Lock
} from 'lucide-react';

export interface ExecutionStage {
  id: string;
  name: string;
  label: string;
  status: 'pending' | 'processing' | 'complete' | 'flagged';
  latencyMs?: number;
  detail?: string;
  cacheHit?: boolean;
}

interface ExecutionGraphProps {
  stages: ExecutionStage[];
  activeDomain?: string | null;
}

export const ExecutionGraph: React.FC<ExecutionGraphProps> = ({
  stages,
  activeDomain
}) => {
  const getStageIcon = (stageId: string, status: ExecutionStage['status']) => {
    if (status === 'processing') {
      return <Loader2 className="w-3.5 h-3.5 text-emerald-400 animate-spin" />;
    }
    if (status === 'flagged') {
      return <AlertTriangle className="w-3.5 h-3.5 text-amber-400" />;
    }
    if (status === 'complete') {
      return <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" />;
    }

    switch (stageId) {
      case '00_INPUT_SAFETY':
        return <Lock className="w-3.5 h-3.5 text-zinc-500" />;
      case '01_QUERY_INGESTION':
        return <ShieldCheck className="w-3.5 h-3.5 text-zinc-500" />;
      case '02_INTENT_ROUTER':
        return <Compass className="w-3.5 h-3.5 text-zinc-500" />;
      case '03_CLINICAL_SPECIALIST':
        return <Cpu className="w-3.5 h-3.5 text-zinc-500" />;
      case '04_SAFETY_GATE':
      case '05_OUTPUT_SAFETY_GUARDRAILS':
        return <AlertTriangle className="w-3.5 h-3.5 text-zinc-500" />;
      case '06_VALIDATOR_AUDIT':
        return <FileCheck2 className="w-3.5 h-3.5 text-zinc-500" />;
      default:
        return <Cpu className="w-3.5 h-3.5 text-zinc-500" />;
    }
  };

  const completedCount = stages.filter(s => s.status === 'complete' || s.status === 'flagged').length;
  const progressPct = stages.length > 0 ? Math.round((completedCount / stages.length) * 100) : 0;

  return (
    <div className="w-full animate-in fade-in duration-300">
      {/* Header */}
      <div className="pb-3 border-b border-white/[0.08] mb-3 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <div className="w-2 h-2 rounded-full bg-emerald-400 animate-ping flex-shrink-0" />
            <span className="text-xs font-mono font-bold uppercase tracking-wider text-emerald-400 truncate">
              Live Clinical Pipeline
            </span>
          </div>
          <span className="text-[10px] font-mono text-zinc-400 flex-shrink-0">
            {completedCount}/{stages.length}
          </span>
        </div>

        <div className="flex items-center justify-between gap-2">
          {activeDomain ? (
            <span className="text-[10px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/30 uppercase truncate">
              {activeDomain.replace(/_/g, ' ')}
            </span>
          ) : (
            <span className="text-[10px] font-mono text-zinc-500">SSE Real-Time</span>
          )}
          <span className="text-[10px] font-mono text-emerald-400/80">{progressPct}%</span>
        </div>

        {/* Progress Bar */}
        <div className="w-full h-1.5 rounded-full bg-white/[0.06] overflow-hidden">
          <div
            className="h-full bg-gradient-to-r from-emerald-500 to-teal-400 transition-all duration-300"
            style={{ width: `${progressPct}%` }}
          />
        </div>
      </div>

      {/* Vertical Stage List */}
      <div className="relative flex flex-col gap-2">
        {stages.map((st, idx) => {
          const isComplete = st.status === 'complete';
          const isProcessing = st.status === 'processing';
          const isFlagged = st.status === 'flagged';

          return (
            <div
              key={st.id}
              className={`relative flex items-center gap-3 p-2.5 rounded-xl border transition-all ${
                isProcessing
                  ? 'bg-emerald-500/10 border-emerald-500/60 shadow-[0_0_12px_rgba(16,185,129,0.18)]'
                  : isComplete
                  ? 'bg-emerald-950/25 border-emerald-500/35'
                  : isFlagged
                  ? 'bg-amber-950/30 border-amber-500/45'
                  : 'bg-white/[0.02] border-white/[0.06] opacity-55'
              }`}
            >
              <div
                className={`p-2 rounded-lg flex-shrink-0 ${
                  isProcessing
                    ? 'bg-emerald-500/20 text-emerald-400'
                    : isComplete
                    ? 'bg-emerald-500/15 text-emerald-400'
                    : isFlagged
                    ? 'bg-amber-500/20 text-amber-400'
                    : 'bg-white/5 text-zinc-500'
                }`}
              >
                {getStageIcon(st.id, st.status)}
              </div>
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-1.5">
                  <div className="text-xs font-semibold text-zinc-100 truncate">{st.name}</div>
                  {st.cacheHit && (
                    <span className="text-[9px] font-mono px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/40 flex-shrink-0">
                      ⚡ CACHED
                    </span>
                  )}
                </div>
                <div className="text-[11px] font-mono text-zinc-400 truncate mt-0.5">
                  {isProcessing ? (st.detail || 'Executing...') : st.detail || (isComplete ? 'Complete' : 'Queued')}
                </div>
              </div>
              {st.latencyMs !== undefined && (
                <span className="text-[10px] font-mono text-zinc-400 flex-shrink-0">{st.latencyMs}ms</span>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
};
