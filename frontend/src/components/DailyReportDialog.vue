<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { previewDailyReport, sendDailyReport } from "../services/client";
import type { DailyReportPreview } from "../types/contract";

const props = defineProps<{ visible: boolean }>();
const emit = defineEmits<{ (e: "close"): void }>();

const dialog = ref<HTMLDialogElement | null>(null);
const preview = ref<DailyReportPreview | null>(null);
const loading = ref(false);
const sending = ref(false);
const message = ref("");
const error = ref(false);
let viewRequest = 0;

const report = computed(() => preview.value?.report);
const currency = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const coin = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const integer = new Intl.NumberFormat("zh-CN");
const clock = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

function formatTime(seconds: number) {
  return clock.format(seconds * 1000);
}

const dateLabel = computed(() => {
  const date = preview.value?.date ?? "";
  const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  return parts ? `${parts[1]} 年 ${parts[2]} 月 ${parts[3]} 日` : date;
});

const reportLead = computed(() => {
  if (!report.value) return "";
  const { server_online, server_total, today_alert_count, pending_todo_count } = report.value;
  const server = server_total ? `服务器 ${server_online}/${server_total} 在线` : "";
  const alerts = today_alert_count ? `今日告警 ${today_alert_count} 条` : "今日暂无告警";
  const todo = `业务待办 ${pending_todo_count} 项`;
  return [server, alerts, todo].filter(Boolean).join(" · ");
});

const deliveryStatus = computed(() => {
  if (message.value) return message.value;
  if (!preview.value) return "";
  if (preview.value.already_sent) return "当日已发送";
  return preview.value.webhook_count === 0 ? "暂无启用的通知渠道" : "";
});

async function loadPreview() {
  const request = ++viewRequest;
  preview.value = null;
  message.value = "";
  error.value = false;
  loading.value = true;
  try {
    const result = await previewDailyReport();
    if (request === viewRequest) preview.value = result;
  } catch {
    if (request !== viewRequest) return;
    message.value = "日报预览暂不可用，请重试。";
    error.value = true;
  } finally {
    if (request === viewRequest) loading.value = false;
  }
}

function syncVisibility(visible: boolean) {
  if (visible && dialog.value && !dialog.value.open) {
    dialog.value.showModal();
    void loadPreview();
  } else if (!visible) {
    viewRequest += 1;
    dialog.value?.close();
  }
}

onMounted(() => syncVisibility(props.visible));
watch(() => props.visible, syncVisibility, { flush: "post" });

function handleBackdropClick(event: MouseEvent) {
  const bounds = dialog.value?.getBoundingClientRect();
  if (bounds && (event.clientX < bounds.left || event.clientX > bounds.right ||
    event.clientY < bounds.top || event.clientY > bounds.bottom)) {
    emit("close");
  }
}

async function handleSend() {
  const report = preview.value;
  if (!report?.can_send || report.already_sent || sending.value || loading.value) return;
  const request = viewRequest;
  sending.value = true;
  message.value = "";
  error.value = false;
  try {
    const result = await sendDailyReport();
    if (request !== viewRequest) {
      if (props.visible) await loadPreview();
      return;
    }
    if (result.already_sent || result.ok) {
      preview.value = { ...report, can_send: false, already_sent: true };
    }
    message.value = result.message || (result.ok ? "日报已发送。" : "发送失败，请重试。");
    error.value = !result.ok && !result.already_sent;
  } catch {
    if (request !== viewRequest) return;
    message.value = "发送结果暂不可用，请先刷新预览确认。";
    error.value = true;
    preview.value = { ...report, can_send: false };
  } finally {
    sending.value = false;
  }
}
</script>

