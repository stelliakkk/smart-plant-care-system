<script setup>
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useDeviceStore } from '@/store/device'
import { fetchControlLog, stopAllOutputs, fetchAutomation, setAutomation, saveLightDelays, savePumpSchedule, saveDuty, setPumpMode, resetAiCounts, resetPumpCooldown, resetSprayCooldown } from '@/api/device'
const store = useDeviceStore()
const role = inject('accessRole')
const actuators = [
  {key:'pump',name:'补水泵',icon:'💧',preset:3000,max:30000},
  {key:'fertilizer',name:'施肥泵',icon:'🧪',preset:2000,max:30000},
  {key:'spray',name:'农药泵',icon:'🌫️',preset:1500,max:30000},
  {key:'grow_light',name:'补光灯',icon:'💡',preset:5000,max:600000},
]
const durations=ref(Object.fromEntries(actuators.map(a=>[a.key,a.preset])))
const dutyForms=ref(Object.fromEntries(actuators.map(a=>[a.key,{value:a.key==='grow_light'?100:50,dirty:false}])))
watch(() => store.status?.duty_settings, values => {
  if(!values)return
  for(const a of actuators) {
    const form=dutyForms.value[a.key],value=values[a.key]
    if(!Number.isInteger(value))continue
    if(!form.dirty || form.value===value) {form.value=value;form.dirty=false}
  }
}, {immediate:true})
const busy=ref('')
const stopping = ref(false)
const message=ref('')
const records=ref([])
async function applyDuty(a) {
  const value=dutyForms.value[a.key].value
  if(!Number.isInteger(value) || value<1 || value>100) {message.value='占空比请输入1～100的整数；停止请使用关闭按钮';return}
  busy.value=a.key+'-duty'
  try {
    const res=await saveDuty(a.key,value)
    message.value=res.sent?'占空比已发送，等待S3回执；请核对板端设置。该路自动已暂停，运行计时不变。':res.reason
    await refresh()
  } catch(e) {message.value=typeof e.response?.data?.detail==='string'?e.response.data.detail:'设置失败，请检查连接和输入范围'}
  finally {busy.value=''}
}
const automation=ref({events:[]})
const canResetSprayCooldown = computed(() =>
  automation.value.cooldown_remaining_sec > 0 && store.deviceOnline &&
  store.status?.actuators?.spray === false &&
  !['pending', 'running'].includes(automation.value.spray_command_status?.result))

async function resetAutomationState(actuator) {
  busy.value = actuator ? `${actuator}-cooldown-reset` : 'ai-counts-reset'
  try {
    if (actuator === 'spray') {
      automation.value = await resetSprayCooldown()
      message.value = '喷洒冷却已清除，等待新照片'
    } else if (actuator) {
      automation.value = await resetPumpCooldown(actuator)
      const pumpName = actuator === 'pump' ? '补水泵' : '施肥泵'
      message.value = `${pumpName}的 AI 冷却已清除，等待新照片`
    } else {
      automation.value = await resetAiCounts()
      message.value = '三路泵的 AI 判定次数已清零，等待新照片'
    }
    await refresh()
  } catch (e) {
    message.value = e.response?.data?.detail || '清除失败，请检查后端'
  } finally {
    busy.value = ''
  }
}

const pumpForms=ref({pump:{interval:'',seconds:'',loaded:false},fertilizer:{interval:'',seconds:'',loaded:false}})
async function saveSchedule(name) {
  const form=pumpForms.value[name]
  const ms=Math.round(Number(form.seconds)*1000)
  if(!Number.isInteger(form.interval) || form.interval<60 || form.interval>604800 || !Number.isFinite(Number(form.seconds)) || ms<1 || ms>30000) {
    message.value='间隔请输入60～604800的整数秒；运行时长请输入0.001～30秒';return
  }
  busy.value=name+'-schedule'
  try {automation.value=await savePumpSchedule(name,form.interval,ms);message.value='参数已保存，选择「定时」后开始计时';await refresh()}
  catch(e) {message.value=e.response?.data?.detail || '保存失败，请检查后端'}
  finally {busy.value=''}
}
function pumpMode(name) { return automation.value.pump_modes?.[name] || 'off' }
const pumpModes = [{key: 'off', label: '关闭'}, {key: 'timed', label: '定时'}, {key: 'ai', label: 'AI 自动'}]
const hybridMode = {key: 'hybrid', label: '定时＋AI 追加'}
function pumpConfigured(name) {const p=automation.value.pump_schedules?.[name];return p?.interval_sec>=60 && p?.duration_ms>0}
function pumpCooldown(name) {
  const until = automation.value.pump_schedules?.[name]?.ai_cooldown_until
  return until && new Date(until) > new Date() ? new Date(until).toLocaleString() : ''
}
function canResetPumpCooldown(name) {
  return Boolean(pumpCooldown(name)) && store.deviceOnline && store.status?.actuators?.[name] === false &&
    !['pending', 'running'].includes(automation.value.pump_schedules?.[name]?.last_command_status?.result)
}
async function changePumpMode(name, mode) {
  busy.value = name + '-mode'
  try {
    automation.value = await setPumpMode(name, mode)
    message.value = '模式已保存，等待 S3 同步'
    await refresh()
  } catch (e) {
    message.value = e.response?.data?.detail || '泵模式修改失败，请检查后端'
  } finally {
    busy.value = ''
  }
}

