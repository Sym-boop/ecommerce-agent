<template>
  <el-dialog
    :model-value="modelValue"
    title="商品库"
    width="720px"
    class="product-picker"
    append-to-body
    @update:model-value="(v) => emit('update:modelValue', v)"
  >
    <!-- 搜索 + 类目筛选 -->
    <div class="picker-toolbar">
      <el-input
        v-model="keyword"
        placeholder="搜商品名称 / 类目 / 卖点 / SKU"
        clearable
        :prefix-icon="Search"
        @input="onKeywordInput"
      />
      <el-select v-model="category" placeholder="全部类目" clearable style="width: 180px" @change="reload">
        <el-option
          v-for="c in categories"
          :key="c.name"
          :label="`${c.name}（${c.count}）`"
          :value="c.name"
        />
      </el-select>
    </div>

    <div class="picker-meta">
      共 <b>{{ total }}</b> 个商品<template v-if="keyword || category">（已筛选）</template>
      <span class="picker-tip">· 鼠标移入暂停，移出继续</span>
      <el-switch
        v-model="autoScroll"
        size="small"
        active-text="自动滚动"
        class="picker-switch"
        @change="onToggleAuto"
      />
    </div>

    <!-- 首次加载骨架屏 -->
    <div v-if="loading && items.length === 0" class="picker-skeleton">
      <el-skeleton :rows="5" animated />
    </div>

    <!-- 空状态 -->
    <el-empty
      v-else-if="!loading && items.length === 0"
      description="没有匹配的商品，换个关键词试试"
      :image-size="80"
    />

    <!-- 列表：自动滚动跑马灯 -->
    <div
      v-else
      ref="scroller"
      class="picker-list"
      @scroll="onScroll"
      @mouseenter="onEnter"
      @mouseleave="hovering = false"
      @wheel.passive="onUserScroll"
      @touchstart.passive="onUserScroll"
    >
      <div
        v-for="p in items"
        :key="p.id"
        class="picker-item"
        :class="{ active: modelValue && p.id === selectedId }"
        @click="choose(p)"
      >
        <div class="picker-item-main">
          <div class="picker-item-name">{{ p.name }}</div>
          <div class="picker-item-sub">
            <el-tag size="small" effect="plain">{{ p.category }}</el-tag>
            <span v-if="p.price != null" class="price">¥{{ p.price }}</span>
            <span class="sku">{{ p.sku || p.id }}</span>
            <el-tag v-if="p.source === 'sample_catalog'" size="small" type="info" effect="plain">
              样例
            </el-tag>
          </div>
          <div v-if="p.sell_points && p.sell_points.length" class="picker-item-points">
            卖点：{{ p.sell_points.join(' / ') }}
          </div>
        </div>
        <el-icon class="picker-item-go"><ArrowRight /></el-icon>
      </div>

      <div v-if="loadingMore" class="picker-more"><el-skeleton :rows="1" animated /></div>
      <div v-else-if="!hasMore && items.length" class="picker-more">— 已经到底了 —</div>
    </div>
  </el-dialog>
</template>

<script setup>
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { Search, ArrowRight } from '@element-plus/icons-vue'
import { searchProducts, getProductCategories } from '@/api'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  selectedId: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'select'])

const keyword = ref('')
const category = ref('')
const categories = ref([])
const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const hasMore = ref(false)
const loading = ref(false)
const loadingMore = ref(false)
const scroller = ref(null)
let timer = null

/* ── 自动滚动（跑马灯）────────────────────────────────────────────────
 * 为什么用 rAF 自己推进 scrollTop，而不是 CSS 动画：
 *   1. CSS 动画动的是 transform，用户一拖动、或者列表分页追加内容，位置就对不上；
 *   2. 滚到底要"无缝接下一页"，只有拿到真实 scrollTop 才好判断。
 * 不要用 setInterval 递增：帧率不稳会一顿一顿，rAF 跟随刷新率才顺。
 */
const autoScroll = ref(true)
const hovering = ref(false)
const userPausedUntil = ref(0)     // 用户手动滚动后暂停一会儿，别跟他抢
// 打开弹窗时鼠标往往正好压在列表上 → mouseenter 立刻触发暂停，
// 用户看到静止列表会以为"自动滚动坏了"。所以刚打开的 1.2 秒内忽略悬停暂停。
const graceUntil = ref(0)
const HOVER_GRACE_MS = 1200
const SPEED_PX_PER_SEC = 26        // 每秒滚 26px：比阅读速度略慢，演示时不晕
const LOOP_PAUSE_MS = 900          // 到底后停一下再回到顶部，避免"闪回"
let rafId = 0
let lastTs = 0
let loopWaiting = false

function reduceMotion() {
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch {
    return false
  }
}

function stopAuto() {
  if (rafId) cancelAnimationFrame(rafId)
  rafId = 0
  lastTs = 0
}

