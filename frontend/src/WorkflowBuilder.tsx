import { useEffect, useMemo, useRef, useState } from 'react'
import type { DragEvent } from 'react'
import {
  ArrowDown, ArrowDownUp, ArrowLeft, ArrowRight, ArrowUp, Bot, Check, ChevronDown,
  CircleAlert, ClipboardCheck, Clock3, FileCheck2, FileSearch,
  GripVertical, History, Inbox, Languages, LockKeyhole, Minus, Play, Plus, Search, Settings2, ShieldCheck,
  Save, Trash2, UserRoundCheck, Waypoints, X,
} from 'lucide-react'
import './WorkflowBuilder.css'
import { apiFetch } from './runnerAuth'
import { translate } from './i18n'
import { reorderLinearNodes } from './linearReorder'
import { buildStarterConnections, routingModeForAgentCount, supportedStarterNodeOrder } from './linearTopology'
import { addWorkflowConnection, availableWorkflowNodeTypes, supportedNodeKind, topologicalWorkflowOrder } from './workflowGraphModel'
import type { SupportLevel } from './linearTopology'

export type WorkflowBuilderLocale = 'en' | 'fr'

type NodeKind = 'trigger' | 'normalize' | 'triage' | 'knowledge' | 'agent' | 'verify' | 'approval' | 'publish'
const SUPPORT_LEVELS: SupportLevel[] = ['N1', 'N2', 'N3', 'N3+']
type FlowNode = { id: string; kind: NodeKind; title: string; subtitle: string; instructions?: string; instructionsLocaleGenerated?: boolean; localeGenerated?: boolean; definitionType?: string; role?: string; approvalRole?: 'Owner' | 'Admin' | 'Approver'; provider?: string; modelRef?: string; allowedTools?: string[]; routeLevels?: SupportLevel[]; active?: boolean }
type DefinitionNode = { id: string; type: string; name: string; config: Record<string, unknown> }
type WorkflowDefinition = {
  schema_version: 1; id: string; name: string; version: number; status: 'draft'
  trigger_node_id: string; nodes: DefinitionNode[]; connections: { id: string; source: string; target: string; condition?: string | null }[]
}
type WorkflowConnection = WorkflowDefinition['connections'][number]
type WorkflowBundle = {
  draft: { definition: WorkflowDefinition; revision: number; updated_at: string } | null
  published: { definition: Omit<WorkflowDefinition, 'status'> & { status: 'published' }; published_at: string; content_hash: string }[]
}
type WorkflowListItem = { id: string; name: string; draft_version: number | null; draft_revision: number | null; published_version: number | null; published_at: string | null }
type PublishedVersion = WorkflowBundle['published'][number]
type ModelProfile = { id: string; provider: string; model: string }

type Props = { locale?: WorkflowBuilderLocale; onLocaleChange?: (locale: WorkflowBuilderLocale) => void; activeWorkflowId?: string; onWorkflowSelect?: (workflowId: string) => void; onOpenConnections?: () => void; onReturnToSetup?: () => void; onRunPublishedWorkflow?: (workflowId: string, version: number, contentHash: string, mode?: 'live' | 'synthetic_test') => Promise<void>; onOpenRuns?: () => void; canRunPublishedWorkflow?: boolean; externalConsentMissing?: boolean; selectedTicketSource?: string; canRunSyntheticWorkflow?: boolean; sampleRunCallLimits?: { perRun: number; perDay: number }; sampleRunUsage?: { available: boolean; reserved: number; remaining: number; limit: number; utc_day: string }; canEditWorkflow?: boolean; canManageConnections?: boolean; runningPublishedWorkflow?: boolean; executionError?: string; connectionsRevision?: number }
type ConnectionBindings = {
  jiraReady: boolean; serviceNowReady: boolean; itsmProvider: string; knowledgeReady: boolean; knowledgeMode: string
  modelReady: boolean; provider: string; model: string; modelRef: string; modelProfiles: ModelProfile[]
}