async function changeMode(actuator, enabled) {
  busy.value=actuator+"-mode"
  try { automation.value=await setAutomation(actuator, enabled);message.value="模式已保存，等待设备同步";await refresh() }
  catch(e) {message.value=e.response?.data?.detail || "模式修改失败，请检查后端"}
  finally {busy.value=""}
}
const labels={pending:'等待板子确认',running:'输出已开启',done:'已完成',rejected:'板子拒绝',failed:'执行失败',timeout:'回执超时，状态未知'}
const lowSeconds = ref(null), highSeconds = ref(null), editing = ref(false)
watch(() => store.status?.light_delays, value => {
  if (!editing.value && value) {
    lowSeconds.value = value.low_sec
    highSeconds.value = value.high_sec
  }
}, { immediate: true })
const delayMessage = ref('')
async function saveDelays() {
  busy.value = 'light-delays'
  try {
    const res = await saveLightDelays(lowSeconds.value, highSeconds.value)
    delayMessage.value = res.sent ? '已发送，请核对下方板端生效值或查看操作记录。' : res.reason
    if (res.sent) editing.value = false
  } catch { delayMessage.value = '保存失败，请检查连接和输入范围。' }
  finally { busy.value = '' }
}
const reasons={duty_saved:'占空比已保存，自动已暂停',duty_save_failed:'占空比保存失败',duty_apply_failed:'占空比应用失败，已请求关闭',output_stop_pending:'输出正在停止，请稍后重试',light_delays_saved:'补光延时已保存',light_delays_failed:'补光延时保存失败',duration_elapsed:'运行到时，已关闭',stopped_by_command:'收到关闭指令',output_on:'输出设置成功',output_off:'输出关闭成功',mqtt_disconnected:'网络断开，已请求关闭',actuator_busy:'该输出正在运行，请先关闭',invalid_duration:'运行时长不合法',command_expired:'指令已过期',dedupe_capacity:'指令处理繁忙，请稍后重试',output_start_failed:'设置输出失败',output_stop_failed:'关闭输出失败',pump_interlock:'另一泵正在运行，两泵互斥',auto_enabled:'自动模式已启用',auto_paused:'自动模式已暂停',mode_save_failed:'模式保存失败',auto_not_allowed:'自动模式或时长不允许'}
let timer
let fetching=false
let disposed=false
async function refresh() {
  if(fetching) return
  fetching=true
  try {
    const policy=await fetchAutomation()
    if(!disposed) {
      automation.value=policy
      for(const name of ['pump','fertilizer']) {
        const form=pumpForms.value[name],schedule=policy.pump_schedules?.[name]
        if(!form.loaded && schedule) {form.interval=schedule.interval_sec || '';form.seconds=schedule.duration_ms?schedule.duration_ms/1000:'';form.loaded=true}
      }
    }
    const res=await fetchControlLog()
    if(!disposed) records.value=res.items
  } catch { if(!disposed) message.value='操作记录加载失败，请检查后端' }
  finally {fetching=false}
}
async function fire(a,action) {
  const duration=action==='on'?durations.value[a.key]:0
  if(!Number.isInteger(duration)||duration<0||duration>a.max||(action==='on'&&a.key!=='grow_light'&&duration===0)) {
    message.value=a.key==='grow_light'?'补光灯时长必须为 0～600000 的整数':'泵时长必须为 1～30000 的整数';return
  }
  busy.value=a.key+'-'+action
  try {
    const res=await store.control(a.key,action,duration)
    message.value=res.sent?'已发送，等待 S3 回执，请查看操作记录':(res.reason||'指令未发出')
    await refresh()
  } catch(e) {message.value=e.response?.data?.detail||'请求失败，请检查后端'}
  finally {busy.value=''}
}
async function stopAll() {
  if (stopping.value) return
  stopping.value = true
  try {
    const res=await stopAllOutputs()
    message.value=res.sent?'四路关闭指令已发送，等待板子确认':'部分或全部关闭指令未发出，请检查设备连接'
    await refresh()
  } catch {message.value='关闭请求失败，请检查设备连接'}
  finally {stopping.value=false}
}
function outputState(a) {
  if(!store.deviceOnline) return '输出未知'
  const state=store.status?.actuators?.[a.key]
  return state===true?'已开启':state===false?'已关闭':'输出未知'
}
const deviceNotice = computed(() => {
  // App.vue already supplies the backend outage banner for every route.
  if (!store.backendOnline) return ''
  if (!store.deviceOnline) return 'S3 离线，输出状态未知。保存的自动策略将在设备恢复后同步。'
  if (!store.mqttConnected) return 'MQTT 未连接，设备指令暂时无法下发。'
  if (!store.status?.control_ready) return '当前 S3 固件尚未启用网页控制。'
  if (!store.status?.pwm_ready || automation.value.automation_ready === false || automation.value.timed_pumps_ready === false) {
    return '当前 S3 尚未确认完整控制能力，部分设置暂不可用。'
  }
  return ''
})
function automaticLabel(key) {
  if (key === 'pump' || key === 'fertilizer') {
    return [...pumpModes, hybridMode].find(mode => mode.key === pumpMode(key))?.label ?? '关闭'
  }
  if (key === 'spray') return automation.value.spray_auto ? 'AI 自动' : '关闭'
  return automation.value.light_auto ? '光照自动' : '关闭'
}
onMounted(async()=>{await refresh();if(!disposed)timer=setInterval(refresh,2000)})
onBeforeUnmount(()=>{disposed=true;clearInterval(timer)})
</script>

