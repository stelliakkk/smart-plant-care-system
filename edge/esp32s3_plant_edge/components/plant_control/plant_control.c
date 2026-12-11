#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "plant_control.h"
#include "nvs.h"
#include "actuator_pump.h"
#include "saltwater_pump.h"
#include "spray_pump.h"
#include "grow_light.h"
#include "wifi_sta.h"

static const char *names[] = {"pump","fertilizer","spray","grow_light"};
typedef struct { char id[33]; int actuator; bool on; int mode; bool automatic; uint32_t duration; int64_t expires; uint16_t low_sec, high_sec; uint8_t duty; uint64_t sequence; } command_t;
typedef struct { char id[33]; int actuator; char result[16]; char reason[80]; int64_t expires; } receipt_t;
static QueueHandle_t queue;
static plant_control_ack_fn publish_ack;
static char boot_id[9];
static atomic_bool connected, stop_requested;
static bool outputs[4], pending_stop[4], auto_active[4];
static uint8_t duty_settings[4] = {50, 50, 50, 100};
static uint8_t duty_outputs[4];
static const char *duty_keys[] = {"duty_pump", "duty_fert", "duty_spray", "duty_light"};
static const char *mode_keys[]={"pump","fertilizer","spray","light"};
static int64_t stop_at[4];
static char active_ids[4][33];
static receipt_t receipts[64];
static bool automatic_modes[4];
static float light_value = NAN;
static uint16_t low_delay_sec = 10, high_delay_sec = 30;
static int64_t light_sample_at, light_valid_at, low_since, high_since;
static bool sensor_fault = true;

static esp_err_t save_mode(int i, bool enabled) {
    nvs_handle_t handle;
    esp_err_t err=nvs_open("automation",NVS_READWRITE,&handle);
    if(err!=ESP_OK) return err;
    err=nvs_set_u8(handle,mode_keys[i],enabled);
    if(err==ESP_OK) err=nvs_commit(handle);
    nvs_close(handle);
    return err;
}


static portMUX_TYPE state_mux = portMUX_INITIALIZER_UNLOCKED;
/* Each output has a reserved stop slot, independent of normal queue capacity. */
static command_t priority_stop[4];
static uint64_t received_sequence;
static uint64_t stopped_sequence[4]; /* Worker-owned cancellation barrier. */

static int64_t now_ms(void) { return esp_timer_get_time()/1000; }