const copy = {
  en: {
    eyebrow: 'WORKFLOW STUDIO', title: 'Support intake', crumb: 'Workflows', draft: 'Draft · local',
    newWorkflow: 'New workflow', workflowNamePlaceholder: 'Workflow name', createWorkflow: 'Create', cancelCreateWorkflow: 'Cancel', createWorkflowFailed: 'Could not create the workflow. Try a different name.', discardUnsavedWorkflow: 'Discard unsaved changes to this workflow?',
    subtitle: 'Build a reviewable support flow, step by step.', trigger: 'Trigger', action: 'Action', ai: 'AI agent', review: 'Review',
    addNode: 'Add a step', palette: 'Step library', search: 'Search steps', paletteComplete: 'This flow already contains every step the current runner can execute. Use the agent settings to configure support-level routes.', noPaletteResults: 'No matching steps.', canvas: 'Workflow canvas',
    zoomOut: 'Zoom out', zoomIn: 'Zoom in', fit: 'Fit workflow', inspector: 'Step settings',
    moveEarlier: 'Move step earlier', moveLater: 'Move step later', stepOrder: 'Step order',
    orderHint: 'Edit outgoing connections below to add branches and joins. The runner checks cycles, connectors, and approval before a graph can run.',
    loadingEditor: 'Loading the saved workflow and checking connections…',
    selectNode: 'Select a step to view its settings.', name: 'Name', description: 'Description', agentInstructions: 'Agent instructions (up to 240 characters)', agentInstructionsHelp: 'Added as bounded drafting guidance. This cannot grant tools or bypass human approval.', agentInstructionsDefault: 'Draft a concise, empathetic support reply using approved evidence only. State what is unknown, ask for the minimum details needed, and never request secrets or claim an action was completed.', model: 'Model provider',
    enableTierRouting: 'Four specialist agents', collapseTierRouting: 'Linear shared agent', groupTierRouting: 'Two agent groups', tierRoutingHelp: 'Choose one linear shared agent, a generalist for N1/N2 plus a specialist for N3/N3+, or one agent per support level. Every route rejoins at the same independent check and human approval.',
    tools: 'Approved tools', toolKnowledge: 'Search approved knowledge', role: 'Agent role', approvalGate: 'Approval gate', approvalRequiredRole: 'Minimum role required to review', approverRole: 'Approver', adminRole: 'Admin', ownerRole: 'Owner', on: 'Required', requiredForWrite: 'Required before any external reply',
    localNotice: 'Runs execute on this connected runner. A workspace role controls who can edit, run, review, and configure connections.',
    readOnlyRole: 'Your workspace role allows you to view workflows but not edit them.', manageConnectionsRole: 'Only workspace Owners and Admins can change connections.',
    save: 'Save draft', publishAction: 'Publish version', saved: 'Saved locally', saving: 'Saving…', publishing: 'Publishing…',
    publishBlocked: 'This flow is not ready to publish. Configure its connections and model first.',
    unsupportedGraph: 'This graph contains a node type or connection the editor cannot safely preserve. It is read-only to prevent data loss.',
    edgeSettings: 'Connections', edgeTarget: 'Connect to step', edgeCondition: 'Route condition', edgeUnconditional: 'Always', edgeAdd: 'Add connection', edgeRemove: 'Remove connection', noOutgoingEdges: 'No outgoing connections.',
    concurrentDraft: 'A draft was created in another tab. Reload the workflow before saving to avoid overwriting those changes.',
    validate: 'Validate flow', add: 'Add step', close: 'Close', remove: 'Remove step', output: 'Output',
    ticket: 'Ticket received', ticketSub: 'New request · source connector', normalize: 'Normalize ticket', normalizeSub: 'Clean text and line endings', triage: 'Classify & route', triageSub: 'Set category, priority, and route',
    knowledge: 'Search knowledge', knowledgeSub: 'Approved local support sources', agent: 'Draft response', agentSub: 'Support agent · BYOK model',
    verify: 'Independent check', verifySub: 'Evidence, policy & completeness', approval: 'Human approval', approvalSub: 'Review draft before release',
    publish: 'Publish response', publishSub: 'Send reply to source ticket',
    nodeTypes: ['Ticket trigger', 'Normalize ticket', 'Triage & route', 'Knowledge search', 'AI agent', 'Independent verifier', 'Human approval', 'Publish reply'],
    validationTitle: 'Flow validation', valid: 'The flow has one entry point and an approval gate before publishing.',
    invalid: 'Check the flow before using it.', triggerMissing: 'Add a ticket trigger.', approvalMissing: 'Put a human approval step before publishing.', disconnected: 'Every step must be connected to the flow.',
    removeConfirm: 'Remove this step?', noTools: 'Execution currently allows approved knowledge search only.', modelLocal: 'Choose a configured model',
    stepCount: 'steps', runTab: 'Runs', workflowTab: 'Workflow', connections: 'Connections', status: 'Not published', publishedStatus: 'Published · v{version}', draftPublishedStatus: 'Draft · last published v{version}',
    configure: 'Configure', jiraConnected: 'Jira configured', jiraMissing: 'Jira setup needed', syntheticTickets: 'Synthetic tickets',
    knowledgeConnected: 'Knowledge ready', knowledgeDemo: 'Demo knowledge', knowledgeMissing: 'Knowledge setup needed',
    modelConfigured: 'Settings saved · connection not tested', modelDemo: 'Synthetic demo', modelMissing: 'Model setup needed',
    history: 'History', publishedHistory: 'Published versions', noPublishedVersions: 'No published versions yet.',
    version: 'Version', publishedAt: 'Published', contentHash: 'Content hash', latestVersion: 'Latest version',
    forkLatest: 'Fork latest as draft', forking: 'Creating draft…', historyLoading: 'Loading published versions…',
    historyLoadError: 'Could not load published versions. Try again.', closeHistory: 'Close version history',
    forkConfirm: 'Create a new editable draft from the latest published version? Unsaved editor changes will be replaced.',
    forkCreated: 'A new draft was created from the latest published version.',
    draftAlreadyExists: 'A draft already exists on the server. Reload the workflow before continuing to avoid overwriting it.',
    forkFailed: 'Could not create a draft from the latest published version.',
    executionDisclosure: 'Supported workflow graphs execute on the connected runner. Every external publication is a separate action and still requires a human decision.', validationUnavailable: 'The server could not validate this flow. Check your connection and try again.', serverRejected: 'The server rejected this flow without a detailed explanation.', externalConsentMissing: 'Review and enable external model data processing in Connections before running this workflow.',
    runLatest: 'Run on selected ticket', runTooltip: 'Run the published workflow. A person reviews the draft before a separate reply can be published.', runSample: 'Test with sample', sampleUnavailable: 'Select a synthetic lab ticket and configure Demo or a live model. External providers require explicit data-processing consent.', sampleRunDisclosure: 'Uses fictional ticket data and bundled knowledge. The selected model may be called and count against usage limits. No live ITSM, remote knowledge source, or external write is used.', sampleRunLimits: 'Maximum: {perRun} model request attempts per run; {remaining} of {perDay} workspace attempts remain today (UTC).', sampleQuotaUnavailable: 'Workspace model usage is unavailable, so live sample runs are paused.', sampleQuotaReached: 'The workspace model request limit for today is reached. Wait for the UTC reset or ask an admin to review the quota.', sampleNeedsPublish: 'Publish this workflow version first. This does not publish a ticket reply or contact external services.', sampleNeedsPublishReadOnly: 'Ask a workspace member with workflow editing access to publish a workflow version before testing a sample.', runningFlow: 'Starting run…', runUnavailable: 'Publish a valid workflow graph and configure its ITSM connection, knowledge source, and model before running.', sourceMismatch: 'The selected ticket comes from a different ITSM connection than this workflow.', returnToSetup: 'Return to activation checks',
  },
  fr: {
    eyebrow: 'STUDIO DE WORKFLOWS', title: 'Entrée du support', crumb: 'Workflows', draft: 'Brouillon · local',
    newWorkflow: 'Nouveau workflow', workflowNamePlaceholder: 'Nom du workflow', createWorkflow: 'Créer', cancelCreateWorkflow: 'Annuler', createWorkflowFailed: 'Impossible de créer ce workflow. Essayez un autre nom.', discardUnsavedWorkflow: 'Abandonner les modifications non enregistrées de ce workflow ?',
    subtitle: 'Construisez un flux support vérifiable, étape par étape.', trigger: 'Déclencheur', action: 'Action', ai: 'Agent IA', review: 'Revue',
    addNode: 'Ajouter une étape', palette: 'Bibliothèque d’étapes', search: 'Rechercher une étape', paletteComplete: 'Ce flux contient déjà toutes les étapes exécutables par le runner. Configurez le routage par niveau dans les paramètres de l’agent.', noPaletteResults: 'Aucune étape correspondante.', canvas: 'Canvas du workflow',
    zoomOut: 'Dézoomer', zoomIn: 'Zoomer', fit: 'Ajuster le workflow', inspector: 'Paramètres de l’étape',
    moveEarlier: 'Déplacer l’étape plus tôt', moveLater: 'Déplacer l’étape plus tard', stepOrder: 'Ordre des étapes',
    orderHint: 'Modifiez les connexions sortantes ci-dessous pour ajouter des voies et des jonctions. Le moteur vérifie les cycles, les connecteurs et la validation avant exécution.',
    loadingEditor: 'Chargement du workflow enregistré et vérification des connexions…',
    selectNode: 'Sélectionnez une étape pour afficher ses paramètres.', name: 'Nom', description: 'Description', agentInstructions: 'Instructions de l’agent (240 caractères maximum)', agentInstructionsHelp: 'Elles guident la rédaction dans une limite définie. Elles ne peuvent pas ajouter d’outils ni contourner la validation humaine.', agentInstructionsDefault: 'Rédigez une réponse de support concise et empathique à partir des seules preuves approuvées. Indiquez les inconnues, demandez le minimum d’informations utiles et ne demandez jamais de secret ni ne prétendez qu’une action a été effectuée.', model: 'Fournisseur du modèle',
    enableTierRouting: 'Quatre agents spécialisés', collapseTierRouting: 'Agent commun linéaire', groupTierRouting: 'Deux groupes d’agents', tierRoutingHelp: 'Choisissez un agent commun linéaire, un généraliste N1/N2 et un spécialiste N3/N3+, ou un agent par niveau. Toutes les voies rejoignent le même contrôle indépendant puis la validation humaine.',
    tools: 'Outils autorisés', toolKnowledge: 'Rechercher dans les sources approuvées', role: 'Rôle de l’agent', approvalGate: 'Validation humaine', approvalRequiredRole: 'Rôle minimum pour valider', approverRole: 'Approbateur', adminRole: 'Admin', ownerRole: 'Propriétaire', on: 'Requise', requiredForWrite: 'Requise avant toute réponse externe',
    localNotice: 'Les exécutions utilisent ce runner connecté. Le rôle de l’espace détermine qui peut modifier, exécuter, relire et configurer les connexions.',
    readOnlyRole: 'Votre rôle dans l’espace permet de consulter les workflows, pas de les modifier.', manageConnectionsRole: 'Seuls les Owners et Admins peuvent modifier les connexions.',
    save: 'Enregistrer le brouillon', publishAction: 'Publier la version', saved: 'Enregistré localement', saving: 'Enregistrement…', publishing: 'Publication…',
    publishBlocked: 'Ce flux ne peut pas être publié. Configurez ses connexions et son modèle.',
    unsupportedGraph: 'Ce graphe contient un type d’étape ou une connexion que l’éditeur ne peut pas préserver. Il est en lecture seule pour éviter toute perte de données.',
    edgeSettings: 'Connexions', edgeTarget: 'Relier à une étape', edgeCondition: 'Condition de routage', edgeUnconditional: 'Toujours', edgeAdd: 'Ajouter une connexion', edgeRemove: 'Supprimer la connexion', noOutgoingEdges: 'Aucune connexion sortante.',
    concurrentDraft: 'Un brouillon a été créé dans un autre onglet. Rechargez le workflow avant d’enregistrer pour éviter d’écraser ses modifications.',
    validate: 'Valider le flux', add: 'Ajouter', close: 'Fermer', remove: 'Supprimer l’étape', output: 'Résultat',
    ticket: 'Ticket reçu', ticketSub: 'Nouvelle demande · connecteur ITSM', normalize: 'Normaliser le ticket', normalizeSub: 'Nettoyer le texte et les retours ligne', triage: 'Triage et routage', triageSub: 'Définir la catégorie, la priorité et le routage',
    knowledge: 'Recherche documentaire', knowledgeSub: 'Sources locales de support approuvées', agent: 'Rédiger une réponse', agentSub: 'Agent support · modèle BYOK',
    verify: 'Vérification indépendante', verifySub: 'Preuves, règles et complétude', approval: 'Validation humaine', approvalSub: 'Relire le brouillon avant envoi',
    publish: 'Publier la réponse', publishSub: 'Répondre sur le ticket source',
    nodeTypes: ['Déclencheur ticket', 'Normaliser le ticket', 'Triage et routage', 'Recherche documentaire', 'Agent IA', 'Vérificateur indépendant', 'Validation humaine', 'Publier la réponse'],
    validationTitle: 'Validation du flux', valid: 'Le flux a un point d’entrée et une validation avant publication.',
    invalid: 'Corrigez le flux avant de l’utiliser.', triggerMissing: 'Ajoutez un déclencheur de ticket.', approvalMissing: 'Placez une validation humaine avant la publication.', disconnected: 'Toutes les étapes doivent être reliées au flux.',
    removeConfirm: 'Supprimer cette étape ?', noTools: 'Seule la recherche documentaire approuvée est actuellement exécutable.', modelLocal: 'Choisissez un modèle configuré',
    stepCount: 'étapes', runTab: 'Exécutions', workflowTab: 'Workflow', connections: 'Connexions', status: 'Non publié', publishedStatus: 'Publiée · v{version}', draftPublishedStatus: 'Brouillon · dernière publication v{version}',
    configure: 'Configurer', jiraConnected: 'Jira configuré', jiraMissing: 'Jira à configurer', syntheticTickets: 'Tickets synthétiques',
    knowledgeConnected: 'Documentation prête', knowledgeDemo: 'Documentation démo', knowledgeMissing: 'Documentation à configurer',
    modelConfigured: 'Paramètres enregistrés · connexion non testée', modelDemo: 'Démo synthétique', modelMissing: 'Modèle à configurer',
    history: 'Historique', publishedHistory: 'Versions publiées', noPublishedVersions: 'Aucune version publiée pour le moment.',
    version: 'Version', publishedAt: 'Publiée', contentHash: 'Empreinte du contenu', latestVersion: 'Dernière version',
    forkLatest: 'Créer un brouillon depuis la dernière version', forking: 'Création du brouillon…', historyLoading: 'Chargement des versions publiées…',
    historyLoadError: 'Impossible de charger les versions publiées. Réessayez.', closeHistory: 'Fermer l’historique des versions',
    forkConfirm: 'Créer un brouillon modifiable depuis la dernière version publiée ? Les modifications non enregistrées seront remplacées.',
    forkCreated: 'Un nouveau brouillon a été créé depuis la dernière version publiée.',
    draftAlreadyExists: 'Un brouillon existe déjà sur le serveur. Rechargez le workflow avant de continuer pour éviter de l’écraser.',
    forkFailed: 'Impossible de créer un brouillon depuis la dernière version publiée.',
    executionDisclosure: 'Les graphes pris en charge s’exécutent sur le runner connecté. Toute publication externe reste une action distincte qui exige une décision humaine.', validationUnavailable: 'Le serveur n’a pas pu valider ce flux. Vérifiez la connexion puis réessayez.', serverRejected: 'Le serveur a refusé ce flux sans fournir de détail.', externalConsentMissing: 'Examinez et activez le traitement par un modèle externe dans Connexions avant de lancer ce workflow.',
    runLatest: 'Exécuter sur le ticket sélectionné', runTooltip: 'Lance le workflow publié. Une personne relit le brouillon avant toute publication séparée de la réponse.', runSample: 'Tester avec un exemple', sampleUnavailable: 'Sélectionnez un ticket synthétique du labo et configurez le fournisseur Démo ou un modèle actif. Le consentement est requis pour un fournisseur externe.', sampleRunDisclosure: 'Utilise un ticket fictif et la documentation intégrée. Le modèle sélectionné peut être appelé et consommer votre quota. Aucun ITSM réel, source documentaire distante ou envoi externe ne sera utilisé.', sampleRunLimits: 'Plafond : {perRun} appels modèle par exécution ; {remaining} tentatives de l’espace sur {perDay} restent aujourd’hui (UTC).', sampleQuotaUnavailable: 'Le quota d’appels modèle de l’espace est indisponible : les tests live sont suspendus.', sampleQuotaReached: 'Le quota d’appels modèle de l’espace est épuisé pour aujourd’hui. Attendez la remise à zéro UTC ou demandez à un admin de vérifier le quota.', sampleNeedsPublish: 'Publiez d’abord cette version du workflow. Aucune réponse ne sera publiée sur un ticket et aucun service externe ne sera appelé.', sampleNeedsPublishReadOnly: 'Demandez à un membre de l’espace disposant du droit de modifier les workflows de publier une version avant de tester un exemple.', runningFlow: 'Démarrage…', runUnavailable: 'Publiez un graphe valide, puis configurez la connexion ITSM, la source de connaissances et le modèle.', sourceMismatch: 'Le ticket sélectionné ne provient pas de la connexion ITSM choisie pour ce workflow.', returnToSetup: 'Revenir aux vérifications d’activation',
  },
} as const

function defaultNodeText(kind: NodeKind, t: (typeof copy)[WorkflowBuilderLocale]) {
  const text = {
    trigger: { title: t.ticket, subtitle: t.ticketSub }, normalize: { title: t.normalize, subtitle: t.normalizeSub }, triage: { title: t.triage, subtitle: t.triageSub },
    knowledge: { title: t.knowledge, subtitle: t.knowledgeSub }, agent: { title: t.agent, subtitle: t.agentSub },
    verify: { title: t.verify, subtitle: t.verifySub }, approval: { title: t.approval, subtitle: t.approvalSub },
    publish: { title: t.publish, subtitle: t.publishSub },
  }
  return text[kind]
}

