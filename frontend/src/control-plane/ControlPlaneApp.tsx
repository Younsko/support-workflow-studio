import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity, ArrowRight, Check, ChevronDown, Copy, ExternalLink, KeyRound, LogOut,
  MailPlus, RefreshCw, ShieldCheck, UserRoundPlus, Users, X,
} from 'lucide-react'
import { canManageRunner, hasRecentHeartbeat, runnerAppAccess, selectSetupRunner, selectableRunnersForRole } from './runnerSelection'
import { summarizeRunnerActivity } from './activitySummary.mjs'
import { parseRunnerContinuation, type RunnerContinuation } from './runnerContinuation'
import { fetchWithBrowserSessionRefresh } from './sessionRefresh.mjs'
import { addOidcAudienceParameter } from './oidcAudienceParameter.mjs'
import {
  RUNNER_HANDOFF_CREDENTIAL,
  validRunnerHandoffReadyMessage,
  type RunnerHandoffBinding,
} from '../runnerHandoff'
import './control-plane.css'

type Locale = 'en' | 'fr'
type Role = 'Owner' | 'Admin' | 'Builder' | 'Operator' | 'Approver' | 'Viewer'
type Workspace = { id: string; name: string; slug: string; role: Role; created_at: string }
type Member = { subject: string; audit_subject_id: string; email: string; role: Role; created_at: string }
type Invitation = { id: string; email: string; role: Role; expires_at: string; accepted_at: string | null; revoked_at: string | null }
type Runner = { id: string; name: string; created_by: string; created_at: string; expires_at: string; last_heartbeat_at: string | null; revoked_at: string | null; app_url: string | null }
type AuditEvent = { id: string; actor_subject: string; event_type: string; target_type: string; target_id: string; occurred_at: string; source?: 'control_plane' | 'runner'; outcome?: string | null; model_calls_delta?: number | null }
type AuditStorageReport = { scope: 'workspace_audit_metadata'; payloads_included: false; retention_policy: 'workspace_days'; retention_days: number; row_count: number; oldest_received_at: string | null; newest_received_at: string | null; by_event_type: { event_type: string; row_count: number; oldest_received_at: string | null; newest_received_at: string | null }[]; control_plane: { row_count: number; oldest_occurred_at: string | null; newest_occurred_at: string | null; by_event_type: { event_type: string; row_count: number; oldest_occurred_at: string | null; newest_occurred_at: string | null }[] } }
type Identity = { subject: string; email: string; workspaces: Workspace[] }
type AuthConfig = { configured: boolean; issuer: string | null; client_id: string | null; audience: string | null; audience_parameter: 'audience' | 'resource' | 'none' | null; redirect_uri: string | null }
type OneTimeCredential = { title: string; id: string; token: string; expiresAt: string; overlapUntil?: string; kind: 'invitation' | 'runner' | 'runner-rotation' }
type PendingInvitation = { id: string; token: string }
type Section = 'members' | 'invitations' | 'runners' | 'audit'

// Browser sessions are held in an HttpOnly cookie, never in JavaScript storage.
const LOCALHOSTS = new Set(['localhost', '127.0.0.1', '[::1]'])

