import { type ChangeEvent, type FormEvent, useEffect, useState } from 'react'
import { CheckCircle2, CircleAlert, PlugZap, ShieldCheck, X } from 'lucide-react'
import { translate, type AppLocale } from './i18n'
import { apiFetch } from './runnerAuth'

type SetupValues = {
  jira_base_url: string
  jira_email: string
  jira_service_desk_id: string
  jira_queue_id: string
  jira_token_configured: boolean
  jira_token_managed_by_file: boolean
  servicenow_base_url: string
  servicenow_client_id: string
  servicenow_assignment_group_sys_id: string
  servicenow_oauth_scope: string
  servicenow_incident_table: string
  servicenow_client_secret_configured: boolean
  servicenow_client_secret_managed_by_file: boolean
  knowledge_dir: string
  knowledge_provider: 'local' | 'confluence'
  confluence_base_url: string
  confluence_email: string
  confluence_space_keys: string
  confluence_api_token_configured: boolean
  confluence_api_token_managed_by_file: boolean
  confluence_ticket_search_allowed: boolean
  auto_triage_new_tickets: boolean
  auto_triage_workflow_id: string
  poll_interval_seconds: number
  max_auto_triage_per_poll: number
  n1_keywords: string
  n3_plus_keywords: string
  n3_keywords: string
  model_provider: string
  model_name: string
  model_base_url: string
  ollama_compose_endpoint_enabled: boolean
  max_model_calls_per_run: number
  max_model_calls_per_day: number
  max_model_input_bytes: number
  max_model_output_tokens: number
  workspace_model_usage: { available: boolean; utc_day: string; reserved: number; limit: number; remaining: number }
  model_api_key_configured: boolean
  model_api_key_managed_by_file: boolean
  external_model_disclosure_accepted: boolean
  secondary_model_profiles: SecondaryModelProfile[]
  private_local_mode: boolean
  control_plane_api_url: string
  runner_id: string
  runner_heartbeat_token_configured: boolean
  runner_heartbeat_interval_seconds: number
  private_run_checkpoint_retention_hours: number
  runner_heartbeat: { enabled: boolean; status: string; last_success_at: string | null; last_error: string | null }
  runner_audit_dispatch: { enabled: boolean; status: string; last_success_at: string | null; claimed: number; delivered: number; released: number; paused: number; last_error: string | null }
  runner_audit_outbox: { pending: number; leased: number; delivered: number; paused: number; available: boolean }
  configuration_audit_available: boolean
  configuration_audit_events: ConfigurationAuditEvent[]
}
type SecondaryModelProfile = {
  id: 'council' | 'judge'
  provider: string
  model: string
  base_url: string
  api_key_configured: boolean
  api_key_managed_by_file: boolean
  external_ticket_disclosure_accepted: boolean
}
type ConfigurationAuditEvent = { event_id: string; occurred_at: string; changed_scopes: string[]; actor_id?: string; actor_role?: string }
type JiraOption = { id: string; name: string; key?: string }
type WorkflowOption = { id: string; name: string; published_version: number | null }
type ServiceNowGroup = { id: string; name: string }
type ReadinessCheck = { id: string; label_key: string; ready: boolean; detail_key: string }
type SetupReadiness = { checks: ReadinessCheck[]; can_activate_auto_intake: boolean; auto_intake_enabled: boolean }
type RetentionBucket = { eligible: number; protected: number; unclassifiable: number; reasons: Record<string, number> }
type RetentionPreview = {
  preview_only: true
  retention_days: number
  as_of: string
  cutoff_at: string
  tickets: RetentionBucket
  runs: RetentionBucket
}
type RetentionCoverage = { total: number; [field: string]: number }
type RetentionMetadataReport = {
  generated_at: string
  scope: 'active_workspace'
  tickets: RetentionCoverage
  runs: RetentionCoverage
}
type RetentionPolicy = {
  enabled: false
  retention_days: number | null
  version: number
  updated_at: string | null
  updated_by: string | null
  enforcement: 'preview_only'
}
type RetentionPolicyEvent = {
  version: number
  retention_days: number | null
  occurred_at: string
  actor_id: string | null
}

const emptySetup: SetupValues = {
  jira_base_url: '', jira_email: '', jira_service_desk_id: '', jira_queue_id: '',
  jira_token_configured: false, jira_token_managed_by_file: false, knowledge_dir: '', knowledge_provider: 'local',
  servicenow_base_url: '', servicenow_client_id: '', servicenow_assignment_group_sys_id: '',
  servicenow_oauth_scope: '', servicenow_incident_table: 'incident', servicenow_client_secret_configured: false, servicenow_client_secret_managed_by_file: false,
  confluence_base_url: '', confluence_email: '', confluence_space_keys: '',
  confluence_api_token_configured: false, confluence_api_token_managed_by_file: false, confluence_ticket_search_allowed: false,
  auto_triage_new_tickets: false,
  auto_triage_workflow_id: '',
  poll_interval_seconds: 60, max_auto_triage_per_poll: 5,
  n1_keywords: '', n3_plus_keywords: '', n3_keywords: '', model_provider: 'demo',
  model_name: 'Synthetic workflow model', model_base_url: '', ollama_compose_endpoint_enabled: false, max_model_calls_per_run: 24, max_model_calls_per_day: 500, max_model_input_bytes: 65536, max_model_output_tokens: 2048,
  workspace_model_usage: { available: false, utc_day: '', reserved: 0, limit: 500, remaining: 0 }, model_api_key_configured: false, model_api_key_managed_by_file: false,
  external_model_disclosure_accepted: false, private_local_mode: false,
  secondary_model_profiles: [
    { id: 'council', provider: '', model: '', base_url: '', api_key_configured: false, api_key_managed_by_file: false, external_ticket_disclosure_accepted: false },
    { id: 'judge', provider: '', model: '', base_url: '', api_key_configured: false, api_key_managed_by_file: false, external_ticket_disclosure_accepted: false },
  ],
  control_plane_api_url: '', runner_id: '', runner_heartbeat_token_configured: false,
  runner_heartbeat_interval_seconds: 60,
  private_run_checkpoint_retention_hours: 24,
  runner_heartbeat: { enabled: false, status: 'not_configured', last_success_at: null, last_error: null },
  runner_audit_dispatch: { enabled: false, status: 'not_configured', last_success_at: null, claimed: 0, delivered: 0, released: 0, paused: 0, last_error: null },
  runner_audit_outbox: { pending: 0, leased: 0, delivered: 0, paused: 0, available: true },
  configuration_audit_available: false, configuration_audit_events: [],
}

function modelKeyTarget(provider: string, baseUrl: string) {
  const destination = provider === 'anthropic'
    ? 'https://api.anthropic.com/v1/messages'
    : baseUrl.trim().replace(/\/+$/, '')
  return `${provider}\0${destination}`
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch(`/api${path}`, { ...init, headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) } })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    const detail = body.detail
    const message = typeof detail === 'string'
      ? detail
      : detail && typeof detail === 'object' && typeof detail.key === 'string'
        ? detail.key
        : `Request failed (${response.status})`
    throw new Error(message)
  }
  return response.json() as Promise<T>
}

