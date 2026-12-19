<script setup lang="ts">
import type { KnowledgeReference, KnowledgeSource } from '~/types/knowledge-reference'
import type { SummarySource } from '~/types/topic-summary'
import type { MemoryDetail } from '~/types/memories'
const props = withDefaults(defineProps<{ reference: KnowledgeReference; memorySources: Record<string, MemoryDetail['versions'][number]>;
  sourceBusy: Record<string, boolean>; disabled: boolean; depth?: number }>(), { depth: 0 })
const emit = defineEmits<{ source: [ref: SummarySource] }>()
const { t } = useI18n()
const auth = useAuth()
const uid = auth.user.value?.uid
const data = ref<KnowledgeSource | null>(null)
const expanded = ref(false), busy = ref(false), failed = ref(false)
let active = true, epoch = 0
const same = () => active && !!uid && auth.user.value?.uid === uid
const keyOf = (ref: SummarySource) => `${ref.memory_id}:${ref.revision}`
function clear() { epoch++; data.value = null; expanded.value = false; failed.value = false; busy.value = false }
async function toggle() {
  if (!same() || props.disabled || busy.value) return
  if (expanded.value) { clear(); return }
  const version = ++epoch
  data.value = null; failed.value = false; busy.value = true; expanded.value = true
  try {
    const source = await $fetch<KnowledgeSource>(`/api/knowledge/sources/${props.reference.knowledge_id}/${props.reference.passage_index}`, {
      retry: 0, headers: { 'X-Raphael-Account': uid! } })
    if (same() && version === epoch) data.value = source
  } catch { if (same() && version === epoch) failed.value = true }
  finally { if (active && version === epoch) busy.value = false }
}
watch(() => auth.user.value?.uid, clear)
watch(() => `${props.reference.knowledge_id}:${props.reference.passage_index}`, clear)
onMounted(() => window.addEventListener('focus', clear))
onBeforeUnmount(() => { active = false; clear(); window.removeEventListener('focus', clear) })
</script>
<template>
  <div class="min-w-0 text-xs text-chat-muted">
    <button type="button" :disabled="disabled || busy" :aria-expanded="expanded" :title="t('knowledge.citation')"
      class="inline-flex min-h-11 items-center gap-1 rounded-lg px-2 text-chat-green hover:bg-chat-green/5 focus-visible:outline-2 focus-visible:outline-chat-green disabled:opacity-50" @click="toggle">
      <svg viewBox="0 0 24 24" class="size-4" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M6 3h12v18l-6-4-6 4V3Z" stroke-linejoin="round" /></svg>
      {{ t(busy ? 'common.loading' : 'knowledge.libraryTitle') }}
    </button>
    <div v-if="expanded" class="mt-1 space-y-2 rounded-xl border border-chat-line bg-white/60 p-3">
      <p v-if="failed" role="alert">{{ t('knowledge.citationUnavailable') }}</p>
      <template v-if="data">
        <p class="text-[10px]">{{ t('knowledge.unverified') }}</p>
        <p class="font-medium leading-relaxed wrap-anywhere">{{ data.question }}</p>
        <blockquote class="border-l-2 border-[#b9cba9] pl-3 whitespace-pre-wrap leading-relaxed wrap-anywhere">{{ data.text }}</blockquote>
        <p v-if="data.basis === 'inferred'" class="leading-relaxed">{{ t('topicSummary.interpretationNote') }}</p>
        <div v-for="source in data.sources" :key="keyOf(source)" class="space-y-2">
          <button type="button" :disabled="disabled || sourceBusy[keyOf(source)]" class="min-h-11 px-1 text-chat-green underline" @click="emit('source', source)">{{ t(sourceBusy[keyOf(source)] ? 'common.loading' : 'knowledge.personalSource') }}</button>
          <blockquote v-if="memorySources[keyOf(source)]" class="space-y-2 border-l-2 border-chat-line pl-3 leading-relaxed">
            <p class="whitespace-pre-wrap wrap-anywhere">{{ memorySources[keyOf(source)]!.text }}</p>
            <p v-for="(quote, index) in memorySources[keyOf(source)]!.evidence.sources" :key="index" class="whitespace-pre-wrap wrap-anywhere">{{ quote.quote }}</p>
          </blockquote>
        </div>
        <template v-if="depth < 3">
          <KnowledgeCitation v-for="ref in data.knowledge_sources" :key="`${ref.knowledge_id}:${ref.passage_index}`"
            :reference="ref" :memory-sources="memorySources" :source-busy="sourceBusy" :disabled="disabled" :depth="depth+1" @source="emit('source', $event)" />
        </template>
      </template>
    </div>
  </div>
</template>