const copy = {
  en: {
    brand: 'Support Workflow Studio', title: 'Workspace access', subtitle: 'Manage your team and runner registrations.',
    boundary: 'Workspace access and runner administration', boundaryCopy: 'This console manages team access and runner registrations. Ticket content stays with the connected support runner and is not stored here.',
    signIn: 'Sign in', signInTitle: 'Your team workspace', signInCopy: 'Continue with your organization’s identity provider. This page uses OIDC Authorization Code with PKCE and has no client secret.',
    loading: 'Loading workspace…', loadFailed: 'Could not load the control-plane configuration.', notConfigured: 'The identity provider is not configured for this control plane.', retry: 'Try again', recent: 'Recent heartbeat',
    email: 'Signed in as', signOut: 'Sign out', workspace: 'Workspace', createWorkspace: 'Create workspace', workspaceName: 'Workspace name', workspacePlaceholder: 'e.g. Support Operations', create: 'Create', cancel: 'Cancel',
    members: 'Members', invitations: 'Invitations', runners: 'Runners', audit: 'Audit log', role: 'Role', member: 'Member', joined: 'Joined', actions: 'Actions',
    inviteMember: 'Invite a member', inviteEmail: 'Work email', inviteRole: 'Workspace role', sendInvite: 'Create invitation', noMembers: 'No members yet.', noInvites: 'No invitations to show.', noRunners: 'No runners registered.', noAudit: 'No audit events yet.',
    inviteSent: (email: string) => `Invitation sent to ${email}.`,
    pending: 'Pending', accepted: 'Accepted', revoked: 'Revoked', expired: 'Expired', expires: 'Expires', created: 'Created', heartbeat: 'Last heartbeat', never: 'Never', revoke: 'Revoke', remove: 'Remove', changeRole: 'Change role',
    registerRunner: 'Register a runner', runnerName: 'Runner name', runnerPlaceholder: 'e.g. EU support runner', register: 'Create registration', rotateRunner: 'Rotate credential', confirmRotateRunner: 'Create a replacement runner credential? The current token will remain valid for up to 15 minutes so you can update the runner setup.', runnerRotationCopy: (expiresAt: string) => `This replacement token is shown once. Update Runner connection in the support app Setup by ${expiresAt}; the previous token stops working then. Deliver it through your approved secure channel.`, status: 'Status', active: 'Active', offline: 'No heartbeat yet',
    runnerSetupTitle: 'Connect a support runner', runnerSetupCopy: 'Generate the full authentication configuration for this runner. The random audit key is created in this browser and is not stored in the control plane.', runnerTeamTitle: 'Open your support workspace', runnerTeamCopy: 'Choose an online runner to access the support app. Your workspace role controls which actions are available there.', runnerAppMissingForMember: 'No support app URL is registered for this runner. Ask an Owner or Admin to configure it.', runnerMemberRunnerUnavailable: 'No online runner with a support app is available. Ask an Owner or Admin to check its heartbeat and app URL.', runnerSetupSelect: 'Runner identity', runnerTeamSelect: 'Available support runner', runnerSetupCopyButton: 'Generate and copy runner config', runnerSetupCopied: 'Copied', runnerSetupMissing: 'Create a runner registration to get its identity values.', runnerSetupUnavailable: 'No usable runner registration is available. Register a new runner before copying setup values.', runnerSetupAuthNote: 'The generated values include the control-plane issuer and JWKS URL, runner host and origin allowlists, and a random audit key. Keep that key unchanged in the runner environment or audit actor IDs will change. Add the separate one-time enrollment token in Runner connection after deployment.', runnerSetupTokenNote: 'The one-time enrollment token is shown only after registration. Paste it into Runner connection in the support app Setup. Keep it in an approved secret store; never commit it.', runnerSetupHeartbeatNote: 'A recent heartbeat confirms the runner can reach this control plane. A new deployment stays offline until its heartbeat is accepted.',
    runnerAppUrl: 'Support app URL', runnerAppUrlHelp: 'HTTPS URL of this runner’s support app. HTTP is accepted only for localhost development. Query strings and fragments are not allowed.', runnerAppUrlPlaceholder: 'https://support.example.com', saveRunnerAppUrl: 'Save URL', openRunnerApp: 'Open setup & readiness', openSupportApp: 'Open support workspace', runnerAppUrlSaved: 'Runner app URL saved.',
    runnerHandoffNote: 'Opening the app creates a single-use, short-lived handoff code for this runner. The runner exchanges it directly with the control plane; your organization sign-in token stays in an HttpOnly control-plane cookie, and ticket content stays on the runner.',
    runnerLaunchUnavailable: 'Choose an online support runner before opening it.', runnerLaunchSignInAgain: 'Your sign-in cannot be handed off safely. Sign in again, then retry.', runnerLaunchPopupBlocked: 'Allow the support workspace popup, then retry.', runnerLaunchTimedOut: 'The support runner did not complete the secure sign-in handoff. Check that its deployment is current and try again.', runnerLaunchFailed: 'The support runner could not be opened.', runnerLaunchOpened: 'The support workspace opened with your current sign-in.',
    credentialTitle: 'Copy this credential now', credentialCopy: 'It is shown once and stored only as a hash. Deliver it through your approved secure channel. Do not paste it into chat or a ticket.', invitationId: 'Invitation ID', runnerId: 'Runner ID', token: 'One-time token', copyToken: 'Copy token', copied: 'Copied', close: 'Close',
    redeem: 'Accept an invitation', redeemId: 'Invitation ID', redeemToken: 'Invitation token', acceptInvite: 'Accept invitation',
    noticeLogin: 'Authentication is handled by your configured OIDC provider. The identity provider and this service must agree on issuer, audience, and verified email claims.',
    noAccess: 'You do not have access to this workspace.', noPermission: 'Your role cannot perform this action.', requestFailed: 'The request could not be completed.', requestValidationFailed: 'Request validation failed. Check the required fields and try again.',
    rateLimited: (seconds: number) => `Too many setup actions. Try again in ${seconds} seconds.`,
    confirmRemove: 'Remove this member from the workspace?', confirmRevokeRunner: 'Revoke this runner credential? Its heartbeat will stop being accepted immediately.', confirmRevokeInvite: 'Revoke this invitation?',
    locale: 'Language', oneTime: 'Shown once', activeWorkspace: 'Active workspace', emptyWorkspace: 'Create a workspace to start inviting your team.', ownerAdmin: 'Only Owners and Admins can manage membership and runners.', runnerExpiry: 'Runner credentials expire within 90 days.', auditHelp: 'Workspace changes and support-run metadata. Ticket content is not recorded here.', recentRunActivity: 'Recent run activity', recentRunActivityHelp: 'Counts from the latest 100 workspace audit events. Run content is not included.', auditStorage: 'Audit metadata storage', auditStorageHelp: 'Control-plane and runner audit metadata is removed according to the workspace retention period shown below. This report shows counts and dates only; it never returns event payloads or ticket identifiers.', auditRows: 'Stored runner events', auditControlRows: 'Stored workspace events', auditOldest: 'Oldest received', auditNewest: 'Newest received', auditTypes: 'Runner event categories', auditControlTypes: 'Workspace event categories', decisions: 'Human decisions', decisionBreakdown: (approved: number, edited: number, rejected: number) => `${approved} approved · ${edited} edited · ${rejected} rejected`, confirmedReplies: 'Confirmed replies', uncertainReplies: 'Uncertain replies', failedReplies: 'Failed replies', simulatedReplies: 'Simulated replies', modelRequestAttempts: 'Model request attempts', modelRequestAttemptsHelp: 'Provider request attempts reported by the runner. This is not a billing or cost estimate.',
  },
  fr: {
    brand: 'Support Workflow Studio', title: 'Accès à l’espace', subtitle: 'Gérez votre équipe et les enregistrements de runners.',
    boundary: 'Accès à l’espace et administration des runners', boundaryCopy: 'Cette console gère les accès de l’équipe et les runners enregistrés. Le contenu des tickets reste sur le runner support et n’est pas stocké ici.',
    signIn: 'Se connecter', signInTitle: 'Votre espace d’équipe', signInCopy: 'Continuez avec le fournisseur d’identité de votre organisation. Cette page utilise OIDC Authorization Code avec PKCE, sans secret client.',
    loading: 'Chargement de l’espace…', loadFailed: 'Impossible de charger la configuration du control plane.', notConfigured: 'Le fournisseur d’identité n’est pas configuré pour ce control plane.', retry: 'Réessayer', recent: 'Heartbeat récent',
    email: 'Connecté en tant que', signOut: 'Se déconnecter', workspace: 'Espace', createWorkspace: 'Créer un espace', workspaceName: 'Nom de l’espace', workspacePlaceholder: 'ex. Opérations support', create: 'Créer', cancel: 'Annuler',
    members: 'Membres', invitations: 'Invitations', runners: 'Runners', audit: 'Journal d’audit', role: 'Rôle', member: 'Membre', joined: 'Inscription', actions: 'Actions',
    inviteMember: 'Inviter un membre', inviteEmail: 'Adresse professionnelle', inviteRole: 'Rôle dans l’espace', sendInvite: 'Créer l’invitation', noMembers: 'Aucun membre pour le moment.', noInvites: 'Aucune invitation à afficher.', noRunners: 'Aucun runner enregistré.', noAudit: 'Aucun événement d’audit.',
    inviteSent: (email: string) => `Invitation envoyée à ${email}.`,
    pending: 'En attente', accepted: 'Acceptée', revoked: 'Révoquée', expired: 'Expirée', expires: 'Expire le', created: 'Création', heartbeat: 'Dernier heartbeat', never: 'Jamais', revoke: 'Révoquer', remove: 'Retirer', changeRole: 'Modifier le rôle',
    registerRunner: 'Enregistrer un runner', runnerName: 'Nom du runner', runnerPlaceholder: 'ex. Runner support EU', register: 'Créer l’enregistrement', rotateRunner: 'Renouveler l’identifiant', confirmRotateRunner: 'Créer un nouvel identifiant runner ? L’actuel restera valide jusqu’à 15 minutes pour te laisser mettre à jour la configuration du runner.', runnerRotationCopy: (expiresAt: string) => `Ce nouvel identifiant ne s’affiche qu’une fois. Mets à jour « Connexion du runner » dans la configuration de l’application support avant le ${expiresAt} ; l’ancien jeton cessera alors de fonctionner. Transmets-le par un canal sécurisé approuvé.`, status: 'État', active: 'Actif', offline: 'Aucun heartbeat',
    runnerSetupTitle: 'Connecter un runner support', runnerSetupCopy: 'Générez la configuration complète d’authentification de ce runner. La clé d’audit aléatoire est créée dans ce navigateur et n’est pas enregistrée dans le control plane.', runnerTeamTitle: 'Ouvrir votre espace support', runnerTeamCopy: 'Choisissez un runner en ligne pour accéder à l’application support. Votre rôle dans l’espace détermine les actions disponibles.', runnerAppMissingForMember: 'Aucune URL d’application support n’est enregistrée pour ce runner. Demandez à un Owner ou Admin de la configurer.', runnerMemberRunnerUnavailable: 'Aucun runner en ligne avec une application support n’est disponible. Demandez à un Owner ou Admin de vérifier son heartbeat et son URL.', runnerSetupSelect: 'Identité du runner', runnerTeamSelect: 'Runner support disponible', runnerSetupCopyButton: 'Générer et copier la configuration', runnerSetupCopied: 'Copié', runnerSetupMissing: 'Créez un enregistrement de runner pour obtenir ses valeurs d’identité.', runnerSetupUnavailable: 'Aucun enregistrement de runner utilisable. Enregistrez un nouveau runner avant de copier les valeurs de configuration.', runnerSetupAuthNote: 'La configuration comprend l’issuer et le JWKS du control plane, les hôtes et origines autorisés du runner et une clé d’audit aléatoire. Gardez cette clé stable dans l’environnement du runner, sinon les identifiants pseudonymisés des acteurs d’audit changeront. Ajoutez séparément le jeton d’enrôlement à usage unique après le déploiement.', runnerSetupTokenNote: 'Le jeton d’enrôlement à usage unique s’affiche seulement après la création. Collez-le dans « Connexion du runner » dans la configuration de l’application support. Conservez-le dans un coffre approuvé ; ne le commitez jamais.', runnerSetupHeartbeatNote: 'Un heartbeat récent confirme que le runner peut joindre ce control plane. Un nouveau déploiement reste hors ligne tant que son heartbeat n’est pas accepté.',
    runnerAppUrl: 'URL de l’application support', runnerAppUrlHelp: 'URL HTTPS de l’application de ce runner. HTTP est accepté uniquement sur localhost en développement. Les paramètres et fragments sont interdits.', runnerAppUrlPlaceholder: 'https://support.exemple.fr', saveRunnerAppUrl: 'Enregistrer l’URL', openRunnerApp: 'Ouvrir la configuration et les vérifications', openSupportApp: 'Ouvrir l’espace support', runnerAppUrlSaved: 'URL du runner enregistrée.',
    runnerHandoffNote: 'L’ouverture crée un code de transfert à usage unique et de courte durée pour ce runner. Le runner l’échange directement avec le control plane ; le jeton d’organisation reste dans un cookie HttpOnly et les tickets restent sur le runner.',
    runnerLaunchUnavailable: 'Choisissez un runner support en ligne avant de l’ouvrir.', runnerLaunchSignInAgain: 'La connexion ne peut pas être transférée de manière sûre. Reconnectez-vous puis réessayez.', runnerLaunchPopupBlocked: 'Autorisez la fenêtre de l’espace support, puis réessayez.', runnerLaunchTimedOut: 'Le runner n’a pas terminé le transfert sécurisé de connexion. Vérifiez son déploiement puis réessayez.', runnerLaunchFailed: 'Impossible d’ouvrir le runner support.', runnerLaunchOpened: 'L’espace support est ouvert avec votre session actuelle.',
    credentialTitle: 'Copiez cet identifiant maintenant', credentialCopy: 'Il ne sera affiché qu’une fois et n’est conservé que sous forme de hash. Transmettez-le par un canal sécurisé approuvé. Ne le collez pas dans un chat ou un ticket.', invitationId: 'ID d’invitation', runnerId: 'ID du runner', token: 'Jeton à usage unique', copyToken: 'Copier le jeton', copied: 'Copié', close: 'Fermer',
    redeem: 'Accepter une invitation', redeemId: 'ID d’invitation', redeemToken: 'Jeton d’invitation', acceptInvite: 'Accepter l’invitation',
    noticeLogin: 'L’authentification est gérée par le fournisseur OIDC configuré. Le fournisseur et ce service doivent avoir le même issuer, audience et une adresse vérifiée.',
    noAccess: 'Vous n’avez pas accès à cet espace.', noPermission: 'Votre rôle ne permet pas cette action.', requestFailed: 'La requête n’a pas abouti.', requestValidationFailed: 'La validation a échoué. Vérifiez les champs requis puis réessayez.',
    rateLimited: (seconds: number) => `Trop d’actions de configuration. Réessayez dans ${seconds} secondes.`,
    confirmRemove: 'Retirer ce membre de l’espace ?', confirmRevokeRunner: 'Révoquer cet identifiant runner ? Ses heartbeats seront immédiatement refusés.', confirmRevokeInvite: 'Révoquer cette invitation ?',
    locale: 'Langue', oneTime: 'Affiché une fois', activeWorkspace: 'Espace actif', emptyWorkspace: 'Créez un espace pour commencer à inviter votre équipe.', ownerAdmin: 'Seuls les Owners et Admins peuvent gérer les membres et les runners.', runnerExpiry: 'Les identifiants runner expirent sous 90 jours maximum.', auditHelp: 'Modifications de l’espace et événements de suivi. Le contenu des tickets n’est pas enregistré ici.', recentRunActivity: 'Activité récente des exécutions', recentRunActivityHelp: 'Comptages sur les 100 derniers événements d’audit de l’espace. Le contenu des exécutions n’est pas inclus.', auditStorage: 'Stockage des métadonnées d’audit', auditStorageHelp: 'Les métadonnées d’audit du control plane et du runner sont supprimées selon la durée de conservation de l’espace indiquée ci-dessous. Ce rapport affiche uniquement des volumes et dates, jamais les charges utiles ni les identifiants de ticket.', auditRows: 'Événements runner conservés', auditControlRows: 'Événements d’espace conservés', auditOldest: 'Réception la plus ancienne', auditNewest: 'Réception la plus récente', auditTypes: 'Catégories runner', auditControlTypes: 'Catégories espace', decisions: 'Décisions humaines', decisionBreakdown: (approved: number, edited: number, rejected: number) => `${approved} approuvées · ${edited} modifiées · ${rejected} refusées`, confirmedReplies: 'Réponses confirmées', uncertainReplies: 'Réponses incertaines', failedReplies: 'Échecs de publication', simulatedReplies: 'Publications simulées', modelRequestAttempts: 'Tentatives de requête modèle', modelRequestAttemptsHelp: 'Tentatives rapportées par le runner. Ce chiffre ne représente pas une facture ni une estimation de coût.',
  },
} as const

