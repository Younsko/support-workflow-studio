import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import ts from 'typescript'

const sourceFiles = ['src/App.tsx', 'src/SetupPanel.tsx', 'src/WorkflowBuilder.tsx', 'src/ReviewDevicesPanel.tsx']
const dictionaryPath = 'src/i18n.ts'
const controlPlanePath = 'src/control-plane/ControlPlaneApp.tsx'
const backendErrorSourcePaths = [
  '../backend/app/main.py',
  '../backend/app/itsm.py',
  '../backend/app/confluence.py',
]
const backendErrorDetails = [
  'Local state storage is not ready.',
  'External model connections are disabled while PRIVATE_LOCAL_MODE is active.',
  'Choose demo, OpenAI-compatible, Anthropic, or local Ollama.',
  'A model name is required for the selected provider.',
  'Choose either a replacement model key or remove the saved key.',
  'Private local mode only allows local Ollama models.',
  'Jira discovery is disabled while PRIVATE_LOCAL_MODE is active.',
  'Jira setup fields contain unsupported control characters.',
  'Confluence connections are disabled while PRIVATE_LOCAL_MODE is active.',
  'Confluence setup fields contain unsupported control characters.',
  'Choose local files or Confluence Cloud as the knowledge source.',
  'Setup fields contain unsupported control characters.',
  'External connections are disabled while PRIVATE_LOCAL_MODE is active.',
  'Choose either a new runner credential or disconnect the current runner.',
  'Enter a model API key before selecting this provider.',
  'Confirm that the selected external model provider will receive ticket content before saving.',
  'Model endpoint must use HTTPS, or HTTP on a local loopback host, without credentials, query, or fragment.',
  'Enter a Confluence API token for this site, account, and space selection.',
  'Knowledge directory does not exist on this machine.',
  'Enter a local knowledge directory.',
  'Knowledge directory contains unsupported control characters.',
  'Confirm that minimized ticket search terms will be sent to the selected Confluence site and spaces before saving.',
  'Enter the Jira site, account email, service desk ID, queue ID, and API token (or keep the saved token).',
  'Local setup could not be saved. Check that the project folder is writable.',
  'Model endpoint URL is invalid.',
  'Local Ollama must use HTTP on loopback or the enabled private Compose service at ollama:11434, without a path or credentials.',
  'Jira site, account email, and API token are required.',
  'Jira Cloud URL has an invalid port.',
  'Jira Cloud URL must be an HTTPS site URL without embedded credentials.',
  'This connector currently supports Jira Cloud sites on atlassian.net only.',
  'Service desk ID and queue ID must be numeric values from Jira.',
  'Service desk ID must be numeric.',
  'Confluence account email and API token are required.',
  'Confluence site URL has an invalid port.',
  'Confluence must use an HTTPS Atlassian Cloud site URL without credentials or extra URL parts.',
  'Select between 1 and 20 Confluence space keys.',
  'Confluence space keys must use uppercase letters, digits, and underscores.',
  'The saved Confluence token is bound to a different site or space selection; enter it again.',
  'Confluence returned an invalid search response.',
  'Confluence redirected the request; credentials were not forwarded.',
  'Confluence response exceeded the supported size limit.',
  'Confluence request timed out.',
  'Confluence request failed.',
  'Confluence returned an invalid response.',
]
const runtimeStageLabels = [
  'Intake & classification',
  'Knowledge retrieval',
  'Parallel investigation lanes',
  'Blind model council',
  'Architect → critic → revise',
  'Plan quality gate',
  'Isolated candidate lane(s)',
  'Model A · simulated',
  'Model B · simulated',
  'Model council simulation',
  'Council not run',
  'Independent verifier',
  'Independent verifier · revised draft',
  'Specialist review lanes',
  'Specialist review · revised draft',
  'Bounded draft revision',
  'Draft revision unavailable',
  'Quality gate',
  'Human decision',
]
const runtimeStageDetails = [
  'No approved knowledge source matched; human specialist review required',
  'Three bounded read-only lanes gathered findings independently; findings remain unverified until checked against cited evidence.',
  'Three independent, read-only scopes · findings merged by workflow code',
  'Demo simulation; no independent model call was made.',
  'Three independent review lanes scored the revised draft.',
  'The builder returned an empty revision; the original draft remains under review.',
]
const runtimeStageDetailPatterns = [
  'Fresh-context read-only verifier produced (\\d+) finding\\(s\\); advisory only\\.',
]
const dictionary = readFileSync(resolve(dictionaryPath), 'utf8')
const backendErrorSources = backendErrorSourcePaths.map((path) => readFileSync(resolve(path), 'utf8'))
const i18nSource = ts.createSourceFile(dictionaryPath, dictionary, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS)
const frenchDeclaration = i18nSource.statements
  .filter(ts.isVariableStatement)
  .flatMap((statement) => statement.declarationList.declarations)
  .find((declaration) => ts.isIdentifier(declaration.name) && declaration.name.text === 'french')