const makeStarter = (t: (typeof copy)[WorkflowBuilderLocale]): FlowNode[] => (['trigger', 'normalize', 'triage', 'knowledge', 'agent', 'verify', 'approval', 'publish'] as NodeKind[]).map((kind) => ({
  id: ({ trigger: 'ticket', normalize: 'normalize', triage: 'triage', knowledge: 'knowledge', agent: 'agent', verify: 'verify', approval: 'approval', publish: 'publish' })[kind],
  kind, ...defaultNodeText(kind, t), localeGenerated: true,
  ...(kind === 'agent' ? { instructions: t.agentInstructionsDefault, instructionsLocaleGenerated: true, role: 'Support analyst', provider: '', modelRef: 'primary', allowedTools: ['knowledge.search'] } : {}),
  ...(kind === 'approval' ? { approvalRole: 'Approver' as const } : {}),
}))

const starterConnections = (nodes: FlowNode[]): WorkflowConnection[] => buildStarterConnections(nodes.map((node) => ({
  id: node.id,
  type: nodeTypeByKind[node.kind],
  routeLevels: node.routeLevels,
}))) ?? []

const icons = {
  trigger: Inbox, normalize: FileCheck2, triage: ArrowDownUp, knowledge: FileSearch, agent: Bot,
  verify: ShieldCheck, approval: UserRoundCheck, publish: ArrowRight,
} satisfies Record<NodeKind, typeof Inbox>

const typeColors: Record<NodeKind, string> = {
  trigger: 'blue', normalize: 'slate', triage: 'slate', knowledge: 'violet', agent: 'amber',
  verify: 'green', approval: 'rose', publish: 'green',
}

const nodeTypeByKind: Record<NodeKind, string> = {
  trigger: 'ticket.trigger', normalize: 'ticket.normalize', triage: 'support.triage', knowledge: 'knowledge.search',
  agent: 'ai.agent', verify: 'review.verify', approval: 'review.human_approval',
  publish: 'itsm.publish',
}

function toDefinition(nodes: FlowNode[], connections: WorkflowConnection[], version: number, bindings: ConnectionBindings | null, workflowId: string, workflowName: string): WorkflowDefinition {
  const definitionNodes: DefinitionNode[] = nodes.map((node) => {
    let config: Record<string, unknown> = {}
    const syntheticConnection = 'synthetic-ticket-source'
    const connectionRef = bindings?.itsmProvider || (bindings?.provider === 'demo' ? syntheticConnection : 'unconfigured-itsm-connection')
    if (node.kind === 'trigger') config = { connection_ref: connectionRef }
    if (node.kind === 'knowledge') config = {
      source_ref: bindings?.knowledgeReady
        ? bindings.knowledgeMode === 'local' ? 'local-approved-knowledge'
          : bindings.knowledgeMode === 'confluence' ? 'confluence-approved-knowledge'
            : bindings.knowledgeMode === 'synthetic' ? 'synthetic-approved-knowledge'
              : 'unconfigured-knowledge-source'
        : 'unconfigured-knowledge-source',
    }
    if (node.kind === 'agent') {
      const selectedProfile = bindings?.modelProfiles.find((profile) => profile.id === node.modelRef)
        ?? (node.modelRef === bindings?.modelRef && bindings?.modelReady
          ? { id: 'primary', provider: bindings.provider, model: bindings.model }
          : undefined)
      config = {
        role: node.role || '', instructions: node.instructions || 'Draft a concise support response grounded in approved evidence.',
        model_ref: selectedProfile?.id ?? 'unconfigured-model',
        provider: selectedProfile?.provider ?? node.provider ?? '',
        allowed_tools: node.allowedTools ?? [],
      }
    }
    if (node.kind === 'approval') config = { required_role: node.approvalRole ?? 'Approver' }
    if (node.kind === 'publish') config = {
      connection_ref: connectionRef,
      operation: connectionRef === syntheticConnection ? 'simulate_only' : connectionRef === 'servicenow' ? 'approval_only' : 'public_reply',
    }
    return { id: node.id, type: node.definitionType ?? nodeTypeByKind[node.kind], name: node.title, config }
  })
  return {
    schema_version: 1, id: workflowId, name: workflowName, version, status: 'draft',
    trigger_node_id: nodes.find((node) => node.kind === 'trigger')?.id ?? 'missing-trigger',
    nodes: definitionNodes,
    connections,
  }
}

function fromDefinition(
  definition: Pick<WorkflowDefinition, 'nodes' | 'connections' | 'trigger_node_id'>,
  locale: WorkflowBuilderLocale,
): FlowNode[] {
  const nodeOrder = topologicalWorkflowOrder(definition)
  if (!nodeOrder) return []
  const nodesById = new Map(definition.nodes.map((node) => [node.id, node]))
  const routeLevelsByNodeId = new Map<string, SupportLevel[]>()
  definition.connections.forEach((edge) => {
    const match = edge.condition?.match(/^support_level:(N1|N2|N3|N3\+)$/)
    if (match) {
      const levels = routeLevelsByNodeId.get(edge.target) ?? []
      levels.push(match[1] as SupportLevel)
      routeLevelsByNodeId.set(edge.target, levels)
    }
  })
  return nodeOrder.flatMap((nodeId) => {
    const node = nodesById.get(nodeId)
    if (!node) return []
    const kind = supportedNodeKind(node.type)
    if (!kind) return []
    const configInstructions = typeof node.config.instructions === 'string' ? node.config.instructions : ''
    const labelsEn = defaultNodeText(kind, copy.en)
    const labelsFr = defaultNodeText(kind, copy.fr)
    const isDefaultTitle = node.name === labelsEn.title || node.name === labelsFr.title
    const legacyAgentDescription = kind === 'agent' && (configInstructions === labelsEn.subtitle || configInstructions === labelsFr.subtitle)
    const instructionsAreDefault = kind === 'agent' && (
      legacyAgentDescription || configInstructions === copy.en.agentInstructionsDefault || configInstructions === copy.fr.agentInstructionsDefault
    )
    const subtitle = kind === 'agent'
      ? (node.name === labelsFr.title ? labelsFr.subtitle : labelsEn.subtitle)
      : node.type
    const localeGenerated = isDefaultTitle
    return [{
      id: node.id, kind, title: node.name, subtitle, definitionType: node.type,
      localeGenerated, instructionsLocaleGenerated: instructionsAreDefault,
      instructions: kind === 'agent'
        ? (legacyAgentDescription || !configInstructions ? copy[locale].agentInstructionsDefault : configInstructions)
        : undefined,
      role: typeof node.config.role === 'string' ? node.config.role : undefined,
      provider: typeof node.config.provider === 'string' ? node.config.provider : undefined,
      modelRef: typeof node.config.model_ref === 'string' ? node.config.model_ref : undefined,
      allowedTools: Array.isArray(node.config.allowed_tools) ? node.config.allowed_tools.filter((tool): tool is string => tool === 'knowledge.search') : undefined,
      approvalRole: kind === 'approval' && ['Owner', 'Admin', 'Approver'].includes(String(node.config.required_role))
        ? node.config.required_role as 'Owner' | 'Admin' | 'Approver'
        : 'Approver',
      routeLevels: routeLevelsByNodeId.get(node.id),
    }]
  })
}

