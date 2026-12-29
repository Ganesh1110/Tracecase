import React, { useEffect, useState } from "react";
import {
  Settings as SettingsIcon,
  Save,
  Server,
  Monitor,
  Shield,
  Check,
  AlertTriangle,
  RefreshCw,
} from "lucide-react";
import { api } from "../services/api";
import { useToast } from "../context/ToastContext";

const PROVIDER_DEFAULTS = {
  ollama: { base: "http://127.0.0.1:11434", model: "llama3" },
  llamacpp: { base: "http://127.0.0.1:8080/v1", model: "default" },
  vllm: { base: "http://127.0.0.1:8000/v1", model: "default" },
  lmstudio: { base: "http://127.0.0.1:1234/v1", model: "default" },
  openai: { base: "http://127.0.0.1:8000/v1", model: "default" },
  null: { base: "", model: "" },
};

export function Settings() {
  const [settings, setSettings] = useState({
    default_browser: "chromium",
    default_timeout: "30000",
    ai_provider: "ollama",
    ai_model: "llama3",
    ai_api_base: "http://127.0.0.1:11434",
    ai_api_key: "",
    ai_local_only: "true",
    ai_context_length: "4096",
    ai_temperature: "0.2",
    theme: "dark",
  });
  const [initialSettings, setInitialSettings] = useState(null);
  const [loading, setLoading] = useState(false);
  const [checking, setChecking] = useState(false);
  const [health, setHealth] = useState(null);
  const [loadError, setLoadError] = useState("");
  const { showToast } = useToast();

  useEffect(() => {
    api
      .getSettings()
      .then((loaded) => {
        const normalized = {
          default_browser: "chromium",
          default_timeout: "30000",
          ai_provider: "ollama",
          ai_model: "llama3",
          ai_api_base: "http://127.0.0.1:11434",
          ai_api_key: "",
          theme: "dark",
          ...loaded,
          ai_local_only: loaded.ai_local_only ?? "true",
          ai_context_length: loaded.ai_context_length ?? "4096",
          ai_temperature: loaded.ai_temperature ?? "0.2",
        };
        setSettings(normalized);
        setInitialSettings(normalized);
      })
      .catch((err) => {
        setLoadError(err?.message || "Failed to load settings from backend.");
      });
  }, []);

  const handleProviderChange = (nextProvider) => {
    const defaults = PROVIDER_DEFAULTS[nextProvider] || PROVIDER_DEFAULTS.ollama;
    setSettings((prev) => ({
      ...prev,
      ai_provider: nextProvider,
      ai_api_base: defaults.base,
      ai_model: defaults.model,
    }));
    setHealth(null);
  };

  const handleCheckConnection = async () => {
    try {
      setChecking(true);
      const res = await api.getAIRuntimeHealth({
        provider: settings.ai_provider,
        base_url: settings.ai_api_base,
        model: settings.ai_model,
        local_only: settings.ai_local_only !== "false",
      });
      setHealth(res);
      if (res.reachable) {
        showToast(
          `Connected to ${res.provider} (${res.latency_ms ?? 0} ms, ${res.models?.length || 0} models found)`,
          "success"
        );
      } else {
        showToast(res.error_message || "Runtime unreachable", "error");
      }
    } catch (err) {
      showToast("Health check failed: " + err.message, "error");
    } finally {
      setChecking(false);
    }
  };

  const handleSave = async (e) => {
    e.preventDefault();
    try {
      setLoading(true);
      // Send only modified keys so changing browser/timeout/theme isn't blocked by an untouched AI endpoint
      const payload = initialSettings
        ? Object.fromEntries(
            Object.entries(settings).filter(([k, v]) => initialSettings[k] !== v)
          )
        : settings;
      if (Object.keys(payload).length === 0) {
        showToast("No setting changes to save.", "info");
        return;
      }
      await api.updateSettings(payload);
      setInitialSettings({ ...settings });
      if (settings?.default_browser) {
        localStorage.setItem("tracecase_default_browser", settings.default_browser);
        window.dispatchEvent(
          new CustomEvent("tracecase:browser-changed", {
            detail: settings.default_browser,
          })
        );
      }
      showToast("Settings saved successfully!", "success");
    } catch (err) {
      showToast("Failed to save settings: " + err.message, "error");
    } finally {
      setLoading(false);
    }
  };

  const localOnlyEnabled = settings.ai_local_only !== "false";

  return (
    <div className="space-y-6 animate-in fade-in duration-300 max-w-3xl">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white flex items-center gap-2">
          <SettingsIcon className="w-6 h-6 text-brand-500" />
          <span>Platform Settings</span>
        </h1>
        <p className="text-sm text-slate-500 mt-1">
          Configure default test execution parameters, local AI runtimes, and workspace security.
        </p>
      </div>

      {loadError && (
        <div className="p-3 rounded-xl border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/40 text-xs text-rose-700 dark:text-rose-300 flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{loadError}</span>
        </div>
      )}

      <form onSubmit={handleSave} className="space-y-6">
        {/* Browser & Execution */}
        <div className="p-6 rounded-2xl border border-slate-200 dark:border-surface-borderDark bg-white dark:bg-surface-cardDark shadow-sm space-y-4">
          <h2 className="text-sm font-bold uppercase tracking-wider text-slate-400 flex items-center gap-2">
            <Monitor className="w-4 h-4 text-brand-500" />
            <span>Browser &amp; Replay Defaults</span>
          </h2>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                Default Browser
              </label>
              <select
                value={settings.default_browser}
                onChange={(e) =>
                  setSettings({ ...settings, default_browser: e.target.value })
                }
                className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
              >
                <option value="chromium">Chromium</option>
                <option value="firefox">Firefox</option>
                <option value="webkit">WebKit (Safari)</option>
                <option value="msedge">Microsoft Edge</option>
              </select>
            </div>

            <div>
              <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                Default Action Timeout (ms)
              </label>
              <input
                type="number"
                value={settings.default_timeout}
                onChange={(e) =>
                  setSettings({ ...settings, default_timeout: e.target.value })
                }
                className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
              />
            </div>
          </div>
        </div>

        {/* Local AI Runtime Configuration */}
        <div className="p-6 rounded-2xl border border-slate-200 dark:border-surface-borderDark bg-white dark:bg-surface-cardDark shadow-sm space-y-4">
          <div className="flex items-center justify-between gap-3">
            <h2 className="text-sm font-bold uppercase tracking-wider text-slate-400 flex items-center gap-2">
              <Server className="w-4 h-4 text-purple-500" />
              <span>Local Model Runtime</span>
            </h2>
            <button
              type="button"
              onClick={handleCheckConnection}
              disabled={checking || settings.ai_provider === "null"}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-slate-200 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${checking ? "animate-spin" : ""}`} />
              <span>{checking ? "Checking..." : "Test Connection & Discover"}</span>
            </button>
          </div>

          <div className="text-xs px-3 py-2 rounded-lg bg-slate-50 dark:bg-slate-900/70 border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 flex flex-wrap items-center justify-between gap-2">
            <span>
              Active: <strong className="text-slate-900 dark:text-white">{settings.ai_provider}</strong>
              {settings.ai_model ? ` / ${settings.ai_model}` : ""}
              {settings.ai_api_base ? ` @ ${settings.ai_api_base}` : ""}
            </span>
            <span
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                localOnlyEnabled
                  ? "bg-emerald-50 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-400 border border-emerald-200 dark:border-emerald-800"
                  : "bg-amber-50 dark:bg-amber-950/50 text-amber-700 dark:text-amber-400 border border-amber-200 dark:border-amber-800"
              }`}
            >
              <Shield className="w-3 h-3" />
              {localOnlyEnabled ? "Local-Only Mode ON" : "Custom Endpoint Mode"}
            </span>
          </div>

          <div className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  Provider Runtime
                </label>
                <select
                  value={settings.ai_provider}
                  onChange={(e) => handleProviderChange(e.target.value)}
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
                >
                  <option value="ollama">Ollama (Local)</option>
                  <option value="llamacpp">llama.cpp Server (Local)</option>
                  <option value="vllm">vLLM (Local / Private LAN)</option>
                  <option value="lmstudio">LM Studio (Local)</option>
                  <option value="openai">OpenAI-Compatible Local Server</option>
                  <option value="null">Offline Heuristics Only</option>
                </select>
              </div>

              <div className="flex items-end">
                <label className="flex items-center gap-2.5 w-full px-3 py-2 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-xs font-semibold text-slate-700 dark:text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={localOnlyEnabled}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        ai_local_only: e.target.checked ? "true" : "false",
                      })
                    }
                    className="rounded border-slate-300"
                  />
                  <span>Enforce Local-Only Mode (block public cloud endpoints)</span>
                </label>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  Model Identifier
                </label>
                <input
                  type="text"
                  placeholder="e.g. llama3, qwen2.5-coder, mistral-nemo"
                  value={settings.ai_model}
                  onChange={(e) =>
                    setSettings({ ...settings, ai_model: e.target.value })
                  }
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
                />
                {health?.models?.length > 0 && (
                  <select
                    aria-label="Discovered models"
                    value={settings.ai_model}
                    onChange={(e) =>
                      setSettings({ ...settings, ai_model: e.target.value })
                    }
                    className="mt-1.5 w-full px-2.5 py-1.5 text-xs rounded-lg border border-emerald-200 dark:border-emerald-800 bg-emerald-50/50 dark:bg-emerald-950/30 text-slate-800 dark:text-slate-200"
                  >
                    <option value="">Select discovered model...</option>
                    {health.models.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                        {m.capabilities?.tool_calling ? " (tools)" : ""}
                        {m.capabilities?.vision ? " (vision)" : ""}
                      </option>
                    ))}
                  </select>
                )}
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  API Endpoint Base URL
                </label>
                <input
                  type="text"
                  placeholder="e.g. http://127.0.0.1:11434"
                  value={settings.ai_api_base}
                  onChange={(e) =>
                    setSettings({ ...settings, ai_api_base: e.target.value })
                  }
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200 font-mono text-xs"
                />
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  Context Length
                </label>
                <input
                  type="number"
                  min="256"
                  step="256"
                  value={settings.ai_context_length}
                  onChange={(e) =>
                    setSettings({ ...settings, ai_context_length: e.target.value })
                  }
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
                />
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  Temperature
                </label>
                <input
                  type="number"
                  min="0"
                  max="2"
                  step="0.1"
                  value={settings.ai_temperature}
                  onChange={(e) =>
                    setSettings({ ...settings, ai_temperature: e.target.value })
                  }
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200"
                />
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 dark:text-slate-300 mb-1">
                  API Key (Optional)
                </label>
                <input
                  type="password"
                  placeholder="Not required for local servers"
                  value={settings.ai_api_key}
                  onChange={(e) =>
                    setSettings({ ...settings, ai_api_key: e.target.value })
                  }
                  className="w-full px-3 py-2 text-sm rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900 text-slate-800 dark:text-slate-200 font-mono text-xs"
                />
              </div>
            </div>

            {health && (
              <div
                className={`p-3 rounded-xl text-xs flex items-start gap-2 border ${
                  health.reachable
                    ? "bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800 text-emerald-800 dark:text-emerald-300"
                    : "bg-rose-50 dark:bg-rose-950/30 border-rose-200 dark:border-rose-800 text-rose-800 dark:text-rose-300"
                }`}
              >
                {health.reachable ? (
                  <Check className="w-4 h-4 shrink-0 mt-0.5" />
                ) : (
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                )}
                <div>
                  <div className="font-semibold">
                    {health.reachable
                      ? `Connected (${health.latency_ms ?? 0} ms) — ${health.models?.length || 0} model(s) discovered`
                      : `Unavailable [${health.error_kind || "error"}]`}
                  </div>
                  {health.error_message && <div className="mt-0.5">{health.error_message}</div>}
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="flex justify-end">
          <button
            type="submit"
            disabled={loading}
            className="flex items-center gap-2 px-6 py-2.5 rounded-xl text-xs font-bold bg-brand-600 hover:bg-brand-500 text-white shadow-md shadow-brand-500/20 disabled:opacity-50"
          >
            <Save className="w-4 h-4" />
            <span>Save Settings</span>
          </button>
        </div>
      </form>
    </div>
  );
}
