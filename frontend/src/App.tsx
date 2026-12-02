import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity, ArrowDownRight, Check, CheckCheck, ChevronDown,
  CircleHelp, Clock3, FileSearch, Inbox, Layers3, LockKeyhole, MessageSquareText,
  MoreHorizontal, Play, Plus, Search, ShieldCheck, Sparkles, Target, UserRound, Copy, Waypoints, KeyRound,
  CloudDownload,
  Settings2, Languages, X,
} from 'lucide-react'
import WorkflowBuilder from './WorkflowBuilder'
import RunWorkflowMap from './RunWorkflowMap'
import SetupPanel from './SetupPanel'
import ReviewDevicesPanel from './ReviewDevicesPanel'
import { openPrivateReviewPacket } from './control-plane/privateReviewClient.mjs'
import { bindPrivateReviewAutoLock, canActOnPrivateReview, clearPrivateCaseContent, clearPrivateReviewContent, preservePrivateTicketContent as mergePrivateTicketContent } from './privateReviewState.mjs'
import { translate, type AppLocale } from './i18n'
import { apiFetch, bootstrapRunnerAuth, RUNNER_AUTH_REQUIRED_EVENT, signInToRunner, signOutRunnerAuth, type RunnerAuthSnapshot } from './runnerAuth'
import { WorkspaceRequestGate } from './workspaceRequestGate'
import { appSectionFromHash, appSectionHash, type AppSection } from './sectionNavigation'
import { clearPublishedRunIdempotency, ensurePublishedRunIdempotency, readPublishedRunIdempotency, savePublishedRunIdempotency, type PublishedRunIdempotency } from './publishedRunIdempotency.mjs'

type SupportCase = {
  id: string; title: string; requester: string; channel: string; created_at: string
  priority: string; category: string; status: string; body: string; impact: string; tags: string[]
  source: string; external_key?: string | null
}
type CasePage = { items: SupportCase[]; next_cursor: string | null }
type Stage = { id: string; label: string; status: string; detail: string; actor: string; elapsed_ms: number }
type Finding = { lane: string; score: number; verdict: string; findings: string[] }
type WorkLane = { lane: string; scope: string; finding: string; evidence_ids: string[]; unknowns: string[] }
type CouncilOption = { label: string; proposal: string; score: number; rationale: string; criteria: string[] }
  type PlanReview = { round: number; origin: 'architect' | 'deterministic_fallback'; critic_score: number; score: number; verdict: 'pass' | 'revise' | 'stop'; plan: string[]; findings: string[]; missing_checks: string[]; deterministic_findings: string[] }
type Run = {
  id: string; case_id: string; status: string; provider_mode: string; model_name: string
  started_at: string; elapsed_ms: number; score: number; rounds: number; model_calls: number; model_input_tokens: number; model_output_tokens: number; model_usage_unreported_attempts: number; revision_count: number; human_edited: boolean; approval_version: number; source_snapshot_hash: string; candidate_count: number
  category: string; urgency: string; support_level: string | null; support_route_reason: string; confidence: number; evidence: { id: string; title: string; excerpt: string; category?: string; source_version?: string; last_modified?: string; space_key?: string }[]
  plan: string[]; plan_reviews: PlanReview[]; draft: string; verifier_findings: string[]; reviewer_findings: Finding[]; work_lanes: WorkLane[]; council_options: CouncilOption[]; stages: Stage[]; human_decision?: string | null
  ticket_comment_published: boolean; ticket_comment_id?: string | null; ticket_comment_outcome: string
  workflow_id?: string | null; workflow_version?: number | null; workflow_content_hash?: string | null; workflow_node_ids?: string[]
  execution_mode: 'standard' | 'synthetic_test'
}
type RunHistoryPage = { items: Run[]; next_cursor: string | null }
type RunAuditEvent = {
  sequence: number; event_id: string; run_id: string; case_id: string
  event_type: 'workflow.started' | 'draft.edited' | 'model.review_failed' | 'model.review_unknown' | 'decision.approved' | 'decision.rejected' | 'publish.attempted' | 'publish.succeeded' | 'publish.failed' | 'publish.unknown' | 'publish.simulated'
  occurred_at: string; from_status?: string; to_status?: string
  decision_version?: number; score?: number; outcome?: string; model_calls_delta?: number
}
type ExecutionStep = {
  run_id: string; attempt: number; ordinal: number; stage_id: string
  status: string; elapsed_ms: number; recorded_at: string
}
type WorkflowNodeEvent = {
  run_id: string; attempt: number; sequence: number; node_id: string; node_type: string
  status: 'pending' | 'running' | 'completed' | 'skipped' | 'failed'
  reason_code: string | null; output_size_bytes: number | null; recorded_at: string
}
type RunTimelineItem = {
  key: string; kind: 'stage' | 'event' | 'node'; occurredAt: string; sequence: number
  title: string; status?: string; detail?: string; elapsedMs?: number; attempt?: number
  event?: RunAuditEvent
  nodeEvent?: WorkflowNodeEvent
}
type Health = { status: string; provider_mode: string; provider: string; model: string; credentials_configured: boolean; external_ticket_inference_required: boolean; private_local_mode: boolean; max_model_calls_per_run: number; max_model_calls_per_day: number; workspace_model_usage: { available: boolean; reserved: number; remaining: number; limit: number; utc_day: string } }
type WorkspaceMetrics = { open_cases: number; total_cases: number; workflow_runs: number; live_model_runs: number; live_model_calls: number; live_model_input_tokens: number; live_model_output_tokens: number; live_model_usage_unreported_attempts: number; drafts_passing_gate: number; reviewer_approved_runs: number; reviewer_edited_runs: number; reviewer_rejected_runs: number; public_replies_published: number; median_triage_seconds: number | null }
type ProductSignal = { category: string; cases: { id: string; title: string; source: string; confidence: number }[] }
type KnowledgeStatus = { mode: string; configured: boolean; available: boolean; source_count: number; message: string }
type JiraMonitor = { enabled: boolean; last_poll_at: string | null; last_error: string | null; new_cases_seen: number; auto_triaged_count: number; auto_triage_deferred: number; retry_pending_count: number; page_cap_reached: boolean; auto_triage_enabled: boolean; interval_seconds: number }
type Integrations = { private_local_mode: boolean; itsm_provider: string; jira_configured: boolean; servicenow_configured: boolean; servicenow_public_reply_enabled: false; github_configured: boolean; external_ticket_inference_allowed?: boolean; knowledge: KnowledgeStatus; jira_monitor: JiraMonitor }
const API = '/api'
const workspaceRequestGate = new WorkspaceRequestGate()

function publishedRunStorage(): Storage | null {
  try {
    return window.sessionStorage
  } catch {
    return null
  }
}

class WorkspaceRequestInvalidated extends Error {
  constructor() { super('The workspace session ended while a request was running.') }
}

function invalidateWorkspaceRequests(): void {
  workspaceRequestGate.invalidate()
}

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const lease = workspaceRequestGate.begin()
  try {
    const response = await apiFetch(`${API}${path}`, {
      ...init,
      signal: lease.controller.signal,
      headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    })
    if (!workspaceRequestGate.isCurrent(lease)) throw new WorkspaceRequestInvalidated()
    if (!response.ok) {
      const body = await response.json().catch(() => ({}))
      if (!workspaceRequestGate.isCurrent(lease)) throw new WorkspaceRequestInvalidated()
      throw new Error(body.detail || `Request failed (${response.status})`)
    }
    const result = await response.json() as T
    if (!workspaceRequestGate.isCurrent(lease)) throw new WorkspaceRequestInvalidated()
    return result
  } catch (error) {
    if (!workspaceRequestGate.isCurrent(lease)) throw new WorkspaceRequestInvalidated()
    throw error
  } finally {
    workspaceRequestGate.finish(lease)
  }
}

const priorityColor = (priority: string) => priority.toLowerCase() === 'urgent' ? 'urgent' : priority.toLowerCase() === 'high' ? 'high' : 'normal'
const cleanBriefField = (value: string, maxLength = 160) => value
  .replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, ' ')
  .replace(/\s+/g, ' ')
  .trim()
  .slice(0, maxLength)