function tick(ts) {
  const el = scroller.value
  if (!el || !autoScroll.value || hovering.value || Date.now() < userPausedUntil.value) {
    lastTs = ts
    rafId = requestAnimationFrame(tick)
    return
  }
  const dt = lastTs ? (ts - lastTs) / 1000 : 0
  lastTs = ts

  const maxTop = el.scrollHeight - el.clientHeight
  if (maxTop <= 0) {
    rafId = requestAnimationFrame(tick)
    return
  }

  const atBottom = el.scrollTop >= maxTop - 1
  if (atBottom) {
    if (loopWaiting) {
      rafId = requestAnimationFrame(tick)
      return
    }
    loopWaiting = true
    // 还有下一页就先加载，接上继续滚；否则回到顶部形成循环
    const goOn = hasMore.value && !loadingMore.value
    if (goOn) {
      page.value += 1
      fetchPage(true).finally(() => {
        loopWaiting = false
      })
    } else {
      setTimeout(() => {
        if (scroller.value) scroller.value.scrollTop = 0
        loopWaiting = false
      }, LOOP_PAUSE_MS)
    }
    rafId = requestAnimationFrame(tick)
    return
  }

  el.scrollTop = Math.min(maxTop, el.scrollTop + (SPEED_PX_PER_SEC * dt))
  rafId = requestAnimationFrame(tick)
}

function startAuto() {
  stopAuto()
  if (!autoScroll.value || reduceMotion()) return
  lastTs = 0
  loopWaiting = false
  rafId = requestAnimationFrame(tick)
}

function onToggleAuto(v) {
  if (v) startAuto()
  else stopAuto()
}

/** 用户自己滚了：暂停 3 秒，不要跟用户抢滚动条 */
function onUserScroll() {
  userPausedUntil.value = Date.now() + 3000
}

/** 悬停暂停（宽限期内忽略，避免"一打开就停住"） */
function onEnter() {
  if (Date.now() < graceUntil.value) return
  hovering.value = true
}

/** 回车/点选后主动暂停，避免"想点却一直在动" */
function pauseForPick() {
  userPausedUntil.value = Date.now() + 1500
}

async function loadCategories() {
  try {
    categories.value = (await getProductCategories()) || []
  } catch {
    categories.value = []
  }
}

/** 拉一页。append=true 表示滚动加载，不覆盖已有列表。 */
async function fetchPage(append = false) {
  if (append) loadingMore.value = true
  else loading.value = true
  try {
    const res = await searchProducts({
      q: keyword.value,
      category: category.value,
      page: page.value,
      page_size: pageSize,
    })
    const list = res?.items || []
    items.value = append ? [...items.value, ...list] : list
    total.value = res?.total ?? list.length
    hasMore.value = !!res?.has_more
  } catch {
    if (!append) items.value = []
  } finally {
    loading.value = false
    loadingMore.value = false
  }
}

function reload() {
  page.value = 1
  hasMore.value = true
  fetchPage(false)
}

function onKeywordInput() {
  clearTimeout(timer)
  timer = setTimeout(reload, 300)
}

function onScroll() {
  const el = scroller.value
  if (!el || loadingMore.value || !hasMore.value) return
  // 手动滚动时也做预加载；距底 120px 拉下一页
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 120) {
    page.value += 1
    fetchPage(true)
  }
}

function choose(p) {
  pauseForPick()
  emit('select', p)
  emit('update:modelValue', false)
}

// 每次打开重置：清筛选、回到第一页、重新开始自动滚动
watch(
  () => props.modelValue,
  async (open) => {
    if (!open) {
      stopAuto()
      return
    }
    keyword.value = ''
    category.value = ''
    page.value = 1
    autoScroll.value = !reduceMotion()
    hovering.value = false
    graceUntil.value = Date.now() + HOVER_GRACE_MS
    await nextTick()
    reload()
    if (categories.value.length === 0) loadCategories()
    // 等列表渲染出来再起动画，否则 scrollHeight 是 0
    setTimeout(startAuto, 400)
  },
  { immediate: true },
)

onBeforeUnmount(stopAuto)
</script>

<style scoped>
.picker-toolbar {
  display: flex;
  gap: 10px;
  margin-bottom: 10px;
}
.picker-meta {
  display: flex;
  align-items: center;
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
  margin-bottom: 8px;
}
.picker-tip {
  margin-left: 6px;
  opacity: 0.75;
}
.picker-switch {
  margin-left: auto;
}
.picker-list {
  max-height: 420px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  /* 自动滚动时不显示滚动条抖动；hidden 会让部分浏览器无法滚，故保留 auto */
  scroll-behavior: auto;
}
.picker-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  cursor: pointer;
  transition: background 0.15s;
}
.picker-item:last-child {
  border-bottom: none;
}
.picker-item:hover,
.picker-item.active {
  background: var(--el-fill-color-light);
}
.picker-item-main {
  flex: 1;
  min-width: 0;
}
.picker-item-name {
  font-weight: 600;
  margin-bottom: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.picker-item-sub {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
}
.picker-item-sub .price {
  color: var(--el-color-danger);
  font-weight: 600;
}
.picker-item-sub .sku {
  opacity: 0.6;
  font-family: ui-monospace, monospace;
}
.picker-item-points {
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-text-color-regular);
}
.picker-item-go {
  color: var(--el-text-color-placeholder);
}
.picker-more {
  padding: 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
}
.picker-skeleton {
  padding: 16px 4px;
}

@media (max-width: 768px) {
  .picker-toolbar {
    flex-direction: column;
  }
  .picker-toolbar :deep(.el-select) {
    width: 100% !important;
  }
  .picker-list {
    max-height: 52vh;
  }
}
</style>