export default function WorkflowBuilder({ locale: initialLocale = 'en', onLocaleChange, activeWorkflowId = 'support-intake', onWorkflowSelect, onOpenConnections, onReturnToSetup, onRunPublishedWorkflow, onOpenRuns, canRunPublishedWorkflow = false, externalConsentMissing = false, selectedTicketSource = '', canRunSyntheticWorkflow = false, sampleRunCallLimits, sampleRunUsage, canEditWorkflow = true, canManageConnections = true, runningPublishedWorkflow = false, executionError = '', connectionsRevision = 0 }: Props) {
  const [localLocale, setLocalLocale] = useState<WorkflowBuilderLocale>(initialLocale)
  const locale = onLocaleChange ? initialLocale : localLocale
  const t = copy[locale]
  const [workflowId, setWorkflowId] = useState(activeWorkflowId)
  const [workflowName, setWorkflowName] = useState<string>(t.title)
  const [workflowItems, setWorkflowItems] = useState<WorkflowListItem[]>([])
  const [showCreateWorkflow, setShowCreateWorkflow] = useState(false)
  const [newWorkflowName, setNewWorkflowName] = useState('')
  const [creatingWorkflow, setCreatingWorkflow] = useState(false)
  const [nodes, setNodes] = useState<FlowNode[]>(() => makeStarter(t))
  const [connections, setConnections] = useState<WorkflowConnection[]>(() => starterConnections(makeStarter(t)))
  const [edgeTarget, setEdgeTarget] = useState('')
  const [edgeCondition, setEdgeCondition] = useState('')
  const [selectedId, setSelectedId] = useState('agent')
  const [search, setSearch] = useState('')
  const [zoom, setZoom] = useState(0.9)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [draggedNodeId, setDraggedNodeId] = useState<string | null>(null)
  const [dropTargetId, setDropTargetId] = useState<string | null>(null)
  const [validation, setValidation] = useState<'valid' | 'invalid' | 'error' | null>(null)
  const [validationErrors, setValidationErrors] = useState<string[]>([])
  const [showValidation, setShowValidation] = useState(false)
  const [draftRevision, setDraftRevision] = useState<number | null>(null)
  const [workflowVersion, setWorkflowVersion] = useState(1)
  const [hasPublishedVersion, setHasPublishedVersion] = useState(false)
  const [unsupportedGraph, setUnsupportedGraph] = useState(false)
  const [saveState, setSaveState] = useState<'local' | 'saved' | 'saving' | 'publishing' | 'error'>('local')
  const [saveMessage, setSaveMessage] = useState('')
  const [bindings, setBindings] = useState<ConnectionBindings | null>(null)
  const [bindingsLoading, setBindingsLoading] = useState(true)
  const [workflowLoading, setWorkflowLoading] = useState(true)
  const [savedItsmProvider, setSavedItsmProvider] = useState('')
  const [publishedHistory, setPublishedHistory] = useState<PublishedVersion[]>([])
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState('')
  const [historyNotice, setHistoryNotice] = useState('')
  const [forking, setForking] = useState(false)
  const canvasRef = useRef<HTMLDivElement>(null)
  const copyRef = useRef(t)
  const localeRef = useRef(locale)
  copyRef.current = t
  localeRef.current = locale

  useEffect(() => {
    let cancelled = false
    async function loadWorkflowIndex() {
      try {
        const response = await apiFetch('/api/v1/workflows')
        if (!response.ok) return
        const items = await response.json() as WorkflowListItem[]
        if (cancelled) return
        setWorkflowItems(items)
        const selected = items.find((item) => item.id === workflowId)
        if (selected) setWorkflowName(selected.name)
        else if (items.length > 0) {
          setWorkflowId(items[0].id)
          onWorkflowSelect?.(items[0].id)
        }
      } catch {
        // Keep the starter workflow available if the local index is temporarily unavailable.
      }
    }
    void loadWorkflowIndex()
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    const translated = makeStarter(copy[locale]).reduce((result, node) => {
      result[node.kind] = { title: node.title, subtitle: node.subtitle }
      return result
    }, {} as Record<NodeKind, { title: string; subtitle: string }>)
    setNodes((current) => current.map((node) => ({
      ...node,
      ...(node.localeGenerated ? translated[node.kind] : {}),
      ...(node.kind === 'agent' && node.instructionsLocaleGenerated ? { instructions: copy[locale].agentInstructionsDefault } : {}),
    })))
  }, [locale])

  useEffect(() => {
    if (activeWorkflowId !== workflowId) setWorkflowId(activeWorkflowId)
  }, [activeWorkflowId])

  useEffect(() => {
    if (!historyOpen) return
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setHistoryOpen(false)
    }
    window.addEventListener('keydown', closeOnEscape)
    return () => window.removeEventListener('keydown', closeOnEscape)
  }, [historyOpen])

  useEffect(() => {
    let cancelled = false
    setBindingsLoading(true)
    async function loadBindings() {
      try {
        const [integrationResponse, healthResponse] = await Promise.all([
          apiFetch('/api/integrations/status'), apiFetch('/api/health'),
        ])
        if (!integrationResponse.ok || !healthResponse.ok) throw new Error('Connection status is unavailable.')
        const [integrations, health] = await Promise.all([
          integrationResponse.json(), healthResponse.json(),
        ]) as [
          { jira_configured?: boolean; servicenow_configured?: boolean; knowledge?: { available?: boolean; mode?: string }; external_ticket_inference_allowed?: boolean; model_profiles?: ModelProfile[] },
          { provider_mode?: string; provider?: string; model?: string; credentials_configured?: boolean },
        ]
        const provider = health.provider || 'demo'
        const model = health.model || 'Synthetic workflow model'
        const externalConsent = integrations.external_ticket_inference_allowed ?? false
        const modelReady = provider === 'demo' || Boolean(health.credentials_configured && (provider === 'ollama-local' || externalConsent))
        const jiraReady = Boolean(integrations.jira_configured)
        const serviceNowReady = Boolean(integrations.servicenow_configured)
        if (!cancelled) setBindings({
          jiraReady,
          serviceNowReady,
          itsmProvider: savedItsmProvider === 'synthetic-ticket-source'
              && (provider === 'demo' || selectedTicketSource === 'demo')
            || savedItsmProvider === 'jira-service-management' && jiraReady
            || savedItsmProvider === 'servicenow' && serviceNowReady
            ? savedItsmProvider
            : jiraReady ? 'jira-service-management' : serviceNowReady ? 'servicenow' : provider === 'demo' || selectedTicketSource === 'demo' ? 'synthetic-ticket-source' : '',
          knowledgeReady: Boolean(integrations.knowledge?.available),
          knowledgeMode: integrations.knowledge?.mode || 'synthetic',
          modelReady,
          provider,
          model,
          modelRef: modelReady ? `${provider}:${model}` : 'unconfigured-model',
          modelProfiles: integrations.model_profiles ?? [],
        })
      } catch {
        if (!cancelled) setBindings({ jiraReady: false, serviceNowReady: false, itsmProvider: '', knowledgeReady: false, knowledgeMode: 'local', modelReady: false, provider: '', model: '', modelRef: 'unconfigured-model', modelProfiles: [] })
      } finally {
        if (!cancelled) setBindingsLoading(false)
      }
    }
    void loadBindings()
    return () => { cancelled = true }
  }, [connectionsRevision, savedItsmProvider, selectedTicketSource])

  function setSavedItsmProviderFromDefinition(definition: Pick<WorkflowDefinition, 'nodes'>) {
    const trigger = definition.nodes.find((node) => node.type === 'ticket.trigger')
    const selectedProvider = trigger?.config.connection_ref
    const value = typeof selectedProvider === 'string' ? selectedProvider : ''
    setSavedItsmProvider(value)
    setBindings((current) => current ? { ...current, itsmProvider: value } : current)
  }

  async function createWorkflow() {
    const name = newWorkflowName.trim().slice(0, 160)
    if (!name || !canEditWorkflow || !bindings || bindingsLoading || creatingWorkflow) return
    if (saveState === 'local' && !window.confirm(t.discardUnsavedWorkflow)) return
    setCreatingWorkflow(true)
    setSaveMessage('')
    const id = `workflow-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
    const starter = makeStarter(t)
    const starterEdges = starterConnections(starter)
    const definition = toDefinition(starter, starterEdges, 1, bindings, id, name)
    try {
      const response = await apiFetch('/api/v1/workflows', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition }),
      })
      const result = await response.json().catch(() => ({})) as { revision?: number; detail?: string }
      if (!response.ok || typeof result.revision !== 'number') throw new Error(result.detail || t.createWorkflowFailed)
      setWorkflowItems((current) => [{
        id, name, draft_version: 1, draft_revision: result.revision!, published_version: null, published_at: null,
      }, ...current.filter((item) => item.id !== id)])
      setWorkflowName(name)
      setWorkflowId(id)
      onWorkflowSelect?.(id)
      setWorkflowVersion(1)
      setDraftRevision(result.revision)
      setHasPublishedVersion(false)
      setPublishedHistory([])
      setSaveState('saved')
      setSaveMessage(t.saved)
      setNodes(starter)
      setConnections(starterEdges)
      setSelectedId('agent')
      setNewWorkflowName('')
      setShowCreateWorkflow(false)
    } catch (error) {
      setSaveState('error')
      setSaveMessage(error instanceof Error ? translate(locale, error.message) : t.createWorkflowFailed)
    } finally {
      setCreatingWorkflow(false)
    }
  }

  useEffect(() => {
    let cancelled = false
    setWorkflowLoading(true)
    setDraftRevision(null)
    setWorkflowVersion(1)
    setHasPublishedVersion(false)
    setPublishedHistory([])
    setUnsupportedGraph(false)
    const starter = makeStarter(copy[localeRef.current])
    setNodes(starter)
    setConnections(starterConnections(starter))
    setSelectedId('agent')
    setSaveState('local')
    setSaveMessage('')
    setSavedItsmProvider('')
    async function loadWorkflow() {
      try {
        const response = await apiFetch(`/api/v1/workflows/${workflowId}`)
        if (response.status === 404) return
        if (!response.ok) throw new Error('Could not load the saved workflow.')
        const bundle = await response.json() as WorkflowBundle
        const loadedName = bundle.draft?.definition.name ?? bundle.published[0]?.definition.name
        if (!cancelled && loadedName) setWorkflowName(loadedName)
        if (!cancelled) {
          setHasPublishedVersion(bundle.published.length > 0)
          setPublishedHistory(bundle.published)
        }
        if (!cancelled && bundle.draft) {
          setSavedItsmProviderFromDefinition(bundle.draft.definition)
          if (!topologicalWorkflowOrder(bundle.draft.definition)) {
            setUnsupportedGraph(true)
            setDraftRevision(bundle.draft.revision)
            setWorkflowVersion(bundle.draft.definition.version)
            setSaveState('error')
            setSaveMessage(copyRef.current.unsupportedGraph)
            return
          }
          const restored = fromDefinition(bundle.draft.definition, localeRef.current)
          if (restored.length > 0) {
            setNodes(restored)
            setConnections(bundle.draft.definition.connections)
            setSelectedId(restored.find((node) => node.kind === 'agent')?.id ?? restored[0].id)
          }
          setDraftRevision(bundle.draft.revision)
          setWorkflowVersion(bundle.draft.definition.version)
          setSaveState('saved')
          setSaveMessage(copyRef.current.saved)
        } else if (!cancelled && bundle.published.length > 0) {
          const latest = bundle.published[0].definition
          setSavedItsmProviderFromDefinition(latest)
          if (!topologicalWorkflowOrder(latest)) {
            setUnsupportedGraph(true)
            setWorkflowVersion(latest.version + 1)
            setSaveState('error')
            setSaveMessage(copyRef.current.unsupportedGraph)
            return
          }
          const restored = fromDefinition(latest, localeRef.current)
          if (restored.length > 0) {
            setNodes(restored)
            setConnections(latest.connections)
            setSelectedId(restored.find((node) => node.kind === 'agent')?.id ?? restored[0].id)
          }
          setWorkflowVersion(latest.version + 1)
          setSaveState('saved')
          setSaveMessage(localeRef.current === 'fr' ? 'Version publiée chargée · enregistrez pour créer un nouveau brouillon' : 'Published version loaded · save to create a new draft')
        }
      } catch {
        if (!cancelled) setSaveMessage(copyRef.current.localNotice)
      } finally {
        if (!cancelled) setWorkflowLoading(false)
      }
    }
    void loadWorkflow()
    return () => { cancelled = true }
  }, [workflowId])

  const selected = nodes.find((node) => node.id === selectedId)
  const tierAgents = nodes.filter((node) => node.kind === 'agent' && node.routeLevels?.length)
  const hasTierRouting = tierAgents.length > 0
  const routingMode = routingModeForAgentCount(tierAgents.length)
  const editorLoading = bindingsLoading || workflowLoading
  const publishedRunMatchesTicket = Boolean(bindings?.itsmProvider && selectedTicketSource === bindings.itsmProvider)
  const starterTopology = supportedStarterNodeOrder({
    trigger_node_id: nodes.find((node) => node.kind === 'trigger')?.id ?? '',
    nodes: nodes.map((node) => ({ id: node.id, type: nodeTypeByKind[node.kind] })),
    connections,
  })
  const canInsertNode = Boolean(selected && selected.kind !== 'publish'
    && !connections.some((edge) => edge.source === selected.id && Boolean(edge.condition)))
  const canAddSelectedConnection = Boolean(selected && edgeTarget && addWorkflowConnection({
    trigger_node_id: nodes.find((node) => node.kind === 'trigger')?.id ?? '',
    nodes: nodes.map((node) => ({ id: node.id, type: nodeTypeByKind[node.kind] })),
    connections,
  }, {
    id: 'editor-candidate-edge',
    source: selected?.id ?? '',
    target: edgeTarget,
    ...(edgeCondition ? { condition: edgeCondition } : {}),
  }))
  const paletteItems = useMemo(() => {
    const kinds: NodeKind[] = ['normalize', 'triage', 'knowledge', 'agent', 'verify', 'approval', 'publish']
    const availableTypes = new Set(availableWorkflowNodeTypes(
      nodes.map((node) => nodeTypeByKind[node.kind]),
      hasTierRouting,
    ))
    return kinds.map((kind) => ({ kind, label: t.nodeTypes[['trigger','normalize','triage','knowledge','agent','verify','approval','publish'].indexOf(kind)] }))
      .filter((item) => availableTypes.has(nodeTypeByKind[item.kind]))
      .filter((item) => item.label.toLowerCase().includes(search.toLowerCase()))
  }, [hasTierRouting, nodes, search, t.nodeTypes])

  async function validateFlow() {
    if (bindingsLoading || workflowLoading) return
    const errors: string[] = []
    if (!nodes.some((node) => node.kind === 'trigger')) errors.push(t.triggerMissing)
    if (nodes.some((node) => node.kind === 'publish')) {
      const publishIndex = nodes.findIndex((node) => node.kind === 'publish')
      if (!nodes.slice(0, publishIndex).some((node) => node.kind === 'approval')) errors.push(t.approvalMissing)
    }
    if (nodes.length < 2) errors.push(t.disconnected)
    let finalErrors = errors
    let finalValidation: 'valid' | 'invalid' | 'error' = errors.length ? 'invalid' : 'valid'
    if (errors.length === 0) {
      try {
        const response = await apiFetch(`/api/v1/workflows/${workflowId}/validate`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(toDefinition(nodes, connections, workflowVersion, bindings, workflowId, workflowName)),
        })
        if (!response.ok) throw new Error(t.validationUnavailable)
        const result = await response.json() as { valid: boolean; issues: { message: string }[] }
        finalErrors = result.issues.map((issue) => translate(locale, issue.message))
        if (!result.valid && finalErrors.length === 0) finalErrors = [t.serverRejected]
        finalValidation = result.valid && finalErrors.length === 0 ? 'valid' : 'invalid'
      } catch {
        finalErrors = [t.validationUnavailable]
        finalValidation = 'error'
      }
    }
    setValidationErrors(finalErrors)
    setValidation(finalValidation)
    setShowValidation(true)
  }

  async function saveDefinition(candidate: WorkflowDefinition): Promise<{ definition: WorkflowDefinition; revision: number } | null> {
    if (!canEditWorkflow || bindingsLoading || workflowLoading) return null
    if (unsupportedGraph) {
      setSaveState('error')
      setSaveMessage(t.unsupportedGraph)
      return null
    }
    setSaveState('saving')
    setSaveMessage('')
    let definition = candidate
    let currentRevision = draftRevision
    try {
      if (currentRevision === null && hasPublishedVersion) {
        const forkResponse = await apiFetch(`/api/v1/workflows/${workflowId}/fork`, { method: 'POST' })
        const fork = await forkResponse.json().catch(() => ({})) as { definition?: WorkflowDefinition; revision?: number; created?: boolean; detail?: string | { code?: string; message?: string; revision?: number } }
        if (forkResponse.status === 409 && typeof fork.detail === 'object' && fork.detail?.code === 'draft_already_exists') {
          setSaveState('error')
          setSaveMessage(t.concurrentDraft)
          return null
        }
        if (!forkResponse.ok || !fork.definition || typeof fork.revision !== 'number') {
          const message = typeof fork.detail === 'string' ? fork.detail : fork.detail?.message
          throw new Error(message || 'Could not create a draft from the published version.')
        }
        definition = { ...candidate, version: fork.definition.version }
        currentRevision = fork.revision
        setWorkflowVersion(fork.definition.version)
        setDraftRevision(fork.revision)
      }
      const isNew = currentRevision === null
      const response = await apiFetch(isNew ? '/api/v1/workflows' : `/api/v1/workflows/${workflowId}/draft`, {
        method: isNew ? 'POST' : 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition, ...(isNew ? {} : { expected_revision: currentRevision }) }),
      })
      const result = await response.json().catch(() => ({})) as { revision?: number; detail?: string }
      if (!response.ok || typeof result.revision !== 'number') throw new Error(result.detail || 'Could not save the workflow draft.')
      setDraftRevision(result.revision)
      setWorkflowItems((current) => [{
        id: definition.id, name: definition.name, draft_version: definition.version, draft_revision: result.revision!,
        published_version: current.find((item) => item.id === definition.id)?.published_version ?? null,
        published_at: current.find((item) => item.id === definition.id)?.published_at ?? null,
      }, ...current.filter((item) => item.id !== definition.id)])
      setSaveState('saved')
      setSaveMessage(t.saved)
      return { definition, revision: result.revision }
    } catch (error) {
      setSaveState('error')
      setSaveMessage(error instanceof Error ? translate(locale, error.message) : translate(locale, 'Could not save the workflow draft.'))
      return null
    }
  }

  async function saveDraft() {
    if (!canEditWorkflow || bindingsLoading || workflowLoading) return
    const result = await saveDefinition(toDefinition(nodes, connections, workflowVersion, bindings, workflowId, workflowName))
    if (result) setWorkflowVersion(result.definition.version)
  }

  async function publishDraft() {
    if (!canEditWorkflow || bindingsLoading || workflowLoading) return
    const persisted = await saveDefinition(toDefinition(nodes, connections, workflowVersion, bindings, workflowId, workflowName))
    if (!persisted) return
    setSaveState('publishing')
    try {
      const response = await apiFetch(`/api/v1/workflows/${workflowId}/publish`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ definition: persisted.definition, expected_revision: persisted.revision }),
      })
      const result = await response.json().catch(() => ({})) as {
        detail?: string; definition?: PublishedVersion['definition']; content_hash?: string; published_at?: string
      }
      if (!response.ok) throw new Error(result.detail || t.publishBlocked)
      if (!result.definition || !result.content_hash || !result.published_at) {
        throw new Error(t.publishBlocked)
      }
      const publishedVersion: PublishedVersion = {
        definition: result.definition,
        content_hash: result.content_hash,
        published_at: result.published_at,
      }
      setPublishedHistory((current) => [
        publishedVersion,
        ...current.filter((item) => item.definition.version !== publishedVersion.definition.version),
      ])
      setWorkflowItems((current) => current.map((item) => item.id === workflowId
        ? { ...item, name: persisted.definition.name, published_version: persisted.definition.version }
        : item))
      setHasPublishedVersion(true)
      setDraftRevision(null)
      setWorkflowVersion(persisted.definition.version + 1)
      setSaveState('saved')
      setSaveMessage(locale === 'fr' ? `Version ${persisted.definition.version} publiée · enregistrez pour créer le brouillon suivant` : `Version ${persisted.definition.version} published · save to create the next draft`)
    } catch (error) {
      setSaveState('error')
      setSaveMessage(error instanceof Error ? translate(locale, error.message) : t.publishBlocked)
    }
  }

  function addNode(kind: NodeKind) {
    if (!canEditWorkflow || unsupportedGraph || !selected || !canInsertNode || saveState === 'saving' || saveState === 'publishing') return
    if (kind === 'trigger') return
    const index = ['trigger', 'normalize', 'triage', 'knowledge', 'agent', 'verify', 'approval', 'publish'].indexOf(kind)
    const title = t.nodeTypes[index]
    const defaults: Record<NodeKind, string> = {
      trigger: t.ticketSub, normalize: t.normalizeSub, triage: t.triageSub, knowledge: t.knowledgeSub, agent: t.agentSub,
      verify: t.verifySub, approval: t.approvalSub, publish: t.publishSub,
    }
    const node: FlowNode = {
      id: `${kind}-${crypto.randomUUID()}`, kind, title, subtitle: defaults[kind], localeGenerated: true,
      ...(kind === 'agent' ? { instructions: t.agentInstructionsDefault, instructionsLocaleGenerated: true, role: 'Support analyst', provider: '', modelRef: 'primary', allowedTools: ['knowledge.search'] } : {}),
    }
    const selectedOutgoing = connections.filter((edge) => edge.source === selected.id)
    const singleUnconditionalEdge = selectedOutgoing.length === 1 && !selectedOutgoing[0].condition
      ? selectedOutgoing[0]
      : null
    const insertedConnections: WorkflowConnection[] = singleUnconditionalEdge
      ? [
        ...connections.filter((edge) => edge.id !== singleUnconditionalEdge.id),
        { id: crypto.randomUUID(), source: selected.id, target: node.id },
        { id: crypto.randomUUID(), source: node.id, target: singleUnconditionalEdge.target },
      ]
      : [...connections, { id: crypto.randomUUID(), source: selected.id, target: node.id }]
    setConnections(insertedConnections)
    setNodes((current) => {
      const next = [...current]
      const sourceIndex = current.findIndex((item) => item.id === selected.id)
      next.splice(sourceIndex + 1, 0, node)
      return next
    })
    setSelectedId(node.id)
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
    setPaletteOpen(false)
    window.setTimeout(() => canvasRef.current?.scrollTo({ left: canvasRef.current.scrollWidth, behavior: 'smooth' }), 20)
  }

  function setRoutingMode(mode: 'shared' | 'grouped' | 'dedicated') {
    if (!canEditWorkflow || !starterTopology || saveState === 'saving' || saveState === 'publishing') return
    const currentAgent = selected?.kind === 'agent'
      ? selected
      : nodes.find((node) => node.kind === 'agent')
    if (!currentAgent) return
    if (mode === routingMode) return
    const groups: SupportLevel[][] = mode === 'shared' ? []
      : mode === 'grouped' ? [['N1', 'N2'], ['N3', 'N3+']]
      : SUPPORT_LEVELS.map((level) => [level])
    const sourceAgentFor = (level: SupportLevel) =>
      tierAgents.find((agent) => agent.routeLevels?.includes(level)) ?? currentAgent
    const replacementAgents: FlowNode[] = mode === 'shared'
      ? [{ ...currentAgent, routeLevels: undefined }]
      : groups.map((levels) => {
        const source = sourceAgentFor(levels[0])
        const label = levels.length === 2
          ? (levels[0] === 'N1' ? (locale === 'fr' ? 'Agent généraliste N1/N2' : 'N1/N2 generalist') : (locale === 'fr' ? 'Agent spécialiste N3/N3+' : 'N3/N3+ specialist'))
          : (locale === 'fr' ? `Agent support ${levels[0]}` : `${levels[0]} support agent`)
        return {
          ...source,
          id: `agent-${levels.map((level) => level.toLowerCase().replace('+', 'plus')).join('-')}-${crypto.randomUUID()}`,
          title: label,
          role: levels.length === 2
            ? (levels[0] === 'N1' ? (locale === 'fr' ? 'Support généraliste' : 'Support generalist') : (locale === 'fr' ? 'Spécialiste support senior' : 'Senior support specialist'))
            : (locale === 'fr' ? `Agent support ${levels[0]}` : `${levels[0]} support agent`),
          routeLevels: levels,
          localeGenerated: true,
        }
      })
    const firstAgentIndex = nodes.findIndex((node) => node.kind === 'agent')
    const withoutAgents = nodes.filter((node) => node.kind !== 'agent')
    const insertIndex = nodes.slice(0, firstAgentIndex).filter((node) => node.kind !== 'agent').length
    const updated = [
      ...withoutAgents.slice(0, insertIndex),
      ...replacementAgents,
      ...withoutAgents.slice(insertIndex),
    ]
    setSelectedId(replacementAgents[0].id)
    setNodes(updated)
    setConnections(starterConnections(updated))
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
  }

  function updateSelected(field: 'title' | 'subtitle' | 'instructions' | 'role' | 'approvalRole' | 'provider' | 'modelRef', value: string) {
    if (!canEditWorkflow) return
    if (!selected || unsupportedGraph || saveState === 'saving' || saveState === 'publishing') return
    setNodes((current) => current.map((node) => node.id === selected.id ? {
      ...node,
      [field]: value,
      ...(field === 'title' || field === 'subtitle' ? { localeGenerated: false } : {}),
      ...(field === 'instructions' ? { instructionsLocaleGenerated: false } : {}),
    } : node))
    setSaveState('local')
    setSaveMessage('')
  }

  function moveSelected(direction: -1 | 1) {
    if (!canEditWorkflow) return
    if (!selected || selected.kind === 'trigger' || unsupportedGraph || hasTierRouting || saveState === 'saving' || saveState === 'publishing') return
    const currentIndex = nodes.findIndex((node) => node.id === selected.id)
    const target = nodes[currentIndex + direction]
    if (currentIndex < 1 || !target) return
    const reordered = reorderLinearNodes(nodes, selected.id, target.id, direction < 0 ? 'before' : 'after')
    if (reordered === nodes) return
    setNodes([...reordered])
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
  }

  function handleNodeDrop(event: DragEvent<HTMLButtonElement>, targetId: string) {
    event.preventDefault()
    const draggedId = event.dataTransfer.getData('text/plain') || draggedNodeId
    setDropTargetId(null)
    setDraggedNodeId(null)
    if (!canEditWorkflow || unsupportedGraph || hasTierRouting || saveState === 'saving' || saveState === 'publishing' || !draggedId) return
    const target = event.currentTarget.getBoundingClientRect()
    const position = event.clientX >= target.left + target.width / 2 ? 'after' : 'before'
    const reordered = reorderLinearNodes(nodes, draggedId, targetId, position)
    if (reordered === nodes) return
    setNodes([...reordered])
    setSelectedId(draggedId)
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
  }

  function toggleSelectedTool(tool: string) {
    if (!canEditWorkflow) return
    if (!selected || selected.kind !== 'agent' || unsupportedGraph || saveState === 'saving' || saveState === 'publishing') return
    const current = selected.allowedTools ?? []
    const allowedTools = current.includes(tool) ? current.filter((item) => item !== tool) : [...current, tool]
    setNodes((items) => items.map((node) => node.id === selected.id ? { ...node, allowedTools } : node))
    setSaveState('local')
    setSaveMessage('')
  }

  function removeSelected() {
    if (!canEditWorkflow || !selected || selected.kind === 'trigger' || unsupportedGraph || saveState === 'saving' || saveState === 'publishing') return
    if (!window.confirm(t.removeConfirm)) return
    const remaining = nodes.filter((node) => node.id !== selected.id)
    setNodes(remaining)
    setConnections((current) => current.filter((edge) => edge.source !== selected.id && edge.target !== selected.id))
    setSaveState('local')
    setSaveMessage('')
    setSelectedId(remaining[0]?.id ?? '')
    setValidation(null)
  }

  function addConnection() {
    if (!canEditWorkflow || !selected || !edgeTarget || edgeTarget === selected.id || saveState === 'saving' || saveState === 'publishing') return
    const condition = edgeCondition || undefined
    const updated = addWorkflowConnection({
      trigger_node_id: nodes.find((node) => node.kind === 'trigger')?.id ?? '',
      nodes: nodes.map((node) => ({ id: node.id, type: nodeTypeByKind[node.kind] })),
      connections,
    }, {
      id: crypto.randomUUID(), source: selected.id, target: edgeTarget, ...(condition ? { condition } : {}),
    })
    if (!updated) return
    setConnections(updated)
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
    setEdgeTarget('')
    setEdgeCondition('')
  }

  function removeConnection(connectionId: string) {
    if (!canEditWorkflow || saveState === 'saving' || saveState === 'publishing') return
    setConnections((current) => current.filter((edge) => edge.id !== connectionId))
    setSaveState('local')
    setSaveMessage('')
    setValidation(null)
  }

  function fitCanvas() {
    setZoom(0.9)
    canvasRef.current?.scrollTo({ left: 0, top: 0, behavior: 'smooth' })
  }

  function renderFlowNode(node: FlowNode, routed = false) {
    const Icon = icons[node.kind]
    const selectedNode = node.id === selectedId
    return <button type="button" className={`sws-node ${routed ? 'sws-route-node' : ''} ${selectedNode ? 'selected' : ''}`} onClick={() => setSelectedId(node.id)} aria-pressed={selectedNode}
      draggable={!routed && !hasTierRouting && canEditWorkflow && !unsupportedGraph && node.kind !== 'trigger' && saveState !== 'saving' && saveState !== 'publishing'}
      onDragStart={(event) => { setDraggedNodeId(node.id); event.dataTransfer.effectAllowed = 'move'; event.dataTransfer.setData('text/plain', node.id) }}
      onDragEnd={() => { setDraggedNodeId(null); setDropTargetId(null) }}
      onDragOver={(event) => { if (draggedNodeId && draggedNodeId !== node.id) { event.preventDefault(); setDropTargetId(node.id) } }}
      onDragLeave={() => setDropTargetId((current) => current === node.id ? null : current)}
      onDrop={(event) => handleNodeDrop(event, node.id)}>
      <div className={`sws-node-icon ${typeColors[node.kind]}`}><Icon size={17} /></div>
      <div className="sws-node-content"><small>{node.routeLevels?.join(' / ') ?? (node.kind === 'trigger' ? t.trigger : node.kind === 'agent' ? t.ai : node.kind === 'approval' || node.kind === 'verify' ? t.review : t.action)}</small><b>{node.title}</b><span>{node.subtitle}</span></div>
      {!routed && <GripVertical className="sws-grip" size={14} />}
      {node.kind === 'publish' && <span className="sws-node-lock"><LockKeyhole size={11} /></span>}
    </button>
  }

  async function openHistory() {
    setHistoryOpen(true)
    setHistoryLoading(true)
    setHistoryError('')
    setHistoryNotice('')
    try {
      const response = await apiFetch(`/api/v1/workflows/${workflowId}`)
      if (!response.ok) throw new Error(t.historyLoadError)
      const bundle = await response.json() as WorkflowBundle
      setPublishedHistory(bundle.published)
      setHasPublishedVersion(bundle.published.length > 0)
    } catch (error) {
      setHistoryError(error instanceof Error ? translate(locale, error.message) : t.historyLoadError)
    } finally {
      setHistoryLoading(false)
    }
  }

  async function forkLatestPublished() {
    if (!canEditWorkflow) return
    if (publishedHistory.length === 0 || forking) return
    if ((saveState === 'local' || saveState === 'error') && !window.confirm(t.forkConfirm)) return
    setForking(true)
    setHistoryError('')
    setHistoryNotice('')
    try {
      const response = await apiFetch(`/api/v1/workflows/${workflowId}/fork`, { method: 'POST' })
      const result = await response.json().catch(() => ({})) as {
        definition?: WorkflowDefinition; revision?: number
        detail?: string | { code?: string; message?: string; revision?: number }
      }
      if (response.status === 409) {
        setHistoryError(typeof result.detail === 'object' && result.detail?.code === 'draft_already_exists'
          ? t.draftAlreadyExists
          : typeof result.detail === 'object' ? result.detail?.message || t.forkFailed : result.detail || t.forkFailed)
        const currentResponse = await apiFetch(`/api/v1/workflows/${workflowId}`)
        if (currentResponse.ok) {
          const currentBundle = await currentResponse.json() as WorkflowBundle
          setPublishedHistory(currentBundle.published)
          setHasPublishedVersion(currentBundle.published.length > 0)
        }
        return
      }
      if (!response.ok || !result.definition || typeof result.revision !== 'number') {
        throw new Error(typeof result.detail === 'string' ? result.detail : result.detail?.message || t.forkFailed)
      }
      const latestVersion = publishedHistory[0]?.definition.version
      if (latestVersion !== undefined && result.definition.version <= latestVersion) {
        throw new Error(t.forkFailed)
      }
      const restored = fromDefinition(result.definition, locale)
      if (restored.length === 0) throw new Error(t.forkFailed)
      setNodes(restored)
      setConnections(result.definition.connections)
      setSelectedId(restored.find((node) => node.kind === 'agent')?.id ?? restored[0].id)
      setWorkflowVersion(result.definition.version)
      setDraftRevision(result.revision)
      setUnsupportedGraph(false)
      setSaveState('saved')
      setSaveMessage(t.saved)
      setHistoryNotice(t.forkCreated)
      setHistoryOpen(false)
    } catch (error) {
      setHistoryError(error instanceof Error ? translate(locale, error.message) : t.forkFailed)
    } finally {
      setForking(false)
    }
  }

  return (
      <section className="sws-builder" lang={locale} aria-label={workflowName}>
      <header className="sws-topbar">
        <div className="sws-crumb"><Waypoints size={16} /><span>{t.crumb}</span><ArrowRight size={13} /><b>{workflowName}</b></div>
        <div className="sws-top-actions">
          <span className={`sws-draft-pill ${saveState === 'error' ? 'error' : ''}`}><span />{saveState === 'saving' ? t.saving : saveState === 'publishing' ? t.publishing : saveState === 'saved' ? t.saved : t.draft}</span>
          <button className="sws-language-toggle" type="button" onClick={() => { const nextLocale = locale === 'en' ? 'fr' : 'en'; setLocalLocale(nextLocale); onLocaleChange?.(nextLocale) }} aria-label={locale === 'en' ? 'Switch language to French' : 'Changer la langue en anglais'}><Languages size={14} />{locale.toUpperCase()}</button>
          <button className="sws-validate" type="button" onClick={validateFlow} disabled={!canEditWorkflow || editorLoading}><Check size={15} />{t.validate}</button>
          <button className="sws-save" type="button" onClick={() => void saveDraft()} disabled={!canEditWorkflow || editorLoading || saveState === 'saving' || saveState === 'publishing'} title={!canEditWorkflow ? t.readOnlyRole : undefined}><Save size={14} />{t.save}</button>
          <button className="sws-publish-button" type="button" onClick={() => void publishDraft()} disabled={!canEditWorkflow || editorLoading || saveState === 'saving' || saveState === 'publishing'} title={!canEditWorkflow ? t.readOnlyRole : undefined}><ShieldCheck size={14} />{t.publishAction}</button>
        </div>
      </header>

      {saveMessage && <div className={`sws-save-message ${saveState}`} role={saveState === 'error' ? 'alert' : 'status'}>{saveMessage}</div>}
      {executionError && <div className="sws-save-message error" role="alert">{executionError}</div>}
      {editorLoading && <div className="sws-editor-loading" role="status">{t.loadingEditor}</div>}

      <section className="sws-heading">
        <div><p className="sws-eyebrow">{t.eyebrow}</p><h1>{workflowName}</h1><p>{t.subtitle}</p></div>
        <div className="sws-heading-actions">
          {onReturnToSetup && <button className="sws-return-setup" type="button" onClick={onReturnToSetup}><ArrowLeft size={13} />{t.returnToSetup}</button>}
          <div className="sws-workflow-switcher">
            <label className="sws-workflow-select"><span className="sr-only">{t.crumb}</span><select aria-label={t.crumb} value={workflowId} disabled={workflowLoading || workflowItems.length === 0} onChange={(event) => {
              const nextId = event.target.value
              if (nextId !== workflowId && saveState === 'local' && !window.confirm(t.discardUnsavedWorkflow)) return
              const next = workflowItems.find((item) => item.id === nextId)
              setWorkflowName(next?.name ?? t.title)
              setWorkflowId(nextId)
              onWorkflowSelect?.(nextId)
            }}>
              {workflowItems.length === 0 && <option value="support-intake">{workflowName}</option>}
              {workflowItems.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select></label>
            <button type="button" className="sws-new-workflow" onClick={() => { setShowCreateWorkflow((shown) => !shown); setNewWorkflowName('') }} disabled={!canEditWorkflow || bindingsLoading || creatingWorkflow}><Plus size={14} />{t.newWorkflow}</button>
          </div>
          {showCreateWorkflow && <form className="sws-create-workflow" onSubmit={(event) => { event.preventDefault(); void createWorkflow() }}>
            <input aria-label={t.workflowNamePlaceholder} autoFocus maxLength={160} value={newWorkflowName} onChange={(event) => setNewWorkflowName(event.target.value)} placeholder={t.workflowNamePlaceholder} />
            <button type="submit" disabled={!newWorkflowName.trim() || creatingWorkflow}>{creatingWorkflow ? t.saving : t.createWorkflow}</button>
            <button type="button" onClick={() => setShowCreateWorkflow(false)} disabled={creatingWorkflow}>{t.cancelCreateWorkflow}</button>
          </form>}
          <div className="sws-tabs" role="group" aria-label={t.title}>
            <button className="active" type="button" aria-current="page"><Waypoints size={14} />{t.workflowTab}</button>
            <button type="button" onClick={onOpenRuns} disabled={!onOpenRuns}><Clock3 size={14} />{t.runTab}</button>
            <button type="button" aria-haspopup="dialog" onClick={() => void openHistory()}><History size={14} />{t.history}</button>
            <button type="button" onClick={onOpenConnections} disabled={!canManageConnections} title={!canManageConnections ? t.manageConnectionsRole : undefined}><Settings2 size={14} />{t.connections}</button>
          </div>
          <div className="sws-connection-status" role="status">
            <label className="sws-itsm-binding"><span>{locale === 'fr' ? 'Source des tickets' : 'Ticket source'}</span><select value={bindings?.itsmProvider || ''} disabled={!canEditWorkflow || (!bindings?.jiraReady && !bindings?.serviceNowReady && bindings?.provider !== 'demo' && selectedTicketSource !== 'demo')} onChange={(event) => { const value = event.target.value; setSavedItsmProvider(value); setBindings((current) => current ? ({ ...current, itsmProvider: value }) : current) }}><option value="">{t.jiraMissing}</option>{(bindings?.provider === 'demo' || selectedTicketSource === 'demo') && <option value="synthetic-ticket-source">{t.syntheticTickets}</option>}{bindings?.jiraReady && <option value="jira-service-management">Jira Service Management</option>}{bindings?.serviceNowReady && <option value="servicenow">ServiceNow · {locale === 'fr' ? 'brouillons uniquement' : 'drafts only'}</option>}</select></label>
            <span className={bindings?.knowledgeReady ? 'ready' : ''}><i />{bindings?.knowledgeReady ? bindings.knowledgeMode === 'local' ? t.knowledgeConnected : t.knowledgeDemo : t.knowledgeMissing}</span>
            <span className={bindings?.modelReady ? 'ready' : ''}><i />{bindings?.modelReady ? bindings.provider === 'demo' ? t.modelDemo : `${t.modelConfigured} · ${bindings.provider}` : t.modelMissing}</span>
            <button type="button" onClick={onOpenConnections} disabled={!canManageConnections} title={!canManageConnections ? t.manageConnectionsRole : undefined}>{t.configure}</button>
          </div>
          {bindings?.itsmProvider === 'servicenow' && <p className="sws-service-now-note">{locale === 'fr' ? 'ServiceNow : brouillon soumis à validation humaine ; aucune écriture automatique.' : 'ServiceNow: human-reviewed draft only; no automatic ticket updates.'}</p>}
          <button
            type="button"
            className="sws-publish-button"
            title={externalConsentMissing ? t.externalConsentMissing : !canRunPublishedWorkflow ? t.runUnavailable : !publishedRunMatchesTicket ? t.sourceMismatch : t.runTooltip}
            disabled={!canRunPublishedWorkflow || !publishedRunMatchesTicket || runningPublishedWorkflow || publishedHistory.length === 0 || !onRunPublishedWorkflow}
            onClick={() => {
              const latest = publishedHistory[0]
              if (latest) void onRunPublishedWorkflow?.(workflowId, latest.definition.version, latest.content_hash)
            }}
          ><Play size={14} fill="currentColor" />{runningPublishedWorkflow ? t.runningFlow : t.runLatest}</button>
          <button
            type="button"
            className="sws-save"
            title={publishedHistory.length === 0
              ? canEditWorkflow ? t.sampleNeedsPublish : t.sampleNeedsPublishReadOnly
              : canRunSyntheticWorkflow ? t.runSample : t.sampleUnavailable}
            aria-describedby="sws-sample-hint"
            disabled={!canRunSyntheticWorkflow || runningPublishedWorkflow || publishedHistory.length === 0 || !onRunPublishedWorkflow}
            onClick={() => {
              const latest = publishedHistory[0]
              if (latest) void onRunPublishedWorkflow?.(workflowId, latest.definition.version, latest.content_hash, 'synthetic_test')
            }}
          >{runningPublishedWorkflow ? t.runningFlow : t.runSample}</button>
          <p id="sws-sample-hint" className="sws-sample-hint" role="status">
            {publishedHistory.length === 0
              ? canEditWorkflow ? t.sampleNeedsPublish : t.sampleNeedsPublishReadOnly
              : canRunSyntheticWorkflow ? `${t.sampleRunDisclosure}${bindings?.provider === 'demo' || !sampleRunCallLimits || !sampleRunUsage ? '' : ` ${t.sampleRunLimits.replace('{perRun}', String(sampleRunCallLimits.perRun)).replace('{perDay}', String(sampleRunCallLimits.perDay)).replace('{remaining}', String(sampleRunUsage.remaining))}`}` : bindings?.provider !== 'demo' && sampleRunUsage?.available === false ? t.sampleQuotaUnavailable : bindings?.provider !== 'demo' && sampleRunUsage?.remaining === 0 ? t.sampleQuotaReached : t.sampleUnavailable}
          </p>
        </div>
      </section>

      <div className="sws-execution-disclosure" role="note">
        <LockKeyhole size={14} aria-hidden="true" />
        <span>{t.executionDisclosure}</span>
      </div>

      <fieldset className="sws-editor-shell" disabled={editorLoading} aria-busy={editorLoading}>
        <legend className="sr-only">{t.title}</legend>
        <aside className="sws-palette">
          <div className="sws-side-heading"><div><strong>{t.palette}</strong><small>{nodes.length} {t.stepCount}</small></div><button type="button" className="sws-add-square" aria-label={t.addNode} onClick={() => setPaletteOpen((open) => !open)} disabled={!canEditWorkflow || paletteItems.length === 0 || hasTierRouting}><Plus size={16} /></button></div>
          <label className="sws-search"><Search size={14} /><input value={search} onChange={(event) => setSearch(event.target.value)} placeholder={t.search} /></label>
          <div className="sws-library-list">
            {paletteItems.map(({ kind, label }) => {
              const Icon = icons[kind]
              return <button key={kind} type="button" className="sws-library-item" onClick={() => addNode(kind)} disabled={!canEditWorkflow || hasTierRouting}><span className={`sws-icon-box ${typeColors[kind]}`}><Icon size={15} /></span><span>{label}</span><Plus size={13} /></button>
            })}
            {paletteItems.length === 0 && <p className="sws-palette-empty" role="status">{search.trim() ? t.noPaletteResults : t.paletteComplete}</p>}
          </div>
          <div className="sws-palette-note"><LockKeyhole size={14} /><span>{t.localNotice}</span></div>
        </aside>

        <section className="sws-canvas-column" aria-label={t.canvas}>
          <div className="sws-canvas-toolbar">
            <span><span className="sws-canvas-live-dot" />{publishedHistory.length > 0
              ? (draftRevision !== null || saveState === 'local' ? t.draftPublishedStatus : t.publishedStatus)
                .replace('{version}', String(publishedHistory[0].definition.version))
              : t.status}</span>
            <div className="sws-zoom-controls">
              <button type="button" onClick={() => setZoom((value) => Math.max(0.55, value - 0.1))} aria-label={t.zoomOut}><Minus size={14} /></button>
              <span>{Math.round(zoom * 100)}%</span>
              <button type="button" onClick={() => setZoom((value) => Math.min(1.2, value + 0.1))} aria-label={t.zoomIn}><Plus size={14} /></button>
              <i />
              <button type="button" onClick={fitCanvas} aria-label={t.fit}><ArrowDownUp size={14} /></button>
            </div>
          </div>
          <div ref={canvasRef} className="sws-canvas-scroll">
            <div className="sws-canvas" style={{ transform: `scale(${zoom})` }}>
              <div className="sws-flow-track">
                {nodes.map((node, index) => {
                  if (hasTierRouting && node.routeLevels?.length && node.id !== tierAgents[0]?.id) return null
                  if (hasTierRouting && node.id === tierAgents[0]?.id) {
                    return <div className="sws-flow-item" key="support-level-routes">
                      <section className="sws-tier-branch" aria-label={locale === 'fr' ? 'Routage par niveau de support' : 'Support-level routing'}>
                        <header><Waypoints size={13} /><b>{locale === 'fr' ? 'Voie choisie après la recherche documentaire' : 'Route selected after knowledge search'}</b></header>
                        <div className="sws-tier-branch-grid">
                          {tierAgents.map((agent) => <div className={`sws-tier-lane ${agent.id === selectedId ? 'selected' : ''}`} key={agent.id}>
                            <span className="sws-tier-lane-label">{agent.routeLevels?.join(' / ')}</span>
                            {renderFlowNode(agent, true)}
                          </div>)}
                        </div>
                        <footer>{locale === 'fr' ? 'Les quatre voies rejoignent le même vérificateur' : 'All four routes rejoin at the same verifier'}</footer>
                      </section>
                      {index < nodes.length - 1 && <div className="sws-connector" aria-hidden="true"><span /><ArrowRight size={14} /></div>}
                    </div>
                  }
                  return <div className={`sws-flow-item ${dropTargetId === node.id ? 'drop-target' : ''} ${draggedNodeId === node.id ? 'dragging' : ''}`} key={node.id}>
                    {renderFlowNode(node)}
                    {index < nodes.length - 1 && <div className="sws-connector" aria-hidden="true"><span /><ArrowRight size={14} /></div>}
                  </div>
                })}
                <button type="button" className="sws-add-node-card" onClick={() => setPaletteOpen(true)} disabled={!canEditWorkflow || !canInsertNode || paletteItems.length === 0}><span><Plus size={17} /></span>{t.addNode}</button>
              </div>
            </div>
            {paletteOpen && paletteItems.length > 0 && <div className="sws-add-popover" role="dialog" aria-label={t.addNode}>
              <div className="sws-popover-head"><b>{t.addNode}</b><button type="button" onClick={() => setPaletteOpen(false)} aria-label={t.close}><X size={15} /></button></div>
              {paletteItems.slice(0, 8).map(({ kind, label }) => { const Icon = icons[kind]; return <button key={kind} type="button" onClick={() => addNode(kind)} disabled={!canEditWorkflow || !canInsertNode}><Icon size={15} />{label}<Plus size={13} /></button> })}
            </div>}
            <div className="sws-canvas-hint"><ArrowLeft size={12} /> {locale === 'fr' ? 'Faites défiler pour voir le flux' : 'Scroll horizontally to explore the flow'} <ArrowRight size={12} /></div>
          </div>
          <footer className="sws-canvas-footer"><span><span className="sws-footer-dot" />{nodes.length} {t.stepCount}</span><span><LockKeyhole size={12} />{locale === 'fr' ? 'Les réponses externes nécessitent une validation humaine' : 'External replies require human approval'}</span></footer>
        </section>

        <aside className="sws-inspector">
          <div className="sws-inspector-head"><div><p>{t.inspector}</p><small>{selected ? t.nodeTypes[['trigger','normalize','triage','knowledge','agent','verify','approval','publish'].indexOf(selected.kind)] : ''}</small></div><button type="button" className="sws-inspector-menu" aria-label={t.close} disabled><ChevronDown size={16} /></button></div>
          {selected ? <div className="sws-inspector-body">
            <div className="sws-inspector-type"><span className={`sws-icon-box ${typeColors[selected.kind]}`}>{(() => { const Icon = icons[selected.kind]; return <Icon size={16} /> })()}</span><div><b>{selected.title}</b><small>{selected.id.slice(0, 16)}</small></div></div>
            {selected.kind !== 'trigger' && !hasTierRouting && <section className="sws-step-order" aria-label={t.stepOrder}>
              <p>{t.orderHint}</p>
              <div><button type="button" onClick={() => moveSelected(-1)} disabled={!canEditWorkflow || nodes.findIndex((node) => node.id === selected.id) <= 1 || unsupportedGraph || saveState === 'saving' || saveState === 'publishing'}><ArrowUp size={14} />{t.moveEarlier}</button><button type="button" onClick={() => moveSelected(1)} disabled={!canEditWorkflow || nodes.findIndex((node) => node.id === selected.id) >= nodes.length - 1 || unsupportedGraph || saveState === 'saving' || saveState === 'publishing'}><ArrowDown size={14} />{t.moveLater}</button></div>
            </section>}
            <section className="sws-connection-editor" aria-label={t.edgeSettings}>
              <b>{t.edgeSettings}</b>
              <div className="sws-connection-list">
                {connections.filter((edge) => edge.source === selected.id).length === 0
                  ? <small>{t.noOutgoingEdges}</small>
                  : connections.filter((edge) => edge.source === selected.id).map((edge) => <div key={edge.id} className="sws-connection-row">
                    <span>{nodes.find((node) => node.id === edge.target)?.title ?? edge.target}{edge.condition ? ` · ${edge.condition.replace('support_level:', '')}` : ` · ${t.edgeUnconditional}`}</span>
                    <button type="button" onClick={() => removeConnection(edge.id)} disabled={!canEditWorkflow || saveState === 'saving' || saveState === 'publishing'} aria-label={`${t.edgeRemove}: ${nodes.find((node) => node.id === edge.target)?.title ?? edge.target}`}><X size={13} /></button>
                  </div>)}
              </div>
              <label>{t.edgeTarget}<select value={edgeTarget} onChange={(event) => setEdgeTarget(event.target.value)} disabled={!canEditWorkflow || saveState === 'saving' || saveState === 'publishing'}>
                <option value="">{t.selectNode}</option>
                {nodes.filter((node) => node.id !== selected.id).map((node) => <option key={node.id} value={node.id}>{node.title}</option>)}
              </select></label>
              <label>{t.edgeCondition}<select value={edgeCondition} onChange={(event) => setEdgeCondition(event.target.value)} disabled={!canEditWorkflow || selected.kind !== 'knowledge' || saveState === 'saving' || saveState === 'publishing'}>
                <option value="">{t.edgeUnconditional}</option>
                {selected.kind === 'knowledge' && SUPPORT_LEVELS.map((level) => <option key={level} value={`support_level:${level}`}>{level}</option>)}
              </select></label>
              <button type="button" onClick={addConnection} disabled={!canEditWorkflow || !canAddSelectedConnection || saveState === 'saving' || saveState === 'publishing'}><Plus size={14} />{t.edgeAdd}</button>
            </section>
            {selected.kind === 'agent' && <section className="sws-route-settings">
              <p>{t.tierRoutingHelp}</p>
              <button type="button" onClick={() => setRoutingMode('shared')} disabled={!canEditWorkflow || !starterTopology || unsupportedGraph || routingMode === 'shared' || saveState === 'saving' || saveState === 'publishing'}>
                <Waypoints size={14} />{t.collapseTierRouting}
              </button>
              <button type="button" onClick={() => setRoutingMode('grouped')} disabled={!canEditWorkflow || !starterTopology || unsupportedGraph || routingMode === 'grouped' || saveState === 'saving' || saveState === 'publishing'}>
                <Waypoints size={14} />{t.groupTierRouting}
              </button>
              <button type="button" onClick={() => setRoutingMode('dedicated')} disabled={!canEditWorkflow || !starterTopology || unsupportedGraph || routingMode === 'dedicated' || saveState === 'saving' || saveState === 'publishing'}>
                <Waypoints size={14} />{t.enableTierRouting}
              </button>
            </section>}
            <label>{t.name}<input value={selected.title} onChange={(event) => updateSelected('title', event.target.value)} maxLength={80} disabled={!canEditWorkflow} /></label>
            {selected.kind === 'agent'
              ? <>
                <label>{t.description}<textarea value={selected.subtitle} onChange={(event) => updateSelected('subtitle', event.target.value)} rows={2} maxLength={240} disabled={!canEditWorkflow} /></label>
                <label>{t.agentInstructions}<textarea value={selected.instructions ?? ''} onChange={(event) => updateSelected('instructions', event.target.value)} rows={4} maxLength={240} disabled={!canEditWorkflow} /></label>
                <small className="sws-field-help">{t.agentInstructionsHelp}</small>
              </>
              : <label>{t.description}<textarea value={selected.subtitle} onChange={(event) => updateSelected('subtitle', event.target.value)} rows={3} maxLength={240} disabled={!canEditWorkflow} /></label>}
            {selected.kind === 'agent' && <>
              <label>{t.role}<input value={selected.role ?? ''} onChange={(event) => updateSelected('role', event.target.value)} maxLength={80} disabled={!canEditWorkflow} /></label>
              <label>{t.model}<select value={bindings?.modelProfiles.some((profile) => profile.id === selected.modelRef) ? selected.modelRef : bindings?.modelProfiles.some((profile) => profile.id === 'primary') ? 'primary' : 'unconfigured-model'} onChange={(event) => updateSelected('modelRef', event.target.value)} disabled={!canEditWorkflow || !bindings?.modelProfiles.length}><option value="unconfigured-model">{t.modelLocal}</option>{bindings?.modelProfiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.id} · {profile.provider} · {profile.model}</option>)}</select></label>
              <div className="sws-tool-list"><span>{t.tools}</span><label><input type="checkbox" checked={(selected.allowedTools ?? []).includes('knowledge.search')} onChange={() => toggleSelectedTool('knowledge.search')} disabled={!canEditWorkflow} />{t.toolKnowledge}</label></div>
              <div className="sws-inspector-callout"><Bot size={15} /><span>{t.noTools}</span></div>
            </>}
            {selected.kind === 'approval' && <label>{t.approvalRequiredRole}<select value={selected.approvalRole ?? 'Approver'} onChange={(event) => updateSelected('approvalRole', event.target.value)} disabled={!canEditWorkflow}><option value="Approver">{t.approverRole}</option><option value="Admin">{t.adminRole}</option><option value="Owner">{t.ownerRole}</option></select></label>}
            {selected.kind === 'publish' && <div className="sws-approval-card"><div><UserRoundCheck size={15} /><b>{t.approvalGate}</b></div><strong><Check size={12} />{t.on}</strong><small>{t.requiredForWrite}</small></div>}
            {selected.kind !== 'trigger' && <button className="sws-remove-node" type="button" onClick={removeSelected} disabled={!canEditWorkflow || Boolean(selected.routeLevels?.length)}><Trash2 size={14} />{t.remove}</button>}
            <div className="sws-inspector-bottom"><FileCheck2 size={14} /><span>{t.localNotice}</span></div>
          </div> : <div className="sws-empty-inspector">{t.selectNode}</div>}
        </aside>
      </fieldset>

      {historyNotice && <div className="sws-history-feedback" role="status" aria-live="polite">{historyNotice}</div>}

      {historyOpen && <div className="sws-history-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setHistoryOpen(false) }}>
        <section className="sws-history-dialog" role="dialog" aria-modal="true" aria-labelledby="sws-history-title" aria-describedby="sws-history-disclosure">
          <header className="sws-history-header"><div><p className="sws-eyebrow">{t.workflowTab}</p><h2 id="sws-history-title">{t.publishedHistory}</h2></div><button type="button" autoFocus className="sws-history-close" aria-label={t.closeHistory} onClick={() => setHistoryOpen(false)}><X size={17} /></button></header>
          <p id="sws-history-disclosure" className="sws-history-disclosure"><LockKeyhole size={14} />{t.executionDisclosure}</p>
          {historyError && <div className="sws-history-error" role="alert">{historyError}</div>}
          <div className="sws-history-list" aria-live="polite">
            {historyLoading ? <p className="sws-history-empty" role="status">{t.historyLoading}</p> : publishedHistory.length === 0
              ? <p className="sws-history-empty">{t.noPublishedVersions}</p>
              : publishedHistory.map((item, index) => <article className="sws-history-version" key={`${item.definition.version}-${item.content_hash}`}>
                <div className="sws-history-version-heading"><h3>{t.version} {item.definition.version}</h3>{index === 0 && <span>{t.latestVersion}</span>}</div>
                <dl>
                  <div><dt>{t.publishedAt}</dt><dd><time dateTime={item.published_at}>{new Date(item.published_at).toLocaleString(locale === 'fr' ? 'fr-FR' : 'en-US', { dateStyle: 'medium', timeStyle: 'short' })}</time></dd></div>
                  <div><dt>{t.contentHash}</dt><dd><code title={item.content_hash}>{item.content_hash}</code></dd></div>
                </dl>
              </article>)}
          </div>
          <footer className="sws-history-footer"><button type="button" className="sws-history-secondary" onClick={() => setHistoryOpen(false)}>{t.close}</button><button type="button" className="sws-history-primary" disabled={!canEditWorkflow || publishedHistory.length === 0 || forking || historyLoading} onClick={() => void forkLatestPublished()}>{forking ? t.forking : t.forkLatest}</button></footer>
        </section>
      </div>}

      {showValidation && <div className={`sws-validation-toast ${validation}`} role={validation === 'error' ? 'alert' : 'status'} aria-live="polite">
        <span className="sws-validation-icon">{validation === 'valid' ? <ClipboardCheck size={18} /> : <CircleAlert size={18} />}</span>
        <div><b>{t.validationTitle}</b>{validation === 'valid' ? <p>{t.valid}</p> : <><p>{validation === 'error' ? t.validationUnavailable : t.invalid}</p><ul>{validationErrors.map((error) => <li key={error}>{error}</li>)}</ul></>}</div>
        <button type="button" aria-label={t.close} onClick={() => setShowValidation(false)}><X size={15} /></button>
      </div>}
    </section>
  )
}