export default function App() {
  const [locale, setLocale] = useState<AppLocale>(() => window.localStorage.getItem('support-workflow-locale') === 'fr' ? 'fr' : 'en')
  const [runnerAuth, setRunnerAuth] = useState<{ status: 'loading' } | { status: 'ready'; snapshot: RunnerAuthSnapshot }>({ status: 'loading' })
  const [authActionError, setAuthActionError] = useState('')
  const appReady = runnerAuth.status === 'ready' && !runnerAuth.snapshot.error && (!runnerAuth.snapshot.enabled || runnerAuth.snapshot.authenticated)
  const authSnapshot = runnerAuth.status === 'ready' ? runnerAuth.snapshot : null
  const hasRemoteRunnerSession = Boolean(authSnapshot?.enabled && authSnapshot.authenticated)
  const activeRole = authSnapshot?.role
  const canOperate = !authSnapshot?.enabled || ['Owner', 'Admin', 'Builder', 'Operator'].includes(activeRole ?? '')
  const canEditWorkflow = !authSnapshot?.enabled || ['Owner', 'Admin', 'Builder'].includes(activeRole ?? '')
  const canApprove = !authSnapshot?.enabled || ['Owner', 'Admin', 'Approver'].includes(activeRole ?? '')
  const canManageConnections = !authSnapshot?.enabled || ['Owner', 'Admin'].includes(activeRole ?? '')
  const roleLabel = activeRole
    ? locale === 'fr'
      ? ({ Owner: 'Propriétaire', Admin: 'Administrateur', Builder: 'Concepteur', Operator: 'Opérateur', Approver: 'Approbateur', Viewer: 'Lecteur' } as Record<string, string>)[activeRole] ?? activeRole
      : activeRole
    : locale === 'fr' ? 'Opérateur local' : 'Local operator'
  const tr = (value: string) => translate(locale, value)
  const [cases, setCases] = useState<SupportCase[]>([])
  const [caseCursor, setCaseCursor] = useState<string | null>(null)
  const [caseHasMore, setCaseHasMore] = useState(false)
  const [casePageLoading, setCasePageLoading] = useState(false)
  const [runHistory, setRunHistory] = useState<Run[]>([])
  const [runHistoryCaseFilter, setRunHistoryCaseFilter] = useState('')
  const [runHistoryCursor, setRunHistoryCursor] = useState<string | null>(null)
  const [runHistoryLoading, setRunHistoryLoading] = useState(false)
  const [runHistoryError, setRunHistoryError] = useState(false)
  const [selectedId, setSelectedId] = useState('SUP-4821')
  const [activeWorkflowId, setActiveWorkflowId] = useState('support-intake')
  const selectedIdRef = useRef(selectedId)
  selectedIdRef.current = selectedId
  const casePageRequestRef = useRef(0)
  const runHistoryRequestRef = useRef(0)
  const [run, setRun] = useState<Run | null>(null)
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
  const selectedRunIdRef = useRef<string | null>(null)
  selectedRunIdRef.current = selectedRunId
  const privateTicketRef = useRef<Pick<SupportCase, 'id' | 'title' | 'requester' | 'category' | 'tags' | 'external_key' | 'body' | 'impact'> | null>(null)
  const [privateReview, setPrivateReview] = useState<{
    status: 'idle' | 'loading' | 'ready' | 'error'
    runId?: string
    approvalVersion?: number
    sourceSnapshotHash?: string
    message?: string
  }>({ status: 'idle' })
  const [privateReviewLocked, setPrivateReviewLocked] = useState(false)
  const privateReviewLockedRef = useRef(false)
  privateReviewLockedRef.current = privateReviewLocked
  const [reviewDeviceRevision, setReviewDeviceRevision] = useState(0)
  const privateReviewReady = canActOnPrivateReview({
    remoteSession: hasRemoteRunnerSession, review: privateReview, run, selectedCaseId: selectedId,
  })
  const [executionRecord, setExecutionRecord] = useState<{
    runId: string; steps: ExecutionStep[]; nodeEvents: WorkflowNodeEvent[]
  } | null>(null)
  const [runAuditEvents, setRunAuditEvents] = useState<RunAuditEvent[]>([])
  const [runAuditError, setRunAuditError] = useState(false)
  const [runAuditLoading, setRunAuditLoading] = useState(false)
  const [runAuditRefresh, setRunAuditRefresh] = useState(0)
  const [health, setHealth] = useState<Health | null>(null)
  const [metrics, setMetrics] = useState<WorkspaceMetrics | null>(null)
  const [productSignals, setProductSignals] = useState<ProductSignal[]>([])
  const [integrations, setIntegrations] = useState<Integrations | null>(null)
  const [activeSection, setActiveSection] = useState<AppSection>(() => appSectionFromHash(window.location.hash))
  const activeSectionRef = useRef(activeSection)
  activeSectionRef.current = activeSection
  const [focusInboxWorkbench, setFocusInboxWorkbench] = useState(false)
  const navigateToSection = (section: AppSection) => {
    if (hasRemoteRunnerSession && section !== 'inbox') lockPrivateReview()
    const hash = appSectionHash(section)
    if (window.location.hash !== hash) window.history.pushState(null, '', `${window.location.pathname}${window.location.search}${hash}`)
    setActiveSection(section)
  }
  const [copiedSignal, setCopiedSignal] = useState<string | null>(null)
  const [signalCopyError, setSignalCopyError] = useState('')
  const [running, setRunning] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [lastQueueSync, setLastQueueSync] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [query, setQuery] = useState('')
  const [candidateCount, setCandidateCount] = useState(2)
  const [councilEnabled, setCouncilEnabled] = useState(false)
  const [draft, setDraft] = useState('')
  const [showIntake, setShowIntake] = useState(false)
  const [showSetup, setShowSetup] = useState(() => new URLSearchParams(window.location.search).get('view') === 'setup')
  const [showReviewDevices, setShowReviewDevices] = useState(false)
  const [returnToSetupAfterWorkflow, setReturnToSetupAfterWorkflow] = useState(false)
  const [setupInitialStep, setSetupInitialStep] = useState(0)
  const [setupRevision, setSetupRevision] = useState(0)
  const [intake, setIntake] = useState({ title: '', requester: '', body: '', impact: 'Unknown impact' })
  const [decisionBusy, setDecisionBusy] = useState(false)
  const [reconcileCommentId, setReconcileCommentId] = useState('')
  const [reconcileConfirmed, setReconcileConfirmed] = useState(false)
  const publishedRunIdempotencyKey = useRef<PublishedRunIdempotency | null>(
    readPublishedRunIdempotency(publishedRunStorage()),
  )
  const lockPrivateReview = useCallback(() => {
    if (!hasRemoteRunnerSession) return
    privateReviewLockedRef.current = true
    privateTicketRef.current = null
    setRun(clearPrivateReviewContent)
    setDraft('')
    setPrivateReview({ status: 'idle' })
    setCases(clearPrivateCaseContent)
    setQuery('')
    setShowIntake(false)
    setIntake({ title: '', requester: '', body: '', impact: 'Unknown impact' })
    setReconcileCommentId('')
    setReconcileConfirmed(false)
    setPrivateReviewLocked(true)
  }, [hasRemoteRunnerSession])
  const selected = cases.find((item) => item.id === selectedId)
  function preservePrivateTicketContent(items: SupportCase[]): SupportCase[] {
    return mergePrivateTicketContent(items, {
      remoteSession: hasRemoteRunnerSession,
      activeSection: activeSectionRef.current,
      selectedCaseId: selectedIdRef.current,
      ticket: privateTicketRef.current,
      privateReviewLocked: privateReviewLockedRef.current,
    })
  }
  function selectCase(caseId: string) {
    selectedRunIdRef.current = null
    setSelectedRunId(null)
    if (caseId !== selectedIdRef.current && hasRemoteRunnerSession) {
      privateTicketRef.current = null
      setDraft('')
      setRun(null)
      setPrivateReview({ status: 'idle' })
      setCases(clearPrivateCaseContent)
    }
    selectedIdRef.current = caseId
    setSelectedId(caseId)
  }
  async function loadCasePage(options: { append?: boolean; cursor?: string | null; search?: string } = {}) {
    const append = options.append === true
    const cursor = options.cursor ?? null
    if (append && !cursor) return
    const requestId = ++casePageRequestRef.current
    const params = new URLSearchParams({ limit: '50' })
    if (cursor) params.set('cursor', cursor)
    const search = (options.search ?? query).trim().slice(0, 120)
    if (search) params.set('q', search)
    setCasePageLoading(true)
    try {
      const page = await api<CasePage>(`/cases/page?${params.toString()}`)
      if (requestId !== casePageRequestRef.current) return
      if (!append) {
        if (selectedRunIdRef.current === null && page.items.length
          && !page.items.some((item) => item.id === selectedIdRef.current)) {
          selectCase(page.items[0].id)
        } else if (!page.items.length && selectedIdRef.current) {
          selectCase('')
        }
      }
      setCases((current) => {
        const combined = append ? [...current, ...page.items] : page.items
        const unique = [...new Map(combined.map((item) => [item.id, item])).values()]
        return preservePrivateTicketContent(unique)
      })
      setCaseCursor(page.next_cursor)
      setCaseHasMore(page.next_cursor !== null)
    } catch (reason) {
      if (requestId === casePageRequestRef.current) {
        setError(reason instanceof Error ? tr(reason.message) : tr('Requests could not be loaded'))
      }
    } finally {
      if (requestId === casePageRequestRef.current) setCasePageLoading(false)
    }
  }
  async function loadRunHistory(options: { append?: boolean; cursor?: string | null } = {}) {
    const append = options.append === true
    const cursor = options.cursor ?? null
    if (append && !cursor) return
    const requestId = ++runHistoryRequestRef.current
    const params = new URLSearchParams({ limit: '20' })
    if (cursor) params.set('cursor', cursor)
    const caseId = runHistoryCaseFilter.trim()
    if (caseId) params.set('case_id', caseId)
    setRunHistoryLoading(true)
    setRunHistoryError(false)
    try {
      const page = await api<RunHistoryPage>(`/v1/runs/page?${params.toString()}`)
      if (requestId !== runHistoryRequestRef.current) return
      setRunHistory((current) => {
        const combined = append ? [...current, ...page.items] : page.items
        return [...new Map(combined.map((item) => [item.id, item])).values()]
      })
      setRunHistoryCursor(page.next_cursor)
    } catch {
      if (requestId === runHistoryRequestRef.current) setRunHistoryError(true)
    } finally {
      if (requestId === runHistoryRequestRef.current) setRunHistoryLoading(false)
    }
  }
  async function openHistoricalRun(historyRun: Run) {
    setError('')
    try {
      const historyCase = cases.find((item) => item.id === historyRun.case_id)
        ?? await api<SupportCase>(`/cases/${encodeURIComponent(historyRun.case_id)}`)
      setCases((current) => current.some((item) => item.id === historyCase.id)
        ? current
        : preservePrivateTicketContent([...current, historyCase]))
      selectCase(historyRun.case_id)
      selectedRunIdRef.current = historyRun.id
      setSelectedRunId(historyRun.id)
      navigateToSection('inbox')
    } catch (reason) {
      setError(reason instanceof Error ? tr(reason.message) : tr('Workflow run could not be opened'))
    }
  }
  async function openSignalCase(caseId: string) {
    try {
      const item = cases.find((candidate) => candidate.id === caseId)
        ?? await api<SupportCase>(`/cases/${encodeURIComponent(caseId)}`)
      selectCase(caseId)
      setCases((current) => preservePrivateTicketContent([
        ...current.filter((candidate) => candidate.id !== caseId), item,
      ]))
      setFocusInboxWorkbench(true)
      navigateToSection('inbox')
    } catch (reason) {
      setError(reason instanceof Error ? tr(reason.message) : tr('Case could not be loaded'))
    }
  }
  const executionSteps = executionRecord && executionRecord.runId === run?.id ? executionRecord.steps : []
  const executionNodeEvents = executionRecord && executionRecord.runId === run?.id ? executionRecord.nodeEvents : []
  function clearRunnerWorkspace(message?: string) {
    invalidateWorkspaceRequests()
    casePageRequestRef.current += 1
    runHistoryRequestRef.current += 1
    signOutRunnerAuth()
    publishedRunIdempotencyKey.current = null
    clearPublishedRunIdempotency(publishedRunStorage())
    setCases([])
    setCaseCursor(null)
    setCaseHasMore(false)
    setCasePageLoading(false)
    setRunHistory([])
    setRunHistoryCaseFilter('')
    setRunHistoryCursor(null)
    setRunHistoryLoading(false)
    setRunHistoryError(false)
    setSelectedId('')
    selectedIdRef.current = ''
    selectedRunIdRef.current = null
    privateTicketRef.current = null
    setRun(null)
    setSelectedRunId(null)
    setPrivateReview({ status: 'idle' })
    privateReviewLockedRef.current = true
    setPrivateReviewLocked(true)
    setExecutionRecord(null)
    setRunAuditEvents([])
    setRunAuditError(false)
    setRunAuditLoading(false)
    setRunAuditRefresh(0)
    setHealth(null)
    setMetrics(null)
    setProductSignals([])
    setIntegrations(null)
    navigateToSection('workflow')
    setCopiedSignal(null)
    setSignalCopyError('')
    setRunning(false)
    setSyncing(false)
    setLastQueueSync(null)
    setError('')
    setQuery('')
    setDraft('')
    setShowIntake(false)
    setShowSetup(false)
    setIntake({ title: '', requester: '', body: '', impact: 'Unknown impact' })
    setDecisionBusy(false)
    setReconcileCommentId('')
    setReconcileConfirmed(false)
    setAuthActionError(message ?? '')
    setRunnerAuth({ status: 'ready', snapshot: { enabled: true, authenticated: false } })
  }
  const runTimeline = useMemo<RunTimelineItem[]>(() => {
    if (!run) return []
    const stages = executionSteps.map((step) => {
      const stage = run.stages[step.ordinal]
      return {
        key: `stage-${step.attempt}-${step.ordinal}-${step.recorded_at}`,
        kind: 'stage' as const,
        occurredAt: step.recorded_at,
        sequence: step.ordinal,
        title: stage?.id === step.stage_id ? stage.label : step.stage_id,
        status: step.status,
        detail: stage?.id === step.stage_id ? stage.detail : undefined,
        elapsedMs: step.elapsed_ms,
        attempt: step.attempt,
      }
    })
    const nodeTitles: Record<string, string> = {
      'ticket.trigger': 'Ticket trigger',
      'ticket.normalize': 'Normalize ticket',
      'support.triage': 'Support triage',
      'knowledge.search': 'Knowledge search',
      'ai.agent': 'Support agent',
      'review.verify': 'Independent verifier',
      'review.human_approval': 'Human approval',
      'itsm.publish': 'Publish to ITSM',
    }
    const nodes = executionNodeEvents.map((nodeEvent) => ({
      key: `node-${nodeEvent.attempt}-${nodeEvent.sequence}`,
      kind: 'node' as const,
      occurredAt: nodeEvent.recorded_at,
      sequence: nodeEvent.sequence,
      title: translate(locale, nodeTitles[nodeEvent.node_type] ?? nodeEvent.node_id),
      status: nodeEvent.status,
      detail: nodeEvent.reason_code
        ? translate(locale, nodeEvent.reason_code)
        : nodeEvent.output_size_bytes !== null
          ? `${translate(locale, 'Node output')}: ${nodeEvent.output_size_bytes.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} ${translate(locale, 'bytes')}`
          : undefined,
      attempt: nodeEvent.attempt,
      nodeEvent,
    }))
    const events = runAuditEvents.map((event) => ({
      key: `event-${event.event_id}`,
      kind: 'event' as const,
      occurredAt: event.occurred_at,
      sequence: event.sequence,
      title: event.event_type,
      event,
    }))
    return [...stages, ...nodes, ...events].sort((left, right) => {
      const timeDifference = Date.parse(left.occurredAt) - Date.parse(right.occurredAt)
      return Number.isNaN(timeDifference) || timeDifference === 0
        ? left.sequence - right.sequence
        : timeDifference
    })
  }, [run, executionSteps, executionNodeEvents, runAuditEvents, locale])
const externalTicketKnowledgeReady = !['jira-service-management', 'servicenow'].includes(selected?.source || '') || (
  ['local', 'confluence'].includes(integrations?.knowledge.mode ?? '') && integrations?.knowledge.configured && integrations.knowledge.available
)

  useEffect(() => { window.localStorage.setItem('support-workflow-locale', locale) }, [locale])

  useEffect(() => {
    const syncSectionFromLocation = () => setActiveSection(appSectionFromHash(window.location.hash))
    window.addEventListener('hashchange', syncSectionFromLocation)
    window.addEventListener('popstate', syncSectionFromLocation)
    return () => {
      window.removeEventListener('hashchange', syncSectionFromLocation)
      window.removeEventListener('popstate', syncSectionFromLocation)
    }
  }, [])

  useEffect(() => {
    if (activeSection !== 'inbox' || !focusInboxWorkbench) return
    document.getElementById('workbench')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    setFocusInboxWorkbench(false)
  }, [activeSection, focusInboxWorkbench])

  useEffect(() => {
    let active = true
    void bootstrapRunnerAuth().then((snapshot) => {
      if (active) setRunnerAuth({ status: 'ready', snapshot })
    })
    return () => { active = false }
  }, [])

  useEffect(() => {
    const handleAuthenticationRequired = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail
      clearRunnerWorkspace(detail?.message)
    }
    window.addEventListener(RUNNER_AUTH_REQUIRED_EVENT, handleAuthenticationRequired)
    return () => window.removeEventListener(RUNNER_AUTH_REQUIRED_EVENT, handleAuthenticationRequired)
  }, [locale])

  useEffect(() => {
    if (!appReady) return
    Promise.all([api<Health>('/health'), api<Integrations>('/integrations/status'), api<WorkspaceMetrics>('/metrics'), api<ProductSignal[]>('/product-signals')])
      .then(([state, integrationState, metricState, signals]) => {
        setHealth(state); setIntegrations(integrationState); setMetrics(metricState)
        setProductSignals(signals)
        setLastQueueSync(integrationState.jira_monitor.last_poll_at ? new Date(integrationState.jira_monitor.last_poll_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : null)
      })
      .catch((reason: Error) => setError(tr(reason.message)))
  }, [appReady])

  useEffect(() => {
    if (!appReady || activeSection !== 'inbox') return
    runHistoryRequestRef.current += 1
    const timer = window.setTimeout(() => { void loadRunHistory() }, runHistoryCaseFilter ? 250 : 0)
    return () => {
      window.clearTimeout(timer)
      runHistoryRequestRef.current += 1
    }
  }, [appReady, activeSection, hasRemoteRunnerSession, runHistoryCaseFilter])

  useEffect(() => {
    if (!appReady) return
    const timer = window.setTimeout(() => { void loadCasePage({ search: query }) }, query ? 250 : 0)
    return () => window.clearTimeout(timer)
  }, [appReady, query, hasRemoteRunnerSession])

  useEffect(() => {
    if (!appReady) return
    setRun(null)
    setDraft('')
    if (hasRemoteRunnerSession) {
      privateTicketRef.current = null
      setCases(clearPrivateCaseContent)
    }
    setPrivateReview({ status: 'idle' })
    if (!selectedId) return
    let cancelled = false
    api<Run>(selectedRunId
      ? `/v1/runs/${encodeURIComponent(selectedRunId)}`
      : `/workflows/latest/${encodeURIComponent(selectedId)}`)
      .then((nextRun) => {
        if (!cancelled && nextRun.case_id === selectedId) setRun(nextRun)
      })
      .catch(() => undefined)
    return () => { cancelled = true }
  }, [selectedId, selectedRunId, appReady, hasRemoteRunnerSession])

  useEffect(() => {
    if (hasRemoteRunnerSession && activeSection !== 'inbox') lockPrivateReview()
  }, [activeSection, hasRemoteRunnerSession, lockPrivateReview])

  useEffect(() => {
    if (!hasRemoteRunnerSession || activeSection !== 'inbox' || !run
      || !['awaiting_human', 'approved', 'edited'].includes(run.status)) {
      setPrivateReview({ status: 'idle' })
      return
    }
    if (privateReviewLocked) return
    if (canActOnPrivateReview({
      remoteSession: true, review: privateReview, run, selectedCaseId: run.case_id,
    })) return
    const identity = {
      workspaceId: authSnapshot?.workspaceId ?? '',
      runnerId: authSnapshot?.runnerId ?? '',
      memberId: authSnapshot?.memberId ?? '',
    }
    const controller = new AbortController()
    let cancelled = false
    setPrivateReview({ status: 'loading', runId: run.id })
    void openPrivateReviewPacket({
      identity,
      run,
      fetcher: (input, init) => apiFetch(input, { ...init, signal: controller.signal }),
    }).then(({ packet }) => {
      if (cancelled || privateReviewLockedRef.current) return
      const review = packet.review as Partial<Run> | undefined
      const ticket = packet.ticket as Partial<SupportCase> | undefined
      if (!review || review.id !== run.id || review.approval_version !== run.approval_version
        || typeof review.draft !== 'string' || !ticket || ticket.id !== run.case_id
        || typeof ticket.body !== 'string' || typeof ticket.title !== 'string'
        || typeof ticket.category !== 'string' || !Array.isArray(ticket.tags)
        || !ticket.tags.every((tag) => typeof tag === 'string')) {
        throw new Error('The decrypted review packet does not match this run and ticket.')
      }
      const ticketTags = ticket.tags as string[]
      const decryptedRun = { ...run, ...review } as Run
      privateTicketRef.current = {
        id: ticket.id,
        title: ticket.title,
        requester: ticket.requester ?? '',
        category: ticket.category,
        tags: ticketTags,
        external_key: ticket.external_key ?? null,
        body: ticket.body,
        impact: ticket.impact ?? '',
      }
      setRun(decryptedRun)
      setDraft(decryptedRun.draft)
      setCases((items) => items.map((item) => item.id === ticket.id
        ? { ...item, ...ticket, tags: ticketTags }
        : item))
      setPrivateReview({
        status: 'ready', runId: run.id,
        approvalVersion: run.approval_version,
        sourceSnapshotHash: run.source_snapshot_hash,
      })
    }).catch((reason: unknown) => {
      if (cancelled || controller.signal.aborted || privateReviewLockedRef.current) return
      setPrivateReview({
        status: 'error', runId: run.id,
        message: reason instanceof Error ? reason.message : 'The private review packet could not be opened.',
      })
    })
    return () => { cancelled = true; controller.abort() }
  }, [
    run?.id, run?.case_id, run?.status, run?.approval_version, run?.source_snapshot_hash,
    run?.draft, activeSection, hasRemoteRunnerSession,
    authSnapshot?.workspaceId, authSnapshot?.runnerId, authSnapshot?.memberId,
    reviewDeviceRevision, privateReviewLocked,
  ])

  useEffect(() => {
    if (!hasRemoteRunnerSession || !privateReviewReady) return
    return bindPrivateReviewAutoLock({
      lock: lockPrivateReview,
      documentTarget: document,
      windowTarget: window,
      setTimeoutFn: (callback, delayMs) => window.setTimeout(callback, delayMs),
      clearTimeoutFn: (handle) => window.clearTimeout(handle),
    })
  }, [hasRemoteRunnerSession, privateReviewReady, lockPrivateReview])

  useEffect(() => {
    if (!appReady) return
    if (!run) { setRunAuditEvents([]); setRunAuditError(false); setRunAuditLoading(false); return }
    let cancelled = false
    setRunAuditLoading(true)
    api<RunAuditEvent[]>(`/workflows/${run.id}/events`)
      .then((events) => { if (!cancelled) { setRunAuditEvents(events); setRunAuditError(false); setRunAuditLoading(false) } })
      .catch(() => { if (!cancelled) { setRunAuditEvents([]); setRunAuditError(true); setRunAuditLoading(false) } })
    return () => { cancelled = true }
  }, [run?.id, runAuditRefresh, appReady])

  useEffect(() => {
    if (!appReady) return
    if (!run?.workflow_id) { setExecutionRecord(null); return }
    let cancelled = false
    Promise.all([
      api<ExecutionStep[]>(`/workflows/${encodeURIComponent(run.id)}/execution-steps`),
      api<WorkflowNodeEvent[]>(`/workflows/${encodeURIComponent(run.id)}/node-events`).catch(() => []),
    ])
      .then(([steps, nodeEvents]) => {
        if (!cancelled) setExecutionRecord({ runId: run.id, steps, nodeEvents })
      })
      .catch(() => {
        if (!cancelled) setExecutionRecord({ runId: run.id, steps: [], nodeEvents: [] })
      })
    return () => { cancelled = true }
  }, [run?.id, run?.workflow_id, appReady])

  const filteredCases = useMemo(() => cases.filter((item) =>
    `${item.id} ${item.title} ${item.requester} ${item.tags.join(' ')}`.toLowerCase().includes(query.toLowerCase()),
  ), [cases, query])
  const syntheticPublicationCompleted = Boolean(run && runAuditEvents.some((event) =>
    event.run_id === run.id && event.event_type === 'publish.simulated' && event.outcome === 'simulated',
  ))

  async function refreshMetrics() {
    try { setMetrics(await api<WorkspaceMetrics>('/metrics')) } catch { /* metrics are supplementary */ }
  }

  async function refreshProductSignals() {
    try { setProductSignals(await api<ProductSignal[]>('/product-signals')) } catch { /* signals are supplementary */ }
  }

  async function copyEscalationBrief(signal: ProductSignal) {
    const lines = [
      `Product feedback candidate: ${cleanBriefField(signal.category, 120)}`,
      '',
      `Observed classification: ${signal.cases.length} requests received this inferred triage category.`,
      ...signal.cases.map((item) => `- ${cleanBriefField(item.id, 80)}: ${cleanBriefField(item.title)} (triage confidence ${Math.round(item.confidence * 100)}%)`),
      '',
      'Inference: the requests may concern a related product area; a shared root cause is not verified.',
      'Unknowns: symptom overlap, affected versions, scope, customer impact, and root cause.',
      'Human follow-up: compare the source requests and add verified impact and technical context before escalating.',
    ]
    try {
      await navigator.clipboard.writeText(lines.join('\n'))
      setSignalCopyError('')
      setCopiedSignal(signal.category)
      window.setTimeout(() => setCopiedSignal((current) => current === signal.category ? null : current), 2000)
    } catch {
      setSignalCopyError('Could not copy the brief. Review the source requests and prepare it manually.')
    }
  }

  async function startWorkflow() {
    if (!selected || !canOperate) return
    privateTicketRef.current = null
    setRun(null)
    setPrivateReview({ status: 'idle' })
    setDraft('')
    if (hasRemoteRunnerSession) {
      setCases((items) => items.map((item) => item.id === selected.id
        ? { ...item, body: '', impact: '' }
        : item))
    }
    setError('')
    // Synthetic tickets must go through the canvas test action, which discloses
    // model usage before a live provider can receive synthetic ticket content.
    if (selected.source === 'demo') {
      navigateToSection('workflow')
      return
    }
    try {
      const bundle = await api<{
        published: { definition: { version: number }; content_hash: string }[]
      }>(`/v1/workflows/${encodeURIComponent(activeWorkflowId)}`)
      const latest = bundle.published[0]
      if (!latest) {
        setError(tr('Publish a workflow version before running this ticket.'))
        navigateToSection('workflow')
        return
      }
      await startPublishedWorkflow(activeWorkflowId, latest.definition.version, latest.content_hash)
    } catch (reason) {
      if (reason instanceof Error && reason.message === 'Workflow not found.') {
        setError(tr('Publish a workflow version before running this ticket.'))
        navigateToSection('workflow')
        return
      }
      setError(reason instanceof Error ? tr(reason.message) : tr('Workflow could not start'))
    }
  }

  async function startPublishedWorkflow(workflowId: string, version: number, contentHash: string, mode: 'live' | 'synthetic_test' = 'live') {
    if (!selected || !canOperate) return
    selectedRunIdRef.current = null
    setSelectedRunId(null)
    const runCandidateCount = mode === 'synthetic_test' ? 1 : candidateCount
    privateTicketRef.current = null
    setPrivateReview({ status: 'idle' })
    setDraft('')
    if (hasRemoteRunnerSession) {
      setCases((items) => items.map((item) => item.id === selected.id
        ? { ...item, body: '', impact: '' }
        : item))
    }
    const idempotency = ensurePublishedRunIdempotency(
      publishedRunIdempotencyKey.current,
      {
        caseId: selected.id,
        workflowId,
        workflowVersion: version,
        workflowContentHash: contentHash,
        executionMode: mode,
        candidateCount: runCandidateCount,
        includeModelCouncil: mode === 'live' && councilEnabled,
      },
      () => crypto.randomUUID(),
    )
    publishedRunIdempotencyKey.current = idempotency
    savePublishedRunIdempotency(publishedRunStorage(), idempotency)
    setRunning(true); setError('')
    try {
      const result = await api<Run>(`/v1/workflows/${encodeURIComponent(workflowId)}/runs`, {
        method: 'POST',
        body: JSON.stringify({
          case_id: selected.id,
          workflow_version: version,
          workflow_content_hash: contentHash,
          execution_mode: mode,
          idempotency_key: idempotency.key,
          candidate_count: runCandidateCount,
          include_model_council: mode === 'live' && councilEnabled,
        }),
      })
      if (publishedRunIdempotencyKey.current?.key === idempotency.key) {
        publishedRunIdempotencyKey.current = null
        clearPublishedRunIdempotency(publishedRunStorage())
      }
      setRun(result); setDraft(result.draft); navigateToSection('inbox')
      setRunAuditRefresh((value) => value + 1)
      void loadRunHistory()
      void refreshMetrics()
      void refreshProductSignals()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Published workflow could not start')) }
    finally { setRunning(false) }
  }

  async function submitDecision(decision: 'approve' | 'edit' | 'reject') {
    if (!run || run.case_id !== selectedId || !canApprove) return
    if (!privateReviewReady) return
    setDecisionBusy(true); setError('')
    try {
      const updated = await api<Run>(`/workflows/${run.id}/decision`, {
        method: 'POST', body: JSON.stringify({ decision, expected_version: run.approval_version, edited_draft: decision === 'edit' ? draft : null }),
      })
      setRun(updated)
      setRunAuditRefresh((value) => value + 1)
      void loadRunHistory()
      if (decision === 'edit') setDraft(updated.draft)
      void refreshMetrics()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Decision could not be saved')) }
    finally { setDecisionBusy(false) }
  }

  async function submitIntake(event: React.FormEvent) {
    if (!canOperate) return
    event.preventDefault(); setError('')
    try {
      const created = await api<SupportCase>('/cases', { method: 'POST', body: JSON.stringify(intake) })
      setCases((current) => [...current, created]); selectCase(created.id); setShowIntake(false)
      void refreshMetrics()
      setIntake({ title: '', requester: '', body: '', impact: 'Unknown impact' })
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Case could not be added')) }
  }

  async function syncJiraQueue() {
    if (!canOperate) return
    setSyncing(true); setError('')
    try {
      await api<SupportCase[]>('/itsm/sync', { method: 'POST' })
      await loadCasePage({ search: query })
      setLastQueueSync(new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))
      void refreshMetrics()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Jira queue could not be read')) }
    finally { setSyncing(false) }
  }

  async function syncServiceNowQueue() {
    if (!canOperate) return
    setSyncing(true); setError('')
    try {
      await api<SupportCase[]>('/servicenow/sync', { method: 'POST' })
      await loadCasePage({ search: query })
      setLastQueueSync(new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))
      void refreshMetrics()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('ServiceNow incidents could not be read')) }
    finally { setSyncing(false) }
  }

  async function refreshSetupStatus() {
    try {
      const [state, modelState] = await Promise.all([api<Integrations>('/integrations/status'), api<Health>('/health')])
      await Promise.all([
        state.jira_configured ? api<SupportCase[]>('/itsm/sync', { method: 'POST' }) : Promise.resolve([]),
        state.servicenow_configured ? api<SupportCase[]>('/servicenow/sync', { method: 'POST' }) : Promise.resolve([]),
      ])
      setIntegrations(state)
      setHealth(modelState)
      setSetupRevision((revision) => revision + 1)
      await loadCasePage({ search: query })
      setLastQueueSync(state.jira_configured || state.servicenow_configured
        ? new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
        : state.jira_monitor.last_poll_at ? new Date(state.jira_monitor.last_poll_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : null)
      void refreshMetrics()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Workspace status could not be refreshed')) }
  }

  useEffect(() => {
    if (!appReady) return
    if (!integrations?.jira_configured && !integrations?.servicenow_configured) return
    async function refreshMonitorState() {
      try {
        const [state, metricState, signals] = await Promise.all([api<Integrations>('/integrations/status'), api<WorkspaceMetrics>('/metrics'), api<ProductSignal[]>('/product-signals')])
        await loadCasePage({ search: query })
        await loadRunHistory()
        setIntegrations(state)
        setMetrics(metricState)
        setProductSignals(signals)
        setLastQueueSync(state.jira_monitor.last_poll_at ? new Date(state.jira_monitor.last_poll_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : null)
      } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Jira monitor status could not be read')) }
    }
    const interval = window.setInterval(() => { void refreshMonitorState() }, 15_000)
    return () => window.clearInterval(interval)
  }, [integrations?.jira_configured, integrations?.servicenow_configured, appReady, query])

  async function publishTicketReply() {
    if (!run || run.case_id !== selectedId || !canApprove || !privateReviewReady) return
    setDecisionBusy(true); setError('')
    try {
      const result = await api<{ published: boolean; comment_id: string | null }>(`/workflows/${run.id}/publish-ticket-reply`, { method: 'POST' })
      setRun({ ...run, ticket_comment_published: true, ticket_comment_id: result.comment_id, ticket_comment_outcome: 'published' })
      setRunAuditRefresh((value) => value + 1)
      void loadRunHistory()
      void refreshMetrics()
    } catch (reason) {
      setError(reason instanceof Error ? tr(reason.message) : tr('Reply could not be published'))
      try {
        const refreshed = await api<Run>(`/workflows/latest/${encodeURIComponent(run.case_id)}`)
        if (refreshed.id === run.id) {
          setRun(refreshed)
          if (refreshed.ticket_comment_outcome === 'failed') setError('')
        }
      } catch { /* Keep the original publication error visible. */ }
    }
    finally { setRunAuditRefresh((value) => value + 1); setDecisionBusy(false) }
  }

  async function simulateDemoPublication() {
    if (!run || run.case_id !== selectedId || !canApprove || !privateReviewReady || run.execution_mode !== 'synthetic_test' || syntheticPublicationCompleted) return
    setDecisionBusy(true); setError('')
    try {
      await api<{ simulated: boolean; external_write: false; event_id: string }>(
        `/workflows/${run.id}/simulate-publication`, { method: 'POST' },
      )
      setRunAuditRefresh((value) => value + 1)
      void loadRunHistory()
    } catch (reason) {
      setError(reason instanceof Error ? tr(reason.message) : tr('Demo publication could not be recorded'))
    } finally {
      setRunAuditRefresh((value) => value + 1)
      setDecisionBusy(false)
    }
  }

  async function reconcileTicketReply() {
    if (!run || run.case_id !== selectedId || !canApprove || !privateReviewReady || !reconcileConfirmed || !reconcileCommentId.trim()) return
    setDecisionBusy(true); setError('')
    try {
      const result = await api<{ published: boolean; comment_id: string; reconciled: boolean }>(
        `/workflows/${run.id}/reconcile-ticket-reply`,
        {
          method: 'POST',
          body: JSON.stringify({ comment_id: reconcileCommentId.trim(), confirmed_published: true }),
        },
      )
      setRun({ ...run, ticket_comment_published: true, ticket_comment_id: result.comment_id, ticket_comment_outcome: 'published' })
      setReconcileCommentId('')
      setReconcileConfirmed(false)
      setRunAuditRefresh((value) => value + 1)
      void loadRunHistory()
      void refreshMetrics()
    } catch (reason) { setError(reason instanceof Error ? tr(reason.message) : tr('Publication reconciliation could not be saved')) }
    finally { setRunAuditRefresh((value) => value + 1); setDecisionBusy(false) }
  }

  if (runnerAuth.status === 'loading') {
    return <main className="runner-auth-shell" lang={locale}><div className="runner-auth-card"><span className="runner-auth-mark">S</span><p>{locale === 'fr' ? 'Vérification de la connexion sécurisée…' : 'Checking secure workspace connection…'}</p></div></main>
  }
  if (runnerAuth.snapshot.error || (runnerAuth.snapshot.enabled && !runnerAuth.snapshot.authenticated)) {
    const authError = authActionError || runnerAuth.snapshot.error
    return <main className="runner-auth-shell" lang={locale}>
      <section className="runner-auth-card">
        <span className="runner-auth-mark">S</span>
        <div className="runner-auth-eyebrow">SUPPORT WORKFLOW STUDIO</div>
        <h1>{locale === 'fr' ? 'Connectez votre espace de support' : 'Connect your support workspace'}</h1>
        <p>{locale === 'fr' ? 'Utilisez l’identité de votre organisation. Vos demandes restent sur le runner configuré.' : 'Sign in with your organization identity. Requests stay with the configured support runner.'}</p>
        <div className="runner-auth-boundary">
          <ShieldCheck size={17} />
          <span>{locale === 'fr' ? 'L’accès au runner est limité à votre espace et à votre rôle.' : 'Runner access is scoped to your workspace and assigned role.'}</span>
        </div>
        {authError && <p className="runner-auth-error" role="alert">{tr(authError)}</p>}
        {runnerAuth.snapshot.error
          ? <><button className="runner-auth-submit" onClick={() => window.location.reload()}>{locale === 'fr' ? 'Réessayer' : 'Retry connection'}</button>{runnerAuth.snapshot.canSwitchAccount && <button className="runner-auth-submit secondary" onClick={() => clearRunnerWorkspace(runnerAuth.snapshot.error)}>{locale === 'fr' ? 'Changer de compte' : 'Switch account'}</button>}</>
          : <button className="runner-auth-submit" onClick={() => {
            setAuthActionError('')
            void signInToRunner().catch((error: unknown) => setAuthActionError(error instanceof Error ? error.message : 'Sign-in could not be started.'))
          }}>{locale === 'fr' ? 'Continuer avec mon organisation' : 'Continue with your organization'}</button>}
        <div className="runner-auth-footer">
          <button onClick={() => { const next = locale === 'fr' ? 'en' : 'fr'; setLocale(next) }}>{locale === 'fr' ? 'English' : 'Français'}</button>
          <span>{locale === 'fr' ? 'Connexion OIDC sécurisée · PKCE' : 'Secure OIDC sign-in · PKCE'}</span>
        </div>
      </section>
    </main>
  }

  return (
    <div className="app-shell" lang={locale}>
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark"><Waypoints size={19} /></div><div><strong>Support Workflow</strong><span>Studio</span></div></div>
        <div className="workspace-switch" title={runnerAuth.snapshot.workspaceName || (integrations?.jira_configured ? 'Support workspace' : 'Local lab')}><span className="workspace-avatar">{(runnerAuth.snapshot.workspaceName || (integrations?.jira_configured ? 'Jira' : 'Local')).slice(0, 1).toUpperCase()}</span><span><b>{runnerAuth.snapshot.workspaceName || tr(integrations?.jira_configured ? 'Support workspace' : 'Local lab')}</b><small>{integrations?.jira_configured ? 'Jira Service Management' : runnerAuth.snapshot.enabled ? (locale === 'fr' ? 'Runner connecté' : 'Connected runner') : tr('Synthetic workspace')}</small></span></div>
        <div className="nav-section-label">{tr('WORKSPACE')}</div>
        <nav className="side-nav">
          <a className={`nav-item ${activeSection === 'workflow' ? 'active' : ''}`} href="#workflow-studio" title={tr('Workflows')} onClick={() => navigateToSection('workflow')} aria-current={activeSection === 'workflow' ? 'page' : undefined}><Layers3 size={17} /> {tr('Workflows')}</a>
          <a className={`nav-item ${activeSection === 'inbox' ? 'active' : ''}`} href="#workbench" title={tr('Inbox')} onClick={() => navigateToSection('inbox')} aria-current={activeSection === 'inbox' ? 'page' : undefined}><Inbox size={17} /> {tr('Inbox')} <span className="nav-count">{metrics?.open_cases ?? '—'}</span></a>
          <a className={`nav-item ${activeSection === 'signals' ? 'active' : ''}`} href="#product-signals" title={tr('Product signals')} onClick={() => navigateToSection('signals')} aria-current={activeSection === 'signals' ? 'page' : undefined}><Activity size={17} /> {tr('Product signals')}</a>
          {runnerAuth.snapshot.enabled && runnerAuth.snapshot.authenticated && <button className="nav-item setup-nav-item" type="button" title={tr('Trusted devices')} onClick={() => setShowReviewDevices(true)}><KeyRound size={17} /> {tr('Trusted devices')}</button>}
          <button className="nav-item setup-nav-item" type="button" title={!canManageConnections ? (locale === 'fr' ? 'Seuls les Owners et Admins peuvent gérer les connexions.' : 'Only Owners and Admins can manage connections.') : tr('Workspace setup')} aria-label={tr('Open workspace setup')} onClick={() => { setReturnToSetupAfterWorkflow(false); setSetupInitialStep(0); setShowSetup(true) }} disabled={!canManageConnections}><Settings2 size={17} /> {tr('Setup')}</button>
        </nav>
        <div className="sidebar-bottom">
          <div className="safety-note"><div><ShieldCheck size={16} /> {tr('Human review required')}</div><p>{tr('Every response stays a draft until a person reviews it.')}</p></div>
          <div className="user-profile"><div className="profile-avatar"><UserRound size={16} /></div><div><b>{runnerAuth.snapshot.email || (locale === 'fr' ? 'Utilisateur local' : 'Local user')}</b><small>{roleLabel}</small></div><MoreHorizontal size={18} /></div>
        </div>
      </aside>

      <main className="main-area">
        {activeSection !== 'workflow' && <header className="topbar">
          <div className="breadcrumbs"><span>{tr('Workspace')}</span><span className="crumb-slash">/</span><b>{activeSection === 'signals' ? tr('Product signals') : tr('Support inbox')}</b></div>
          <div className="topbar-right">{integrations?.private_local_mode && <span className="provider-pill live"><span className="status-dot" />{tr('PRIVATE LOCAL MODE')}</span>}<span className={`provider-pill ${health?.provider_mode === 'live' ? 'live' : ''}`}><span className="status-dot" />{health?.provider_mode === 'live' ? `${health.provider} · ${health.model}` : tr('Demo mode')}</span>{integrations?.jira_configured && <><span className={`provider-pill ${integrations.jira_monitor.enabled ? 'live' : ''}`}><span className="status-dot" />{integrations.jira_monitor.enabled ? `${tr('Jira monitor')} · ${integrations.jira_monitor.auto_triage_enabled ? tr('auto-triage on') : tr('review to triage')}` : tr('Jira monitor starting')}</span><span className={`provider-pill ${integrations.knowledge.configured && integrations.knowledge.available ? 'live' : ''}`}><span className="status-dot" />{integrations.knowledge.configured && integrations.knowledge.available ? integrations.knowledge.mode === 'confluence' ? tr('Confluence knowledge ready') : `${integrations.knowledge.source_count} ${tr('local KB sources')}` : tr('Knowledge setup required')}</span></>}<button className="language-switch" type="button" onClick={() => setLocale((current) => current === 'en' ? 'fr' : 'en')} aria-label={locale === 'en' ? 'Switch language to French' : 'Changer la langue en anglais'} title={locale === 'en' ? 'Change language' : 'Changer de langue'}><Languages size={15} /><span>{locale.toUpperCase()}</span></button><button className="icon-button" title={tr('Help')} aria-label={tr('Help')}><CircleHelp size={18} /></button><div className="top-avatar">SR</div></div>
        </header>}

        {activeSection === 'workflow' && <div id="workflow-studio" className="workflow-studio-page"><WorkflowBuilder locale={locale} onLocaleChange={setLocale} activeWorkflowId={activeWorkflowId} onWorkflowSelect={setActiveWorkflowId} onOpenConnections={() => canManageConnections && setShowSetup(true)} onReturnToSetup={returnToSetupAfterWorkflow ? () => { setReturnToSetupAfterWorkflow(false); setSetupInitialStep(5); setShowSetup(true) } : undefined} onRunPublishedWorkflow={startPublishedWorkflow} onOpenRuns={() => navigateToSection('inbox')} canEditWorkflow={canEditWorkflow} canManageConnections={canManageConnections} selectedTicketSource={selected?.source} sampleRunCallLimits={health ? { perRun: health.max_model_calls_per_run, perDay: health.max_model_calls_per_day } : undefined} sampleRunUsage={health?.workspace_model_usage} externalConsentMissing={Boolean(health?.external_ticket_inference_required && integrations?.external_ticket_inference_allowed !== true)} canRunPublishedWorkflow={Boolean(canOperate && selected && (integrations?.jira_configured || integrations?.servicenow_configured) && integrations.knowledge.available && health && (health.provider_mode === 'demo' || health.credentials_configured) && (!health.external_ticket_inference_required || integrations?.external_ticket_inference_allowed === true))} canRunSyntheticWorkflow={Boolean(canOperate && selected?.source === 'demo' && health && (health.provider_mode === 'demo' || health.credentials_configured) && (health.provider_mode === 'demo' || (health.workspace_model_usage.available && health.workspace_model_usage.remaining > 0)) && (!health.external_ticket_inference_required || integrations?.external_ticket_inference_allowed === true))} runningPublishedWorkflow={running} executionError={error} connectionsRevision={setupRevision} /></div>}

        <div className="content-wrap" style={activeSection === 'workflow' ? { display: 'none' } : undefined}>
          <section className="page-heading">
            <div>{activeSection === 'inbox' && <p className="eyebrow">{tr('SUPPORT AUTOMATION WORKFLOW')}</p>}<h1>{activeSection === 'signals' ? tr('Product signals') : tr('Inbox')}</h1><p className="page-subtitle">{activeSection === 'signals' ? tr('Repeated inferred categories · human review required') : tr('Turn incoming requests into careful, evidence-backed support.')}</p></div>
            <div className="heading-actions" style={activeSection === 'signals' ? { display: 'none' } : undefined}>{integrations?.jira_configured && <button className="sync-button" onClick={syncJiraQueue} disabled={!canOperate || syncing}>{syncing ? <span className="spinner dark" /> : <CloudDownload size={15} />}{syncing ? tr('Syncing') : tr('Sync Jira queue')}</button>}{integrations?.servicenow_configured && <button className="sync-button" onClick={syncServiceNowQueue} disabled={!canOperate || syncing}>{syncing ? <span className="spinner dark" /> : <CloudDownload size={15} />}{syncing ? tr('Syncing') : tr('Sync ServiceNow')}</button>}<button className="primary-button" onClick={() => setShowIntake(true)} disabled={!canOperate}><Plus size={16} /> {tr('Add lab request')}</button></div>
          </section>

          {activeSection === 'inbox' && integrations?.private_local_mode && <div className="safety-note private-mode-note"><b>{tr('Private local mode is active.')}</b><span>{tr('Inference requires Ollama on loopback. Jira synchronization, public replies, external providers, and model councils are disabled. Add only reviewed, minimized case summaries through local intake.')}</span></div>}

          {activeSection === 'inbox' && <section className="metrics-row" aria-label={tr('Workspace overview')}>
            <div className="metric-card"><span className="metric-icon moss"><Inbox size={17} /></span><div><small>{tr('Open requests')}</small><b>{metrics?.open_cases ?? '—'}</b></div><span className="metric-caption">{metrics ? `${metrics.total_cases} ${tr('tickets saved locally')}` : tr('Loading workspace metrics')}</span></div>
            <div className="metric-card"><span className="metric-icon blue"><Sparkles size={17} /></span><div><small>{tr('Triage workflows')}</small><b>{metrics?.workflow_runs ?? '—'}</b></div><span className="metric-caption">{metrics ? `${metrics.live_model_calls} ${tr('provider request attempts')} · ${metrics.live_model_input_tokens.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} ${tr('input tokens')} / ${metrics.live_model_output_tokens.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} ${tr('output tokens')}${metrics.live_model_usage_unreported_attempts ? ` · ${metrics.live_model_usage_unreported_attempts} ${tr('usage unreported')}` : ''}` : tr('Loading workflow metrics')}</span></div>
            <div className="metric-card"><span className="metric-icon rose"><Clock3 size={17} /></span><div><small>{tr('Median triage time')}</small><b>{metrics?.median_triage_seconds == null ? '—' : `${metrics.median_triage_seconds}s`}</b></div><span className="metric-caption">{tr('Draft generation; not customer response time')}</span></div>
            <div className="metric-card"><span className="metric-icon cream"><CheckCheck size={17} /></span><div><small>{tr('Drafts passing gate')}</small><b>{metrics ? `${metrics.drafts_passing_gate}/${metrics.workflow_runs}` : '—'}</b></div><span className="metric-caption">≥9/10 · {metrics?.public_replies_published ?? 0} {tr('public replies sent')}</span></div>
            <div className="metric-card"><span className="metric-icon blue"><MessageSquareText size={17} /></span><div><small>{tr('Reviewer decisions')}</small><b>{metrics ? `${metrics.reviewer_approved_runs} / ${metrics.reviewer_edited_runs} / ${metrics.reviewer_rejected_runs}` : '—'}</b></div><span className="metric-caption">{tr('Approved / edited / rejected · session runs')}</span></div>
          </section>}

          {activeSection === 'signals' && <section className="signals-panel panel" id="product-signals" aria-labelledby="product-signals-title">
            <div className="panel-heading"><div><h2 id="product-signals-title">{tr('Emerging product signals')}</h2><span className="muted-count">{productSignals.length}</span></div><span className="signals-note">{tr('Repeated inferred categories · human review required')}</span></div>
            {signalCopyError && <p className="signal-copy-error" role="alert">{tr(signalCopyError)}</p>}
            {productSignals.length === 0 ? <p className="signals-empty">{tr('No repeated triage categories yet. Signals appear after at least two requests have a completed workflow in the same inferred category.')}</p> : <div className="signal-list">{productSignals.map((signal) => <article className="signal-card" key={signal.category}><div className="signal-card-head"><b>{signal.category}</b><span>{signal.cases.length} {tr('requests')}</span></div><p>{tr('This is a shared model classification, not a verified common cause.')}</p><div className="signal-cases">{signal.cases.map((item) => <button key={item.id} className="signal-case" onClick={() => void openSignalCase(item.id)}><span>{item.id}</span><b>{item.title}</b><small>{Math.round(item.confidence * 100)}% {locale === 'fr' ? 'confiance déduite' : 'inferred confidence'}</small></button>)}</div><button className="signal-copy-button" onClick={() => void copyEscalationBrief(signal)}><Copy size={13} />{copiedSignal === signal.category ? tr('Copied brief') : tr('Copy escalation brief')}<span className="sr-only" role="status" aria-live="polite">{copiedSignal === signal.category ? tr('Escalation brief copied to clipboard.') : ''}</span></button><small className="signal-copy-note">{tr('Includes ticket keys and titles; review before sharing.')}</small></article>)}</div>}
          </section>}

          {activeSection === 'inbox' && <div className="workbench" id="workbench">
            <section className="queue-panel panel">
              <div className="panel-heading"><div><h2>{tr('Requests')}</h2><span className="muted-count">{filteredCases.length}</span></div><button className="icon-button subtle" aria-label={tr('Queue options')}><MoreHorizontal size={18} /></button></div>
              <label className="search-box"><Search size={15} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={tr('Search requests')} /></label>
              <div className="queue-filter"><span>{tr('All requests')} <ChevronDown size={13} /></span><span>{tr('Sorted by ticket ID')}</span></div>
              <div className="case-list">
                {filteredCases.map((item) => (
                  <button key={item.id} className={`case-row ${selectedId === item.id ? 'selected' : ''}`} onClick={() => selectCase(item.id)}>
                    <div className="case-row-top"><span className="case-id">{item.id}</span><span className={`priority ${priorityColor(item.priority)}`}>{item.priority}</span></div>
                    <strong>{item.title}</strong><p>{item.requester} <span>·</span> {item.channel}</p>
                    <div className="case-row-bottom"><span className="case-category">{item.source === 'jira-service-management' ? 'Jira Cloud' : item.category}</span><span className={`case-status ${item.status === 'Escalated' || item.tags.some((tag) => tag.startsWith('studio-triage-')) ? 'escalated' : ''}`}>{item.tags.includes('studio-triage-paused-knowledge') ? tr('Knowledge required') : item.tags.includes('studio-triage-paused-consent') ? tr('Consent required') : item.tags.includes('studio-triage-retry-pending') ? tr('Retry pending') : item.tags.includes('studio-triage-failed') ? tr('Auto-triage failed') : item.status}</span></div>
                  </button>
                ))}
                {filteredCases.length === 0 && <div className="empty-queue">{tr('No requests match this search.')}</div>}
                {casePageLoading && <div className="empty-queue" role="status">{tr(cases.length ? 'Loading more requests' : 'Loading requests')}</div>}
              </div>
              {caseHasMore && <div className="queue-footer"><button className="quiet-button" type="button" onClick={() => void loadCasePage({ append: true, cursor: caseCursor, search: query })} disabled={casePageLoading}>{tr(casePageLoading ? 'Loading more requests' : 'Load more requests')}</button></div>}
              <section className="run-history" aria-label={tr('Workflow history')}>
                <div className="panel-heading"><div><h2>{tr('Workflow history')}</h2><span className="muted-count">{runHistory.length}</span></div></div>
                <label className="search-box run-history-filter"><Search size={14} /><input value={runHistoryCaseFilter} maxLength={128} onChange={(event) => { setRunHistoryCaseFilter(event.target.value); setRunHistory([]); setRunHistoryCursor(null) }} placeholder={tr('Filter history by ticket ID')} aria-label={tr('Filter history by ticket ID')} /></label>
                <div className="case-list run-history-list">
                  {runHistory.map((item) => (
                    <button key={item.id} className={`case-row run-history-row ${selectedRunId === item.id ? 'selected' : ''}`} onClick={() => void openHistoricalRun(item)}>
                      <div className="case-row-top"><span className="case-id">{item.case_id}</span><span className={`case-status ${item.status === 'awaiting_human' ? 'escalated' : ''}`}>{tr(item.status)}</span></div>
                      <strong>{tr(item.human_decision || item.status)}</strong>
                      <p><time dateTime={item.started_at}>{new Date(item.started_at).toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US', { dateStyle: 'medium', timeStyle: 'short' })}</time></p>
                    </button>
                  ))}
                  {runHistoryLoading && <div className="empty-queue" role="status">{tr(runHistory.length ? 'Loading more runs' : 'Loading workflow history')}</div>}
                  {runHistoryError && <div className="empty-queue" role="alert">{tr('Workflow history could not be loaded.')} <button className="quiet-button" type="button" onClick={() => void loadRunHistory(runHistoryCursor ? { append: true, cursor: runHistoryCursor } : {})}>{tr('Retry')}</button></div>}
                  {!runHistoryLoading && !runHistoryError && runHistory.length === 0 && <div className="empty-queue">{tr('No workflow runs yet.')}</div>}
                </div>
                {runHistoryCursor && <div className="queue-footer"><button className="quiet-button" type="button" onClick={() => void loadRunHistory({ append: true, cursor: runHistoryCursor })} disabled={runHistoryLoading}>{tr(runHistoryLoading ? 'Loading more runs' : 'Load more runs')}</button></div>}
              </section>
              {integrations?.jira_monitor.last_error && <div className="error-banner"><X size={15} />{tr(integrations.jira_monitor.last_error)}</div>}
              {integrations?.jira_monitor.page_cap_reached && <div className="error-banner"><X size={15} />{tr('This scan reached 200 queue items. Split high-volume work into narrower Jira queues.')}</div>}
              {integrations && integrations.jira_monitor.retry_pending_count > 0 && <div className="queue-footer"><span>{integrations.jira_monitor.retry_pending_count} {tr('ticket(s) pending review-only auto-triage')}</span></div>}
              {integrations && integrations.jira_monitor.auto_triage_deferred > 0 && <div className="error-banner"><X size={15} />{integrations.jira_monitor.auto_triage_deferred} {tr('ticket(s) deferred by the per-poll cap.')}</div>}
              <div className="queue-footer"><span><span className="tiny-green-dot" />{integrations?.jira_configured ? `${locale === 'fr' ? 'Vérification serveur toutes les' : 'Server checks every'} ${integrations.jira_monitor.interval_seconds}s${lastQueueSync ? ` · ${locale === 'fr' ? 'mise à jour' : 'updated'} ${lastQueueSync}` : ''}` : tr('Local fixtures only')}</span><span>{tr('Showing')} {cases.length} / {metrics?.total_cases ?? cases.length}</span></div>
            </section>

            <section className="detail-panel panel">
              {!selected ? <div className="empty-detail">{tr('Choose a request from the queue.')}</div> : <>
                <div className="ticket-header"><div><div className="ticket-meta"><span>{selected.id}</span><span>·</span><span>{selected.channel}</span><span>·</span><span>{selected.created_at.slice(11, 16) || '09:20'}</span></div><h2>{selected.title}</h2><div className="requester-line"><div className="requester-avatar">{selected.requester.split(' ').map((part) => part[0]).join('').slice(0, 2)}</div><span><b>{selected.requester}</b><small>{selected.source === 'jira-service-management' ? tr('Jira requester') : tr('Requester · Synthetic profile')}</small></span><button className="icon-button subtle"><MoreHorizontal size={18} /></button></div></div>
                  <div className="ticket-actions"><span className={`priority ${priorityColor(selected.priority)}`}>{selected.priority}</span><button className="quiet-button">{selected.status}<ChevronDown size={14} /></button></div>
                </div>

                <div className="ticket-body"><div className="section-label"><MessageSquareText size={15} /> {tr('REQUEST DETAILS')}</div><p>{selected.body || (hasRemoteRunnerSession ? (locale === 'fr' ? 'Le contenu sera déchiffré dans le panneau de revue.' : 'Content is decrypted in the review panel.') : '')}</p><div className="impact-strip"><span>{tr('Reported impact')}</span><b>{selected.impact || (hasRemoteRunnerSession ? '—' : '')}</b></div><div className="tag-row">{selected.tags.map((tag) => <span className="tag" key={tag}>{tag}</span>)}</div></div>

                <div className="workflow-card">
                  <div className="workflow-card-head"><div><div className="section-label"><Sparkles size={15} /> {tr('WORKFLOW STUDIO')}</div><h3>{tr('Support response workflow')}</h3><p>{tr('Specialist agents prepare a draft; a person makes the call.')}</p></div><div className="workflow-controls"><label className="candidate-select"><span>{tr('Best of')}</span><select value={candidateCount} onChange={(event) => setCandidateCount(Number(event.target.value))} disabled={!canOperate}><option value={1}>{tr('1 candidate')}</option><option value={2}>{tr('2 candidates')}</option><option value={3}>{tr('3 candidates')}</option></select></label><label className="council-toggle"><input type="checkbox" checked={councilEnabled} onChange={(event) => setCouncilEnabled(event.target.checked)} disabled={!canOperate} /><span>{tr('Model council')}</span></label><button className="run-button" onClick={startWorkflow} disabled={!canOperate || running || !externalTicketKnowledgeReady}>{running ? <span className="spinner" /> : <Play size={14} fill="currentColor" />}{running ? tr('Running') : tr('Run workflow')}</button></div></div>

                  {['jira-service-management', 'servicenow'].includes(selected.source) && !externalTicketKnowledgeReady && <div className="error-banner"><X size={15} />{tr('External ticket triage is paused until an approved knowledge source is available.')} {integrations?.knowledge.message || ''}</div>}

                  {error && <div className="error-banner"><X size={15} />{tr(error)}</div>}
                  {hasRemoteRunnerSession && run && ['awaiting_human', 'approved', 'edited'].includes(run.status) && <div className={`setup-notice ${privateReview.status === 'error' ? 'error-banner' : ''}`} role="status"><LockKeyhole size={15} />{privateReviewReady
                    ? <>{tr('Private review is open on this device. It locks when you hide this tab or stay inactive for 5 minutes.')} <button className="quiet-button" type="button" onClick={lockPrivateReview}>{tr('Lock private review')}</button></>
                    : privateReviewLocked
                      ? <>{tr('Private review is locked. Ticket details and the draft were cleared from this device.')} <button className="quiet-button" type="button" onClick={() => { privateReviewLockedRef.current = false; setPrivateReviewLocked(false) }}>{tr('Open encrypted review on this device')}</button></>
                      : privateReview.status === 'loading'
                        ? (locale === 'fr' ? 'Ouverture de la revue chiffrée sur cet appareil…' : 'Opening the encrypted review on this device…')
                        : privateReview.status === 'error'
                          ? <>{privateReview.message} <button className="quiet-button" type="button" onClick={() => setShowReviewDevices(true)}>{locale === 'fr' ? 'Gérer les appareils de confiance' : 'Manage trusted devices'}</button></>
                          : (locale === 'fr' ? 'Le contenu du ticket et le brouillon restent masqués jusqu’à l’ouverture de la revue chiffrée.' : 'Ticket content and draft stay hidden until the encrypted review is opened.')}</div>}

                  {!run && !running && <div className="workflow-empty"><div className="empty-orbit"><Sparkles size={19} /></div><div><b>{tr('Ready to triage this request')}</b><p>{tr('Run the workflow to classify, retrieve guidance, draft a reply, and open a human review.')}</p></div><div className="empty-stats"><span><b>9+</b> {tr('stages')}</span><span><b>3 + 3</b> {tr('work and review lanes')}</span></div></div>}
                  {running && <div className="running-state"><span className="spinner dark" /><div><b>{tr('Preparing a reviewable response')}</b><p>{tr('Independent roles are working through bounded steps.')}</p></div></div>}

                  {run && run.case_id === selectedId && (!hasRemoteRunnerSession || privateReviewReady) && <>
                    {run.execution_mode === 'synthetic_test' && <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {tr(run.provider_mode === 'demo' ? 'Synthetic workflow test: bundled ticket and knowledge; no external model or connector calls, and no external write.' : 'Synthetic workflow test: only fictional ticket data and bundled knowledge were sent to the selected model. No ITSM or remote knowledge source was contacted, and no external write is possible.')}</div>}
                    <div className="run-summary"><div className="run-state"><span className={`run-state-dot ${run.status === 'awaiting_human' ? 'waiting' : 'done'}`} />{run.status === 'awaiting_human' ? tr('Awaiting your review') : run.status === 'approved' ? tr('Approved') : run.status === 'edited' ? tr('Edited') : run.human_decision}</div><div className="run-meta"><span><Clock3 size={13} /> {(run.elapsed_ms / 1000).toFixed(1)}s</span><span><Layers3 size={13} /> {run.candidate_count} {tr(run.candidate_count === 1 ? 'candidate' : 'candidates')} · {run.revision_count} {tr(run.revision_count === 1 ? 'revision' : 'revisions')}</span><span>{run.model_calls} {tr('provider request attempts')}</span>{run.provider_mode === 'live' && <span>{run.model_input_tokens.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} {tr('input tokens')} / {run.model_output_tokens.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} {tr('output tokens')}{run.model_usage_unreported_attempts > 0 ? ` · ${run.model_usage_unreported_attempts} ${tr('usage unreported')}` : ''}</span>}<span className={`mode-chip ${run.provider_mode}`}>{run.provider_mode === 'demo' ? tr('SIMULATED') : run.model_name}</span></div></div>

                    <RunWorkflowMap
                      locale={locale}
                      providerMode={run.provider_mode}
                      stages={run.stages}
                      planReviews={run.plan_reviews}
                      workLanes={run.work_lanes}
                      reviewers={run.reviewer_findings}
                      status={run.status}
                      ticketPublished={run.ticket_comment_published}
                      syntheticTest={run.execution_mode === 'synthetic_test'}
                      publicationSimulated={syntheticPublicationCompleted}
                      publishAvailable={selected.source === 'jira-service-management' && Boolean(integrations?.jira_configured)}
                    />

                    {selected.source === 'jira-service-management' && run.evidence.length === 0 && <div className="error-banner"><X size={15} />{tr('No approved knowledge source matched this request. The quality gate prevents publishing this draft.')}</div>}

                    <section className="investigation-panel" aria-labelledby="investigation-title">
                      <div className="section-label" id="investigation-title">{tr('PARALLEL INVESTIGATION · UNVERIFIED LEADS')}</div>
                      <div className="investigation-grid">{run.work_lanes.map((lane) => <article className="investigation-lane" key={lane.lane}><b>{lane.lane}</b><small>{lane.scope}</small><p>{lane.finding}</p>{lane.evidence_ids.length > 0 && <div className="investigation-evidence">{tr('Evidence to check:')} {lane.evidence_ids.join(', ')}</div>}{lane.unknowns.length > 0 && <div className="investigation-unknown">{tr('Unknown:')} {lane.unknowns.join(' · ')}</div>}</article>)}</div>
                    </section>

                    {run.plan_reviews?.length > 0 && <section className="plan-review-panel" aria-labelledby="plan-review-title">
                      <div className="plan-review-heading"><div><h4 id="plan-review-title">{tr('Architect → critic → revise')}</h4><p>{run.provider_mode === 'live' ? tr('Fresh-context critic · bounded revisions · deterministic 9/10 gate') : tr('Simulated rounds · no model calls')}</p></div><span className={run.plan_reviews[run.plan_reviews.length - 1].verdict === 'pass' ? 'plan-gate-pass' : 'plan-gate-stop'}>{run.plan_reviews[run.plan_reviews.length - 1].score.toFixed(1)} / 10</span></div>
                      {run.plan_reviews.map((review) => <article className={`plan-review-round ${review.verdict}`} key={review.round}>
                        <div className="plan-round-heading"><b>{review.origin === 'deterministic_fallback' ? `${tr('Safe fallback · Round')} ${review.round}` : `${tr('Round')} ${review.round}`}</b><span>{tr('Critic')} {review.critic_score.toFixed(1)} · {tr('gate')} {review.score.toFixed(1)}</span><strong>{tr(review.verdict === 'pass' ? 'Passed' : review.verdict === 'revise' ? 'Revising' : 'Stopped')}</strong></div>
                        <ol>{review.plan.map((step, index) => <li key={`${review.round}-${index}`}>{step}</li>)}</ol>
                        {(review.findings.length > 0 || review.missing_checks.length > 0 || review.deterministic_findings.length > 0) && <ul className="plan-review-findings">{review.findings.map((item, index) => <li key={`f-${review.round}-${index}`}>{item}</li>)}{review.missing_checks.map((item, index) => <li key={`m-${review.round}-${index}`}>{tr('Missing check:')} {item}</li>)}{review.deterministic_findings.map((item, index) => <li key={`d-${review.round}-${index}`}>{item}</li>)}</ul>}
                      </article>)}
                    </section>}

                    {run.verifier_findings.length > 0 && <section className="verifier-panel" aria-labelledby="verifier-title"><div className="section-label" id="verifier-title">{tr('INDEPENDENT VERIFIER')} · {run.provider_mode === 'live' ? tr('LIVE MODEL') : tr('DEMO MODE')}</div><ul>{run.verifier_findings.map((finding, index) => <li key={`${index}-${finding}`}>{finding}</li>)}</ul><small>{tr('The verifier cannot edit or approve the response. Findings are advisory and visible for human review.')}</small></section>}

                    <section className="run-timeline" aria-labelledby="run-timeline-title">
                      <div className="run-timeline-heading"><div><span className="section-label" id="run-timeline-title">{tr('Run timeline')}</span><p>{tr('Recorded stage checkpoints, workflow node events, and run events · metadata only')}</p></div><Clock3 size={15} /></div>
                      {runAuditLoading || (Boolean(run.workflow_id) && executionRecord?.runId !== run.id) ? <p className="run-timeline-empty" role="status">{tr('Loading run timeline…')}</p> : runAuditError ? <p className="run-timeline-empty" role="status">{tr('Run activity could not be loaded.')}</p> : runTimeline.length === 0
                        ? <p className="run-timeline-empty">{tr('No recorded run activity yet.')}</p>
                        : <ol className="run-timeline-list" aria-label={tr('Run timeline')}>
                          {runTimeline.map((item) => {
                            const event = item.event
                            const nodeEvent = item.nodeEvent
                            return <li className={`run-timeline-item ${item.kind} ${nodeEvent?.status ?? ''}`} key={item.key}>
                              <span className={`run-timeline-mark ${nodeEvent ? 'node' : event?.event_type.startsWith('publish.') ? 'publish' : event?.event_type.startsWith('decision.') ? 'decision' : event?.event_type.startsWith('model.') ? 'model' : ''}`} aria-hidden="true" />
                              <div className="run-timeline-copy">
                                <div className="run-timeline-title"><b>{tr(item.title)}</b>{item.status && <span className={`timeline-status ${item.status}`}>{tr(item.status)}</span>}</div>
                                <small><time dateTime={item.occurredAt}>{new Date(item.occurredAt).toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US', { dateStyle: 'medium', timeStyle: 'short' })}</time>{item.attempt !== undefined ? ` · ${tr('Attempt')} ${item.attempt}` : ''}{item.elapsedMs !== undefined ? ` · ${item.elapsedMs.toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US')} ms` : ''}{event?.to_status ? ` · ${tr(event.to_status)}` : ''}{typeof event?.score === 'number' ? ` · ${event.score.toFixed(1)}/10` : ''}{event?.decision_version !== undefined ? ` · ${tr('Approval version')} ${event.decision_version}` : ''}{typeof event?.model_calls_delta === 'number' ? ` · ${tr('Provider request attempts')} +${event.model_calls_delta}` : ''}{event?.outcome ? ` · ${tr(event.outcome)}` : ''}</small>
                                {item.detail && <p>{tr(item.detail)}</p>}
                              </div>
                            </li>
                          })}
                        </ol>}
                    </section>

                    <div className="result-grid">
                      <div className="result-main">
                        <div className="result-heading"><div><span className="section-label">{tr('RESPONSE DRAFT')}</span><h4>{tr('Suggested reply')}</h4></div><span className="draft-badge"><LockKeyhole size={12} /> {tr('Draft only')}</span></div>
                        <textarea className="draft-editor" value={draft || run.draft} onChange={(event) => setDraft(event.target.value)} readOnly={run.status !== 'awaiting_human' || !canApprove || !privateReviewReady} aria-label={tr('Suggested customer response')} />
                        <div className="draft-footer"><span><FileSearch size={13} /> {tr('Grounded in')} {run.evidence.length} {tr(run.evidence.length === 1 ? 'knowledge source' : 'knowledge sources')}</span><span>{(draft || run.draft).length} {tr('characters')}</span></div>
                        <div className="evidence-list">{run.evidence.map((item) => <div className="evidence-item" key={item.id}><span className="evidence-icon"><FileSearch size={14} /></span><span><b>{item.title}</b><small>{item.id} · {item.category === 'confluence' ? `${tr('Confluence page')} · ${item.space_key ?? ''} · ${tr('Version')} ${item.source_version ?? '—'}` : item.id.startsWith('LOCAL-') ? tr('Operator knowledge') : tr('Synthetic demo knowledge')}{item.last_modified ? ` · ${item.last_modified}` : ''}</small></span><ArrowDownRight size={14} /></div>)}</div>
                      {run.status === 'awaiting_human' && (canApprove
                        ? <div className="human-actions"><div><span className="human-indicator"><UserRound size={14} /></span><span><b>{tr('Your decision')}</b><small>{tr('Saving an edit re-runs review; approval and external sending stay separate.')} {run.revision_count >= 3 ? tr('Revision limit reached; start a new workflow.') : ''}</small></span></div><div className="action-buttons"><button className="reject-button" onClick={() => submitDecision('reject')} disabled={decisionBusy || !privateReviewReady}>{tr('Reject')}</button><button className="edit-button" onClick={() => submitDecision('edit')} disabled={decisionBusy || !privateReviewReady || !(draft || run.draft).trim() || run.revision_count >= 3}>{tr('Save edit & re-review')}</button><button className="approve-button" onClick={() => submitDecision('approve')} disabled={decisionBusy || !privateReviewReady || run.score < 9 || !(draft || run.draft).trim()}><Check size={14} /> {run.score < 9 ? tr('Below 9.0 gate') : tr('Approve draft')}</button></div></div>
                        : <div className="human-actions"><div><span className="human-indicator"><ShieldCheck size={14} /></span><span><b>{locale === 'fr' ? 'Décision réservée à un approbateur' : 'Decision requires an approver'}</b><small>{locale === 'fr' ? 'Votre rôle permet de consulter ce brouillon. Un approbateur de cet espace doit le valider ou le refuser.' : 'Your role allows you to review this draft. A workspace Approver must accept or reject it.'}</small></span></div></div>)}
                        {run.human_decision && <div className={`decision-banner ${run.status}`}><CheckCheck size={15} />{run.human_decision}<span>{tr('· no customer send')}</span></div>}
                        {(run.status === 'approved' || run.status === 'edited') && selected.source === 'jira-service-management' && run.ticket_comment_outcome === 'failed' && <div className="decision-banner rejected"><X size={15} />{tr('Jira rejected the reply. No comment was accepted. Correct the Jira issue or connection, then start and approve a fresh run.')}</div>}
                        {(run.status === 'approved' || run.status === 'edited') && selected.source === 'jira-service-management' && !run.ticket_comment_published && canApprove && run.ticket_comment_outcome === 'unknown' && <div className="publish-confirm publish-reconcile"><div><b>{tr('Unresolved Jira publication')}</b><small>{tr('Inspect the ticket and confirm the exact approved reply is already there. This records the result; it does not send another comment.')}</small></div><label>{tr('Jira comment ID')}<input value={reconcileCommentId} onChange={(event) => setReconcileCommentId(event.target.value)} maxLength={128} autoComplete="off" /></label><label className="reconcile-confirm-check"><input type="checkbox" checked={reconcileConfirmed} onChange={(event) => setReconcileConfirmed(event.target.checked)} />{tr('I inspected Jira and confirmed this reply was published.')}</label><button className="approve-button" onClick={reconcileTicketReply} disabled={decisionBusy || !privateReviewReady || !reconcileConfirmed || !reconcileCommentId.trim()}><CheckCheck size={13} /> {tr('Record verified publication')}</button></div>}
                        {(run.status === 'approved' || run.status === 'edited') && selected.source === 'jira-service-management' && !run.ticket_comment_published && canApprove && run.ticket_comment_outcome === 'not_started' && <div className="publish-confirm"><div><b>{tr('Separate confirmation required')}</b><small>{tr('This will add a public comment to')} {selected.external_key}. {tr('Review the exact text above first.')}</small></div><button className="approve-button" onClick={publishTicketReply} disabled={decisionBusy || !privateReviewReady}><MessageSquareText size={13} /> {tr('Publish public reply')}</button></div>}
                      {run.status === 'approved' && run.execution_mode === 'synthetic_test' && !syntheticPublicationCompleted && canApprove && <div className="publish-confirm"><div><b>{tr('Demo publication only')}</b><small>{tr('This records the approved draft as a demo event only. It does not create a Jira or ServiceNow comment or write.')}</small></div><button className="approve-button" onClick={simulateDemoPublication} disabled={decisionBusy || !privateReviewReady}><MessageSquareText size={13} /> {tr('Simulate publication')}</button></div>}
                        {syntheticPublicationCompleted && <div className="decision-banner approved"><CheckCheck size={15} />{tr('Demo publication completed · no ITSM write')}</div>}
                        {(run.status === 'approved' || run.status === 'edited') && selected.source === 'servicenow' && canApprove && <div className="publish-confirm"><div><b>{tr('ServiceNow draft approved')}</b><small>{tr('ServiceNow is read-only in this build. Copy the approved draft into ServiceNow manually; automatic updates are not enabled.')}</small></div></div>}
                        {run.ticket_comment_published && <div className="decision-banner approved"><CheckCheck size={15} />{tr('Public reply published to')} {selected.external_key}<span>{run.ticket_comment_id ? `${tr('· comment')} ${run.ticket_comment_id}` : ''}</span></div>}
                      </div>
                      <aside className="review-column">
                        <div className={`score-card ${run.score >= 9 ? 'pass' : 'revise'}`}><div className="score-card-head"><span>{tr('QUALITY GATE')}</span><Target size={15} /></div><div className="score-value">{run.score.toFixed(1)}<small>/10</small></div><div className="score-track"><span style={{ width: `${run.score * 10}%` }} /></div><p>{run.score >= 9 ? tr('Threshold reached · human review required') : tr('Below threshold · inspect findings')}</p></div>
                        <div className="review-list"><div className="section-label">{tr('REVIEW LANES')}</div>{run.reviewer_findings.map((item) => <div className="review-item" key={item.lane}><div className="review-item-top"><b>{item.lane}</b><span className={item.score >= 9 ? 'review-pass' : 'review-warn'}>{item.score.toFixed(1)}</span></div><ul>{item.findings.map((finding, index) => <li key={`${index}-${finding}`}>{finding}</li>)}</ul></div>)}</div>
                        {run.council_options.length > 0 && <div className="council-card"><div className="section-label"><Layers3 size={13} /> {run.council_options.every((option) => option.label.startsWith('Option ')) ? tr('BLIND THREE-MODEL COUNCIL') : tr('MODEL COUNCIL · SIMULATED OR UNAVAILABLE')}</div>{run.council_options.map((option) => <div className="council-option" key={option.label}><div><b>{option.label}</b><span>{option.score.toFixed(1)}</span></div><p>{option.proposal}</p><small>{option.rationale}</small><small>{option.criteria.join(' · ')}</small></div>)}<small className="council-disclaimer">{run.council_options.every((option) => option.label.startsWith('Option ')) ? tr('The independent judge sees anonymous proposals. Scores are advisory; no model can approve or send.') : tr('This is a simulation or incomplete configuration; no blind model judging occurred.')}</small></div>}
                        <div className="triage-note"><div className="section-label"><Activity size={14} /> {tr('INFERRED TRIAGE')}</div><div><span>{tr('Support tier')}</span><b>{run.support_level}</b></div><div><span>{tr('Category')}</span><b>{run.category}</b></div><div><span>{tr('Urgency')}</span><b>{run.urgency}</b></div><div><span>{tr('Confidence')}</span><b>{Math.round(run.confidence * 100)}%</b></div><small>{run.support_route_reason} · {tr('verify before action')}</small></div>
                      </aside>
                    </div>
                  </>}
                </div>
              </>}
            </section>
          </div>}
          <footer className="page-footer"><span><ShieldCheck size={14} />{integrations?.jira_configured ? tr('Jira Service Management connected · human-reviewed') : tr('Synthetic data · local prototype')}</span><span className="page-footer-account">{runnerAuth.snapshot.enabled && runnerAuth.snapshot.authenticated && <><span>{runnerAuth.snapshot.email} · {runnerAuth.snapshot.role}</span><button onClick={() => clearRunnerWorkspace()}>{locale === 'fr' ? 'Se déconnecter' : 'Sign out'}</button></>}<span>Support Workflow Studio <span className="footer-separator">/</span> v0.1</span></span></footer>
        </div>
      </main>

      {showIntake && <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setShowIntake(false) }}><form className="intake-modal" onSubmit={submitIntake} lang={locale}><div className="modal-head"><div><span className="section-label">{tr('SYNTHETIC CASE INTAKE')}</span><h2>{tr('Add a lab request')}</h2></div><button className="icon-button" type="button" onClick={() => setShowIntake(false)} aria-label={tr('Close')}><X size={18} /></button></div><p>{tr('Use fictional details only. This local prototype is not approved for customer data.')}</p><label>{tr('Request title')}<input required minLength={4} value={intake.title} onChange={(event) => setIntake({ ...intake, title: event.target.value })} placeholder={tr('Example: Calendar sync stopped')} /></label><label>{tr('Fictional requester')}<input required minLength={2} value={intake.requester} onChange={(event) => setIntake({ ...intake, requester: event.target.value })} placeholder={locale === 'fr' ? 'Camille Martin' : 'Alex Morgan'} /></label><label>{tr('What happened?')}<textarea required minLength={15} value={intake.body} onChange={(event) => setIntake({ ...intake, body: event.target.value })} placeholder={tr('Describe the synthetic support issue...')} /></label><label>{tr('Reported impact')}<input value={intake.impact} onChange={(event) => setIntake({ ...intake, impact: event.target.value })} /></label><div className="modal-actions"><button className="quiet-button" type="button" onClick={() => setShowIntake(false)}>{tr('Cancel')}</button><button className="primary-button" type="submit"><Plus size={15} /> {tr('Add to lab')}</button></div></form></div>}
      {showSetup && <SetupPanel locale={locale} initialStep={setupInitialStep} onClose={() => setShowSetup(false)} onOpenWorkflows={() => { setReturnToSetupAfterWorkflow(true); setSetupInitialStep(5); navigateToSection('workflow') }} onSaved={() => void refreshSetupStatus()} />}
      {showReviewDevices && <ReviewDevicesPanel locale={locale} onClose={() => { setShowReviewDevices(false); setReviewDeviceRevision((value) => value + 1) }} />}
    </div>
  )
}
