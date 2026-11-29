export type AppSection = 'workflow' | 'inbox' | 'signals'

const sectionByHash: Record<string, AppSection> = {
  '#workflow-studio': 'workflow',
  '#workbench': 'inbox',
  '#product-signals': 'signals',
}

const hashBySection: Record<AppSection, string> = {
  workflow: '#workflow-studio',
  inbox: '#workbench',
  signals: '#product-signals',
}

export function appSectionFromHash(hash: string): AppSection {
  return sectionByHash[hash] ?? 'workflow'
}

export function appSectionHash(section: AppSection): string {
  return hashBySection[section]
}