export default function SetupPanel({ onClose, onSaved, onOpenWorkflows, locale = 'en', initialStep = 0 }: { onClose: () => void; onSaved: () => void; onOpenWorkflows?: () => void; locale?: AppLocale; initialStep?: number }) {
  const t = (value: string) => translate(locale, value)
  const [values, setValues] = useState<SetupValues>(emptySetup)
  const [readiness, setReadiness] = useState<SetupReadiness | null>(null)
  const [workflowOptions, setWorkflowOptions] = useState<WorkflowOption[]>([])
  const [refreshingReadiness, setRefreshingReadiness] = useState(false)
  const [savedModelTarget, setSavedModelTarget] = useState('')
  const [token, setToken] = useState('')
  const [modelKey, setModelKey] = useState('')
  const [secondaryModelKeys, setSecondaryModelKeys] = useState<Record<string, string>>({ council: '', judge: '' })
  const [checkingSecondaryProfiles, setCheckingSecondaryProfiles] = useState<Record<string, boolean>>({ council: false, judge: false })
  const [secondaryModelCheckMessages, setSecondaryModelCheckMessages] = useState<Record<string, string>>({ council: '', judge: '' })
  const [confluenceToken, setConfluenceToken] = useState('')
  const [serviceNowSecret, setServiceNowSecret] = useState('')
  const [runnerHeartbeatToken, setRunnerHeartbeatToken] = useState('')
  const [checkingConfluence, setCheckingConfluence] = useState(false)
  const [checkingKnowledge, setCheckingKnowledge] = useState(false)
  const [checkingModel, setCheckingModel] = useState(false)
  const [modelCheckMessage, setModelCheckMessage] = useState('')
  const [modelCheckFingerprint, setModelCheckFingerprint] = useState('')
  const [knowledgeCheckMessage, setKnowledgeCheckMessage] = useState('')
  const [confluenceCheckMessage, setConfluenceCheckMessage] = useState('')
  const [serviceNowCheckMessage, setServiceNowCheckMessage] = useState('')
  const [clearModelKey, setClearModelKey] = useState(false)
  const [clearRunnerHeartbeatToken, setClearRunnerHeartbeatToken] = useState(false)
  const [workspaces, setWorkspaces] = useState<JiraOption[]>([])
  const [queues, setQueues] = useState<JiraOption[]>([])
  const [serviceNowGroups, setServiceNowGroups] = useState<ServiceNowGroup[]>([])
  const [discoveringServiceNowGroups, setDiscoveringServiceNowGroups] = useState(false)
  const [checkingServiceNow, setCheckingServiceNow] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [resumingAudit, setResumingAudit] = useState(false)
  const [retentionDaysDraft, setRetentionDaysDraft] = useState('')
  const [retentionPreview, setRetentionPreview] = useState<RetentionPreview | null>(null)
  const [loadingRetentionPreview, setLoadingRetentionPreview] = useState(false)
  const [retentionPreviewError, setRetentionPreviewError] = useState('')
  const [retentionPolicy, setRetentionPolicy] = useState<RetentionPolicy | null>(null)
  const [retentionMetadataReport, setRetentionMetadataReport] = useState<RetentionMetadataReport | null>(null)
  const [retentionMetadataError, setRetentionMetadataError] = useState('')
  const [retentionPolicyEvents, setRetentionPolicyEvents] = useState<RetentionPolicyEvent[]>([])
  const [savingRetentionPolicy, setSavingRetentionPolicy] = useState(false)
  const [retentionPolicyError, setRetentionPolicyError] = useState('')
  const [discoveringWorkspaces, setDiscoveringWorkspaces] = useState(false)
  const [discoveringQueues, setDiscoveringQueues] = useState(false)
  const [manualIds, setManualIds] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState('')
  const [currentStep, setCurrentStep] = useState(initialStep)
  const stepTitles = [t('Ticket source'), t('Approved knowledge'), t('Model provider'), t('Triage and escalation rules'), t('Runner connection'), t('Review settings')]

  useEffect(() => {
    request<SetupValues>('/setup')
      .then((loaded) => {
        const setup = { ...emptySetup, ...loaded }
        setValues({
          ...setup,
          jira_token_configured: setup.jira_token_configured || setup.jira_token_managed_by_file,
          servicenow_client_secret_configured: setup.servicenow_client_secret_configured || setup.servicenow_client_secret_managed_by_file,
          confluence_api_token_configured: setup.confluence_api_token_configured || setup.confluence_api_token_managed_by_file,
          model_api_key_configured: setup.model_api_key_configured || setup.model_api_key_managed_by_file,
        })
        setSavedModelTarget(modelKeyTarget(loaded.model_provider, loaded.model_base_url))
      })
      .catch((reason: Error) => setError(t(reason.message)))
      .finally(() => setLoading(false))
    request<SetupReadiness>('/setup/readiness').then(setReadiness).catch(() => setReadiness(null))
    request<WorkflowOption[]>('/v1/workflows').then(setWorkflowOptions).catch(() => setWorkflowOptions([]))
    request<RetentionPolicy>('/retention/policy').then((policy) => {
      setRetentionPolicy(policy)
      setRetentionDaysDraft(policy.retention_days === null ? '' : String(policy.retention_days))
    }).catch((reason) => setRetentionPolicyError(reason instanceof Error ? t(reason.message) : t('Retention policy could not be loaded.')))
    request<RetentionPolicyEvent[]>('/retention/policy/events').then(setRetentionPolicyEvents).catch(() => setRetentionPolicyEvents([]))
    request<RetentionMetadataReport>('/retention/migration-report').then(setRetentionMetadataReport).catch((reason) => setRetentionMetadataError(reason instanceof Error ? t(reason.message) : t('Retention metadata report could not be loaded.')))
  }, [])

  async function refreshReadiness() {
    setRefreshingReadiness(true)
    try { setReadiness(await request<SetupReadiness>('/setup/readiness')) }
    catch (reason) { setError(reason instanceof Error ? t(reason.message) : t('Readiness could not be refreshed')) }
    finally { setRefreshingReadiness(false) }
  }

  async function resumeAuditDelivery() {
    setResumingAudit(true); setError(''); setResult('')
    try {
      const resumed = await request<{ resumed: number; runner_audit_outbox: SetupValues['runner_audit_outbox'] }>(
        '/setup/runner-audit/resume', { method: 'POST' },
      )
      setValues((current) => ({ ...current, runner_audit_outbox: resumed.runner_audit_outbox }))
      setResult(t('Paused audit events are ready to retry.'))
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Audit events could not be resumed'))
    } finally { setResumingAudit(false) }
  }

  async function previewContentRetention() {
    const days = Number(retentionDaysDraft)
    if (!Number.isInteger(days) || days < 1 || days > 3650) {
      setRetentionPreviewError(t('Enter a whole number from 1 to 3650 days.'))
      setRetentionPreview(null)
      return
    }
    setLoadingRetentionPreview(true)
    setRetentionPreviewError('')
    setRetentionPreview(null)
    try {
      const preview = await request<RetentionPreview>(`/retention/preview?retention_days=${days}`)
      setRetentionPreview(preview)
    } catch (reason) {
      setRetentionPreviewError(reason instanceof Error ? t(reason.message) : t('Retention preview could not be loaded.'))
    } finally { setLoadingRetentionPreview(false) }
  }

  async function saveProposedRetentionPolicy() {
    const days = retentionDaysDraft.trim() === '' ? null : Number(retentionDaysDraft)
    if (days !== null && (!Number.isInteger(days) || days < 1 || days > 3650)) {
      setRetentionPolicyError(t('Enter a whole number from 1 to 3650 days, or clear the field.'))
      return
    }
    if (!retentionPolicy) return
    setSavingRetentionPolicy(true)
    setRetentionPolicyError('')
    try {
      const saved = await request<RetentionPolicy>('/retention/policy', {
        method: 'PUT',
        body: JSON.stringify({ retention_days: days, expected_version: retentionPolicy.version }),
      })
      setRetentionPolicy(saved)
      setRetentionPreview(null)
      setResult(t('Proposed retention period saved. Enforcement remains disabled.'))
      request<RetentionPolicyEvent[]>('/retention/policy/events')
        .then(setRetentionPolicyEvents)
        .catch(() => setRetentionPolicyEvents([]))
    } catch (reason) {
      setRetentionPolicyError(reason instanceof Error ? t(reason.message) : t('Retention policy could not be saved.'))
    } finally { setSavingRetentionPolicy(false) }
  }

  function update<K extends keyof SetupValues>(key: K, value: SetupValues[K]) {
    setValues((current) => ({ ...current, [key]: value }))
    setResult('')
    if (key === 'model_provider' || key === 'model_name' || key === 'model_base_url') {
      setModelCheckMessage('')
      setModelCheckFingerprint('')
    }
  }

  function updateSecondaryProfile(profileId: SecondaryModelProfile['id'], patch: Partial<SecondaryModelProfile>) {
    const destinationChanged = patch.provider !== undefined || patch.base_url !== undefined
    const modelChanged = patch.model !== undefined
    setValues((current) => ({
      ...current,
      secondary_model_profiles: current.secondary_model_profiles.map((profile) => profile.id === profileId
        ? {
          ...profile,
          ...patch,
          api_key_configured: destinationChanged ? false : profile.api_key_configured,
          external_ticket_disclosure_accepted: destinationChanged
            ? false : patch.external_ticket_disclosure_accepted ?? profile.external_ticket_disclosure_accepted,
        }
        : profile),
    }))
    if (destinationChanged) {
      setSecondaryModelKeys((current) => ({ ...current, [profileId]: '' }))
    }
    if (destinationChanged || modelChanged) {
      setSecondaryModelCheckMessages((current) => ({ ...current, [profileId]: '' }))
    }
    setResult('')
  }

  function discoveryBody(serviceDeskId = values.jira_service_desk_id) {
    return {
      jira_base_url: values.jira_base_url,
      jira_email: values.jira_email,
      jira_api_token: token,
      service_desk_id: serviceDeskId,
    }
  }

  async function discoverWorkspaces() {
    setDiscoveringWorkspaces(true); setError(''); setQueues([])
    try {
      const found = await request<JiraOption[]>('/setup/jira/workspaces', {
        method: 'POST', body: JSON.stringify(discoveryBody('')),
      })
      setWorkspaces(found)
      if (values.jira_service_desk_id && found.some((item) => item.id === values.jira_service_desk_id)) {
        setDiscoveringQueues(true)
        try {
          const availableQueues = await request<JiraOption[]>('/setup/jira/queues', {
            method: 'POST', body: JSON.stringify(discoveryBody(values.jira_service_desk_id)),
          })
          setQueues(availableQueues)
        } catch (reason) {
          setError(reason instanceof Error ? t(reason.message) : t('Jira queues could not be loaded'))
        } finally { setDiscoveringQueues(false) }
      }
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Jira service desks could not be loaded'))
    } finally { setDiscoveringWorkspaces(false) }
  }

  async function selectWorkspace(serviceDeskId: string) {
    update('jira_service_desk_id', serviceDeskId)
    update('jira_queue_id', '')
    setQueues([]); setError('')
    if (!serviceDeskId) return
    setDiscoveringQueues(true)
    try {
      const found = await request<JiraOption[]>('/setup/jira/queues', {
        method: 'POST', body: JSON.stringify(discoveryBody(serviceDeskId)),
      })
      setQueues(found)
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Jira queues could not be loaded'))
    } finally { setDiscoveringQueues(false) }
  }

  function serviceNowDiscoveryBody() {
    return {
      servicenow_base_url: values.servicenow_base_url,
      servicenow_client_id: values.servicenow_client_id,
      servicenow_client_secret: serviceNowSecret,
      servicenow_assignment_group_sys_id: values.servicenow_assignment_group_sys_id,
      servicenow_oauth_scope: values.servicenow_oauth_scope,
      servicenow_incident_table: values.servicenow_incident_table,
    }
  }

  async function discoverServiceNowGroups() {
    setDiscoveringServiceNowGroups(true); setError(''); setServiceNowCheckMessage('')
    try {
      const groups = await request<ServiceNowGroup[]>('/setup/servicenow/groups', {
        method: 'POST', body: JSON.stringify(serviceNowDiscoveryBody()),
      })
      setServiceNowGroups(groups)
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('ServiceNow groups could not be loaded'))
    } finally { setDiscoveringServiceNowGroups(false) }
  }

  async function checkServiceNowConnection() {
    setCheckingServiceNow(true); setError(''); setServiceNowCheckMessage('')
    try {
      const check = await request<{ sample_count: number }>('/setup/servicenow/check', {
        method: 'POST', body: JSON.stringify(serviceNowDiscoveryBody()),
      })
      setServiceNowCheckMessage(`${t('ServiceNow connection verified')} · ${check.sample_count} ${t('sample incidents')} · ${t('read only')}`)
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('ServiceNow connection check failed'))
    } finally { setCheckingServiceNow(false) }
  }

  async function checkConfluenceConnection() {
    setCheckingConfluence(true); setError(''); setConfluenceCheckMessage('')
    try {
      const check = await request<{ site_reachable: boolean; result_count: number }>('/setup/confluence/check', {
        method: 'POST', body: JSON.stringify({
          confluence_base_url: values.confluence_base_url,
          confluence_email: values.confluence_email,
          confluence_api_token: confluenceToken,
          confluence_space_keys: values.confluence_space_keys,
        }),
      })
      setConfluenceCheckMessage(check.site_reachable
        ? `${t('Confluence site reachable')} · ${t('No ticket search was sent')} · ${t('Selected spaces are not individually verified')}`
        : t('Confluence site could not be reached'))
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Confluence connection check failed'))
    } finally { setCheckingConfluence(false) }
  }

  async function checkLocalKnowledge() {
    setCheckingKnowledge(true); setError(''); setKnowledgeCheckMessage('')
    try {
      const check = await request<{ status: 'ready' | 'directory_missing' | 'manifest_invalid'; source_count: number }>(
        '/setup/knowledge/check',
        { method: 'POST', body: JSON.stringify({ knowledge_dir: values.knowledge_dir }) },
      )
      setKnowledgeCheckMessage(check.status === 'ready'
        ? `${t('Approved knowledge source verified')} · ${check.source_count} ${t('allowlisted file(s)')}`
        : check.status === 'directory_missing'
          ? t('Knowledge directory was not found on the runner.')
          : t('The approval manifest is missing, invalid, or has no readable files.'))
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Knowledge source check failed'))
    } finally { setCheckingKnowledge(false) }
  }

  async function checkModelConnection() {
    setCheckingModel(true); setError(''); setModelCheckMessage('')
    setModelCheckFingerprint('')
    try {
      const check = await request<{ status: string; endpoint_reachable: boolean; model_available: boolean; inference_sent: boolean; ticket_content_sent: boolean }>('/setup/model/check', {
        method: 'POST',
        body: JSON.stringify({
          model_provider: values.model_provider,
          model_name: values.model_name,
          model_base_url: values.model_base_url,
          model_api_key: modelKey,
        }),
      })
      const statusLabel: Record<string, string> = {
        ready: 'Model check ready', not_configured: 'Model check not configured',
        credentials_rejected: 'Model check credentials rejected', model_unavailable: 'Model check model unavailable',
        unreachable: 'Model check endpoint unreachable', misconfigured: 'Model check configuration invalid',
        provider_error: 'Model check provider error', invalid_response: 'Model check invalid response',
        not_supported: 'Model check unsupported provider',
      }
      setModelCheckMessage(`${t(statusLabel[check.status] || 'Model check failed')} · ${t('No prompt or ticket content was sent')}`)
      if (check.status === 'ready') setModelCheckFingerprint(JSON.stringify([values.model_provider, values.model_name, values.model_base_url, modelKey]))
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Model connection check failed'))
    } finally { setCheckingModel(false) }
  }

  async function checkSecondaryModelConnection(profile: SecondaryModelProfile) {
    setCheckingSecondaryProfiles((current) => ({ ...current, [profile.id]: true }))
    setSecondaryModelCheckMessages((current) => ({ ...current, [profile.id]: '' }))
    setError('')
    try {
      const check = await request<{ status: string; endpoint_reachable: boolean; model_available: boolean; inference_sent: boolean; ticket_content_sent: boolean }>('/setup/model-profile/check', {
        method: 'POST',
        body: JSON.stringify({
          id: profile.id,
          provider: profile.provider,
          model: profile.model,
          base_url: profile.base_url,
          api_key: secondaryModelKeys[profile.id] || '',
        }),
      })
      const statusLabel: Record<string, string> = {
        ready: 'Model check ready', not_configured: 'Model check not configured',
        credentials_rejected: 'Model check credentials rejected', model_unavailable: 'Model check model unavailable',
        unreachable: 'Model check endpoint unreachable', misconfigured: 'Model check configuration invalid',
        provider_error: 'Model check provider error', invalid_response: 'Model check invalid response',
        not_supported: 'Model check unsupported provider',
      }
      setSecondaryModelCheckMessages((current) => ({
        ...current,
        [profile.id]: `${t(statusLabel[check.status] || 'Model check failed')} · ${t('No prompt or ticket content was sent')}`,
      }))
    } catch (reason) {
      setSecondaryModelCheckMessages((current) => ({
        ...current,
        [profile.id]: reason instanceof Error ? t(reason.message) : t('Model connection check failed'),
      }))
    } finally {
      setCheckingSecondaryProfiles((current) => ({ ...current, [profile.id]: false }))
    }
  }

  async function save(event?: FormEvent, continueToWorkflow = false) {
    event?.preventDefault()
    if (currentStep < 5 && !continueToWorkflow) return
    setSaving(true); setError(''); setResult('')
    try {
      const outcome = await request<{ jira_connected: boolean; jira_queue_sample_count: number; servicenow_connected: boolean; knowledge: { mode: string; available: boolean; source_count: number }; model_provider: string; model_name: string; secondary_model_profiles: SecondaryModelProfile[]; max_model_calls_per_day: number; max_model_input_bytes: number; workspace_model_usage: SetupValues['workspace_model_usage']; runner_heartbeat: SetupValues['runner_heartbeat']; runner_audit_dispatch: SetupValues['runner_audit_dispatch']; configuration_audit_recorded: boolean; configuration_audit_available: boolean; configuration_audit_event: ConfigurationAuditEvent | null; readiness?: SetupReadiness }>('/setup', {
        method: 'PUT',
        body: JSON.stringify({ ...values, secondary_model_profiles: values.secondary_model_profiles.map((profile) => ({
          id: profile.id, provider: profile.provider, model: profile.model, base_url: profile.base_url,
          api_key: secondaryModelKeys[profile.id] || '', clear_api_key: false,
          external_ticket_disclosure_accepted: profile.external_ticket_disclosure_accepted,
        })), jira_api_token: token, servicenow_client_secret: serviceNowSecret, confluence_api_token: confluenceToken, model_api_key: modelKey, clear_model_api_key: clearModelKey, runner_heartbeat_token: runnerHeartbeatToken, clear_runner_heartbeat_token: clearRunnerHeartbeatToken }),
      })
      setValues((current) => ({
        ...current,
        jira_token_configured: current.jira_token_configured || current.jira_token_managed_by_file || Boolean(token),
        servicenow_client_secret_configured: current.servicenow_client_secret_configured || current.servicenow_client_secret_managed_by_file || (outcome.servicenow_connected && Boolean(serviceNowSecret)),
        confluence_api_token_configured: current.confluence_api_token_configured || current.confluence_api_token_managed_by_file || Boolean(confluenceToken),
        model_api_key_configured: current.model_api_key_managed_by_file || (clearModelKey ? false : current.model_api_key_configured || Boolean(modelKey)),
        secondary_model_profiles: outcome.secondary_model_profiles,
        max_model_calls_per_day: outcome.max_model_calls_per_day,
        max_model_input_bytes: outcome.max_model_input_bytes,
        workspace_model_usage: outcome.workspace_model_usage,
        runner_heartbeat_token_configured: clearRunnerHeartbeatToken ? false : current.runner_heartbeat_token_configured || Boolean(runnerHeartbeatToken),
        runner_heartbeat: outcome.runner_heartbeat,
        runner_audit_dispatch: outcome.runner_audit_dispatch,
        configuration_audit_available: outcome.configuration_audit_available,
        configuration_audit_events: outcome.configuration_audit_event
          ? [outcome.configuration_audit_event, ...current.configuration_audit_events].slice(0, 20)
          : current.configuration_audit_events,
      }))
      if (outcome.readiness) setReadiness(outcome.readiness)
      else await refreshReadiness()
      setSavedModelTarget(modelKeyTarget(outcome.model_provider, values.model_base_url))
      setToken('')
      setModelKey('')
      setSecondaryModelKeys({ council: '', judge: '' })
      setConfluenceToken('')
      setServiceNowSecret('')
      setRunnerHeartbeatToken('')
      setClearModelKey(false)
      setClearRunnerHeartbeatToken(false)
      const modelSummary = locale === 'fr'
        ? `Paramètres du modèle enregistrés pour ${outcome.model_provider} · ${outcome.model_name}. Aucun appel au modèle n’a été effectué.`
        : `Model settings saved for ${outcome.model_provider} · ${outcome.model_name}. No model request was sent.`
      const runnerSummary = outcome.runner_heartbeat.status === 'healthy'
        ? t('Runner connected to the workspace control plane.')
        : outcome.runner_heartbeat.status === 'coordinated'
          ? t('Runner heartbeat is coordinated by another worker.')
        : outcome.runner_heartbeat.status === 'not_configured'
          ? t('No runner heartbeat is configured.')
          : outcome.runner_heartbeat.last_error || t('Runner heartbeat is not available yet.')
      const auditNotice = outcome.configuration_audit_recorded
        ? ''
        : ` ${t('Configuration was saved, but its audit record could not be written.')}`
      setResult((outcome.jira_connected
        ? locale === 'fr'
          ? `File Jira vérifiée (${outcome.jira_queue_sample_count} ticket${outcome.jira_queue_sample_count === 1 ? '' : 's'} d’exemple). ${outcome.knowledge.mode === 'confluence' && outcome.knowledge.available ? 'Confluence configuré ; les termes minimisés seront envoyés lors du triage.' : outcome.knowledge.mode === 'local' && outcome.knowledge.available ? `${outcome.knowledge.source_count} sources locales approuvées prêtes.` : 'Configurez une source documentaire locale approuvée ou Confluence avant le triage Jira.'} ${modelSummary} ${runnerSummary}`
          : `Jira queue verified (${outcome.jira_queue_sample_count} sample ticket${outcome.jira_queue_sample_count === 1 ? '' : 's'}). ${outcome.knowledge.mode === 'confluence' && outcome.knowledge.available ? 'Confluence configured; minimized terms will be sent during triage.' : outcome.knowledge.mode === 'local' && outcome.knowledge.available ? `${outcome.knowledge.source_count} approved local sources ready.` : 'Configure an approved local source or Confluence before Jira triage.'} ${modelSummary} ${runnerSummary}`
        : outcome.servicenow_connected
          ? `${t('ServiceNow is connected in read-only mode.')} ${modelSummary} ${runnerSummary}`
          : `${t('Local settings saved.') } ${modelSummary} ${runnerSummary}`) + auditNotice)
      onSaved()
      if (continueToWorkflow && onOpenWorkflows) {
        onClose()
        onOpenWorkflows()
      }
    } catch (reason) {
      setError(reason instanceof Error ? t(reason.message) : t('Settings could not be saved'))
    } finally { setSaving(false) }
  }

  const setField = (key: keyof SetupValues) => (event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
    const raw = event.currentTarget.type === 'checkbox' ? (event.currentTarget as HTMLInputElement).checked : event.currentTarget.value
    if (key === 'poll_interval_seconds' || key === 'max_auto_triage_per_poll' || key === 'runner_heartbeat_interval_seconds' || key === 'private_run_checkpoint_retention_hours' || key === 'max_model_calls_per_run' || key === 'max_model_calls_per_day' || key === 'max_model_input_bytes' || key === 'max_model_output_tokens') update(key, Number(raw) as never)
    else update(key, raw as never)
  }
  const savedKeyMatchesTarget = savedModelTarget === modelKeyTarget(values.model_provider, values.model_base_url)
  const currentModelCheckFingerprint = JSON.stringify([values.model_provider, values.model_name, values.model_base_url, modelKey])
  const modelCheckIsCurrent = modelCheckFingerprint !== '' && modelCheckFingerprint === currentModelCheckFingerprint
  const readinessById = new Map((readiness?.checks ?? []).map((check) => [check.id, check.ready]))
  const setupStepComplete = (index: number) => {
    if (index === 0) return readinessById.get('jira_queue') === true || (values.private_local_mode && !values.jira_base_url)
    if (index === 1) return readinessById.get('approved_knowledge') === true || (!values.knowledge_dir && values.knowledge_provider === 'local')
    if (index === 2) return readinessById.get('model_provider') === true || modelCheckIsCurrent || values.model_provider === 'demo'
    if (index === 3) return Boolean(values.n1_keywords.trim() || values.n3_keywords.trim() || values.n3_plus_keywords.trim())
    if (index === 4) return !values.control_plane_api_url || ['healthy', 'coordinated'].includes(values.runner_heartbeat.status)
    return readinessById.get('jira_queue') === true && readinessById.get('approved_knowledge') === true && readinessById.get('model_provider') === true && readinessById.get('published_workflow_test') === true
  }
  const completedSetupSteps = stepTitles.filter((_, index) => setupStepComplete(index)).length
  const configuredRuleCount = [values.n1_keywords, values.n3_keywords, values.n3_plus_keywords]
    .flatMap((keywords) => keywords.split(',')).filter((keyword) => keyword.trim()).length
  const ticketSummary = values.private_local_mode
    ? t('Private local mode is active.')
    : values.jira_base_url
      ? `${values.jira_base_url}${values.jira_queue_id ? ` · ${t('Queue')} ${values.jira_queue_id}` : ''} · ${t('Configured · not tested')}`
      : t('Synthetic ticket queue · local demo')
  const knowledgeSummary = values.knowledge_provider === 'confluence'
    ? `${values.confluence_base_url || t('Confluence site not configured')} · ${values.confluence_space_keys || t('No spaces selected')} · ${values.confluence_ticket_search_allowed ? t('Ticket search disclosure accepted') : t('Ticket search disclosure required')} · ${confluenceCheckMessage || t('Connection not checked in this session')}`
    : values.knowledge_dir
      ? `${values.knowledge_dir} · ${t('Will be checked on save')}`
      : t('No custom folder · demo knowledge only')
  const modelConnectionSummary = values.model_provider === 'demo'
    ? t('Demo provider · no external model call')
    : values.model_provider === 'ollama-local'
      ? t('Local model · not tested')
      : values.model_api_key_configured && savedKeyMatchesTarget && !modelKey
        ? t('Model saved · not tested')
        : modelKey
          ? t('Key entered · will be saved; connection not tested')
        : t('Not configured')
  const modelNameSummary = `${values.model_provider} · ${values.model_name}`
  const automaticIntakeSummary = values.private_local_mode
    ? t('Disabled in private mode')
    : values.auto_triage_new_tickets
      ? values.jira_base_url ? t('Enabled') : t('Enabled after Jira connection')
      : t('Disabled')

  return (
    <div className="modal-backdrop setup-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
      <form className="setup-modal setup-wizard" onSubmit={save} lang={locale}>
      <div className="setup-header"><div><span className="section-label"><PlugZap size={13} /> {t('WORKSPACE SETUP')}</span><h2>{t('Connect your support workflow')}</h2><p>{t('Configure a ticket source, approved knowledge, triage rules, and a model provider.')}</p></div><button className="icon-button" type="button" onClick={onClose} aria-label={t('Close setup')}><X size={18} /></button></div>
        {loading ? <div className="setup-loading">{t('Loading local settings…')}</div> : <>
          <nav className="setup-wizard-progress" aria-label={t('Setup progress')}>
            <div className="setup-wizard-steps">{stepTitles.map((title, index) => <button type="button" key={title} className={currentStep === index ? 'active' : setupStepComplete(index) ? 'complete' : ''} aria-current={currentStep === index ? 'step' : undefined} onClick={() => setCurrentStep(index)}><span>{setupStepComplete(index) ? <CheckCircle2 size={14} aria-label={t('Complete')} /> : index + 1}</span>{title}</button>)}</div>
            <div className="setup-wizard-progress-track"><span style={{ width: `${(completedSetupSteps / stepTitles.length) * 100}%` }} /></div>
            <small>{t('Step')} {currentStep + 1} {t('of')} {stepTitles.length} · {stepTitles[currentStep]} · {completedSetupSteps} {t('of')} {stepTitles.length} {t('complete')}</small>
          </nav>
          {values.private_local_mode && <div className="setup-notice"><ShieldCheck size={16} /> {t('Private local mode is active.')} {t('External Jira connections are disabled by the server.')}</div>}
          <div className="setup-grid">
            {currentStep === 0 && <section className="setup-card"><div className="setup-card-title"><span>01</span><div><h3>{t('Ticket source')}</h3><p>{t('Jira Service Management Cloud · the app can find desks and queues you can access.')}</p></div></div>
              <label>{t('Jira site URL')}<input disabled={values.private_local_mode} value={values.jira_base_url} onChange={(event) => { if (event.target.value !== values.jira_base_url) { setWorkspaces([]); setQueues([]); update('jira_service_desk_id', ''); update('jira_queue_id', '') } setField('jira_base_url')(event) }} placeholder="https://example.atlassian.net" autoComplete="url" /></label>
              <div className="setup-two"><label>{t('Account email')}<input disabled={values.private_local_mode} value={values.jira_email} onChange={setField('jira_email')} placeholder="agent@example.com" autoComplete="username" /></label><label>{t('API token')}<input disabled={values.private_local_mode || values.jira_token_managed_by_file} type="password" value={token} onChange={(e) => { setToken(e.target.value); setResult('') }} placeholder={values.jira_token_configured ? t('Saved locally — leave blank to keep') : t('Paste Jira API token')} autoComplete="new-password" />{values.jira_token_managed_by_file && <small className="setup-help">{t('Managed by deployment. This credential is configured by the deployment and cannot be changed here.')}</small>}</label></div>
              <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void discoverWorkspaces()} disabled={values.private_local_mode || discoveringWorkspaces || !values.jira_base_url || !values.jira_email || (!token && !values.jira_token_configured && !values.jira_token_managed_by_file)}>{discoveringWorkspaces ? t('Loading service desks…') : t('Find service desks')}</button><button className="setup-manual-toggle" type="button" disabled={values.private_local_mode} onClick={() => setManualIds((current) => !current)}>{manualIds ? t('Choose from Jira instead') : t('Enter IDs manually')}</button></div>
              {manualIds
                ? <div className="setup-two"><label>{t('Service desk ID')}<input disabled={values.private_local_mode} inputMode="numeric" value={values.jira_service_desk_id} onChange={setField('jira_service_desk_id')} placeholder="1" /></label><label>{t('Queue ID')}<input disabled={values.private_local_mode} inputMode="numeric" value={values.jira_queue_id} onChange={setField('jira_queue_id')} placeholder="5" /></label></div>
                : <div className="setup-two"><label>{t('Service desk')}<select value={values.jira_service_desk_id} onChange={(event) => void selectWorkspace(event.target.value)} disabled={values.private_local_mode || !workspaces.length || discoveringQueues}><option value="">{discoveringQueues ? t('Loading queues…') : workspaces.length ? t('Choose a service desk') : t('Find service desks first')}</option>{values.jira_service_desk_id && !workspaces.some((item) => item.id === values.jira_service_desk_id) && <option value={values.jira_service_desk_id}>{t('Saved selection · ')}{values.jira_service_desk_id}</option>}{workspaces.map((item) => <option key={item.id} value={item.id}>{item.name}{item.key ? ` · ${item.key}` : ''}</option>)}</select></label><label>{t('Queue')}<select value={values.jira_queue_id} onChange={(event) => update('jira_queue_id', event.target.value)} disabled={values.private_local_mode || !queues.length}><option value="">{queues.length ? t('Choose a queue') : t('Choose a service desk first')}</option>{values.jira_queue_id && !queues.some((item) => item.id === values.jira_queue_id) && <option value={values.jira_queue_id}>{t('Saved selection · ')}{values.jira_queue_id}</option>}{queues.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label></div>}
              <small className="setup-help">{t('The token is written only to this machine’s ignored .env file. It is never sent back to the browser.')}</small>
            </section>}
            {currentStep === 0 && <section className="setup-card"><div className="setup-card-title"><span>02</span><div><h3>{t('ServiceNow · read only')}</h3><p>{t('Connect an instance, select an assignment group, then import incidents for review.')}</p></div></div>
              <label>{t('ServiceNow instance URL')}<input disabled={values.private_local_mode} value={values.servicenow_base_url} onChange={(event) => { update('servicenow_base_url', event.target.value); setServiceNowCheckMessage('') }} placeholder="https://example.service-now.com" autoComplete="url" /></label>
              <div className="setup-two"><label>{t('OAuth client ID')}<input disabled={values.private_local_mode} value={values.servicenow_client_id} onChange={(event) => { update('servicenow_client_id', event.target.value); setServiceNowCheckMessage('') }} autoComplete="username" /></label><label>{t('OAuth client secret')}<input disabled={values.private_local_mode || values.servicenow_client_secret_managed_by_file} type="password" value={serviceNowSecret} onChange={(event) => { setServiceNowSecret(event.target.value); setServiceNowCheckMessage('') }} placeholder={values.servicenow_client_secret_configured ? t('Saved locally — leave blank to keep') : t('Paste ServiceNow OAuth secret')} autoComplete="new-password" />{values.servicenow_client_secret_managed_by_file && <small className="setup-help">{t('Managed by deployment. This credential is configured by the deployment and cannot be changed here.')}</small>}</label></div>
              <div className="setup-two"><label>{t('Assignment group')}<select disabled={values.private_local_mode || !serviceNowGroups.length} value={values.servicenow_assignment_group_sys_id} onChange={(event) => { update('servicenow_assignment_group_sys_id', event.target.value); setServiceNowCheckMessage('') }}><option value="">{serviceNowGroups.length ? t('Choose an assignment group') : t('Discover groups first')}</option>{values.servicenow_assignment_group_sys_id && !serviceNowGroups.some((item) => item.id === values.servicenow_assignment_group_sys_id) && <option value={values.servicenow_assignment_group_sys_id}>{values.servicenow_assignment_group_sys_id}</option>}{serviceNowGroups.map((group) => <option key={group.id} value={group.id}>{group.name}</option>)}</select></label><label>{t('Incident table')}<input disabled={values.private_local_mode} value={values.servicenow_incident_table} onChange={(event) => { update('servicenow_incident_table', event.target.value); setServiceNowCheckMessage('') }} placeholder="incident" /></label></div>
              <label>{t('OAuth scope (optional)')}<input disabled={values.private_local_mode} value={values.servicenow_oauth_scope} onChange={(event) => { update('servicenow_oauth_scope', event.target.value); setServiceNowCheckMessage('') }} /></label>
              <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void discoverServiceNowGroups()} disabled={values.private_local_mode || discoveringServiceNowGroups || !values.servicenow_base_url || !values.servicenow_client_id || (!serviceNowSecret && !values.servicenow_client_secret_configured && !values.servicenow_client_secret_managed_by_file)}>{discoveringServiceNowGroups ? t('Loading assignment groups…') : t('Find assignment groups')}</button><button className="setup-discover-button" type="button" onClick={() => void checkServiceNowConnection()} disabled={values.private_local_mode || checkingServiceNow || !values.servicenow_base_url || !values.servicenow_client_id || !values.servicenow_assignment_group_sys_id || (!serviceNowSecret && !values.servicenow_client_secret_configured && !values.servicenow_client_secret_managed_by_file)}>{checkingServiceNow ? t('Checking ServiceNow…') : t('Check ServiceNow connection')}</button>{serviceNowCheckMessage && <span className="setup-inline-status" role="status">{serviceNowCheckMessage}</span>}</div>
              <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('This connector only reads incidents. Public replies and updates are disabled. Credentials stay in this runner’s local ignored .env file.')}</div>
            </section>}
            {currentStep === 1 && <section className="setup-card"><div className="setup-card-title"><span>02</span><div><h3>{t('Approved knowledge')}</h3><p>{t('Choose a local allowlisted folder or a read-only Confluence Cloud source.')}</p></div></div>
              <label>{t('Knowledge source')}<select value={values.knowledge_provider} onChange={(event) => { const provider = event.target.value as 'local' | 'confluence'; update('knowledge_provider', provider); if (provider === 'local') update('confluence_ticket_search_allowed', false); setConfluenceCheckMessage('') }}><option value="local">{t('Local approved folder')}</option><option value="confluence" disabled={values.private_local_mode}>{t('Confluence Cloud · read-only')}</option></select></label>
              {values.knowledge_provider === 'local' ? <>
                <label>{t('Knowledge directory')}<input value={values.knowledge_dir} onChange={(event) => { setField('knowledge_dir')(event); setKnowledgeCheckMessage('') }} placeholder="C:\\support\\approved-runbooks" /></label>
                <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void checkLocalKnowledge()} disabled={checkingKnowledge || !values.knowledge_dir.trim()}>{checkingKnowledge ? t('Checking approved files…') : t('Check knowledge folder')}</button>{knowledgeCheckMessage && <span className="setup-inline-status" role="status">{knowledgeCheckMessage}</span>}</div>
                <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('Only explicitly allowlisted Markdown and text sources are used for ticket evidence.')}</div>
                <details className="setup-manifest-help">
                  <summary>{t('Show the required approval manifest')}</summary>
                  <p>{t('Create .support-workflow-approved-sources.json in this folder. Every source needs an approved relative Markdown or text path, approval status, owner, a timezone-aware ISO 8601 approval timestamp, and an evidence reference.')}</p>
                  <small>{t('Replace every example value with a real approval record; this sample grants no approval by itself.')}</small>
                  <pre>{`{
  "version": 1,
  "approved_sources": [
    {
      "path": "runbooks/access-reset.md",
      "approval_status": "approved",
      "owner_ref": "support-team",
      "approved_at": "2026-11-27T12:00:00Z",
      "approval_evidence_ref": "change-record-123"
    }
  ]
}`}</pre>
                </details>
              </> : <>
                <div className="setup-two"><label>{t('Confluence Cloud site')}<input value={values.confluence_base_url} onChange={(event) => { update('confluence_base_url', event.target.value); update('confluence_ticket_search_allowed', false); setConfluenceCheckMessage('') }} placeholder="https://example.atlassian.net" autoComplete="url" /></label><label>{t('Account email')}<input value={values.confluence_email} onChange={(event) => { update('confluence_email', event.target.value); update('confluence_ticket_search_allowed', false); setConfluenceCheckMessage('') }} placeholder="agent@example.com" autoComplete="username" /></label></div>
                <label>{t('Confluence API token')}<input disabled={values.confluence_api_token_managed_by_file} type="password" value={confluenceToken} onChange={(event) => { setConfluenceToken(event.target.value); update('confluence_ticket_search_allowed', false); setConfluenceCheckMessage('') }} placeholder={values.confluence_api_token_configured ? t('Saved locally — leave blank to keep') : t('Paste a Confluence API token')} autoComplete="new-password" />{values.confluence_api_token_managed_by_file && <small className="setup-help">{t('Managed by deployment. This credential is configured by the deployment and cannot be changed here.')}</small>}</label>
                <label>{t('Allowed space keys')}<input value={values.confluence_space_keys} onChange={(event) => { update('confluence_space_keys', event.target.value.toUpperCase()); update('confluence_ticket_search_allowed', false); setConfluenceCheckMessage('') }} placeholder="HELP, ITOPS" /><small className="setup-help">{t('Comma-separated keys limit searches to the selected spaces.')}</small></label>
                <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void checkConfluenceConnection()} disabled={values.private_local_mode || checkingConfluence || !values.confluence_base_url || !values.confluence_email || !values.confluence_space_keys || (!confluenceToken && !values.confluence_api_token_configured && !values.confluence_api_token_managed_by_file)}>{checkingConfluence ? t('Checking Confluence…') : t('Check Confluence connection')}</button>{confluenceCheckMessage && <span className="setup-inline-status" role="status">{confluenceCheckMessage}</span>}</div>
                <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('Connection check sends no ticket text. During triage, up to eight minimized search terms derived from the ticket are sent to Confluence. These terms are not anonymized and may include names or sensitive words. Page content is treated as untrusted evidence.')}</div>
                <label className="setup-checkbox"><input type="checkbox" checked={values.confluence_ticket_search_allowed} onChange={(event) => update('confluence_ticket_search_allowed', event.target.checked)} /> {t('I approve sending minimized ticket search terms to this Confluence site and the selected spaces')}</label>
                <small className="setup-help">{t('The API token stays in this machine’s ignored .env file. Saving does not contact Confluence; the connection check runs only when clicked.')}</small>
              </>}
            </section>}
            {currentStep === 2 && <section className="setup-card"><div className="setup-card-title"><span>03</span><div><h3>{t('Model provider')}</h3><p>{t('Choose a local model or bring a provider key. Saving settings does not call the model.')}</p></div></div>
              <label>{t('Provider')}<select value={values.model_provider} onChange={(event) => { update('model_provider', event.target.value); update('external_model_disclosure_accepted', false); setModelKey(''); setModelCheckMessage(''); setModelCheckFingerprint(''); setResult('') }}>
                <option value="demo">{t('Demo · synthetic responses')}</option>
                <option value="openai-compatible" disabled={values.private_local_mode}>{t('OpenAI-compatible API · includes Groq')}</option>
                <option value="anthropic" disabled={values.private_local_mode}>{t('Anthropic API')}</option>
                <option value="ollama-local">{t('Ollama · this machine')}</option>
              </select></label>
              <label>{t('Model name')}<input value={values.model_name} onChange={setField('model_name')} placeholder={values.model_provider === 'demo' ? t('Synthetic workflow model') : t('Provider model identifier')} /></label>
              <label>{t('Maximum generated tokens per request')}<input type="number" min={128} max={2048} step={64} value={values.max_model_output_tokens} onChange={setField('max_model_output_tokens')} /></label>
              <small className="setup-help">{t('Caps the generated response for each model request. Lower values can reduce provider usage, but may truncate a draft or review.')}</small>
              <label>{t('Maximum prompt content per model request (bytes)')}<input type="number" min={4096} max={524288} step={4096} value={values.max_model_input_bytes} onChange={setField('max_model_input_bytes')} /></label>
              <small className="setup-help">{t('Hard limit on the UTF-8 size of system instructions, ticket text, and retrieved evidence sent in a single provider request. Oversized prompts are rejected before sending. This is a size limit, not an exact token or cost estimate.')}</small>
              <label>{t('Maximum provider request attempts per workflow run')}<input type="number" min={1} max={40} value={values.max_model_calls_per_run} onChange={setField('max_model_calls_per_run')} /></label>
              <small className="setup-help">{t('Hard limit for provider request attempts across draft preparation and human edit reviews, including bounded retries. Exact token totals and provider charges are not measured here.')}</small>
              <label>{t('Maximum provider request attempts per workspace day (UTC)')}<input type="number" min={1} max={10000} value={values.max_model_calls_per_day} onChange={setField('max_model_calls_per_day')} /></label>
              <small className="setup-help">{t('Daily workspace cap counts each provider request attempt, including bounded retries. A reservation can be consumed if the runner stops before sending it; token charges are not measured.')}</small>
              <div className="setup-notice subtle-notice" role="status">{values.workspace_model_usage.available ? <>{t('Workspace provider request attempts reserved today')}: {values.workspace_model_usage.reserved} / {values.workspace_model_usage.limit} ({t('UTC')})</> : t('Workspace model usage is unavailable while runner storage is not ready.')}</div>
              {(values.model_provider === 'openai-compatible' || values.model_provider === 'ollama-local') && <label>{t('API base URL')}<input value={values.model_base_url} onChange={(event) => { if (event.target.value !== values.model_base_url) { update('external_model_disclosure_accepted', false); setModelKey('') } setField('model_base_url')(event) }} placeholder={values.model_provider === 'ollama-local' ? (values.ollama_compose_endpoint_enabled ? 'http://127.0.0.1:11434 or http://ollama:11434' : 'http://127.0.0.1:11434') : 'https://api.groq.com/openai/v1'} /></label>}
              {(values.model_provider === 'openai-compatible' || values.model_provider === 'anthropic') && <>
                <label>{t('Model API key')}<input disabled={values.model_api_key_managed_by_file} type="password" value={modelKey} onChange={(event) => { setModelKey(event.target.value); setClearModelKey(false); setModelCheckMessage(''); setModelCheckFingerprint(''); setResult('') }} placeholder={values.model_api_key_configured && savedKeyMatchesTarget ? t('Saved locally — leave blank to keep') : t('Enter a key for this provider and endpoint')} autoComplete="new-password" />{values.model_api_key_managed_by_file && <small className="setup-help">{t('Managed by deployment. This credential is configured by the deployment and cannot be changed here.')}</small>}</label>
                {values.model_api_key_configured && <>
                  <label className="setup-checkbox"><input type="checkbox" checked={clearModelKey} disabled={values.model_api_key_managed_by_file || values.model_provider === 'openai-compatible' || values.model_provider === 'anthropic'} onChange={(event) => { setClearModelKey(event.target.checked); setModelKey('') }} /> {t('Remove saved model API key')}</label>
                  {(values.model_provider === 'openai-compatible' || values.model_provider === 'anthropic') && <small className="setup-help">{t('Switch to Demo or Ollama before removing the key used by the selected API provider.')}</small>}
                </>}
                <label className="setup-checkbox"><input type="checkbox" checked={values.external_model_disclosure_accepted} onChange={(event) => update('external_model_disclosure_accepted', event.target.checked)} /> {t('I understand that the selected external model provider will receive ticket content needed for a run')}</label>
                <div className="setup-notice"><CircleAlert size={15} /> {t('Live requests are not sent while saving. The selected external model receives ticket content when you start a workflow or ask it to review a human edit; review provider terms and data policy first.')}</div>
              </>}
              {values.model_provider === 'ollama-local' && <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t(values.ollama_compose_endpoint_enabled ? 'Ollama accepts loopback or the private Compose service at ollama:11434. Ticket content stays on this host and is sent only to that configured local model.' : 'Only a loopback Ollama URL is accepted. Ticket content stays on this machine when the runtime uses this local provider.')}</div>}
              {values.model_provider === 'demo' && <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('Demo mode uses synthetic responses and does not call an external model.')}</div>}
              <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void checkModelConnection()} disabled={checkingModel || (values.private_local_mode && !['demo', 'ollama-local'].includes(values.model_provider))}>{checkingModel ? t('Checking model…') : t('Check model connection')}</button>{modelCheckMessage && <span className="setup-inline-status" role="status">{modelCheckMessage}</span>}</div>
              <small className="setup-help">{t('The connection check sends the model name and, for a remote provider, its API key to that provider. It uses an availability request only; no prompt or ticket content is sent and no inference runs.')}</small>
              <small className="setup-help">{t('API keys are written to this machine’s ignored .env file and are never returned to the browser. This local setup is not the hosted runner secret store.')}</small>
              <h4>{t('Optional review models')}</h4>
              <p className="setup-help">{t('Configure separate models for the council and independent judge. Each remote model receives ticket content when its review step runs.')}</p>
              {values.secondary_model_profiles.map((profile) => <div className="setup-secondary-profile" key={profile.id}>
                <h4>{t(profile.id === 'council' ? 'Council review' : 'Independent judge')}</h4>
                <div className="setup-two">
                  <label>{t('Provider')}<select value={profile.provider} disabled={values.private_local_mode || profile.api_key_managed_by_file} onChange={(event) => updateSecondaryProfile(profile.id, { provider: event.target.value, base_url: event.target.value === 'anthropic' ? '' : profile.base_url })}>
                    <option value="">{t('Not configured')}</option>
                    <option value="openai-compatible">{t('OpenAI-compatible API')}</option>
                    <option value="anthropic">{t('Anthropic API')}</option>
                  </select></label>
                  <label>{t('Model name')}<input value={profile.model} disabled={values.private_local_mode || profile.api_key_managed_by_file} onChange={(event) => updateSecondaryProfile(profile.id, { model: event.target.value })} placeholder={t('Provider model identifier')} /></label>
                </div>
                {profile.provider === 'openai-compatible' && <label>{t('API base URL')}<input value={profile.base_url} disabled={values.private_local_mode || profile.api_key_managed_by_file} onChange={(event) => updateSecondaryProfile(profile.id, { base_url: event.target.value })} placeholder="https://api.groq.com/openai/v1" /></label>}
                {profile.provider && <>
                  <label>{t('Model API key')}<input type="password" value={secondaryModelKeys[profile.id]} disabled={values.private_local_mode || profile.api_key_managed_by_file} onChange={(event) => { setSecondaryModelKeys((current) => ({ ...current, [profile.id]: event.target.value })); setSecondaryModelCheckMessages((current) => ({ ...current, [profile.id]: '' })) }} placeholder={profile.api_key_configured ? t('Saved locally — leave blank to keep') : t('Enter a key for this provider and endpoint')} autoComplete="new-password" /></label>
                  {profile.api_key_managed_by_file && <small className="setup-help">{t('Managed by deployment. This credential is configured by the deployment and cannot be changed here.')}</small>}
                  <div className="setup-discovery-actions"><button className="setup-discover-button" type="button" onClick={() => void checkSecondaryModelConnection(profile)} disabled={values.private_local_mode || checkingSecondaryProfiles[profile.id] || !profile.model || (!profile.api_key_configured && !profile.api_key_managed_by_file && !secondaryModelKeys[profile.id])}>{checkingSecondaryProfiles[profile.id] ? t('Checking model…') : t('Check model connection')}</button>{secondaryModelCheckMessages[profile.id] && <span className="setup-inline-status" role="status">{secondaryModelCheckMessages[profile.id]}</span>}</div>
                  <small className="setup-help">{t('This check sends the model name and API key to the provider for an availability request only. It sends no prompt or ticket content and does not run inference.')}</small>
                  <label className="setup-checkbox"><input type="checkbox" checked={profile.external_ticket_disclosure_accepted} disabled={values.private_local_mode} onChange={(event) => updateSecondaryProfile(profile.id, { external_ticket_disclosure_accepted: event.target.checked })} /> {t('I understand that this review model provider will receive ticket content')}</label>
                  <div className="setup-notice subtle-notice"><CircleAlert size={15} /> {t('Saving only stores the profile locally. The model is contacted only when its review step runs.')}</div>
                </>}
                {profile.api_key_managed_by_file && <small className="setup-help">{t('This profile is managed by deployment configuration.')}</small>}
                {(profile.provider || profile.model || profile.api_key_configured) && !profile.api_key_managed_by_file && <button className="setup-manual-toggle" type="button" onClick={() => { updateSecondaryProfile(profile.id, { provider: '', model: '', base_url: '', external_ticket_disclosure_accepted: false }); setSecondaryModelKeys((current) => ({ ...current, [profile.id]: '' })) }}>{t('Remove profile')}</button>}
              </div>)}
              {values.private_local_mode && <small className="setup-help">{t('Secondary remote review models are disabled in private local mode.')}</small>}
            </section>}
            {currentStep === 3 && <section className="setup-card setup-rules"><div className="setup-card-title"><span>04</span><div><h3>{t('Triage and escalation rules')}</h3><p>{t('Add comma-separated phrases to the built-in signals; matches set a provisional tier. Other tickets default to N2 investigation.')}</p></div></div>
              <label>{t('N1 · documented how-to or routine support')}<textarea rows={2} value={values.n1_keywords} onChange={setField('n1_keywords')} placeholder="how do i, how to, password reset, setup instructions, where can i" /></label>
              <label>{t('N3+ · immediate specialist review')}<textarea rows={3} value={values.n3_plus_keywords} onChange={setField('n3_plus_keywords')} placeholder="security incident, data loss, production outage, phishing" /></label>
              <label>{t('N3 · recurring or engineering review')}<textarea rows={3} value={values.n3_keywords} onChange={setField('n3_keywords')} placeholder="repeated, recurring, multiple users, regression, crash, bug" /></label>
              <div className="setup-notice subtle-notice"><CircleAlert size={15} /> {t('Rules are advisory classification. They do not trigger remediation or skip human review.')}</div>
              <h4>{t('Automatic intake')}</h4>
              <label>{t('Workflow for automatic intake')}<select value={values.auto_triage_workflow_id} onChange={(event) => { setValues((current) => ({ ...current, auto_triage_workflow_id: event.target.value })); setResult('') }}>
                <option value="">{t('Choose a published workflow')}</option>
                {workflowOptions.filter((workflow) => workflow.published_version !== null).map((workflow) => <option key={workflow.id} value={workflow.id}>{workflow.name} · v{workflow.published_version}</option>)}
              </select></label>
              {!workflowOptions.some((workflow) => workflow.published_version !== null) && <small className="setup-help">{t('Publish a supported workflow before selecting it for automatic intake.')}</small>}
              <div className="setup-readiness" aria-live="polite">
                <div className="setup-readiness-heading"><strong>{t('Activation readiness')}</strong><button className="setup-manual-toggle" type="button" onClick={() => void refreshReadiness()} disabled={refreshingReadiness}>{refreshingReadiness ? t('Refreshing…') : t('Refresh checks')}</button></div>
                {readiness ? <ul>{readiness.checks.map((check) => <li key={check.id} className={check.ready ? 'ready' : 'pending'}><span aria-hidden="true">{check.ready ? '✓' : '○'}</span><div><strong>{t(check.label_key)}</strong><small>{t(check.detail_key)}</small>{!check.ready && check.id !== 'published_workflow_test' && <button className="setup-readiness-action" type="button" onClick={() => setCurrentStep(check.id === 'jira_queue' ? 0 : check.id === 'approved_knowledge' ? 1 : 2)}>{t(check.id === 'jira_queue' ? 'Review ticket source' : check.id === 'approved_knowledge' ? 'Review knowledge source' : 'Review model provider')}</button>}{!check.ready && check.id === 'published_workflow_test' && onOpenWorkflows && <button className="setup-readiness-action" type="button" disabled={saving} onClick={() => void save(undefined, true)}>{saving ? t('Saving settings…') : t('Save settings and open workflow canvas')}</button>}</div></li>)}</ul> : <p>{t('Readiness checks are unavailable. Refresh them before enabling automatic intake.')}</p>}
              </div>
              <label className="setup-checkbox"><input type="checkbox" checked={values.auto_triage_new_tickets} disabled={!readiness?.can_activate_auto_intake && !values.auto_triage_new_tickets} onChange={setField('auto_triage_new_tickets')} /> {t('Automatically draft triage for tickets arriving after setup is enabled')}</label>
              {!readiness?.can_activate_auto_intake && !values.auto_triage_new_tickets && <small className="setup-help">{t('Complete every activation check before enabling automatic intake.')}</small>}
              <div className="setup-two"><label>{t('Poll interval (seconds)')}<input type="number" min={15} max={900} value={values.poll_interval_seconds} onChange={setField('poll_interval_seconds')} /></label><label>{t('Draft limit per poll')}<input type="number" min={1} max={10} value={values.max_auto_triage_per_poll} onChange={setField('max_auto_triage_per_poll')} /></label></div>
              <p className="setup-help">{t('Automatic intake creates drafts only. It never approves or publishes a reply.')}</p>
            </section>}
            {currentStep === 4 && <section className="setup-card"><div className="setup-card-title"><span>05</span><div><h3>{t('Runner connection')}</h3><p>{t('Optionally connect this installation to its workspace control plane using an enrollment credential.')}</p></div></div>
              <div className="setup-two"><label>{t('Control-plane URL')}<input readOnly value={values.control_plane_api_url || t('Not configured on this runner')} /></label><label>{t('Enrolled runner ID')}<input readOnly value={values.runner_id || t('Not configured on this runner')} /></label></div>
              {(!values.control_plane_api_url || !values.runner_id) && <div className="setup-notice"><CircleAlert size={15} /> {t('Set SUPPORT_CONTROL_PLANE_API_URL and SUPPORT_RUNNER_ID in this runner’s local deployment configuration, then restart it. An Owner or Admin can issue the one-time credential in the workspace console.')}</div>}
              <label>{t('One-time runner enrollment credential')}<input type="password" value={runnerHeartbeatToken} onChange={(event) => { setRunnerHeartbeatToken(event.target.value); setClearRunnerHeartbeatToken(false) }} placeholder={values.runner_heartbeat_token_configured ? t('Credential saved locally — leave blank to keep') : t('Paste the credential issued by the control plane')} autoComplete="new-password" maxLength={128} disabled={!values.control_plane_api_url || !values.runner_id} /></label>
              {values.runner_heartbeat_token_configured && <label className="setup-checkbox"><input type="checkbox" checked={clearRunnerHeartbeatToken} onChange={(event) => { setClearRunnerHeartbeatToken(event.target.checked); setRunnerHeartbeatToken('') }} /> {t('Disconnect this runner from the control plane')}</label>}
              <label>{t('Heartbeat interval (seconds)')}<input type="number" min={30} max={3600} value={values.runner_heartbeat_interval_seconds} onChange={setField('runner_heartbeat_interval_seconds')} /></label>
              <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('The credential is stored only in this machine’s ignored .env file. Heartbeats send the runner ID and credential. Audit sync sends allowlisted run and case IDs, lifecycle timestamps, status and decision metadata to this workspace control plane; it never sends ticket text, drafts, evidence, API keys, or lease tokens.')}</div>
              <p className="setup-inline-status" role="status">{t('Runner connection status')}: {t(values.runner_heartbeat.status)}{values.runner_heartbeat.last_success_at ? ` · ${t('Last seen')} ${new Date(values.runner_heartbeat.last_success_at).toLocaleString(locale)}` : ''}</p>
              {values.runner_heartbeat.last_error && <p className="setup-help">{t(values.runner_heartbeat.last_error)}</p>}
              <p className="setup-inline-status" role="status">{t('Audit event delivery')}: {t(values.runner_audit_dispatch.status)}{values.runner_audit_dispatch.last_success_at ? ` · ${t('Last sent')} ${new Date(values.runner_audit_dispatch.last_success_at).toLocaleString(locale)}` : ''}{values.runner_audit_dispatch.claimed ? ` · ${values.runner_audit_dispatch.delivered}/${values.runner_audit_dispatch.claimed}` : ''}</p>
              {values.runner_audit_dispatch.last_error && <p className="setup-help">{t(values.runner_audit_dispatch.last_error)}</p>}
              {!values.runner_audit_outbox.available && <p className="setup-help">{t('Audit queue counts could not be loaded.')}</p>}
              {values.runner_audit_outbox.available && values.runner_audit_outbox.paused > 0 && <div className="setup-notice"><CircleAlert size={15} /><span>{values.runner_audit_outbox.paused} {t('audit events are paused after an authorization failure. Repair or re-enroll this runner first; the saved events will not be discarded.')}</span><button className="setup-readiness-action" type="button" disabled={resumingAudit} onClick={() => void resumeAuditDelivery()}>{resumingAudit ? t('Resuming…') : t('Resume paused events')}</button></div>}
              <small className="setup-help">{t('Only allowlisted workflow audit metadata is delivered. Tickets, drafts, model prompts, and secrets are excluded.')}</small>
            </section>}
            {currentStep === 5 && <section className="setup-card setup-review-card"><div className="setup-card-title"><span>✓</span><div><h3>{t('Configuration summary')}</h3><p>{t('Review these choices before saving. Saving stores local settings; it does not publish or send a support reply.')}</p></div></div>
              <label>{t('Private checkpoint retention (hours)')}<input type="number" min={1} max={24} value={values.private_run_checkpoint_retention_hours} onChange={setField('private_run_checkpoint_retention_hours')} /></label>
              <small className="setup-help">{t('Private resume checkpoints can contain ticket-derived text. This setting is limited to 1–24 hours. Shortening it expires older checkpoints immediately; increasing it only affects new checkpoints. Ticket and run history retention is separate.')}</small>
              <section className="retention-preview-panel" aria-labelledby="retention-preview-title">
                <div className="retention-preview-heading"><div><h3 id="retention-preview-title">{t('Support content retention preview')}</h3><p>{t('Estimate which locally stored ticket and run payloads would qualify for a proposed period.')}</p></div></div>
                <div className="retention-preview-controls"><label>{t('Proposed retention period (days)')}<input type="number" min={1} max={3650} step={1} inputMode="numeric" value={retentionDaysDraft} onChange={(event) => { setRetentionDaysDraft(event.target.value); setRetentionPreview(null); setRetentionPreviewError('') }} aria-describedby="retention-preview-help" /></label><button className="setup-discover-button" type="button" onClick={() => void previewContentRetention()} disabled={loadingRetentionPreview || !retentionDaysDraft}>{loadingRetentionPreview ? t('Calculating preview…') : t('Preview candidates')}</button></div>
                <small id="retention-preview-help" className="setup-help">{t('Owner/Admin only. Save a proposed period; enforcement remains disabled.')}</small>
                <div className="retention-preview-controls"><button className="setup-discover-button" type="button" onClick={() => void saveProposedRetentionPolicy()} disabled={!retentionPolicy || savingRetentionPolicy}>{savingRetentionPolicy ? t('Saving proposed period…') : t('Save proposed period')}</button><span className="setup-help">{retentionPolicy ? `${t('Policy version')} ${retentionPolicy.version} · ${t('Disabled; preview only')}` : t('Loading retention policy…')}</span></div>
                <div className="setup-notice subtle-notice"><ShieldCheck size={15} /> {t('Saving records a disabled proposal only. No data is deleted or scheduled for deletion. Preview returns aggregate counts only; ticket text, drafts, and identifiers are not returned.')}</div>
                {retentionMetadataReport && <section className="retention-metadata-report" aria-labelledby="retention-metadata-title">
                  <div><strong id="retention-metadata-title">{t('Stored date coverage')}</strong><time dateTime={retentionMetadataReport.generated_at}>{new Date(retentionMetadataReport.generated_at).toLocaleString(locale)}</time></div>
                  <p>{t('Workspace-scoped counts of available date fields. Missing closure or terminal dates may be expected for open records and do not make them eligible for deletion.')}</p>
                  {(['tickets', 'runs'] as const).map((kind) => <section key={kind} aria-label={t(kind === 'tickets' ? 'Ticket records' : 'Run records')}><strong>{t(kind === 'tickets' ? 'Ticket records' : 'Run records')} · {new Intl.NumberFormat(locale).format(retentionMetadataReport[kind].total)}</strong><ul>{Object.entries(retentionMetadataReport[kind]).filter(([field]) => field.endsWith('_present') || field.endsWith('_missing')).map(([field, count]) => <li key={field}><span>{t(field)}</span><b>{new Intl.NumberFormat(locale).format(count)}</b></li>)}</ul></section>)}
                </section>}
                {retentionMetadataError && <p className="retention-preview-error" role="status">{retentionMetadataError}</p>}
                {retentionPolicyError && <p className="retention-preview-error" role="alert">{retentionPolicyError}</p>}
                {retentionPolicyEvents.length > 0 && <div className="retention-policy-history"><strong>{t('Recent policy changes')}</strong><ul>{retentionPolicyEvents.map((event) => <li key={event.version}><span>v{event.version} · {event.retention_days === null ? t('No proposed period') : `${event.retention_days} ${t('days')}`}</span><time dateTime={event.occurred_at}>{new Date(event.occurred_at).toLocaleString(locale)}</time></li>)}</ul></div>}
                {retentionPreviewError && <p className="retention-preview-error" role="alert">{retentionPreviewError}</p>}
                {loadingRetentionPreview && <p className="retention-preview-status" role="status">{t('Counting eligible and protected records…')}</p>}
                {retentionPreview && <div className="retention-preview-result" aria-live="polite">
                  <p>{t('Cutoff')}: <time dateTime={retentionPreview.cutoff_at}>{new Date(retentionPreview.cutoff_at).toLocaleString(locale)}</time></p>
                  <div className="retention-preview-counts">
                    {(['tickets', 'runs'] as const).map((kind) => <section key={kind} aria-label={t(kind === 'tickets' ? 'Ticket records' : 'Run records')}><strong>{t(kind === 'tickets' ? 'Ticket records' : 'Run records')}</strong><dl><div><dt>{t('Eligible')}</dt><dd>{new Intl.NumberFormat(locale).format(retentionPreview[kind].eligible)}</dd></div><div><dt>{t('Protected')}</dt><dd>{new Intl.NumberFormat(locale).format(retentionPreview[kind].protected)}</dd></div><div><dt>{t('Unclassifiable')}</dt><dd>{new Intl.NumberFormat(locale).format(retentionPreview[kind].unclassifiable)}</dd></div></dl><ul>{Object.entries(retentionPreview[kind].reasons).map(([reason, count]) => <li key={reason}><span>{t(reason)}</span><b>{new Intl.NumberFormat(locale).format(count)}</b></li>)}</ul></section>)}
                  </div>
                </div>}
              </section>
              <dl className="setup-review-list">
                <div><dt>{t('Ticket source')}</dt><dd>{ticketSummary}</dd></div>
                <div><dt>{t('Approved knowledge')}</dt><dd>{knowledgeSummary}</dd></div>
                <div><dt>{t('Model provider')}</dt><dd>{modelNameSummary}<small>{modelConnectionSummary}</small></dd></div>
                <div><dt>{t('Automatic intake summary')}</dt><dd>{automaticIntakeSummary} · {values.poll_interval_seconds}s · {values.max_auto_triage_per_poll} {t('tickets per poll')}<small>{t('Automatic intake creates drafts only. It never approves or publishes a reply.')}</small></dd></div>
                <div><dt>{t('Triage and escalation rules')}</dt><dd>{configuredRuleCount ? `${configuredRuleCount} ${t('Rules configured')}` : t('No custom phrases')}</dd></div>
                <div><dt>{t('Runner connection')}</dt><dd>{values.runner_heartbeat_token_configured && !clearRunnerHeartbeatToken || Boolean(runnerHeartbeatToken) ? t(values.runner_heartbeat.status) : t('Not connected')}</dd></div>
              </dl>
              <section className="retention-policy-history" aria-label={t('Recent configuration changes')}>
                <strong>{t('Recent configuration changes')}</strong>
                <p className="setup-help">{t('Only changed connection and policy categories are stored; credentials and setting values are never included.')}</p>
                {!values.configuration_audit_available
                  ? <p className="setup-help" role="status">{t('Configuration audit is not available in the current runner storage.')}</p>
                  : values.configuration_audit_events.length === 0
                    ? <p className="setup-help">{t('No saved configuration changes.')}</p>
                    : <ul>{values.configuration_audit_events.map((event) => <li key={event.event_id}>
                      <span>{event.changed_scopes.map((scope) => t(scope)).join(' · ')}{event.actor_role ? ` · ${t(event.actor_role)}` : ` · ${t('Local operator')}`}</span>
                      <time dateTime={event.occurred_at}>{new Date(event.occurred_at).toLocaleString(locale)}</time>
                    </li>)}</ul>}
              </section>
              <div className="setup-notice"><ShieldCheck size={15} /> {t('This local prototype saves setup values to its local .env file. External model calls happen when you start a workflow or ask the model to review a human edit.')}</div>
              {readiness && <div className="setup-readiness-summary" role="status">{readiness.can_activate_auto_intake ? t('Automatic intake prerequisites are satisfied.') : t('Automatic intake is blocked until all readiness checks pass.')}</div>}
            </section>}
          </div>
          {error && <div className="setup-feedback error" role="alert">{t(error)}</div>}
          {result && <div className="setup-feedback success" role="status"><CheckCircle2 size={16} /> {result}</div>}
          <div className="setup-actions"><span>{currentStep === 5 ? t('Review settings') : `${t('Step')} ${currentStep + 1} ${t('of')} ${stepTitles.length}`}</span><div className="setup-wizard-buttons"><button className="quiet-button" type="button" onClick={onClose}>{t('Cancel')}</button>{currentStep > 0 && <button className="quiet-button" type="button" onClick={() => setCurrentStep((step) => Math.max(0, step - 1))}>{t('Back')}</button>}{currentStep < 5 ? <button className="primary-button" type="button" onClick={() => setCurrentStep((step) => Math.min(5, step + 1))}>{t('Continue')}</button> : <button className="primary-button" type="submit" disabled={saving}>{saving ? t('Saving settings…') : t('Review & save')}</button>}</div></div>
        </>}
      </form>
    </div>
  )
}
