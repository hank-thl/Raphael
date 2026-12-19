<script setup lang="ts">
import type { KnowledgeItem, KnowledgePage } from '~/types/knowledge'
import type { MemoryDetail } from '~/types/memories'
import type { SummarySource } from '~/types/topic-summary'
import { recordErrorStatus } from '~/utils/records'
const props = defineProps<{ expectedUid: string; topic?: string; unclassified?: boolean; refreshKey: number }>()
const emit = defineEmits<{ unauthorized: [error: unknown] }>()
const { t } = useI18n()
const auth = useAuth()
const requestFetch = useRequestFetch()
const headers = () => ({ 'X-Raphael-Account': props.expectedUid })
const key = `knowledge:${props.expectedUid}:${props.topic || ''}:${!!props.unclassified}`
const fetchPage = (cursor?: string) => requestFetch<KnowledgePage>('/api/knowledge', { headers: headers(), retry: 0,
  query: { limit: 10, ...(props.topic ? { topic: props.topic } : {}), ...(props.unclassified ? { unclassified: 'true' } : {}), ...(cursor ? { cursor } : {}) } })
const { data, error: initialError } = await useAsyncData(key, () => fetchPage())
const items = ref<KnowledgeItem[]>(data.value?.items || [])
const cursor = ref(data.value?.next_cursor || null)
const busy = ref(false), errorKey = ref(initialError.value ? 'knowledge.failed' : '')
const details = ref<Record<string, KnowledgeItem>>({})
const selected = ref<Record<string, number[]>>({})
const sources = ref<Record<string, MemoryDetail['versions'][number]>>({})
const sourceBusy = ref<Record<string, boolean>>({})
let active = true, version = 0, polling = false, pollIndex = 0
let poll: ReturnType<typeof setInterval> | undefined
const same = () => active && auth.user.value?.uid === props.expectedUid
function fail(error: unknown) {
  if (!active) return
  const status = recordErrorStatus(error)
  errorKey.value = 'knowledge.failed'
  if ([401, 403, 409].includes(status || 0)) {
    items.value = []; details.value = {}; sources.value = {}; clearNuxtData(key)
    emit('unauthorized', error)
  }
}
async function load(more = false) {
  if (!same() || busy.value) return
  const epoch = ++version
  busy.value = true; errorKey.value = ''; details.value = {}; selected.value = {}; sources.value = {}
  try {
    const result = await fetchPage(more ? cursor.value || undefined : undefined)
    if (!same() || epoch !== version) return
    items.value = [...new Map([...(more ? items.value : []), ...result.items].map(item => [item.id, item])).values()]
    cursor.value = result.next_cursor
  } catch (error) { if (same() && epoch === version) fail(error) }
  finally { if (active && epoch === version) busy.value = false }
}
async function show(item: KnowledgeItem, indexes?: number[]) {
  if (!same() || busy.value) return
  if (details.value[item.id] && !indexes) { delete details.value[item.id]; return }
  busy.value = true
  const epoch = version
  try {
    const fresh = await $fetch<KnowledgeItem>(`/api/knowledge/${item.request_id}/item`, { headers: headers(), retry: 0 })
    if (!same() || epoch !== version) return
    details.value[item.id] = fresh; selected.value[item.id] = indexes || []
    items.value = items.value.map(row => row.id === item.id ? fresh : row)
  } catch (error) {
    if (!same() || epoch !== version) return
    if (recordErrorStatus(error) === 404) { items.value = items.value.filter(row => row.id !== item.id); delete details.value[item.id] }
    else fail(error)
  } finally { if (active) busy.value = false }
}
async function write(item: KnowledgeItem, action: 'reading' | 'remove') {
  if (!same() || busy.value) return
  busy.value = true; errorKey.value = ''
  try {
    const user = await auth.check()
    if (!same() || user.uid !== props.expectedUid) return
    const { csrf_token } = await $fetch<{ csrf_token: string }>('/api/auth/csrf', { retry: 0 })
    if (!same()) return
    await $fetch(`/api/knowledge/${item.request_id}${action === 'reading' ? '/reading' : ''}`, {
      method: action === 'reading' ? 'POST' : 'DELETE', headers: { ...headers(), 'x-csrf-token': csrf_token }, retry: 0 })
    if (!same()) return
    delete details.value[item.id]
    if (action === 'remove') items.value = items.value.filter(row => row.id !== item.id)
    else {
      const fresh = await $fetch<KnowledgeItem>(`/api/knowledge/${item.request_id}/item`, { headers: headers(), retry: 0 })
      if (same()) items.value = items.value.map(row => row.id === item.id ? fresh : row)
    }
  } catch (error) { if (same()) { fail(error); errorKey.value = 'knowledge.unknown' } }
  finally { if (active) busy.value = false }
}
async function source(ref: SummarySource) {
  const id = `${ref.memory_id}:${ref.revision}`
  if (!same() || sourceBusy.value[id]) return
  sourceBusy.value[id] = true
  const epoch = version
  try {
    const detail = await $fetch<MemoryDetail>(`/api/memories/${ref.memory_id}`, { headers: headers(), retry: 0 })
    const found = detail.versions.find(row => row.revision === ref.revision)
    if (same() && epoch === version && found) sources.value[id] = found
  } catch (error) { if (same() && epoch === version) fail(error) }
  finally { if (active) sourceBusy.value[id] = false }
}
async function tick() {
  if (!same() || busy.value || polling || document.hidden || errorKey.value) return
  const waiting = items.value.filter(row => ['pending', 'running'].includes(row.reading_state))
  const item = waiting[pollIndex++ % Math.max(waiting.length, 1)]
  if (!item) return
  polling = true
  const epoch = version
  try {
    const fresh = await $fetch<KnowledgeItem>(`/api/knowledge/${item.request_id}/item`, { headers: headers(), retry: 0 })
    if (!same() || epoch !== version) return
    items.value = items.value.map(row => row.id === item.id ? fresh : row)
  } catch (error) {
    if (same() && epoch === version) {
      if (recordErrorStatus(error) === 404) items.value = items.value.filter(row => row.id !== item.id)
      else fail(error)
    }
  } finally { polling = false }
}
watch(() => props.refreshKey, () => { void load() })
const focus = () => { void load() }
onMounted(() => { poll = setInterval(() => { void tick() }, 4000); window.addEventListener('focus', focus) })
onBeforeUnmount(() => { active = false; version++; if (poll) clearInterval(poll); window.removeEventListener('focus', focus); clearNuxtData(key) })
</script>

