<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useData, inBrowser, withBase } from 'vitepress'
import { copyText } from '../clipboard'

const { page, localeIndex } = useData()
const source = ref('')
const sourcePath = ref('')
const copied = ref(false)
const openMenu = ref(false)
const root = ref<HTMLElement | null>(null)
let resetTimer: number | undefined

const hasSource = computed(() => Boolean(page.value.relativePath && page.value.relativePath !== '404.md'))
const rawUrl = computed(() => withBase(`/${page.value.relativePath}`))
const labels = computed(() => localeIndex.value === 'en'
  ? { copy: 'Copy Markdown', copied: 'Copied', open: 'Open Markdown', more: 'More actions' }
  : { copy: '复制 Markdown', copied: '已复制', open: '打开 Markdown', more: '更多操作' })

function stripFrontmatter(text: string): string {
  return text.replace(/^\uFEFF/, '').replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n)*/, '')
}

async function loadSource(): Promise<string> {
  const path = page.value.relativePath
  if (sourcePath.value === path && source.value) return source.value
  if (!hasSource.value) return ''
  const response = await fetch(`${rawUrl.value}?raw`)
  if (!response.ok) return ''
  const text = stripFrontmatter(await response.text())
  if (page.value.relativePath === path) {
    source.value = text
    sourcePath.value = path
  }
  return text
}

async function copyMarkdown() {
  const text = await loadSource()
  if (!text) return
  if (!(await copyText(text))) return
  copied.value = true
  window.clearTimeout(resetTimer)
  resetTimer = window.setTimeout(() => {
    copied.value = false
  }, 1600)
}

function onDocumentClick(event: MouseEvent) {
  if (!openMenu.value) return
  if (root.value && !root.value.contains(event.target as Node)) {
    openMenu.value = false
  }
}

function onDocumentKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') openMenu.value = false
}

function resetCopyFeedback() {
  copied.value = false
  if (resetTimer !== undefined) {
    window.clearTimeout(resetTimer)
    resetTimer = undefined
  }
}

watch(() => page.value.relativePath, () => {
  source.value = ''
  sourcePath.value = ''
  openMenu.value = false
  resetCopyFeedback()
  if (inBrowser && hasSource.value) loadSource().catch(() => {})
}, { immediate: true })

onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
})

onUnmounted(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
  resetCopyFeedback()
})
</script>

<template>
  <div v-if="hasSource" class="copy-md-bar">
    <div ref="root" class="copy-md-menu">
      <div class="copy-md-split" :class="{ copied }">
        <button type="button" class="copy-md-button" @click="copyMarkdown">
          <svg v-if="!copied" class="copy-md-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
            <rect x="5.25" y="5.25" width="7.5" height="8" rx="1.2" />
            <path d="M10.75 5.25V3.9c0-.66-.54-1.2-1.2-1.2H4.2C3.54 2.7 3 3.24 3 3.9v6.35c0 .66.54 1.2 1.2 1.2h1.05" />
          </svg>
          <svg v-else class="copy-md-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
            <path d="M3.2 8.4 6.5 11.7 12.8 4.9" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <span aria-live="polite">{{ copied ? labels.copied : labels.copy }}</span>
        </button>
        <button
          type="button"
          class="copy-md-toggle"
          :aria-label="labels.more"
          :aria-expanded="openMenu"
          aria-haspopup="menu"
          @click="openMenu = !openMenu"
        >
          <svg class="copy-md-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
            <path d="m4.2 6.2 3.8 3.8 3.8-3.8" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </button>
      </div>
      <div v-if="openMenu" class="copy-md-dropdown" role="menu">
        <a
          class="copy-md-item"
          :href="rawUrl"
          target="_blank"
          rel="noopener"
          role="menuitem"
          @click="openMenu = false"
        >
          <span>{{ labels.open }}</span>
          <svg class="copy-md-external" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
            <path d="M9.2 2.8h4v4M13.2 2.8 7.5 8.5M12.5 9.1v2.9c0 .66-.54 1.2-1.2 1.2H3.9c-.66 0-1.2-.54-1.2-1.2V4.6c0-.66.54-1.2 1.2-1.2h2.9" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
        </a>
      </div>
    </div>
  </div>
</template>