<template>
  <div class="control-page">
    <header class="page-heading">
      <div>
        <h1 class="page-title">手动与自动控制</h1>
        <p class="hint">S3 · {{ store.health?.device_id || 'edge01' }} · {{ store.deviceOnline ? '在线' : '离线' }}</p>
      </div>
      <div class="controls">
        <button v-if="role === 'operator'" type="button" :disabled="stopping || !!busy || !store.backendOnline" @click="resetAutomationState()">
          {{ busy === 'ai-counts-reset' ? '正在清零…' : '清零 AI 判定次数' }}
        </button>
        <button type="button" class="stop-all" :disabled="role !== 'operator' || stopping" @click="stopAll">
          {{ stopping ? '正在提交关闭指令…' : '关闭全部输出' }}
        </button>
      </div>
    </header>
    <p v-if="deviceNotice" class="alert device-notice" role="status">{{ deviceNotice }}</p>
    <p v-if="message" role="status" class="action-status">{{ message }}</p>

    <div class="grid device-grid">
      <article v-for="a in actuators" :key="a.key" class="card device-card" :aria-labelledby="`device-${a.key}`">
        <header class="device-heading">
          <h2 :id="`device-${a.key}`" class="card-title"><span aria-hidden="true">{{ a.icon }}</span>{{ a.name }}</h2>
          <span class="output-state" :class="{ active: outputState(a) === '已开启' }">{{ outputState(a) }}</span>
        </header>
        <p class="mode-line">自动策略 <strong>{{ automaticLabel(a.key) }}</strong><span v-if="a.key==='fertilizer'"> · 清水演示</span></p>
        <div class="manual-block" role="group" :aria-label="`${a.name}手动操作`">
          <div class="controls manual-controls">
            <button class="primary" :disabled="role !== 'operator' || stopping || busy!=='' || !store.deviceOnline || !store.mqttConnected || !store.status?.control_ready" @click="fire(a,'on')">开启</button>
            <button :disabled="role !== 'operator' || stopping || busy!=='' || !store.backendOnline" @click="fire(a,'off')">关闭</button>
            <label>时长 <input v-model.number="durations[a.key]" type="number" :min="a.key==='grow_light'?0:1" :max="a.max" step="500" /> ms</label>
          </div>
          <p class="hint">{{ a.key==='grow_light' ? '0 ms 为持续开启。手动操作会暂停自动。' : '单次最多 30 秒。手动操作会暂停自动。' }}</p>
        </div>
        <details class="device-section">
          <summary>自动策略</summary>
          <div class="detail-content" v-if="a.key==='pump' || a.key==='fertilizer'">
            <div class="controls" role="group" :aria-label="`${a.name}模式`">
              <button v-for="mode in (a.key==='pump' ? [...pumpModes, hybridMode] : pumpModes)" :key="mode.key" :class="{primary:pumpMode(a.key)===mode.key}"
                :aria-pressed="pumpMode(a.key)===mode.key"
                :disabled="role !== 'operator' || stopping || busy!=='' || !store.backendOnline || pumpMode(a.key)===mode.key || (mode.key==='timed' && !pumpConfigured(a.key))"
                @click="changePumpMode(a.key,mode.key)">{{ mode.label }}</button>
            </div>
            <p>板端自动：{{ !automation.timed_pumps_ready?'未确认':automation.board_modes?.[a.key]?'已启用':'已关闭' }}</p>
            <template v-if="pumpMode(a.key)==='hybrid'">
              <p>每 24 小时基础补水 {{ (automation.hybrid_base_duration_ms || 3000)/1000 }} 秒。到时关闭后等待 30 分钟，再用新照片判断。</p>
              <p>下次基础补水：{{ automation.pump_schedules?.pump?.next_run ? new Date(automation.pump_schedules.pump.next_run).toLocaleString() : '未安排' }}</p>
              <p v-if="automation.pump_schedules?.pump?.hybrid_observe_after">
                可计入的拍摄时间从 {{ new Date(automation.pump_schedules.pump.hybrid_observe_after).toLocaleString() }} 开始。
              </p>
              <p>连续缺水 {{ automation.pump_schedules?.pump?.ai_count ?? 0 }}/2 · 追加 3 秒，每 24 小时最多一次。</p>
              <p v-if="automation.pump_schedules?.pump?.hybrid_add_until && new Date(automation.pump_schedules.pump.hybrid_add_until) > new Date()">
                追加额度恢复：{{ new Date(automation.pump_schedules.pump.hybrid_add_until).toLocaleString() }}
              </p>
            </template>
            <template v-else-if="pumpMode(a.key)==='ai'">
              <p>连续判定{{ a.key==='pump'?'缺水':'缺素' }} {{ automation.pump_schedules?.[a.key]?.ai_count ?? 0 }}/2 · 每次运行 {{ (automation.ai_pump_duration_ms || 3000)/1000 }} 秒</p>
              <p class="hint">手动与定时抓拍均参与判定。两路同时命中时先补水，施肥等新照片重新累计。</p>
            </template>
            <template v-else>
              <div class="controls">
                <label>定时间隔 <input v-model.number="pumpForms[a.key].interval" type="number" min="60" max="604800" step="60" /> 秒</label>
                <label>运行 <input v-model.number="pumpForms[a.key].seconds" type="number" min="0.001" max="30" step="0.1" /> 秒</label>
                <button :disabled="role !== 'operator' || stopping || busy!=='' || !store.backendOnline" @click="saveSchedule(a.key)">保存定时参数并关闭</button>
              </div>
              <p v-if="pumpMode(a.key)==='timed'">下次执行：{{ automation.pump_schedules?.[a.key]?.next_run?new Date(automation.pump_schedules[a.key].next_run).toLocaleString():'未安排' }}</p>
              <p v-if="a.key==='pump'" class="hint">混合模式只沿用已保存的运行时长，未设置时基础补水 3 秒。</p>
            </template>
            <div v-if="pumpMode(a.key) === 'ai' || pumpCooldown(a.key)" class="controls">
              <p>AI 冷却：{{ pumpCooldown(a.key) ? `至 ${pumpCooldown(a.key)}` : '无冷却' }}</p>
              <button v-if="role === 'operator'" type="button" :disabled="stopping || !!busy || !canResetPumpCooldown(a.key)" @click="resetAutomationState(a.key)">
                {{ busy === `${a.key}-cooldown-reset` ? '正在清除…' : a.key === 'pump' ? '清除补水冷却' : '清除施肥冷却' }}
              </button>
            </div>
            <p>{{ automation.pump_schedules?.[a.key]?.last_reason }}</p>
            <p v-if="automation.pump_schedules?.[a.key]?.last_command_status">最近回执：{{ labels[automation.pump_schedules[a.key].last_command_status.result] || automation.pump_schedules[a.key].last_command_status.result }}</p>
          </div>
          <div v-else class="detail-content">
            <div class="controls">
              <span>板端自动：{{ !automation.automation_ready ? '未确认' : automation.board_modes?.[a.key] ? '已启用' : '已关闭' }}</span>
              <button type="button" :disabled="role !== 'operator' || stopping || busy!=='' || !store.backendOnline" @click="changeMode(a.key,true)">恢复自动</button>
              <button type="button" :disabled="role !== 'operator' || stopping || busy!=='' || !store.backendOnline" @click="changeMode(a.key,false)">暂停自动</button>
            </div>
            <template v-if="a.key==='grow_light'">
              <p>光照 {{ automation.light_lux ?? '—' }} lux。低于 100 lux 持续开灯延时后开启，高于 300 lux 持续关灯延时后关闭。</p>
              <form class="controls" @submit.prevent="saveDelays">
                <label>开灯延时（秒） <input v-model.number="lowSeconds" @input="editing=true" required type="number" min="1" max="3600" step="1"></label>
                <label>关灯延时（秒） <input v-model.number="highSeconds" @input="editing=true" required type="number" min="1" max="3600" step="1"></label>
                <button :disabled="role !== 'operator' || busy || stopping || !store.deviceOnline || !store.status?.light_delays">保存补光延时</button>
              </form>
              <p v-if="store.deviceOnline && store.status?.light_delays">板端生效值：开灯 {{ store.status.light_delays.low_sec }} 秒，关灯 {{ store.status.light_delays.high_sec }} 秒。</p>
              <p v-else class="hint">默认开灯延时 10 秒，关灯延时 30 秒。</p>
              <p v-if="delayMessage" role="status">{{ delayMessage }}</p>
              <p>补光判断：{{ !automation.light_auto ? '自动暂停' : automation.light_fault || automation.light_lux == null ? '等待有效光照' : automation.light_lux < 100 ? '低光照，按开灯延时判断' : automation.light_lux > 300 ? '高光照，按关灯延时判断' : '光照处于保持区间' }}</p>
              <p v-if="automation.light_fault" class="alert">{{ automation.light_fault }}</p>
            </template>
            <template v-else>
              <p>虫害连续检测：{{ automation.count || 0 }}/2 · 自动喷洒 2 秒</p>
              <p>冷却：{{ automation.cooldown_remaining_sec>0?Math.ceil(automation.cooldown_remaining_sec/60)+' 分钟剩余':'无冷却' }} <span v-if="automation.cooldown_remaining_sec>0">（截止 {{ new Date(automation.cooldown_until).toLocaleString() }}）</span></p>
              <p>{{ automation.last_reason }}</p>
              <p v-if="automation.spray_command_status">最近喷洒回执：{{ labels[automation.spray_command_status.result] || automation.spray_command_status.result }}</p>
              <div v-if="role === 'operator'" class="controls">
                <button type="button" :disabled="stopping || !!busy || !canResetSprayCooldown" @click="resetAutomationState('spray')">
                  {{ busy === 'spray-cooldown-reset' ? '正在清除…' : '清除喷洒冷却' }}
                </button>
              </div>
              <p class="hint">手动喷洒也开始冷却。冷却期间继续拍照分析，农药泵关闭且指令处理完毕后可手动清除冷却。</p>
            </template>
          </div>
        </details>
        <details class="device-section">
          <summary>PWM 设置</summary>
          <div class="detail-content">
            <p v-if="store.deviceOnline && store.status?.pwm_ready">
              板端设置：{{ store.status.duty_settings[a.key] }}% · 当前输出：{{ store.status.duty_outputs[a.key] }}%
            </p>
            <div class="controls">
              <label :for="`duty-${a.key}`">{{ a.key==='grow_light'?'亮度占空比':'泵占空比' }}</label>
              <input class="duty-range" :id="`duty-${a.key}`" v-model.number="dutyForms[a.key].value" type="range" min="1" max="100" step="1"
                :disabled="role !== 'operator' || !store.status?.pwm_ready || busy!=='' || stopping"
                @input="dutyForms[a.key].dirty=true" />
              <input v-model.number="dutyForms[a.key].value" :aria-label="`${a.name}占空比百分数`" type="number" min="1" max="100" step="1"
                :disabled="role !== 'operator' || !store.status?.pwm_ready || busy!=='' || stopping"
                @input="dutyForms[a.key].dirty=true" /> %
              <button :disabled="role !== 'operator' || stopping || busy!=='' || !store.deviceOnline || !store.mqttConnected || !store.status?.pwm_ready" @click="applyDuty(a)">应用占空比并暂停自动</button>
            </div>
            <p class="hint">设置不会启动已关闭的输出；运行中立即应用，原定停止时间不变。设置保存在S3，恢复自动后沿用。停止请点击关闭。</p>
            <p v-if="a.key!=='grow_light'" class="hint">占空比不等于流量百分比；低占空比可能无法启动，需实测最低稳定值。</p>

          </div>
        </details>
      </article>
    </div>
    <div class="record-stack">
      <details class="card record-panel">
        <summary>自动判断记录</summary>
        <div class="log-scroll"><table><thead><tr><th>时间</th><th>判断 / 未执行原因</th><th>照片</th></tr></thead><tbody>
        <tr v-for="(event,i) in automation.events" :key="i"><td>{{ new Date(event.ts).toLocaleString() }}</td><td>{{ event.reason }}</td><td><RouterLink v-if="event.record_id" :to="{path:'/vision',query:{record:event.record_id}}">记录 #{{ event.record_id }}</RouterLink></td></tr>
        </tbody></table></div>
      </details>
      <details class="card record-panel">
        <summary>操作记录</summary>
        <p class="hint">“已发送”只表示提交到 MQTT；结果由 S3 回执确认。输出状态来自驱动设置，尚未测量水泵流量或灯具亮度。断开 MQTT 后关闭泵和手动灯光；自动补光仍按本地传感器运行。</p>
        <div class="log-scroll">
          <table><thead><tr><th>时间</th><th>设备输出</th><th>操作</th><th>结果</th><th>说明</th></tr></thead>
            <tbody><tr v-for="row in records" :key="row.command_id">
              <td>{{ new Date(row.ts).toLocaleString() }}</td>
              <td>{{ actuators.find(a=>a.key===row.actuator)?.name || row.actuator }}</td>
              <td>{{ row.action==='on'?`开启 ${row.duration_ms} ms${row.duty_percent!=null?' / '+row.duty_percent+'%':''}`:row.action==='set_duty'?`设置占空比 ${row.duty_percent}%`:row.action==='auto_on'?'恢复自动':row.action==='auto_off'?'暂停自动':row.action==='light_delays'?'设置补光延时':'关闭' }}</td>
              <td>{{ row.result==='done' ? (reasons[row.reason] || '已完成') : (labels[row.result] || row.result) }}</td>
              <td>{{ reasons[row.reason] || row.reason }}</td>
            </tr></tbody>
          </table>
          <p v-if="!records.length" class="hint">暂无操作记录</p>
        </div>
      </details>

    </div>
  </div>