static void emit(const receipt_t *r) {
    cJSON *root=cJSON_CreateObject();
    if (!root) return;
    cJSON_AddStringToObject(root,"command_id",r->id);
    cJSON_AddStringToObject(root,"boot_id",boot_id);
    cJSON_AddStringToObject(root,"actuator",names[r->actuator]);
    cJSON_AddStringToObject(root,"result",r->result);
    cJSON_AddStringToObject(root,"reason",r->reason);
    char *json=cJSON_PrintUnformatted(root);
    if(json) { publish_ack(json); cJSON_free(json); }
    cJSON_Delete(root);
}
static receipt_t *find_receipt(const char *id) {
    for(size_t i=0;i<64;i++) if(!strcmp(receipts[i].id,id)) return &receipts[i];
    return NULL;
}
static void acknowledge(const char *id,int index,const char *result,const char *reason) {
    receipt_t *r=find_receipt(id);
    receipt_t temporary={0};
    if(!r) { r=&temporary; strlcpy(r->id,id,sizeof(r->id)); }
    r->actuator=index; strlcpy(r->result,result,sizeof(r->result)); strlcpy(r->reason,reason,sizeof(r->reason)); emit(r);
}
static esp_err_t output_pwm(int index, uint8_t duty) {
    esp_err_t err;
    switch(index) {
    case 0:err=actuator_pump_set_duty_percent(duty);break;
    case 1:err=saltwater_pump_set_duty_percent(duty);break;
    case 2:err=spray_pump_set_duty_percent(duty);break;
    default:err=grow_light_set_duty_percent(duty);break;
    }
    if (err == ESP_OK) {
        portENTER_CRITICAL(&state_mux);
        duty_outputs[index] = duty;
        portEXIT_CRITICAL(&state_mux);
    }
    return err;
}
static esp_err_t output(int index,bool on) {
    return output_pwm(index, on ? duty_settings[index] : 0);
}
static bool stop(int index,const char *reason) {
    esp_err_t err=output(index,false);
    if(err!=ESP_OK) {
        pending_stop[index]=true;
        if(active_ids[index][0]) acknowledge(active_ids[index],index,"failed","output_stop_failed");
        return false;
    }
    portENTER_CRITICAL(&state_mux); outputs[index]=false; portEXIT_CRITICAL(&state_mux);
    pending_stop[index]=false;
    auto_active[index]=false;
    stop_at[index]=0;
    if(active_ids[index][0]) acknowledge(active_ids[index],index,"done",reason);
    active_ids[index][0]=0;
    return true;
}
static void apply(const command_t *cmd) {
    receipt_t *cached=find_receipt(cmd->id);
    if(cached) {emit(cached);return;}
    int i=cmd->actuator;
    receipt_t *slot=NULL;
    for(size_t n=0;n<64;n++) if(!receipts[n].id[0] || (receipts[n].expires<now_ms() && strcmp(receipts[n].result,"running"))) {slot=&receipts[n];break;}
    if(!slot && (cmd->on || cmd->mode==1 || cmd->low_sec || cmd->duty)) {acknowledge(cmd->id,i,"rejected","dedupe_capacity");return;}
    if(slot) {memset(slot,0,sizeof(*slot));strlcpy(slot->id,cmd->id,sizeof(slot->id));slot->expires=cmd->expires;}
    if(!atomic_load(&connected) || !wifi_sta_is_connected() || atomic_load(&stop_requested)) {acknowledge(cmd->id,i,"rejected","mqtt_disconnected");return;}
    if(cmd->expires < now_ms() || cmd->expires > now_ms()+20000) {acknowledge(cmd->id,i,"rejected","command_expired");return;}
    if (cmd->sequence < stopped_sequence[i]) {
        acknowledge(cmd->id, i, "rejected", "superseded_by_stop");
        return;
    }
    if (cmd->duty) {
        if (pending_stop[i]) {acknowledge(cmd->id,i,"rejected","output_stop_pending");return;}
        // Persist the setting and manual override together; never start an idle output.
        nvs_handle_t handle;
        esp_err_t err=nvs_open("automation",NVS_READWRITE,&handle);
        if (err == ESP_OK) {
            err=nvs_set_u8(handle,duty_keys[i],cmd->duty);
            if(err==ESP_OK)err=nvs_set_u8(handle,mode_keys[i],0);
            if(err==ESP_OK)err=nvs_commit(handle);
            nvs_close(handle);
        }
        if (err != ESP_OK) {acknowledge(cmd->id,i,"failed","duty_save_failed");return;}
        portENTER_CRITICAL(&state_mux);
        duty_settings[i]=cmd->duty;
        automatic_modes[i]=false;
        portEXIT_CRITICAL(&state_mux);
        auto_active[i]=false;
        if(i==3)low_since=high_since=0;
        // Preserve stop_at and active_ids: adjustment must not extend a pump run.
        if (outputs[i] && output_pwm(i,cmd->duty)!=ESP_OK) {
            stop(i,"duty_apply_failed");
            acknowledge(cmd->id,i,"failed","duty_apply_failed");
            return;
        }
        acknowledge(cmd->id,i,"done","duty_saved");
        return;
    }
    if (cmd->low_sec) {
        nvs_handle_t handle;
        esp_err_t err = nvs_open("automation", NVS_READWRITE, &handle);
        if (err == ESP_OK) {
            uint32_t pair = ((uint32_t)cmd->low_sec << 16) | cmd->high_sec;
            err = nvs_set_u32(handle, "light_delays", pair);
            if (err == ESP_OK) err = nvs_commit(handle);
            nvs_close(handle);
        }
        if (err == ESP_OK) {
            portENTER_CRITICAL(&state_mux);
            low_delay_sec = cmd->low_sec;
            high_delay_sec = cmd->high_sec;
            portEXIT_CRITICAL(&state_mux);
            low_since = high_since = 0;
        }
        acknowledge(cmd->id, i, err == ESP_OK ? "done" : "failed",
                    err == ESP_OK ? "light_delays_saved" : "light_delays_failed");
        return;
    }
    if (!cmd->on && !cmd->mode && !cmd->automatic) {
        stopped_sequence[i] = cmd->sequence;
    }
    if(cmd->mode) {
        if(cmd->automatic || cmd->duration) {acknowledge(cmd->id,i,"rejected","invalid_mode");return;}
        bool enabled=cmd->mode==1;
        if(save_mode(i,enabled)!=ESP_OK) {acknowledge(cmd->id,i,"failed","mode_save_failed");return;}
        portENTER_CRITICAL(&state_mux);automatic_modes[i]=enabled;portEXIT_CRITICAL(&state_mux);
        if(i==3)low_since=high_since=0;
        if((i==3 || (!enabled && auto_active[i])) && !stop(i,"automation_mode_changed")) {acknowledge(cmd->id,i,"failed","output_stop_failed");return;}
        acknowledge(cmd->id,i,"done",enabled?"auto_enabled":"auto_paused");return;
    }
    bool auto_allowed=cmd->on && automatic_modes[i] &&
        ((i==2 && cmd->duration==2000) || (i<2 && cmd->duration>=1 && cmd->duration<=30000));
    if(cmd->automatic && !auto_allowed) {
        acknowledge(cmd->id,i,"rejected","auto_not_allowed");return;
    }
    if(!cmd->automatic) {
        esp_err_t saved=save_mode(i,false);
        portENTER_CRITICAL(&state_mux);automatic_modes[i]=false;portEXIT_CRITICAL(&state_mux);
        if(i==3)low_since=high_since=0;
        if(saved!=ESP_OK) {stop(i,"mode_save_failed");acknowledge(cmd->id,i,"failed","mode_save_failed");return;}
    }
    if(cmd->on && (cmd->duration>600000 || (i!=3 && (cmd->duration==0 || cmd->duration>30000)))) {
        acknowledge(cmd->id,i,"rejected","invalid_duration");return;
    }
    if(cmd->on && i<2 && (outputs[1-i] || pending_stop[1-i] || active_ids[1-i][0])) {
        acknowledge(cmd->id,i,"rejected","pump_interlock");return;
    }
    if(cmd->on && (active_ids[i][0] || pending_stop[i])) {acknowledge(cmd->id,i,"rejected","actuator_busy");return;}
    if(!cmd->on) {
        bool ok=stop(i,"stopped_by_command");
        acknowledge(cmd->id,i,ok?"done":"failed",ok?"output_off":"output_stop_failed");return;
    }
    if(output(i,true)!=ESP_OK) {acknowledge(cmd->id,i,"failed","output_start_failed");return;}
    portENTER_CRITICAL(&state_mux); outputs[i]=true; portEXIT_CRITICAL(&state_mux);
    auto_active[i]=cmd->automatic;
    strlcpy(active_ids[i],cmd->id,sizeof(active_ids[i]));
    stop_at[i]=cmd->duration ? now_ms()+cmd->duration : 0;
    acknowledge(cmd->id,i,"running","output_on");
}
static void automatic_light(void) {
    float lux;int64_t sampled,valid;
    portENTER_CRITICAL(&state_mux);
    lux=light_value;sampled=light_sample_at;valid=light_valid_at;
    portEXIT_CRITICAL(&state_mux);
    int64_t time=now_ms();
    bool fault=!valid || time-valid>=10000;
    portENTER_CRITICAL(&state_mux);sensor_fault=fault;portEXIT_CRITICAL(&state_mux);
    if(!automatic_modes[3]) {low_since=high_since=0;return;}
    if(fault) {low_since=high_since=0;if(outputs[3])stop(3,"light_sensor_fault");return;}
    if(!isfinite(lux) || lux<0 || time-sampled>3000) {low_since=high_since=0;return;}
    if(lux<100) {
        high_since=0;if(!low_since)low_since=time;
        if(!outputs[3] && !pending_stop[3] && time-low_since>=1000LL*low_delay_sec && output(3,true)==ESP_OK) {
            portENTER_CRITICAL(&state_mux);outputs[3]=true;portEXIT_CRITICAL(&state_mux);
        }
    } else if(lux>300) {
        low_since=0;if(!high_since)high_since=time;
        if(outputs[3] && time-high_since>=1000LL*high_delay_sec)stop(3,"light_sufficient");
    } else low_since=high_since=0;
}
static void process_priority_stops(void) {
    for (int i = 0; i < 4; ++i) {
        portENTER_CRITICAL(&state_mux);
        command_t stop_cmd = priority_stop[i];
        priority_stop[i].id[0] = 0;
        portEXIT_CRITICAL(&state_mux);
        if (stop_cmd.id[0]) apply(&stop_cmd);
    }
}