<template>
  <dialog
    ref="dialog"
    class="daily-report console-modal"
    aria-labelledby="daily-report-title"
    @cancel.prevent="emit('close')"
    @keydown.esc.stop.prevent="emit('close')"
    @click.self="handleBackdropClick"
  >
    <div class="report-bar">
      <span>{{ preview ? `${preview.webhook_count} 个通知渠道` : '业务监控' }}</span>
      <button class="report-button report-close" type="button" autofocus @click="emit('close')">
        关闭日报 <span aria-hidden="true">×</span>
      </button>
    </div>

    <header class="report-intro">
      <div>
        <p v-if="preview" class="report-date">
          <time :datetime="preview.date">{{ dateLabel }}</time>
          <span v-if="report">截至 {{ formatTime(report.generated_at) }} · 本机时间</span>
        </p>
        <h2 id="daily-report-title">经营日报</h2>
        <p v-if="reportLead" class="report-lead">{{ reportLead }}</p>
      </div>
      <div v-if="report" class="report-balance">
        <span>可提现人民币总计</span>
        <strong>{{ report.cny_withdrawable_total === null ? '—' : currency.format(report.cny_withdrawable_total) }}</strong>
      </div>
    </header>

    <p v-if="loading" class="report-placeholder" role="status">正在生成日报…</p>
    <template v-else-if="report">
      <dl class="report-ledger" aria-label="汇总指标">
        <div><dt>本月新增用户</dt><dd>{{ integer.format(report.month_new_users_total) }} 人</dd></div>
        <div><dt>金币/平台币</dt><dd>{{ coin.format(report.coin_balance_total) }}</dd></div>
        <div>
          <dt>代理业务正常</dt>
          <dd>{{ report.agency_ok }} / {{ report.agency_configured_total }}</dd>
          <dd v-if="report.agency_collected_ok !== undefined" class="report-secondary-count">
            代理采集成功 {{ report.agency_collected_ok }} / {{ report.agency_configured_total }}
          </dd>
        </div>
        <div><dt>站点探测正常</dt><dd>{{ report.website_ok }} / {{ report.website_total }}</dd></div>
      </dl>

      <div class="report-body">
        <section v-if="report.finance_rows?.length" class="report-finance" aria-labelledby="report-finance-title">
          <div class="report-section-head">
            <h3 id="report-finance-title">自营平台</h3><span>充值同期比较 · 北京时间</span>
          </div>
          <div class="finance-scroll">
            <table class="report-table finance-table">
              <thead>
                <tr>
                  <th scope="col">平台</th><th scope="col">网关余额</th><th scope="col">今日充值</th>
                  <th scope="col">本月充值</th><th scope="col">昨日同期充值</th><th scope="col">差额</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in report.finance_rows" :key="row.platform">
                  <th scope="row">{{ row.platform }}</th><td>{{ row.gateway_balance }}</td>
                  <td>{{ row.today_recharge }}<small v-if="row.today_sample !== '—'">{{ row.today_sample }}</small></td>
                  <td>{{ row.month_recharge }}</td>
                  <td>{{ row.yesterday_recharge }}<small v-if="row.yesterday_sample !== '—'">{{ row.yesterday_sample }}</small></td>
                  <td>{{ row.difference }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
        <section aria-labelledby="report-business-title">
          <div class="report-section-head"><h3 id="report-business-title">今日经营</h3></div>
          <table v-if="report.business_rows.length" class="report-table">
            <thead><tr><th scope="col">平台</th><th scope="col">指标</th><th scope="col">今日</th></tr></thead>
            <tbody>
              <tr v-for="row in report.business_rows" :key="`${row.platform}/${row.metric}`">
                <td>{{ row.platform }}</td><td>{{ row.metric }}</td><td>{{ row.value }}</td>
              </tr>
            </tbody>
          </table>
          <p v-else class="report-placeholder">暂无今日经营数据</p>
        </section>
        <section aria-labelledby="report-incidents-title">
          <div class="report-section-head">
            <h3 id="report-incidents-title">今日异常</h3><span>{{ report.today_alert_count }} 条告警</span>
          </div>
          <ol v-if="report.incidents.length" class="report-incidents" aria-label="异常时间线">
            <li v-for="(incident, index) in report.incidents" :key="`${incident.created_at}/${index}`">
              <time :datetime="new Date(incident.created_at * 1000).toISOString()">{{ formatTime(incident.created_at) }}</time>
              <div><strong>{{ incident.platform }}</strong><p>{{ incident.message }}</p></div>
            </li>
          </ol>
          <p v-else class="report-placeholder">暂无异常记录</p>
          <p class="report-todos">
            业务待办 {{ report.pending_todo_count }} · 到期 {{ report.expiring_soon_total }} · 回访 {{ report.need_visit_total }} · 凭证失效 {{ report.auth_expired_count }}
          </p>
        </section>
      </div>
      <details v-if="preview?.text" class="report-original">
        <summary>查看推送原文</summary>
        <pre class="report-text">{{ preview.text }}</pre>
      </details>
    </template>
    <pre v-else-if="preview" class="report-text report-legacy">{{ preview.text }}</pre>

    <footer class="report-bottom">
      <p class="report-delivery" :class="{ 'report-error': error }" :role="error ? 'alert' : 'status'">
        {{ deliveryStatus }}
      </p>
      <div class="report-actions">
        <button v-if="error" type="button" class="report-button" :disabled="loading || sending" @click="loadPreview">刷新预览</button>
        <button
          type="button"
          class="report-button report-send"
          :disabled="loading || sending || !preview?.can_send || preview.already_sent"
          @click="handleSend"
        >
          {{ sending ? '推送中…' : preview?.already_sent ? '当日已发送' : '立即推送' }}
        </button>
      </div>
    </footer>
  </dialog>
</template>

<style scoped>
.daily-report {
  --sheet-padding: clamp(19px, 4vw, 62px);
  --report-ink: var(--console-ink);
  --report-muted: var(--console-muted);
  --report-accent: var(--console-selection);
  --report-amber: var(--console-warning);
  --report-rule: var(--console-line);
  --report-rule-strong: var(--console-modal-border);
  position: fixed;
  inset: 28px 0 auto;
  margin: 0 auto;
  width: min(calc(100% - 24px), 1240px);
  max-width: none;
  max-height: calc(100dvh - 56px);
  padding: 0 var(--sheet-padding);
  overflow: auto;
  border-radius: 12px;
  scrollbar-width: thin;
  scrollbar-color: #385669 transparent;
  font-variant-numeric: tabular-nums;
}

.daily-report[open] { animation: report-enter 240ms cubic-bezier(0.22, 0.68, 0.3, 1) both; }
@keyframes report-enter {
  from { opacity: 0; transform: translateY(8px); }
  to { opacity: 1; transform: translateY(0); }
}
@media (prefers-reduced-motion: reduce) { .daily-report[open] { animation: none; } }

.report-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  min-height: 51px;
  gap: 12px;
  border-bottom: 1px solid var(--report-rule);
  color: var(--report-muted);
  font-size: 12px;
}
.report-button {
  padding: 8px 10px;
  font: inherit;
  font-size: 12px;
  border: 1px solid transparent;
  border-radius: 3px;
  background: transparent;
  color: var(--report-ink);
  cursor: pointer;
}
.report-button:hover:not(:disabled) { background: var(--console-selection-bg); }
.report-button:focus-visible, .report-original summary:focus-visible { outline: 2px solid var(--report-accent); outline-offset: 3px; }
.report-close { display: inline-flex; align-items: center; gap: 8px; color: var(--report-muted); }
.report-close span { font-size: 17px; line-height: 1; }
.report-intro {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(0, 0.85fr);
  align-items: end;
  gap: 16px 30px;
  padding: 24px 0;
}
.report-date { display: flex; gap: 7px 13px; flex-wrap: wrap; margin: 0; font-size: 12px; color: var(--report-muted); }
.report-date time { color: var(--report-ink); }
.report-intro h2 { margin: 6px 0 10px; font-size: clamp(34px, 5.6vw, 64px); letter-spacing: 0.015em; line-height: 1.04; }
.report-lead { margin: 0; font-size: 13px; color: var(--report-muted); }
.report-balance { display: grid; gap: 3px; justify-items: end; padding-bottom: 2px; }
.report-balance span { color: var(--report-muted); font-size: 12px; }
.report-balance strong {
  color: var(--console-revenue);
  font: 570 clamp(29px, 4.95vw, 63px)/1.06 "Segoe UI", system-ui, sans-serif;
  letter-spacing: -0.054em;
  overflow-wrap: anywhere;
}
.report-ledger {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  margin: 0;
  padding: 13px 0;
  border-top: 1px solid var(--report-rule-strong);
  border-bottom: 1px solid var(--report-rule);
}
.report-ledger > div { padding-left: 14px; min-width: 0; border-left: 1px solid var(--report-rule); }
.report-ledger > div:first-child { padding-left: 0; border-left: 0; }
.report-ledger dt { color: var(--report-muted); font-size: 11px; }
.report-ledger dd { margin: 1px 0 0; color: var(--report-ink); font-size: clamp(16px, 2.1vw, 25px); font-weight: 560; overflow-wrap: anywhere; }
.report-ledger .report-secondary-count { color: var(--report-muted); font-size: 11px; font-weight: 400; }
.report-body { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); gap: 22px 33px; padding: 22px 0 12px; }
.report-section-head { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 4px 10px; margin-bottom: 7px; }
.report-section-head h3 { margin: 0; font-size: 16px; font-weight: 620; }
.report-section-head span { font-size: 11px; color: var(--report-muted); }
.report-table { width: 100%; border-collapse: collapse; text-align: left; }
.report-table :is(th, td) { padding: 9px 6px 9px 0; border-bottom: 1px solid var(--report-rule); overflow-wrap: anywhere; }
.report-table th { font-size: 11px; font-weight: 450; color: var(--report-muted); }
.report-table td { font-size: 13px; color: var(--report-ink); }
.report-table td:nth-child(2) { color: var(--report-muted); }
.report-table :is(th, td):last-child { padding-right: 0; text-align: right; }
.report-table td:last-child { color: var(--report-ink); font-weight: 570; }
.report-finance { grid-column: 1 / -1; min-width: 0; }
.finance-scroll { overflow-x: auto; }
.finance-table { min-width: 440px; font-variant-numeric: tabular-nums; }
.finance-table th[scope="row"] { color: var(--report-ink); font-weight: 650; }
.finance-table small { display: block; white-space: nowrap; color: var(--report-muted); font-size: 11px; }
.report-incidents { margin: 0; padding: 0; list-style: none; }
.report-incidents li { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 13px; min-height: 52px; align-items: start; padding: 8px 0; }
.report-incidents li + li { border-top: 1px solid var(--report-rule); }
.report-incidents time { color: var(--report-amber); font-size: 12px; letter-spacing: 0.02em; }
.report-incidents strong { font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.report-incidents p { margin: 2px 0 0; color: var(--report-muted); font-size: 11px; overflow-wrap: anywhere; }
.report-todos { margin: 9px 0 0; padding: 9px 0 0; border-top: 1px solid var(--report-rule); color: var(--report-muted); font-size: 12px; }
.report-placeholder { margin: 0; padding: 10px 0; color: var(--report-muted); font-size: 13px; }
.report-original { margin: 0 0 14px; font-size: 11px; color: var(--report-muted); }
.report-original summary { width: fit-content; cursor: pointer; }
.report-text { margin: 7px 0 0; padding: 8px 0; border-top: 1px solid var(--report-rule); font: inherit; line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere; }
.report-legacy { margin: 0 0 20px; font-size: 13px; }
.report-bottom {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 14px;
  min-height: 60px;
  padding: 9px 0;
  border-top: 1px solid var(--report-rule-strong);
}
.report-delivery { margin: 0; color: var(--report-muted); font-size: 12px; }
.report-error { color: var(--report-amber); }
.report-actions { display: flex; align-items: center; justify-content: flex-end; gap: 5px; margin-left: auto; }
.report-send { min-width: 96px; padding: 9px 13px; border-color: var(--report-accent); }
.report-button:disabled { opacity: 0.65; cursor: default; }

@media (max-width: 560px) {
  .daily-report { inset: 12px 0 auto; max-height: calc(100dvh - 24px); }
  .report-intro { grid-template-columns: 1fr; padding: 17px 0 18px; gap: 14px; }
  .report-balance { justify-items: start; }
  .report-ledger { grid-template-columns: 1fr 1fr; row-gap: 9px; }
  .report-ledger > div:nth-child(3) { border-left: 0; padding-left: 0; }
  .report-body { grid-template-columns: 1fr; gap: 17px; padding: 17px 0 12px; }
}
</style>
