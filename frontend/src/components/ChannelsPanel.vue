<script setup lang="ts">
import { computed, ref } from 'vue'
import { channelDefinitions, type ChannelContext } from '../channels'

defineProps<ChannelContext>()
const emit = defineEmits<{ saved: [] }>()
const selected = ref(channelDefinitions[0]?.id)
const activeChannel = computed(() =>
  channelDefinitions.find((channel) => channel.id === selected.value),
)

function selectTab(index: number) {
  const next = (index + channelDefinitions.length) % channelDefinitions.length
  selected.value = channelDefinitions[next]?.id
  const tab = document.getElementById(`channel-tab-${selected.value}`)
  tab?.focus()
}
</script>
<template>
  <section class="channels-panel" aria-label="渠道管理">
    <div class="channel-tabs" role="tablist" aria-label="接入渠道">
      <button
        v-for="(channel, index) in channelDefinitions"
        :id="`channel-tab-${channel.id}`"
        :key="channel.id"
        type="button"
        role="tab"
        :aria-selected="selected === channel.id"
        :aria-controls="`channel-panel-${channel.id}`"
        :tabindex="selected === channel.id ? 0 : -1"
        @click="selected = channel.id"
        @keydown.right.prevent="selectTab(index + 1)"
        @keydown.left.prevent="selectTab(index - 1)"
        @keydown.down.prevent="selectTab(index + 1)"
        @keydown.up.prevent="selectTab(index - 1)"
        @keydown.home.prevent="selectTab(0)"
        @keydown.end.prevent="selectTab(channelDefinitions.length - 1)"
      >
        {{ channel.name }}
      </button>
    </div>
    <div
      v-if="activeChannel"
      :id="`channel-panel-${activeChannel.id}`"
      class="channel-workspace"
      role="tabpanel"
      :aria-labelledby="`channel-tab-${activeChannel.id}`"
    >
      <header class="channel-header">
        <h2>{{ activeChannel.name }}</h2>
        <p class="channel-description">{{ activeChannel.description }}</p>
      </header>
      <KeepAlive>
        <component
          :is="activeChannel.component"
          :key="activeChannel.id"
          v-bind="activeChannel.props"
          :data="data"
          :online="online"
          :has-active-tasks="hasActiveTasks"
          :request="request"
          :terminals="terminals"
          :runtime="runtime"
          @saved="emit('saved')"
        />
      </KeepAlive>
    </div>
  </section>
</template>
