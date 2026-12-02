export function addOidcAudienceParameter<T extends Record<string, string>>(
  parameters: T,
  audience: string | null,
  audienceParameter: 'audience' | 'resource' | 'none' | null,
): T & Partial<Record<'audience' | 'resource', string>>
