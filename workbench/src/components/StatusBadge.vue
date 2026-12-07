<script setup lang="ts">
/** 功能状态徽标：Supported / Beta / 开发中 / Coming Soon。 */
import { computed } from 'vue'
import {
  FEATURE_STATUS_LABELS,
  FEATURE_STATUS_TONES,
  type FeatureStatus,
} from '@/utils/featureStatus'

const props = defineProps<{
  status?: FeatureStatus
}>()

const resolved = computed<FeatureStatus>(() => props.status ?? 'coming_soon')
const label = computed(() => FEATURE_STATUS_LABELS[resolved.value])
const tone = computed(() => FEATURE_STATUS_TONES[resolved.value])
</script>

<template>
  <span class="status-badge" :data-tone="tone">{{ label }}</span>
</template>

<style scoped>
.status-badge {
  display: inline-block;
  padding: 0 8px;
  border-radius: 4px;
  font-size: 12px;
  line-height: 20px;
  border: 1px solid transparent;
  white-space: nowrap;
}

.status-badge[data-tone='success'] {
  color: #389e0d;
  background: #f6ffed;
  border-color: #b7eb8f;
}
.status-badge[data-tone='processing'] {
  color: #0958d9;
  background: #e6f4ff;
  border-color: #91caff;
}
.status-badge[data-tone='purple'] {
  color: #531dab;
  background: #f9f0ff;
  border-color: #d3adf7;
}
.status-badge[data-tone='warning'] {
  color: #d46b08;
  background: #fff7e6;
  border-color: #ffd591;
}
.status-badge[data-tone='default'] {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
  border-color: var(--ant-color-border);
}

@media (prefers-color-scheme: dark) {
  .status-badge[data-tone='success'] { color: #73d13d; background: rgba(115, 209, 61, 0.12); border-color: rgba(115, 209, 61, 0.4); }
  .status-badge[data-tone='processing'] { color: #69b1ff; background: rgba(105, 177, 255, 0.12); border-color: rgba(105, 177, 255, 0.4); }
  .status-badge[data-tone='purple'] { color: #b37feb; background: rgba(179, 127, 235, 0.12); border-color: rgba(179, 127, 235, 0.4); }
  .status-badge[data-tone='warning'] { color: #ffc069; background: rgba(255, 192, 105, 0.12); border-color: rgba(255, 192, 105, 0.4); }
}
</style>
