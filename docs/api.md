# 当前HTTP接口

后端开发地址http://127.0.0.1:8000，Swagger /docs。前端localhost:5173经Vite代理/api和/images。设备在线与相机在线分别判定。

## 登录与权限

网页以 `POST /api/session` 提交 JSON 字段 `token`，成功后获得八小时 HttpOnly、SameSite=Strict 会话。浏览器写请求（含登录、退出）携带 `X-Plant-Request: 1`。当前身份与退出对应 `GET /api/session` 与 `DELETE /api/session`。脚本客户端可直接携带 `Authorization: Bearer <访问密钥>`。viewer 只读，operator 可提交操作。API、照片、接口文档和 WebSocket 均验证身份。

历史遥测的 limit 取值 1～1000。下一页传入上一页返回的 next_cursor 作为 before_id，每页按采集时间正序返回。

## 设备与自动控制

| 方法/路径 | 内容 |
|---|---|
| GET /api/health | 后端、MQTT、AI配置状态 |
| GET /api/device/status | S3在线、boot_id、control_ready、四路actuators、automation_ready、timed_pumps_ready、automation、light_lux/light_fault |
| POST /api/device/command | 手动on/off；actuator四选一、duration_ms整数、source=manual；返回sent和command_id，不等于实际执行 |
| POST /api/device/duty | operator设置四路开启时占空比：{actuator, duty_percent:1～100整数}；暂停该路自动，NVS保存，运行中立即应用且停止时间不变；关闭状态只保存，不启动负载 |
| GET /api/device/control-log?limit=30 | 最近指令与running/done/rejected/failed/timeout状态 |
| POST /api/device/emergency-stop | 暂停四路自动并分别下发off；离线无法保证指令送达 |
| GET /api/device/automation | 四路模式、板端确认、两路定时参数/下次时间/回执、光照、虫害计数、48小时冷却和事件 |
| POST /api/device/automation/reset-counts | operator 清零补水、施肥及喷洒的 AI 连续次数 |
| POST /api/device/automation/reset-spray-cooldown | operator 清除喷洒冷却及虫害次数；无法确认泵已关闭或喷洒指令未完成时返回 409 |
| POST /api/device/automation/reset-pump-cooldown/{actuator} | operator 清除对应泵的 AI 冷却与次数，actuator 为 pump 或 fertilizer；无法确认该泵已关闭或指令未完成时返回 409 |
| POST /api/device/automation | {actuator:pump|fertilizer|spray|grow_light, enabled:boolean}；未配置定时参数时启用400 |
| POST /api/device/pump-schedule | {actuator:pump|fertilizer, interval_sec:60..604800, duration_ms:1..30000}，必须整数；保存后暂停 |

示例：保存清水演示补水间隔（示例数字不是实际植物养护建议）：

```json
{"actuator":"pump","interval_sec":600,"duration_ms":1000}
```

随后POST /api/device/automation {"actuator":"pump","enabled":true}，从恢复时刻重新等待600秒。关闭/保存/手动控制不修改另一泵配置；修改参数不会隐式启用。

PWM设置返回sent/command_id，只代表发送；确认需看操作记录done/duty_saved及板端心跳。GET /api/device/status新增pwm_ready、duty_settings和duty_outputs，后两项均为四路整数百分比：设置1～100，当前输出0～100（0为关闭）。仅完整有效的新固件心跳才启用PWM控件，旧固件保留原有开关功能但拒绝新设置。运行记录增加nullable duty_percent，只有set_duty明确记录请求值；不会把上一次心跳占空比当作on指令的实际值。关闭仍使用off，不接受用0占空比代替关闭。

默认三泵50%、灯100%，20kHz、10位；保存到S3 NVS，后端重启从心跳重新获知，S3重启不自动开启负载（本地自动补光启用时仍按传感器规则运行）。恢复自动后使用相同保存值，不改变原运行时长/冷却/互锁。占空比不是实测亮度/流量；低占空比可能不启动，喷雾压力需实测。

## 传感器

GET /api/telemetry/latest返回available/data；GET history返回count/data（最近记录按时间正序）；POST simulate可插入模拟读数，但不会触发自动补水/施肥，也不能证明真实MQTT设备在线。soil_moisture为当前探头标定的相对指标，新版固件temperature上传实际DS18B20读数；soil_ec未标定仍为null。新增salinity_raw（ADC整数）、salinity_mv（mV整数）、salinity_status、temperature_status。缺测为null，旧记录状态unknown；模拟值不代表真实传感器。

每条读数返回data_source：device（设备上报）、simulated（模拟）、unknown（历史来源未记录）。POST simulate无论请求如何填写data_source，均强制保存为simulated。MQTT旧固件不带字段时按device保存；模拟脚本显式发送simulated。旧数据库在后端启动时自动增加此列，既有记录保留unknown。

总览数值旁显示来源小角标，历史表逐行显示来源；来源随记录刷新，不会把后续设备上报继续标记成模拟。device仅表示上报路径，不是测量准确性认证。

### 未标定EC演示

latest/history额外返回ec_estimate、ec_reference_id；与原始soil_ec分开，旧历史为空。
真实采样首次有效时自动将其人为设为1.0 mS/cm。估算公式、有效范围和硬件假设见[sensors.md](sensors.md)。此值不参与自动控制。

- `GET /api/telemetry/ec-demo-reference`：返回available/data；data包含device_id、reading_id、voltage_mv、reference_ec=1.0、created_at、supply_mv=3300。
- `POST /api/telemetry/ec-demo-reference`：operator使用最新15秒内真实采样重设基准，从下一次上报起生效。采样失效、越界或过期返回400，不回退到旧值。支持可选device_id查询参数。旧记录不改写。

模拟上报不会建立基准或生成估算。固件无需增加字段；升级后端自动迁移，两板均无需为此重新烧录。

## 相机与分析

| 方法/路径 | 内容 |
|---|---|
| GET /api/vision/camera/status | CAM在线、拍照地址是否发现、分析忙、Key配置、间隔/保留天数；legacy latest_frame是历史元数据，不是当前照片 |
| POST /api/vision/analyze | 异步 202；忙 409；离线 503；手动抓拍结果参与已启用的 AI 自动判定 |
| GET /api/vision/latest | available/data/busy |
| GET /api/vision/history?limit=30&before_id=… | items/next_cursor，7天内按ID降序分页 |
| GET /api/vision/record/{id} | 单条照片与结果，过期/不存在404 |
| GET /api/vision/live | 已退役：相机在线410，离线503 |
| GET /images/{filename} | 已保存的JPEG |

## 错误与实时更新

字段不合法422，配置不满足400，API异常500；FastAPI错误detail可能为文字或字段错误列表。/ws仅hello、ping/pong和echo，未接业务广播；页面用HTTP轮询更新。

后端单实例、单worker。自动定时由后台每秒检查，不依赖浏览器保持打开；依赖后端与MQTT运行。周期内错过的动作不补发。
