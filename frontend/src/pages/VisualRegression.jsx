import React, { useState } from 'react';
import { Images, ArrowLeftRight, Check, AlertTriangle, Loader2 } from 'lucide-react';
import { api } from '../services/api';
import { useToast } from '../context/ToastContext';

export function VisualRegression() {
  const [baseline, setBaseline] = useState('');
  const [candidate, setCandidate] = useState('');
  const [threshold, setThreshold] = useState(0.1);
  const [result, setResult] = useState(null);
  const [baselineRecord, setBaselineRecord] = useState(null);
  const [sliderPos, setSliderPos] = useState(50);
  const [maskRegion, setMaskRegion] = useState('');
  const [loading, setLoading] = useState(false);
  const { showToast } = useToast();

  const parseIgnoreRegions = () => {
    if (!maskRegion.trim()) return [];
    // Format: x,y,width,height (one per line)
    return maskRegion
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => {
        const [x, y, width, height] = line.split(',').map((v) => parseInt(v.trim(), 10));
        return { x, y, width, height, label: 'masked' };
      })
      .filter((r) => !Number.isNaN(r.x) && !Number.isNaN(r.y) && r.width > 0 && r.height > 0);
  };

  const handleCompare = async (e) => {
    e.preventDefault();
    if (!baseline || !candidate) {
      showToast('Please specify both baseline and candidate image paths.', 'error');
      return;
    }
    try {
      setLoading(true);
      const res = await api.compareVisualBaseline({
        name: 'studio_compare',
        baseline_path: baseline.trim(),
        candidate_path: candidate.trim(),
        threshold_percent: parseFloat(threshold) * 100,
        ignore_regions: parseIgnoreRegions(),
      });
      setBaselineRecord(res.baseline);
      setResult(res.diff);
      showToast('Visual diff comparison completed!', 'success');
    } catch (err) {
      showToast('Diff comparison failed: ' + err.message, 'error');
    } finally {
      setLoading(false);
    }
  };

  const handleBaselineDecision = async (decision) => {
    if (!baselineRecord) return;
    try {
      const updated =
        decision === 'approve'
          ? await api.approveVisualBaseline(baselineRecord.baseline_id, 'Approved in Studio')
          : await api.rejectVisualBaseline(baselineRecord.baseline_id, 'Rejected in Studio');
      setBaselineRecord(updated);
      showToast(`Baseline ${decision}d.`, 'success');
    } catch (err) {
      showToast(`Failed to ${decision} baseline: ${err.message}`, 'error');
    }
  };

  return (
    <div className="space-y-6 animate-in fade-in duration-300">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
          Visual Regression Studio
        </h1>
        <p className="text-sm text-slate-500 mt-1">
          Pixel-by-pixel visual diffing and tolerance validation across replay test runs.
        </p>
      </div>

      <form
        onSubmit={handleCompare}
        className="p-6 rounded-2xl border border-slate-200 dark:border-surface-borderDark bg-white dark:bg-surface-cardDark shadow-sm space-y-4"
      >
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label
              htmlFor="vr-baseline-path"
              className="block text-xs font-semibold text-slate-600 dark:text-slate-400 mb-1"
            >
              Baseline Screenshot Path
            </label>
            <input
              id="vr-baseline-path"
              type="text"
              placeholder="e.g. recordings/login/screenshots/001_click.png"
              value={baseline}
              onChange={(e) => setBaseline(e.target.value)}
              className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 font-mono"
            />
          </div>

          <div>
            <label
              htmlFor="vr-candidate-path"
              className="block text-xs font-semibold text-slate-600 dark:text-slate-400 mb-1"
            >
              Candidate Screenshot Path
            </label>
            <input
              id="vr-candidate-path"
              type="text"
              placeholder="e.g. recordings/login/replay_runs/.../001_click.png"
              value={candidate}
              onChange={(e) => setCandidate(e.target.value)}
              className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 font-mono"
            />
          </div>
        </div>

        <div>
          <label
            htmlFor="vr-ignore-regions"
            className="block text-xs font-semibold text-slate-600 dark:text-slate-400 mb-1"
          >
            Ignore / Mask Regions (optional: x,y,width,height per line)
          </label>
          <textarea
            id="vr-ignore-regions"
            rows={2}
            placeholder="e.g. 0,0,200,50"
            value={maskRegion}
            onChange={(e) => setMaskRegion(e.target.value)}
            className="w-full px-3 py-1.5 text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 font-mono"
          />
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 pt-2">
          <div className="flex items-center gap-3">
            <label htmlFor="vr-diff-tolerance" className="text-xs font-semibold text-slate-500">
              Diff Tolerance: {(threshold * 100).toFixed(0)}%
            </label>
            <input
              id="vr-diff-tolerance"
              aria-label="Diff Tolerance"
              type="range"
              min="0.01"
              max="0.5"
              step="0.01"
              value={threshold}
              onChange={(e) => setThreshold(e.target.value)}
              className="w-36"
            />
          </div>

          <button
            type="submit"
            disabled={loading}
            className="flex items-center gap-2 px-5 py-2 text-xs font-bold rounded-xl bg-brand-600 hover:bg-brand-500 text-white shadow-md shadow-brand-500/20 disabled:opacity-50"
          >
            {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : <ArrowLeftRight className="w-4 h-4" />}
            <span>Compare Screenshots</span>
          </button>
        </div>
      </form>

      {result && (
        <div className="p-6 rounded-2xl border border-slate-200 dark:border-surface-borderDark bg-white dark:bg-surface-cardDark shadow-sm space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3 pb-4 border-b border-slate-100 dark:border-slate-800">
            <div className="flex flex-wrap items-center gap-3">
              <span
                className={`px-3 py-1 rounded-full text-xs font-bold uppercase ${
                  result.passed
                    ? 'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-500 border border-emerald-200'
                    : 'bg-rose-50 dark:bg-rose-950/60 text-rose-500 border border-rose-200'
                }`}
              >
                {result.passed ? 'Visual Match Passed' : 'Visual Mismatch Detected'}
              </span>
              <span className="text-xs text-slate-500 font-mono">
                Diff: {Number(result.diff_percentage ?? 0).toFixed(2)}% | Masked: {result.masked_pixels ?? 0} px
              </span>
              {baselineRecord && (
                <span className="text-[11px] font-bold uppercase px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300">
                  Baseline: {baselineRecord.status}
                </span>
              )}
            </div>

            {baselineRecord && (
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => handleBaselineDecision('approve')}
                  className="px-3 py-1.5 rounded-lg text-xs font-bold bg-emerald-600 hover:bg-emerald-500 text-white"
                >
                  Approve Baseline
                </button>
                <button
                  type="button"
                  onClick={() => handleBaselineDecision('reject')}
                  className="px-3 py-1.5 rounded-lg text-xs font-bold bg-rose-600 hover:bg-rose-500 text-white"
                >
                  Reject
                </button>
              </div>
            )}
          </div>

          {/* Interactive Side-by-Side Comparison Slider */}
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs text-slate-500">
              <span>Baseline</span>
              <span className="font-mono">Split: {sliderPos}%</span>
              <span>Candidate</span>
            </div>
            <div className="relative rounded-xl overflow-hidden border border-slate-200 dark:border-slate-800 bg-slate-950 h-[360px] select-none">
              <img
                src={`/api/diff/image?path=${encodeURIComponent(result.candidate_path)}`}
                alt="Candidate"
                className="absolute inset-0 w-full h-full object-contain"
              />
              <img
                src={`/api/diff/image?path=${encodeURIComponent(result.baseline_path)}`}
                alt="Baseline"
                className="absolute inset-0 w-full h-full object-contain"
                style={{ clipPath: `inset(0 ${100 - sliderPos}% 0 0)` }}
              />
              <div
                className="absolute top-0 bottom-0 w-0.5 bg-brand-500 shadow pointer-events-none"
                style={{ left: `${sliderPos}%` }}
              />
            </div>
            <input
              type="range"
              min="0"
              max="100"
              value={sliderPos}
              onChange={(e) => setSliderPos(Number(e.target.value))}
              aria-label="Comparison slider"
              className="w-full"
            />
          </div>

          {result.diff_path && (
            <div className="rounded-xl overflow-hidden border border-slate-200 dark:border-slate-800 bg-black flex justify-center p-4">
              <img
                src={`/api/diff/image?path=${encodeURIComponent(result.diff_path)}`}
                alt="Visual Difference Overlay"
                className="max-h-[420px] object-contain"
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
