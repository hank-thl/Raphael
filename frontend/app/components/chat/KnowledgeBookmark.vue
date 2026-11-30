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
  <div class="mt-1 text-xs text-chat-muted">
    <button v-if="saved !== null" type="button" :disabled="busy" :aria-pressed="saved"
      class="min-h-11 rounded-lg px-2 text-chat-green hover:bg-chat-green/5 focus-visible:outline-2 focus-visible:outline-chat-green disabled:opacity-50"
      @click="toggle">{{ t(busy ? 'common.loading' : saved ? 'knowledge.remove' : 'knowledge.save') }}</button>
    <button v-else type="button" :disabled="busy"
      class="min-h-11 rounded-lg px-2 text-chat-green underline disabled:opacity-50"
      @click="check">{{ t(busy ? 'common.loading' : 'knowledge.check') }}</button>
    <span v-if="saved" role="status" class="ml-1">{{ t('knowledge.saved') }}</span>
    <p v-if="errorKey" role="alert" class="px-2 pb-2 text-chat-error">{{ t(errorKey) }}</p>
  </div>
</template>
