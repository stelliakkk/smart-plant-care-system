<script setup>
// -*- coding: utf-8 -*-
/**
 * 实时总览页
 * ---------------------------------------------------------------------
 * 一眼看清: 环境数据 + 系统各环节通不通。
 * 没有硬件时点"模拟上报"就能让页面动起来, 方便调样式。
 */
import { computed, inject, onMounted, ref, watch } from 'vue'

import SensorCard from '@/components/SensorCard.vue'
import { fetchEcReference, resetEcReference, simulate } from '@/api/telemetry'
import { useDeviceStore } from '@/store/device'

const role = inject('accessRole')
const store = useDeviceStore()
const busy = ref(false)
const ecBusy = ref(false)
const ecReference = ref(null)
const ecMessage = ref('')
const canReference = computed(() => store.deviceOnline && d.value.data_source === 'device'
  && d.value.salinity_status === 'raw_only'
  && d.value.salinity_mv >= 50 && d.value.salinity_mv <= 3050
  && d.value.salinity_raw >= 32 && d.value.salinity_raw <= 4000)

async function loadReference() {
  try {
    const result = await fetchEcReference()
    ecReference.value = result.data
  } catch {
    ecReference.value = null
  }
}
onMounted(loadReference)

async function setReference() {
  ecBusy.value = true
  ecMessage.value = ''
  try {
    const result = await resetEcReference()
    ecReference.value = result.data
    ecMessage.value = '基准已保存，下一次设备采样起使用新基准；旧记录保持原值。'
    await store.refreshAll()
  } catch (error) {
    const detail = error.response?.data?.detail
    ecMessage.value = typeof detail === 'string' ? detail : '基准设置失败，请检查连接后重试'
  } finally {
    ecBusy.value = false
  }
}

// 没数据时给个空对象, 模板里就不用到处写 ?.
const d = computed(() => store.latest || {})
watch(() => d.value.ec_reference_id, loadReference)

const temperatureHint=computed(()=> {
  const states={ok:'DS18B20 GPIO8 实测温度',not_detected:'未识别/初始化失败；检查接线与4.7kΩ上拉，固件每10秒重试',read_error:'读取失败；检查供电、接触与探头，固件自动重试',unknown:'旧固件或历史记录未提供温度状态'}
  return states[d.value.temperature_status] || states.unknown
})
const salinityHint=computed(()=>({raw_only:'ADC采样有效；EC估算见上方，模拟输入不能据此确认探头是否接好',unavailable:'ADC初始化失败，请检查固件日志',read_error:'ADC读取失败，本次值为空',unknown:'旧固件或历史记录未上报原始值'})[d.value.salinity_status] || '状态未知')

const updatedAt = computed(() =>
  store.latest?.ts ? new Date(store.latest.ts).toLocaleString('zh-CN') : '暂无数据',
)