const auditRetentionCopy = {
  en: {
    help: 'Choose how long workspace and runner audit metadata is kept. Ticket content is never included. Shortening this period immediately removes older events; expired events are also removed hourly.',
    label: 'Keep audit metadata for (days)', save: 'Save retention', saved: (workspace: number, runner: number) => `Audit retention saved. Removed ${workspace} workspace and ${runner} runner events.`,
    current: (days: number) => `Automatic cleanup after ${days} days`,
  },
  fr: {
    help: 'Choisissez la durée de conservation des métadonnées d’audit de l’espace et du runner. Le contenu des tickets n’est jamais inclus. Une réduction supprime immédiatement les événements plus anciens ; les événements expirés sont aussi supprimés chaque heure.',
    label: 'Conserver les métadonnées (jours)', save: 'Enregistrer la durée', saved: (workspace: number, runner: number) => `Durée enregistrée. ${workspace} événements d’espace et ${runner} événements runner supprimés.`,
    current: (days: number) => `Purge automatique après ${days} jours`,
  },
} as const

function issuerDiscoveryUrl(issuer: string): string {
  const url = new URL(issuer)
  if (url.username || url.password || url.search || url.hash) throw new Error('The OIDC issuer URL is invalid.')
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && LOCALHOSTS.has(url.hostname))) {
    throw new Error('The identity provider must use HTTPS.')
  }
  url.pathname = `${url.pathname.replace(/\/+$/, '')}/.well-known/openid-configuration`
  return url.toString()
}

function acceptedEndpoint(raw: string): string {
  const url = new URL(raw)
  if (url.username || url.password || url.hash) throw new Error('The identity provider endpoint is invalid.')
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && LOCALHOSTS.has(url.hostname))) {
    throw new Error('The identity provider must use HTTPS.')
  }
  return url.toString()
}

function randomValue(bytes = 32): string {
  const value = crypto.getRandomValues(new Uint8Array(bytes))
  return btoa(String.fromCharCode(...value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '')
}

type OidcMetadata = {
  authorization_endpoint: string
  issuer: string
}

async function loadOidcMetadata(issuer: string): Promise<OidcMetadata> {
  const response = await fetch(issuerDiscoveryUrl(issuer), { cache: 'no-store' })
  if (!response.ok) throw new Error('The identity provider configuration could not be loaded.')
  const metadata = await response.json() as OidcMetadata
  if (metadata.issuer !== issuer) throw new Error('The identity provider issuer did not match its configuration.')
  acceptedEndpoint(metadata.authorization_endpoint)
  return metadata
}

async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))
  return btoa(String.fromCharCode(...new Uint8Array(digest))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '')
}

function friendlyDate(value: string | null, locale: Locale): string {
  if (!value) return locale === 'fr' ? 'Jamais' : 'Never'
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? value : new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' }).format(parsed)
}

function isExpired(value: string): boolean { return new Date(value).valueOf() <= Date.now() }

function readPendingInvitation(): PendingInvitation | null {
  const valid = (value: unknown): value is PendingInvitation => (
    typeof value === 'object' && value !== null &&
    typeof (value as PendingInvitation).id === 'string' && /^[a-f0-9]{32}$/.test((value as PendingInvitation).id) &&
    typeof (value as PendingInvitation).token === 'string' && /^[A-Za-z0-9_-]{32,128}$/.test((value as PendingInvitation).token)
  )
  const fragment = window.location.hash.slice(1)
  if (fragment) {
    if (fragment.length <= 512) {
    const values = new URLSearchParams(fragment)
    const linked = { id: values.get('invitation'), token: values.get('token') }
    if (valid(linked)) {
      sessionStorage.setItem('sws-pending-invitation', JSON.stringify(linked))
    }
    }
    history.replaceState({}, document.title, `${window.location.pathname}${window.location.search}`)
  }
  try {
    const saved: unknown = JSON.parse(sessionStorage.getItem('sws-pending-invitation') || 'null')
    if (valid(saved)) return saved
    sessionStorage.removeItem('sws-pending-invitation')
    return null
  } catch {
    return null
  }
}

const RUNNER_CONTINUATION_KEY = 'sws-runner-continuation'

function readRunnerContinuation(): RunnerContinuation | null {
  const params = new URLSearchParams(window.location.search)
  const fromUrl = parseRunnerContinuation(window.location.search)
  if (fromUrl) sessionStorage.setItem(RUNNER_CONTINUATION_KEY, JSON.stringify(fromUrl))
  const hadContinuation = params.has('continue_workspace') || params.has('continue_runner')
  if (hadContinuation) {
    params.delete('continue_workspace')
    params.delete('continue_runner')
    const query = params.toString()
    history.replaceState({}, document.title, `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`)
  }
  if (fromUrl) return fromUrl
  try {
    const saved = JSON.parse(sessionStorage.getItem(RUNNER_CONTINUATION_KEY) || 'null') as unknown
    if (typeof saved === 'object' && saved !== null) {
      const candidate = saved as Partial<RunnerContinuation>
      return parseRunnerContinuation(`?continue_workspace=${encodeURIComponent(candidate.workspaceId ?? '')}&continue_runner=${encodeURIComponent(candidate.runnerId ?? '')}`)
    }
  } catch { /* Invalid continuation state is discarded below. */ }
  sessionStorage.removeItem(RUNNER_CONTINUATION_KEY)
  return null
}