const frenchObject = frenchDeclaration?.initializer && ts.isObjectLiteralExpression(frenchDeclaration.initializer)
  ? frenchDeclaration.initializer
  : undefined
const frenchEntries = new Map()
const addFrenchEntries = (object) => {
  for (const property of object.properties.filter(ts.isPropertyAssignment)) {
    const key = ts.isIdentifier(property.name) || ts.isStringLiteral(property.name)
      ? property.name.text
      : undefined
    const value = ts.isStringLiteral(property.initializer)
      ? property.initializer.text
      : undefined
    if (key !== undefined && value !== undefined) frenchEntries.set(key, value)
  }
}
if (frenchObject) addFrenchEntries(frenchObject)
for (const statement of i18nSource.statements) {
  if (!ts.isExpressionStatement(statement) || !ts.isCallExpression(statement.expression)) continue
  const call = statement.expression
  const isObjectAssign = ts.isPropertyAccessExpression(call.expression)
    && ts.isIdentifier(call.expression.expression)
    && call.expression.expression.text === 'Object'
    && call.expression.name.text === 'assign'
  if (
    isObjectAssign
    && call.arguments.length >= 2
    && ts.isIdentifier(call.arguments[0])
    && call.arguments[0].text === 'french'
    && ts.isObjectLiteralExpression(call.arguments[1])
  ) addFrenchEntries(call.arguments[1])
}
const translations = new Set(frenchEntries.keys())
const compiledLocale = ts.transpileModule(dictionary, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
}).outputText
const localeRuntime = await import(
  `data:text/javascript;base64,${Buffer.from(compiledLocale).toString('base64')}`
)
const runtimeApiErrorCases = [
  [
    'Confluence request failed (HTTP 403).',
    'La requête Confluence a échoué (HTTP 403).',
  ],
  [
    'Jira service desk lookup failed: Jira service desk discovery failed (HTTP 401).',
    'Impossible de charger les espaces de service Jira (HTTP 401). Vérifiez l’accès Jira et réessayez.',
  ],
  [
    'Jira queue lookup failed: Jira queue discovery failed: ConnectError.',
    'Impossible de charger les files Jira. Vérifiez la connexion Jira et réessayez.',
  ],
  [
    'Jira connection check failed: Jira queue read failed (HTTP 403).',
    'La vérification de la connexion Jira a échoué. Vérifiez l’accès au site et réessayez.',
  ],
  [
    'The current runner executes only the seven-step starter flow with optional ticket normalization.',
    'Le runner actuel exécute le flux de départ en sept étapes, avec normalisation facultative du ticket.',
  ],
  [
    'The current runner executes one linear path without branches.',
    'Le runner actuel exécute un seul parcours linéaire, sans branchement.',
  ],
  [
    'Workflow cannot be published for execution: The current runner executes one linear path without branches.',
    'Le workflow ne peut pas être publié pour exécution : Le runner actuel exécute un seul parcours linéaire, sans branchement.',
  ],
  [
    'Only a published workflow run on a synthetic demo ticket can simulate publication.',
    'Seule l’exécution d’un workflow publié sur un ticket de démonstration synthétique peut simuler une publication.',
  ],
  [
    'A human must approve the 9/10+ draft before simulating publication.',
    'Un approbateur humain doit valider le brouillon noté au moins 9/10 avant de simuler sa publication.',
  ],
  [
    'Durable run storage is required to record the demo publication.',
    'Le stockage durable des exécutions est nécessaire pour enregistrer la publication de démonstration.',
  ],
  [
    'The demo publication is no longer eligible for this approval version.',
    'La publication de démonstration n’est plus autorisée pour cette version approuvée.',
  ],
  [
    'The demo publication event was rejected.',
    'L’événement de publication de démonstration a été refusé.',
  ],
  [
    'The demo publication could not be recorded. No external write was made.',
    'Impossible d’enregistrer la publication de démonstration. Aucune écriture externe n’a été effectuée.',
  ],
]
const runtimeApiErrorFailures = runtimeApiErrorCases.filter(
  ([source, expected]) => localeRuntime.translate('fr', source) !== expected,
)
const used = new Map()