static void worker(void *arg) {
    (void)arg;
    while(true) {
        if(atomic_exchange(&stop_requested,false) || !atomic_load(&connected) || !wifi_sta_is_connected()) {
            for(int i=0;i<4;i++) if(outputs[i] && !(i==3 && automatic_modes[3])) stop(i,"mqtt_disconnected");
            command_t discarded;
            while(xQueueReceive(queue,&discarded,0)==pdTRUE) acknowledge(discarded.id,discarded.actuator,"rejected","mqtt_disconnected");
        }
        for(int i=0;i<4;i++) if(pending_stop[i])stop(i,"stop_retry");
        process_priority_stops();
        automatic_light();
        int64_t time=now_ms();
        for(int i=0;i<4;i++) if(stop_at[i] && time>=stop_at[i]) stop(i,"duration_elapsed");
        command_t command;
        if (xQueueReceive(queue, &command, pdMS_TO_TICKS(20)) == pdTRUE) {
            process_priority_stops();
            apply(&command);
        }
    }
}
esp_err_t plant_control_init(plant_control_ack_fn callback) {
    if(queue) return ESP_OK;
    publish_ack=callback;
    nvs_handle_t handle;
    if(nvs_open("automation",NVS_READONLY,&handle)==ESP_OK) {
        uint32_t pair;
        if (nvs_get_u32(handle, "light_delays", &pair) == ESP_OK) {
            uint16_t low = pair >> 16, high = pair & 0xffff;
            if (low >= 1 && low <= 3600 && high >= 1 && high <= 3600) {
                low_delay_sec = low;
                high_delay_sec = high;
            }
        }
        for(int i=0;i<4;i++) {
            uint8_t value=0;
            if(nvs_get_u8(handle,mode_keys[i],&value)==ESP_OK)automatic_modes[i]=value==1;
            if(nvs_get_u8(handle,duty_keys[i],&value)==ESP_OK && value>=1 && value<=100)duty_settings[i]=value;
        }
        nvs_close(handle);
    }
    snprintf(boot_id,sizeof(boot_id),"%08lx",(unsigned long)esp_random());
    queue=xQueueCreate(16,sizeof(command_t));
    if(!queue) return ESP_ERR_NO_MEM;
    if(xTaskCreate(worker,"plant_control",6144,NULL,6,NULL)!=pdPASS) {vQueueDelete(queue);queue=NULL;return ESP_ERR_NO_MEM;}
    return ESP_OK;
}
void plant_control_connection(bool value) {
    atomic_store(&connected,value);
    if(!value) atomic_store(&stop_requested,true);
}
void plant_control_receive(const char *json,size_t length,bool retained) {
    if(!queue || retained || length>1024) return;
    cJSON *root=cJSON_ParseWithLength(json,length);
    if(!root) return;
    cJSON *id=cJSON_GetObjectItemCaseSensitive(root,"command_id"), *boot=cJSON_GetObjectItemCaseSensitive(root,"boot_id");
    cJSON *act=cJSON_GetObjectItemCaseSensitive(root,"actuator"), *action=cJSON_GetObjectItemCaseSensitive(root,"action");
    cJSON *dur=cJSON_GetObjectItemCaseSensitive(root,"duration_ms"), *expiry=cJSON_GetObjectItemCaseSensitive(root,"deadline_uptime_ms");
    cJSON *source=cJSON_GetObjectItemCaseSensitive(root,"source");
    if(!cJSON_IsString(id)||strlen(id->valuestring)!=32||strspn(id->valuestring,"0123456789abcdef")!=32 ||
       !cJSON_IsString(boot)||strcmp(boot->valuestring,boot_id)||!cJSON_IsString(act)||!cJSON_IsString(action)||
       !cJSON_IsString(source)||(strcmp(source->valuestring,"manual") && strcmp(source->valuestring,"auto"))||!cJSON_IsNumber(dur)||!isfinite(dur->valuedouble)||
       dur->valuedouble<0||dur->valuedouble>600000||floor(dur->valuedouble)!=dur->valuedouble||
       !cJSON_IsNumber(expiry)||!isfinite(expiry->valuedouble)||expiry->valuedouble<0||expiry->valuedouble>9007199254740991.0||
       (strcmp(action->valuestring,"on")&&strcmp(action->valuestring,"off")&&strcmp(action->valuestring,"auto_on")&&strcmp(action->valuestring,"auto_off")&&strcmp(action->valuestring,"light_delays")&&strcmp(action->valuestring,"set_duty"))) {cJSON_Delete(root);return;}
    int index=-1; for(int i=0;i<4;i++) if(!strcmp(act->valuestring,names[i])) index=i;
    if(index>=0) {
        command_t command={.actuator=index,.mode=!strcmp(action->valuestring,"auto_on")?1:!strcmp(action->valuestring,"auto_off")?2:0,.automatic=!strcmp(source->valuestring,"auto"),.on=!strcmp(action->valuestring,"on"),.duration=(uint32_t)dur->valuedouble,.expires=(int64_t)expiry->valuedouble};
        if (!strcmp(action->valuestring,"set_duty")) {
            cJSON *duty=cJSON_GetObjectItemCaseSensitive(root,"duty_percent");
            if(command.automatic || command.duration || !cJSON_IsNumber(duty) ||
               !isfinite(duty->valuedouble) || duty->valuedouble<1 || duty->valuedouble>100 ||
               floor(duty->valuedouble)!=duty->valuedouble) {cJSON_Delete(root);return;}
            command.duty=(uint8_t)duty->valuedouble;
        }
        if (!strcmp(action->valuestring, "light_delays")) {
            cJSON *low = cJSON_GetObjectItemCaseSensitive(root, "low_sec");
            cJSON *high = cJSON_GetObjectItemCaseSensitive(root, "high_sec");
            if (index != 3 || command.automatic || command.duration ||
                !cJSON_IsNumber(low) || !cJSON_IsNumber(high) ||
                low->valuedouble < 1 || low->valuedouble > 3600 || low->valuedouble != low->valueint ||
                high->valuedouble < 1 || high->valuedouble > 3600 || high->valuedouble != high->valueint) {
                cJSON_Delete(root);
                return;
            }
            command.low_sec = low->valueint;
            command.high_sec = high->valueint;
        }
        strlcpy(command.id,id->valuestring,sizeof(command.id));
        const bool urgent = !command.duty && !command.low_sec && !command.on && !command.mode && !command.automatic;
        bool occupied = false;
        bool duplicate = false;
        portENTER_CRITICAL(&state_mux);
        command.sequence = ++received_sequence;
        if (urgent) {
            occupied = priority_stop[index].id[0] != 0;
            duplicate = occupied && strcmp(priority_stop[index].id, command.id) == 0;
            if (!occupied) priority_stop[index] = command;
        }
        portEXIT_CRITICAL(&state_mux);
        if ((urgent && occupied && !duplicate) ||
            (!urgent && xQueueSend(queue, &command, 0) != pdTRUE)) {
            receipt_t rejection = {.actuator=index, .result="rejected"};
            strlcpy(rejection.id, command.id, sizeof(rejection.id));
            strlcpy(rejection.reason, urgent ? "stop_already_pending" : "queue_full", sizeof(rejection.reason));
            emit(&rejection);
        }
    }
    cJSON_Delete(root);
}
void plant_control_status(cJSON *root) {
    uint16_t low, high;
    uint8_t configured[4], applied[4];
    bool snapshot[4],modes[4],fault;float lux;
    portENTER_CRITICAL(&state_mux); low=low_delay_sec;high=high_delay_sec; memcpy(snapshot,outputs,sizeof(snapshot));memcpy(modes,automatic_modes,sizeof(modes));memcpy(configured,duty_settings,sizeof(configured));memcpy(applied,duty_outputs,sizeof(applied));lux=light_value;fault=sensor_fault; portEXIT_CRITICAL(&state_mux);
    cJSON_AddStringToObject(root,"boot_id",boot_id);
    cJSON_AddNumberToObject(root,"low_sec",low);
    cJSON_AddNumberToObject(root,"high_sec",high);
    cJSON_AddBoolToObject(root,"control_ready",queue!=NULL);
    cJSON_AddBoolToObject(root,"automation_ready",queue!=NULL);
    cJSON_AddBoolToObject(root,"timed_pumps_ready",queue!=NULL);
    cJSON_AddBoolToObject(root,"pwm_ready",queue!=NULL);
    cJSON *settings=cJSON_AddObjectToObject(root,"duty_settings");
    cJSON *duties=cJSON_AddObjectToObject(root,"duty_outputs");
    for(int i=0;i<4;i++) {
        cJSON_AddNumberToObject(settings,names[i],configured[i]);
        cJSON_AddNumberToObject(duties,names[i],applied[i]);
    }
    cJSON *automation=cJSON_AddObjectToObject(root,"automation");
    cJSON_AddBoolToObject(automation,"pump",modes[0]);
    cJSON_AddBoolToObject(automation,"fertilizer",modes[1]);
    cJSON_AddBoolToObject(automation,"grow_light",modes[3]);
    cJSON_AddBoolToObject(automation,"spray",modes[2]);
    if(isfinite(lux))cJSON_AddNumberToObject(root,"light_lux",lux);else cJSON_AddNullToObject(root,"light_lux");
    cJSON_AddStringToObject(root,"light_fault",fault?"光照传感器无有效读数":"");
    cJSON *states=cJSON_AddObjectToObject(root,"actuators");
    for(int i=0;i<4;i++) cJSON_AddBoolToObject(states,names[i],snapshot[i]);
}


void plant_control_light_sample(float lux) {
    portENTER_CRITICAL(&state_mux);
    light_value=lux;light_sample_at=now_ms();
    if(isfinite(lux) && lux>=0)light_valid_at=light_sample_at;
    portEXIT_CRITICAL(&state_mux);
}
