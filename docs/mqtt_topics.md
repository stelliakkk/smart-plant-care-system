# 当前MQTT通信契约

| 主题 | 方向 | QoS / retain |
|---|---|---|
| plant/edge01/telemetry | S3→后端 | 0 / false |
| plant/edge01/status | S3→后端 | 0 / false |
| plant/edge01/cmd | 后端→S3 | 1 / false |
| plant/edge01/cmd_ack | S3→后端 | 1 / false |
| plant/cam01/status | CAM→后端 | 0 / false |

后端按这些精确主题注册处理函数，当前不发布AI vision控制主题。QoS1可能重复，不能假设一次且仅一次；动作必须关联指令ID、会话、期限并去重，断网不能假设能补发有效动作。

## 上行

telemetry含device_id、soil_moisture、soil_ec、temperature、light_lux，新增salinity_raw、salinity_mv、salinity_status和temperature_status。temperature上传实测值，缺测为null；soil_ec未标定保持null。盐分ADC原始值和mV是独立数据，不代表EC；湿度是标定后的相对百分比，不是绝对含水量。

可选data_source取device/simulated/unknown；旧固件缺省按device保存。backend/scripts/sim_device.py显式发送simulated；后端网页模拟接口也强制标记simulated。unknown用于迁移前无来源信息的历史记录，不能推断为真实测量。模拟脚本仅用于模拟遥测展示，不模拟新版控制回执、自动模式或板端互锁；控制规则测试使用backend/tests下的隔离模拟。

S3心跳含online、rssi、uptime_s、fault、boot_id、control_ready、actuators四路布尔；automation_ready、automation四路布尔、timed_pumps_ready、light_lux、light_fault。timed_pumps_ready缺失/false时后端禁止新的定时泵命令，但兼容旧固件原有功能。

PWM新版心跳另含pwm_ready=true、duty_settings和duty_outputs，字典键均为pump/fertilizer/spray/grow_light。设置范围1～100，当前PWM输出范围0～100，关闭为0。当前输出是驱动设置成功的值，不代表实际流量/亮度；驱动停止失败期间可能保留上一次成功设置，需看失败回执并排查硬件。旧固件字段缺失时不支持网页调占空比。

CAM每3秒发布device_id=cam01和snapshot_url=http://实际IP/capture，stream_url为空。图片走HTTP；后端每300秒定时拍照、保存并分析，不再每分钟仅抓元数据。

## 指令

```json
{"command_id":"0123456789abcdef0123456789abcdef","boot_id":"1234abcd","actuator":"pump","action":"on","duration_ms":1000,"source":"auto","deadline_uptime_ms":115000}
```

command_id为32位小写十六进制UUID，boot_id为本次S3的8位小写十六进制会话。deadline_uptime_ms是板端单调时钟期限，后端通常设15秒有效；板端限制最大未来窗口20秒，拒绝旧会话、过期、retain、非法数字/字段及>1024字节报文。

- 手动：source=manual，四路on/off，泵1～30000ms，灯0持续或≤600000ms。
- 自动：source=auto，仅pump/fertilizer短时on（1～30000ms），或spray/on/2000ms；对应板端自动模式必须已启用，自动远程灯指令拒绝，灯用本地传感器。
- 模式：source=manual，action=auto_on/auto_off，duration_ms=0，由后端自动化接口内部产生，四路支持并保存NVS。
- 后端外部/command只允许手动on/off，自动执行必须由内部规则生成；原source=ai不是固件可执行来源。
- 两泵互斥涵盖手动/自动，板端拒绝另一泵正运行/停止的开启指令，reason=pump_interlock。
- 占空比：source=manual、action=set_duty、duration_ms=0、duty_percent为1～100的整数，其他关联字段同上。通过POST /api/device/duty产生，不能用通用/command绕过契约。设置与该路手动模式保存到NVS；关闭状态仅保存，运行中立即改变PWM但不重置stop_at或原运行指令ID。未来手动/自动开启均沿用保存值。
- 新配置不占用紧急关闭槽；若排队期间收到后续关闭，关闭优先并取消更早的同路排队配置。执行失败不伪报成功：duty_save_failed表示保存失败，duty_apply_failed表示保存后应用失败并请求关闭，output_stop_pending表示该路正在停止；done/duty_saved后仍应核对心跳。

## 回执

```json
{"command_id":"0123456789abcdef0123456789abcdef","boot_id":"1234abcd","actuator":"pump","result":"running","reason":"output_on"}
```

running=驱动设置开启；done=关闭或模式改变完成；rejected=明确拒绝；failed=驱动/持久化失败。后端pending/running超时显示timeout/实际状态未知。没有电流/流量反馈，回执不能证明负载实际运动。关闭失败保留开启/未知状态并重试；重复ID重放既有回执，不重复启动。

## 联调

开发 broker 拒绝匿名访问，按角色和确切主题授权。实际控制通过网页/API，不使用旧缺少command_id/boot_id/期限的示例报文。若两板MQTT超时，先核对电脑WLAN实际IP、固件内broker地址、监听1883与防火墙；网络头文件生成后需重新编译烧录才生效。

## 身份与主题权限

backend 订阅 S3 遥测、状态、回执、CAM 状态和模拟遥测，仅向 S3 命令主题发布。edge 仅订阅本机命令，发布本机遥测、状态和回执。camera 仅发布本机状态。simulator 仅发布 `plant/{device_id}/simulated`。回执订阅与发布均使用 QoS 1。内置 broker 根据认证连接更新 CAM 抓拍目标，设备网页凭据与 MQTT 凭据分别生成。