for (const file of sourceFiles) {
  const source = readFileSync(resolve(file), 'utf8')
  for (const match of source.matchAll(/\btr\(\s*['"]([^'"]+)['"]\s*\)/g)) {
    const key = match[1]
    if (!used.has(key)) used.set(key, [])
    used.get(key).push(file)
  }
}

const missing = [...new Set([
  ...[...used.keys()].filter((key) => !translations.has(key)),
  ...runtimeStageLabels.filter((key) => !translations.has(key)),
  ...runtimeStageDetails.filter((key) => !translations.has(key)),
  ...runtimeStageDetailPatterns.filter((pattern) => !dictionary.includes(pattern)),
  ...backendErrorDetails.filter((key) => {
    const translation = frenchEntries.get(key)
    return !translation || translation === key || !backendErrorSources.some((source) => source.includes(key))
  }),
  ...runtimeApiErrorFailures.map(([source]) => `Runtime API error translation mismatch: ${source}`),
])].sort()
if (missing.length) {
  console.error(`Missing French translations (${missing.length}):`)
  for (const key of missing) {
    const sourceLocations = used.get(key)
    console.error(`- ${key} (${sourceLocations ? [...new Set(sourceLocations)].join(', ') : 'backend API error'})`)
  }
  process.exitCode = 1
} else {
  const controlPlane = readFileSync(resolve(controlPlanePath), 'utf8')
  const sourceFile = ts.createSourceFile(controlPlanePath, controlPlane, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const copyDeclaration = sourceFile.statements
    .filter(ts.isVariableStatement)
    .flatMap((statement) => statement.declarationList.declarations)
    .find((declaration) => ts.isIdentifier(declaration.name) && declaration.name.text === 'copy')
  const copyInitializer = copyDeclaration?.initializer && ts.isAsExpression(copyDeclaration.initializer)
    ? copyDeclaration.initializer.expression
    : copyDeclaration?.initializer
  const localeObjects = copyInitializer && ts.isObjectLiteralExpression(copyInitializer)
    ? Object.fromEntries(copyInitializer.properties
      .filter(ts.isPropertyAssignment)
      .filter((property) => ts.isIdentifier(property.name) && ['en', 'fr'].includes(property.name.text))
      .filter((property) => ts.isObjectLiteralExpression(property.initializer))
      .map((property) => [property.name.text, property.initializer.properties
        .filter(ts.isPropertyAssignment)
        .map((entry) => entry.name)
        .filter((name) => ts.isIdentifier(name) || ts.isStringLiteral(name))
        .map((name) => name.text)]))
    : {}
  if (!localeObjects.en || !localeObjects.fr) {
    console.error('Could not parse both control-plane translation dictionaries.')
    process.exitCode = 1
  } else {
    const enKeys = localeObjects.en
    const frKeys = localeObjects.fr
    const enSet = new Set(enKeys)
    const frSet = new Set(frKeys)
    const missingInFrench = enKeys.filter((key) => !frSet.has(key))
    const missingInEnglish = frKeys.filter((key) => !enSet.has(key))
    if (missingInFrench.length || missingInEnglish.length) {
      console.error('Control-plane English/French translation keys do not match.')
      if (missingInFrench.length) console.error(`Missing French: ${missingInFrench.join(', ')}`)
      if (missingInEnglish.length) console.error(`Missing English: ${missingInEnglish.join(', ')}`)
      process.exitCode = 1
    } else {
      console.log(`French UI coverage passed (${used.size} static interface strings + ${runtimeStageLabels.length} runtime stage labels + ${runtimeStageDetails.length} runtime details + ${runtimeStageDetailPatterns.length} dynamic detail patterns + ${backendErrorDetails.length} backend error details + ${runtimeApiErrorCases.length} dynamic API error cases); control-plane EN/FR key parity passed (${enSet.size} keys).`)
    }
  }
}
