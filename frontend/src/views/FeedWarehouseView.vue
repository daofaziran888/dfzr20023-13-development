<template>
  <section class="page" data-module="feed_warehouse">
    <header class="page-head">
      <div>
        <h2>饲料仓储 · 整车到货验收与领料</h2>
        <p class="page-desc">
          同车到货批量验收，逐条生成批次入库回执；投喂端按回执区分可领与待补报告，
          领料请求按手持终端令牌幂等办理。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" type="button" data-testid="refresh" @click="reload">刷新数据</button>
      </div>
    </header>

    <p v-if="message" class="error-text" data-testid="global-message">{{ message }}</p>

    <!-- 一、同车批量验收 -->
    <article class="stat-card" style="margin-bottom: 16px">
      <h3>一、同车到货批量验收</h3>
      <form class="filter-bar" @submit.prevent="addArrivalRow">
        <label class="filter-item">
          <span>车次</span>
          <input v-model="vehicle" data-testid="vehicle" placeholder="如 闽D-T001" required />
        </label>
        <button class="btn" type="submit">增加一条到货批次</button>
      </form>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>采购批次号</th>
              <th>饲料类型</th>
              <th>到货重量(kg)</th>
              <th>质检报告号</th>
              <th>随车报告齐全</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, index) in arrivalRows" :key="index">
              <td><input v-model="row.batch_no" :data-testid="`arrival-batch-${index}`" /></td>
              <td><input v-model="row.feed_type" :data-testid="`arrival-feed-${index}`" /></td>
              <td><input v-model.number="row.qty" type="number" min="0" :data-testid="`arrival-qty-${index}`" /></td>
              <td><input v-model="row.report_no" :data-testid="`arrival-report-${index}`" placeholder="待补可留空" /></td>
              <td>
                <input v-model="row.report_confirmed" type="checkbox"
                       :data-testid="`arrival-confirmed-${index}`" />
              </td>
              <td><button class="link" type="button" @click="arrivalRows.splice(index, 1)">移除</button></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="page-actions" style="margin-top: 10px">
        <button class="btn primary" type="button" data-testid="submit-accept"
                :disabled="submitting" @click="submitAccept">
          {{ submitting ? '提交中…' : '一次提交整车验收' }}
        </button>
        <button class="btn ghost" type="button" @click="submitAccept">模拟断线重发（幂等重试）</button>
      </div>
      <div v-if="acceptResults.length" data-testid="accept-results" style="margin-top: 10px">
        <p v-for="item in acceptResults" :key="String(item.采购批次号)"
           :data-status="String(item.回执状态)">
          批次 {{ item.采购批次号 }}：{{ item.回执状态 }}，实际入库 {{ item.实际入库kg }}kg
          <template v-if="item.幂等">（原回执，未重复入库）</template>
        </p>
      </div>
    </article>

    <!-- 二、批次入库回执：可领 / 待补 -->
    <article class="stat-card" style="margin-bottom: 16px">
      <h3>二、批次入库回执（投喂端领料清单）</h3>
      <div class="stat-row">
        <div class="stat-card">
          <span class="stat-label">可领库存合计</span>
          <strong class="stat-value">{{ receipts.available_kg ?? 0 }} kg</strong>
        </div>
        <div class="stat-card">
          <span class="stat-label">待补报告合计</span>
          <strong class="stat-value">{{ receipts.waiting_kg ?? 0 }} kg</strong>
        </div>
      </div>
      <h4>可领（实际入库）</h4>
      <table class="data-table">
        <thead>
          <tr><th>回执编号</th><th>采购批次号</th><th>饲料类型</th><th>报告号</th><th>入库kg</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in receipts.available" :key="String(r.回执编号)">
            <td>{{ r.回执编号 }}</td><td>{{ r.采购批次号 }}</td><td>{{ r.饲料类型 }}</td>
            <td>{{ r.报告号 }}</td><td>{{ r.实际入库kg }}</td>
          </tr>
          <tr v-if="!receipts.available?.length"><td class="empty-state" colspan="5">暂无可领批次</td></tr>
        </tbody>
      </table>
      <h4 style="margin-top: 12px">待补报告（不可领）</h4>
      <table class="data-table">
        <thead>
          <tr><th>回执编号</th><th>采购批次号</th><th>饲料类型</th><th>到货kg</th><th>报告补传确认</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in receipts.waiting_report" :key="String(r.回执编号)">
            <td>{{ r.回执编号 }}</td><td>{{ r.采购批次号 }}</td><td>{{ r.饲料类型 }}</td>
            <td>{{ r.到货kg }}</td>
            <td>
              <input v-model="reportForms[String(r.采购批次号)]"
                     :data-testid="`report-input-${r.采购批次号}`"
                     placeholder="补传质检报告号" style="width: 160px" />
              <button class="link" type="button"
                      :data-testid="`report-confirm-${r.采购批次号}`"
                      @click="confirmOne(String(r.采购批次号))">
                库管点检并确认
              </button>
            </td>
          </tr>
          <tr v-if="!receipts.waiting_report?.length">
            <td class="empty-state" colspan="5">暂无待补报告批次</td>
          </tr>
        </tbody>
      </table>
    </article>

    <!-- 三、领料请求办理 -->
    <article class="stat-card" style="margin-bottom: 16px">
      <h3>三、手持终端领料申请与发料</h3>
      <form class="filter-bar" @submit.prevent="submitReq">
        <label class="filter-item">
          <span>请求令牌（幂等键）</span>
          <input v-model="reqForm.token" data-testid="req-token" placeholder="如 HH-A13-01" required />
        </label>
        <label class="filter-item">
          <span>采购批次号</span>
          <input v-model="reqForm.batch_no" data-testid="req-batch" required />
        </label>
        <label class="filter-item">
          <span>饲料类型</span>
          <input v-model="reqForm.feed_type" data-testid="req-feed" required />
        </label>
        <label class="filter-item">
          <span>申请重量(kg)</span>
          <input v-model.number="reqForm.qty" type="number" min="0" data-testid="req-qty" required />
        </label>
        <label class="filter-item">
          <span>班组</span>
          <input v-model="reqForm.team" data-testid="req-team" />
        </label>
        <button class="btn primary" type="submit" data-testid="req-submit">提交领料申请</button>
        <button class="btn" type="button" @click="submitReq">断线重发</button>
      </form>
      <form class="filter-bar" @submit.prevent="lookupReq">
        <label class="filter-item">
          <span>按令牌查询办理进度</span>
          <input v-model="lookupToken" data-testid="lookup-token" placeholder="能否续办 / 等谁核验 / 入扣量" />
        </label>
        <button class="btn" type="submit" data-testid="lookup-btn">查询</button>
      </form>
      <div v-if="lookup" data-testid="lookup-result" style="margin: 8px 0">
        <p>状态：{{ lookup.请求?.状态 }}｜能否续办：{{ lookup.能否续办 ? '是' : '否' }}
          ｜需等谁核验：{{ lookup.需等谁核验 || '—' }}｜最终入扣：{{ lookup.最终入扣kg }}kg</p>
        <p>办理结论：{{ lookup.办理结论 }}</p>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>领料单号</th><th>令牌</th><th>批次</th><th>班组</th><th>申请kg</th>
              <th>预留kg</th><th>实发kg</th><th>状态</th><th>待核验原因</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in requisitions" :key="String(r.领料单号)" :data-status="String(r.状态)">
              <td>{{ r.领料单号 }}</td><td>{{ r.请求令牌 }}</td><td>{{ r.采购批次号 }}</td>
              <td>{{ r.班组 }}</td><td>{{ r.申请kg }}</td><td>{{ r.预留kg }}</td>
              <td>{{ r.实发kg }}</td><td>{{ r.状态 }}</td><td>{{ r.待核验原因 || '—' }}</td>
              <td class="row-actions">
                <button v-if="r.状态 === '已预留'" class="link" type="button"
                        :data-testid="`issue-${r.请求令牌}`"
                        @click="issueOne(String(r.请求令牌))">实际发料</button>
                <button v-if="r.状态 === '待重新领料'" class="link" type="button"
                        :data-testid="`reapply-${r.请求令牌}`"
                        @click="reapplyOne(String(r.请求令牌))">回经办重新领料</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </article>

    <!-- 四、批次库存台账 -->
    <article class="stat-card">
      <h3>四、批次库存台账（按采购批次与报告号绑定）</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>采购批次号</th><th>饲料类型</th><th>报告号</th><th>回执状态</th>
            <th>入库kg</th><th>已预留kg</th><th>已发料kg</th><th>可领kg</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in ledger" :key="String(r.采购批次号)" :data-status="String(r.回执状态)">
            <td>{{ r.采购批次号 }}</td><td>{{ r.饲料类型 }}</td><td>{{ r.报告号 || '—' }}</td>
            <td>{{ r.回执状态 }}</td><td>{{ r.实际入库kg }}</td><td>{{ r.已预留kg }}</td>
            <td>{{ r.已发料kg }}</td><td>{{ r.可领kg }}</td>
          </tr>
          <tr v-if="!ledger.length"><td class="empty-state" colspan="8">暂无入库批次</td></tr>
        </tbody>
      </table>
    </article>

    <footer class="page-foot">
      <span>验收按采购批次号幂等；重复提交与断线重发均不重复入扣。</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import {
  acceptArrivals,
  confirmReport,
  issueMaterial,
  listReceipts,
  listRequisitions,
  queryRequisition,
  reapplyRequisition,
  stockLedger,
  submitRequisition,
  type ArrivalItem,
} from '@/api/feed-warehouse'