</template>

<style scoped>
.control-page { display: grid; gap: 14px; }
.page-heading, .device-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}
.page-heading .page-title, .device-heading .card-title { margin: 0; }
.stop-all { color: #9f3026; border-color: #efc7c0; }
.stop-all:hover:not(:disabled) { background: #fff3f0; border-color: #d89b91; }
.device-notice, .action-status { margin: 0; }
.action-status {
  padding: 8px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--card);
}
.device-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; }
.device-card { display: grid; min-width: 0; gap: 9px; padding: 15px 17px; }
.device-heading .card-title { font-size: 16px; }
.output-state {
  border-radius: 6px;
  padding: 3px 8px;
  background: #f0f3f2;
  color: #485b51;
  font-size: 12px;
}
.output-state.active { background: #e5f4e9; color: var(--primary-dark); }
.mode-line { color: var(--muted); margin: 0; }
.mode-line strong { margin-inline-start: 6px; color: var(--text); font-weight: 600; }
.manual-block { display: grid; gap: 5px; padding: 2px 0 4px; }
.controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.controls label { display: flex; align-items: center; gap: 6px; min-width: 0; }
.controls input { max-width: 100%; }
.controls .duty-range { padding-inline: 0; }
.device-section { border-top: 1px solid var(--border); }
.device-section summary, .record-panel summary { cursor: pointer; font-weight: 600; }
.device-section summary { padding: 7px 0 2px; color: var(--primary-dark); }
.detail-content { display: grid; gap: 8px; padding: 10px 0 3px; }
.detail-content p { margin: 0; }
.record-stack { display: grid; gap: 10px; min-width: 0; }
.record-stack .record-panel { margin: 0; min-width: 0; padding-block: 12px; }
.record-panel[open] summary { margin-bottom: 8px; }
.log-scroll { overflow-x: auto; }
@media (max-width: 740px) {
  .device-grid { grid-template-columns: 1fr; }
  .device-card { padding-inline: 13px; }
}
</style>
