<script setup lang="ts">
import type { MemoryTreeNode } from '~/types/memories'
const props = withDefaults(defineProps<{ nodes: MemoryTreeNode[]; parentId?: number | null; depth?: number }>(), {
  parentId: null, depth: 0,
})
defineEmits<{ sources: [ids: string[]] }>()
const { t } = useI18n()
const children = computed(() => props.nodes.filter(node => node.parent_id === props.parentId))
const hasChildren = (id: number) => props.depth < 3 && props.nodes.some(node => node.parent_id === id)
</script>

<template>
  <ul class="ml-1 border-l border-chat-line pl-4 sm:ml-2 sm:pl-5">
    <li v-for="node in children" :key="node.node_id" class="relative py-1 before:absolute before:top-6 before:-left-4 before:w-3 before:border-t before:border-chat-line sm:before:-left-5 sm:before:w-4">
      <div class="flex items-start gap-1">
        <details v-if="hasChildren(node.node_id)" open class="min-w-0 flex-1">
          <summary class="min-h-10 cursor-pointer py-2 text-sm leading-relaxed wrap-anywhere">{{ node.text }}</summary>
          <MemoryTreeBranch :nodes="nodes" :parent-id="node.node_id" :depth="depth + 1" @sources="$emit('sources', $event)" />
        </details>
        <p v-else class="min-w-0 flex-1 py-2 text-sm leading-relaxed wrap-anywhere">{{ node.text }}</p>
        <button type="button" class="inline-flex size-10 shrink-0 items-center justify-center rounded-lg text-chat-muted hover:bg-[#edf1e9] focus-visible:outline-2 focus-visible:outline-chat-green" :aria-label="t('memoryLibrary.nodeSources')" :title="t('memoryLibrary.nodeSources')" @click="$emit('sources', node.source_record_ids)">
          <svg viewBox="0 0 24 24" class="size-4" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="m10 13 4-4M8 15l-1 1a3.5 3.5 0 0 1-5-5l4-4a3.5 3.5 0 0 1 5 0m2 2 1-1a3.5 3.5 0 0 1 5 5l-4 4a3.5 3.5 0 0 1-5 0" /></svg>
        </button>
      </div>
    </li>
  </ul>
</template>
