export function addOidcAudienceParameter(parameters, audience, audienceParameter) {
  const result = { ...parameters }
  if (!audience || audienceParameter === 'none') return result
  if (audienceParameter !== 'audience' && audienceParameter !== 'resource') {
    throw new Error('The identity provider audience parameter is not configured.')
  }
  result[audienceParameter] = audience
  return result
}
