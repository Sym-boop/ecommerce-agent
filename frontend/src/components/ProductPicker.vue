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
      <span class="picker-tip">· 滚动到底部自动加载更多</span>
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

    <!-- 列表 + 滚动加载 -->
    <div v-else ref="scroller" class="picker-list" @scroll="onScroll">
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
import { nextTick, ref, watch } from 'vue'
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
  // 300ms 防抖：每敲一个字就发请求会打出无意义的搜索
  clearTimeout(timer)
  timer = setTimeout(reload, 300)
}

function onScroll() {
  const el = scroller.value
  if (!el || loadingMore.value || !hasMore.value) return
  // 距底部 120px 时预加载，避免用户看到空白
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 120) {
    page.value += 1
    fetchPage(true)
  }
}

function choose(p) {
  emit('select', p)
  emit('update:modelValue', false)
}

// 每次打开都重置到第一页（避免上次的筛选状态让人困惑）
watch(
  () => props.modelValue,
  async (open) => {
    if (!open) return
    keyword.value = ''
    category.value = ''
    page.value = 1
    await nextTick()
    reload()
    if (categories.value.length === 0) loadCategories()
  },
  { immediate: true },
)
</script>

<style scoped>
.picker-toolbar {
  display: flex;
  gap: 10px;
  margin-bottom: 10px;
}
.picker-meta {
  font-size: 12.5px;
  color: var(--el-text-color-secondary);
  margin-bottom: 8px;
}
.picker-tip {
  margin-left: 10px;
  opacity: 0.7;
}
.picker-list {
  max-height: 420px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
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

/* 窄屏：工具栏换行，弹窗宽度自适应 */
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
