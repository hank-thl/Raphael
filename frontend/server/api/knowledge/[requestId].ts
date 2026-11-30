export default defineEventHandler(async event => {
  setResponseHeader(event, 'Cache-Control', 'no-store')
  if (!['GET', 'POST', 'DELETE'].includes(event.method)) throw createError({ statusCode: 405 })
  const id = getRouterParam(event, 'requestId')
  if (!id || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)) {
    throw createError({ statusCode: 404 })
  }
  return proxyRequest(event, new URL(`/knowledge/${id}`, useRuntimeConfig(event).backendBaseUrl).toString())
})
