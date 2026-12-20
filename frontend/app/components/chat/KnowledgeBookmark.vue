<script setup lang="ts">
const props = defineProps<{ requestId: string; expectedUid: string }>()
const emit = defineEmits<{ unauthorized: [error: unknown] }>()
const { t } = useI18n()
const auth = useAuth()
const saved = ref<boolean | null>(null)
const busy = ref(false)
const errorKey = ref('')
let active = true
const sameAccount = () => active && auth.user.value?.uid === props.expectedUid
const path = () => `/api/knowledge/${props.requestId}`
const headers = () => ({ 'X-Raphael-Account': props.expectedUid })
function fail(error: unknown, write: boolean) {
  saved.value = null
  errorKey.value = write ? 'knowledge.unknown' : 'knowledge.failed'
  const status = (error as { statusCode?: number; status?: number }).statusCode
    || (error as { status?: number }).status
  const code = (error as { data?: { detail?: { code?: string } } })?.data?.detail?.code
  if (status === 401 || status === 403 || (status === 409 && code === 'account_changed')) {
    emit('unauthorized', error)
  }
}
async function check() {
  if (!sameAccount() || busy.value) return
  busy.value = true; errorKey.value = ''
  try {
    const result = await $fetch<{ saved: boolean }>(path(), { headers: headers(), retry: 0 })
    if (sameAccount()) saved.value = result.saved
  } catch (error) { if (sameAccount()) fail(error, false) }
  finally { if (active) busy.value = false }
}
async function toggle() {
  if (!sameAccount() || busy.value || saved.value === null) return
  busy.value = true; errorKey.value = ''
  const method = saved.value ? 'DELETE' : 'POST'
  try {
    const user = await auth.check()
    if (!sameAccount() || user.uid !== props.expectedUid) return
    const { csrf_token } = await $fetch<{ csrf_token: string }>('/api/auth/csrf', { retry: 0 })
    if (!sameAccount()) return
    const result = await $fetch<{ saved: boolean }>(path(), { method, retry: 0,
      headers: { ...headers(), 'x-csrf-token': csrf_token } })
    if (sameAccount()) saved.value = result.saved
  } catch (error) { if (sameAccount()) fail(error, true) }
  finally { if (active) busy.value = false }
}
onMounted(check)
onBeforeUnmount(() => { active = false })
</script>

<template>
  <div class="min-w-0 text-xs text-chat-muted">
    <button v-if="saved !== null" type="button" :disabled="busy" :aria-pressed="saved"
      :aria-label="t(busy ? 'common.loading' : saved ? 'knowledge.remove' : 'knowledge.save')"
      :title="t(busy ? 'common.loading' : saved ? 'knowledge.remove' : 'knowledge.save')"
      class="inline-flex size-11 items-center justify-center rounded-xl transition-colors hover:bg-chat-green/5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-chat-green disabled:opacity-50"
      :class="saved ? 'text-chat-green' : 'text-chat-muted hover:text-chat-green'"
      @click="toggle">
      <svg v-if="busy" class="size-4 animate-spin" viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="1.8" opacity=".25" /><path d="M12 3a9 9 0 0 1 9 9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" /></svg>
      <svg v-else class="size-[17px]" viewBox="0 0 24 24" :fill="saved ? 'currentColor' : 'none'" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M6.5 4.5A1.5 1.5 0 0 1 8 3h8a1.5 1.5 0 0 1 1.5 1.5V21L12 17.5 6.5 21V4.5Z" stroke-linejoin="round" /></svg>
    </button>
    <button v-else type="button" :disabled="busy"
      :aria-label="t(busy ? 'common.loading' : 'knowledge.check')" :title="t(busy ? 'common.loading' : 'knowledge.check')"
      class="inline-flex size-11 items-center justify-center rounded-xl transition-colors hover:bg-chat-green/5 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-chat-green disabled:opacity-50"
      @click="check">
      <svg class="size-4" :class="busy ? 'animate-spin' : ''" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 6.6M20 4v7h-7" stroke-linecap="round" stroke-linejoin="round" /></svg>
    </button>
    <span role="status" class="sr-only">{{ saved ? t('knowledge.saved') : '' }}</span>
    <p v-if="errorKey" role="alert" class="px-2 pb-2 leading-relaxed text-chat-error">{{ t(errorKey) }}</p>
  </div>
</template>