<template>
  <section class="my-6 space-y-4" :aria-label="t('knowledge.libraryTitle')">
    <header class="flex items-center justify-between gap-3">
      <h2 class="text-lg font-semibold">{{ t('knowledge.libraryTitle') }}</h2>
      <button type="button" :disabled="busy" class="min-h-11 px-2 text-sm text-chat-green underline disabled:opacity-50" @click="load()">{{ t('common.refresh') }}</button>
    </header>
    <p v-if="errorKey" role="alert" class="text-sm text-chat-error">{{ t(errorKey) }}</p>
    <p v-if="!items.length && !busy && !errorKey" class="text-sm text-chat-muted">{{ t('knowledge.empty') }}</p>
    <article v-for="item in items" :key="item.id" class="rounded-2xl border border-chat-line bg-white/60 p-4 md:p-6">
      <div class="mb-3 flex flex-wrap gap-2 text-xs text-chat-muted"><span class="rounded-md bg-[#e8ecdf] px-2 py-1">{{ t('knowledge.libraryTitle') }}</span><span class="py-1">{{ t('knowledge.unverified') }}</span></div>
      <h3 class="mb-3 text-base font-semibold leading-relaxed wrap-anywhere">{{ item.reading_tree?.title || item.question }}</h3>
      <KnowledgeTreeBranch v-if="item.reading_tree" :nodes="item.reading_tree.nodes" @sources="show(item, $event)" />
      <p v-else-if="['pending', 'running'].includes(item.reading_state)" role="status" class="text-sm text-chat-muted">{{ t('knowledge.organizing') }}</p>
      <p v-else class="text-sm text-chat-muted">{{ t(item.reading_state === 'failed' ? 'knowledge.treeFailed' : 'knowledge.treeMissing') }}</p>
      <div v-if="item.reading_tree" class="mt-3 flex flex-wrap gap-2 text-xs text-chat-green"><NuxtLink v-for="topic in item.reading_tree.topics" :key="topic" :to="{ path: '/memories', query: { topic } }" class="rounded-md bg-[#edf1e9] px-2 py-1">{{ topic }}</NuxtLink></div>
      <div class="mt-3 flex flex-wrap gap-2 text-xs text-chat-green">
        <button type="button" :disabled="busy" class="min-h-11 px-2 underline disabled:opacity-50" @click="show(item)">{{ t(details[item.id] ? 'knowledge.hideOriginal' : 'knowledge.original') }}</button>
        <button v-if="!item.reading_tree && !['pending', 'running'].includes(item.reading_state)" type="button" :disabled="busy" class="min-h-11 px-2 underline disabled:opacity-50" @click="write(item, 'reading')">{{ t(item.reading_state === 'failed' ? 'knowledge.retryTree' : 'knowledge.generateTree') }}</button>
        <button type="button" :disabled="busy" class="min-h-11 px-2 underline disabled:opacity-50" @click="write(item, 'remove')">{{ t('knowledge.remove') }}</button>
      </div>
      <div v-if="details[item.id]" class="mt-4 space-y-3 border-t border-chat-line pt-4 text-sm">
        <p class="whitespace-pre-wrap leading-relaxed wrap-anywhere">{{ details[item.id]!.question }}</p>
        <div v-for="(passage, index) in details[item.id]!.answer.passages" :key="index" class="rounded-lg p-2" :class="selected[item.id]?.includes(index) ? 'bg-teal-50' : ''">
          <SynthesisPassage :passage="passage" citation-style="icon" :sources="sources" :source-busy="sourceBusy" :disabled="busy" @source="source" />
        </div>
        <p v-if="details[item.id]!.processing?.model" class="text-xs text-chat-muted">{{ details[item.id]!.processing?.model }}</p>
      </div>
    </article>
    <button v-if="cursor" type="button" :disabled="busy" class="min-h-11 rounded-xl bg-[#e8ecdf] px-4 text-sm text-chat-green disabled:opacity-50" @click="load(true)">{{ t('memoryLibrary.more') }}</button>
  </section>
</template>