export default function ControlPlaneApp() {
  const [runnerContinuation] = useState<RunnerContinuation | null>(readRunnerContinuation)
  const [locale, setLocale] = useState<Locale>(() => sessionStorage.getItem('sws-locale') === 'fr' ? 'fr' : 'en')
  const t = copy[locale]
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null)
  const [authenticated, setAuthenticated] = useState(false)
  const [checkingSession, setCheckingSession] = useState(true)
  const [identity, setIdentity] = useState<Identity | null>(null)
  const [workspace, setWorkspace] = useState<Workspace | null>(null)
  const workspaceLoadId = useRef(0)
  const sessionBootstrapStarted = useRef(false)
  const [members, setMembers] = useState<Member[]>([])
  const [invitations, setInvitations] = useState<Invitation[]>([])
  const [runners, setRunners] = useState<Runner[]>([])
  const [audit, setAudit] = useState<AuditEvent[]>([])
  const [auditStorage, setAuditStorage] = useState<AuditStorageReport | null>(null)
  const [auditRetentionDays, setAuditRetentionDays] = useState('365')
  const [section, setSection] = useState<Section>('members')
  const [busy, setBusy] = useState(false)
  const [booting, setBooting] = useState(true)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [createOpen, setCreateOpen] = useState(false)
  const [workspaceName, setWorkspaceName] = useState('')
  const [inviteEmail, setInviteEmail] = useState('')
  const [inviteRole, setInviteRole] = useState<Role>('Builder')
  const [runnerName, setRunnerName] = useState('')
  const [redeemId, setRedeemId] = useState('')
  const [redeemToken, setRedeemToken] = useState('')
  const [pendingInvitation, setPendingInvitation] = useState<PendingInvitation | null>(readPendingInvitation)
  const [credential, setCredential] = useState<OneTimeCredential | null>(null)
  const [copied, setCopied] = useState(false)
  const [runnerSetupCopied, setRunnerSetupCopied] = useState(false)
  const [runnerSetupId, setRunnerSetupId] = useState('')
  const [runnerSetupEnvironment, setRunnerSetupEnvironment] = useState('')
  const runnerAuditKeys = useRef<Record<string, string>>({})
  const [runnerAppUrlDraft, setRunnerAppUrlDraft] = useState('')
  const oidcIssuer = authConfig?.issuer
  const oidcClientId = authConfig?.client_id
  const oidcRedirectUri = authConfig?.redirect_uri

  const api = useCallback(async <T,>(path: string, init: RequestInit = {}): Promise<T> => {
    const headers = new Headers(init.headers)
    if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
    const response = await fetchWithBrowserSessionRefresh(path, { ...init, headers })
    if (response.status === 401) {
      setAuthenticated(false)
      setIdentity(null)
      setWorkspace(null)
      throw new Error(locale === 'fr' ? 'Votre session a expiré. Reconnectez-vous.' : 'Your session expired. Sign in again.')
    }
    if (!response.ok) {
      if (response.status === 403) throw new Error(t.noPermission)
      if (response.status === 404) throw new Error(t.noAccess)
      if (response.status === 429) {
        const retryAfter = Number(response.headers.get('Retry-After'))
        if (Number.isFinite(retryAfter) && retryAfter > 0) {
          throw new Error(t.rateLimited(Math.ceil(retryAfter)))
        }
      }
      let detail = ''
      try { const body = await response.json() as { detail?: unknown }; if (typeof body.detail === 'string') detail = body.detail === 'Request validation failed.' ? t.requestValidationFailed : body.detail } catch { /* Response body is optional. */ }
      throw new Error(detail || `${t.requestFailed} (${response.status})`)
    }
    if (response.status === 204) return undefined as T
    return response.json() as Promise<T>
  }, [locale, t.noAccess, t.noPermission, t.rateLimited, t.requestFailed, t.requestValidationFailed])

  const refreshWorkspaceData = useCallback(async (selected: Workspace) => {
    const loadId = ++workspaceLoadId.current
    setWorkspace(selected)
    setError('')
    setMembers([])
    setInvitations([])
    setRunners([])
    setAudit([])
    setAuditStorage(null)
    const hasAdminAccess = selected.role === 'Owner' || selected.role === 'Admin'
    let memberRows: Member[]
    let invitationRows: Invitation[]
    let runnerRows: Runner[]
    let auditRows: AuditEvent[]
    let auditStorageReport: AuditStorageReport | null
    try {
      [memberRows, invitationRows, runnerRows, auditRows, auditStorageReport] = await Promise.all([
        api<Member[]>(`/api/v1/workspaces/${encodeURIComponent(selected.id)}/members`),
        hasAdminAccess ? api<Invitation[]>(`/api/v1/workspaces/${encodeURIComponent(selected.id)}/invitations`) : Promise.resolve([]),
        api<Runner[]>(`/api/v1/workspaces/${encodeURIComponent(selected.id)}/runners`),
        hasAdminAccess ? api<AuditEvent[]>(`/api/v1/workspaces/${encodeURIComponent(selected.id)}/audit?limit=100`) : Promise.resolve([]),
        hasAdminAccess ? api<AuditStorageReport>(`/api/v1/workspaces/${encodeURIComponent(selected.id)}/audit/storage`) : Promise.resolve(null),
      ])
    } catch (caught) {
      if (loadId !== workspaceLoadId.current) return
      throw caught
    }
    if (loadId !== workspaceLoadId.current) return
    setMembers(memberRows)
    setInvitations(invitationRows)
    setRunners(runnerRows)
    setAudit(auditRows)
    setAuditStorage(auditStorageReport)
    if (auditStorageReport) setAuditRetentionDays(String(auditStorageReport.retention_days))
  }, [api])

  const refreshIdentity = useCallback(async (preferredId?: string) => {
    const loadId = ++workspaceLoadId.current
    let profile: Identity
    try {
      profile = await api<Identity>('/api/v1/me')
    } catch (caught) {
      if (loadId !== workspaceLoadId.current) return
      throw caught
    }
    if (loadId !== workspaceLoadId.current) return
    setIdentity(profile)
    const next = profile.workspaces.find((item) => item.id === runnerContinuation?.workspaceId)
      ?? profile.workspaces.find((item) => item.id === preferredId)
      ?? profile.workspaces.find((item) => item.id === workspace?.id)
      ?? profile.workspaces[0]
    if (next) {
      await refreshWorkspaceData(next)
      if (runnerContinuation?.workspaceId === next.id) {
        setRunnerSetupId(runnerContinuation.runnerId)
        setSection('runners')
      }
    }
    else { setWorkspace(null); setMembers([]); setInvitations([]); setRunners([]); setAudit([]) }
  }, [api, refreshWorkspaceData, runnerContinuation, workspace?.id])

  useEffect(() => {
    let alive = true
    const boot = async () => {
      try {
        const response = await fetch('/api/v1/auth/config', { cache: 'no-store', credentials: 'same-origin' })
        if (!response.ok) throw new Error(t.loadFailed)
        const config = await response.json() as AuthConfig
        if (alive) setAuthConfig(config)
      } catch (caught) { if (alive) setError(caught instanceof Error ? caught.message : t.loadFailed) }
      finally { if (alive) setBooting(false) }
    }
    void boot()
    return () => { alive = false }
  }, [t.loadFailed, t.notConfigured])

  useEffect(() => {
    if (!authConfig || sessionBootstrapStarted.current) return
    sessionBootstrapStarted.current = true
    if (!authConfig.configured) { setCheckingSession(false); return }
    const callbackParams = new URLSearchParams(window.location.search)
    if (callbackParams.has('code') || callbackParams.has('error')) return
    let alive = true
    void refreshIdentity().then(() => {
      if (alive) { setAuthenticated(true); setCheckingSession(false) }
    }).catch((caught: unknown) => {
      if (!alive) return
      const message = caught instanceof Error ? caught.message : t.requestFailed
      if (/session has expired|session a expiré/i.test(message)) setError('')
      else setError(message)
      setCheckingSession(false)
    })
    return () => { alive = false }
  }, [authConfig?.configured, refreshIdentity, t.requestFailed])

  useEffect(() => {
    if (!oidcIssuer || !oidcRedirectUri) return
    const params = new URLSearchParams(window.location.search)
    const code = params.get('code')
    const providerError = params.get('error')
    const returnedState = params.get('state')
    if (!code && !providerError) return
    history.replaceState({}, document.title, `${window.location.pathname}${window.location.hash}`)
    if (providerError) {
      sessionStorage.removeItem('sws-oidc-state')
      sessionStorage.removeItem('sws-oidc-verifier')
      sessionStorage.removeItem('sws-oidc-nonce')
      setError(params.get('error_description') || (locale === 'fr' ? 'La connexion a été annulée.' : 'Sign-in was cancelled.'))
      setCheckingSession(false)
      return
    }
    if (!code || !oidcClientId) { setCheckingSession(false); return }
    const storedState = sessionStorage.getItem('sws-oidc-state')
    const verifier = sessionStorage.getItem('sws-oidc-verifier')
    const nonce = sessionStorage.getItem('sws-oidc-nonce')
    sessionStorage.removeItem('sws-oidc-state')
    sessionStorage.removeItem('sws-oidc-verifier')
    sessionStorage.removeItem('sws-oidc-nonce')
    if (!storedState || storedState !== returnedState || !verifier) {
      setError(locale === 'fr' ? 'La réponse d’authentification ne correspond pas à cette session.' : 'The authentication response does not match this session.')
      setCheckingSession(false)
      return
    }
    let alive = true
    void (async () => {
      try {
        if (!nonce) throw new Error(t.requestFailed)
        const sessionResponse = await fetch('/api/v1/auth/callback', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          cache: 'no-store',
          body: JSON.stringify({ code, code_verifier: verifier, nonce }),
        })
        if (!sessionResponse.ok) throw new Error(locale === 'fr' ? 'Le contrôle de session a échoué.' : 'The browser session could not be established.')
        if (!alive) return
        setAuthenticated(true)
        setCheckingSession(true)
        await refreshIdentity()
        setCheckingSession(false)
      } catch (caught) {
        if (alive) { setAuthenticated(false); setCheckingSession(false); setError(caught instanceof Error ? caught.message : t.requestFailed) }
      }
    })()
    return () => { alive = false }
  }, [oidcIssuer, oidcClientId, oidcRedirectUri, locale, refreshIdentity, t.requestFailed])

  const signIn = async () => {
    setError('')
    if (!authConfig?.configured || !authConfig.issuer || !authConfig.client_id || !authConfig.redirect_uri) return
    try {
      if (!crypto.subtle) throw new Error(locale === 'fr' ? 'Web Crypto est indisponible. Ouvrez cette page via HTTPS.' : 'Web Crypto is unavailable. Open this page over HTTPS.')
      const discovery = await loadOidcMetadata(authConfig.issuer)
      const authorize = acceptedEndpoint(discovery.authorization_endpoint)
      const verifier = randomValue(48)
      const state = randomValue()
      const nonce = randomValue()
      sessionStorage.setItem('sws-oidc-state', state)
      sessionStorage.setItem('sws-oidc-verifier', verifier)
      sessionStorage.setItem('sws-oidc-nonce', nonce)
      const parameters = addOidcAudienceParameter({ response_type: 'code', client_id: authConfig.client_id, redirect_uri: authConfig.redirect_uri, scope: 'openid email profile offline_access', state, nonce, code_challenge: await challengeFor(verifier), code_challenge_method: 'S256' }, authConfig.audience, authConfig.audience_parameter)
      const url = new URL(authorize)
      url.search = new URLSearchParams(parameters).toString()
      window.location.assign(url.toString())
    } catch (caught) { setError(caught instanceof Error ? caught.message : t.requestFailed) }
  }

  const signOut = async () => {
    workspaceLoadId.current += 1
    sessionStorage.removeItem(RUNNER_CONTINUATION_KEY)
    try {
      await fetch('/api/v1/auth/logout', { method: 'POST', credentials: 'same-origin', cache: 'no-store' })
    } finally {
      setAuthenticated(false); setIdentity(null); setWorkspace(null); setMembers([]); setInvitations([]); setRunners([]); setAudit([])
    }
    setNotice('')
  }

  const run = async (action: () => Promise<void>) => {
    setBusy(true); setError(''); setNotice('')
    try { await action() } catch (caught) { setError(caught instanceof Error ? caught.message : t.requestFailed) }
    finally { setBusy(false) }
  }

  const createWorkspace = () => run(async () => {
    const created = await api<Workspace>('/api/v1/workspaces', { method: 'POST', body: JSON.stringify({ name: workspaceName }) })
    setCreateOpen(false); setWorkspaceName(''); await refreshIdentity(created.id)
    setNotice(locale === 'fr' ? 'Espace créé.' : 'Workspace created.')
  })

  const createInvitation = () => workspace && run(async () => {
    const recipient = inviteEmail.trim()
    const created = await api<Invitation & { token?: string; delivery_status: 'manual' | 'sent' }>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/invitations`, { method: 'POST', body: JSON.stringify({ email: recipient, role: inviteRole, expires_in_hours: 168 }) })
    setInviteEmail('')
    if (created.delivery_status === 'sent') {
      setNotice(t.inviteSent(recipient))
      await refreshIdentity(workspace.id)
      return
    }
    if (!created.token) throw new Error(t.requestFailed)
    setCredential({ title: t.inviteMember, id: created.id, token: created.token, expiresAt: created.expires_at, kind: 'invitation' })
    await refreshIdentity(workspace.id)
  })

  const createRunner = () => workspace && run(async () => {
    const created = await api<Runner & { token: string }>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/runners`, { method: 'POST', body: JSON.stringify({ name: runnerName, expires_in_days: 90 }) })
    setCredential({ title: t.registerRunner, id: created.id, token: created.token, expiresAt: created.expires_at, kind: 'runner' })
    setRunnerName(''); await refreshIdentity(workspace.id)
  })

  const saveMemberRole = (member: Member, role: Role) => workspace && run(async () => {
    await api<void>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/members/${encodeURIComponent(member.subject)}`, { method: 'PATCH', body: JSON.stringify({ role }) })
    await refreshWorkspaceData(workspace)
  })

  const removeMember = (member: Member) => workspace && window.confirm(t.confirmRemove) && run(async () => {
    await api<void>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/members/${encodeURIComponent(member.subject)}`, { method: 'DELETE' })
    await refreshWorkspaceData(workspace)
  })

  const revokeInvitation = (invitation: Invitation) => workspace && window.confirm(t.confirmRevokeInvite) && run(async () => {
    await api<void>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/invitations/${encodeURIComponent(invitation.id)}`, { method: 'DELETE' })
    await refreshWorkspaceData(workspace)
  })

  const revokeRunner = (runner: Runner) => workspace && window.confirm(t.confirmRevokeRunner) && run(async () => {
    await api<void>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/runners/${encodeURIComponent(runner.id)}`, { method: 'DELETE' })
    await refreshWorkspaceData(workspace)
  })

  const rotateRunnerCredential = (runner: Runner) => workspace && window.confirm(t.confirmRotateRunner) && run(async () => {
    const rotated = await api<Runner & { token: string; previous_credential_expires_at: string }>(
      `/api/v1/workspaces/${encodeURIComponent(workspace.id)}/runners/${encodeURIComponent(runner.id)}/credential/rotate`,
      { method: 'POST' },
    )
    setCredential({ title: t.rotateRunner, id: rotated.id, token: rotated.token, expiresAt: rotated.expires_at, overlapUntil: rotated.previous_credential_expires_at, kind: 'runner-rotation' })
    await refreshWorkspaceData(workspace)
  })

  const saveAuditRetention = () => workspace && run(async () => {
    const retentionDays = Number(auditRetentionDays)
    if (!Number.isInteger(retentionDays) || retentionDays < 30 || retentionDays > 3650) {
      throw new Error(locale === 'fr' ? 'La durée doit être comprise entre 30 et 3 650 jours.' : 'Retention must be between 30 and 3,650 days.')
    }
    const outcome = await api<{ purged_control_events: number; purged_runner_events: number }>(`/api/v1/workspaces/${encodeURIComponent(workspace.id)}/audit/retention`, {
      method: 'PATCH', body: JSON.stringify({ retention_days: retentionDays }),
    })
    await refreshWorkspaceData(workspace)
    setNotice(auditRetentionCopy[locale].saved(outcome.purged_control_events, outcome.purged_runner_events))
  })

  const redeemInvitation = () => run(async () => {
    const accepted = await api<{ workspace_id: string }>(`/api/v1/invitations/${encodeURIComponent(redeemId)}/redeem`, { method: 'POST', body: JSON.stringify({ token: redeemToken }) })
    await refreshIdentity(accepted.workspace_id); setRedeemId(''); setRedeemToken('')
    setNotice(locale === 'fr' ? 'Invitation acceptée.' : 'Invitation accepted.')
  })

  useEffect(() => {
    if (!pendingInvitation || !authenticated || !identity) return
    let alive = true
    void (async () => {
      try {
        const accepted = await api<{ workspace_id: string }>(
          `/api/v1/invitations/${encodeURIComponent(pendingInvitation.id)}/redeem`,
          { method: 'POST', body: JSON.stringify({ token: pendingInvitation.token }) },
        )
        if (!alive) return
        sessionStorage.removeItem('sws-pending-invitation')
        setPendingInvitation(null)
        await refreshIdentity(accepted.workspace_id)
        setNotice(locale === 'fr' ? 'Invitation acceptée.' : 'Invitation accepted.')
      } catch (caught) {
        if (!alive) return
        sessionStorage.removeItem('sws-pending-invitation')
        setPendingInvitation(null)
        setRedeemId(pendingInvitation.id)
        setRedeemToken(pendingInvitation.token)
        setError(caught instanceof Error ? caught.message : t.requestFailed)
      }
    })()
    return () => { alive = false }
  }, [authenticated, api, identity, locale, pendingInvitation, refreshIdentity, t.requestFailed])

  const copyToken = async () => {
    if (!credential) return
    try {
      await navigator.clipboard.writeText(credential.token)
      setCopied(true); window.setTimeout(() => setCopied(false), 1800)
    } catch { setError(locale === 'fr' ? 'Copie impossible. Sélectionnez le jeton et copiez-le manuellement.' : 'Could not copy. Select the token and copy it manually.') }
  }

  const copyRunnerIdentityValues = async () => {
    if (!workspace || !runnerForSetup) return
    try {
      if (!runnerForSetup.app_url) {
        setError(locale === 'fr'
          ? 'Enregistrez l’URL HTTPS de l’application du runner avant de générer sa configuration.'
          : 'Save the runner application URL before generating its authentication configuration.')
        return
      }
      const runnerUrl = new URL(runnerForSetup.app_url)
      const sessionConfig = await api<{ issuer: string; jwks_path: string }>(
        '/.well-known/runner-session-config.json',
      )
      const issuerUrl = new URL(sessionConfig.issuer)
      if (
        /[\r\n]/.test(sessionConfig.issuer)
        || issuerUrl.protocol !== 'https:'
        || issuerUrl.username
        || issuerUrl.password
        || issuerUrl.search
        || issuerUrl.hash
        || sessionConfig.jwks_path !== '/.well-known/runner-session-jwks.json'
      ) {
        throw new Error(locale === 'fr'
          ? 'La configuration publique de signature du control plane est invalide.'
          : 'The control-plane public signing configuration is invalid.')
      }
      const auditKeyStorageKey = `sws-runner-audit-key:${workspace.id}:${runnerForSetup.id}`
      let auditKey = runnerAuditKeys.current[runnerForSetup.id] ?? ''
      if (!auditKey) {
        try { auditKey = sessionStorage.getItem(auditKeyStorageKey) ?? '' } catch { /* Continue with a new in-memory key. */ }
      }
      if (!auditKey) {
        auditKey = randomValue(32)
        try { sessionStorage.setItem(auditKeyStorageKey, auditKey) } catch { /* Keep it in memory if browser storage is unavailable. */ }
      }
      runnerAuditKeys.current[runnerForSetup.id] = auditKey
      const environment = [
        'SUPPORT_RUNNER_AUTH_ENABLED=true',
        `SUPPORT_CONTROL_PLANE_API_URL=${window.location.origin}`,
        `SUPPORT_WORKSPACE_ID=${workspace.id}`,
        `SUPPORT_RUNNER_ID=${runnerForSetup.id}`,
        `SUPPORT_RUNNER_SESSION_ISSUER=${sessionConfig.issuer}`,
        `SUPPORT_RUNNER_SESSION_JWKS_URI=${new URL(sessionConfig.jwks_path, window.location.origin).toString()}`,
        `SUPPORT_RUNNER_ALLOWED_HOSTS=${runnerUrl.hostname}`,
        `SUPPORT_RUNNER_ALLOWED_ORIGINS=${runnerUrl.origin}`,
        `SUPPORT_RUNNER_AUDIT_HASH_KEY=${auditKey}`,
      ].join('\n')
      setRunnerSetupEnvironment(environment)
      await navigator.clipboard.writeText(environment)
      setRunnerSetupCopied(true)
      window.setTimeout(() => setRunnerSetupCopied(false), 1800)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t.requestFailed)
    }
  }

  const roleOptions = useMemo(() => ['Owner', 'Admin', 'Builder', 'Operator', 'Approver', 'Viewer'] as Role[], [])
  const canAdmin = canManageRunner(workspace?.role)
  const selectableSetupRunners = selectableRunnersForRole(workspace?.role, runners)
  const runnerForSetup = selectSetupRunner(selectableSetupRunners, runnerSetupId)
  useEffect(() => {
    setRunnerAppUrlDraft(runnerForSetup?.app_url ?? '')
    setRunnerSetupEnvironment('')
    setRunnerSetupCopied(false)
  }, [runnerForSetup?.id, runnerForSetup?.app_url])
  const runnerAppAccessState = runnerAppAccess(workspace?.role, runnerForSetup?.app_url ?? null)
  const runnerAppDestination = runnerAppAccessState.href
  const sectionLabels: Record<Section, string> = { members: t.members, invitations: t.invitations, runners: t.runners, audit: t.audit }
  const visibleSections = (Object.keys(sectionLabels) as Section[]).filter((item) => canAdmin || (item !== 'invitations' && item !== 'audit'))
  const runActivity = useMemo(() => summarizeRunnerActivity(audit), [audit])

  const saveRunnerAppUrl = () => workspace && runnerForSetup && run(async () => {
    const updated = await api<Pick<Runner, 'id' | 'app_url'>>(
      `/api/v1/workspaces/${encodeURIComponent(workspace.id)}/runners/${encodeURIComponent(runnerForSetup.id)}/app-url`,
      { method: 'PATCH', body: JSON.stringify({ app_url: runnerAppUrlDraft.trim() || null }) },
    )
    setRunners((current) => current.map((runner) => runner.id === updated.id ? { ...runner, app_url: updated.app_url } : runner))
    setRunnerAppUrlDraft(updated.app_url ?? '')
    setRunnerSetupEnvironment('')
    setNotice(t.runnerAppUrlSaved)
  })

  const openSupportApp = async () => {
    if (!workspace || !runnerForSetup || !runnerAppDestination || !authenticated) {
      throw new Error(t.runnerLaunchUnavailable)
    }
    const destination = new URL(runnerAppDestination)
    const nonce = randomValue()
    const binding: RunnerHandoffBinding = {
      nonce,
      workspaceId: workspace.id,
      runnerId: runnerForSetup.id,
      origin: destination.origin,
    }
    const popup = window.open('about:blank', '_blank')
    if (!popup) throw new Error(t.runnerLaunchPopupBlocked)
    try {
      const runnerHandoff = await api<{ handoff_code: string; expires_at: number }>(
        `/api/v1/workspaces/${encodeURIComponent(workspace.id)}/runners/${encodeURIComponent(runnerForSetup.id)}/handoff`,
        { method: 'POST' },
      )
      const handoffExpiresAt = runnerHandoff.expires_at * 1000
      if (!runnerHandoff.handoff_code || !Number.isSafeInteger(handoffExpiresAt) || handoffExpiresAt <= Date.now() + 30_000) {
        throw new Error(t.runnerLaunchSignInAgain)
      }
      destination.hash = `sws-runner-handoff=${nonce}`
      await new Promise<void>((resolve, reject) => {
      let finished = false
      const finish = (error?: Error) => {
        if (finished) return
        finished = true
        window.clearTimeout(timeout)
        window.removeEventListener('message', onMessage)
        if (error) reject(error)
        else resolve()
      }
      const onMessage = (event: MessageEvent<unknown>) => {
        if (!validRunnerHandoffReadyMessage(
          event.data, event.source, popup, event.origin, binding,
        )) return
        popup.postMessage({
          type: RUNNER_HANDOFF_CREDENTIAL,
          nonce: binding.nonce,
          workspace_id: binding.workspaceId,
          runner_id: binding.runnerId,
          handoff_code: runnerHandoff.handoff_code,
          expires_at: handoffExpiresAt,
        }, binding.origin)
        setNotice(t.runnerLaunchOpened)
        finish()
      }
      const timeout = window.setTimeout(
        () => finish(new Error(t.runnerLaunchTimedOut)),
        20_000,
      )
      window.addEventListener('message', onMessage)
      try {
        popup.location.replace(destination.toString())
      } catch {
        finish(new Error(t.runnerLaunchFailed))
      }
      })
      sessionStorage.removeItem(RUNNER_CONTINUATION_KEY)
    } catch (error) {
      popup.close()
      throw error
    }
  }

  useEffect(() => {
    if (!canAdmin && (section === 'invitations' || section === 'audit')) setSection('members')
  }, [canAdmin, section])

  if (booting || checkingSession) return <main className="cp-shell" lang={locale}><div className="cp-boot"><span className="cp-skeleton cp-skeleton-title"/><span className="cp-skeleton cp-skeleton-row"/><span className="cp-skeleton cp-skeleton-row"/></div></main>

  if (!authenticated || !identity) return <main className="cp-shell cp-login-shell" lang={locale}>
    <header className="cp-login-brand"><span className="cp-brand-mark">S</span><span>{t.brand}</span><button className="cp-locale" onClick={() => { const next = locale === 'en' ? 'fr' : 'en'; setLocale(next); sessionStorage.setItem('sws-locale', next) }}>{locale.toUpperCase()} <ChevronDown size={13}/></button></header>
    <section className="cp-login-content">
      <div className="cp-login-side"><div className="cp-orbit" aria-hidden="true"><span/><i/><b/></div><p>{t.boundary}</p><small>{t.boundaryCopy}</small></div>
      <div className="cp-login-form"><div className="cp-symbol"><Users size={18}/></div><h1>{t.signInTitle}</h1><p>{t.signInCopy}</p>
        <div className="cp-info-note"><ShieldCheck size={16}/><span>{t.noticeLogin}</span></div>
        {error && <div className="cp-alert error" role="alert">{error}</div>}
        <button className="cp-primary cp-sign-in" onClick={() => void signIn()} disabled={!authConfig?.configured}><span>{t.signIn}</span><ArrowRight size={16}/></button>
        {authConfig && !authConfig.configured && <p className="cp-muted">{t.notConfigured}</p>}
      </div>
    </section>
    <footer className="cp-login-foot">{t.boundaryCopy}</footer>
  </main>

  return <main className="cp-shell" lang={locale}>
    <aside className="cp-sidebar">
      <div className="cp-brand"><span className="cp-brand-mark">S</span><div><b>{t.brand}</b><small>{t.workspace}</small></div></div>
      <div className="cp-workspace-label">{t.activeWorkspace}</div>
      <label className="cp-select-wrap"><span className="cp-visually-hidden">{t.workspace}</span>
        <select value={workspace?.id ?? ''} onChange={(event) => { const next = identity.workspaces.find((item) => item.id === event.target.value); if (next) void run(() => refreshWorkspaceData(next)) }}>
          <option value="" disabled>{t.workspace}</option>{identity.workspaces.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select><ChevronDown size={14}/>
      </label>
      <button className="cp-sidebar-add" onClick={() => setCreateOpen(true)}><span>+</span>{t.createWorkspace}</button>
      <nav className="cp-nav" aria-label={t.workspace}>
        {visibleSections.map((item) => <button key={item} className={section === item ? 'active' : ''} onClick={() => setSection(item)}>
          {item === 'members' ? <Users size={16}/> : item === 'invitations' ? <MailPlus size={16}/> : item === 'runners' ? <Activity size={16}/> : <ShieldCheck size={16}/>}{sectionLabels[item]}
          {item === 'members' && <span className="cp-nav-count">{members.length}</span>}
        </button>)}
      </nav>
      <div className="cp-sidebar-bottom">
        <div className="cp-user"><span className="cp-avatar"><UserRoundPlus size={15}/></span><span><b>{identity.email}</b><small>{workspace?.role ?? t.member}</small></span></div>
        <button className="cp-logout" onClick={signOut}><LogOut size={15}/>{t.signOut}</button>
      </div>
    </aside>
    <section className="cp-main">
      <header className="cp-topbar"><div><span>{t.workspace}</span><ChevronDown size={13}/><strong>{workspace?.name ?? t.createWorkspace}</strong></div><div className="cp-top-actions"><button className="cp-locale" onClick={() => { const next = locale === 'en' ? 'fr' : 'en'; setLocale(next); sessionStorage.setItem('sws-locale', next) }}>{locale.toUpperCase()}</button><button className="cp-icon-btn" onClick={() => workspace && void run(() => refreshWorkspaceData(workspace))} aria-label={t.retry}><RefreshCw size={15}/></button><button className="cp-icon-btn" onClick={signOut} aria-label={t.signOut}><LogOut size={15}/></button></div></header>
      <div className="cp-content">
        <div className="cp-page-heading"><div><h1>{workspace ? sectionLabels[section] : t.createWorkspace}</h1><p>{workspace ? `${workspace.name} · ${workspace.role}` : t.emptyWorkspace}</p></div>
          {workspace && canAdmin && section === 'members' && <button className="cp-primary" onClick={() => document.getElementById('cp-invite-email')?.focus()}><MailPlus size={15}/>{t.inviteMember}</button>}
        </div>
        <div className="cp-boundary-banner"><ShieldCheck size={15}/><span><b>{t.boundary}</b> — {t.boundaryCopy}</span></div>
        {error && <div className="cp-alert error" role="alert">{error}<button onClick={() => setError('')} aria-label={t.close}><X size={14}/></button></div>}
        {notice && <div className="cp-alert success" role="status"><Check size={15}/>{notice}<button onClick={() => setNotice('')} aria-label={t.close}><X size={14}/></button></div>}
        {createOpen && <form className="cp-inline-form" onSubmit={(event) => { event.preventDefault(); void createWorkspace() }}><div><label htmlFor="cp-workspace-name">{t.workspaceName}</label><input id="cp-workspace-name" autoFocus maxLength={100} value={workspaceName} onChange={(event) => setWorkspaceName(event.target.value)} placeholder={t.workspacePlaceholder}/></div><button className="cp-primary" disabled={busy || !workspaceName.trim()}>{busy ? '…' : t.create}</button><button type="button" className="cp-secondary" onClick={() => setCreateOpen(false)}>{t.cancel}</button></form>}
        {workspace && <>
          <div className="cp-statline"><span><i>{members.length}</i>{t.members}</span><span><i>{invitations.filter((item) => !item.accepted_at && !item.revoked_at && !isExpired(item.expires_at)).length}</i>{t.pending}</span><span><i>{runners.filter((item) => !item.revoked_at && !isExpired(item.expires_at)).length}</i>{t.runners}</span></div>
          {section === 'members' && <>
            {canAdmin && <form className="cp-invite-form" onSubmit={(event) => { event.preventDefault(); void createInvitation() }}><div className="cp-form-heading"><div><h2>{t.inviteMember}</h2><p>{t.ownerAdmin}</p></div><MailPlus size={19}/></div><div className="cp-form-row"><div className="cp-field grow"><label htmlFor="cp-invite-email">{t.inviteEmail}</label><input id="cp-invite-email" type="email" required maxLength={254} value={inviteEmail} onChange={(event) => setInviteEmail(event.target.value)}/></div><div className="cp-field"><label htmlFor="cp-invite-role">{t.inviteRole}</label><select id="cp-invite-role" value={inviteRole} onChange={(event) => setInviteRole(event.target.value as Role)}>{roleOptions.filter((role) => workspace.role === 'Owner' || !['Owner', 'Admin'].includes(role)).map((role) => <option key={role}>{role}</option>)}</select></div><button className="cp-primary" disabled={busy || !inviteEmail.trim()}>{busy ? '…' : t.sendInvite}</button></div></form>}
            <div className="cp-table-wrap"><table><thead><tr><th>{t.member}</th><th>{t.role}</th><th>{t.joined}</th><th>{t.actions}</th></tr></thead><tbody>{members.map((member) => <tr key={member.subject}><td><div className="cp-person"><span className="cp-avatar small">{member.email.slice(0,1).toUpperCase()}</span><span><b>{member.email}</b><small>{member.subject}</small></span></div></td><td>{canAdmin ? <select className="cp-role-select" value={member.role} onChange={(event) => void saveMemberRole(member, event.target.value as Role)} disabled={busy || (workspace.role !== 'Owner' && ['Owner', 'Admin'].includes(member.role))}>{roleOptions.filter((role) => workspace.role === 'Owner' || !['Owner', 'Admin'].includes(role)).map((role) => <option key={role}>{role}</option>)}</select> : <span className="cp-role-badge">{member.role}</span>}</td><td>{friendlyDate(member.created_at, locale)}</td><td>{canAdmin && member.subject !== identity.subject && <button className="cp-text-danger" onClick={() => removeMember(member)} disabled={busy}>{t.remove}</button>}</td></tr>)}</tbody></table>{!members.length && <p className="cp-empty">{t.noMembers}</p>}</div>
          </>}
          {section === 'invitations' && <div className="cp-table-wrap"><table><thead><tr><th>{t.member}</th><th>{t.role}</th><th>{t.status}</th><th>{t.expires}</th><th>{t.actions}</th></tr></thead><tbody>{invitations.map((invite) => { const state = invite.revoked_at ? t.revoked : invite.accepted_at ? t.accepted : isExpired(invite.expires_at) ? t.expired : t.pending; return <tr key={invite.id}><td><div className="cp-person"><span className="cp-avatar small"><MailPlus size={14}/></span><span><b>{invite.email}</b><small>{invite.id}</small></span></div></td><td><span className="cp-role-badge">{invite.role}</span></td><td><span className={`cp-status ${invite.revoked_at ? 'revoked' : invite.accepted_at ? 'accepted' : isExpired(invite.expires_at) ? 'expired' : 'pending'}`}>{state}</span></td><td>{friendlyDate(invite.expires_at, locale)}</td><td>{canAdmin && !invite.accepted_at && !invite.revoked_at && !isExpired(invite.expires_at) && <button className="cp-text-danger" onClick={() => revokeInvitation(invite)} disabled={busy}>{t.revoke}</button>}</td></tr>})}</tbody></table>{!invitations.length && <p className="cp-empty">{t.noInvites}</p>}</div>}
          {section === 'runners' && <>
            {canAdmin && <form className="cp-invite-form" onSubmit={(event) => { event.preventDefault(); void createRunner() }}><div className="cp-form-heading"><div><h2>{t.registerRunner}</h2><p>{t.runnerExpiry}</p></div><KeyRound size={19}/></div><div className="cp-form-row"><div className="cp-field grow"><label htmlFor="cp-runner-name">{t.runnerName}</label><input id="cp-runner-name" required maxLength={100} value={runnerName} onChange={(event) => setRunnerName(event.target.value)} placeholder={t.runnerPlaceholder}/></div><button className="cp-primary" disabled={busy || !runnerName.trim()}>{busy ? '…' : t.register}</button></div></form>}
            <section className="cp-runner-setup" aria-labelledby="cp-runner-setup-title">
              <div className="cp-runner-setup-heading"><div><span className="cp-setup-step">01 / {t.runners}</span><h2 id="cp-runner-setup-title">{canAdmin ? t.runnerSetupTitle : t.runnerTeamTitle}</h2><p>{canAdmin ? t.runnerSetupCopy : t.runnerTeamCopy}</p></div><Activity size={18}/></div>
              {runnerForSetup ? <>
                <div className="cp-runner-setup-toolbar"><div className="cp-field grow"><label htmlFor="cp-runner-setup-select">{canAdmin ? t.runnerSetupSelect : t.runnerTeamSelect}</label><select id="cp-runner-setup-select" value={runnerForSetup.id} onChange={(event) => { setRunnerSetupId(event.target.value); setRunnerSetupCopied(false) }}>{selectableSetupRunners.map((runner) => <option key={runner.id} value={runner.id}>{runner.name} · {runner.id}</option>)}</select></div>{canAdmin && <button className="cp-secondary cp-copy-setup" onClick={() => void copyRunnerIdentityValues()}>{runnerSetupCopied ? <Check size={14}/> : <Copy size={14}/>} {runnerSetupCopied ? t.runnerSetupCopied : t.runnerSetupCopyButton}</button>}{runnerAppDestination && <button className="cp-secondary cp-copy-setup" onClick={() => void run(openSupportApp)} disabled={busy}><ExternalLink size={14}/>{canAdmin ? t.openRunnerApp : t.openSupportApp}</button>}</div>
                {runnerAppDestination && <p className="cp-section-note">{t.runnerHandoffNote}</p>}
                {!canAdmin && !runnerAppDestination && <p className="cp-runner-setup-empty" role="status">{t.runnerAppMissingForMember}</p>}
                {canAdmin && <div className="cp-runner-app-url"><div className="cp-field grow"><label htmlFor="cp-runner-app-url">{t.runnerAppUrl}</label><input id="cp-runner-app-url" type="url" maxLength={2048} value={runnerAppUrlDraft} onChange={(event) => setRunnerAppUrlDraft(event.target.value)} placeholder={t.runnerAppUrlPlaceholder} aria-describedby="cp-runner-app-url-help"/><small id="cp-runner-app-url-help">{t.runnerAppUrlHelp}</small></div><button className="cp-secondary" onClick={() => void saveRunnerAppUrl()} disabled={busy}>{busy ? '…' : t.saveRunnerAppUrl}</button></div>}
                {canAdmin && <><pre className="cp-runner-env"><code>{runnerSetupEnvironment || (locale === 'fr' ? 'Générez la configuration complète après avoir enregistré l’URL du runner.' : 'Generate the complete configuration after saving the runner URL.')}</code></pre><div className="cp-runner-setup-notes"><p>{t.runnerSetupAuthNote}</p><p>{t.runnerSetupTokenNote}</p><p>{t.runnerSetupHeartbeatNote}</p></div></>}
              </> : <p className="cp-runner-setup-empty" role="status">{canAdmin ? (runners.length ? t.runnerSetupUnavailable : t.runnerSetupMissing) : t.runnerMemberRunnerUnavailable}</p>}
            </section>
            <div className="cp-table-wrap"><table><thead><tr><th>{t.runnerName}</th><th>{t.status}</th><th>{t.heartbeat}</th><th>{t.expires}</th><th>{t.actions}</th></tr></thead><tbody>{runners.map((runner) => { const expired = isExpired(runner.expires_at); const stopped = Boolean(runner.revoked_at); const isRecent = hasRecentHeartbeat(runner.last_heartbeat_at); return <tr key={runner.id}><td><div className="cp-person"><span className="cp-avatar small"><Activity size={14}/></span><span><b>{runner.name}</b><small>{runner.id}</small></span></div></td><td><span className={`cp-status ${stopped || expired ? 'revoked' : isRecent ? 'accepted' : 'pending'}`}>{stopped ? t.revoked : expired ? t.expired : isRecent ? t.recent : t.offline}</span></td><td>{friendlyDate(runner.last_heartbeat_at, locale)}</td><td>{friendlyDate(runner.expires_at, locale)}</td><td>{canAdmin && !stopped && !expired && <><button className="cp-text-action" onClick={() => rotateRunnerCredential(runner)} disabled={busy}>{t.rotateRunner}</button><button className="cp-text-danger" onClick={() => revokeRunner(runner)} disabled={busy}>{t.revoke}</button></>}</td></tr>})}</tbody></table>{!runners.length && <p className="cp-empty">{t.noRunners}</p>}</div>
          </>}
          {section === 'audit' && <>
            <p className="cp-section-note">{t.auditHelp}</p>
            <section className="cp-activity-summary" aria-labelledby="cp-recent-run-activity">
              <div className="cp-activity-heading"><div><h2 id="cp-recent-run-activity">{t.recentRunActivity}</h2><p>{t.recentRunActivityHelp}</p></div><Activity size={18}/></div>
              <div className="cp-activity-grid">
                <article><span>{t.decisions}</span><strong>{runActivity.decisions}</strong><small>{t.decisionBreakdown(runActivity.approved, runActivity.edited, runActivity.rejected)}</small></article>
                <article><span>{t.confirmedReplies}</span><strong>{runActivity.published}</strong><small>{t.uncertainReplies}: {runActivity.unknown} · {t.failedReplies}: {runActivity.failed}</small></article>
                <article><span>{t.simulatedReplies}</span><strong>{runActivity.simulated}</strong><small>{locale === 'fr' ? 'Aucune écriture externe' : 'No external write'}</small></article>
                <article><span>{t.modelRequestAttempts}</span><strong>{runActivity.modelCalls}</strong><small>{t.modelRequestAttemptsHelp}</small></article>
              </div>
            </section>
            {auditStorage && <section className="cp-activity-summary" aria-labelledby="cp-audit-storage-title">
              <div className="cp-activity-heading"><div><h2 id="cp-audit-storage-title">{t.auditStorage}</h2><p>{auditRetentionCopy[locale].help}</p></div><ShieldCheck size={18}/></div>
              <form className="cp-form-row" onSubmit={(event) => { event.preventDefault(); void saveAuditRetention() }}>
                <div className="cp-field"><label htmlFor="cp-audit-retention">{auditRetentionCopy[locale].label}</label><input id="cp-audit-retention" type="number" min={30} max={3650} step={1} value={auditRetentionDays} onChange={(event) => setAuditRetentionDays(event.target.value)} /></div>
                <button className="cp-secondary" disabled={busy}>{auditRetentionCopy[locale].save}</button>
                <span className="cp-status accepted">{auditRetentionCopy[locale].current(auditStorage.retention_days)}</span>
              </form>
              <div className="cp-activity-grid">
                <article><span>{t.auditRows}</span><strong>{auditStorage.row_count.toLocaleString(locale)}</strong><small>{auditRetentionCopy[locale].current(auditStorage.retention_days)}</small></article>
                <article><span>{t.auditOldest}</span><strong className="cp-activity-date">{auditStorage.oldest_received_at ? friendlyDate(auditStorage.oldest_received_at, locale) : t.never}</strong><small>{t.auditStorage}</small></article>
                <article><span>{t.auditNewest}</span><strong className="cp-activity-date">{auditStorage.newest_received_at ? friendlyDate(auditStorage.newest_received_at, locale) : t.never}</strong><small>{t.auditStorage}</small></article>
              </div>
              {auditStorage.by_event_type.length > 0 && <ul className="cp-audit-storage-types" aria-label={t.auditTypes}>{auditStorage.by_event_type.map((item) => <li key={item.event_type}><code>{item.event_type}</code><strong>{item.row_count.toLocaleString(locale)}</strong></li>)}</ul>}
              <div className="cp-activity-grid">
                <article><span>{t.auditControlRows}</span><strong>{auditStorage.control_plane.row_count.toLocaleString(locale)}</strong><small>{auditRetentionCopy[locale].current(auditStorage.retention_days)}</small></article>
                <article><span>{t.auditOldest}</span><strong className="cp-activity-date">{auditStorage.control_plane.oldest_occurred_at ? friendlyDate(auditStorage.control_plane.oldest_occurred_at, locale) : t.never}</strong><small>{t.auditStorage}</small></article>
                <article><span>{t.auditNewest}</span><strong className="cp-activity-date">{auditStorage.control_plane.newest_occurred_at ? friendlyDate(auditStorage.control_plane.newest_occurred_at, locale) : t.never}</strong><small>{t.auditStorage}</small></article>
              </div>
              {auditStorage.control_plane.by_event_type.length > 0 && <ul className="cp-audit-storage-types" aria-label={t.auditControlTypes}>{auditStorage.control_plane.by_event_type.map((item) => <li key={item.event_type}><code>{item.event_type}</code><strong>{item.row_count.toLocaleString(locale)}</strong></li>)}</ul>}
            </section>}
            <div className="cp-table-wrap"><table><thead><tr><th>{t.created}</th><th>{t.actions}</th><th>{t.member}</th><th>{t.workspace}</th></tr></thead><tbody>{audit.map((event) => { const actor = members.find((member) => member.audit_subject_id === event.actor_subject)?.email ?? event.actor_subject; const target = event.target_type === 'membership' ? members.find((member) => member.audit_subject_id === event.target_id)?.email ?? event.target_id : event.target_id; return <tr key={event.id}><td>{friendlyDate(event.occurred_at, locale)}</td><td><span className="cp-event-type">{event.event_type}</span></td><td>{actor}</td><td>{event.target_type} · {target}</td></tr> })}</tbody></table>{!audit.length && <p className="cp-empty">{t.noAudit}</p>}</div>
          </>}
          {section === 'members' && <form className="cp-redeem" onSubmit={(event) => { event.preventDefault(); void redeemInvitation() }}><div><h2>{t.redeem}</h2><p>{locale === 'fr' ? 'Utilisez l’identifiant et le jeton reçus par un canal sécurisé.' : 'Use the ID and token received through a secure channel.'}</p></div><div className="cp-form-row"><div className="cp-field"><label htmlFor="cp-redeem-id">{t.redeemId}</label><input id="cp-redeem-id" value={redeemId} onChange={(event) => setRedeemId(event.target.value)} required/></div><div className="cp-field grow"><label htmlFor="cp-redeem-token">{t.redeemToken}</label><input id="cp-redeem-token" type="password" autoComplete="off" value={redeemToken} onChange={(event) => setRedeemToken(event.target.value)} required/></div><button className="cp-secondary" disabled={busy || !redeemId || !redeemToken}>{t.acceptInvite}</button></div></form>}
          <p className="cp-footnote">{t.ownerAdmin}</p>
        </>}
      </div>
    </section>
    {credential && <div className="cp-credential-backdrop" role="presentation"><section className="cp-credential" role="dialog" aria-modal="true" aria-labelledby="cp-credential-title"><button className="cp-dialog-close" onClick={() => setCredential(null)} aria-label={t.close}><X size={16}/></button><span className="cp-dialog-mark"><KeyRound size={19}/></span><div className="cp-once-label">{t.oneTime}</div><h2 id="cp-credential-title">{credential.kind === 'runner-rotation' ? t.rotateRunner : t.credentialTitle}</h2><p>{credential.kind === 'runner-rotation' ? t.runnerRotationCopy(friendlyDate(credential.overlapUntil ?? credential.expiresAt, locale)) : t.credentialCopy}</p><dl><div><dt>{credential.kind === 'invitation' ? t.invitationId : t.runnerId}</dt><dd>{credential.id}</dd></div><div><dt>{t.expires}</dt><dd>{friendlyDate(credential.expiresAt, locale)}</dd></div></dl><label className="cp-secret-label" htmlFor="cp-one-time-token">{t.token}</label><div className="cp-secret-row"><input id="cp-one-time-token" readOnly value={credential.token} onFocus={(event) => event.currentTarget.select()}/><button className="cp-primary" onClick={() => void copyToken()}>{copied ? <Check size={14}/> : <Copy size={14}/>} {copied ? t.copied : t.copyToken}</button></div><button className="cp-secondary cp-dialog-done" onClick={() => setCredential(null)}>{t.close}</button></section></div>}
  </main>
}