type LooseRow = Record<string, any>

const vehicle = ref('闽D-T001')
const arrivalRows = ref<ArrivalItem[]>([
  { batch_no: 'A12', feed_type: '沉性颗粒饲料', qty: 100, report_no: 'QC-A12-001', report_confirmed: true },
  { batch_no: 'A13', feed_type: '沉性颗粒饲料', qty: 100, report_no: '', report_confirmed: false },
])
const acceptResults = ref<LooseRow[]>([])
const receipts = ref<{ available: LooseRow[]; waiting_report: LooseRow[]; available_kg: number; waiting_kg: number }>({
  available: [], waiting_report: [], available_kg: 0, waiting_kg: 0,
})
const reportForms = reactive<Record<string, string>>({})
const requisitions = ref<LooseRow[]>([])
const ledger = ref<LooseRow[]>([])
const message = ref('')
const submitting = ref(false)
const lookupToken = ref('')
const lookup = ref<LooseRow | null>(null)
const reqForm = reactive({ token: '', batch_no: '', feed_type: '', qty: 0, team: '' })

function addArrivalRow() {
  arrivalRows.value.push({
    batch_no: '', feed_type: '', qty: 0, report_no: '', report_confirmed: true,
  })
}

function fail(text: string) {
  message.value = text
}

