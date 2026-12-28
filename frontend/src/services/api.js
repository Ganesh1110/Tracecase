/**
 * Tracecase Studio - REST API Client
 */

const BASE_URL = '/api';

async function request(endpoint, options = {}) {
  const url = `${BASE_URL}${endpoint}`;
  const headers = {
    'Content-Type': 'application/json',
    ...(options.headers || {}),
  };

  const response = await fetch(url, {
    ...options,
    headers,
  });

  if (!response.ok) {
    let errorDetail = `HTTP ${response.status} ${response.statusText}`;
    try {
      const errJson = await response.json();
      if (errJson.detail) errorDetail = errJson.detail;
    } catch {
      // ignore
    }
    throw new Error(errorDetail);
  }

  const contentType = response.headers.get('content-type');
  if (contentType && contentType.includes('application/json')) {
    return response.json();
  }
  return response.text();
}

export const api = {
  // Dashboard Metrics
  getMetrics: (projectId, days = 7) => {
    const params = new URLSearchParams();
    if (projectId) params.set('project_id', projectId);
    if (days) params.set('days', days);
    return request(`/dashboard/metrics?${params.toString()}`);
  },

  // Projects
  getProjects: () => request('/projects'),
  getProject: (id) => request(`/projects/${id}`),
  createProject: (data) =>
    request('/projects', { method: 'POST', body: JSON.stringify(data) }),
  updateProject: (id, data) =>
    request(`/projects/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteProject: (id, force = false) =>
    request(`/projects/${id}${force ? '?force=true' : ''}`, { method: 'DELETE' }),

  // Test Suites
  getSuites: (projectId) =>
    request(`/suites${projectId ? `?project_id=${projectId}` : ''}`),
  getSuite: (id) => request(`/suites/${id}`),
  createSuite: (data) =>
    request('/suites', { method: 'POST', body: JSON.stringify(data) }),
  updateSuite: (id, data) =>
    request(`/suites/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteSuite: (id) => request(`/suites/${id}`, { method: 'DELETE' }),
  runSuite: (id, options = {}) =>
    request(`/suites/${id}/run`, { method: 'POST', body: JSON.stringify(options) }),
  runSuiteMatrix: (id, options = {}) =>
    request(`/suites/${id}/run_matrix`, { method: 'POST', body: JSON.stringify(options) }),
  addCaseToSuite: (suiteId, testcaseId) =>
    request(`/suites/${suiteId}/testcases/${testcaseId}`, { method: 'POST' }),
  removeCaseFromSuite: (suiteId, testcaseId) =>
    request(`/suites/${suiteId}/testcases/${testcaseId}`, { method: 'DELETE' }),
  getSuiteExecutions: (suiteId) => request(`/suites/${suiteId}/executions`),

  // Test Cases
  getTestCases: (projectId) =>
    request(`/testcases${projectId ? `?project_id=${projectId}` : ''}`),
  getTestCase: (id) => request(`/testcases/${id}`),
  createTestCase: (data) =>
    request('/testcases', { method: 'POST', body: JSON.stringify(data) }),
  updateTestCase: (id, data) =>
    request(`/testcases/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteTestCase: (id) => request(`/testcases/${id}`, { method: 'DELETE' }),
  getTestCaseHtml: (id) => request(`/testcases/${id}/html`),
  getCodegen: (id) => request(`/testcases/${id}/codegen`, { method: 'POST' }),
  getHar: (id) => request(`/testcases/${id}/har`),

  // Step Operations
  updateStep: (testcaseId, stepNumber, data) =>
    request(`/testcases/${testcaseId}/steps/${stepNumber}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  createStep: (testcaseId, data) =>
    request(`/testcases/${testcaseId}/steps`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  deleteStep: (testcaseId, stepNumber) =>
    request(`/testcases/${testcaseId}/steps/${stepNumber}`, { method: 'DELETE' }),
  reorderStep: (testcaseId, stepNumber, direction) =>
    request(`/testcases/${testcaseId}/steps/${stepNumber}/reorder`, {
      method: 'POST',
      body: JSON.stringify({ direction }),
    }),

  // Assertions
  addAssertion: (testcaseId, data) =>
    request(`/testcases/${testcaseId}/assertions`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateAssertion: (testcaseId, index, data) =>
    request(`/testcases/${testcaseId}/assertions/${index}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deleteAssertion: (testcaseId, index) =>
    request(`/testcases/${testcaseId}/assertions/${index}`, { method: 'DELETE' }),

  // Executions
  getExecutions: (filters = {}) => {
    const params = new URLSearchParams();
    if (filters.projectId) params.set('project_id', filters.projectId);
    if (filters.testcaseId) params.set('testcase_id', filters.testcaseId);
    if (filters.suiteId) params.set('suite_id', filters.suiteId);
    if (filters.status) params.set('status', filters.status);
    if (filters.batchId) params.set('batch_id', filters.batchId);
    if (filters.workerId) params.set('worker_id', filters.workerId);
    if (filters.limit) params.set('limit', filters.limit);
    const qs = params.toString();
    return request(`/executions${qs ? `?${qs}` : ''}`);
  },
  getExecution: (id) => request(`/executions/${id}`),
  getExecutionAttempts: (id) => request(`/executions/${id}/attempts`),
  getTestcaseFlakiness: (testcaseId, limit = 30) =>
    request(`/testcases/${encodeURIComponent(testcaseId)}/flakiness?limit=${limit}`),
  startExecution: (data) =>
    request('/executions', { method: 'POST', body: JSON.stringify(data) }),
  cancelExecution: (id) =>
    request(`/executions/${id}/cancel`, { method: 'POST' }),

  // Batch / Parallel Executions
  getBatches: (filters = {}) => {
    const params = new URLSearchParams();
    if (filters.projectId) params.set('project_id', filters.projectId);
    if (filters.suiteId) params.set('suite_id', filters.suiteId);
    if (filters.status) params.set('status', filters.status);
    if (filters.limit) params.set('limit', filters.limit);
    const qs = params.toString();
    return request(`/executions/batches${qs ? `?${qs}` : ''}`);
  },
  getBatch: (batchId) => request(`/executions/batches/${batchId}`),
  startBatchExecution: (data) =>
    request('/executions/batch', { method: 'POST', body: JSON.stringify(data) }),
  cancelBatchExecution: (batchId) =>
    request(`/executions/batches/${batchId}/cancel`, { method: 'POST' }),

  // Cross-Browser Matrices
  getMatrices: (filters = {}) => {
    const params = new URLSearchParams();
    if (filters.projectId) params.set('project_id', filters.projectId);
    if (filters.suiteId) params.set('suite_id', filters.suiteId);
    if (filters.status) params.set('status', filters.status);
    if (filters.limit) params.set('limit', filters.limit);
    const qs = params.toString();
    return request(`/executions/matrices${qs ? `?${qs}` : ''}`);
  },
  getMatrix: (matrixId) => request(`/executions/matrices/${matrixId}`),
  startMatrixExecution: (data) =>
    request('/executions/matrix', { method: 'POST', body: JSON.stringify(data) }),
  cancelMatrixExecution: (matrixId) =>
    request(`/executions/matrices/${matrixId}/cancel`, { method: 'POST' }),

  // Recorder
  startRecording: (data) =>
    request('/record/start', { method: 'POST', body: JSON.stringify(data) }),
  pauseRecording: () => request('/record/pause', { method: 'POST' }),
  resumeRecording: () => request('/record/resume', { method: 'POST' }),
  stopRecording: () => request('/record/stop', { method: 'POST' }),
  getRecordingStatus: () => request('/record/status'),

  // Visual Diff
  compareVisual: (data) =>
    request('/diff', { method: 'POST', body: JSON.stringify(data) }),
  runStepVisualDiff: (testcaseId, stepNumber, data) =>
    request(`/testcases/${testcaseId}/steps/${stepNumber}/visual-diff`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // AI Intelligence
  analyzeTestCase: (testcaseId) =>
    request(`/ai/analyze?testcase_id=${encodeURIComponent(testcaseId)}`, {
      method: 'POST',
    }),
  getAIAnalyses: (testcaseId) => request(`/ai/analyses/${testcaseId}`),
  sendAIChat: (data) =>
    request('/ai/chat', { method: 'POST', body: JSON.stringify(data) }),
  suggestAssertions: (testcaseId) =>
    request('/ai/suggest-assertions', {
      method: 'POST',
      body: JSON.stringify({ testcase_id: testcaseId }),
    }),
  applySuggestedAssertions: (testcaseId, suggestions) =>
    request(`/testcases/${testcaseId}/assertions/apply-suggestions`, {
      method: 'POST',
      body: JSON.stringify({ suggestions }),
    }),
  auditSelectors: (testcaseId) =>
    request(`/testcases/${testcaseId}/selectors/audit`),
  verifySelectorLive: (testcaseId, data) =>
    request(`/testcases/${testcaseId}/selectors/verify-live`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  applySelectorFix: (testcaseId, stepNumber, selector, requireVerification = false) =>
    request(`/testcases/${testcaseId}/selectors/apply-fix`, {
      method: 'POST',
      body: JSON.stringify({
        step_number: stepNumber,
        selector,
        require_verification: requireVerification,
      }),
    }),
  analyzeFailure: (executionId) =>
    request('/ai/failure-analysis', {
      method: 'POST',
      body: JSON.stringify({ execution_id: executionId }),
    }),
  generateVariations: (data) =>
    request('/ai/generate-variations', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getCoverageInsights: (projectId) =>
    request(`/ai/coverage-insights${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`),

  // Mutations
  generateMutations: (data) =>
    request('/mutations/generate', { method: 'POST', body: JSON.stringify(data) }),

  // Repository & Coverage
  searchRepository: (query, limit = 15) =>
    request(`/repository/search?query=${encodeURIComponent(query)}&limit=${limit}`),
  getCoverage: () => request('/repository/coverage'),
  reindexRepository: () => request('/repository/reindex', { method: 'POST' }),

  // Autonomous Exploration
  startExploration: (config) =>
    request('/autonomous/explore', {
      method: 'POST',
      body: JSON.stringify(config),
    }),
  listExplorationRuns: (projectId) =>
    request(`/autonomous/runs${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`),
  getExplorationRun: (id) => request(`/autonomous/runs/${id}`),
  getExplorationGraph: (id) => request(`/autonomous/runs/${id}/graph`),
  cancelExploration: (id) =>
    request(`/autonomous/runs/${id}/cancel`, { method: 'POST' }),
  deleteExplorationRun: (id) =>
    request(`/autonomous/runs/${id}`, { method: 'DELETE' }),

  // Journey Synthesis & Human Approval
  synthesizeJourneys: (explorationId, data = {}) =>
    request(`/autonomous/runs/${explorationId}/synthesize`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  listDrafts: (params = {}) => {
    const q = new URLSearchParams();
    if (params.project_id) q.set('project_id', params.project_id);
    if (params.exploration_id) q.set('exploration_id', params.exploration_id);
    if (params.status) q.set('status', params.status);
    const qs = q.toString();
    return request(`/autonomous/drafts${qs ? `?${qs}` : ''}`);
  },
  getDraft: (draftId) => request(`/autonomous/drafts/${draftId}`),
  approveDraft: (draftId, data = {}) =>
    request(`/autonomous/drafts/${draftId}/approve`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  rejectDraft: (draftId, data = {}) =>
    request(`/autonomous/drafts/${draftId}/reject`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateDraft: (draftId, data) =>
    request(`/autonomous/drafts/${draftId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  // Requirements Planning & Intelligent Regression
  planRequirement: (data) =>
    request('/autonomous/requirements/plan', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  selectRegression: (data) =>
    request('/autonomous/regression/select', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Storage Management
  getStorageStats: () => request('/storage/stats'),
  getStorageSummary: () => request('/storage/summary'),
  cleanStorage: (data = {}) =>
    request('/storage/clean', { method: 'POST', body: JSON.stringify(data) }),
  pruneStorage: (data = {}) =>
    request('/storage/prune', { method: 'POST', body: JSON.stringify(data) }),
  getRetentionPolicy: () => request('/storage/retention'),
  updateRetentionPolicy: (policy) =>
    request('/storage/retention', { method: 'PUT', body: JSON.stringify(policy) }),

  // Intelligence & Smart Regression Selection (Phase 7.5)
  getGitChanges: (params = {}) => {
    const q = new URLSearchParams(params);
    return request(`/intelligence/git-changes?${q.toString()}`);
  },
  getRiskReport: (data = {}) =>
    request('/intelligence/risk', { method: 'POST', body: JSON.stringify(data) }),
  selectRegressionTests: (data = {}) =>
    request('/intelligence/select', { method: 'POST', body: JSON.stringify(data) }),
  getRegressionSelections: (projectId = 'default_project') =>
    request(`/intelligence/selections?project_id=${projectId}`),
  getRegressionSelection: (selectionId) =>
    request(`/intelligence/selections/${selectionId}`),
  executeRegressionSelection: (selectionId, data = {}) =>
    request(`/intelligence/selections/${selectionId}/execute`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getSelectionExplanations: (selectionId) =>
    request(`/intelligence/selections/${selectionId}/explanations`),
  getSelectionReport: (selectionId, format = 'markdown') =>
    request(`/intelligence/selections/${selectionId}/report?format=${format}`),
  getSelectionManifest: (selectionId) =>
    request(`/intelligence/selections/${selectionId}/manifest`),
  overrideSelectionDecision: (selectionId, data) =>
    request(`/intelligence/selections/${selectionId}/override`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Settings
  getSettings: () => request('/settings'),
  updateSettings: (settings) =>
    request('/settings', { method: 'PUT', body: JSON.stringify({ settings }) }),
  getAIRuntimeProviders: () => request('/ai/runtime/providers'),
  getAIRuntimeHealth: (params = {}) => {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== '')
    ).toString();
    return request(`/ai/runtime/health${qs ? `?${qs}` : ''}`);
  },
  getAIRuntimeModels: (params = {}) => {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== '')
    ).toString();
    return request(`/ai/runtime/models${qs ? `?${qs}` : ''}`);
  },

  // CI Quality Gate & Regression Drift Dashboard (Phase 8.4)
  getCIRuns: (params = {}) => {
    const q = new URLSearchParams(params);
    return request(`/ci/runs?${q.toString()}`);
  },
  getCIRunById: (runId) => request(`/ci/runs/${runId}`),
  getCIRunDrift: (runId) => request(`/ci/runs/${runId}/drift`),
  getCIVisualDiff: (runId, testcaseId) =>
    request(`/ci/runs/${runId}/visual-diff/${testcaseId}`),
  getCIAnalytics: (params = {}) => {
    const q = new URLSearchParams(params);
    return request(`/ci/analytics?${q.toString()}`);
  },
  ingestCIManifest: (payload, token = null) =>
    request('/ci/ingest', {
      method: 'POST',
      body: JSON.stringify(payload),
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    }),

  // Variables & TOTP Vault (Phase 3)
  getVariables: (params = {}) => {
    const q = new URLSearchParams(params);
    return request(`/variables?${q.toString()}`);
  },
  saveVariable: (data) =>
    request('/variables', { method: 'POST', body: JSON.stringify(data) }),
  deleteVariable: (id) =>
    request(`/variables/${id}`, { method: 'DELETE' }),
  generateTotp: (data) =>
    request('/variables/totp/generate', { method: 'POST', body: JSON.stringify(data) }),
  interpolateVariables: (data) =>
    request('/variables/interpolate', { method: 'POST', body: JSON.stringify(data) }),

  // Database Connections (Phase 3)
  getDbConnections: (projectId = 'default_project') =>
    request(`/db-connections?project_id=${projectId}`),
  saveDbConnection: (data) =>
    request('/db-connections', { method: 'POST', body: JSON.stringify(data) }),
  deleteDbConnection: (id) =>
    request(`/db-connections/${id}`, { method: 'DELETE' }),
  executeDbQuery: (connId, query) =>
    request(`/db-connections/${connId}/query`, { method: 'POST', body: JSON.stringify({ query }) }),

  // Response Schemas (Phase 3)
  getResponseSchemas: (projectId = 'default_project') =>
    request(`/schemas?project_id=${projectId}`),
  saveResponseSchema: (data) =>
    request('/schemas', { method: 'POST', body: JSON.stringify(data) }),
  deleteResponseSchema: (id) =>
    request(`/schemas/${id}`, { method: 'DELETE' }),

  // Local Device & Browser Discovery Hub (Phase 4)
  getAvailableDevices: () =>
    request('/devices/available'),
  getDevicePresets: () => request('/devices/presets'),
  getLocaleMatrix: () => request('/locales/matrix'),

  // Phase 1 Testing Capabilities: Emulation, Localization, A11y, Web Vitals
  runLocaleMatrix: (testcaseId, data = {}) =>
    request(`/testcases/${encodeURIComponent(testcaseId)}/locales`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  runAccessibilityAudit: (testcaseId, data = {}) =>
    request(`/testcases/${encodeURIComponent(testcaseId)}/accessibility`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  runPerformanceAudit: (testcaseId, data = {}) =>
    request(`/testcases/${encodeURIComponent(testcaseId)}/performance`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Agent Assurance & Multi-Agent Testing (Phase 4)
  getAgentSuites: (projectId = 'default_project') =>
    request(`/agents/suites?project_id=${projectId}`),
  saveAgentSuite: (data) =>
    request('/agents/suites', { method: 'POST', body: JSON.stringify(data) }),
  deleteAgentSuite: (suiteId) =>
    request(`/agents/suites/${suiteId}`, { method: 'DELETE' }),
  getAgentTestCases: (suiteId) =>
    request(`/agents/suites/${suiteId}/cases`),
  saveAgentTestCase: (data) =>
    request('/agents/cases', { method: 'POST', body: JSON.stringify(data) }),
  deleteAgentTestCase: (caseId) =>
    request(`/agents/cases/${caseId}`, { method: 'DELETE' }),
  runAgentEvaluation: (suiteId, payload = {}) =>
    request(`/agents/suites/${suiteId}/run`, { method: 'POST', body: JSON.stringify(payload) }),
  runAgentPlayground: (payload) =>
    request('/agents/playground', { method: 'POST', body: JSON.stringify(payload) }),
  getAgentRuns: (suiteId = '', executionMode = '') => {
    const params = new URLSearchParams();
    if (suiteId) params.set('suite_id', suiteId);
    if (executionMode) params.set('execution_mode', executionMode);
    const qs = params.toString();
    return request(`/agents/runs${qs ? `?${qs}` : ''}`);
  },
  getAgentRunDetails: (runId) =>
    request(`/agents/runs/${runId}`),

  // Integrated Local QA Agent Orchestrator, Knowledge, Engines & Healing
  listOrchestratorTasks: () => request('/agent/tasks'),
  getOrchestratorTask: (taskId) => request(`/agent/tasks/${taskId}`),
  createOrchestratorTask: (payload) =>
    request('/agent/tasks', { method: 'POST', body: JSON.stringify(payload) }),
  approveOrchestratorTask: (taskId, payload) =>
    request(`/agent/tasks/${taskId}/approve`, { method: 'POST', body: JSON.stringify(payload) }),
  cancelOrchestratorTask: (taskId) =>
    request(`/agent/tasks/${taskId}/cancel`, { method: 'POST' }),
  searchAgentKnowledge: (query, projectId = 'default_project', environment = 'default', limit = 10) => {
    const params = new URLSearchParams({ query, project_id: projectId, environment, limit: String(limit) });
    return request(`/agent/knowledge/search?${params.toString()}`);
  },
  runAgentApiEngine: (spec) =>
    request('/agent/engines/api', { method: 'POST', body: JSON.stringify(spec) }),
  runAgentDbEngine: (payload) =>
    request('/agent/engines/db', { method: 'POST', body: JSON.stringify(payload) }),
  runAgentJourneyEngine: (payload) =>
    request('/agent/engines/journey', { method: 'POST', body: JSON.stringify(payload) }),
  listAgentRepairs: (testcaseId = '') =>
    request(`/agent/repairs${testcaseId ? `?testcase_id=${encodeURIComponent(testcaseId)}` : ''}`),
  validateAgentRepair: (repairId, payload = {}) =>
    request(`/agent/repairs/${repairId}/validate`, { method: 'POST', body: JSON.stringify(payload) }),
  applyAgentRepair: (repairId, payload = {}) =>
    request(`/agent/repairs/${repairId}/apply`, { method: 'POST', body: JSON.stringify(payload) }),
  approveAgentRepair: (repairId) =>
    request(`/agent/repairs/${repairId}/approve`, { method: 'POST' }),
  rejectAgentRepair: (repairId, payload = {}) =>
    request(`/agent/repairs/${repairId}/reject`, { method: 'POST', body: JSON.stringify(payload) }),
  rollbackAgentRepair: (repairId, payload = {}) =>
    request(`/agent/repairs/${repairId}/rollback`, { method: 'POST', body: JSON.stringify(payload) }),

  // Phase 8: Local Model QA Benchmark
  getAgentBenchmarkTasks: () => request('/agent/benchmarks/tasks'),
  listAgentBenchmarks: () => request('/agent/benchmarks'),
  getAgentBenchmark: (benchmarkId) => request(`/agent/benchmarks/${benchmarkId}`),
  runAgentBenchmark: (payload) =>
    request('/agent/benchmarks/run', { method: 'POST', body: JSON.stringify(payload) }),

  // Phase 3: SmartUI Visual Baselines, Smart Sharding, Integrations Hub
  listVisualBaselines: (testcaseId = '') =>
    request(`/visual/baselines${testcaseId ? `?testcase_id=${encodeURIComponent(testcaseId)}` : ''}`),
  compareVisualBaseline: (payload) =>
    request('/visual/baselines/compare', { method: 'POST', body: JSON.stringify(payload) }),
  approveVisualBaseline: (baselineId, note = '') =>
    request(`/visual/baselines/${baselineId}/approve`, { method: 'POST', body: JSON.stringify({ note }) }),
  rejectVisualBaseline: (baselineId, note = '') =>
    request(`/visual/baselines/${baselineId}/reject`, { method: 'POST', body: JSON.stringify({ note }) }),
  planExecutionShards: (payload) =>
    request('/orchestration/plan-shards', { method: 'POST', body: JSON.stringify(payload) }),
  getIntegrationsConfig: () => request('/integrations'),
  updateIntegrationsConfig: (payload) =>
    request('/integrations', { method: 'PUT', body: JSON.stringify(payload) }),
  sendSlackNotification: (payload) =>
    request('/integrations/slack/notify', { method: 'POST', body: JSON.stringify(payload) }),
  createIntegrationBug: (payload) =>
    request('/integrations/bugs/create', { method: 'POST', body: JSON.stringify(payload) }),
  publishIntegrationPrStatus: (payload) =>
    request('/integrations/pr-status', { method: 'POST', body: JSON.stringify(payload) }),
};
