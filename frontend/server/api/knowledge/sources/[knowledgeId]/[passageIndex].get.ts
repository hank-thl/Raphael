export default defineEventHandler(async event => {
  setResponseHeader(event, 'Cache-Control', 'no-store')
  const id = getRouterParam(event, 'knowledgeId'), index = getRouterParam(event, 'passageIndex')
  if (!id || !/^[a-f0-9]{64}$/.test(id) || !index || !/^[0-9]$/.test(index)) throw createError({ statusCode: 404 })
  return proxyRequest(event, new URL(`/knowledge/sources/${id}/${index}`, useRuntimeConfig(event).backendBaseUrl).toString())
})
