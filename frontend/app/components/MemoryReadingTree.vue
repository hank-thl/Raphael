<script setup lang="ts">
import type { MemoryReadingTree } from '~/types/memories'
defineProps<{ tree: MemoryReadingTree }>()
defineEmits<{ sources: [ids: string[]] }>()
</script>

<template>
  <div>
    <h2 class="mb-3 text-base font-semibold leading-relaxed wrap-anywhere md:text-lg">{{ tree.title }}</h2>
    <MemoryTreeBranch :nodes="tree.nodes" @sources="$emit('sources', $event)" />
  </div>
</template>
