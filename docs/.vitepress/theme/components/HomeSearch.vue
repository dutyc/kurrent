<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref } from 'vue'

const VPLocalSearchBox = defineAsyncComponent(() => import('vitepress/dist/client/theme-default/components/VPLocalSearchBox.vue'))

const props = defineProps({
  lang: { type: String, default: 'zh' },
})

const open = ref(false)
const labels = computed(() => props.lang === 'en'
  ? { search: 'Search', hint: 'Ctrl K' }
  : { search: '搜索', hint: 'Ctrl K' })

function isEditingContent(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null
  if (!element) return false
  return element.isContentEditable || ['INPUT', 'SELECT', 'TEXTAREA'].includes(element.tagName)
}

function onKeydown(event: KeyboardEvent) {
  if (
    (event.key.toLowerCase() === 'k' && (event.metaKey || event.ctrlKey)) ||
    (!isEditingContent(event.target) && event.key === '/')
  ) {
    event.preventDefault()
    open.value = true
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <button type="button" class="home-search-trigger" :aria-label="labels.search" @click="open = true">
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
      <circle cx="7" cy="7" r="4.25" />
      <path d="m10.4 10.4 3.1 3.1" stroke-linecap="round" />
    </svg>
    <span>{{ labels.search }}</span>
    <kbd aria-hidden="true">{{ labels.hint }}</kbd>
  </button>
  <component :is="VPLocalSearchBox" v-if="open" @close="open = false" />
</template>

<style scoped>
.home-search-trigger {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 28px;
  padding: 0 0 2px;
  border: 0;
  border-bottom: 1px solid transparent;
  background: transparent;
  color: var(--ink-3);
  font: inherit;
  cursor: pointer;
}

.home-search-trigger:hover {
  color: var(--ink-2);
  border-color: var(--ink);
}

.home-search-trigger:focus-visible {
  outline: 2px solid var(--ink);
  outline-offset: 2px;
}

.home-search-trigger svg {
  width: 13px;
  height: 13px;
  flex-shrink: 0;
}

.home-search-trigger kbd {
  padding: 1px 4px;
  border: 1px solid var(--rule);
  border-radius: 3px;
  font-family: var(--mono);
  font-size: 9px;
  letter-spacing: 0.08em;
  color: var(--ink-3);
}

@media (max-width: 620px) {
  .home-search-trigger {
    min-height: 36px;
  }

  .home-search-trigger kbd {
    display: none;
  }
}
</style>