async function submitAccept() {
  message.value = ''
  if (!arrivalRows.value.length) {
    fail('请至少添加一条到货批次')
    return
  }
  submitting.value = true
  try {
    const result = await acceptArrivals(vehicle.value, arrivalRows.value)
    if (!result.ok || !result.data) {
      fail(result.message)
      return
    }
    acceptResults.value = result.data.结果 as LooseRow[]
    await reload()
  } catch (error) {
    fail(error instanceof Error ? error.message : '整车验收失败')
  } finally {
    submitting.value = false
  }
}

async function confirmOne(batchNo: string) {
  message.value = ''
  const reportNo = (reportForms[batchNo] || '').trim()
  if (!reportNo) {
    fail(`批次 ${batchNo} 需填写补传的质检报告号`)
    return
  }
  const result = await confirmReport(batchNo, reportNo)
  if (!result.ok) fail(result.message)
  await reload()
}

async function submitReq() {
  message.value = ''
  const result = await submitRequisition({ ...reqForm })
  if (!result.ok || !result.data) {
    fail(result.message)
    return
  }
  const data = result.data as LooseRow
  message.value = `领料请求：${data.请求.状态} —— ${data.办理结论}`
  await reload()
}

async function lookupReq() {
  message.value = ''
  if (!lookupToken.value) return
  try {
    lookup.value = await queryRequisition(lookupToken.value.trim())
    if (lookup.value.ok === false) fail(String(lookup.value.message))
  } catch (error) {
    fail(error instanceof Error ? error.message : '查询失败')
  }
}

async function issueOne(token: string) {
  const result = await issueMaterial(token)
  if (!result.ok) fail(result.message)
  await reload()
}

async function reapplyOne(token: string) {
  const result = await reapplyRequisition(token)
  if (!result.ok) fail(result.message)
  await reload()
}

async function reload() {
  message.value = ''
  try {
    const [receiptData, reqData, ledgerData] = await Promise.all([
      listReceipts(),
      listRequisitions(),
      stockLedger(),
    ])
    receipts.value = receiptData
    requisitions.value = reqData.items
    ledger.value = ledgerData.items
  } catch (error) {
    fail(error instanceof Error ? error.message : '仓储数据读取失败')
  }
}

onMounted(reload)
</script>