/** 手动塞一条假数据, 用来验证前后端链路是否通了 */
async function mockReport() {
  busy.value = true
  try {
    await simulate({
      device_id: store.health?.device_id || 'edge01',
      soil_moisture: +(30 + Math.random() * 25).toFixed(1),
      soil_ec: +(1 + Math.random()).toFixed(2),
      temperature: +(22 + Math.random() * 6).toFixed(1),
      light_lux: Math.round(Math.random() * 8000),
    })
    await store.refreshAll()
  } catch (e) {
    // 拦截器已经在控制台打过日志了
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <h1 class="page-title">实时总览</h1>
  <p class="page-desc">
    最新一组传感器读数 · 最后更新：{{ updatedAt }}
  </p>

  <div class="grid grid-cards" style="margin-bottom: 16px">
    <SensorCard
      icon="💧"
      label="土壤相对湿度"
      :value="d.soil_moisture"
      unit="%"
      :data-source="d.data_source"
      hint="探头干湿参考值映射；补水当前按定时运行"
    />
    <SensorCard
      icon="🧪"
      label="电导率估算值（未标定）"
      :value="d.ec_estimate"
      unit="mS/cm"
      :digits="2"
      :data-source="d.data_source"
      :hint="d.ec_estimate != null ? `Demo：参考采样 #${d.ec_reference_id} 人为设为1.0 mS/cm；仅看趋势，不用于自动施肥` : '等待有效真实采样；模拟/缺测/接近ADC边界时不生成估算值'"
    />
    <SensorCard
      icon="🌡️"
      label="探头温度"
      :value="d.temperature"
      unit="°C"
      :data-source="d.data_source"
      :hint="temperatureHint"
    />
    <SensorCard
      icon="☀️"
      label="光照强度"
      :value="d.light_lux"
      unit="lux"
      :digits="0"
      :data-source="d.data_source"
      hint="低于 100 lux 持续达到设定时间后补光"
    />
  </div>

  <div class="card" style="margin-bottom:16px">
    <h2 class="card-title">🧪 EC 演示参考</h2>
    <p class="hint" style="margin-bottom:12px">
      首次有效真实采样自动设为 1.0 mS/cm；此数值是人为假设，不能判断实际盐分是否正常。
      后续按电导相对变化估算。调整 R11、探头位置或更换土壤后，请重新设置参考。
      电压须在 50～3050 mV，ADC 原始值须在 32～4000；异常时保留原始读数，估算留空。
    </p>
    <p v-if="ecReference" class="hint" style="margin-bottom:12px">
      当前参考：#{{ ecReference.reading_id }} · {{ ecReference.voltage_mv }} mV ·
      {{ new Date(ecReference.created_at).toLocaleString('zh-CN') }}
    </p>
    <p v-else-if="d.ec_reference_id" class="hint">本条读数使用参考 #{{ d.ec_reference_id }}；刷新页面可查看当前参考详情。</p>
    <button :disabled="role !== 'operator' || ecBusy || !canReference" @click="setReference">
      {{ ecBusy ? '保存中...' : '将当前读数重新设为 1.0 mS/cm' }}
    </button>
    <p v-if="ecMessage" class="hint" role="status" style="margin-top:10px">{{ ecMessage }}</p>
  </div>

  <div class="grid grid-2" style="margin-bottom:16px">
    <SensorCard icon="📟" label="盐分探头 ADC 原始值" :value="d.salinity_raw" :digits="0" :data-source="d.data_source" :hint="salinityHint" />
    <SensorCard icon="⚡" label="盐分探头输出电压" :value="d.salinity_mv" unit="mV" :digits="0" :data-source="d.data_source" hint="电压不等于电导率；0也可能是短路/接线异常，需要结合实物检查" />
  </div>
  <div class="grid grid-2">
    <div class="card">
      <h2 class="card-title">🔌 链路状态</h2>
      <table>
        <tbody>
          <tr>
            <td>后端服务</td>
            <td>
              <i class="dot" :class="{ on: store.backendOnline }"></i>
              {{ store.backendOnline ? '正常' : '未连接' }}
            </td>
          </tr>
          <tr>
            <td>MQTT 通道</td>
            <td>
              <i class="dot" :class="{ on: store.mqttConnected }"></i>
              {{ store.mqttConnected ? '已连接 broker' : '未连接' }}
            </td>
          </tr>
          <tr>
            <td>边缘端设备</td>
            <td>
              <i class="dot" :class="{ on: store.deviceOnline }"></i>
              {{ store.deviceOnline ? '在线' : '离线' }}
              <span v-if="store.status?.rssi" class="hint">
                （信号 {{ store.status.rssi }} dBm）
              </span>
            </td>
          </tr>
          <tr>
            <td>实时推送</td>
            <td>
              <i class="dot" :class="{ on: store.wsConnected }"></i>
              {{ store.wsConnected ? '连接正常，数据当前每 3 秒轮询更新' : '连接未建立，数据当前每 3 秒轮询更新' }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="card">
      <h2 class="card-title">🛠️ 调试工具</h2>
      <p class="hint" style="margin-bottom: 12px">
        生成一组随机演示数据，数值旁会显示“模拟”角标。
        历史记录会保留来源；旧记录无法追溯时显示“来源未记录”。
      </p>
      <button class="primary" :disabled="role !== 'operator' || busy || !store.backendOnline" @click="mockReport">
        {{ busy ? '写入中...' : '模拟上报一条数据' }}
      </button>

      <p class="hint" style="margin-top: 14px">
        实物调试时请先停止模拟上报。持续模拟可在 backend 目录运行：<br />
        <span class="mono">python scripts\sim_device.py --interval 3</span>
      </p>
    </div>
  </div>
</template>
