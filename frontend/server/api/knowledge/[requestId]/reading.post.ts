export default defineEventHandler(async event => {
  setResponseHeader(event, 'Cache-Control', 'no-store')
  const id = getRouterParam(event, 'requestId')
  if (!id || !/^[0-9a-f-]{36}$/i.test(id)) throw createError({ statusCode: 404 })
  return proxyRequest(event, new URL(`/knowledge/${id}/reading`, useRuntimeConfig(event).backendBaseUrl).toString())
})
