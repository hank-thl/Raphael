export default defineEventHandler(async event => {
  setResponseHeader(event, 'Cache-Control', 'no-store')
  const target = new URL('/knowledge', useRuntimeConfig(event).backendBaseUrl)
  const query = getQuery(event)
  for (const key of ['limit', 'cursor', 'topic', 'unclassified']) {
    const value = query[key]
    if (value !== undefined) {
      if (typeof value !== 'string') throw createError({ statusCode: 400 })
      target.searchParams.set(key, value)
    }
  }
  return proxyRequest(event, target.toString())
})
